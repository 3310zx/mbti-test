#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mbti-site 静态体检：死链 / hreflang 11 条 / lang-switch selected / 标签配对 / JS 三元表达式完整性 / 草稿分支隔离。

用法: python3 scripts/check_site.py
任一检查失败输出详情并以 exit 1 退出（供 GitHub Actions 使用）。
"""
import glob
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP_PREFIX = ("http://", "https://", "mailto:", "tel:", "javascript:", "data:", "//", "#")

# 站内绝对路径的解析基准：线上站点根 = /mbti-test/，对应本仓库根目录。
# 404.html 会被 GitHub Pages 用于任意深度的不存在路径，页内链接必须写线上绝对路径
# 才能正确跳转（相对路径在 /zh/deep/a/b/ 下会解析错）。本地做存在性校验时必须把
# /mbti-test/xxx 映射回仓库根再判断，否则 os.path.join 遇到前导 / 会丢弃仓库根，
# 变成检查文件系统根下的 /mbti-test/xxx，从而整片误报死链。
SITE_ROOT_PREFIX = "/mbti-test"

# 同域其他站点（诗词主站根 /、玄学站 /xuanxue-toolkit/ 等）的绝对路径：在线上有效，
# 但源文件在别的仓库，本仓库无法判定存在性，只记 warning 不记 error。
# 规则按"非本站点根前缀"整体收纳，新增跨站引用无需再逐个登记白名单。

# hreflang 校验豁免白名单（相对仓库根目录的 POSIX 路径）。
# 只按文件名逐个列出，不做目录级放行：新增页面默认回到 11 条校验范围，
# 必须显式登记才会被豁免，避免 ai/ 之外的新页面因目录前缀被误放行。
HREFLANG_EXEMPT = {
    "ai/index.html",
    "ai/score.html",
    # country/ 为中文单语言测试站（暂无多语言镜像），同属单语言页，
    # 硬凑 11 条 hreflang 会向搜索引擎传递"存在 10 个语言变体"的错误信号。
    "country/index.html",
    "country/updates/index.html",
    # country/methodology/index.html 已从单语言页升级为三语方法页
    # （zh-CN / en / ja / x-default 四条互指），不再适合"单语言豁免"，
    # 改由下方 HREFLANG_METHOD_PAGES 按 4 条单独校验。
    "zh/index.html",
    # portraits/ 图鉴页当前只上线中文版（P1）。P2 生成 9 个语言镜像后
    # 必须把这一行从豁免名单移除，让 hreflang 11 条校验重新生效。
    "portraits/index.html",
    # high-need-test/ 为中文单语言测试页，仓库内不存在 /en/high-need-test/、
    # /ja/high-need-test/ 等镜像源文件；原先指向各语言首页的 9 条 alternate
    # 属单向声明（首页不指回），会被搜索引擎整组忽略，已按单语页豁免移除。
    "high-need-test/index.html",
    # updates/index.html 为 /mbti-test/updates/ 的 0 秒跳转页（meta refresh +
    # 自指 canonical 指向 country/updates/），是跳转页而非多语言页面，
    # 不具备也不应具备 11 条 hreflang。
    "updates/index.html",
    # 404.html 是 10 语言单文件：GitHub Pages 只允许根目录一个 404.html，
    # 语言切换靠 JS 读 URL 前缀（/en/、/ja/ ...）后即时翻译，不存在独立的
    # 各语言 HTML 文件，因此无法也不需要 11 条 <link rel="alternate" hreflang>。
    # 该页的多语言完整性改由 scripts/check_404_i18n.py 单独校验。
    "404.html",
}

# country/ 下由 scripts/build_*.py 静态生成的子目录（国家数据 / 维度榜单 / 两国对比），
# 同为中文单语言页，按目录前缀整体豁免 11 条 hreflang 校验。
HREFLANG_EXEMPT_PREFIX = (
    "country/c/",
    "country/rank/",
    "country/compare/",
    # country/ja/ 为 country 子站的日文版页树（country/ja/index.html 与
    # country/ja/c/<iso>/index.html），页内已声明 zh-CN / ja / x-default 三条互指
    # 并各自带 canonical，不属于主站 10 语言镜像体系，故同样按前缀豁免。
    "country/ja/",
    # country/en/ 为 country 子站英文版页树（布局与 ja 同构，页内声明
    # zh-CN / ja / en / x-default 四条互指），同样按前缀豁免。
    "country/en/",
)

# country 子站"评分方法与数据说明"三语版：中文根页 + en / ja 要点版。
# 这三页不属于主站 10 语言镜像体系，而是 zh-CN / en / ja + x-default 四条互指，
# 故不走 11 条校验，也不走 country/en/ 、country/ja/ 的前缀豁免，
# 单独按 head 内 <link rel="alternate" hreflang> 的条数校验为 4 条。
# 注意只数 head 中的 link 声明：页内语言入口 <a ... hreflang="xx"> 不计入。
HREFLANG_METHOD_PAGES = {
    "country/methodology/index.html",
    "country/en/methodology/index.html",
    "country/ja/methodology/index.html",
}
HREFLANG_METHOD_EXPECTED = 4

# 主站 10 语言镜像首页：彼此是手工副本，新增埋点/广告位时必须逐页同步。
# 该断言只比对"计数类"字段，不比对正文长度与文案，避免把正常的翻译差异误判为缺陷。
LANG_MIRROR_PAGES = (
    "index.html",
    "en/index.html",
    "ja/index.html",
    "ru/index.html",
    "yue/index.html",
    "pt/index.html",
    "bo/index.html",
    "ko/index.html",
    "fr/index.html",
    "es/index.html",
)

# (展示名, 正则) —— 每组在 10 份镜像页里的出现次数必须相同。
PARITY_METRICS = (
    ("AdSense ins 位", r'class="adsbygoogle"'),
    ("gtag 调用", r"gtag\("),
    ("dataLayer.push", r"dataLayer\.push"),
)

errors = []
warnings = []


def check_links():
    """死链检查：相对 href/src 解析到磁盘必须存在。"""
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        rel = os.path.relpath(page, ROOT)
        text = open(page, encoding="utf-8").read()
        base = os.path.dirname(page)
        for attr in ("href", "src"):
            for m in re.finditer(r'\b%s="([^"]*)"' % attr, text):
                target = m.group(1).strip()
                if not target or target.startswith(SKIP_PREFIX) or target.startswith("#"):
                    continue
                # 跳过 JS 字符串拼接（src="'+o+=... 这类非真实 HTML 属性值）
                if "'" in target or '"' in target or "+" in target or "(" in target or "," in target:
                    continue
                # 去掉锚点 / 查询参数
                clean = target.split("#", 1)[0].split("?", 1)[0]
                if not clean:
                    continue
                if clean.startswith("/"):
                    # 线上绝对路径：本站点根前缀映射回仓库根，其余视为跨站，不做存在性判定。
                    if clean == SITE_ROOT_PREFIX or clean.startswith(SITE_ROOT_PREFIX + "/"):
                        rest = clean[len(SITE_ROOT_PREFIX):].lstrip("/")
                        resolved = os.path.normpath(os.path.join(ROOT, rest))
                    else:
                        warnings.append("[跨站绝对路径-跳过] %s (%s=%s)" % (rel, attr, target))
                        continue
                else:
                    resolved = os.path.normpath(os.path.join(base, clean))
                if not os.path.exists(resolved):
                    errors.append("[死链] %s -> %s (%s=%s)" % (rel, resolved, attr, target))


def check_hreflang():
    """多语言页面 hreflang 必须 11 条（10 语言 + x-default）。

    豁免范围由模块级常量 HREFLANG_EXEMPT 显式给出：ai/index.html 与
    ai/score.html 是面向 LLM/Agent 的单语言（英文）接口文档；
    country/index.html 与 country/updates/index.html 是中文单语言测试页。
    这些页面都没有 zh/en/ja/... 等 10 个语言变体，
    页面唯一性由各自的 canonical 声明；给它们硬凑 11 条 hreflang
    只会向搜索引擎传递"存在多语言版本"的错误信号，故不校验。

    豁免是逐文件白名单而非目录前缀放行：在该目录下新增任何页面都会
    自动回到 11 条校验范围，必须显式加入白名单才可豁免。

    例外是 HREFLANG_METHOD_PAGES：country 子站方法页三语版（中文根页、
    country/en/methodology/、country/ja/methodology/）按 zh-CN / en / ja /
    x-default 四条互指校验，条数由 HREFLANG_METHOD_EXPECTED 单独给出，
    且该判断先于 country/en/ 、country/ja/ 的前缀豁免生效。
    """
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        rel = os.path.relpath(page, ROOT).replace(os.sep, "/")
        text = open(page, encoding="utf-8").read()
        if rel in HREFLANG_METHOD_PAGES:
            n = len(re.findall(r'<link rel="alternate" hreflang=', text))
            if n != HREFLANG_METHOD_EXPECTED:
                errors.append(
                    "[hreflang] %s 方法页期望 %d 条，实际 %d 条"
                    % (rel, HREFLANG_METHOD_EXPECTED, n)
                )
            continue
        if rel in HREFLANG_EXEMPT or rel.startswith(HREFLANG_EXEMPT_PREFIX):
            continue
        n = len(re.findall(r"hreflang=", text))
        if n != 11:
            errors.append("[hreflang] %s 期望 11 条，实际 %d 条" % (rel, n))


def check_lang_switch():
    """每个 select.lang-switch 内 selected option 必须恰好 1 个。"""
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        rel = os.path.relpath(page, ROOT)
        text = open(page, encoding="utf-8").read()
        for sel in re.finditer(r"<select[^>]*class=\"[^\"]*lang-switch[^\"]*\"[^>]*>.*?</select>", text, re.S):
            body = sel.group(0)
            opts = re.findall(r"<option\b[^>]*>", body)
            sel_opts = [o for o in opts if re.search(r"\bselected\b", o)]
            # 空 <select class="lang-switch"></select> 是设计：选项由前端脚本运行时注入。
            # 此类页面不计入 selected 校验，避免把动态填充误判为缺陷。
            if not opts:
                continue
            if len(sel_opts) != 1:
                errors.append(
                    "[lang-switch] %s 中 selected option 数量为 %d（期望 1）"
                    % (rel, len(sel_opts))
                )


def check_lang_mirror_parity():
    """10 语言镜像首页的埋点 / 广告位计数必须一致（防手工副本漂移）。"""
    table = {}
    for rel in LANG_MIRROR_PAGES:
        path = os.path.join(ROOT, rel)
        if not os.path.isfile(path):
            errors.append("[lang-parity] 缺少语言镜像页 %s" % rel)
            continue
        text = open(path, encoding="utf-8").read()
        table[rel] = [len(re.findall(pat, text)) for _, pat in PARITY_METRICS]
    if len(table) < 2:
        return
    for idx, (label, _) in enumerate(PARITY_METRICS):
        counts = {}
        for rel, vals in table.items():
            counts.setdefault(vals[idx], []).append(rel)
        if len(counts) == 1:
            continue
        # 基准取出现次数最多的计数；并列时取较小值，保证报错稳定可复现
        base = sorted(counts, key=lambda k: (-len(counts[k]), k))[0]
        for val, pages in sorted(counts.items()):
            if val == base:
                continue
            errors.append(
                "[lang-parity] %s 数量为 %d，多数页为 %d：%s"
                % (label, val, base, "、".join(sorted(pages)))
            )


def check_tag_pairs():
    """style / script 标签开闭配对。"""
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        rel = os.path.relpath(page, ROOT)
        text = open(page, encoding="utf-8").read()
        for tag in ("style", "script"):
            opens = len(re.findall(r"<%s[\s>]" % tag, text))
            closes = len(re.findall(r"</%s>" % tag, text))
            if opens != closes:
                errors.append("[tag-pair] %s <%s> 开 %d / 闭 %d 不配对" % (rel, tag, opens, closes))


def check_ternary():
    """JS 三元表达式完整性检查（防缺 else 分支导致脚本语法错误）。

    对每个 HTML 的 <script> 块做词法级扫描：
      1. 字符串未闭合（单/双引号，跨行即视为未闭合）；
      2. 括号配对（跳过字符串/注释/正则字面量）；
      3. 三元缺 else：`? '...'` 后直接以 `;` 结束（无 ` : ` 分支），
         排除 `+` 前缀的字符串拼接场景。
    """
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        rel = os.path.relpath(page, ROOT)
        text = open(page, encoding="utf-8").read()
        for m in re.finditer(r"<script\b[^>]*>(.*?)</script>", text, re.S):
            js = m.group(1)
            line0 = text[: m.start()].count("\n") + 1

            # 1) 字符串未闭合
            i, n, line = 0, len(js), 1
            while i < n:
                c = js[i]
                if c == "\n":
                    line += 1; i += 1; continue
                if c == "/" and i + 1 < n and js[i + 1] == "/":
                    while i < n and js[i] != "\n":
                        i += 1
                    continue
                if c == "/" and i + 1 < n and js[i + 1] == "*":
                    i += 2
                    while i + 1 < n and not (js[i] == "*" and js[i + 1] == "/"):
                        if js[i] == "\n":
                            line += 1
                        i += 1
                    i += 2
                    continue
                if c in ("'", '"', "`"):
                    q = c; i += 1; closed = False
                    while i < n:
                        cc = js[i]
                        if cc == "\\":
                            i += 2; continue
                        if cc == q:
                            closed = True; i += 1; break
                        if cc == "\n":
                            line += 1
                            if q != "`":
                                break
                            i += 1; continue
                        i += 1
                    if not closed:
                        errors.append(
                            "[ternary] %s 脚本(起点行 %d) 第 %d 行字符串未闭合 %s"
                            % (rel, line0, line, q)
                        )
                    continue
                # 正则字面量跳过
                if c == "/" and i + 1 < n and js[i + 1] not in ("/", "*"):
                    j = i - 1
                    while j >= 0 and js[j].isspace():
                        j -= 1
                    prev = js[j] if j >= 0 else ""
                    if prev in "=(:[!&|?{};,":
                        i += 1
                        while i < n:
                            cc = js[i]
                            if cc == "\\":
                                i += 2; continue
                            if cc == "\n":
                                line += 1; i += 1; continue
                            if cc == "/":
                                i += 1; break
                            i += 1
                        continue
                i += 1

            # 2) 括号配对（独立于字符串扫描，复用跳过逻辑走一遍）
            stack = []
            pairs = {"(": ")", "{": "}", "[": "]"}
            i, line = 0, 1
            while i < n:
                c = js[i]
                if c == "\n":
                    line += 1; i += 1; continue
                if c == "/" and i + 1 < n and js[i + 1] == "/":
                    while i < n and js[i] != "\n":
                        i += 1
                    continue
                if c == "/" and i + 1 < n and js[i + 1] == "*":
                    i += 2
                    while i + 1 < n and not (js[i] == "*" and js[i + 1] == "/"):
                        if js[i] == "\n":
                            line += 1
                        i += 1
                    i += 2
                    continue
                if c in ("'", '"', "`"):
                    q = c; i += 1
                    while i < n:
                        cc = js[i]
                        if cc == "\\":
                            i += 2; continue
                        if cc == q:
                            i += 1; break
                        if cc == "\n":
                            line += 1
                            if q != "`":
                                break
                            i += 1; continue
                        i += 1
                    continue
                if c == "/" and i + 1 < n and js[i + 1] not in ("/", "*"):
                    j = i - 1
                    while j >= 0 and js[j].isspace():
                        j -= 1
                    prev = js[j] if j >= 0 else ""
                    if prev in "=(:[!&|?{};,":
                        i += 1
                        while i < n:
                            cc = js[i]
                            if cc == "\\":
                                i += 2; continue
                            if cc == "\n":
                                line += 1; i += 1; continue
                            if cc == "/":
                                i += 1; break
                            i += 1
                        continue
                if c in pairs:
                    stack.append((c, line))
                elif c in pairs.values():
                    if not stack:
                        errors.append("[ternary] %s 脚本(起点行 %d) 第 %d 行多余括号 %s"
                                      % (rel, line0, line, c))
                    else:
                        o, ol = stack.pop()
                        if pairs[o] != c:
                            errors.append(
                                "[ternary] %s 脚本(起点行 %d) 括号不配对：%s(第%d行) 被 %s(第%d行) 闭合"
                                % (rel, line0, o, ol, c, line)
                            )
                i += 1
            for o, ol in stack:
                errors.append("[ternary] %s 脚本(起点行 %d) 第 %d 行括号 %s 未闭合"
                              % (rel, line0, ol, o))

            # 3) 三元缺 else：`? '...';` 直接以分号结束
            for tm in re.finditer(r"\?\s*'(?:[^'\\]|\\.)*'\s*;", js):
                start = tm.start()
                j = start - 1
                while j >= 0 and js[j].isspace():
                    j -= 1
                if j >= 0 and js[j] == "+":
                    continue
                tline = js[:start].count("\n") + 1
                errors.append(
                    "[ternary] %s 脚本(起点行 %d) 第 %d 行三元表达式缺少 else 分支: %s"
                    % (rel, line0, tline, js[start : start + 80])
                )



# --- HTML 级 guard 语义断言（基准：country/scripts/site_meta.py 的真实产出结构） ---
GUARD_LOCAL_HOSTS = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]")
GUARD_HOSTNAME_READ_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*=\s*\(\s*location\s*\.\s*hostname")
GUARD_INSERT_RE = re.compile(r"\.\s*(?:appendChild|append|insertBefore|prepend)\s*\(")
GUARD_CREATE_SCRIPT_RE = re.compile(r"document\s*\.\s*createElement\s*\(\s*['\"]script['\"]\s*\)")
STATIC_GA4_TAG_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*[\"']https://www\.googletagmanager\.com/gtag/js", re.I
)
STATIC_ADS_TAG_RE = re.compile(
    r"<script\b[^>]*\bsrc\s*=\s*[\"']https://pagead2\.googlesyndication\.com/pagead/js/adsbygoogle\.js",
    re.I,
)


def guard_block_pattern(key):
    """匹配带 guard marker 的脚本块，key 为 ga4 / ads。"""
    return re.compile(r'<script\b[^>]*data-%s-guard="1"[^>]*>(.*?)</script>' % key, re.S | re.I)


def check_html_guard_block(rel_page, label, block, expected_url, ga_id=None):
    """校验单个页面内 guard 脚本块的语义，而非只认 marker 字符串。

    要求：IIFE 包裹、读取 location.hostname、拦截空 hostname 与五种本机 hostname、
    hostname 判断先于外部脚本插入文档、通过动态 script.src 加载预期第三方地址。
    ::1 与 [::1] 在源码层面各自独立要求，不假设两者运行时 hostname 表现相同。
    """
    prefix = "[tracking-guard] %s %s" % (rel_page, label)
    if not re.search(r"\(\s*function\s*\(\s*\)\s*\{", block) or not re.search(
        r"\}\s*\)\s*\(\s*\)", block
    ):
        errors.append("%s guard 未用 IIFE 包裹，判断作用域不可控" % prefix)
    host_var = None
    host_read = GUARD_HOSTNAME_READ_RE.search(block)
    if host_read:
        host_var = host_read.group(1)
        host_guard_pos = host_read.start()
    else:
        host_guard_pos = block.find("location.hostname")
        if host_guard_pos < 0:
            errors.append("%s guard 未读取 location.hostname，无法识别本机访问" % prefix)
    if host_var:
        empty_patterns = (
            r"!\s*%s\b" % re.escape(host_var),
            r"%s\s*===?\s*['\"]{2}" % re.escape(host_var),
            r"%s\s*\.\s*length\s*===?\s*0" % re.escape(host_var),
        )
        if not any(re.search(pat, block) for pat in empty_patterns):
            errors.append("%s guard 未拦截空 hostname（file:// 打开时会加载生产脚本）" % prefix)
        for host in GUARD_LOCAL_HOSTS:
            if not re.search(
                r"%s\s*===?\s*['\"]%s['\"]" % (re.escape(host_var), re.escape(host)),
                block,
                re.I,
            ):
                errors.append("%s guard 未拦截本机 hostname %s" % (prefix, host))
    else:
        for host in GUARD_LOCAL_HOSTS:
            if host not in block:
                errors.append("%s guard 未拦截本机 hostname %s" % (prefix, host))
    if not GUARD_CREATE_SCRIPT_RE.search(block):
        errors.append("%s guard 未通过 document.createElement('script') 动态加载脚本" % prefix)
    src_values = re.findall(r"\.\s*src\s*=\s*['\"]([^'\"]+)['\"]", block)
    if not src_values:
        errors.append("%s guard 缺少动态 script.src 赋值，外部脚本不会被加载" % prefix)
    else:
        matched = [value for value in src_values if expected_url in value]
        if not matched:
            errors.append(
                "%s guard 动态 src 未指向预期地址 %s（实际：%s）"
                % (prefix, expected_url, ", ".join(src_values))
            )
        elif ga_id and not any(ga_id in value for value in matched):
            errors.append("%s guard 动态 src 未携带生产 GA4 ID %s" % (prefix, ga_id))
    insert_match = GUARD_INSERT_RE.search(block)
    if not insert_match:
        errors.append("%s guard 未把脚本插入文档，仅有 src 不会触发浏览器请求" % prefix)
    elif host_guard_pos >= 0 and host_guard_pos > insert_match.start():
        errors.append(
            "%s guard 先加载外部脚本再判断 hostname，本机访问仍会请求生产脚本" % prefix
        )


def check_tracking_guard_templates():
    """商业化脚本模板必须在本机 hostname 上跳过 GA4 / AdSense 外部加载。"""
    import importlib.util

    rel = "country/scripts/site_meta.py"
    module_path = os.path.join(ROOT, rel)
    if not os.path.isfile(module_path):
        errors.append("[tracking-guard] 缺少公共模板 %s" % rel)
        return

    spec = importlib.util.spec_from_file_location("country_site_meta", module_path)
    if spec is None or spec.loader is None:
        errors.append("[tracking-guard] 无法加载公共模板 %s" % rel)
        return
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        errors.append("[tracking-guard] 公共模板无法导入：%s" % exc)
        return

    ga4_url = "googletagmanager.com/gtag/js"
    ads_url = "pagead2.googlesyndication.com/pagead/js/adsbygoogle.js"
    checks = (
        ("GA4", module.analytics(), "data-ga4-guard", ga4_url),
        ("AdSense", module.adsense_head(), "data-ads-guard", ads_url),
    )
    local_hosts = ("localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]")
    for label, snippet, marker, external_url in checks:
        if marker not in snippet:
            errors.append("[tracking-guard] %s 模板缺少 %s" % (label, marker))
        if external_url not in snippet:
            errors.append("[tracking-guard] %s 模板缺少预期外部加载地址" % label)
        if "document.createElement('script')" not in snippet:
            errors.append("[tracking-guard] %s 必须通过 hostname 判断后动态加载脚本" % label)
        if "location.hostname" not in snippet:
            errors.append("[tracking-guard] %s 模板未读取 location.hostname" % label)
        if "!h" not in snippet:
            # file:// 直接打开时 location.hostname 为空，缺这一条会把本机当生产环境
            errors.append(
                "[tracking-guard] %s 模板未拦截空 hostname（file:// 打开时会加载生产脚本）" % label
            )
        for host in local_hosts:
            if host not in snippet:
                errors.append("[tracking-guard] %s 模板未拦截本机 hostname %s" % (label, host))
        if re.search(r"<script\b[^>]+\bsrc=", snippet):
            errors.append("[tracking-guard] %s 仍使用无条件静态外部脚本标签" % label)

    # 迁移不得破坏广告位初始化：ad_unit() 仍需 adsbygoogle.push
    ad_unit_snippet = module.ad_unit()
    if 'class="adsbygoogle"' not in ad_unit_snippet:
        errors.append("[tracking-guard] ad_unit() 输出缺少 adsbygoogle 广告容器")
    elif "(adsbygoogle=window.adsbygoogle||[]).push" not in ad_unit_snippet:
        errors.append("[tracking-guard] ad_unit() 输出缺少 adsbygoogle.push，广告位不会初始化")

    # 生成器源码里不允许出现无条件静态外部脚本标签（正则用字面量拼接，避免自匹配）
    static_patterns = (
        (re.compile(r'<script[^>]+src="https://www\.' + r"googletagmanager\.com/gtag/js"), "GA4"),
        (
            re.compile(r'<script[^>]+src="https://pagead2\.' + r"googlesyndication\.com/pagead/js/adsbygoogle\.js"),
            "AdSense",
        ),
    )
    for base in ("scripts", "country/scripts"):
        for py in sorted(glob.glob(os.path.join(ROOT, base, "**", "*.py"), recursive=True)):
            try:
                src = io_open(py)
            except OSError:
                continue
            rel_py = os.path.relpath(py, ROOT).replace(os.sep, "/")
            for pattern, name in static_patterns:
                if pattern.search(src):
                    errors.append(
                        "[tracking-guard] %s 用静态标签加载 %s，必须改为 hostname guard 后动态加载"
                        % (rel_py, name)
                    )

    # 全站 HTML：任何 GA4 / AdSense 外部加载都必须带 guard，同页不得重复加载
    # 除 marker / 计数外，逐个页面做 guard 语义断言（GA4 与 AdSense 独立检查）
    ga4_pages = 0
    ads_pages = 0
    unguarded_ga4 = []
    missing_ads_guard = []
    duplicated = []
    # 页面归属判定不能只看外部地址：删掉动态 src 或把地址写错时仍须识别为追踪页面
    guard_specs = (
        (
            "GA4",
            ga4_url,
            'data-ga4-guard="1"',
            "ga4",
            module.GA_ID,
            STATIC_GA4_TAG_RE,
            ("googletagmanager.com/gtag/js", 'data-ga4-guard="1"', "gtag("),
        ),
        (
            "AdSense",
            ads_url,
            'data-ads-guard="1"',
            "ads",
            None,
            STATIC_ADS_TAG_RE,
            ("adsbygoogle.js", 'data-ads-guard="1"'),
        ),
    )
    for page in sorted(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True)):
        try:
            body = io_open(page)
        except OSError:
            continue
        rel_page = os.path.relpath(page, ROOT).replace(os.sep, "/")
        for label, url, marker, key, ga_id, static_re, hints in guard_specs:
            if not any(hint in body for hint in hints):
                continue
            if label == "GA4":
                ga4_pages += 1
            else:
                ads_pages += 1
            blocks = guard_block_pattern(key).findall(body)
            if marker not in body or not blocks:
                if label == "GA4":
                    unguarded_ga4.append(rel_page)
                else:
                    missing_ads_guard.append(rel_page)
            if body.count(url) > 1:
                duplicated.append("%s 重复加载 %s" % (rel_page, label))
            if static_re.search(body):
                errors.append(
                    "[tracking-guard] %s 存在绕过 guard 的静态 %s 外部标签" % (rel_page, label)
                )
            if label == "GA4":
                for gid in sorted(set(re.findall(r"gtag/js\?id=([A-Za-z0-9\-]+)", body))):
                    if gid != module.GA_ID:
                        errors.append("[tracking-guard] %s 使用非生产 GA4 ID %s" % (rel_page, gid))
            if len(blocks) > 1:
                errors.append(
                    "[tracking-guard] %s 存在 %d 个 %s guard 块，必须唯一"
                    % (rel_page, len(blocks), label)
                )
            elif len(blocks) == 1:
                check_html_guard_block(rel_page, label, blocks[0], url, ga_id)

    for page in unguarded_ga4:
        errors.append("[tracking-guard] %s 仍以静态标签加载 GA4，本机访问会污染生产统计" % page)
    for page in missing_ads_guard:
        errors.append("[tracking-guard] %s 含 AdSense 加载器但缺少 guard" % page)
    for item in duplicated:
        errors.append("[tracking-guard] %s" % item)

    print(
        "[tracking-guard] 公共模板 GA4 / AdSense 均有本机 hostname 保护；"
        "全站 GA4 页面 %d（未迁移 %d），AdSense 页面 %d（缺 guard %d）"
        % (ga4_pages, len(unguarded_ga4), ads_pages, len(missing_ads_guard))
    )


AD_SLOT_PAGES = ("index.html",) + tuple(
    "%s/index.html" % lang for lang in ("en", "ja", "ko", "bo", "yue", "es", "fr", "pt", "ru")
)


# ---------------------------------------------------------------------------
# 轻量 JS token 结构分析（不是 AST）
#
# Python 无法解析 JavaScript，因此这里不使用 Python AST。旧实现依赖固定字符串
# （如 "if(!adBoxReady(box)) return;"）与 240 字符窗口，产生两类问题：
#   * 漏报：只要字符串还在就通过，批量提前写 adInit / 空块幂等也能 PASS；
#   * 误报：仅调整空格、缩进或把 rAF 回调改成具名都会 FAIL。
# 这里改为先把目标函数体词法切分为 token 序列，再基于 token 顺序 + 括号配平做
# 结构化断言：
#   * adBoxReady 的每类拒绝必须是「条件命中 + 分支以 return/continue/throw 终止」；
#   * dataset.adInit 的写入必须落在某个分支块内，且该块内写之前存在终止型就绪守卫；
#   * rAF 补初始化必须是 requestAnimationFrame 的「实参函数体」里调用 initAds，
#     匿名 / 具名回调、箭头函数都算通过。
# 这能校验控制流先后与终止语义，但不等同于完整 AST / 类型语义分析，也不能证明
# 运行期行为；运行期结论仍须 mock 或线上数据支撑。
# ---------------------------------------------------------------------------

_JS_TOKEN_RE = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<comment>//[^\n]*|/\*.*?\*/)
    | (?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)
    | (?P<num>\d+(?:\.\d+)?)
    | (?P<id>[A-Za-z_$][A-Za-z0-9_$]*)
    | (?P<op>===|!==|==|!=|=>|\|\||&&|\+\+|--|[{}()\[\];,.<>=+\-*/%!?:~^&|])
    """,
    re.X | re.S,
)

_JS_OPEN_CLOSE = {"{": "}", "(": ")", "[": "]"}
_JS_TERMINATORS = ("return", "continue", "throw")


def _js_tokens(src):
    """把 JS 源码切成 (kind, value, offset) token 序列，丢弃空白与注释。"""
    toks = []
    for m in _JS_TOKEN_RE.finditer(src):
        kind = m.lastgroup
        if kind in ("ws", "comment"):
            continue
        toks.append((kind, m.group(0), m.start()))
    return toks


def _js_v(toks, i):
    return toks[i][1] if 0 <= i < len(toks) else ""


def _js_text(toks, start, end=None):
    """token 区间还原成无空白的规范化文本，用于与格式无关的比对。"""
    end = len(toks) if end is None else end
    return "".join(t[1] for t in toks[start:end])


def _js_line_of(src, pos):
    return src.count("\n", 0, pos) + 1


def _js_match(toks, i):
    """toks[i] 这个开括号对应的闭括号下标（按同类型括号配平）。"""
    open_tok = _js_v(toks, i)
    close_tok = _JS_OPEN_CLOSE.get(open_tok)
    if not close_tok:
        return i
    depth = 0
    for j in range(i, len(toks)):
        v = _js_v(toks, j)
        if v == open_tok:
            depth += 1
        elif v == close_tok:
            depth -= 1
            if depth == 0:
                return j
    return len(toks) - 1


def _js_branch(toks, i, end):
    """解析 i 起始的语句分支，返回 (body_start, body_end, next_index)。"""
    if i >= end:
        return (i, i, i)
    if _js_v(toks, i) == "{":
        close = _js_match(toks, i)
        return (i + 1, close, close + 1)
    j = i
    depth = 0
    while j < end:
        v = _js_v(toks, j)
        if v in ("{", "(", "["):
            depth += 1
        elif v in ("}", ")", "]"):
            depth -= 1
            if depth < 0:
                return (i, j, j)
        elif v == ";" and depth == 0:
            return (i, j + 1, j + 1)
        j += 1
    return (i, j, j)


def _js_if_list(toks, start, end):
    """列出区间内所有 if 语句。

    返回 (if_index, cond_start, cond_end, then_start, then_end, else_branch)。
    """
    out = []
    for i in range(start, end):
        if _js_v(toks, i) != "if" or _js_v(toks, i + 1) != "(":
            continue
        cond_end = _js_match(toks, i + 1)
        then_start, then_end, nxt = _js_branch(toks, cond_end + 1, end)
        else_branch = None
        if nxt < end and _js_v(toks, nxt) == "else":
            es, ee, _nxt = _js_branch(toks, nxt + 1, end)
            else_branch = (es, ee)
        out.append((i, i + 2, cond_end, then_start, then_end, else_branch))
    return out


def _js_function_bodies(toks, name, start=0, end=None):
    """定位 function name(...){...} 与 name = function(...){...} 的函数体区间。"""
    end = len(toks) if end is None else end
    spans = []
    for i in range(start, end - 1):
        if _js_v(toks, i) != "function" or _js_v(toks, i + 1) != name:
            continue
        j = i + 2
        if _js_v(toks, j) == "(":
            j = _js_match(toks, j) + 1
        if _js_v(toks, j) == "{":
            spans.append((j + 1, _js_match(toks, j)))
    for i in range(start, end - 2):
        if _js_v(toks, i) != name or _js_v(toks, i + 1) != "=":
            continue
        if _js_v(toks, i + 2) != "function":
            continue
        j = i + 3
        if j < end and toks[j][0] == "id":
            j += 1
        if _js_v(toks, j) == "(":
            j = _js_match(toks, j) + 1
        if _js_v(toks, j) == "{":
            spans.append((j + 1, _js_match(toks, j)))
    return spans


def _js_ready_guards(toks, start, end):
    """收集「取反 adBoxReady 且拒绝分支会终止」的就绪守卫 if 语句。"""
    guards = []
    for if_index, cs, ce, ts, te, _else in _js_if_list(toks, start, end):
        cond = _js_text(toks, cs, ce)
        if "!adBoxReady(" not in cond:
            continue
        terminated = any(_js_v(toks, k) in _JS_TERMINATORS for k in range(ts, te))
        guards.append({"index": if_index, "cond": cond, "terminated": terminated})
    return guards


def _js_inner_blocks(toks, start, end):
    """区间内所有嵌套块（函数体 / for·while 体），用作「分支边界」。"""
    blocks = []
    for i in range(start, end):
        v = _js_v(toks, i)
        j = -1
        if v == "function":
            j = i + 1
            if j < end and toks[j][0] == "id":
                j += 1
            if _js_v(toks, j) == "(":
                j = _js_match(toks, j) + 1
        elif v in ("for", "while"):
            j = i + 1
            if _js_v(toks, j) == "(":
                j = _js_match(toks, j) + 1
        if j >= 0 and _js_v(toks, j) == "{":
            blocks.append((j + 1, _js_match(toks, j)))
    return blocks


def _js_ad_init_writes(toks, start, end):
    """列出区间内 dataset.adInit 的写入位置（排除 === / == 读取）。"""
    hits = []
    for i in range(start, max(start, end - 3)):
        if _js_v(toks, i) != "dataset" or _js_v(toks, i + 1) != "." or _js_v(toks, i + 2) != "adInit":
            continue
        if _js_v(toks, i + 3) == "=":
            hits.append(i)
    return hits


def _js_raf_init_hits(toks, start, end):
    """列出 requestAnimationFrame 实参函数体内调用 initAds 的位置（匿名/具名/箭头均可）。"""
    hits = []
    for i in range(start, end):
        if _js_v(toks, i) != "requestAnimationFrame" or _js_v(toks, i + 1) != "(":
            continue
        close = _js_match(toks, i + 1)
        arg = _js_text(toks, i + 2, close)
        if not (arg.startswith("function") or arg.startswith("(") or "=>" in arg):
            continue
        if "initAds(" not in arg:
            continue
        hits.append((i, close))
    return hits


def _js_enclosing_block(toks, index):
    """返回包含 index 的最内层 {} 块区间。"""
    depth = 0
    for i in range(index - 1, -1, -1):
        v = _js_v(toks, i)
        if v == "}":
            depth += 1
        elif v == "{":
            if depth == 0:
                return (i + 1, _js_match(toks, i))
            depth -= 1
    return None


def check_ad_slot_readiness():
    """广告位初始化必须经过统一就绪判断（P0 隐藏广告请求回归断言）。

    规则：已初始化 / 无布局盒 / visibility:hidden 三种状态一律拒绝初始化，
    且未就绪时绝不能写入 dataset.adInit（否则恢复可见后永久空槽）。
    ADHD 关闭与 share-mode restore 后必须在 requestAnimationFrame 内重新判断。

    断言基于 JS token 结构与括号配平，而非固定字符串与字符窗口，因此：
    * 空格 / 换行 / 缩进 / rAF 回调是否具名等纯格式差异不再触发误报；
    * 就绪守卫必须出现在 adInit 写入之前且拒绝分支必须终止，提前批量写入
      adInit、把幂等拒绝改成空块都会被判为失败。
    """
    ready_needles = (
        (("dataset.adInit==='1'", 'dataset.adInit=="1"', "dataset.adInit=='1'"),
         "未拒绝已初始化容器"),
        (("getClientRects().length===0", "getClientRects().length==0"),
         "未拒绝无布局盒（display:none / 未渲染）容器"),
        (("visibility==='hidden'", 'visibility=="hidden"'),
         "未拒绝 visibility:hidden 容器"),
    )

    for rel_page in AD_SLOT_PAGES:
        path = os.path.join(ROOT, rel_page)
        if not os.path.isfile(path):
            errors.append("[ad-slot] 缺少页面 %s" % rel_page)
            continue
        try:
            body = io_open(path)
        except OSError:
            errors.append("[ad-slot] 无法读取 %s" % rel_page)
            continue

        toks = _js_tokens(body)

        # --- adBoxReady：三类拒绝都必须存在，且拒绝分支必须终止（M3 / M4 / M7） ---
        ready_spans = _js_function_bodies(toks, "adBoxReady")
        if not ready_spans:
            errors.append("[ad-slot] %s 缺少统一就绪判断函数 adBoxReady()" % rel_page)
            continue
        ready_start, ready_end = ready_spans[0]
        ready_ifs = _js_if_list(toks, ready_start, ready_end)
        for needles, desc in ready_needles:
            hit = None
            for if_index, cs, ce, ts, te, _else in ready_ifs:
                cond = _js_text(toks, cs, ce)
                if any(n in cond for n in needles):
                    hit = (ts, te)
                    break
            if hit is None:
                errors.append("[ad-slot] %s 的 adBoxReady 未生效：%s" % (rel_page, desc))
                continue
            if "returnfalse" not in _js_text(toks, hit[0], hit[1]):
                errors.append(
                    "[ad-slot] %s 的 adBoxReady 拒绝分支未终止：%s 时没有 return false，"
                    "该状态不会被拒绝" % (rel_page, desc)
                )
        if "returntrue" not in _js_text(toks, ready_start, ready_end):
            errors.append("[ad-slot] %s 的 adBoxReady 未返回 false 拒绝初始化" % rel_page)

        # --- initAds：初始化标记必须写在终止型就绪守卫之后（M2 / M6） ---
        init_spans = _js_function_bodies(toks, "initAds")
        if not init_spans:
            errors.append("[ad-slot] %s 未找到 initAds() 定义" % rel_page)
            continue
        init_start, init_end = init_spans[0]
        guards = _js_ready_guards(toks, init_start, init_end)
        blocks = _js_inner_blocks(toks, init_start, init_end)
        for w in _js_ad_init_writes(toks, init_start, init_end):
            enclosing = [(bs, be) for bs, be in blocks if bs <= w < be]
            guarded = False
            if enclosing:
                bs, be = min(enclosing, key=lambda p: p[1] - p[0])
                for g in guards:
                    if g["terminated"] and bs <= g["index"] < be and g["index"] < w:
                        guarded = True
                        break
            if not guarded:
                errors.append(
                    "[ad-slot] %s:%d 在未通过 adBoxReady 检查时就写入 dataset.adInit，"
                    "会让隐藏容器变永久空槽"
                    % (rel_page, _js_line_of(body, toks[w][2]))
                )
        if len(guards) < 2:
            errors.append(
                "[ad-slot] %s 的 initAds() 未在两个分支都调用 adBoxReady，存在绕过就绪判断的初始化路径"
                % rel_page
            )
        for if_index, cs, ce, ts, te, _else in _js_if_list(toks, init_start, init_end):
            if "dataset.adInit" in _js_text(toks, cs, ce):
                errors.append(
                    "[ad-slot] %s 的 initAds() 仍使用仅判 adInit 的幂等逻辑，会为隐藏容器发起请求"
                    % rel_page
                )
                break

        # --- ADHD 关闭分支：补初始化必须由 else 分支内的 rAF 承载（M1） ---
        adhd_spans = _js_function_bodies(toks, "toggleAdhd")
        if not adhd_spans:
            errors.append("[ad-slot] %s 未找到 toggleAdhd()，无法确认 ADHD 关闭后的补初始化" % rel_page)
        else:
            adhd_start, adhd_end = adhd_spans[0]
            else_branches = [item[5] for item in _js_if_list(toks, adhd_start, adhd_end) if item[5]]
            raf_hits = _js_raf_init_hits(toks, adhd_start, adhd_end)
            raf_in_else = [
                hit for hit in raf_hits
                if any(es <= hit[0] < ee for es, ee in else_branches)
            ]
            if not raf_in_else:
                errors.append(
                    "[ad-slot] %s 的 toggleAdhd 关闭 ADHD 后未在 rAF 中补初始化广告位，"
                    "恢复可见后可能永久空槽" % rel_page
                )
            if not else_branches:
                errors.append(
                    "[ad-slot] %s 的 toggleAdhd 未使用 else 分支承载关闭后的补初始化（与主站实现分叉）"
                    % rel_page
                )

        # --- share-mode restore 之后必须补一次 rAF 初始化（M5） ---
        share_targets = ("classList.remove('share-mode')", 'classList.remove("share-mode")')
        for i in range(0, max(0, len(toks) - 5)):
            if _js_text(toks, i, i + 6) not in share_targets:
                continue
            block = _js_enclosing_block(toks, i)
            if not block:
                continue
            if not _js_raf_init_hits(toks, i, block[1]):
                errors.append(
                    "[ad-slot] %s 的 share-mode restore 之后未在 rAF 中补初始化广告位" % rel_page
                )
                break


def check_branch_isolation():
    """草稿隔离：main 分支不得携带会被 Pages 发布的草稿内容。

    规则（任一命中即失败）：
    1) country/updates/_drafts/ 下除 README.md 外存在被 Git 跟踪的文件；
    2) country/updates/_rejected/ 下存在被 Git 跟踪的文件；
    3) 正式产出文件（updates 首页 / 候选数据）中出现 _drafts/ 或 _rejected/ 的路径引用。
    草稿只应停留在 drafts 分支，未经审核不得混入 main。
    """
    import subprocess

    def tracked(prefix):
        try:
            out = subprocess.check_output(
                ["git", "-C", ROOT, "ls-files", prefix], text=True,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            return None  # 非 Git 环境（如纯源码包）跳过该检查
        return [x for x in out.splitlines() if x.strip()]

    drafts = tracked("country/updates/_drafts")
    if drafts is not None:
        leaked = [f for f in drafts if os.path.basename(f) != "README.md"]
        for f in leaked:
            errors.append(
                "[branch-isolation] %s 属于草稿，不应存在于 main 分支" % f
            )

    rejected = tracked("country/updates/_rejected")
    if rejected is not None:
        for f in rejected:
            errors.append(
                "[branch-isolation] %s 属于已淘汰内容，不应存在于 main 分支" % f
            )

    ref_targets = [
        "country/updates/index.html",
        "country/updates/candidates.json",
        "country/updates/candidates_scored.json",
    ]
    for rel in ref_targets:
        fp = os.path.join(ROOT, rel)
        if not os.path.exists(fp):
            continue
        try:
            body = io_open(fp)
        except Exception:
            continue
        for bad in ("_drafts/", "_rejected/"):
            if bad in body:
                errors.append(
                    "[branch-isolation] %s 引用了未发布目录 %s" % (rel, bad)
                )


def io_open(fp):
    import io as _io
    return _io.open(fp, encoding="utf-8").read()


def main():
    check_links()
    check_hreflang()
    check_lang_switch()
    check_tag_pairs()
    check_lang_mirror_parity()
    check_tracking_guard_templates()
    check_ternary()
    check_ad_slot_readiness()
    check_branch_isolation()
    if errors:
        print("CHECK FAILED: %d 个问题" % len(errors))
        for e in errors:
            print(" -", e)
        sys.exit(1)
    if warnings:
        print("提示: %d 条非阻断警告" % len(warnings))
        for w in warnings:
            print(" -", w)
    print(
        "CHECK PASSED: 死链 / hreflang / lang-switch / 标签配对 / 语种页计数一致 / 追踪脚本本机保护 / JS 三元表达式 / 广告位就绪判断 / 草稿隔离 全部通过 (%d 个 HTML)"
        % len(glob.glob(os.path.join(ROOT, "**", "*.html"), recursive=True))
    )


if __name__ == "__main__":
    main()
