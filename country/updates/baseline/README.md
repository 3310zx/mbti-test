---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: c246678a38a94bf2e839f4ad8865f533_e79245c5efb811f1961f525400f8a581
    ReservedCode1: z26WTdr7lWT8Vai7chmskvnIf/Rn6AHV22g5U+J4NFKJogbegU1GuzMtuOFV3fPQ0tDnDML/uH9x/0XEN+HQv1PLiAldMHEsz9aqs5JCHJ9ufVTZyi5bohKzKOF5+GpeINl3rh6DIU48gC0+mwRyESqTtwTXJ4f1+BMlV3u2URkRcuuh1dcDdPIbVPg=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: c246678a38a94bf2e839f4ad8865f533_e79245c5efb811f1961f525400f8a581
    ReservedCode2: z26WTdr7lWT8Vai7chmskvnIf/Rn6AHV22g5U+J4NFKJogbegU1GuzMtuOFV3fPQ0tDnDML/uH9x/0XEN+HQv1PLiAldMHEsz9aqs5JCHJ9ufVTZyi5bohKzKOF5+GpeINl3rh6DIU48gC0+mwRyESqTtwTXJ4f1+BMlV3u2URkRcuuh1dcDdPIbVPg=
---

# 观察期基准快照（Baseline）

观察期（自 2026-12-04 起）用于人工差集比对的固定参照文件，**不参与任何自动流水线**，仅作比对基准留档。

## 文件

| 文件 | 说明 |
| --- | --- |
| `规则观察期基准快照_20261203.json` | 以 2026-12-03 的 `candidates_scored.json` 为输入生成的完整池快照，作为观察期起点基准 |

- sha256：`754b8ba21e7f898dbf6d2cd4ddfaf4c81570e0c09d3146ec9962b167517b04e7`
- 生成口径：`rule_config.version = 2`（`country/updates/screening.json`），`schema_version = 1`
- 同源校验：快照 `pool.candidates_generated_at = 2026-12-03T07:11:21Z`，与仓库内 `country/updates/candidates_scored.json` 的 `generated_at` 一致；`input_count = pool_count = 357`。

## 顶层结构

`repo` / `version_id` / `rule_config` / `pool` / `queue` / `sources` / `fetch_report` / `diff_protocol`

- `pool.draft_items`：`band = draft` 的条目（按 `rule_score` 降序），是差集主对象
- `pool.watch_summary`、`pool.archive_summary`：按 `source_id` 与 `band_reason` 的统计
- `queue.deferred`：`intake_status = deferred` 的排队条目（被 `official_daily_cap` 单日上限挤出，等次日 replay 回补）

## 差集协议（摘要，完整见 `diff_protocol`）

- 稳定键：`url_normalized`（小写、去协议 / `www` / 跟踪参数 / 尾斜杠 / `index.*`）；无 URL 时用 `ts:<sha1(title|source_id)[:16]>`
- `draft_new`：新快照 `draft_items[].stable_key` 不在基准集合中
- `draft_removed`：基准集合中有、新快照中缺失（升档 / 归档 / 被 caps 挤出）
- `daily_inflow`：新快照 `pool.summary.intake_weekly` 与基准 `input_count` 的差值
- `deferred_delta`：`next.queue.deferred.count - baseline.queue.deferred.count`

比对时需按 `intake_status` 区分：`band = draft` 但 `intake_status = deferred` 表示规则分已达草稿线却被单日上限挤出，实际尚未入池。

## 观察期约束

- 官方源日更 cron 保持注释（`.github/workflows/updates.yml`），`UPDATES_OFFICIAL_DAILY_ENABLED` 不启用
- 仅由人工在 `drafts` 分支手动 `workflow_dispatch`，跑完由人工比对差集
- 满 3–5 天观察后才评估 `official_daily_cap` 与 replay 参数

## 更新方式

观察期结束后如需换基准，新增带日期的快照文件（例如 `规则观察期基准快照_20261210.json`），**不要覆盖**已有基准；本目录不做自动清理。
*（内容由AI生成，仅供参考）*
