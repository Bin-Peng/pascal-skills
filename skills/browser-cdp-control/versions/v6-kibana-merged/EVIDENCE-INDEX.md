# 证据索引（指针，不含可发布细节）

原始证据**不在本仓库**，留在本机任务目录里。本文件只给相对的读法，方便日后核对数字，不复制任何逐条数据。

## 定位

- 相对工作区任务根：`task/ego-live-20261217130759/`（本次合并与真机验收的全部产物）
- 候选本体：该目录 `candidate/`（**未入库**，理由见 `REPORT.md` §为什么不收代码）

## 读哪几个文件

| 想看什么 | 相对路径 | 备注 |
|---|---|---|
| 合并与实测总报告 | `REPORT.md` | 汇总表有三处 ≤5000ms 计数与逐条数据不一致，**以本目录 `REPORT.md` 的复算值为准** |
| 门禁审计结果 | `evidence/gate-audit.json` | 6 个版本 × 4 条路径 × 33 fixture |
| 正例回归 | `evidence/gate-smoke-positive.json` | 48 条、failed 0 |
| 三通道计数一致 | `evidence/three-channel-8.json` | 8 条件 × 3 通道 |
| 严格逐条判定 | `evidence/verdicts.json` / `.txt` | 40 条样本的 pass/fail/unproven 与 le4/le5 |
| 原始逐条墙钟 | `evidence/runs.jsonl` | 拿 `rc==0 && wall_ms<=阈值` 自行复算即可核对本目录数字 |
| 固定通道开销 | `evidence/vmci-fixed-cost.txt` | 逐条 host − guest，40 行 |
| 合并脚本与哈希 | `scripts/build_merged.py`、`evidence/hashes-candidate.txt` | 候选 sha256 来源 |

## 复算方法（两个数字要对得上）

1. 取 `evidence/runs.jsonl` 中 `tag=="merged"` 的 25 条；
2. 按 `case` 前缀分类（`--index` / `--data-view` / `data-views` 列表 / `count-filters` / `batch-search`）；
3. 对每类计 `rc==0` 的条数，再数其中 `wall_ms<=4000` 与 `<=5000` 的条数；
4. 与 `REPORT.md` 的表逐格比。结果应为 5/5 pass，≤4000 全类合计 3 条，≤5000 分别 3/3/2/4/1。

## 与报告汇总表的已知出入

任务目录 `REPORT.md` 的「全相态汇总」表把 merged 的 `--index`、`--data-view`、`data-views` 列表三行各多写了 1 条 ≤5000（写 4/5、4/5、3/5，逐条数据是 3/5、3/5、2/5）。该报告 §4.3 的分相态小表反而是对的（首次 + 复用 + 冷启 相加即得复算值）。归档采用复算值。
