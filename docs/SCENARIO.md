# 社区菜园候补配对操作演示

在新数据库中运行 `python3 -m service --db state/demo.sqlite3 demo`。输出包含逐步的动作名和结构化结果。下表按顺序列出动作与每步预期响应。

| 步骤 | 动作 | 预期响应字段 |
| --- | --- | --- |
| 1 | `publish-policy` | version |
| 2 | `publish-plot` | generation |
| 3 | `publish-plot` | generation |
| 4 | `enroll` | accepted |
| 5 | `match-round` | offered_applicants, offered_plots |
| 6 | `respond` | state |
| 7 | `match-round` | offered_plots |
| 8 | `match-round` | expired, offered_applicants |
| 9 | `publish-plot` | generation |
| 10 | `respond` | state |
| 11 | `publish-plot` | generation |
| 12 | `match-round` | offered_applicants |
| 13 | `respond` | state, plot |
| 14 | `waitlist` | waiting |
