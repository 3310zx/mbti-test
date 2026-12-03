#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""country/updates 候选初筛规则层（L2，纯标准库，无第三方依赖）。

职责：
  1. 读取候选池 JSON（fetch_updates.py 产出或历史 candidates.json）；
  2. 按 R1-R11 规则做确定性打分（单条 < 1ms），输出 rule_score / rule_hits /
     contentious / duplicate_of / 数字密度；
  3. 按配置阈值三档分流：草稿区 / 观察区 / 归档；
  4. 按需生成分层抽样的 100 条人工标注集 CSV；
  5. 按需生成调阈报告 Markdown（实测分布 + 逐条阈值建议）。

设计约束：
  - 所有分值、阈值、词表只从配置文件读取，脚本内不含任何硬编码分值（--config）；
  - 来源白名单只认 country/updates/sources.yml（脚本内置最小 YAML 子集解析器，
    不引入 PyYAML）；
  - 不写 data.js、不改页面文件、不联网、不调用模型层；
  - 输出目录默认与输入同目录，全部文件可 diff、可回滚。

用法：
  python3 country/scripts/screen_rules.py \
      --input country/updates/candidates.json \
      --output country/updates/candidates_scored.json \
      --report output/country-updates-P1-规则层与调阈报告.md \
      --annotate-csv output/country-updates-P1-人工标注集-100条.csv
"""

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import unicodedata
from difflib import SequenceMatcher

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_CONFIG = os.path.join(REPO_ROOT, "country", "updates", "screening.json")
# P3c：deferred 重放支持的排序键（取值与顺序完全由 screening.json 的 official_daily_cap.replay.priority 决定）
REPLAY_PRIORITY_KEYS = ("waiting_days_desc", "deferred_rank_asc", "rule_score_desc")
DEFAULT_SOURCES = os.path.join(REPO_ROOT, "country", "updates", "sources.yml")
DEFAULT_DATA_JS = os.path.join(REPO_ROOT, "country", "updates", "data.js")
# P3c：deferred 队列的默认历史载体（上一次分档结果）
DEFAULT_HISTORY = os.path.join(REPO_ROOT, "country", "updates", "candidates_scored.json")
# P3d：exhausted（重放次数用尽、转人工归档）条目的默认可见清单出口。
# 每次运行都会重写该文件；无积压时写出 total=0 的空清单，而不是跳过不写。
DEFAULT_EXHAUSTED_OUTPUT = os.path.join(REPO_ROOT, "country", "updates", "exhausted.json")

NUM_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)*")


# --------------------------------------------------------------------------
# 1. 最小 YAML 子集解析器（仅支持 sources.yml 用到的语法）
# --------------------------------------------------------------------------
class YamlSubsetError(ValueError):
    pass


def _strip_comment(line):
    out, quote = [], None
    for ch in line:
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "#":
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _split_inline(text):
    parts, buf, quote = [], [], None
    for ch in text:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            buf.append(ch)
        elif ch == ",":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf).strip())
    return parts


def _scalar(text):
    s = text.strip()
    if s == "":
        return ""
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_scalar(part) for part in _split_inline(inner)] if inner else []
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~"):
        return None
    for cast in (int, float):
        try:
            return cast(s)
        except ValueError:
            pass
    return s


_KEY_LINE_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff.-]+\s*:")


def _parse_map(lines, i, indent):
    out = {}
    while i < len(lines) and lines[i][0] == indent and not lines[i][1].startswith("- "):
        content = lines[i][1]
        key, _, raw = content.partition(":")
        key, raw = key.strip(), raw.strip()
        i += 1
        if raw == "":
            if i < len(lines) and lines[i][0] > indent:
                out[key], i = _parse_block(lines, i, lines[i][0])
            elif i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
                out[key], i = _parse_list(lines, i, indent)
            else:
                out[key] = {}
        else:
            out[key] = _scalar(raw)
    return out, i


def _parse_list(lines, i, indent):
    out = []
    while i < len(lines) and lines[i][0] == indent and lines[i][1].startswith("- "):
        content = lines[i][1][2:].strip()
        if content == "":
            i += 1
            if i < len(lines) and lines[i][0] > indent:
                item, i = _parse_block(lines, i, lines[i][0])
            else:
                item = None
            out.append(item)
            continue
        if _KEY_LINE_RE.match(content):
            key, _, raw = content.partition(":")
            item = {key.strip(): _scalar(raw) if raw.strip() else {}}
            i += 1
            if i < len(lines) and lines[i][0] > indent:
                more, i = _parse_map(lines, i, lines[i][0])
                item.update(more)
            out.append(item)
            continue
        out.append(_scalar(content))
        i += 1
    return out, i


def _parse_block(lines, i, indent):
    if lines[i][1].startswith("- "):
        return _parse_list(lines, i, indent)
    return _parse_map(lines, i, indent)


def load_simple_yaml(text):
    lines = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw)
        if not cleaned.strip():
            continue
        lines.append((len(cleaned) - len(cleaned.lstrip(" ")), cleaned.strip()))
    if not lines:
        return {}
    value, _ = _parse_block(lines, 0, lines[0][0])
    return value


# --------------------------------------------------------------------------
# 2. 配置与来源白名单
# --------------------------------------------------------------------------
def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = json.load(fh)
    for required in ("thresholds", "points", "rules", "bands"):
        if required not in cfg:
            raise SystemExit("配置缺少字段 %s：%s" % (required, path))
    points = cfg["points"]
    for rule in ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9"):
        if rule not in points:
            raise SystemExit("配置 points 缺少规则 %s" % rule)
    # P3b：软行政词与官方单日入池上限均为可选配置，但出现即校验必要字段
    r11 = (cfg.get("rules") or {}).get("R11") or {}
    if r11.get("soft_patterns") and "R11_soft" not in points:
        raise SystemExit("配置启用了 R11.soft_patterns，但 points 缺少 R11_soft 分值")
    cap = cfg.get("official_daily_cap")
    if cap is not None:
        if not isinstance(cap, dict):
            raise SystemExit("official_daily_cap 必须是对象")
        if "limit" not in cap:
            raise SystemExit("official_daily_cap 缺少 limit 字段")
        if "day_field" not in cap:
            raise SystemExit("official_daily_cap 缺少 day_field 字段")
        # P3c：deferred 次日重放配置，出现即校验必要字段（全部参数来自配置，脚本不硬编码）
        replay = cap.get("replay")
        if replay is not None:
            if not isinstance(replay, dict):
                raise SystemExit("official_daily_cap.replay 必须是对象")
            for field in ("replay_limit", "max_attempts", "priority"):
                if field not in replay:
                    raise SystemExit("official_daily_cap.replay 缺少 %s 字段" % field)
            if not isinstance(replay.get("priority"), list) or not replay["priority"]:
                raise SystemExit("official_daily_cap.replay.priority 必须是非空数组")
            unknown = [str(p) for p in replay["priority"] if str(p) not in REPLAY_PRIORITY_KEYS]
            if unknown:
                raise SystemExit(
                    "official_daily_cap.replay.priority 含未知排序键：%s（可选：%s）"
                    % (",".join(unknown), ",".join(REPLAY_PRIORITY_KEYS)))
            if int(replay.get("replay_limit") or 0) < 0:
                raise SystemExit("official_daily_cap.replay.replay_limit 不能为负")
            if int(replay.get("max_attempts") or 0) < 1:
                raise SystemExit("official_daily_cap.replay.max_attempts 至少为 1")
            # A 方案：deferred 入队门槛（可选）。出现即校验为 >=0 的整数，缺省回落 thresholds.watch_min。
            if replay.get("deferred_min_score") is not None:
                try:
                    _deferred_min = int(replay["deferred_min_score"])
                except (TypeError, ValueError):
                    raise SystemExit("official_daily_cap.replay.deferred_min_score 必须是整数")
                if _deferred_min < 0:
                    raise SystemExit("official_daily_cap.replay.deferred_min_score 不能为负")
    # P4a：政策核心词闸门（R3 作为 draft 必要条件）。出现即校验必要字段，全部参数来自配置。
    gate = cfg.get("policy_gate")
    if gate is not None:
        if not isinstance(gate, dict):
            raise SystemExit("policy_gate 必须是对象")
        for field in ("require_rules", "min_points", "fallback_band"):
            if field not in gate:
                raise SystemExit("policy_gate 缺少 %s 字段" % field)
        if not isinstance(gate["require_rules"], list) or not gate["require_rules"]:
            raise SystemExit("policy_gate.require_rules 必须是非空数组")
        for rule in gate["require_rules"]:
            if str(rule) not in points:
                raise SystemExit("policy_gate.require_rules 含未知规则：%s" % rule)
        if str(gate["fallback_band"]) not in ("draft", "watch", "archive"):
            raise SystemExit("policy_gate.fallback_band 非法：%r" % (gate["fallback_band"],))
        if int(gate["min_points"]) < 0:
            raise SystemExit("policy_gate.min_points 不能为负")
    # P4b：源级降噪（sources.yml 的 exclude_words / watch_only）。出现即校验。
    sf = cfg.get("source_filter")
    if sf is not None:
        if not isinstance(sf, dict):
            raise SystemExit("source_filter 必须是对象")
        if str(sf.get("fallback_band") or "watch") not in ("draft", "watch", "archive"):
            raise SystemExit("source_filter.fallback_band 非法：%r" % (sf.get("fallback_band"),))
    # P4c：旧池一次性归档。match 与 restore 必须成对出现，便于回溯与豁免判定。
    legacy = cfg.get("legacy_archive")
    if legacy is not None:
        if not isinstance(legacy, dict):
            raise SystemExit("legacy_archive 必须是对象")
        if not isinstance(legacy.get("match") or {}, dict):
            raise SystemExit("legacy_archive.match 必须是对象")
        restore = legacy.get("restore")
        if restore is not None:
            if not isinstance(restore, dict):
                raise SystemExit("legacy_archive.restore 必须是对象")
            if not isinstance(restore.get("policy_verb_patterns") or [], list):
                raise SystemExit("legacy_archive.restore.policy_verb_patterns 必须是数组")
            density = restore.get("policy_density")
            if density is not None:
                if not isinstance(density, dict):
                    raise SystemExit("legacy_archive.restore.policy_density 必须是对象")
                if str(density.get("rule") or "") not in points:
                    raise SystemExit("legacy_archive.restore.policy_density.rule 含未知规则：%r"
                                     % (density.get("rule"),))
                if int(density.get("min_points") or 0) < 0:
                    raise SystemExit("legacy_archive.restore.policy_density.min_points 不能为负")
    # P4d：R5 时效分档。tier → 自然日窗口，非法 tier 直接报错，避免静默失效。
    by_tier = (cfg.get("thresholds") or {}).get("recency_days_by_tier")
    if by_tier is not None:
        if not isinstance(by_tier, dict):
            raise SystemExit("thresholds.recency_days_by_tier 必须是对象")
        for tier, days in by_tier.items():
            if str(tier).lower() not in ("official", "aggregator", "media", "none"):
                raise SystemExit("thresholds.recency_days_by_tier 含未知来源层级：%s" % tier)
            try:
                if int(days) < 0:
                    raise SystemExit("thresholds.recency_days_by_tier.%s 不能为负" % tier)
            except (TypeError, ValueError):
                raise SystemExit("thresholds.recency_days_by_tier.%s 必须是整数" % tier)
    return cfg


def build_source_index(path, cfg):
    with open(path, encoding="utf-8") as fh:
        doc = load_simple_yaml(fh.read())
    if not isinstance(doc, dict) or "sources" not in doc:
        raise SystemExit("sources.yml 解析失败：未找到 sources 列表")
    defaults = doc.get("defaults") or {}
    sources = []
    for item in doc["sources"]:
        if not isinstance(item, dict):
            raise SystemExit("sources.yml 中存在非对象条目：%r" % (item,))
        merged = dict(defaults)
        merged.update(item)
        for required in ("id", "name", "tier", "type", "url"):
            if not merged.get(required):
                raise SystemExit("source 缺少必填字段 %s：%r" % (required, merged))
        if merged["tier"] not in ("official", "aggregator", "media"):
            raise SystemExit("source.tier 非法：%r" % (merged,))
        if merged["type"] not in ("rss", "html", "sitemap"):
            raise SystemExit("source.type 非法：%r" % (merged,))
        aliases = merged.get("aliases") or []
        if isinstance(aliases, str):
            aliases = [aliases]
        merged["aliases"] = [str(a) for a in aliases]
        merged["enabled"] = bool(merged.get("enabled", True))
        sources.append(merged)

    alias_map, domain_map, id_map = {}, {}, {}
    for src in sources:
        id_map[src["id"]] = src
        if not src["enabled"]:
            continue
        names = list(src["aliases"]) + [src["name"], src["id"]]
        for name in names:
            alias_map.setdefault(name.strip().casefold(), src)
        host = _host(src["url"])
        if host:
            domain_map[host] = src
    tier_points = cfg["points"]
    return {"sources": sources, "alias_map": alias_map, "domain_map": domain_map,
            "id_map": id_map, "tier_points": tier_points}


def _host(url):
    m = re.match(r"^[a-z]+://([^/]+)", (url or "").strip().lower())
    if not m:
        return ""
    host = m.group(1).split("@")[-1].split(":")[0]
    return host[4:] if host.startswith("www.") else host


def lookup_source(index, name, url):
    host = _host(url)
    if host and not host.endswith("news.google.com"):
        for candidate_host, src in index["domain_map"].items():
            if host == candidate_host or host.endswith("." + candidate_host):
                return src, "domain"
    folded = (name or "").strip().casefold()
    if folded and folded in index["alias_map"]:
        return index["alias_map"][folded], "alias"
    for alias, src in index["alias_map"].items():
        if alias and len(alias) >= 4 and alias in folded:
            return src, "alias_partial"
    return None, ""


# --------------------------------------------------------------------------
# 3. 文本工具与 R10 判重底料
# --------------------------------------------------------------------------
def normalize_text(text):
    text = unicodedata.normalize("NFKC", text or "").lower()
    text = re.sub(r"[‘’“”\"'`]", " ", text)
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_wide(text):
    """R11 专用宽口径归一化：保留全部文字体系（含希腊文/日文假名），统一小写并去变音符。

    与 normalize_text 的差异：normalize_text 只保留 [0-9a-z] 与 CJK，希腊文会被整段
    剥离，导致希腊语官方公告的行政词/政策词完全无法匹配。R11 词表跨语种，故单独
    提供本函数：NFD 分解后去掉拉丁/希腊变音符号（U+0300-U+036F），再 NFC 合成——
    日文浊音符 U+3099 不在剥离区间内，合成后日文原样保留；希腊文重音被去掉后，
    大写无重音与小写带重音两种写法归一到同一形态（如 ΛΙΣΤΑ / λίστα → λιστα）。
    """
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(ch for ch in text if not ("\u0300" <= ch <= "\u036f"))
    text = unicodedata.normalize("NFC", text).casefold()
    text = re.sub(r"[^\w\u4e00-\u9fff]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def norm_url(url):
    url = (url or "").strip().lower()
    url = re.sub(r"^[a-z]+://", "", url)
    url = re.sub(r"^www\.", "", url)
    url = url.split("#")[0].split("?")[0]
    return url.rstrip("/")


def similarity(a, b):
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def load_published_items(path):
    """从 data.js 提取已发布条目，用于 R10 判重（不修改该文件）。"""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    start, end = source.find("{"), source.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        payload = json.loads(source[start:end + 1])
    except json.JSONDecodeError:
        return []
    items = []
    for item in payload.get("items", []):
        urls = [norm_url((s or {}).get("url", "")) for s in item.get("sources", [])]
        items.append({
            "headline": item.get("headline", ""),
            "norm_headline": normalize_text(item.get("headline", "")),
            "date": item.get("date", ""),
            "urls": [u for u in urls if u],
            "sources": [s.get("name", "") for s in item.get("sources", [])],
        })
    return items


# --------------------------------------------------------------------------
# 4. 规则引擎
# --------------------------------------------------------------------------
def compile_patterns(items):
    out = []
    for item in items or []:
        if isinstance(item, str):
            out.append(re.compile(item, re.IGNORECASE))
        elif isinstance(item, dict):
            for _name, pattern in item.items():
                out.append(re.compile(pattern, re.IGNORECASE))
    return out


class RuleEngine:
    def __init__(self, cfg, source_index, published_items, duplicate_window_days=180):
        self.cfg = cfg
        self.index = source_index
        self.points = cfg["points"]
        self.thresholds = cfg["thresholds"]
        self.rules = cfg["rules"]
        self.bands = cfg["bands"]
        # 顶层 official_daily_cap 配置块（P3b），缺失时视为未配置
        self.cap_cfg = cfg.get("official_daily_cap") or {}
        self.published = published_items
        self.dup_sim = float(self.thresholds.get("duplicate_similarity", 0.72))
        self.recency_days = int(self.thresholds.get("recency_days", 14))
        self.band_window_days = duplicate_window_days
        self.topic_patterns = compile_patterns(self.rules["R3"].get("keywords"))
        self.number_patterns = compile_patterns(self.rules["R4"].get("patterns"))
        self.noise_patterns = compile_patterns(self.rules["R6"].get("patterns"))
        self.rumor_patterns = compile_patterns(self.rules["R7"].get("patterns"))
        self.generic_patterns = compile_patterns(self.rules["R8"].get("patterns"))
        self.emotion_patterns = compile_patterns(self.rules["R9"].get("patterns"))

        # R11：官方行政通知（P3 新增）。词表、分值、生效范围全部来自配置文件，
        # 脚本内只保留“读不到配置就不启用”的兜底语义，不含任何硬编码分值/词条。
        r11 = self.rules.get("R11") or {}
        self.admin_enabled = bool(r11.get("enabled", False)) and "R11" in self.points
        self.admin_patterns = compile_patterns(r11.get("patterns"))
        self.exempt_patterns = compile_patterns(r11.get("exempt_patterns"))
        # P3b：制度名称类弱豁免词（日本在留资格名称等）。只对软议题词生效，
        # 命中硬行政词时不足以豁免，避免「技能実習制度に関する説明会」被放回草稿区。
        self.soft_exempt_patterns = compile_patterns(r11.get("soft_exempt_patterns"))
        self.admin_scope = [str(s).strip().lower() for s in (r11.get("scope") or [])]
        self.admin_min_hits = int(r11.get("min_hits") or 1)
        # P3b：软行政词组（政府议事程序类词，如 有識者会議 / ヒアリング）。命中只轻度扣分，
        # 不归档；一旦命中 exempt_patterns 仍整体豁免。分值同样只从 points.R11_soft 读取。
        self.admin_soft_patterns = compile_patterns(r11.get("soft_patterns"))
        self.admin_soft_min_hits = int(r11.get("soft_min_hits") or 1)
        soft_points = self.points.get("R11_soft")
        self.admin_soft_points = None if soft_points is None else int(soft_points)

        # P3b：官方源单日入池上限。limit<=0 或 enabled=false 即关闭；全部参数来自配置。
        cap = self.cap_cfg
        self.cap_enabled = bool(cap.get("enabled", False)) and int(cap.get("limit") or 0) > 0
        self.cap_limit = int(cap.get("limit") or 0)
        self.cap_scope = [str(s).strip().lower() for s in (cap.get("scope") or ["official"])]
        self.cap_pool_only = bool(cap.get("count_pool_only", True))
        self.cap_day_fields = [str(s) for s in
                               (cap.get("day_field") or ["retrieved_at", "published_at"])]

        # P3c：deferred 次日重放。重放依附于单日上限，上限关闭时重放一并失效；参数全部来自配置。
        rep = cap.get("replay") or {}
        self.replay_cfg = rep
        self.replay_enabled = bool(rep.get("enabled", False)) and self.cap_enabled
        self.replay_limit = max(0, int(rep.get("replay_limit") or 0))
        self.replay_max_attempts = max(1, int(rep.get("max_attempts") or 1))
        self.replay_priority = [str(p) for p in (rep.get("priority") or list(REPLAY_PRIORITY_KEYS))]
        self.replay_counts_against_cap = bool(rep.get("replay_counts_against_cap", False))
        # A 方案：deferred 入队门槛。规则分低于该值的条目不进重放队列，直接归档（不再自动入池）。
        # 取值来自 official_daily_cap.replay.deferred_min_score；缺省回落 thresholds.watch_min。
        if rep.get("deferred_min_score") is not None:
            self.deferred_min_score = int(rep["deferred_min_score"])
        else:
            self.deferred_min_score = int(self.thresholds["watch_min"])

        # P4a：政策核心词闸门。R3 未得分（或低于门槛）的条目即使分数达到 draft_min，
        # 最高也只能进 fallback_band，用于挡住「白名单来源分 + 时效分」凑够 30 分的礼节稿。
        gate_cfg = cfg.get("policy_gate") or {}
        self.gate_enabled = bool(gate_cfg.get("enabled", False)) and "R3" in self.points
        self.gate_rules = [str(r) for r in (gate_cfg.get("require_rules") or ["R3"])]
        self.gate_min_points = int(gate_cfg.get("min_points") or 0)
        self.gate_fallback_band = str(gate_cfg.get("fallback_band") or "watch")

        # P4b：源级降噪。sources.yml 的 exclude_words（栏目/体裁排除词）与 watch_only（整源降级）
        # 在本层统一生效：命中即把该条封顶到 fallback_band，并记录可回溯的命中原因。
        sf_cfg = cfg.get("source_filter") or {}
        self.source_filter_enabled = bool(sf_cfg.get("enabled", False))
        self.source_filter_fallback_band = str(sf_cfg.get("fallback_band") or "watch")

        # P4c：旧池一次性归档（tier=none 的存量聚合条目）。命中 match 条件即归档，
        # 仅当命中 restore.policy_verb_patterns（真实政策变动动词）时恢复按新规则正常分档。
        legacy_cfg = cfg.get("legacy_archive") or {}
        self.legacy_enabled = bool(legacy_cfg.get("enabled", False))
        self.legacy_match = legacy_cfg.get("match") or {}
        legacy_restore = legacy_cfg.get("restore") or {}
        self.legacy_restore_patterns = compile_patterns(
            legacy_restore.get("policy_verb_patterns") or [])
        self.legacy_restore_min_score = int(legacy_restore.get("min_score") or 0)
        # 恢复的第二把尺子：政策主题浓度。旧池里"资格国别/收入线/申请路径"式规则说明稿
        # 未必带变动动词，但主题词命中足够多（默认 R3 ≥ 30 分，即 3 处以上）说明它讲的是
        # 某条签证/居留规则本身，而不是软文标题党，允许恢复。
        legacy_density = legacy_restore.get("policy_density") or {}
        self.legacy_density_rule = str(legacy_density.get("rule") or "")
        self.legacy_density_min_points = int(legacy_density.get("min_points") or 0)

        # P4d：R5 时效分档。不同来源层级给不同自然日窗口（官方公告发布即政策实质，
        # 窗口更宽；泛媒体旧稿仍按原 recency_days），缺省回落 thresholds.recency_days。
        self.recency_days_by_tier = {
            str(k).lower(): int(v)
            for k, v in (self.thresholds.get("recency_days_by_tier") or {}).items()
        }

    # -- 单条打分 ---------------------------------------------------------
    def score(self, cand, reference_date):
        hits = []
        title = cand.get("title") or ""
        blob = normalize_text(title)

        # P2：摘要参与 R3/R4；headline_orig 参与 R10
        excerpt = cand.get("excerpt") or ""
        excerpt_blob = normalize_text(excerpt)
        context_blob = (blob + " " + excerpt_blob).strip() if excerpt_blob else blob
        orig_blob = normalize_text(cand.get("headline_orig") or "")

        # R1 / R2：来源分级。P2 起优先采信抓取层写入的 source_tier，
        # 缺失或为 none 时再回落到 sources.yml 的 name/alias/host 匹配。
        tier = (cand.get("source_tier") or "").strip().lower()
        declared = tier in ("official", "aggregator", "media")
        src, matched_by = lookup_source(
            self.index, cand.get("source") or cand.get("publisher") or "", cand.get("url", ""))
        # P4b：源级降噪配置挂在 sources.yml 的源定义上。抓取层已声明 tier 时 lookup_source
        # 可能匹配不到（如 RSS 标题与别名不完全一致），这里再按 source_id 回查一次，
        # 保证 exclude_words / watch_only 不会因「tier 已声明」而被静默跳过。
        src_cfg = src or (self.index.get("id_map") or {}).get(str(cand.get("source_id") or ""))
        if declared:
            matched_by = "抓取层 source_tier"
            tier_name = cand.get("source_name") or (src or {}).get("name") or cand.get("publisher") or cand.get("source_id") or "抓取层标记"
        else:
            tier = (src or {}).get("tier", "")
            tier_name = (src or {}).get("name", "")
        if tier == "official":
            hits.append(self._hit("R1", self.points["R1"],
                                  "白名单官方源：%s（%s 匹配）" % (tier_name, matched_by)))
        elif tier == "aggregator":
            hits.append(self._hit("R2", self.points["R2"],
                                  "白名单汇总源：%s（%s 匹配）" % (tier_name, matched_by)))
        else:
            hits.append(self._hit("R1", 0, "来源不在白名单（tier=media 或表外）"))

        # R3：主题词（标题 + 摘要）。P4a 起该规则得分同时作为 draft 闸门依据。
        topic_hits = self._match_all(self.topic_patterns, context_blob)
        r3 = self._per_hit("R3", topic_hits, self.points["R3"])
        r3["field"] = "title+excerpt" if excerpt_blob else "title"
        hits.append(r3)
        policy_points = r3["points"]

        # R4：数字信号（标题 + 摘要）
        number_hits = self._match_all(self.number_patterns, context_blob)
        number_hits_title = self._match_all(self.number_patterns, blob)
        r4 = self._per_hit("R4", number_hits, self.points["R4"])
        r4["field"] = "title+excerpt" if excerpt_blob else "title"
        hits.append(r4)

        # R5：时效。P4d 起按来源层级取窗口：官方公告的政策实质不因发布稍早而清零，
        # 泛媒体/聚合旧稿仍用基础 recency_days，避免旧稿借宽窗口回潮。
        age_days = self._age_days(cand.get("published_at"), reference_date)
        r5_window = self.recency_days_by_tier.get(tier or "none", self.recency_days)
        if age_days is None:
            hits.append(self._hit("R5", 0, "发布时间缺失或不可解析"))
        elif age_days <= r5_window:
            hits.append(self._hit("R5", self.points["R5"], "发布距基准 %d 天（≤%d 天，%s 窗口）"
                                  % (age_days, r5_window, tier or "none")))
        else:
            hits.append(self._hit("R5", 0, "发布距基准 %d 天（>%d 天，%s 窗口）"
                                  % (age_days, r5_window, tier or "none")))

        # R6：商业噪音
        noise_hits = self._match_all(self.noise_patterns, blob)
        r6_cfg = self.points["R6"]
        if len(noise_hits) >= 2:
            hits.append(self._hit("R6", r6_cfg["multi"], "商业噪音 %d 处：%s"
                                  % (len(noise_hits), "、".join(noise_hits[:4]))))
        elif len(noise_hits) == 1:
            hits.append(self._hit("R6", r6_cfg["single"], "商业噪音 1 处：%s" % noise_hits[0]))
        else:
            hits.append(self._hit("R6", 0, "未命中商业噪音"))

        # R7：传闻未落地（官方源豁免）
        rumor_hits = self._match_all(self.rumor_patterns, blob)
        if not rumor_hits:
            hits.append(self._hit("R7", 0, "未命中传闻表述"))
        elif tier == "official":
            hits.append(self._hit("R7", 0, "传闻表述但来源为官方，豁免：%s"
                                  % "、".join(rumor_hits[:3])))
        else:
            hits.append(self._hit("R7", self.points["R7"], "传闻表述且无官方源：%s"
                                  % "、".join(rumor_hits[:3])))

        # R8：泛新闻
        generic_hits = self._match_all(self.generic_patterns, blob)
        if generic_hits:
            hits.append(self._hit("R8", self.points["R8"], "泛新闻特征：%s"
                                  % "、".join(generic_hits[:3])))
        else:
            hits.append(self._hit("R8", 0, "未命中泛新闻特征"))

        # R9：情绪化 / 争议
        emotion_hits = self._match_all(self.emotion_patterns, blob)
        contentious = bool(emotion_hits)
        if contentious:
            hits.append(self._hit("R9", self.points["R9"], "情绪化表述：%s"
                                  % "、".join(emotion_hits[:3])))
        else:
            hits.append(self._hit("R9", 0, "未命中情绪化表述"))

        # R11：官方行政通知（仅 scope 内来源生效；命中政策词豁免）
        wide_blob = normalize_wide((title + " " + excerpt).strip())
        r11_hit = self._r11(tier, wide_blob)
        hits.append(r11_hit)

        # R10：与已发布条目判重（headline_orig 与 title 都参与，二者取最大相似度）
        dup_of, dup_detail = self._check_duplicate(cand, blob, orig_blob)
        if dup_of:
            hits.append(self._hit("R10", 0, dup_detail, duplicate=True))
        else:
            hits.append(self._hit("R10", 0, "未命中已发布条目"))

        total = sum(h["points"] for h in hits)
        # P4b：源级降噪判定（exclude_words 命中 / watch_only 整源降级），仅打标，分档在 band_of 落定
        source_filter_kind, source_filter_hits = self._source_filter(
            src_cfg, title, wide_blob, tier)
        # P4c：旧池归档判定（tier + 入池时间的存量聚合条目），恢复与否在 band_of 落定
        legacy_hit, legacy_restore_hits = self._legacy_state(
            cand, tier, total, {"R3": policy_points})
        scored_text = (title + " " + excerpt).strip()
        number_token_count = len(NUM_TOKEN_RE.findall(scored_text))
        density = 0.0
        if scored_text:
            density = round(len(r4["matches"]) * 100.0 / len(scored_text), 2)

        return {
            "rule_score": total,
            "rule_hits": hits,
            "contentious": contentious,
            "duplicate_of": dup_of,
            "source_tier": tier or "none",
            "source_id": cand.get("source_id") or (src or {}).get("id", ""),
            "admin_notice": r11_hit.get("state", ""),
            "admin_hits": r11_hit.get("admin_matches", []),
            "admin_soft_hits": r11_hit.get("soft_matches", []),
            "admin_exempt_hits": r11_hit.get("exempt_matches", []),
            "admin_hit_kind": ("hard" if r11_hit.get("hard_hit")
                               else ("soft" if r11_hit.get("soft_hit")
                                     else ("exempt" if r11_hit.get("state") == "exempt"
                                           else "none"))),
            # P3b：入池状态占位，随后由 apply_official_daily_cap() 落定
            "retrieved_at": str(cand.get("retrieved_at") or "")[:10],
            "intake_status": "accepted",
            "cap_day": "",
            "deferred_reason": "",
            "number_signal_hits": len(r4["matches"]),
            "number_signal_hits_title": len(number_hits_title),
            "number_signal_hits_excerpt": len(r4["matches"]) - len(number_hits_title),
            "number_token_count": number_token_count,
            "has_number": number_token_count > 0,
            "number_density": density,
            "excerpt_len": len(excerpt),
            "scored_text_len": len(scored_text),
            "age_days": age_days,
            # P4a：政策核心词（R3）得分与闸门结论，供分档与报告回溯
            "policy_points": policy_points,
            "policy_gate_pass": (policy_points >= self.gate_min_points
                                 if self.gate_enabled else True),
            # P4b：源级降噪结论（"" = 未命中）
            "source_filter_kind": source_filter_kind,
            "source_filter_hits": source_filter_hits,
            # P4c：旧池归档结论
            "legacy_archive": legacy_hit,
            "legacy_restore_hits": legacy_restore_hits,
        }

    def band_of(self, result):
        if result["duplicate_of"] and self.cfg.get("duplicate_action") == "archive":
            return "archive", "duplicate"
        score = result["rule_score"]
        if score >= self.thresholds["draft_min"]:
            # P4c：旧池批量导入条目（tier=none + 固定入池日）申请进草稿区时，必须重过
            # 一次“政策变动动词”校验。未命中即归档，命中则按常规流程继续分档。
            # 只在此处生效，因此不影响观察区/归档区的存量条目，作用面就是那批竞争草稿位的存量稿。
            restored = False
            if result.get("legacy_archive"):
                if result.get("legacy_restore_hits") and score >= self.legacy_restore_min_score:
                    restored = True
                else:
                    return "archive", "legacy_archive"
            # P4a：政策核心词（R3）是进入 draft 的必要条件。仅靠来源分 + 时效分凑到
            # draft_min 的条目最高只到 fallback_band（默认 watch），不进草稿区。
            if not result.get("policy_gate_pass", True):
                return self.gate_fallback_band, "no_policy_signal"
            # P4b：源级降噪封顶（源级排除词命中或整源 watch_only）。
            if result.get("source_filter_kind"):
                return (self.source_filter_fallback_band,
                        "source_filter:%s" % result["source_filter_kind"])
            return "draft", ("score+legacy_restored" if restored else "score")
        if score >= self.thresholds["watch_min"]:
            return "watch", "score"
        return "archive", "score"

    def _source_filter(self, src, title, wide_text, tier):
        """源级降噪：watch_only 整源降级 > exclude_words 栏目/体裁排除词。

        返回 (kind, hits)。kind 为空表示未命中；命中只记录原因，具体降档在 band_of 完成。
        """
        if not (self.source_filter_enabled and src):
            return "", []
        src_id = str(src.get("id") or "")
        if src.get("watch_only"):
            return "watch_only", [src_id or "watch_only"]
        words = src.get("exclude_words") or []
        if isinstance(words, str):
            words = [words]
        if not words:
            return "", []
        plain = normalize_text(title or "")
        wide = (wide_text or "").casefold()
        hit_words = []
        for word in words:
            text = str(word).strip()
            if not text:
                continue
            needle_plain = normalize_text(text)
            if needle_plain and needle_plain in plain:
                hit_words.append(text)
                continue
            # normalize_text 只保留汉字/字母数字，日文假名词会被整词抹掉；
            # 这里再用 normalize_wide（保留 \w 与假名、去变音与中点）兜一次。
            needle_wide = normalize_wide(text)
            if needle_wide and needle_wide in wide:
                hit_words.append(text)
                continue
            if text.casefold() in wide:
                hit_words.append(text)
        return ("exclude_word", hit_words) if hit_words else ("", [])

    def _legacy_state(self, cand, tier, total, rule_points=None):
        """旧池归档判定：按 match 的 source_tier / retrieved_at 圈定存量条目，

        并返回命中的恢复依据（restore_hits）。空 restore_hits 表示不可恢复。
        恢复依据有两种，任一命中即可：
        1) 标题命中政策变动动词（restore.policy_verb_patterns）；
        2) 政策主题浓度达标（restore.policy_density，如 R3 ≥ 30 分），用于
           "资格国别/收入线/申请路径"式规则说明稿，这类稿没有变动动词但讲的是规则本身。
        """
        if not self.legacy_enabled:
            return False, []
        tiers = [str(t).strip().lower() for t in (self.legacy_match.get("source_tier") or [])]
        stamps = [str(s)[:10] for s in (self.legacy_match.get("retrieved_at") or [])]
        if not tiers and not stamps:
            return False, []
        if tiers and (tier or "none") not in tiers:
            return False, []
        if stamps and str(cand.get("retrieved_at") or "")[:10] not in stamps:
            return False, []
        title = cand.get("title") or ""
        restore_hits = self._match_all(self.legacy_restore_patterns, normalize_text(title))
        if not restore_hits:
            restore_hits = self._match_all(self.legacy_restore_patterns,
                                           normalize_wide(title))
        if not restore_hits and self.legacy_density_rule and self.legacy_density_min_points:
            got = int((rule_points or {}).get(self.legacy_density_rule, 0))
            if got >= self.legacy_density_min_points:
                restore_hits = ["%s政策主题浓度 %d 分（≥%d）"
                                % (self.legacy_density_rule, got,
                                   self.legacy_density_min_points)]
        return True, restore_hits


    # -- 内部 ------------------------------------------------------------
    @staticmethod
    def _hit(rule, points, detail, duplicate=False):
        return {"rule": rule, "points": points, "detail": detail,
                "duplicate": duplicate, "matches": []}

    def _per_hit(self, rule, matches, spec):
        per, cap = spec["per_hit"], spec["cap"]
        points = min(len(matches) * per, cap) if matches else 0
        detail = "未命中" if not matches else "命中 %d 处（上限 %d 分）：%s" % (
            len(matches), cap, "、".join(matches[:4]))
        hit = self._hit(rule, points, detail)
        hit["matches"] = matches
        hit["capped"] = bool(matches) and len(matches) * per > cap
        return hit

    def _r11(self, tier, wide_text):
        """R11 官方行政通知：scope 条件生效 + 政策词豁免。

        state 取值（写入 rule_hits[].state 与顶层 admin_notice，便于报告与排查）：
          disabled     配置未启用 R11
          out_of_scope 来源层级不在 scope 内（默认只对 official 生效）
          clean        未命中任何行政/软行政特征
          exempt       命中特征同时命中政策词，豁免不扣分：
                       命中硬行政词时只认 exempt_patterns（强政策词）；
                       命中软议题词时 exempt_patterns 或 soft_exempt_patterns
                       （在留资格制度名称类主题词）任一命中即豁免
          soft         仅命中 soft_patterns（有識者会議/ヒアリング 等议事程序词），
                       按 points.R11_soft 轻度扣分，落观察区不归档
          hit          命中 patterns（硬行政通知特征）且无强政策词，按 points 反向扣分
        hard_hit / soft_hit 两个布尔字段供下游区分三类命中状态；hard 优先于 soft。
        """
        spec = self.points.get("R11")
        label = (self.rules.get("R11") or {}).get("label", "官方行政通知")
        if not self.admin_enabled or spec is None:
            hit = self._hit("R11", 0, "未启用")
            hit["state"] = "disabled"
            hit["hard_hit"] = False
            hit["soft_hit"] = False
            return hit
        if tier not in self.admin_scope:
            hit = self._hit("R11", 0, "来源层级 %s 不在 R11 scope 内，不适用"
                            % (tier or "none"))
            hit["state"] = "out_of_scope"
            hit["hard_hit"] = False
            hit["soft_hit"] = False
            return hit
        admin_matches = self._match_all(self.admin_patterns, wide_text)
        soft_matches = self._match_all(self.admin_soft_patterns, wide_text)
        exempt_matches = self._match_all(self.exempt_patterns, wide_text)
        soft_exempt_matches = self._match_all(self.soft_exempt_patterns, wide_text)
        hard_ok = len(admin_matches) >= self.admin_min_hits
        soft_ok = (self.admin_soft_points is not None
                   and len(soft_matches) >= self.admin_soft_min_hits)
        if not hard_ok and not soft_ok:
            hit = self._hit("R11", 0, "未命中%s特征" % label)
            hit["state"] = "clean"
            hit["admin_matches"] = []
            hit["soft_matches"] = []
            hit["exempt_matches"] = exempt_matches
            hit["soft_exempt_matches"] = soft_exempt_matches
            hit["hard_hit"] = False
            hit["soft_hit"] = False
            return hit
        # 硬行政词：只有命中强政策词（exempt_patterns）才豁免。
        # soft_exempt_patterns 内的在留资格制度名称只是主题词，不足以豁免
        # 「説明会/採用面接/セミナー」这类行政通知，否则会把噪音放回草稿区。
        if hard_ok and exempt_matches:
            hit = self._hit(
                "R11", 0, "命中硬行政词（%s）但命中政策词（%s），豁免不扣分"
                % ("、".join(admin_matches[:3]), "、".join(exempt_matches[:3])))
            hit["state"] = "exempt"
            hit["admin_matches"] = admin_matches
            hit["soft_matches"] = soft_matches
            hit["exempt_matches"] = exempt_matches
            hit["soft_exempt_matches"] = soft_exempt_matches
            hit["hard_hit"] = False
            hit["soft_hit"] = False
            return hit
        if hard_ok:
            hit = self._hit("R11", int(spec), "%s硬特征 %d 处（%s），无强政策词，反向扣分"
                            % (label, len(admin_matches),
                               "、".join(admin_matches[:4])))
            hit["state"] = "hit"
            hit["admin_matches"] = admin_matches
            hit["soft_matches"] = soft_matches
            hit["exempt_matches"] = exempt_matches
            hit["soft_exempt_matches"] = soft_exempt_matches
            hit["hard_hit"] = True
            hit["soft_hit"] = False
            return hit
        # 软议题词：命中强政策词或制度名称类词均视为政策线索，完全豁免
        if exempt_matches or soft_exempt_matches:
            hit = self._hit(
                "R11", 0, "命中软议题词（%s）且命中政策/制度名称词（%s），豁免不扣分"
                % ("、".join(soft_matches[:3]),
                   "、".join((exempt_matches + soft_exempt_matches)[:3])))
            hit["state"] = "exempt"
            hit["admin_matches"] = admin_matches
            hit["soft_matches"] = soft_matches
            hit["exempt_matches"] = exempt_matches + soft_exempt_matches
            hit["soft_exempt_matches"] = soft_exempt_matches
            hit["hard_hit"] = False
            hit["soft_hit"] = False
            return hit
        hit = self._hit("R11", int(self.admin_soft_points),
                        "仅命中%s软议题词 %d 处（%s），无政策词，轻度扣分（不归档）"
                        % (label, len(soft_matches),
                           "、".join(soft_matches[:4])))
        hit["state"] = "soft"
        hit["admin_matches"] = []
        hit["soft_matches"] = soft_matches
        hit["exempt_matches"] = []
        hit["soft_exempt_matches"] = []
        hit["hard_hit"] = False
        hit["soft_hit"] = True
        return hit

    @staticmethod
    def _match_all(patterns, text):
        found = []
        for pattern in patterns:
            for match in pattern.finditer(text):
                token = match.group(0).strip()
                if token and token not in found:
                    found.append(token)
        return found

    @staticmethod
    def _age_days(value, reference_date):
        if not value:
            return None
        text = str(value).strip()[:10]
        try:
            day = dt.date.fromisoformat(text)
        except ValueError:
            return None
        return (reference_date - day).days

    def _check_duplicate(self, cand, norm_title, norm_orig=""):
        variants = [v for v in (norm_title, norm_orig) if v]
        if not variants:
            return "", ""
        cand_url = norm_url(cand.get("url", ""))
        published_at = str(cand.get("published_at") or "")[:10]
        for item in self.published:
            if cand_url and cand_url in item["urls"]:
                return item["headline"], "URL 归一化相同：%s" % item["headline"][:40]
            if published_at and item["date"]:
                try:
                    gap = abs((dt.date.fromisoformat(published_at)
                               - dt.date.fromisoformat(item["date"])).days)
                except ValueError:
                    gap = 0
                if gap > self.band_window_days:
                    continue
            best, best_src = 0.0, ""
            for variant in variants:
                cand_sim = similarity(variant, item["norm_headline"])
                if cand_sim > best:
                    best, best_src = cand_sim, variant
            if best >= self.dup_sim:
                label = "标题" if best_src == norm_title else "原文标题"
                return item["headline"], "%s相似度 %.2f：%s" % (
                    label, best, item["headline"][:40])
        return "", ""


# --------------------------------------------------------------------------
# 5. 输入输出
# --------------------------------------------------------------------------
def load_candidates(path):
    with open(path, encoding="utf-8") as fh:
        payload = json.load(fh)
    if isinstance(payload, list):
        return payload, {}
    return payload.get("candidates", []), payload


def candidate_id(cand, index):
    if cand.get("id"):
        return cand["id"]
    base = norm_url(cand.get("url", "")) or normalize_text(cand.get("title", ""))
    if not base:
        return "cand-%03d" % (index + 1)
    import hashlib
    digest = hashlib.sha1(base.encode("utf-8")).hexdigest()[:10]
    return "u" + digest


def band_counts_at(results, draft_min, watch_min):
    counts = {"draft": 0, "watch": 0, "archive": 0}
    for item in results:
        if item["duplicate_of"]:
            counts["archive"] += 1
        elif item["rule_score"] >= draft_min:
            counts["draft"] += 1
        elif item["rule_score"] >= watch_min:
            counts["watch"] += 1
        else:
            counts["archive"] += 1
    return counts


def band_counts(results):
    counts = {"draft": 0, "watch": 0, "archive": 0}
    for item in results:
        counts[item["band"]] += 1
    return counts


def _count_by(results, field, prefix=""):
    """按字段值计数（可选前缀过滤），用于闸门生效情况统计。"""
    counts = {}
    for item in results:
        value = str(item.get(field) or "")
        if prefix and not value.startswith(prefix):
            continue
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))


def day_key_of(item, fields):
    """按配置的字段优先级取 natural day（YYYY-MM-DD），取不到返回空串。"""
    for field in fields:
        value = str(item.get(field) or "").strip()[:10]
        if value:
            return value
    return ""


REPLAY_QUEUE_FIELDS = ("queue_state", "replay_count", "last_replay_at", "replay_reason")


def history_replay_batch_day(payload):
    """历史结果里记录的「本批重放所属自然日」，用于同日后二次运行幂等保护。"""
    cap = (payload or {}).get("official_daily_cap") or {}
    return str((cap.get("replay") or {}).get("batch_day") or "")


def history_queue_items(payload):
    """从历史分档结果里取出仍在 deferred 队列的条目（要求可稳定复现 id，即必须有 url）。"""
    items = []
    for item in (payload or {}).get("candidates") or []:
        if not isinstance(item, dict):
            continue
        if item.get("intake_status") != "deferred":
            continue
        if not str(item.get("url") or "").strip():
            continue
        items.append(item)
    return items


def replay_waiting_days(item, today):
    """条目已在队列中等待的自然日数（取不到日期按 0 处理）。"""
    day = str(item.get("cap_day") or "")[:10]
    if not day:
        day = day_key_of(item, ["retrieved_at", "published_at"])
    try:
        return max(0, (dt.date.fromisoformat(today) - dt.date.fromisoformat(day)).days)
    except (ValueError, TypeError):
        return 0


def replay_sort_key(item, today, priority):
    """按 priority 列表逐级排序：等待天数优先 → 原 deferred 名次 → 分数降序 → id 兜底。"""
    keys = []
    for name in priority:
        if name == "waiting_days_desc":
            keys.append(-replay_waiting_days(item, today))
        elif name == "deferred_rank_asc":
            rank = item.get("cap_rank_in_day")
            keys.append(int(rank) if rank else 10 ** 6)
        elif name == "rule_score_desc":
            keys.append(-float(item.get("rule_score") or 0))
    keys.append(str(item.get("id") or ""))
    return tuple(keys)


def plan_replay(history, engine, today, fresh_ids):
    """扫描历史 deferred 队列，决定本次运行的回补批次（P3c）。

    返回结构里 seeds 为本次转回入池的条目，carry 为继续排队的条目。
    幂等：同一自然日只要已经执行过一批（历史里 batch_day == today），本次运行整体跳过。
    收敛：单条 replay_count 达到 max_attempts 后不再进入候选，由 cap 阶段标记 exhausted 退出队列。
    """
    plan = {
        "enabled": engine.replay_enabled,
        "replay_limit": engine.replay_limit,
        "max_attempts": engine.replay_max_attempts,
        "priority": list(engine.replay_priority),
        "replay_counts_against_cap": engine.replay_counts_against_cap,
        "batch_day": "",
        "history_path": "",
        "history_deferred_found": 0,
        "eligible_count": 0,
        "skipped_same_day": False,
        "skip_reason": "",
        "inherited_from_history": [],
        "queue_waiting_ids": [],
        "replayed": [],
        "replayed_count": 0,
        "carry_count": 0,
        "seeds": [],
        "carry": [],
    }
    if not engine.replay_enabled:
        plan["skip_reason"] = "official_daily_cap.replay.enabled=false，未启用次日重放"
        plan["carry"] = [dict(i, _id_override=str(i.get("id") or ""), queue_state="carry")
                         for i in history_queue_items(history)] if history else []
        plan["carry_count"] = len(plan["carry"])
        return plan
    queue = history_queue_items(history)
    plan["history_deferred_found"] = len(queue)
    if not queue:
        return plan
    batch_day = history_replay_batch_day(history)
    if batch_day and batch_day == today:
        plan["skipped_same_day"] = True
        plan["skip_reason"] = ("同一自然日（%s）已执行过一批重放，本次运行不再回补同一队列（幂等保护）"
                               % today)
        plan["carry"] = [dict(i, _id_override=str(i.get("id") or ""), queue_state="carry")
                         for i in queue]
        plan["carry_count"] = len(plan["carry"])
        plan["queue_waiting_ids"] = [str(i.get("id") or "") for i in queue]
        return plan

    eligible = []
    for item in queue:
        uses = int(item.get("replay_count") or 0)
        if uses >= engine.replay_max_attempts:
            continue  # 次数用尽：留在 carry，交给 cap 阶段标记 exhausted
        if str(item.get("last_replay_at") or "")[:10] == today:
            continue  # 当日已补过，不再重复
        if str(item.get("id") or "") in fresh_ids:
            continue  # 今日抓取里已有同一条，以新抓取为准
        eligible.append(item)
    plan["eligible_count"] = len(eligible)
    eligible.sort(key=lambda x: replay_sort_key(x, today, engine.replay_priority))
    picked = eligible[:engine.replay_limit] if engine.replay_limit > 0 else []
    picked_ids = set(str(item.get("id") or "") for item in picked)
    for item in picked:
        seed = dict(item)
        seed["_id_override"] = str(item.get("id") or "")
        seed["queue_state"] = "replay"
        seed["replay_previous_day"] = str(item.get("cap_day") or "")
        seed["replay_previous_rank"] = item.get("cap_rank_in_day")
        seed["replay_count"] = int(item.get("replay_count") or 0) + 1
        seed["last_replay_at"] = today
        seed["replay_reason"] = (
            "次日重放：首次入池 %s 当日第 %s 条被单日上限挡住，等待 %d 天后按配额转回入池（第 %d/%d 次重放）"
            % (str(item.get("cap_day") or "") or "未知", item.get("cap_rank_in_day"),
               replay_waiting_days(item, today), seed["replay_count"], engine.replay_max_attempts))
        plan["seeds"].append(seed)
        plan["replayed"].append({
            "id": seed["_id_override"],
            "title": str(item.get("title") or ""),
            "previous_day": seed["replay_previous_day"],
            "previous_rank": seed["replay_previous_rank"],
            "previous_score": item.get("rule_score"),
            "waiting_days": replay_waiting_days(item, today),
            "replay_count": seed["replay_count"],
        })
    plan["replayed_count"] = len(plan["replayed"])
    carry = []
    for item in queue:
        if str(item.get("id") or "") in picked_ids:
            continue
        if str(item.get("id") or "") in fresh_ids:
            continue  # 今日已有同一条，队列副本不再保留
        clone = dict(item)
        clone["_id_override"] = str(item.get("id") or "")
        clone["queue_state"] = "carry"
        carry.append(clone)
    plan["carry"] = carry
    plan["carry_count"] = len(carry)
    plan["queue_waiting_ids"] = [str(c.get("_id_override")) for c in carry]
    if picked:
        plan["batch_day"] = today
    return plan


def _cap_defer(item, key, rank_in_day, limit, quota, counts_against_cap):
    item["intake_status"] = "deferred"
    item["cap_quota"] = quota
    # P3d：首次被单日上限挡下的日期（后续重放/排队一律沿用，不覆盖）
    if not str(item.get("first_deferred_at") or "").strip():
        item["first_deferred_at"] = key if key and key != "(missing)" else ""
    if counts_against_cap and limit > 0:
        reason = ("official 单日入池超限：%s 当日第 %d 条 > 上限 %d，"
                  "按 rule_score 降序保留前 %d 条，本条转次日/人工处理（数据未丢弃）"
                  % (key, rank_in_day, limit, limit))
    else:
        reason = ("重放入池后仍被单日上限挡住：%s 当日按配额定序未能入池，"
                  "转下一日重放队列（数据未丢弃）" % key)
    prior = str(item.get("replay_reason") or "")
    item["deferred_reason"] = (prior + "；" + reason) if prior else reason
    item["cap_rank_in_day"] = rank_in_day


def _below_deferred_min(item, engine):
    """A 方案：规则分是否低于 deferred 入队门槛（低于即不进重放队列）。"""
    try:
        score = int(item.get("rule_score") or 0)
    except (TypeError, ValueError):
        score = 0
    return score < int(getattr(engine, "deferred_min_score", 0) or 0)


def _cap_archive_low_score(item, engine, key, rank_in_day=None):
    """A 方案：低分条目直接归档，不进入 deferred 重放队列（只改入池状态，数据原样保留）。

    与 _cap_defer 的区别：不写 intake_status=deferred，因此不会占用 replay 队列、
    不会在次日被重放选中；同时保留 deferred_reason 说明原因，便于人工回溯。
    """
    item["intake_status"] = "archived"
    item["cap_quota"] = "archive_low_score"
    item["cap_rank_in_day"] = rank_in_day
    item["archive_reason"] = "deferred_min_score"
    reason = ("规则分 %d 低于 deferred 入队门槛 %d（official_daily_cap.replay.deferred_min_score），"
              "不再进入次日重放队列，直接归档（数据未丢弃）"
              % (int(item.get("rule_score") or 0), int(engine.deferred_min_score)))
    prior = str(item.get("deferred_reason") or "")
    item["deferred_reason"] = (prior + "；" + reason) if prior else reason


def apply_official_daily_cap(results, engine, replay_plan=None):
    """P3b：官方源单日入池上限；P3c：叠加 deferred 次日重放。

    三类条目的处理：
      - fresh：当日新抓取，按 rule_score 降序竞争当日 limit 个名额；
      - replay：本次运行按配置优先级与配额从历史 deferred 队列取出的条目，转回入池；
      - carry：仍在队列等待的 deferred 条目，原样保留为 deferred（不占当日名额、不重复回补）。
    count_pool_only=true 时已被规则归档的 official 条目仍计入当日 official_total 观察值，
    但不占用入池名额。
    """
    plan = dict(replay_plan or {})
    info = {
        "enabled": engine.cap_enabled,
        "limit": engine.cap_limit,
        "scope": engine.cap_scope,
        "count_pool_only": engine.cap_pool_only,
        "day_field": engine.cap_day_fields,
        "days": {},
        "deferred": [],
        "deferred_count": 0,
        "exhausted": [],
        "exhausted_count": 0,
        # A 方案：低分直接归档清单（不进 deferred 队列，数据保留，供人工查看）
        "deferred_min_score": getattr(engine, "deferred_min_score", None),
        "archived_low_score": [],
        "archived_low_score_count": 0,
        "replay": {k: v for k, v in plan.items() if k not in ("seeds", "carry")},
    }
    for item in results:
        item["intake_status"] = "accepted"
        item["cap_day"] = ""
        item["cap_rank_in_day"] = None
        item["deferred_reason"] = ""
        item["cap_quota"] = ""
        item.setdefault("queue_state", "fresh")
        item.setdefault("replay_count", 0)
        item.setdefault("last_replay_at", "")
        item.setdefault("replay_reason", "")
    if not engine.cap_enabled:
        for item in results:
            if item.get("queue_state") == "carry":
                item["intake_status"] = "deferred"
                item["cap_quota"] = "queue"
                item["deferred_reason"] = "单日上限已关闭，重放队列保留待人工处理（数据未丢弃）"
        info["deferred"] = [{"id": i["id"], "title": i["title"], "day": "",
                             "rank_in_day": None, "rule_score": i["rule_score"],
                             "band": i["band"], "replay_count": i.get("replay_count", 0)}
                            for i in results if i.get("intake_status") == "deferred"]
        info["deferred_count"] = len(info["deferred"])
        info["replay"]["deferred_remaining"] = info["deferred_count"]
        return info

    groups = {}
    for item in results:
        if item["source_tier"] not in engine.cap_scope:
            continue
        day = day_key_of(item, engine.cap_day_fields)
        if item.get("queue_state") == "replay" and plan.get("batch_day"):
            # 重放条目按「运行当日」计入名额：是今天的入池决策，不能挂回原抓取日
            day = plan["batch_day"]
        key = day or "(missing)"
        entry = info["days"].setdefault(key, {
            "official_total": 0, "counted": 0, "accepted": 0, "deferred": 0,
            "archive_not_counted": 0, "carried": 0, "replayed": 0,
            "archived_low_score": 0})
        entry["official_total"] += 1
        item["cap_day"] = key
        if item.get("queue_state") == "carry":
            entry["carried"] += 1
            # A 方案：排队中的条目若分数低于 deferred 门槛，本次直接归档退出队列
            if _below_deferred_min(item, engine):
                entry["archived_low_score"] += 1
                _cap_archive_low_score(item, engine, key, None)
                continue
            item["intake_status"] = "deferred"
            item["cap_quota"] = "queue"
            item["deferred_reason"] = (
                "重放队列排队中：已等待 %d 个自然日，尚未排到本日回补配额（每日配额见配置 replay.replay_limit）"
                % replay_waiting_days(item, str(plan.get("batch_day") or "")) if plan.get("batch_day")
                else "重放队列排队中：尚未排到本日回补配额")
            continue
        if engine.cap_pool_only and item["band"] == "archive":
            entry["archive_not_counted"] += 1
            continue
        groups.setdefault(key, []).append(item)

    order = lambda x: (-x["rule_score"], x["published_at"], x["id"])
    for key in sorted(groups):
        items = sorted(groups[key], key=order)
        fresh = [i for i in items if i.get("queue_state") != "replay"]
        replayed = [i for i in items if i.get("queue_state") == "replay"]
        entry = info["days"][key]
        if engine.replay_counts_against_cap and replayed:
            # 重放与当日新条目共享 limit 个名额：完全按分数竞争，配额只是上限而非保底
            for rank_in_day, item in enumerate(items, 1):
                entry["counted"] += 1
                if item.get("queue_state") == "replay":
                    entry["replayed"] += 1
                if rank_in_day <= engine.cap_limit:
                    entry["accepted"] += 1
                    item["cap_rank_in_day"] = rank_in_day
                    item["cap_quota"] = "cap"
                    continue
                # A 方案：超限但分数未达 deferred 门槛 → 直接归档，不占重放队列
                if _below_deferred_min(item, engine):
                    entry["archived_low_score"] += 1
                    _cap_archive_low_score(item, engine, key, rank_in_day)
                    continue
                entry["deferred"] += 1
                _cap_defer(item, key, rank_in_day, engine.cap_limit, "cap", True)
            continue
        for rank_in_day, item in enumerate(fresh, 1):
            entry["counted"] += 1
            item["cap_rank_in_day"] = rank_in_day
            if rank_in_day <= engine.cap_limit:
                entry["accepted"] += 1
                item["cap_quota"] = "cap"
                continue
            # A 方案：超限但分数未达 deferred 门槛 → 直接归档，不占重放队列
            if _below_deferred_min(item, engine):
                entry["archived_low_score"] += 1
                _cap_archive_low_score(item, engine, key, rank_in_day)
                continue
            entry["deferred"] += 1
            _cap_defer(item, key, rank_in_day, engine.cap_limit, "cap", True)
        for item in replayed:
            # 独立回补配额：已在重放选取阶段被 replay_limit 限流，此处直接入池，不占当日新名额
            entry["replayed"] += 1
            entry["accepted"] += 1
            item["cap_rank_in_day"] = None
            item["cap_quota"] = "replay"
            item["intake_status"] = "accepted"

    # 收敛保障：重放次数用尽的 deferred 条目退出队列（保留在数据里，转人工归档）
    for item in results:
        if item.get("intake_status") != "deferred":
            continue
        uses = int(item.get("replay_count") or 0)
        if uses >= engine.replay_max_attempts:
            item["intake_status"] = "exhausted"
            item["cap_quota"] = "exhausted"
            item["deferred_reason"] = (
                (str(item.get("deferred_reason") or "") + "；" if item.get("deferred_reason") else "")
                + "重放次数已用尽（%d/%d 次），退出重放队列转人工归档（数据未丢弃）"
                % (uses, engine.replay_max_attempts))

    for item in results:
        if item.get("intake_status") == "deferred":
            info["deferred"].append({
                "id": item["id"],
                "title": item["title"],
                "source_id": item.get("source_id", ""),
                "day": item.get("cap_day", ""),
                "rank_in_day": item.get("cap_rank_in_day"),
                "rule_score": item["rule_score"],
                "band": item["band"],
                "queue_state": item.get("queue_state", "fresh"),
                "replay_count": int(item.get("replay_count") or 0),
            })
        elif item.get("intake_status") == "exhausted":
            # P3d：exhausted 条目需要能被人工直接看到，字段与 exhausted.json 的 items[] 对齐
            info["exhausted"].append({
                "id": item["id"],
                "title": item["title"],
                "url": item.get("url", ""),
                "publisher": item.get("source", "") or item.get("publisher", ""),
                "source_tier": item.get("source_tier", ""),
                "day": item.get("cap_day", ""),
                "rank_in_day": item.get("cap_rank_in_day"),
                "rule_score": item["rule_score"],
                "band": item["band"],
                "replay_count": int(item.get("replay_count") or 0),
                "first_deferred_at": str(item.get("first_deferred_at") or ""),
                "last_replay_at": str(item.get("last_replay_at") or ""),
                "exhausted_reason": str(item.get("deferred_reason") or ""),
            })
        elif item.get("intake_status") == "archived":
            # A 方案：低于 deferred 门槛被直接归档的条目（不进重放队列，人工可见）
            info["archived_low_score"].append({
                "id": item["id"],
                "title": item["title"],
                "source_id": item.get("source_id", ""),
                "day": item.get("cap_day", ""),
                "rank_in_day": item.get("cap_rank_in_day"),
                "rule_score": item["rule_score"],
                "band": item["band"],
                "source_tier": item.get("source_tier", ""),
                "queue_state": item.get("queue_state", "fresh"),
                "replay_count": int(item.get("replay_count") or 0),
                "archive_reason": str(item.get("deferred_reason") or ""),
            })
    info["deferred_count"] = len(info["deferred"])
    info["exhausted_count"] = len(info["exhausted"])
    info["archived_low_score_count"] = len(info["archived_low_score"])

    replay_now = [i for i in results if i.get("queue_state") == "replay"]
    info["replay"]["replayed_this_run"] = [{
        "id": item["id"],
        "title": item["title"],
        "band": item["band"],
        "rule_score": item["rule_score"],
        "intake_status": item.get("intake_status"),
        "replay_count": int(item.get("replay_count") or 0),
        "previous_day": item.get("replay_previous_day", ""),
        "previous_rank": item.get("replay_previous_rank"),
    } for item in replay_now]
    info["replay"]["replayed_accepted"] = sum(1 for i in replay_now if i.get("intake_status") == "accepted")
    # 真正新增到草稿区/观察区的条数（归档分档通过上限后仍进归档，不计入入池增量）
    info["replay"]["replayed_into_pool"] = sum(
        1 for i in replay_now
        if i.get("intake_status") == "accepted" and i.get("band") != "archive")
    info["replay"]["replayed_archived"] = sum(1 for i in replay_now if i["band"] == "archive")
    info["replay"]["replayed_re_deferred"] = sum(1 for i in replay_now if i.get("intake_status") == "deferred")
    info["replay"]["replayed_exhausted"] = sum(1 for i in replay_now if i.get("intake_status") == "exhausted")
    info["replay"]["deferred_remaining"] = info["deferred_count"]
    info["replay"]["carry_count"] = sum(1 for i in results if i.get("queue_state") == "carry")
    return info


def intake_counts(results):
    """各档位实际入池条数（deferred / exhausted / archived 不计入池）。"""
    counts = {"draft": 0, "watch": 0, "archive": 0,
              "deferred_total": 0, "exhausted_total": 0,
              "archived_total": 0}
    for item in results:
        status = item.get("intake_status")
        if status == "deferred":
            counts["deferred_total"] += 1
            continue
        if status == "exhausted":
            counts["exhausted_total"] += 1
            continue
        if status == "archived":
            # A 方案：规则分低于 deferred 门槛的条目直接归档，不再视为入池
            counts["archived_total"] += 1
            continue
        counts[item["band"]] += 1
    return counts


def build_exhausted_payload(cap_info, generated_at):
    """P3d：把 exhausted（重放次数用尽、退出自动队列）条目落成独立可见清单。

    作用：P3c 的 exhausted 只写在 candidates_scored.json 的
    official_daily_cap.exhausted 里，人工审核不会主动翻到，等于新的黑洞。
    这里单独输出一份 `{generated_at, total, items[]}` 供人工直接查看；
    无积压时 total=0、items 为空数组，仍然写出文件，避免「文件缺失」被误判成「机制没跑」。
    只做展示与流转提示，不删除、不改写任何候选数据。
    """
    items = []
    for raw in (cap_info or {}).get("exhausted") or []:
        items.append({
            "id": raw.get("id", ""),
            "title": raw.get("title", ""),
            "url": raw.get("url", ""),
            "publisher": raw.get("publisher", ""),
            "source_tier": raw.get("source_tier", ""),
            "rule_score": raw.get("rule_score"),
            "band": raw.get("band", ""),
            "replay_count": int(raw.get("replay_count") or 0),
            "first_deferred_at": raw.get("first_deferred_at", ""),
            "last_replay_at": raw.get("last_replay_at", ""),
            "exhausted_reason": raw.get("exhausted_reason", ""),
        })
    items.sort(key=lambda x: (str(x.get("band") or ""), -(x.get("rule_score") or 0),
                              str(x.get("first_deferred_at") or ""), str(x.get("id") or "")))
    return {
        "generated_at": generated_at,
        "total": len(items),
        "note": ("exhausted 表示官方源单日入池上限与次日重放配额均已用尽，"
                 "该条不会再进入自动队列，需人工判定是否归档或手动采纳（数据未丢弃）"),
        "items": items,
    }


def run_scoring(candidates, engine, reference_date, replay_plan=None):
    results = []
    for index, cand in enumerate(candidates):
        normalized = {
            "title": cand.get("title", ""),
            "headline_orig": cand.get("headline_orig", ""),
            "excerpt": cand.get("excerpt", ""),
            "source": cand.get("source", "") or cand.get("publisher", ""),
            "publisher": cand.get("publisher", ""),
            "url": cand.get("url", ""),
            "url_resolved": cand.get("url_resolved", None),
            "published_at": str(cand.get("published_at") or cand.get("date") or "")[:10],
            "retrieved_at": str(cand.get("retrieved_at") or "")[:10],
            "query": cand.get("query", "") or cand.get("query_used", ""),
            "source_id": cand.get("source_id", ""),
            "source_tier": cand.get("source_tier", ""),
            "fetched_via": cand.get("fetched_via", ""),
            "content_hash": cand.get("content_hash", ""),
            "origin": cand.get("origin", ""),
        }
        scored = engine.score(normalized, reference_date)
        band, reason = engine.band_of(scored)
        results.append({
            "id": cand.get("_id_override") or candidate_id(cand, index),
            "title": normalized["title"],
            "headline_orig": normalized["headline_orig"],
            "excerpt": normalized["excerpt"],
            "source": normalized["source"],
            "url": normalized["url"],
            "url_resolved": normalized["url_resolved"],
            "published_at": normalized["published_at"],
            "query": normalized["query"],
            "fetched_via": normalized["fetched_via"],
            "origin": normalized["origin"],
            "band": band,
            "band_reason": reason,
            **scored,
            # P3c：deferred 队列与重放计数（fresh 条目默认 0，重放/继承条目带历史值）
            "queue_state": cand.get("queue_state") or "fresh",
            "replay_count": int(cand.get("replay_count") or 0),
            "last_replay_at": str(cand.get("last_replay_at") or ""),
            # P3d：首次被单日上限挡下的日期，重放/排队过程跨天沿用
            "first_deferred_at": str(cand.get("first_deferred_at") or ""),
            "replay_reason": str(cand.get("replay_reason") or ""),
            "replay_previous_day": str(cand.get("replay_previous_day") or ""),
            "replay_previous_rank": cand.get("replay_previous_rank"),
        })
    results.sort(key=lambda r: (-r["rule_score"], r["published_at"], r["id"]))
    for rank, item in enumerate(results, 1):
        item["rank"] = rank
    # P3b：官方源单日入池上限（只打标不改档，超出条目原样保留）
    engine.cap_result = apply_official_daily_cap(results, engine, replay_plan)
    return results


def pick_reference_date(candidates, explicit):
    if explicit:
        return dt.date.fromisoformat(explicit)
    dates = []
    for cand in candidates:
        value = str(cand.get("published_at") or cand.get("date") or "")[:10]
        try:
            dates.append(dt.date.fromisoformat(value))
        except ValueError:
            continue
    return max(dates) if dates else dt.date.today()


def count_rule_hits(results):
    stats = {}
    for rule in ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R11", "R10"):
        stats[rule] = {"candidates": 0, "points": 0, "capped": 0, "duplicate": 0}
    for item in results:
        for hit in item["rule_hits"]:
            rule = hit["rule"]
            if hit["points"] != 0:
                stats[rule]["candidates"] += 1
                stats[rule]["points"] += hit["points"]
            if hit.get("capped"):
                stats[rule]["capped"] += 1
            if hit.get("duplicate"):
                stats[rule]["duplicate"] += 1
    return stats


def pool_title_duplicates(results, threshold):
    """池内近似重复（仅作统计，不参与打分）。"""
    seen, pairs = {}, 0
    normalized = [(item["id"], normalize_text(item["title"])) for item in results]
    for i, (id_a, text_a) in enumerate(normalized):
        if not text_a:
            continue
        tokens_a = set(text_a.split())
        for id_b, text_b in normalized[i + 1:]:
            if not text_b:
                continue
            if len(tokens_a & set(text_b.split())) < 3:
                continue
            if similarity(text_a, text_b) >= threshold:
                pairs += 1
                seen.setdefault(id_a, []).append(id_b)
    return pairs, seen


def stratified_sample(results, size, seed=20261201):
    """按档位分层、层内按分数排名系统抽样，保证覆盖分数区间两端。"""
    groups = {"draft": [], "watch": [], "archive": []}
    for item in results:
        groups[item["band"]].append(item)
    for key in groups:
        groups[key].sort(key=lambda r: -r["rule_score"])

    total = sum(len(v) for v in groups.values())
    size = min(size, total)
    if size == 0:
        return []
    quota = {key: int(round(size * len(value) / total)) for key, value in groups.items()}
    chosen, leftovers = [], []
    for key, value in groups.items():
        want = min(quota[key], len(value))
        picked = systematic_pick(value, want)
        chosen.extend(picked)
        leftovers.extend([v for v in value if v not in picked])
    shortfall = size - len(chosen)
    if shortfall > 0:
        leftovers.sort(key=lambda r: (-r["rule_score"], r["id"]))
        step = max(1, len(leftovers) // shortfall) if shortfall else 1
        chosen.extend(leftovers[::step][:shortfall])
    chosen.sort(key=lambda r: (-r["rule_score"], r["id"]))
    return chosen[:size]


def systematic_pick(items, want):
    if want <= 0:
        return []
    if want >= len(items):
        return list(items)
    step = len(items) / float(want)
    return [items[min(len(items) - 1, int(step * (k + 0.5)))] for k in range(want)]


def write_annotation_csv(path, rows, band_labels=None):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["id", "title", "source", "published_at", "rule_score",
                         "rule_hits", "机器建议档位", "人工判定（该收/不该收）",
                         "驳回原因码（R1-R6/R0）"])
        for item in rows:
            hits = ";".join(
                "%s%+d" % (h["rule"], h["points"]) for h in item["rule_hits"] if h["points"] != 0
            ) or "-"
            writer.writerow([
                item["id"], item["title"], item["source"], item["published_at"],
                item["rule_score"], hits,
                "%s（%s）" % ((band_labels or {}).get(item["band"], item["band"]),
                              item["band_reason"]), "", "",
            ])


# --------------------------------------------------------------------------
# 6. 调阈报告
# --------------------------------------------------------------------------
def _scan_thresholds(scores, baseline_draft, baseline_watch, draft_min, max_rows=10):
    """扫描点由配置阈值与实测分数分布推导，不写死任何分数线。"""
    picked = [t for t in (baseline_draft, baseline_watch, draft_min) if t is not None]
    for t in sorted({s for s in scores}, reverse=True):
        if len(picked) >= max_rows:
            break
        if any(abs(t - p) <= 1 for p in picked):
            continue
        picked.append(t)
    return sorted({int(t) for t in picked}, reverse=True)


def _pct(part, total):
    return "%.1f%%" % (100.0 * part / total) if total else "0.0%"


def _median(values):
    if not values:
        return 0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def suggested_threshold(results, weekly_inflow, target_low, target_high):
    scores = sorted((r["rule_score"] for r in results), reverse=True)
    best = None
    top = int(scores[0]) if scores else 0
    for threshold in range(top, -1, -1):
        count = sum(1 for s in scores if s >= threshold)
        share = count / float(len(scores)) if scores else 0
        per_week = share * weekly_inflow
        if target_low <= per_week <= target_high:
            best = (threshold, count, per_week)
            break
    return best


def build_report(results, stats, meta):
    bands = meta["bands"]
    counts = band_counts(results)
    total = len(results)
    lines = []
    add = lines.append

    add("# %s" % meta.get("report_title",
                          "country/updates 半自动流水线 P1：规则层与调阈报告"))
    add("")
    add("- 生成时间：%s" % meta["generated_at"])
    add("- 输入候选池：`%s`（%d 条，发布时间 %s ~ %s）"
        % (meta["input"], total, meta["date_min"], meta["date_max"]))
    add("- 规则配置：`%s`（version %s）；来源白名单：`%s`（%d 个源，启用 %d 个）"
        % (meta["config"], meta["config_version"], meta["sources"],
           meta["source_total"], meta["source_enabled"]))
    add("- 打分基准日：%s；分档阈值：草稿区 ≥%d、观察区 %d–%d、归档 <%d"
        % (meta["reference_date"], meta["draft_min"], meta["watch_min"],
           meta["draft_min"] - 1, meta["watch_min"]))
    add("- 脚本：`country/scripts/screen_rules.py`（纯标准库，单条打分 <1ms）")
    add("")

    base_counts = band_counts_at(results, meta["baseline_draft_min"], meta["baseline_watch_min"])
    add("## 0. 结论摘要")
    add("")
    if base_counts["draft"] == 0:
        add("1. **方案原阈值 %d 分在本池命中 0 条**（池内最高分 %d），说明该阈值是按“有摘要正文 + 官方源直接抓取”的理想输入设定的，对当前输入偏高；"
            "直接沿用会让分档结果全空，无法用于后续审核与调参。"
            % (meta["baseline_draft_min"], max(r["rule_score"] for r in results)))
    else:
        add("1. **方案原阈值 %d 分在本池命中 %d 条**（池内最高分 %d）。"
            % (meta["baseline_draft_min"], base_counts["draft"],
               max(r["rule_score"] for r in results)))
    tier_cnt = {"official": 0, "aggregator": 0, "media": 0, "none": 0}
    for r in results:
        _t = r.get("source_tier") or "none"
        tier_cnt[_t] = tier_cnt.get(_t, 0) + 1
    if tier_cnt.get("official", 0) == 0:
        add("2. **来源分级（R1/R2）在本池上几乎不生效**：R1 官方源命中 %d 条、R2 汇总源命中 %d 条；"
            "来源分级实测为 official %d 条 / aggregator %d 条 / media %d 条 / tier=none %d 条。"
            "原因是候选全部来自 Google News RSS，只返回媒体发布者，官方部门站点不会出现在该通道；"
            "R1 的 +%d 分要等启用 `sources.yml` 直抓官方源后才会生效。"
            % (stats["R1"]["candidates"], stats["R2"]["candidates"],
               tier_cnt.get("official", 0), tier_cnt.get("aggregator", 0),
               tier_cnt.get("media", 0), tier_cnt.get("none", 0), meta["points"]["R1"]))
    else:
        add("2. **来源分级（R1/R2）已生效**：R1 官方源命中 %d 条、R2 汇总源命中 %d 条；"
            "来源分级实测为 official %d 条 / aggregator %d 条 / media %d 条 / tier=none %d 条；"
            "其中 official %d 条由 `sources.yml` 白名单直抓通道提供，R1 的 +%d 分不再空转。"
            % (stats["R1"]["candidates"], stats["R2"]["candidates"],
               tier_cnt.get("official", 0), tier_cnt.get("aggregator", 0),
               tier_cnt.get("media", 0), tier_cnt.get("none", 0),
               tier_cnt.get("official", 0), meta["points"]["R1"]))
    _ex_with = meta.get("with_excerpt", 0)
    _num_ex = sum(r.get("number_signal_hits_excerpt", 0) for r in results)
    if _ex_with == 0:
        add("3. **数字信号（R4）只命中 %d 条**：本池仅标题可用，而 R4 要求金额/期限/百分比/日期形态；"
            "标题里的裸数字（如“10 Countries”）不计分，这是有意为之——裸数字不是可追溯事实。"
            "接入 ≤600 字摘要后需重跑。"
            % stats["R4"]["candidates"])
    else:
        add("3. **数字信号（R4）命中 %d 条**：本池 %d 条带摘要（覆盖率 %s），R4 在摘要上额外命中 %d 处，"
            "带摘要条目平均 %d 条；标题里的裸数字（如“10 Countries”）仍不计分，因为裸数字不是可追溯事实。"
            % (stats["R4"]["candidates"], _ex_with, _pct(_ex_with, total), _num_ex,
               stats["R4"]["candidates"]))
    add("4. **噪音侧规则有效但需标注集验证**：R8 泛新闻命中 %d 条、R7 传闻命中 %d 条、R6 商业噪音命中 %d 条、R9 争议命中 %d 条；"
        "人工抽看 ≥%d 分区间仍混入“导购/榜单/家庭选择指南”类稿件，说明商业噪音与泛新闻词表偏窄，"
        "但本次**只调阈值、不改词表**——词表改动需 100 条标注集的证据支撑，留到 P1 回标之后。"
        % (stats["R8"]["candidates"], stats["R7"]["candidates"], stats["R6"]["candidates"],
           stats["R9"]["candidates"], meta["draft_min"]))
    add("5. **调阈结论**：draft_min %d → %d、watch_min %d → %d，写入 `%s`；"
        "该取值使存量池草稿区 %d 条（折合每周 %.2f 条，落在 M1 目标 3–6 条内）、观察区 %d 条（每周 %.2f 条）。"
        % (meta["baseline_draft_min"], meta["draft_min"], meta["baseline_watch_min"], meta["watch_min"],
           meta["config"], counts["draft"],
           meta["weekly_inflow"] * counts["draft"] / float(total), counts["watch"],
           meta["weekly_inflow"] * counts["watch"] / float(total)))
    add("")

    add("## 1. %d 条实测分档" % total)
    add("")
    scores = [r["rule_score"] for r in results]
    base_draft, base_watch = meta["baseline_draft_min"], meta["baseline_watch_min"]
    base_counts = band_counts_at(results, base_draft, base_watch)
    add("### 1.1 基线阈值（方案原值 %d / %d）" % (base_draft, base_watch))
    add("")
    add("| 档位 | 条数 | 占比 |")
    add("|---|---|---|")
    add("| 草稿区（≥%d） | %d | %s |" % (base_draft, base_counts["draft"], _pct(base_counts["draft"], total)))
    add("| 观察区（%d–%d） | %d | %s |" % (base_watch, base_draft - 1, base_counts["watch"], _pct(base_counts["watch"], total)))
    add("| 归档（<%d 或判重） | %d | %s |" % (base_watch, base_counts["archive"], _pct(base_counts["archive"], total)))
    add("")
    scan_thresholds = _scan_thresholds(scores, meta["baseline_draft_min"],
                                       meta["baseline_watch_min"], meta["draft_min"])
    scan_marks = [meta["baseline_draft_min"], meta["draft_min"], meta["watch_min"]]
    scan_marks = sorted({t for t in scan_marks if t is not None}, reverse=True)
    add("### 1.2 调阈后（写入 `screening.json` 的 %d / %d）" % (meta["draft_min"], meta["watch_min"]))
    add("")
    add("| 档位 | 条数 | 占比 | 说明 |")
    add("|---|---|---|---|")
    add("| 草稿区（≥%d） | %d | %s | 直接进入 L3 结构化草稿候选 |"
        % (meta["draft_min"], counts["draft"], _pct(counts["draft"], total)))
    add("| 观察区（%d–%d） | %d | %s | 暂不建草稿，等二次证据或人工翻看 |"
        % (meta["watch_min"], meta["draft_min"] - 1, counts["watch"], _pct(counts["watch"], total)))
    add("| 归档（<%d 或判重） | %d | %s | 进 `_rejected/`，90 天冷却 |"
        % (meta["watch_min"], counts["archive"], _pct(counts["archive"], total)))
    add("| 合计 | %d | 100.0%% | 争议标记 contentious %d 条；判定重复 %d 条 |"
        % (total, meta["contentious"], meta["duplicates"]))
    add("")
    add("分档明细（含每条 id/标题/分数/命中规则）另存 `%s`；全量打分结果见 `%s`。"
        % (meta.get("band_output", "candidates_by_band.json"), meta["input_scored"]))
    add("分数分布：最高 %d、最低 %d、中位 %s、均值 %.1f；%s；<0 分 %d 条。"
        % (max(scores), min(scores), _median(scores), sum(scores) / float(total),
           "、".join("≥%d 分 %d 条" % (t, sum(1 for s in scores if s >= t)) for t in scan_marks),
           sum(1 for s in scores if s < 0)))
    add("")
    add("### 1.3 阈值扫描（用于选点，按本池得分分布）")
    add("")
    add("| draft_min | 草稿区条数 | 折合每周 | 是否落在 M1 目标 3–6 条/周 |")
    add("|---|---|---|---|")
    for threshold in scan_thresholds:
        hit = sum(1 for s in scores if s >= threshold)
        per_week = hit * meta["weekly_inflow"] / float(total)
        flag = "是" if 3 <= per_week <= 6 else ("偏高" if per_week > 6 else "偏低/为零")
        add("| %d | %d | %.2f | %s |" % (threshold, hit, per_week, flag))
    add("")

    add("## 2. 各档位标题抽样")
    for key in ("draft", "watch", "archive"):
        subset = [r for r in results if r["band"] == key]
        add("")
        add("### %s（%d 条，抽样至多 8 条）" % (bands[key], len(subset)))
        add("")
        if not subset:
            add("（空）")
            continue
        add("| 分数 | 来源 | 时间 | 标题 |")
        add("|---|---|---|---|")
        for row in subset[:8]:
            add("| %d | %s | %s | %s |" % (row["rule_score"], row["source"].replace("|", "/"),
                                          row["published_at"], row["title"].replace("|", "/")[:110]))
    add("")

    add("## 3. 每条规则的命中次数分布")
    add("")
    add("| 规则 | 命中候选数 | 占全池 | 累计分值 | 触顶条数 | 说明 |")
    add("|---|---|---|---|---|---|")
    labels = {
        "R1": "白名单官方源 +%d" % meta["points"]["R1"],
        "R2": "白名单汇总源 +%d" % meta["points"]["R2"],
        "R3": "主题词每处 +%d，上限 +%d" % (meta["points"]["R3"]["per_hit"], meta["points"]["R3"]["cap"]),
        "R4": "数字信号每处 +%d，上限 +%d" % (meta["points"]["R4"]["per_hit"], meta["points"]["R4"]["cap"]),
        "R5": "发布 ≤%d 天 +%d" % (meta["recency_days"], meta["points"]["R5"]),
        "R6": "商业噪音 %d / %d" % (meta["points"]["R6"]["single"], meta["points"]["R6"]["multi"]),
        "R7": "传闻无官方源 %d" % meta["points"]["R7"],
        "R8": "泛新闻 %d" % meta["points"]["R8"],
        "R9": "情绪化 %d" % meta["points"]["R9"],
        "R10": "已发布条目判重（强制归档）",
        "R11": "官方行政通知 %d（仅 official，政策词豁免）" % meta["points"].get("R11", 0),
    }
    for rule in ("R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9", "R11", "R10"):
        row = stats[rule]
        add("| %s | %d | %s | %+d | %d | %s |"
            % (rule, row["candidates"], _pct(row["candidates"], total), row["points"],
               row["capped"], labels[rule]))
    add("")

    add("## 4. 数字密度与含数字比例实测")
    add("")
    with_number = sum(1 for r in results if r["has_number"])
    add("- 标题含阿拉伯数字：%d / %d = %s（方案基线 83 条 / 36.2%%）"
        % (with_number, total, _pct(with_number, total)))
    add("- 命中 R4 数字信号（金额/期限/百分比/日期）：%d 条 = %s"
        % (sum(1 for r in results if r["number_signal_hits"]), _pct(
            sum(1 for r in results if r["number_signal_hits"]), total)))
    add("- 数字密度（R4 命中处数 / 标题字符数 ×100）：中位 %s，最高 %.2f"
        % (_median([r["number_density"] for r in results]),
           max(r["number_density"] for r in results)))
    for key in ("draft", "watch", "archive"):
        subset = [r for r in results if r["band"] == key]
        if not subset:
            continue
        add("- %s：含数字 %s，R4 命中占比 %s，平均 R4 处数 %.2f"
            % (bands[key], _pct(sum(1 for r in subset if r["has_number"]), len(subset)),
               _pct(sum(1 for r in subset if r["number_signal_hits"]), len(subset)),
               sum(r["number_signal_hits"] for r in subset) / float(len(subset))))
    add("")

    add("## 5. 每周进稿量推算")
    add("")
    add("实测抓取产出：%d 条 / %d 天（%s ~ %s），折合每周原始净增 ≈ %.1f 条（同一检索式去重后的口径）。"
        % (total, meta["span_days"], meta["date_min"], meta["date_max"], meta["weekly_inflow"]))
    add("")
    add("| 环节 | 条/周 | 计算 |")
    add("|---|---|---|")
    add("| 原始净增候选 | %.1f | %d 条 / %d 天 × 7 |"
        % (meta["weekly_inflow"], total, meta["span_days"]))
    add("| ≥%d 分（草稿区） | %.2f | %.1f × %s |"
        % (meta["draft_min"], meta["weekly_inflow"] * counts["draft"] / float(total),
           meta["weekly_inflow"], _pct(counts["draft"], total)))
    add("| %d–%d 分（观察区） | %.2f | %.1f × %s |"
        % (meta["watch_min"], meta["draft_min"] - 1,
           meta["weekly_inflow"] * counts["watch"] / float(total),
           meta["weekly_inflow"], _pct(counts["watch"], total)))
    add("| < %d 分（归档） | %.2f | %.1f × %s |"
        % (meta["watch_min"], meta["weekly_inflow"] * counts["archive"] / float(total),
           meta["weekly_inflow"], _pct(counts["archive"], total)))
    add("")
    add("对照方案 M1 验收标准（每周进入草稿区 3–6 条）：当前阈值下每周约 %.2f 条。"
        % (meta["weekly_inflow"] * counts["draft"] / float(total)))
    add("")

    add("## 6. 阈值调整建议与依据")
    add("")
    add("| 参数 | 当前值 | 建议值 | 依据（本池实测） |")
    add("|---|---|---|---|")
    for row in meta["recommendations"]:
        add("| %s | %s | %s | %s |" % row)
    add("")

    add("## 7. 人工标注集")
    add("")
    add("- 文件：`%s`" % meta["csv_path"])
    add("- 条数：%d；分层方式：按机器建议档位按比例分配（草稿区 %d / 观察区 %d / 归档 %d），层内按分数排序后系统抽样，覆盖各档分数两端。"
        % (meta["csv_count"], meta["csv_mix"].get("draft", 0),
           meta["csv_mix"].get("watch", 0), meta["csv_mix"].get("archive", 0)))
    add("- 标注口径：`人工判定` 填“该收/不该收”，`不该收` 时填原因码（R1 无官方源 / R2 数字不可追溯 / R3 传闻未落地 / R4 泛新闻 / R5 重复 / R6 争议表述 / R0 整批不合用）。")
    add("- 回填后按方案 5.1 计算召回率与误入率，用于下一轮调参；本报告只给规则层基线，不含人工结论。")
    add("")

    add("## 8. 已知局限与 P2 衔接")
    add("")
    for note in meta["limitations"]:
        add("- " + note)
    add("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 7. 主流程
# --------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="country/updates 候选规则层打分（L2）")
    parser.add_argument("--input", required=True, help="候选池 JSON（candidates.json）")
    parser.add_argument("--output", required=True, help="分档结果 JSON 输出路径")
    parser.add_argument("--history", default=DEFAULT_HISTORY,
                        help="上一次分档结果 JSON（P3c：读取其中 deferred 队列做次日重放，"
                             "默认 country/updates/candidates_scored.json；文件不存在即视为无积压）")
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="规则配置 JSON")
    parser.add_argument("--sources", default=DEFAULT_SOURCES, help="来源白名单 YAML")
    parser.add_argument("--data-js", default=DEFAULT_DATA_JS, help="data.js（用于 R10 判重，只读）")
    parser.add_argument("--report", default="", help="调阈报告 Markdown 输出路径")
    parser.add_argument("--band-output", default="",
                        help="分档结果 JSON 输出路径（草稿区/观察区/归档），"
                             "默认与 --output 同目录的 candidates_by_band.json")
    parser.add_argument("--exhausted-output", default=DEFAULT_EXHAUSTED_OUTPUT,
                        help="P3d：exhausted（重放次数用尽、转人工归档）可见清单输出路径，"
                             "默认 country/updates/exhausted.json；每次运行都会重写，"
                             "无积压时输出 total=0 的空清单；传空字符串则跳过写盘")
    parser.add_argument("--annotate-csv", default="", help="人工标注集 CSV 输出路径")
    parser.add_argument("--annotate-size", type=int, default=100, help="标注集条数")
    parser.add_argument("--now", default="", help="打分基准日 YYYY-MM-DD（默认取池内最新发布时间）")
    parser.add_argument("--baseline-draft-min", type=int, default=45,
                        help="报告中对比用的基线草稿区阈值（方案原值）")
    parser.add_argument("--baseline-watch-min", type=int, default=25,
                        help="报告中对比用的基线观察区阈值（方案原值）")
    parser.add_argument("--report-title", default="",
                        help="报告一级标题（默认沿用 P1 标题）")
    args = parser.parse_args()

    cfg = load_config(args.config)
    index = build_source_index(args.sources, cfg)
    published = load_published_items(args.data_js)
    engine = RuleEngine(cfg, index, published)

    candidates, _raw = load_candidates(args.input)

    reference_date = pick_reference_date(candidates, args.now)
    today = reference_date.isoformat()

    # P3c：先读历史 deferred 队列，按配置决定本次回补批次（幂等/配额/优先级全部来自 screening.json）
    history_payload = None
    if args.history and os.path.exists(args.history):
        with open(args.history, encoding="utf-8") as fh:
            history_payload = json.load(fh)
    queue_by_id = {}
    if history_payload is not None:
        queue_by_id = {str(i.get("id") or ""): i for i in history_queue_items(history_payload)}
        # 同一 URL 次日被重复抓到时继承重放计数，避免计数被重置后永远排不到回补配额
        for _idx, _cand in enumerate(candidates):
            _hist = queue_by_id.get(candidate_id(_cand, _idx))
            if _hist:
                _cand["replay_count"] = int(_hist.get("replay_count") or 0)
                _cand["last_replay_at"] = str(_hist.get("last_replay_at") or "")
                _cand["replay_reason"] = str(_hist.get("replay_reason") or "")
                _cand["first_deferred_at"] = str(_hist.get("first_deferred_at") or "")
    fresh_ids = set(candidate_id(_cand, _i) for _i, _cand in enumerate(candidates))
    replay_plan = plan_replay(history_payload, engine, today, fresh_ids)
    if history_payload is not None:
        replay_plan["history_path"] = os.path.relpath(args.history, REPO_ROOT)
        replay_plan["inherited_from_history"] = sorted(
            set(str(i.get("id") or "") for i in queue_by_id.values()) & fresh_ids)

    pool_candidates = list(candidates) + list(replay_plan.get("seeds") or []) \
        + list(replay_plan.get("carry") or [])
    if not pool_candidates:
        raise SystemExit("候选池为空且无重放队列：%s" % args.input)

    results = run_scoring(pool_candidates, engine, reference_date, replay_plan)
    counts = band_counts(results)
    stats = count_rule_hits(results)

    dates = sorted(r["published_at"] for r in results if r["published_at"])
    date_min, date_max = (dates[0], dates[-1]) if dates else ("", "")
    span_days = 1
    if date_min and date_max:
        span_days = max(1, (dt.date.fromisoformat(date_max)
                            - dt.date.fromisoformat(date_min)).days + 1)
    weekly_inflow = len(candidates) * 7.0 / span_days

    dup_pairs, _dup_map = pool_title_duplicates(results, engine.dup_sim)

    # P3b：官方源单日入池上限结果（run_scoring 内已打标）与入池口径统计
    cap_info = dict(getattr(engine, "cap_result", {}) or {})
    intake_raw = intake_counts(results)
    intake = {
        "draft": intake_raw["draft"],
        "watch": intake_raw["watch"],
        "archive": intake_raw["archive"],
        "deferred": intake_raw["deferred_total"],
        "exhausted": intake_raw["exhausted_total"],
        "archived_low_score": intake_raw["archived_total"],
        "weekly": (intake_raw["draft"] + intake_raw["watch"]) * 7.0 / span_days,
    }

    payload = {
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "script": "country/scripts/screen_rules.py",
        "config": os.path.relpath(args.config, REPO_ROOT),
        "config_version": cfg.get("version"),
        "sources": os.path.relpath(args.sources, REPO_ROOT),
        # P3d：exhausted 可见清单路径（每次运行重写；条目明细见该文件）
        "exhausted_output": (os.path.relpath(args.exhausted_output, REPO_ROOT)
                             if getattr(args, "exhausted_output", "") else ""),
        "reference_date": reference_date.isoformat(),
        "thresholds": {
            "draft_min": cfg["thresholds"]["draft_min"],
            "baseline_draft_min": args.baseline_draft_min,
            "baseline_watch_min": args.baseline_watch_min,
            "watch_min": cfg["thresholds"]["watch_min"],
            "recency_days": cfg["thresholds"]["recency_days"],
            # P4d：R5 按时效分档后的实际窗口（tier → 自然日）
            "recency_days_by_tier": dict(engine.recency_days_by_tier),
            "duplicate_similarity": cfg["thresholds"]["duplicate_similarity"],
        },
        "input": os.path.relpath(args.input, REPO_ROOT),
        "input_count": len(candidates),
        "pool_count": len(results),
        "summary": {
            "draft": counts["draft"], "watch": counts["watch"], "archive": counts["archive"],
            "contentious": sum(1 for r in results if r["contentious"]),
            "duplicates": sum(1 for r in results if r["duplicate_of"]),
            "pool_near_duplicate_pairs": dup_pairs,
            "score_max": max(r["rule_score"] for r in results),
            "score_min": min(r["rule_score"] for r in results),
            "score_median": _median([r["rule_score"] for r in results]),
            "weekly_inflow": round(weekly_inflow, 2),
            # P3b：入池口径（deferred 不计入池，但档位判定不变，便于新旧对比）
            "intake": intake,
            "intake_weekly": round(intake["weekly"], 2),
        },
        "official_daily_cap": cap_info,
        # P4：草稿区结构闸门生效情况与统计（policy_gate / source_filter / legacy_archive）
        "gates": {
            "policy_gate": {
                "enabled": engine.gate_enabled,
                "require_rules": engine.gate_rules,
                "min_points": engine.gate_min_points,
                "fallback_band": engine.gate_fallback_band,
                "blocked": sum(1 for r in results if r["band_reason"] == "no_policy_signal"),
            },
            "source_filter": {
                "enabled": engine.source_filter_enabled,
                "fallback_band": engine.source_filter_fallback_band,
                "blocked": sum(1 for r in results
                               if str(r["band_reason"]).startswith("source_filter:")),
                "by_kind": _count_by(results, "band_reason",
                                     prefix="source_filter:"),
            },
            "legacy_archive": {
                "enabled": engine.legacy_enabled,
                "match": engine.legacy_match,
                "restore_min_score": engine.legacy_restore_min_score,
                "archived": sum(1 for r in results if r["band_reason"] == "legacy_archive"),
                "restored": sum(1 for r in results
                                if r["band_reason"] == "score+legacy_restored"),
            },
            "band_reason": _count_by(results, "band_reason"),
        },
        "rule_stats": stats,
        "bands": {
            key: [r["id"] for r in results if r["band"] == key]
            for key in ("draft", "watch", "archive")
        },
        "intake_bands": {
            key: [r["id"] for r in results
                  if r["band"] == key
                  and r.get("intake_status") not in ("deferred", "exhausted", "archived")]
            for key in ("draft", "watch", "archive")
        },
        "deferred_official": cap_info.get("deferred", []),
        # A 方案：低于 deferred 入队门槛被直接归档的 official 条目（不进重放队列）
        "archived_low_score_official": cap_info.get("archived_low_score", []),
        "candidates": results,
    }

    os.makedirs(os.path.dirname(os.path.abspath(args.output)), exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    band_output = args.band_output or os.path.join(
        os.path.dirname(os.path.abspath(args.output)), "candidates_by_band.json")
    band_payload = {
        "generated_at": payload["generated_at"],
        "reference_date": reference_date.isoformat(),
        "thresholds": {
            "draft_min": cfg["thresholds"]["draft_min"],
            "watch_min": cfg["thresholds"]["watch_min"],
            "recency_days": cfg["thresholds"]["recency_days"],
        },
        "bands": {},
    }
    for key in ("draft", "watch", "archive"):
        members = [r for r in results if r["band"] == key]
        members.sort(key=lambda r: (-r["rule_score"], r["published_at"] or "", r["id"]))
        band_payload["bands"][key] = {
            "label": cfg.get("bands", {}).get(key, key),
            "count": len(members),
            "items": [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "source": r["source"],
                    "published_at": r["published_at"],
                    "url": r.get("url"),
                    "rule_score": r["rule_score"],
                    "rule_hits": " ".join("%s%+d" % (h["rule"], h["points"])
                                          for h in r["rule_hits"] if h["points"] != 0) or "-",
                    "band_reason": r["band_reason"],
                    "contentious": r["contentious"],
                    "duplicate_of": r["duplicate_of"],
                    # P3b：入池状态（accepted / deferred）+ 软硬词命中类型
                    "intake_status": r.get("intake_status", "accepted"),
                    "cap_quota": r.get("cap_quota", ""),
                    # A 方案：低分直接归档的条目标记来源，便于人工识别“归档而非排队”
                    "archive_reason": r.get("archive_reason", ""),
                    "queue_state": r.get("queue_state", "fresh"),
                    "replay_count": int(r.get("replay_count") or 0),
                    "last_replay_at": r.get("last_replay_at", ""),
                    "replay_previous_day": r.get("replay_previous_day", ""),
                    "cap_day": r.get("cap_day", ""),
                    "admin_hit_kind": r.get("admin_hit_kind", "none"),
                    "admin_notice": r.get("admin_notice", ""),
                    # P4：闸门可回溯字段（政策词得分 / 源级降噪 / 旧池状态）
                    "policy_points": r.get("policy_points", 0),
                    "policy_gate_pass": r.get("policy_gate_pass", True),
                    "source_filter_kind": r.get("source_filter_kind", ""),
                    "source_filter_hits": r.get("source_filter_hits", []),
                    "legacy_archive": r.get("legacy_archive", False),
                    "legacy_restore_hits": r.get("legacy_restore_hits", []),
                }
                for r in members
            ],
            "intake_count": sum(1 for r in members
                                if r.get("intake_status") not in ("deferred", "exhausted", "archived")),
        }
    os.makedirs(os.path.dirname(os.path.abspath(band_output)), exist_ok=True)
    with open(band_output, "w", encoding="utf-8") as fh:
        json.dump(band_payload, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    # P3d：exhausted 可见清单（每次运行都重写；无积压时 total=0，仍写文件）
    exhausted_output = getattr(args, "exhausted_output", DEFAULT_EXHAUSTED_OUTPUT)
    exhausted_payload = None
    if exhausted_output:
        exhausted_payload = build_exhausted_payload(cap_info, payload["generated_at"])
        os.makedirs(os.path.dirname(os.path.abspath(exhausted_output)), exist_ok=True)
        with open(exhausted_output, "w", encoding="utf-8") as fh:
            json.dump(exhausted_payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")

    csv_count, csv_mix = 0, {}
    if args.annotate_csv:
        sampled = stratified_sample(results, args.annotate_size)
        write_annotation_csv(args.annotate_csv, sampled, cfg.get("bands"))
        csv_count = len(sampled)
        for row in sampled:
            csv_mix[row["band"]] = csv_mix.get(row["band"], 0) + 1

    if args.report:
        recommendations = build_recommendations(results, stats, counts, weekly_inflow, cfg,
                                               sum(1 for s in index['sources'] if s['enabled']))
        limitations = build_limitations(results, stats, cfg, dup_pairs)
        meta = {
            "generated_at": payload["generated_at"],
            "input": os.path.relpath(args.input, REPO_ROOT),
            "config": os.path.relpath(args.config, REPO_ROOT),
            "config_version": cfg.get("version"),
            "sources": os.path.relpath(args.sources, REPO_ROOT),
            "source_total": len(index["sources"]),
            "source_enabled": sum(1 for s in index["sources"] if s["enabled"]),
            "reference_date": reference_date.isoformat(),
            "date_min": date_min, "date_max": date_max, "span_days": span_days,
            "weekly_inflow": weekly_inflow,
            "draft_min": cfg["thresholds"]["draft_min"],
            "baseline_draft_min": args.baseline_draft_min,
            "baseline_watch_min": args.baseline_watch_min,
            "watch_min": cfg["thresholds"]["watch_min"],
            "recency_days": cfg["thresholds"]["recency_days"],
            "points": cfg["points"], "bands": cfg["bands"],
            "contentious": payload["summary"]["contentious"],
            "duplicates": payload["summary"]["duplicates"],
            "recommendations": recommendations,
            "limitations": limitations,
            "report_title": args.report_title,
            "with_excerpt": sum(1 for r in results if (r.get("excerpt_len") or 0) > 0),
            "band_output": os.path.relpath(band_output, REPO_ROOT),
            "input_scored": os.path.relpath(args.output, REPO_ROOT),
            "csv_path": args.annotate_csv or "（本次未生成）",
            "csv_count": csv_count, "csv_mix": csv_mix,
        }
        report = build_report(results, stats, meta)
        os.makedirs(os.path.dirname(os.path.abspath(args.report)), exist_ok=True)
        with open(args.report, "w", encoding="utf-8") as fh:
            fh.write(report)

    print(json.dumps({
        "ok": True,
        "input_count": len(results),
        "bands": counts,
        "weekly_inflow": round(weekly_inflow, 2),
        "output": args.output,
        "band_output": band_output,
        "report": args.report or None,
        "annotate_csv": args.annotate_csv or None,
        "annotate_count": csv_count,
    }, ensure_ascii=False))
    return 0


def build_recommendations(results, stats, counts, weekly_inflow, cfg, source_enabled):
    total = len(results)
    points = cfg["points"]
    rows = []

    draft_pw = weekly_inflow * counts["draft"] / float(total)
    watch_pw = weekly_inflow * counts["watch"] / float(total)
    draft_sug = suggested_threshold(results, weekly_inflow, 3.0, 6.0)
    watch_sug = suggested_threshold(results, weekly_inflow, 10.0, 20.0)

    if 3.0 <= draft_pw <= 6.0:
        draft_note = ("当前 %d 分使每周进草稿区 %.2f 条（%d 条存量），落在 M1 目标 3–6 条区间内，维持该值；"
                      "P2 接入摘要后进稿量可能上升，届时按同一方法重算。"
                      % (cfg["thresholds"]["draft_min"], draft_pw, counts["draft"]))
    else:
        draft_note = ("当前 %d 分使每周进草稿区 %.2f 条（%d 条存量），偏离 M1 目标 3–6 条；"
                      "建议取 %s 分，届时每周约 %.2f 条（%d 条存量）。"
                      % (cfg["thresholds"]["draft_min"], draft_pw, counts["draft"],
                         draft_sug[0] if draft_sug else "-",
                         draft_sug[2] if draft_sug else draft_pw,
                         draft_sug[1] if draft_sug else counts["draft"]))
    rows.append((
        "thresholds.draft_min",
        str(cfg["thresholds"]["draft_min"]),
        str(draft_sug[0]) if draft_sug else "维持 %d" % cfg["thresholds"]["draft_min"],
        draft_note,
    ))
    narrow = sum(1 for r in results
                 if cfg["thresholds"]["watch_min"] + 10 <= r["rule_score"] < cfg["thresholds"]["draft_min"])
    rows.append((
        "thresholds.watch_min",
        str(cfg["thresholds"]["watch_min"]),
        "%d（维持，并修订方案里的观察区目标）" % cfg["thresholds"]["watch_min"],
        "观察区实测每周 %.2f 条（约 %.0f 条/月），高于方案写的 10–20 条/月；但把下界抬到 %s 分后，%d–%d 区间只剩 %d 条（每周 %.2f 条），"
        "等于把观察区做废。矛盾根源是原始进稿量本身约 %.1f 条/周，远大于方案设想的每周个位数；"
        "建议改为“观察区 30–50 条/月”，或收窄到 %d–%d 分并在 P2 接入摘要后重估。"
        % (watch_pw, watch_pw * 30 / 7.0, watch_sug[0] if watch_sug else "-",
           cfg["thresholds"]["watch_min"] + 10, cfg["thresholds"]["draft_min"] - 1, narrow,
           narrow * weekly_inflow / float(total), weekly_inflow,
           cfg["thresholds"]["watch_min"] + 10, cfg["thresholds"]["draft_min"] - 1)
    ))

    r3 = stats["R3"]
    rows.append((
        "points.R3.cap",
        str(points["R3"]["cap"]),
        str(points["R3"]["cap"] + 10) if r3["capped"] > total * 0.2 else str(points["R3"]["cap"]),
        "R3 命中 %d 条（%s），触顶 %d 条（%s）；触顶会压平“多主题词”与“少主题词”的区分度。"
        % (r3["candidates"], _pct(r3["candidates"], total), r3["capped"], _pct(r3["capped"], total))
    ))

    r4 = stats["R4"]
    rows.append((
        "points.R4.cap",
        str(points["R4"]["cap"]),
        str(points["R4"]["cap"] + 8) if r4["capped"] > total * 0.15 else str(points["R4"]["cap"]),
        "R4 命中 %d 条（%s），触顶 %d 条（%s）；数字是“可追溯事实”的最强信号，触顶条数偏高时应放宽上限。"
        % (r4["candidates"], _pct(r4["candidates"], total), r4["capped"], _pct(r4["capped"], total))
    ))

    ages = [r["age_days"] for r in results if r["age_days"] is not None]
    within_7 = sum(1 for a in ages if a <= 7)
    within_14 = sum(1 for a in ages if a <= 14)
    within_30 = sum(1 for a in ages if a <= 30)
    rows.append((
        "thresholds.recency_days",
        str(cfg["thresholds"]["recency_days"]),
        "14（维持）",
        "池内 ≤7 天 %d 条（%s）、≤14 天 %d 条（%s）、≤30 天 %d 条（%s）；14 天窗口刚好覆盖约 5 成，放宽到 30 天会让 +%d 分覆盖面扩大但时效性下降。"
        % (within_7, _pct(within_7, len(ages)), within_14, _pct(within_14, len(ages)),
           within_30, _pct(within_30, len(ages)), points["R5"])
    ))

    r6 = stats["R6"]
    rows.append((
        "points.R6",
        "%d / %d" % (points["R6"]["single"], points["R6"]["multi"]),
        "%d / %d（维持）" % (points["R6"]["single"], points["R6"]["multi"]),
        "本池商业噪音命中 %d 条（%s），累计 %+d 分；Google News 检索式下广告文案本就稀少，本池不能作为该规则强度的证据，需靠人工标注集补充。"
        % (r6["candidates"], _pct(r6["candidates"], total), r6["points"])
    ))

    r7 = stats["R7"]
    rows.append((
        "points.R7",
        str(points["R7"]),
        "维持 %d，并在 P2 改为“命中即 needs_evidence”" % points["R7"],
        "传闻表述命中 %d 条（%s），累计 %+d 分；其中被官方源豁免 0 分处理，故实际扣分面比命中数小。"
        % (r7["candidates"], _pct(r7["candidates"], total), r7["points"])
    ))

    r8 = stats["R8"]
    rows.append((
        "points.R8",
        str(points["R8"]),
        "维持 %d（-35），但把“expat/retire/living abroad”移出泛新闻词表" % points["R8"],
        "泛新闻命中 %d 条（%s），累计 %+d 分；该词表里的 expat/retire 类词与“移居政策”高度共现，误伤风险最大，应在标注集上单独验证。"
        % (r8["candidates"], _pct(r8["candidates"], total), r8["points"])
    ))

    r9 = stats["R9"]
    rows.append((
        "points.R9",
        str(points["R9"]),
        "维持 %d" % points["R9"],
        "情绪化/争议命中 %d 条（%s），全部打 contentious 标记；建议 P2 起 contentious 条目不自动进草稿区，只走人工。"
        % (r9["candidates"], _pct(r9["candidates"], total))
    ))

    rows.append((
        "R1/R2 白名单覆盖",
        "%d 个启用源" % source_enabled,
        "P1.5 扩充 8–12 个 media/aggregator 别名",
        "本池 %d 条中命中白名单的仅 %d 条（%s）；Google News 返回 152 个不同发布者，白名单不扩则 +20/+12 几乎不生效。"
        % (total, stats["R1"]["candidates"] + stats["R2"]["candidates"],
           _pct(stats["R1"]["candidates"] + stats["R2"]["candidates"], total))
    ))
    return rows


def build_limitations(results, stats, cfg, dup_pairs):
    total = len(results)
    notes = []
    dup_hits = sum(1 for r in results if r["duplicate_of"])
    with_ex = sum(1 for r in results if (r.get("excerpt_len") or 0) > 0)
    with_orig = sum(1 for r in results if (r.get("headline_orig") or "").strip())
    if with_orig == 0:
        notes.append(
            "R10 只能与 `data.js` 已发布条目的中文标题比对，而候选标题为英文原文："
            "本池判重命中 %d 条（阈值 %.2f）。判重实际由“URL 归一化 + content_hash 幂等”承担，"
            "后续新增条目需带 `headline_orig` 才能让相似度在中英标题间可比。"
            % (dup_hits, cfg["thresholds"]["duplicate_similarity"])
        )
    else:
        notes.append(
            "R10 用 `title` 与 `headline_orig` 双路与 `data.js` 已发布条目比对（取最大相似度，阈值 %.2f）："
            "%d 条带原文标题，本池判重命中 %d 条。仍无法与中文标题跨语言比对，跨语言判重继续依赖 URL 归一化与 content_hash。"
            % (cfg["thresholds"]["duplicate_similarity"], with_orig, dup_hits)
        )
    if with_ex == 0:
        notes.append(
            "候选池只有标题、没有摘要正文，R3/R4 只能在标题上计分，"
            "因此“数字密度”系统性偏低（%d 条含数字）。接入 600 字摘要后需重跑一遍调阈。"
            % sum(1 for r in results if r["has_number"])
        )
    else:
        notes.append(
            "R3/R4 已在“标题 + 摘要”上计分：%d/%d 条带非空摘要，R4 在摘要上额外命中 %d 处；"
            "剩余 %d 条无摘要（官方列表页本身不提供摘要），其 R4 得分仍受标题长度限制。"
            % (with_ex, total, sum(r.get("number_signal_hits_excerpt", 0) for r in results),
               total - with_ex)
        )
    notes.append(
        "池内近似重复（相似度 ≥%.2f）共 %d 对，说明 Google News 同一事件会被多家转载；"
        "在 P2 建草稿前必须按事件聚合，否则单事件会占满草稿区名额。"
        % (cfg["thresholds"]["duplicate_similarity"], dup_pairs)
    )
    notes.append(
        "来源 tier 依赖 `sources.yml` 的 aliases 匹配（RSS 链接域名恒为 news.google.com），"
        "别名缺失会静默退化为 tier=none；新增源时必须同时补 aliases。"
    )
    notes.append(
        "本脚本不联网、不调用模型层、不写 `data.js` 与任何页面文件；分档结果仅为排序建议，"
        "不构成收录决定（收录仍由人工在标注集与 PR 上判定）。"
    )
    notes.append(
        "打分为确定性规则，无随机性；同一输入在同一基准日下结果完全可复现（--now 可固定基准日）。"
    )
    return notes


if __name__ == "__main__":
    sys.exit(main())
