"""标准库实现的最小 YAML 子集解析器。

只覆盖 country/updates 配置需要的语法：块状映射、块状序列、标量（字符串/整数/布尔）、
注释与引号。仓库运行环境没有 PyYAML，且 workflow 只用 python3 标准库，故自实现。

不支持的语法（出现即抛 ValueError，避免静默错解）：锚点/引用（& *）、多行标量（| >）、
流式集合（{} []）、标签（!!）。
"""
import re

_INT_RE = re.compile(r"^-?\d+$")


def _strip_comment(line):
    quote = None
    out = []
    for i, ch in enumerate(line):
        if quote:
            out.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            out.append(ch)
            continue
        if ch == "#" and (i == 0 or line[i - 1] in " \t"):
            break
        out.append(ch)
    return "".join(out).rstrip()


def _tokenize(text):
    tokens = []
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line.strip():
            continue
        stripped = line.lstrip(" ")
        if "\t" in line[:len(line) - len(stripped)]:
            raise ValueError("YAML 子集解析器不支持制表符缩进：%r" % raw)
        indent = len(line) - len(stripped)
        if stripped == "-" or stripped.startswith("- "):
            tokens.append((indent, True, stripped[1:].strip()))
        else:
            tokens.append((indent, False, stripped))
    return tokens


def _scalar(text):
    text = text.strip()
    if not text:
        return None
    if text[0] in "\"'" and text[-1] == text[0] and len(text) >= 2:
        return text[1:-1]
    if text in ("true", "True", "TRUE"):
        return True
    if text in ("false", "False", "FALSE"):
        return False
    if text in ("null", "~", "Null", "NULL"):
        return None
    if _INT_RE.match(text):
        return int(text)
    for bad in ("{", "[", "&", "*", "|", ">", "!!"):
        if text.startswith(bad):
            raise ValueError("YAML 子集解析器不支持该标量语法：%r" % text)
    return text


def _split_key(text):
    if ":" not in text:
        raise ValueError("YAML 子集解析器：期望 'key: value'，实际 %r" % text)
    key, rest = text.split(":", 1)
    return key.strip(), rest.strip()


def _parse_map(tokens, i, indent, target=None):
    node = {} if target is None else target
    n = len(tokens)
    while i < n:
        cur_indent, is_dash, text = tokens[i]
        if cur_indent < indent or (cur_indent == indent and is_dash):
            break
        if cur_indent > indent:
            raise ValueError("YAML 子集解析器：缩进异常，行 %r" % text)
        key, rest = _split_key(text)
        i += 1
        if rest:
            node[key] = _scalar(rest)
            continue
        if i < n and tokens[i][0] > indent:
            node[key], i = _parse_node(tokens, i, tokens[i][0])
        else:
            node[key] = None
    return node, i


def _parse_list(tokens, i, indent):
    items = []
    n = len(tokens)
    while i < n:
        cur_indent, is_dash, text = tokens[i]
        if cur_indent != indent or not is_dash:
            break
        if not text:
            i += 1
            if i >= n or tokens[i][0] <= indent:
                items.append(None)
                continue
            value, i = _parse_node(tokens, i, tokens[i][0])
            items.append(value)
            continue
        # "- key: value" 形式：首键与本项剩余键合并成 dict
        if ":" in text:
            key, rest = _split_key(text)
            item = {}
            i += 1
            if rest:
                item[key] = _scalar(rest)
            elif i < n and tokens[i][0] > indent:
                item[key], i = _parse_node(tokens, i, tokens[i][0])
            else:
                item[key] = None
            while i < n and tokens[i][0] > indent and not tokens[i][1]:
                _, i = _parse_map(tokens, i, tokens[i][0], item)
            if i < n and tokens[i][0] > indent and tokens[i][1]:
                # 本项下无键名直接跟随列表：作为附加块保存，避免丢数据
                extra, i = _parse_node(tokens, i, tokens[i][0])
                item.setdefault("_extra_blocks", []).append(extra)
            items.append(item)
            continue
        items.append(_scalar(text))
        i += 1
    return items, i


def _parse_node(tokens, i, indent):
    if tokens[i][1]:
        return _parse_list(tokens, i, indent)
    return _parse_map(tokens, i, indent)


def loads(text):
    tokens = _tokenize(text or "")
    if not tokens:
        return {}
    value, i = _parse_node(tokens, 0, tokens[0][0])
    if i != len(tokens):
        raise ValueError("YAML 子集解析器：存在未消费的行 %r" % (tokens[i],))
    return value


def load_file(path):
    with open(path, encoding="utf-8") as fh:
        return loads(fh.read())
