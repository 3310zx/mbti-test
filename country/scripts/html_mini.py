"""极简 HTML 解析 + CSS 选择器子集引擎（标准库实现，供 fetch_updates.py 使用）。

支持的选择器语法：
  复合选择器：tag / .class / #id / [attr] / [attr=value] / tag.class / *（均可组合）
  组合符：' '(后代)  '>'(子元素)
  取值后缀：::text 取后代文本，::attr(name) 取属性
不支持：伪类、兄弟组合符、属性包含匹配等。够用即可。
"""
from html.parser import HTMLParser

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "text_parts")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent

    def attr(self, name):
        return self.attrs.get(name, "")

    def text(self):
        buf = []
        stack = [self]
        while stack:
            n = stack.pop()
            if isinstance(n, str):
                buf.append(n)
                continue
            for c in reversed(n.children):
                stack.append(c)
        return "".join(buf)


class _TreeBuilder(HTMLParser):
    def __init__(self):
        HTMLParser.__init__(self, convert_charrefs=True)
        self.root = Node("#document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k.lower(): (v if v is not None else "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, {k.lower(): (v if v is not None else "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_html(text):
    b = _TreeBuilder()
    b.feed(text)
    b.close()
    return b.root


def _parse_compound(token):
    """把 'div.card[a=b]#x' 解析为 (tag, ids, classes, attrs)。"""
    import re
    tag = None
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9-]*)", token)
    if m:
        tag = m.group(1).lower()
        token = token[m.end():]
    ids, classes, attrs = [], [], []
    for part in re.findall(r"(#[^.#\[\]]+|\.(?:\\.|[^.#\[\]])+|\[[^\]]*\])", token):
        if part.startswith("#"):
            ids.append(part[1:])
        elif part.startswith("."):
            classes.append(part[1:].replace("\\", ""))
        else:
            body = part[1:-1]
            if "=" in body:
                k, v = body.split("=", 1)
                attrs.append((k.strip().lower(), v.strip().strip("\"'")))
            else:
                attrs.append((body.strip().lower(), None))
    return tag, ids, classes, attrs


def _match(node, compound):
    if not isinstance(node, Node):
        return False
    tag, ids, classes, attrs = compound
    if tag and tag != "*" and node.tag != tag:
        return False
    if ids:
        nid = node.attr("id")
        if not any(i == nid for i in ids):
            return False
    if classes:
        have = set(node.attr("class").split())
        if not all(c in have for c in classes):
            return False
    for k, v in attrs:
        if k not in node.attrs:
            return False
        if v is not None and node.attrs.get(k) != v:
            return False
    return True


def _descendants(node):
    for c in node.children:
        if isinstance(c, Node):
            yield c
            for g in _descendants(c):
                yield g


def _match_chain(node, steps, idx):
    """steps 为 [(combinator, compound)]，自左向右匹配，回溯。"""
    comb, compound = steps[idx]
    if not _match(node, compound):
        return False
    if idx == 0:
        return True
    prev_comb = comb
    if prev_comb == ">":
        p = node.parent
        return bool(p) and _match_chain(p, steps, idx - 1)
    p = node.parent
    while p is not None:
        if _match_chain(p, steps, idx - 1):
            return True
        p = p.parent
    return False


def _parse_selector(sel):
    import re
    value_suffix = None
    m = re.search(r"::(text|attr\(([^)]*)\))\s*$", sel)
    if m:
        value_suffix = ("text", None) if m.group(1) == "text" else ("attr", m.group(2))
        sel = sel[:m.start()]
    tokens = re.split(r"\s*(>)\s*|\s+", sel.strip())
    steps, comb = [], " "
    for t in tokens:
        if t is None or t == "":
            continue
        if t == ">":
            comb = ">"
            continue
        steps.append((comb, _parse_compound(t)))
        comb = " "
    return steps, value_suffix


def select(root, selector):
    """返回 [(node, value)]，value 由 ::text / ::attr() 后缀决定，无后缀时 value 为 None。"""
    steps, suffix = _parse_selector(selector)
    if not steps:
        return []
    out = []
    for node in _descendants(root):
        if _match_chain(node, steps, len(steps) - 1):
            if suffix and suffix[0] == "text":
                out.append((node, node.text()))
            elif suffix and suffix[0] == "attr":
                out.append((node, node.attr(suffix[1])))
            else:
                out.append((node, None))
    return out


def select_text(root, selector):
    return [v for _, v in select(root, selector)]
