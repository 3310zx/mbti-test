# drafts 分支说明（P0 引入）

本分支是 `/country/updates/` 半自动内容流水线的**工作区**，不是站点发布源。

## 为什么单独开一个分支

1. `main` 是 GitHub Pages 的发布源，其中的文件会随站点域名对外可访问；
   未核对过的候选新闻若留在 `main`，等于事实上的公开未审内容。
2. `main` 上的候选更新会触发一次 Pages 部署和一次 IndexNow 提交，而页面
   内容毫无变化——属于纯空转。

因此约定：**候选池与草稿只写 `drafts`，`main` 只保留已审核通过的
`data.js` / `index.html`**。

## 本分支承载的文件

| 路径 | 说明 |
|---|---|
| `country/updates/candidates.json` | 候选池。存量 229 条（2026-11-30 抓取）迁入本分支保留，`approved` 全为 false |
| `country/updates/raw_candidates.json` | 后续 P2 的抓取原始产物（含摘要），当前尚未生成 |
| `country/updates/candidates_scored.json` | 后续 P1 的规则层评分结果，当前尚未生成 |
| `country/updates/_drafts/upd-*.json` | 待审草稿（schema v1），当前为空目录 |
| `country/updates/_rejected/` | 驳回归档，当前尚未生成 |

## 规则

- 抓取 workflow（`updates.yml`）检出本分支、写本分支、推本分支，不碰 `main`。
- `main` 上的 `validate_pages.py` 带断言：一旦这些文件出现在 `main`，校验失败。
- 审核通过的内容，经合并流程写入 `main` 的 `data.js` 后才对外可见。
- 本分支不参与 Pages 部署，`deploy.yml` 只监听 `main`。

## 注意

仓库为公开仓库，本分支文件通过 raw 链接仍可被直接访问（不经站点域名、
不进 sitemap、不参与部署）。草稿内容为公开新闻标题与链接，敏感度低，
按"可接受 raw 可见"处理；若需绝对不可外泄，需改存私有仓库或 Actions
Artifact，那是另一个策略选择，不在 P0 范围。
