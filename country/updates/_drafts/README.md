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
| `country/updates/exhausted.json` | **P3d 新增**：`exhausted`（重放次数用尽、退出自动队列）条目的可见清单，人工审核必看，见下节 |
| `country/updates/_rejected/` | 驳回归档，当前尚未生成 |

## 规则

- 抓取 workflow（`updates.yml`）检出本分支、写本分支、推本分支，不碰 `main`。
- `main` 上的 `validate_pages.py` 带断言：一旦这些文件出现在 `main`，校验失败。
- 审核通过的内容，经合并流程写入 `main` 的 `data.js` 后才对外可见。
- 本分支不参与 Pages 部署，`deploy.yml` 只监听 `main`。
- P3d 起，官方源日更 job 会把 `candidates_scored.json`、`candidates_by_band.json`、
  `raw_candidates.json`、`exhausted.json` 的每日状态提交回本分支（无变化不提交）。

## exhausted 队列：人工审核必须看一眼的出口（P3d 新增）

**它是什么。** `official_daily_cap` 对官方源有单日入池上限（当前 8 条）。超出的条目
不删除、数据原样保留，标 `intake_status=deferred` 进入次日重放队列；每条最多重放
`replay.max_attempts` 次（当前 2 次）。**重放次数用尽后仍被上限挡住的条目，
会被置为 `intake_status=exhausted`，从此退出自动队列**——自动流程不会再碰它。

**为什么转人工。** 自动流程到这里已经没有合法动作可做：既不能违反单日上限强行入池，
也不应该丢弃数据。是否值得采纳、是否需要归档，只能由人判断。

**在哪里看。** 只有一处，请直接打开：

```
country/updates/exhausted.json
```

结构固定为 `{ generated_at, total, note, items[] }`，`items[]` 每条含
`id / title / url / publisher / source_tier / rule_score / band /
replay_count / first_deferred_at / last_replay_at / exhausted_reason`，
其中 `exhausted_reason` 会写清"哪一天被上限挡下、重放了几次、为何退出队列"。
`total=0` 且 `items` 为空数组表示当前无积压——**该文件每次筛选都会重写，
空清单也会写，不会消失**，所以"文件存在但 total=0"是正常状态，
"文件不存在"才说明日更状态持久化没跑成功。

**处理方式（三选一，均需人工）。** ①判定有价值 → 走正常审核流程写入 `data.js`；
②判定无价值 → 在 `_rejected/` 留档说明原因；③暂不处理 → 保持原样即可，
它已在清单里可见，不会影响后续抓取。清单只做展示与流转提示，脚本不会为了
生成它而删除或改写任何候选数据。

## 注意

仓库为公开仓库，本分支文件通过 raw 链接仍可被直接访问（不经站点域名、
不进 sitemap、不参与部署）。草稿内容为公开新闻标题与链接，敏感度低，
按"可接受 raw 可见"处理；若需绝对不可外泄，需改存私有仓库或 Actions
Artifact，那是另一个策略选择，不在 P0 范围。
