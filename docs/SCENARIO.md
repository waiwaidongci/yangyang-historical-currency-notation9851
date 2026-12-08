# 地方钱庄账簿复币记账符号的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`interpret-ledger-notation` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-ledger-table` | `packet`、`accepted`、`rejected` |
| 2 | `show-source-rejections` | `next_position`、`rejected` |
| 3 | `activate-ledger-table` | `version` |
| 4 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 5 | `capture-ledger-reading` | `case`、`created` |
| 6 | `flag-evidence` | `incident_sequence` |
| 7 | `interpret-ledger-notation` | `outcome` |
| 8 | `replay-observation` | `result_changed`、`live_outcome` |
| 9 | `review-observation` | HTTP 409 |
| 10 | `clear-evidence` | `incident_sequence` |
| 11 | `stage-ledger-table` | `packet`、`accepted`、`rejected` |
| 12 | `activate-ledger-table` | `version` |
| 13 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 14 | `restore-ledger-table` | `version`、`restored_from` |
| 15 | `interpret-ledger-notation` | `outcome`、`match_ids` |
| 16 | `review-observation` | `verdict`、`ordinal` |
| 17 | `suggest-ledger-completion` | `outcome`、`primary_mark`、`alternative_mark`、`version` |
| 18 | `suggest-ledger-completion`（带 `case`） | `created`、`primary_mark`、`alternative_mark` |
| 19 | 同一 `case` 重试 | `created`=false、`primary_mark`、`alternative_mark` |

## 补字建议（12 张同区账簿）

`fixtures/completion-twelve.json` 是同一地区 `Canal West` 的 12 张账簿样本（12 条
已接受录入）。在新库依次执行：

```sh
python3 -m service --db state/completion.sqlite3 stage-ledger-table \
  --input fixtures/completion-twelve.json
python3 -m service --db state/completion.sqlite3 activate-ledger-table \
  --json '{"packet":"canal-west-twelve","expected_version":0}'
python3 -m service --db state/completion.sqlite3 suggest-ledger-completion \
  --json '{"region":"Canal West","year":1870,"ledger":"Canal West Houses","fragment":""}'
```

响应中 `primary_mark` 为 `c`（12 张表同口径高频且折算唯一），`alternative_mark`
为 `m`，`not_selected` 对 `g` 给出 `lower_same_ledger_frequency`；`compute_ms`
通常低于 1 毫秒，进程内分发满足同区 12 表 300 毫秒以内的要求。把残符号写成占位符
也可直接走原检索入口：

```sh
python3 -m service --db state/completion.sqlite3 interpret-ledger-notation \
  --json '{"notation":"12 c + 3 m + 1/2 ?","region":"Canal West","year":1870,"ledger":"Canal West Houses"}'
```

该调用返回 `outcome: "damaged_notation_completion"` 与 `completion` 建议。带
`"case":"canal-completion"` 的建议会持久化；重复调用不新增行，并按首次依据回查。
完整字段与别名见 [HTTP 接口](API.md)。
