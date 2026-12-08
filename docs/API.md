# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 补字建议 `suggest-ledger-completion`

残缺缩记中某个币制符号看不清时，`list-search-keys` 只给跨地区的全局高频键。
`POST /v1/actions/suggest-ledger-completion`（CLI 同名子命令；别名
`suggest-notation-completion`、`suggest-mark-completion`、`suggest-symbol-completion`、
`suggest-notation-marks`、`complete-ledger-notation`、`suggest-completion` 指向同一
实现）按“地区 + 年份 + 可选账簿 + 可见前缀”返回上下文相关的补字建议。

请求字段（也接受 `{"query": {…}}` 嵌套形式，与 `capture-ledger-reading` 一致）：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `region` | 是 | 与录入一致的地区名，按 NFKC、大小写与空白归一 |
| `year` | 否 | 页面年份；给出时只采用该年有效的表（含端点年） |
| `ledger` | 否 | 目标账簿名；给出时档案组证据按同账簿计数 |
| `fragment` / `prefix` / `mark_prefix` / `partial` / `mark` | 否 | 残符号可见前缀；缺省为空表示枚举该地区全部候选 |
| `notation` | 否 | 原缩记行，可用 `?` `？` `*` `…` `_` 等占位符标出看不清的符号；自动提取前缀与已知分量 |
| `case` | 否 | 建议案标识；给出后持久化并启用重试/回查语义 |
| `version` | 否 | 钉住的发布版本，默认当前版本 |

响应的核心字段：

- `outcome`：`completion_suggested` 或 `no_completion_candidate`。
- `version`、`incident_sequence`、`region`、`ledger`、`year`、`fragment`：本次依据。
- `primary`：唯一主符号对象，含 `mark`、`region`、`version`、`ledger_frequency`、
  `region_frequency`、`distinct_ratios`、`conversion`、`unique_conversion`、
  `records`、`valid_records`、`archive_rank`、`accounting_rank`、`reason_code`、`reason`；
  顶层另有 `primary_mark` 字符串别名。
- `alternative`：恰好一个备选（同形状）；顶层另有 `alternative_mark`。候选不足时为 `null`。
- `not_selected` / `not_selected_reasons`：其余候选逐一给出未入选原因码
  （`conflicting_conversion_ratios`、`lower_same_ledger_frequency`、
  `lower_region_frequency`、`lower_evidence_rank` 等）。
- `candidates`：按最终证据顺序排列的全部候选（含主备）。
- `excluded`：因硬撤（`hard_withdrawn`）、年份不适用（`outside_valid_years`）等原因
  未进入候选的符号；硬撤记录对应的符号不会出现在 `candidates`、`primary` 或
  `alternative` 中。
- `decision`：`archive_winner`（档案组：同账簿高频）、`accounting_winner`
  （核算组：唯一折算符号）、两组排序 `archive_ranking`/`accounting_ranking`、
  `chosen_by` 与规则说明。

择一规则不固定组别先后，全部由证据决定：两组一致时取 `consensus`；不一致时，若档案
首选在同账簿频率上严格领先且至少出现于两张表（`archive_frequency_dominant`），取
档案组符号，核算组首选成为唯一备选；否则取具有唯一折算口径的核算组符号
（`unique_conversion`），档案首选成为备选。主符号与备选必定同地区、同 `version`。
同区 12 张账簿的查询为单条索引扫描加少量负载解析，进程内分发远低于 300 毫秒
（响应附带 `compute_ms`）。

### 建议案重试与原依据回查

带 `case` 调用时：首次创建 `suggestion_case` 并返回 `created: true`；同一 `case`
与同一规范化查询重试**不新增行**，返回存储的旧建议（`created: false`），并按创建时
钉住的 `basis_version` 与 `basis_incidents`（原依据）重新计算核对，`recheck.status`
为 `verified` 或 `changed`，报告含原/新主备符号。回查本身失败时返回旧版建议并标记
`recheck.status = "failed_kept_old"`（`kept_old_version: true`），不覆盖存储。
同一 `case` 绑定不同查询返回 409 `case_reused`。

另有动作：

- `recheck-ledger-completion`（别名 `recheck-completion`、`replay-completion`）：
  `{"case": "…"}` 显式按原依据回查，返回报告与 `suggestion` 旧版；未知案 404
  `suggestion_unknown`。
- `list-completion-cases`（别名 `list-suggestion-cases`）：`{"before": …, "limit": 1..100}`
  分页列出建议案。

`interpret-ledger-notation` 也集成了该能力：当 `notation` 含看不清占位符时，该入口
返回 `outcome: "damaged_notation_completion"` 并附带 `completion`；正常可解析的查询
默认响应不变，显式传 `"suggest_completion": true` 或 `fragment` 等字段时会在常规
解释结果上附加 `completion`。
