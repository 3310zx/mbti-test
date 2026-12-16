#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""404.html 多语言与 Cookie 横幅体检。

404.html 是 10 语言单文件：GitHub Pages 只允许根目录存在一个 404.html，
语言切换靠 JS 读 URL 前缀（/en/、/ja/ ...）即时翻译，不存在各语言的独立
HTML 文件，因此 check_site.py 的"11 条 hreflang"规则对它不适用，
该页已列入 check_site.py 的 HREFLANG_EXEMPT。本脚本补回它的结构校验：

  1. 语言前缀表 PREFIX 的 10 个语言必须与 404.html 支持的语言集合一致；
  2. i18n 字典 S 必须包含全部 10 个语言块，且每块含必需文案键；
  3. Cookie 横幅逻辑必须存在（mbti_cookie_ok 读写 + 同意按钮 + 高度跟随）。

用法: python3 scripts/check_404_i18n.py
任一检查失败输出详情并以 exit 1 退出。
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(ROOT, "404.html")

# 语言代码与全站 10 语言镜像保持一致（zh 为默认，其余 9 种按 URL 前缀切换）。
EXPECTED_LANGS = ("zh-CN", "en", "ja", "ko", "fr", "ru", "bo", "yue", "es", "pt")

# 每个语言块必须给出的文案键（缺任一即该语言会回退中文或显示空白）。
REQUIRED_KEYS = (
    "htmlLang",
    "title",
    "h1",
    "desc",
    "foot",
    "aria",
    "cookie",
    "cookieOk",
    "langLabel",
)

# Cookie 横幅必要条件：写入的存储键、横幅节点、同意按钮、高度跟随（防止遮挡页脚）。
COOKIE_MARKERS = (
    "mbti_cookie_ok",
    "cookieBanner",
    "cookieOk",
    "paddingBottom",
)

errors = []


def lang_block(text, start, end):
    """取出某个语言块的文本。"""
    return text[start:end]


def check_prefix(text):
    m = re.search(r"var\s+PREFIX\s*=\s*\{(.*?)\};", text, re.S)
    if not m:
        errors.append("[PREFIX] 未找到语言前缀表 var PREFIX = {...}")
        return
    values = re.findall(r"\w+\s*:\s*'([^']*)'", m.group(1))
    if sorted(values) != sorted(EXPECTED_LANGS):
        errors.append(
            "[PREFIX] 语言集合不一致: 期望 %s 实际 %s"
            % (sorted(EXPECTED_LANGS), sorted(values))
        )


def check_langs(text):
    i = text.find("var S = {")
    j = text.find("var PREFIX = {")
    if i < 0:
        errors.append("[S] 未找到 i18n 字典 var S = {...}")
        return
    if j <= i:
        errors.append("[S] 字典 S 之后未找到 PREFIX，无法切分语言块")
        return
    block = text[i:j]

    found = {}
    for lang in EXPECTED_LANGS:
        pat = r"(?:'%s'|\"%s\"|(?<![\w-])%s)\s*:\s*\{" % (
            re.escape(lang),
            re.escape(lang),
            re.escape(lang),
        )
        m = re.search(pat, block)
        if m:
            found[lang] = m.start()
        else:
            errors.append("[S] 缺少语言块: %s" % lang)

    if not found:
        return

    ordered = sorted(found.items(), key=lambda kv: kv[1])
    for idx, (lang, start) in enumerate(ordered):
        end = ordered[idx + 1][1] if idx + 1 < len(ordered) else len(block)
        seg = lang_block(block, start, end)
        for key in REQUIRED_KEYS:
            if not re.search(r"(?<![\w-])%s\s*:" % re.escape(key), seg):
                errors.append("[S] %s 缺少文案键: %s" % (lang, key))


def check_cookie(text):
    for marker in COOKIE_MARKERS:
        if marker not in text:
            errors.append("[Cookie] 缺少必要实现: %s" % marker)


def main():
    if not os.path.exists(PAGE):
        print("CHECK FAILED: 缺少 404.html")
        return 1
    text = open(PAGE, encoding="utf-8").read()
    check_prefix(text)
    check_langs(text)
    check_cookie(text)
    if errors:
        print("CHECK FAILED: %d 个问题" % len(errors))
        for e in errors:
            print(" - %s" % e)
        return 1
    print(
        "CHECK PASSED: 404.html 多语言 %d 种齐全 / Cookie 横幅实现完整"
        % len(EXPECTED_LANGS)
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
