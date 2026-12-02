#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校验 country 子站：内部链接、占位符、JSON-LD、元信息唯一性，
以及 main 分支的分支隔离断言（main 不得含候选池与草稿文件）。"""
import os, re, json, sys, subprocess
from urllib.parse import urlparse

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.path.dirname(BASE)

# ---------------------------------------------------------------------------
# 分支隔离断言（P0）：候选池与草稿只能存在于 drafts 分支。
# 半自动流水线把"抓取产物 / 待审草稿"全部放在 drafts 分支，main 作为 Pages
# 发布源必须保持干净——否则未核对内容会随站点域名公开，且每次候选更新都会
# 触发一次无意义的 Pages 部署与 IndexNow 提交。
# ---------------------------------------------------------------------------
FORBIDDEN_FILES_ON_MAIN = [
    'country/updates/candidates.json',
    'country/updates/raw_candidates.json',
    'country/updates/candidates_scored.json',
    # P3e 补齐：分档结果与 exhausted 清单同样是运行时状态产物，
    # 只应存在于 drafts，误入 main 会连同候选池一起公开。
    'country/updates/candidates_by_band.json',
    'country/updates/exhausted.json',
]
FORBIDDEN_DIRS_ON_MAIN = [
    'country/updates/_drafts',
    'country/updates/_rejected',
]


def _current_branch():
    """返回 (分支名, 来源说明)；无法判定时分支名为空串。"""
    env = (os.environ.get('GITHUB_REF_NAME') or '').strip()
    if env:
        return env, 'GITHUB_REF_NAME'
    try:
        out = subprocess.run(
            ['git', '-C', ROOT, 'rev-parse', '--abbrev-ref', 'HEAD'],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0:
            return out.stdout.strip(), 'git rev-parse'
    except Exception:
        pass
    return '', '未知'


def check_branch_isolation():
    """main 分支不得出现草稿与候选池文件；其他分支不约束。"""
    branch, source = _current_branch()
    if not branch or branch == 'HEAD':
        print(f'[分支隔离] 跳过：无法判定当前分支（来源 {source}）')
        return []
    if branch != 'main':
        print(f'[分支隔离] 跳过：当前分支为 {branch}，仅约束 main')
        return []
    hits = []
    for rel in FORBIDDEN_FILES_ON_MAIN:
        if os.path.exists(os.path.join(ROOT, rel)):
            hits.append(f'{rel}: main 分支不得包含候选池文件（应只存在于 drafts 分支）')
    for rel in FORBIDDEN_DIRS_ON_MAIN:
        if os.path.isdir(os.path.join(ROOT, rel)):
            hits.append(f'{rel}/: main 分支不得包含草稿目录（应只存在于 drafts 分支）')
    if hits:
        print('[分支隔离] 未通过：')
        for h in hits:
            print(' -', h)
    else:
        print('[分支隔离] 通过：main 分支无候选池与草稿文件')
    return hits
pages = []
for dirpath, dirnames, filenames in os.walk(BASE):
    if 'scripts' in dirpath or 'data' in dirpath or 'assets' in dirpath:
        continue
    for f in filenames:
        if f.endswith('.html'):
            pages.append(os.path.join(dirpath, f))
pages.sort()

problems = []
titles, descs, canons = {}, {}, {}
ld_count = 0
for p in pages:
    s = open(p, encoding='utf-8').read()
    rel = os.path.relpath(p, ROOT)
    if re.search(r'\{(upd|A|B)\}', s):
        problems.append(f'{rel}: 残留占位符')
    t = re.search(r'<title>(.*?)</title>', s)
    d = re.search(r'<meta name="description" content="(.*?)">', s)
    c = re.search(r'<link rel="canonical" href="(.*?)">', s)
    if not t or not t.group(1).strip():
        problems.append(f'{rel}: 缺 title')
    else:
        titles.setdefault(t.group(1), []).append(rel)
    if not d:
        problems.append(f'{rel}: 缺 description')
    else:
        descs.setdefault(d.group(1), []).append(rel)
        if len(d.group(1)) < 40:
            problems.append(f'{rel}: description 过短 {len(d.group(1))}')
    if not c:
        problems.append(f'{rel}: 缺 canonical')
    else:
        canons.setdefault(c.group(1), []).append(rel)
    for m in re.finditer(r'<script type="application/ld\+json">(.*?)</script>', s, re.S):
        ld_count += 1
        try:
            json.loads(m.group(1))
        except Exception as e:
            problems.append(f'{rel}: JSON-LD 解析失败 {e}')
    # 内部链接
    for m in re.finditer(r'(?:href|src)="([^"#]+)"', s):
        u = m.group(1)
        if u.startswith(('http', 'mailto:', 'data:', 'javascript:')):
            continue
        target = u.split('?')[0].split('#')[0]
        if not target:
            continue
        tp = os.path.normpath(os.path.join(os.path.dirname(p), target))
        if target.endswith('/'):
            tp = os.path.join(tp, 'index.html')
        if not os.path.exists(tp):
            problems.append(f'{rel}: 断链 {u}')

for k, v in titles.items():
    if len(v) > 1:
        problems.append(f'title 重复: {k} -> {v}')
for k, v in descs.items():
    if len(v) > 1:
        problems.append(f'description 重复: {k[:40]} -> {v}')
for k, v in canons.items():
    if len(v) > 1:
        problems.append(f'canonical 重复: {k} -> {v}')

branch_problems = check_branch_isolation()
problems.extend(branch_problems)

print(f'页面数: {len(pages)} | JSON-LD 块: {ld_count} | 问题数: {len(problems)}')
for x in problems[:40]:
    print(' -', x)
sys.exit(1 if problems else 0)
