#!/usr/bin/env python3
"""country/updates 候选抓取层（L1，P2）。

两条通道，产物同名合并写 country/updates/raw_candidates.json：
  1) google  ：Google News RSS 多检索式抓取（沿用 P1 检索式与去重口径），补摘要 + 真实链接解析
  2) official：按 country/updates/sources.yml 白名单直抓（rss / html / sitemap 三种 type）

字段契约（每条候选必带）：id, title, headline_orig, excerpt, excerpt_len, url, url_resolved,
publisher, published_at, retrieved_at, source_id, source_tier, fetched_via, content_hash, topic_queries

约束实现：
  - 串行抓取，同源两次请求间隔 >= min_gap_seconds
  - 固定 UA
  - 失败重试 retry 次（指数退避）后跳过该源
  - 单源解析 0 条不覆盖历史（只做新增合并，从不删条目）
  - 抓取快照写 .cache/{source_id}/{yyyymmdd}.txt，每源滚动保留最近 14 份；仅 drafts 分支落盘

仅依赖标准库（本机与 CI 均无 PyYAML / bs4）。HTTP 优先用系统 curl，取不到再用 urllib。
"""
import argparse
import datetime as dt
import gzip
import hashlib
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import yaml_subset
from html_mini import parse_html, select
from screen_rules import build_source_index, load_config, lookup_source, norm_url, normalize_text

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
UPDATES_DIR = os.path.join(REPO_ROOT, "country", "updates")
DEFAULT_SOURCES = os.path.join(UPDATES_DIR, "sources.yml")
DEFAULT_CONFIG = os.path.join(UPDATES_DIR, "screening.json")
DEFAULT_OUT = os.path.join(UPDATES_DIR, "raw_candidates.json")
DEFAULT_CACHE = os.path.join(REPO_ROOT, "country", "updates", ".cache")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36 MarvisBot/0.2 (+updates-pipeline)")
SNAPSHOT_KEEP = 14
EXCERPT_MAX = 600
HASH_WINDOW = 2048
# A 方案：单源单次抓取条数上限的内置兜底值（配置优先级见 resolve_item_cap）
DEFAULT_MAX_ITEMS_PER_RUN = 10


def resolve_item_cap(src, cap_default, cli_limit):
    """A 方案：解析单个源本次最多采用几条。

    优先级：CLI --limit-items（>0 显式指定时优先） > 源级 max_items_per_run >
    sources.yml defaults.max_items_per_run > 内置 DEFAULT_MAX_ITEMS_PER_RUN。
    返回 0 表示不限（配置里显式写 0 即视为关闭上限）。
    """
    def _int(value):
        if value is None or value == "":
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    cli = _int(cli_limit) or 0
    if cli > 0:
        return cli
    src_val = _int(src.get("max_items_per_run"))
    if src_val is not None:
        return max(0, src_val)
    def_val = _int(cap_default)
    if def_val is not None:
        return max(0, def_val)
    return DEFAULT_MAX_ITEMS_PER_RUN


def sort_raws_by_published(raws):
    """截断前排序：按发布时间从新到旧，保证新条目先进前 N 条。

    - 有可解析 published_at 的条目按日期降序（同日保持源返回顺序，稳定排序）
    - 无日期的条目保留原有相对顺序，排在日期条目之后
    - 全部无日期时退化为原返回顺序（raw_order），由报告标记以便后续接游标
    返回 (排序后列表, order_mode, 有日期条数, 无日期条数)。
    """
    dated, undated = [], []
    for i, raw in enumerate(raws or []):
        (dated if (raw.get("published_at") or "").strip() else undated).append((i, raw))
    if not dated:
        return list(raws or []), "raw_order", 0, len(undated)
    dated.sort(key=lambda pair: pair[1].get("published_at") or "", reverse=True)
    ordered = [raw for _, raw in dated] + [raw for _, raw in undated]
    mode = "published_desc" if not undated else "published_desc_partial"
    return ordered, mode, len(dated), len(undated)


GOOGLE_QUERIES = [
    '"digital nomad visa" OR "residence permit" when:14d',
    '"golden visa" OR "citizenship by investment" when:14d',
    '"visa policy" OR "immigration policy" changes when:14d',
    '"cost of living" expat policy OR rule when:14d',
    'Thailand OR Malaysia OR "United Arab Emirates" visa rule when:14d',
    'Japan OR Korea OR Taiwan OR Singapore visa OR residence when:14d',
    'Mexico OR Panama OR Georgia OR Serbia "residence permit" when:14d',
    'Italy OR Spain OR Greece OR Hungary "digital nomad" OR visa when:14d',
]
MAX_PER_QUERY = 10
SIM_THRESHOLD = 0.72
NOISE = ["stablecoin", "crypto", "bitcoin", "blockchain", "earnings", "quarterly results",
         "stock", "shares", "ceo", "appoints", "partnership", "sponsor", "ipo", "airline",
         "flight", "hotel", "tourism boom", "world cup", "olympic"]

DATE_PATTERNS = [
    (re.compile(r"(\d{4})-(\d{2})-(\d{2})"), ("%Y-%m-%d",)),
    (re.compile(r"(\d{4})/(\d{1,2})/(\d{1,2})"), ("%Y/%m/%d",)),
    (re.compile(r"(\d{1,2})\.(\d{1,2})\.(\d{4})"), ("%d.%m.%Y",)),
    (re.compile(r"(\d{4})年(\d{1,2})月(\d{1,2})日"), ("%Y年%m月%d日",)),
    (re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})"), ("%d/%m/%Y",)),
]
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}
# 英文缩写与意大利语 / 印尼语 / 马来语月份别名（官方源页面常见写法，如 "2 Dec 2026"、
# "13 Nov 2026"、"2 Dicembre 2026"）。仅扩充可识别词表，不改变既有英文全名与数字日期行为。
MONTHS.update({
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8,
    "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
    "gen": 1, "mag": 5, "giu": 6, "lug": 7, "ago": 8, "set": 9, "ott": 10, "dic": 12,
    "mei": 5, "agu": 8, "agt": 8, "okt": 10, "des": 12, "dis": 12,
    "ogos": 8, "julai": 7, "januari": 1, "februari": 2, "maret": 3, "april": 4,
    "juni": 6, "juli": 7, "agustus": 8, "oktober": 10, "desember": 12,
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5,
    "giugno": 6, "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10,
    "novembre": 11, "dicembre": 12,
})


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def iso_now():
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def collapse(text):
    return re.sub(r"\s+", " ", text or "").strip()


def strip_tags(text):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return collapse(html_lib.unescape(text))


def clip(text, limit=EXCERPT_MAX):
    text = collapse(text)
    return text if len(text) <= limit else text[:limit].rstrip()


def content_hash(text):
    payload = (text or "")[:HASH_WINDOW].encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def make_id(url, title):
    """id = sha1(归一化 URL | 归一化标题) 前 10 位。

    同时含标题：同一 URL 下不同标题（同一报道被改写/转载）不会被误合并成一条；
    同一 URL + 同一标题重复抓取仍得到同一 id，保证幂等。
    """
    url_part = norm_url(url) or ""
    title_part = normalize_text(title) or ""
    base = url_part + "|" + title_part
    if not url_part and not title_part:
        return ""
    return "u" + hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]


def parse_date(value):
    """把各种站点日期格式归一为 YYYY-MM-DD；不可解析返回空串。"""
    text = collapse(str(value or ""))
    if not text:
        return ""
    head = text[:10]
    if re.match(r"^\d{4}-\d{2}-\d{2}$", head):
        try:
            return dt.date.fromisoformat(head).isoformat()
        except ValueError:
            pass
    for pattern, _fmt in DATE_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        groups = m.groups()
        try:
            if pattern.pattern.startswith("(\\d{4})年"):
                y, mo, d = int(groups[0]), int(groups[1]), int(groups[2])
            elif pattern.pattern.startswith("(\\d{4})"):
                y, mo, d = int(groups[0]), int(groups[1]), int(groups[2])
            elif pattern.pattern.startswith("(\\d{1,2})\\."):
                d, mo, y = int(groups[0]), int(groups[1]), int(groups[2])
            else:
                d, mo, y = int(groups[0]), int(groups[1]), int(groups[2])
            if 1900 < y < 2200:
                return dt.date(y, mo, d).isoformat()
        except (ValueError, TypeError):
            continue
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})", text)
    if m and m.group(2).lower() in MONTHS:
        try:
            return dt.date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1))).isoformat()
        except ValueError:
            pass
    return ""


def current_branch():
    try:
        out = subprocess.run(["git", "-C", REPO_ROOT, "rev-parse", "--abbrev-ref", "HEAD"],
                             capture_output=True, text=True, timeout=15)
        return out.stdout.strip()
    except Exception:
        return ""


# --------------------------------------------------------------------------
# HTTP：优先 curl（系统证书链可靠、能拿到真实状态码），失败回退 urllib
# --------------------------------------------------------------------------
class HttpResult(object):
    def __init__(self, url, status, body, content_type, effective_url, transport, error=""):
        self.url = url
        self.status = status
        self.body = body
        self.content_type = content_type
        self.effective_url = effective_url or url
        self.transport = transport
        self.error = error

    @property
    def ok(self):
        return self.error == "" and 200 <= self.status < 300 and bool(self.body)


def _decode(raw, content_type):
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except OSError:
            pass
    charset = ""
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if m:
        charset = m.group(1)
    if not charset:
        m = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    for enc in [charset] if charset else []:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def http_get(url, timeout=20, ua=UA):
    if shutil.which("curl"):
        marker = "\n__MARVIS_META__"
        cmd = ["curl", "-sS", "-L", "--compressed", "-A", ua, "--max-time", str(timeout),
               "-H", "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
               "-H", "Accept-Language: en-US,en;q=0.9",
               "-w", marker + "%{http_code}|%{content_type}|%{url_effective}", url]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 15)
            raw = proc.stdout or b""
            status, content_type, effective = 0, "", url
            if marker.encode() in raw:
                head, tail = raw.rsplit(marker.encode(), 1)
                raw = head
                parts = tail.decode("utf-8", "replace").split("|")
                if len(parts) >= 3:
                    try:
                        status = int(parts[0])
                    except ValueError:
                        status = 0
                    content_type = parts[1]
                    effective = parts[2].strip() or url
            err = ""
            if proc.stderr:
                msg = proc.stderr.decode("utf-8", "replace").strip()
                if proc.returncode != 0:
                    err = msg or ("curl 退出码 %d" % proc.returncode)
            return HttpResult(url, status, _decode(raw, content_type), content_type,
                              effective, "curl", err)
        except subprocess.TimeoutExpired:
            return HttpResult(url, 0, "", "", url, "curl", "curl 超时")

    req = urllib.request.Request(url, headers={"User-Agent": ua,
                                               "Accept-Encoding": "gzip",
                                               "Accept": "text/html,application/xml,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return HttpResult(url, resp.status, _decode(raw, ctype), ctype,
                              resp.geturl(), "urllib")
    except urllib.error.HTTPError as exc:
        return HttpResult(url, exc.code, "", "", url, "urllib", "HTTP %s" % exc.code)
    except Exception as exc:  # noqa: BLE001
        return HttpResult(url, 0, "", "", url, "urllib", repr(exc)[:160])


def fetch_with_retry(url, timeout=20, retry=2, log=None):
    attempts = 0
    last = None
    for attempt in range(retry + 1):
        attempts += 1
        res = http_get(url, timeout=timeout)
        last = res
        if res.ok:
            res.attempts = attempts
            return res
        if attempt < retry:
            delay = min(2 ** attempt, 4)
            if log:
                log("    重试 %d/%d：%s（%s）→ 等 %ds" %
                    (attempt + 1, retry, url, res.error or "HTTP %s" % res.status, delay))
            time.sleep(delay)
    if last is not None:
        last.attempts = attempts
    return last


# --------------------------------------------------------------------------
# 快照
# --------------------------------------------------------------------------
def write_snapshot(cache_dir, source_id, body, enabled=True, log=None):
    if not enabled:
        return ""
    day = utc_now().strftime("%Y%m%d")
    folder = os.path.join(cache_dir, source_id)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "%s.txt" % day)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    files = sorted(n for n in os.listdir(folder) if n.endswith(".txt"))
    for stale in files[:-SNAPSHOT_KEEP]:
        try:
            os.remove(os.path.join(folder, stale))
        except OSError as exc:
            if log:
                log("    快照清理失败：%s（%s）" % (stale, exc))
    return os.path.relpath(path, REPO_ROOT)


# --------------------------------------------------------------------------
# 三种 type 的解析器
# --------------------------------------------------------------------------
def parse_rss(text, source, base_url, log=None):
    items = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        if log:
            log("    RSS 解析失败：%s" % exc)
        return items
    channel = root.find("channel")
    publisher_default = ""
    entries = []
    if channel is not None:
        publisher_default = collapse(channel.findtext("title") or "")
        entries = channel.findall("item")
    if not entries:  # Atom
        ns = {"a": "http://www.w3.org/2005/Atom"}
        entries = root.findall("a:entry", ns)
        if not entries:
            entries = [e for e in root if e.tag.endswith("entry")]
        if publisher_default == "":
            publisher_default = collapse(root.findtext("a:title", default="", namespaces=ns)
                                         or root.findtext("title") or "")
    for entry in entries:
        def pick(*tags):
            for tag in tags:
                el = entry.find(tag)
                if el is None:
                    continue
                if el.text and el.text.strip():
                    return el.text
            return ""
        title = collapse(strip_tags(pick("title")))
        link = collapse(pick("link"))
        if not link:
            for el in entry:
                if el.tag.endswith("link"):
                    href = el.get("href") or (el.text or "")
                    if href.strip():
                        link = href.strip()
                        break
        if not link:
            link = collapse(pick("guid"))
        summary = strip_tags(pick("description", "summary", "content"))
        if summary and summary == title:
            summary = ""
        pub = pick("pubDate", "published", "updated", "{http://purl.org/dc/elements/1.1/}date")
        pub_iso = parse_date(pub)
        if not pub_iso and pub:
            try:
                pub_iso = dt.datetime.strptime(pub.strip()[:25], "%a, %d %b %Y %H:%M:%S").date().isoformat()
            except ValueError:
                pub_iso = ""
        if not title and not link:
            continue
        items.append({
            "title": title,
            "headline_orig": title,
            "excerpt": clip(summary),
            "url": urllib.parse.urljoin(base_url, link) if link else "",
            "publisher": publisher_default or source.get("name", ""),
            "published_at": pub_iso,
            "extra_note": "",
        })
    return items


def parse_sitemap(text, source, base_url, log=None):
    items = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        if log:
            log("    sitemap 解析失败：%s" % exc)
        return items
    def local(tag):
        return tag.split("}")[-1]
    urls = [el for el in root.iter() if local(el.tag) == "url"]
    for el in urls:
        loc = ""
        lastmod = ""
        title = ""
        for child in el:
            name = local(child.tag)
            if name == "loc":
                loc = collapse(child.text or "")
            elif name == "lastmod":
                lastmod = collapse(child.text or "")
            elif name == "title":
                title = collapse(child.text or "")
        if not loc:
            continue
        if not title:
            path = urllib.parse.urlparse(loc).path.rstrip("/").split("/")[-1]
            path = re.sub(r"\.(html?|php|aspx?)$", "", path)
            title = unquote_slug(path)
        items.append({
            "title": title,
            "headline_orig": title,
            "excerpt": "",
            "url": loc,
            "publisher": source.get("name", ""),
            "published_at": parse_date(lastmod),
            "extra_note": "" if not lastmod else "published_at 取 sitemap lastmod",
        })
    return items


def unquote_slug(slug):
    slug = urllib.parse.unquote(slug or "")
    slug = re.sub(r"[-_+]+", " ", slug)
    slug = re.sub(r"\s+", " ", slug).strip()
    return slug[:200]


def parse_html_list(text, source, parse_cfg, base_url, log=None):
    """按 sources.yml 中配置的选择器解析列表页；选择器一项都没配则报错跳过。"""
    items = []
    item_sel = parse_cfg.get("item", "")
    title_sel = parse_cfg.get("title", "")
    link_sel = parse_cfg.get("link", "")
    summary_sel = parse_cfg.get("summary", "")
    date_sel = parse_cfg.get("date", "")
    # 表格型列表（如 WordPress 插件渲染的公告表）无法用 html_mini 表达列选择器，
    # 用 date_index 按列序号取日期：date_cells 选中该行所有单元格，date_index 为 1-based 列号。
    date_cells = parse_cfg.get("date_cells", "td")
    try:
        date_index = int(parse_cfg.get("date_index", 0) or 0)
    except (TypeError, ValueError):
        date_index = 0
    if not item_sel or not link_sel:
        if log:
            log("    解析规则不全（需要 item + link），跳过")
        return items
    root = parse_html(text)
    nodes = [n for n, _ in select(root, item_sel)]
    if log:
        log("    item 选择器命中 %d 个容器" % len(nodes))
    for node in nodes:
        def take(selector):
            if not selector:
                return ""
            found = select(node, selector)
            if not found:
                return ""
            hit, value = found[0]
            if value is None:  # 无 ::text / ::attr 后缀时取节点自身文本
                value = hit.text() if hasattr(hit, "text") else ""
            return collapse(value)
        title = collapse(strip_tags(take(title_sel)))
        href = collapse(take(link_sel))
        if not href:
            # 部分站点把整张卡片本身写成 <a>（如 imigrasi.go.id 的 div 卡片行），
            # 此时 item 自身即链接，优先取自身 href。
            href = collapse(node.attr("href") or "") if hasattr(node, "attr") else ""
        if not href:
            anchors = [n for n, _ in select(node, "a")]
            for a in anchors:
                if a.attr("href"):
                    href = a.attr("href")
                    break
        if not href:
            continue
        url = urllib.parse.urljoin(base_url, href)
        summary = strip_tags(take(summary_sel)) if summary_sel else ""
        if summary and summary == title:
            summary = ""
        date_raw = take(date_sel) if date_sel else ""
        if not date_raw and date_index > 0:
            cells = [n for n, _ in select(node, str(date_cells))]
            idx = date_index - 1
            if 0 <= idx < len(cells):
                date_raw = collapse(cells[idx].text() if hasattr(cells[idx], "text") else "")
        published = parse_date(date_raw)
        if not title:
            anchors = [n.text() for n, _ in select(node, "a")]
            for cand_title in anchors:
                if collapse(cand_title):
                    title = collapse(cand_title)
                    break
        if not title:
            title = unquote_slug(urllib.parse.urlparse(url).path.rstrip("/").split("/")[-1])
        items.append({
            "title": title,
            "headline_orig": title,
            "excerpt": clip(summary),
            "url": url,
            "publisher": source.get("name", ""),
            "published_at": published,
            "extra_note": "" if published else "页面未提供可解析日期",
        })
    return items


# --------------------------------------------------------------------------
# 链接解析（Google News 跳转 → 原始链接）
# --------------------------------------------------------------------------
GOOGLE_HOSTS = ("news.google.com", "news.url.google.com")


def resolve_url(url, timeout=20, log=None):
    """返回 (真实链接, 是否解析成功)。非 Google 跳转直接视为已解析。"""
    if not url:
        return url, False
    host = urllib.parse.urlparse(url).netloc.lower()
    if not any(host.endswith(h) for h in GOOGLE_HOSTS):
        return url, True
    res = http_get(url, timeout=timeout)
    if not res.ok:
        return url, False
    body = res.body
    effective = res.effective_url
    if effective and not any(urllib.parse.urlparse(effective).netloc.lower().endswith(h)
                             for h in GOOGLE_HOSTS):
        return effective, True
    patterns = [
        r'data-n-au="(https?://[^"]+)"',
        r'"canonicalUrl"\s*:\s*"(https?://[^"]+)"',
        r'<a[^>]+href="(https?://(?!news\.google\.com)[^"]+)"',
        r'"url"\s*:\s*"(https?://(?!news\.google\.com)[^"]+)"',
    ]
    for pattern in patterns:
        m = re.search(pattern, body)
        if m:
            return html_lib.unescape(m.group(1)), True
    return url, False


# --------------------------------------------------------------------------
# 候选组装
# --------------------------------------------------------------------------
def build_candidate(raw, source_meta, source_index, cfg, channel, topic_queries,
                    retrieved_at, resolve_hosts=True, log=None):
    title = collapse(raw.get("title") or "")
    url = (raw.get("url") or "").strip()
    if not title and not url:
        return None
    url_resolved = True
    if channel == "google" and url:
        url, url_resolved = resolve_url(url, timeout=cfg.get("timeout_seconds", 20), log=log)
    publisher = collapse(raw.get("publisher") or "")
    src_id = source_meta.get("id", "") if source_meta else ""
    tier = source_meta.get("tier", "") if source_meta else ""
    if not tier:
        matched, matched_by = lookup_source(source_index, publisher, url)
        if matched:
            src_id = src_id or matched.get("id", "")
            tier = matched.get("tier", "")
    excerpt = clip(raw.get("excerpt") or "")
    return {
        "id": make_id(url, title),
        "title": title,
        "headline_orig": collapse(raw.get("headline_orig") or title),
        "excerpt": excerpt,
        "excerpt_len": len(excerpt),
        "url": url,
        "url_resolved": bool(url_resolved),
        "publisher": publisher or (source_meta or {}).get("name", ""),
        "published_at": raw.get("published_at") or "",
        "retrieved_at": retrieved_at,
        "source_id": src_id,
        "source_tier": tier or "none",
        "fetched_via": channel if channel != "google" else "google_news",
        "content_hash": content_hash(excerpt or title),
        "topic_queries": list(topic_queries or []),
        "origin": "live",
    }


def load_pool(path):
    if not os.path.exists(path):
        return [], {}
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    if isinstance(payload, list):
        return payload, {}
    return payload.get("candidates", []), payload


def merge_pool(existing, new_items, stats=None):
    seen_hash = {}
    seen_url = {}
    seen_id = {}
    for c in existing:
        if c.get("content_hash"):
            seen_hash.setdefault(c["content_hash"], c)
        u = norm_url(c.get("url", ""))
        if u:
            seen_url.setdefault(u, c)
        if c.get("id"):
            seen_id.setdefault(c["id"], c)
    added, dup = [], 0
    for item in new_items:
        if not item:
            continue
        h = item.get("content_hash", "")
        u = norm_url(item.get("url", ""))
        if (h and h in seen_hash) or (u and u in seen_url) or (item["id"] and item["id"] in seen_id):
            dup += 1
            # 命中已存在条目时，若旧条目缺发布日期而本次解析到了，则回填（不改变 added/去重口径）。
            # 用于补齐历史上只抓到标题、日期字段为空的老条目（如 my-immi 表格日期补齐后的存量）。
            old = seen_hash.get(h) or seen_url.get(u) if (h or u) else None
            if old is None:
                old = seen_id.get(item["id"])
            if old is not None and not old.get("published_at") and item.get("published_at"):
                old["published_at"] = item["published_at"]
                if stats is not None:
                    stats["date_backfilled"] = stats.get("date_backfilled", 0) + 1
            continue
        if h:
            seen_hash.setdefault(h, item)
        if u:
            seen_url.setdefault(u, item)
        if item["id"]:
            seen_id.setdefault(item["id"], item)
        existing.append(item)
        added.append(item)
    return existing, added, dup


# --------------------------------------------------------------------------
# 通道实现
# --------------------------------------------------------------------------
def google_rss_url(query):
    return ("https://news.google.com/rss/search?q=%s&hl=en-US&gl=US&ceid=US:en"
            % urllib.parse.quote(query))


def run_google_channel(sources, source_index, cfg, min_gap, timeout, retry, cache_dir,
                       cache_ok, out_path, report, limit_items, log, existing=None):
    retrieved_at = iso_now()
    existing = list(existing or [])
    new_items = []
    for query in GOOGLE_QUERIES:
        url = google_rss_url(query)
        log("  [google] %s" % query)
        res = fetch_with_retry(url, timeout=timeout, retry=retry, log=log)
        stat = {"channel": "google", "query": query, "http_status": res.status if res else 0,
                "transport": res.transport if res else "", "attempts": getattr(res, "attempts", 0),
                "items": 0, "excerpt_ok": 0, "url_resolved": 0, "error": ""}
        if not res or not res.ok:
            stat["error"] = (res.error if res else "无响应") or ("HTTP %s" % (res.status if res else 0))
            log("    失败：%s" % stat["error"])
            report["requests"].append(stat)
            time.sleep(min_gap)
            continue
        raws = parse_rss(res.body, {}, url, log=log)
        noise_dropped = 0
        for raw in raws[:MAX_PER_QUERY]:
            blob = normalize_text(raw.get("title", ""))
            if any(n in blob for n in NOISE):
                noise_dropped += 1
                continue
            cand = build_candidate(raw, None, source_index, cfg, "google", [query],
                                  retrieved_at, log=log)
            if cand:
                new_items.append(cand)
        stat["items"] = len(raws)
        stat["noise_dropped"] = noise_dropped
        report["requests"].append(stat)
        time.sleep(min_gap)
    # 池内相似度去重（沿用 P1 口径：标题归一化相似度 0.72）后再与历史池合并
    deduped = dedupe_similar(new_items)
    merged, added, dup = merge_pool(existing, deduped)
    for stat in report["requests"]:
        if stat["channel"] != "google":
            continue
        subset = [c for c in added if c.get("topic_queries") == [stat["query"]]]
        stat["kept"] = len(subset)
        stat["excerpt_ok"] = sum(1 for c in subset if c.get("excerpt"))
        stat["url_resolved"] = sum(1 for c in subset if c.get("url_resolved"))
    report["google"] = {"queries": len(GOOGLE_QUERIES), "raw_total": sum(
        r.get("items", 0) for r in report["requests"] if r["channel"] == "google"),
        "added": len(added), "duplicate_dropped": dup}
    return merged, added


def dedupe_similar(items):
    kept = []
    for item in items:
        norm = normalize_text(item.get("title", ""))
        if any(_ratio(norm, normalize_text(k.get("title", ""))) >= SIM_THRESHOLD for k in kept):
            continue
        kept.append(item)
    return kept


def _ratio(a, b):
    from difflib import SequenceMatcher
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def run_official_channel(sources, source_index, cfg, min_gap_default, timeout_default,
                         retry_default, cache_dir, cache_ok, out_path, report,
                         limit_sources, limit_items, date_min, log, only_ids=None,
                         existing=None, item_cap_default=None):
    retrieved_at = iso_now()
    existing = list(existing or [])
    official = [s for s in sources if s.get("tier") == "official" and s.get("enabled", True)]
    if only_ids:
        official = [s for s in official if s.get("id") in only_ids]
    if limit_sources:
        official = official[:limit_sources]
    new_items = []
    for idx, src in enumerate(official):
        sid = src.get("id", "")
        stype = (src.get("type") or "html").lower()
        target = src.get("channel_url") or src.get("url") or ""
        parse_cfg = src.get("parse") or {}
        parse_status = src.get("parse_status") or ""
        # html/sitemap 源选择器未在 sources.yml 验证配置前不发请求：既不猜测，也不浪费请求
        if stype in ("html", "sitemap") and (parse_status != "verified"
                                            or not (parse_cfg.get("item") and parse_cfg.get("link"))):
            report["requests"].append({
                "channel": "official", "source_id": sid, "name": src.get("name", ""),
                "type": stype, "url": target, "http_status": None, "transport": "",
                "attempts": 0, "items": 0, "kept": 0, "excerpt_ok": 0, "url_resolved": 0,
                "history_preserved": True, "snapshot": "", "parse_status": parse_status or "missing",
                "error": "解析规则未验证（parse_status=%s）：%s"
                         % (parse_status or "缺失", src.get("parse_note") or "未记录原因")})
            log("  [official] %s (%s) 跳过：解析规则未验证" % (sid, stype))
            continue
        gap = float(src.get("min_gap_seconds") or min_gap_default or 0)
        timeout = int(src.get("timeout_seconds") or timeout_default)
        retry = int(src.get("retry") if src.get("retry") is not None else retry_default)
        if idx > 0 and gap > 0:
            time.sleep(gap)
        log("  [official] %s (%s) %s" % (sid, stype, target))
        res = fetch_with_retry(target, timeout=timeout, retry=retry, log=log)
        stat = {"channel": "official", "source_id": sid, "name": src.get("name", ""),
                "type": stype, "url": target, "http_status": res.status if res else 0,
                "transport": res.transport if res else "", "attempts": getattr(res, "attempts", 0),
                "items": 0, "kept": 0, "excerpt_ok": 0, "url_resolved": 0,
                "history_preserved": True, "error": "", "snapshot": "",
                "parse_status": parse_status or "n/a"}
        if not res or not res.ok:
            stat["error"] = (res.error if res else "无响应") or ("HTTP %s" % (res.status if res else 0))
            log("    失败：%s（保留历史，不写入新条目）" % stat["error"])
            report["requests"].append(stat)
            continue
        if cache_ok:
            stat["snapshot"] = write_snapshot(cache_dir, sid, res.body, enabled=True, log=log)
        if stype == "rss":
            raws = parse_rss(res.body, src, target, log=log)
        elif stype == "sitemap":
            raws = parse_sitemap(res.body, src, target, log=log)
        else:
            raws = parse_html_list(res.body, src, parse_cfg, target, log=log)
        stat["items"] = len(raws)
        # 截断修复：先按发布时间从新到旧排序，再取前 N 条。
        # 原先按源返回顺序取前 N，源列表若把新条目排在深处（分类区块/追加式列表），新条目永远进不来。
        raws, order_mode, dated_n, undated_n = sort_raws_by_published(raws)
        stat["order_mode"] = order_mode
        stat["dated_items"] = dated_n
        stat["undated_items"] = undated_n
        # A 方案：单源单次抓取条数上限（默认 10，源级/默认配置可覆盖），防止单源一次灌爆候选池
        item_cap = resolve_item_cap(src, item_cap_default, limit_items)
        stat["max_items_per_run"] = item_cap
        picked = 0
        consumed_end = 0
        for idx, raw in enumerate(raws):
            if item_cap and picked >= item_cap:
                consumed_end = idx
                break
            consumed_end = idx + 1
            cand = build_candidate(raw, src, source_index, cfg, stype if stype != "google_news" else "rss",
                                   [], retrieved_at, log=log)
            if not cand:
                continue
            if date_min and cand.get("published_at") and cand["published_at"] < date_min:
                continue
            new_items.append(cand)
            picked += 1
        stat["picked"] = picked
        dropped = raws[consumed_end:]
        # 被截断丢弃条目里的最新发布时间：用于观察是否仍有新条目被挡在上限之外
        dropped_dates = [r.get("published_at") or "" for r in dropped]
        stat["dropped_items"] = len(dropped)
        stat["dropped_newest_published"] = max([d for d in dropped_dates if d] or [""]) if dropped else ""
        # 达上限且仍有未采用条目 → 记 truncated，报告里可看出被截断的源
        stat["truncated"] = bool(item_cap and picked >= item_cap and len(raws) > consumed_end)
        log("    解析 %d 条（排序=%s），采用 %d 条%s"
            % (len(raws), order_mode, picked,
               ("（已达单源上限 %d 条，其余本轮不采用）" % item_cap) if stat["truncated"] else ""))
        report["requests"].append(stat)
    bf = {}
    merged, added, dup = merge_pool(existing, new_items, stats=bf)
    per_source = {}
    for item in added:
        per_source[item.get("source_id", "")] = per_source.get(item.get("source_id", ""), 0) + 1
    for stat in report["requests"]:
        if stat["channel"] != "official":
            continue
        stat["kept"] = per_source.get(stat["source_id"], 0)
        subset = [c for c in added if c.get("source_id") == stat["source_id"]]
        stat["excerpt_ok"] = sum(1 for c in subset if c.get("excerpt"))
        stat["url_resolved"] = sum(1 for c in subset if c.get("url_resolved"))
        if stat["items"] == 0:
            stat["history_preserved"] = True
    truncated = [{"source_id": s.get("source_id", ""), "items": s.get("items", 0),
                  "picked": s.get("picked", 0), "max_items_per_run": s.get("max_items_per_run"),
                  "order_mode": s.get("order_mode", ""),
                  "dropped_items": s.get("dropped_items", 0),
                  "dropped_newest_published": s.get("dropped_newest_published", "")}
                 for s in report["requests"]
                 if s.get("channel") == "official" and s.get("truncated")]
    official_stats = [s for s in report["requests"] if s.get("channel") == "official"]
    order_modes = {}
    for s in official_stats:
        mode = s.get("order_mode") or "not_fetched"
        order_modes[mode] = order_modes.get(mode, 0) + 1
    # 无时间戳源：排序无从生效，本轮退化为返回顺序（后续可接游标/轮转窗口）
    no_date_sources = [s.get("source_id", "") for s in official_stats
                       if s.get("order_mode") == "raw_order"]
    report["official"] = {"sources_tested": len(official), "added": len(added),
                          "duplicate_dropped": dup,
                          # 去重命中时对存量条目补回缺失的发布日期（不改变 added 口径）
                          "date_backfilled": bf.get("date_backfilled", 0),
                          # A 方案：单源单次抓取条数上限生效情况（默认值 + 被截断的源）
                          "max_items_per_run_default": (int(item_cap_default)
                                                        if item_cap_default is not None
                                                        else DEFAULT_MAX_ITEMS_PER_RUN),
                          "truncated_sources": truncated,
                          "truncated_source_count": len(truncated),
                          # 截断修复：排序策略与实际生效情况
                          "truncate_order": "published_desc",
                          "order_mode_counts": order_modes,
                          "no_date_sources": no_date_sources}
    return merged, added


def migrate_legacy(path, source_index, out_pool, log):
    """把 P1 的标题型 candidates.json 迁到新字段契约（只补字段，不改内容）。"""
    if not os.path.exists(path):
        log("  迁移跳过：%s 不存在" % path)
        return out_pool, 0
    legacy, meta = load_pool(path)
    existing_ids = set(c.get("id", "") for c in out_pool)
    existing_hash = set(c.get("content_hash", "") for c in out_pool if c.get("content_hash"))
    added = 0
    for cand in legacy:
        title = collapse(cand.get("title") or "")
        url = (cand.get("url") or "").strip()
        if not title and not url:
            continue
        cid = make_id(url, title)
        if cid in existing_ids:
            continue
        src, matched_by = lookup_source(source_index, cand.get("source", ""), url)
        tier = (src or {}).get("tier", "")
        host = urllib.parse.urlparse(url).netloc.lower()
        resolved = not any(host.endswith(h) for h in GOOGLE_HOSTS) if host else False
        legacy_excerpt = clip(cand.get("excerpt") or "")
        item = {
            "id": cid,
            "title": title,
            "headline_orig": collapse(cand.get("headline_orig") or title),
            "excerpt": legacy_excerpt,
            "excerpt_len": len(legacy_excerpt),
            "url": url,
            "url_resolved": resolved,
            "publisher": collapse(cand.get("publisher") or cand.get("source") or ""),
            "published_at": (parse_date(cand.get("published_at"))
                             or parse_date(cand.get("date"))
                             or (cand.get("published_at") or cand.get("date") or "")[:10]),
            "retrieved_at": cand.get("retrieved_at") or meta.get("generated_at") or "",
            "source_id": (src or {}).get("id", ""),
            "source_tier": tier or "none",
            "fetched_via": cand.get("fetched_via") or "google_news",
            "content_hash": content_hash(legacy_excerpt or title),
            "topic_queries": [cand.get("query")] if cand.get("query") else [],
            "origin": "legacy",
            "legacy_source": cand.get("source", ""),
            "legacy_matched_by": matched_by,
        }
        if item["content_hash"] in existing_hash:
            continue
        existing_hash.add(item["content_hash"])
        existing_ids.add(cid)
        out_pool.append(item)
        added += 1
    log("  迁移存量候选 %d 条（源文件 %d 条）" % (added, len(legacy)))
    return out_pool, added


def pool_stats(items):
    by_tier = {}
    by_via = {}
    for item in items:
        by_tier[item.get("source_tier", "none")] = by_tier.get(item.get("source_tier", "none"), 0) + 1
        by_via[item.get("fetched_via", "")] = by_via.get(item.get("fetched_via", ""), 0) + 1
    return {
        "total": len(items),
        "with_excerpt": sum(1 for i in items if i.get("excerpt")),
        "url_resolved": sum(1 for i in items if i.get("url_resolved")),
        "by_source_tier": by_tier,
        "by_fetched_via": by_via,
        "by_origin": {k: sum(1 for i in items if (i.get("origin") or "live") == k)
                      for k in set((i.get("origin") or "live") for i in items)},
    }


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="country/updates 候选抓取（P2：摘要 + 真实链接）")
    parser.add_argument("--channel", default="all", choices=["google", "official", "all"])
    parser.add_argument("--out", default=DEFAULT_OUT, help="raw_candidates.json 输出路径")
    parser.add_argument("--sources", default=DEFAULT_SOURCES, help="来源白名单 YAML")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="规则配置（取 timeout 等默认值）")
    parser.add_argument("--cache-dir", default=DEFAULT_CACHE, help="快照根目录")
    parser.add_argument("--migrate", default="", help="把 P1 标题型 candidates.json 迁入新契约")
    parser.add_argument("--limit-sources", type=int, default=0, help="official 通道最多跑几个源")
    parser.add_argument("--source-ids", default="", help="只跑指定 source_id（逗号分隔，用于限量实测）")
    parser.add_argument("--limit-items", type=int, default=0, help="每个源最多取几条")
    parser.add_argument("--min-gap", type=float, default=0.0, help="覆盖默认串行间隔（秒）")
    parser.add_argument("--date-min", default="", help="丢弃早于该日期（YYYY-MM-DD）的条目")
    parser.add_argument("--report", default="", help="抓取报告 JSON 输出路径")
    parser.add_argument("--no-cache", action="store_true", help="不写快照")
    parser.add_argument("--force-cache", action="store_true", help="非 drafts 分支也写快照（谨慎）")
    parser.add_argument("--dry-run", action="store_true", help="只抓取不写文件")
    args = parser.parse_args()

    logs = []
    def log(msg):
        print(msg, flush=True)
        logs.append(msg)

    cfg_all = yaml_subset.load_file(args.sources)
    defaults = cfg_all.get("defaults") or {}
    sources = [s for s in (cfg_all.get("sources") or []) if isinstance(s, dict)]
    rule_cfg = load_config(args.config)
    source_index = build_source_index(args.sources, rule_cfg)
    timeout_default = int(defaults.get("timeout_seconds", 20))
    retry_default = int(defaults.get("retry", 2))
    gap_default = float(args.min_gap or defaults.get("min_gap_seconds", 2) or 0)
    if args.min_gap:
        for src in sources:
            src["min_gap_seconds"] = args.min_gap

    branch = current_branch()
    cache_ok = not args.no_cache
    if cache_ok and branch != "drafts":
        if os.environ.get("GITHUB_ACTIONS") == "true" or args.force_cache:
            log("提示：当前为 detached HEAD（%s），按 drafts 处理快照落盘" % branch)
        else:
            cache_ok = False
            log("提示：当前分支 %r 不是 drafts，跳过快照写入（.cache 属草稿类文件）" % branch)

    report = {"generated_at": iso_now(), "branch": branch, "channel": args.channel,
              "cache_enabled": cache_ok, "requests": [], "logs": logs}

    pool, _ = load_pool(args.out)
    if args.migrate:
        pool, migrated = migrate_legacy(args.migrate, source_index, pool, log)
        report["migrated"] = migrated

    added_all = []
    if args.channel in ("google", "all"):
        pool, added = run_google_channel(sources, source_index, rule_cfg, gap_default,
                                         timeout_default, retry_default, args.cache_dir,
                                         cache_ok, args.out, report, args.limit_items, log,
                                         existing=pool)
        added_all.extend(added)
    if args.channel in ("official", "all"):
        pool, added = run_official_channel(sources, source_index, rule_cfg, gap_default,
                                          timeout_default, retry_default, args.cache_dir,
                                          cache_ok, args.out, report, args.limit_sources,
                                          args.limit_items, args.date_min, log,
                                          existing=pool,
                                          only_ids=[x.strip() for x in args.source_ids.split(",") if x.strip()],
                                          item_cap_default=defaults.get("max_items_per_run"))
        added_all.extend(added)

    report["added"] = len(added_all)
    report["pool"] = pool_stats(pool)
    added_ids = set(id(c) for c in added_all)
    report["pool_before"] = pool_stats([c for c in pool if id(c) not in added_ids])

    if args.dry_run:
        log("dry-run：新增 %d 条，未写文件" % len(added_all))
    else:
        payload = {
            "generated_at": iso_now(),
            "note": ("P2 抓取层产物：每条候选带 headline_orig / excerpt / url_resolved / source_tier / "
                     "content_hash。落 drafts 分支，不进 main。"),
            "schema_version": 2,
            "field_contract": ["id", "title", "headline_orig", "excerpt", "excerpt_len", "url",
                              "url_resolved", "publisher", "published_at", "retrieved_at",
                              "source_id", "source_tier", "fetched_via", "content_hash",
                              "topic_queries"],
            "migrated_from": args.migrate or "",
            "stats": report["pool"],
            "candidates": pool,
        }
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        log("写入 %s（池内 %d 条，本次新增 %d 条）"
            % (os.path.relpath(args.out, REPO_ROOT), len(pool), len(added_all)))

    if args.report:
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        log("抓取报告写入 %s" % os.path.relpath(args.report, REPO_ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
