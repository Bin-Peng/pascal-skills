# COVERAGE — 规格 MUST 清单 → 规则文件 / 强制点

> 每行一条**可执行**的 MUST 级约束。「规则文件」写 `-` 表示这条只在代码里强制
> （本文件即声明处，规则正文不复述规格原文，避免第二份真相）。
> 「强制点」写的测试/脚本名必须真实存在——`test_rules_coverage` 会逐条核对文件在不在。

## 一、规格 §3 / §5 / §7 / §8.1 的 MUST 清单

| 约束 | spec_refs | 规则文件 | 强制点 |
| --- | --- | --- | --- |
| 合规库必须有 `AGENTS.md` 薄标记 + 根 index + raw 七分区（含 AIHome 两子区） | §3 | raw-partitions.md | tests/unit/test_create_vault.py, tests/acceptance/group1_able_to_maintain.py |
| `raw/secret/index.md` 若存在才检查，缺失不判不合规、不计清单差异 | §3, §15.2 | secret-handling.md | tests/unit/test_manifest.py, tests/unit/test_impact.py |
| 具名路径黑名单（`system/`、`docs/rules/`、根 `scripts/`、`runs/`、`maintenance-log.md`、`acceptance-*`、`raw/**/schema`、`raw/**/templates`、`raw/**/scripts`） | §3 | raw-partitions.md | tests/unit/test_compliance.py, tests/acceptance/group2_no_rule_copy.py |
| `.agents/skills/**` 整棵豁免，社区 skill 带 `references/`+`scripts/` 仍合规 | §3, §4.1 | raw-partitions.md | tests/unit/test_lock.py, tests/acceptance/group2_no_rule_copy.py |
| 索引重建是唯一无需审批的自动写入，且动作只此一类 | §5 | index-rules.md | tests/unit/test_apply.py, tests/acceptance/group1_able_to_maintain.py |
| 报告档类别以随包 lint 实际输出为准，不写死数量或清单 | §5 | lint-categories.md | tests/unit/test_lint_migration.py |
| 阻断型（blocking）由调用者显式写入请求触发，plan 不产出；给了即库内零写入、只写库外证据 | §5, §8.2 | raw-partitions.md | tests/unit/test_apply.py, tests/acceptance/group2_no_rule_copy.py |
| 仅登记型（advisory）永不阻断 auto-apply 与 upgrade（不变式 B1） | §5 | secret-handling.md | tests/unit/test_candidates.py, tests/acceptance/dod_upgrade.py |
| secret 只做路径级枚举：不 open / 不 sha256 / 不复制，内容不入候选、记录、日志、stdout | §5 | secret-handling.md | tests/unit/test_lint_migration.py, tests/unit/test_candidates.py |
| `raw/secret/index.md` 排除在索引重建之外，`indexes_rebuilt` 永不含它 | §5, §7 | secret-handling.md | tests/unit/test_indexing.py, tests/unit/test_evidence.py |
| `--path` 只收窄 auto-apply 与路径型 lint；全库类候选不受收窄 | §5, §6 | raw-partitions.md | tests/unit/test_candidates.py, tests/unit/test_exit_code_matrix_s2.py |
| 目录结构变更永不属于 auto-apply，只能走 upgrade + 所有者令牌 | §5, §15 | raw-partitions.md | tests/unit/test_token.py, tests/acceptance/dod_upgrade.py |
| 执行者不得自签令牌：生产代码无签发路径，撤销只降权 | §15.1, §15.5 | raw-partitions.md | tests/unit/test_token.py |
| 记录/日志/验收证据全在库外；库内零过程产物 | §7 | index-rules.md | tests/acceptance/group1_able_to_maintain.py, tests/unit/test_apply.py |
| `evidence_surface` 三键齐全，`record_path` 为库外绝对路径 | §7 | index-rules.md | tests/unit/test_record_lifecycle.py, tests/acceptance/group1_able_to_maintain.py |
| `indexes_rebuilt` 与实际发生的 index.md 改写集合相等，多报漏报判 failed | §7 | index-rules.md | tests/unit/test_apply.py, tests/acceptance/group1_able_to_maintain.py |
| 每次进入执行的运行恰好一份记录、一条日志条目（Evidence 行恰 1 条） | §7, §8.2 | index-rules.md | tests/unit/test_evidence.py, tests/acceptance/dod_rollback_idempotent.py |
| 基线 = 两个随包工具的只读调用，`findings_count` 从同一份输出派生 | §8.1 | lint-categories.md | tests/unit/test_baseline.py |
| 基线捕获失败（不可执行/不可解析）= 前置拒绝 2 且证据根尚未创建；非零退出码与 ERROR 计数不是捕获失败 | §8.1 | lint-categories.md | tests/unit/test_baseline.py, tests/acceptance/dod_upgrade.py |
| hash 类 ERROR 必须保留且是关停来源（不变式 R9） | §5, §8.1 | lint-categories.md | tests/unit/test_kill.py, tests/unit/test_lint_migration.py |
| 回归判定 = 相对基线新增 ERROR 或 missing/stale；新增 WARN 只记录（棘轮） | §8.1 | lint-categories.md | tests/unit/test_verify.py |
| 失败注入必须同时挡住 in-place 写与原子替换（444 文件 + 555 目录） | §8.1 | - | tests/acceptance/dod_faults.py, tests/unit/test_apply.py |
| 索引必须经唯一写入口，标题来源只有 `templates/index-titles.json` | §3, §5 | index-rules.md | tests/unit/test_indexing.py |
| 三层副本：版本与 hash 只在权威源改；运行时副本受锁只读、不得本地编辑 | §4.1, §4.2 | index-rules.md | tests/unit/test_lock.py, tests/unit/test_install.py |
| pack digest 算法与锁覆盖集写死；锁集 == digest 输入集 == install 复制集 | §4.2 | index-rules.md | tests/unit/test_packlock.py, tests/unit/test_lock.py |
| 知识层取 `knowledge_roots`；`wiki/` 只做导航一致性，不因长度/重合被判 | §5, §3 | lint-categories.md | tests/unit/test_lint_migration.py |
| 符号链接不得成为读 `raw/secret` 的后门（库内任意位置、三种形态） | §5, §3 | secret-handling.md | tests/unit/test_secret_symlink.py |
| 同一库/同一证据根同时只允许一次维护运行；并发干净拒绝且不计入连续失败 | §8.4 | index-rules.md | tests/unit/test_run_lock.py |
| 证据根变更/全新必须可见（`evidence_root_changed` / `evidence_root_fresh` 告警） | §8.4, §15 | index-rules.md | tests/unit/test_evidence_root_visibility.py |
| 升级记录的 `indexes_rebuilt` 只含库内实际改写的 `index.md`（副本模板不计） | §7, §15.8 | index-rules.md | tests/unit/test_repair.py |
| 已存在的非 git 证据根一律 2、绝不 init（B2 原文，无例外窗口） | §2, §6 | index-rules.md | tests/unit/test_run_lock.py |
| 断链/循环符号链接不得让基线捕获失败（降级为 report-only finding） | §8.1, §5 | lint-categories.md | tests/unit/test_broken_links.py |
| 目录符号链接不跟随、不索引（防越界写库外与绕过 secret 防护） | §3, §5 | index-rules.md | tests/unit/test_secret_symlink.py |
| secret 防护的威胁模型与不防护范围（硬链接/挂载点/外部程序） | §5 | secret-handling.md | rules/COVERAGE.md |
| 证据根状态三行输出在所有退出分支一致（含 exit 3） | §7, §8.4 | index-rules.md | tests/unit/test_evidence_root_visibility.py |

## 二、规格 §10.4 追溯矩阵 → 本片落点（§11.6 的行级展开）

| 矩阵行 | 自动 / 人工 | 落点 |
| --- | --- | --- |
| Q1 无 system/、七分区含 AIHome、社区 skill 仍 PASS、secret index 若存在才检查 | 自动 | group1 步骤 1 + test_compliance_shape + test_lock + group2 ②④ |
| Q2 V1 范围（parawiki 仓库零改动） | 人工 | 见下「人工签注」A1 |
| Q3 产物归 AI 公司 vault | 人工 | A2 |
| Q4 包目录齐备 + 篡改任一被锁文件 → apply 2 零写入 | 自动 | test_install + test_lock + group2 ⑥ |
| Q5 三档（仅 plan 候选）+ approved-migration / install | 自动 | group1 步骤 4、group2 ③⑤、test_candidates、dod_upgrade |
| Q6 库外证据（JSON、绝对 record_path、库内无 runs/） | 自动 | group1 步骤 5 + test_evidence |
| Q7 显式路径 + 三层副本 hash 拦截面 | 自动 | test_install（plan/apply 拦、install 放行）+ test_exit_code_matrix_s2；upgrade/--repair 侧见 dod_upgrade 8d–8g |
| Q8 三组验收 | 自动 | tests/acceptance/group1_able_to_maintain.py + group2_no_rule_copy.py + group3_reproducible.py（含第二异构库） |
| 继承：退出码 0/1/2/3/4 | 自动 | dod_faults + test_apply + test_exit_code_matrix_s2 |
| 继承：raw/secret 契约 | 自动 | group2 ③④ + test_lint_migration（不 open）+ test_candidates |
| 继承：evidence_surface | 自动 | group1 步骤 5 + test_apply（相等性）+ test_evidence（O2 守卫） |
| 继承：幂等 / 回滚 / 部分写入 | 自动 | dod_rollback_idempotent + test_rollback |
| 继承：关停 + 人工复位 | 自动 | dod_faults + test_suspend + test_reset |
| BLOCKER-1 证据根 / 记录寻址 | 自动 | test_paths + group1 步骤 4 + dod_faults B2 行 |
| 证据面定义（V2.3 D1） | 自动 | group2 ⑤ + test_apply（阻断型库内零写入） |
| 升级 / 版本一致性（V2.2） | 自动 | dod_upgrade 步骤 1–5 |
| 路由验收（V2.3） | 半自动 + 人工 | tests/acceptance/route_check.py（机械部分）+ 评分表 route-prompts.md；判定由全新 agent 填，见 A3 |
| 审批主体逐库 / 执行者不得自签 | 人工 | 程序性缓解自动可测（test_token.NoSelfMinting：CLI 无签发子命令、只读令牌）；「写者确为所有者」离线不可机检，见 A4 |
| 升级失败回滚（V2.3） | 自动 | dod_upgrade 步骤 6 + test_rollback |
| 版本漂移标注（V2.3） | 自动 | test_apply（version_drift）+ test_repair（声明改坏四场景） |
| 可选扩展保留（V2.3） | 自动 | group3 第二库 + dod_upgrade 5e + test_impact |
| `wiki/` 不承载正文（V2.3） | 自动 + 人工 | test_lint_migration（导航一致性）；正文抽查见 A5 |
| 规则束五主题齐备（V2.3） | 自动 | tests/unit/test_rules_coverage.py + tests/unit/test_rules_budget.py |
| 升级记录寻址（V2.3） | 自动 | test_paths + dod_upgrade 5f |
| B1 不变式（仅登记型永不阻断） | 自动 | group2 ③ + test_candidates + dod_upgrade（canary 不拦） |
| §15.5 撤销 | 自动 | test_token（撤销记录命中 → 2；记录损坏 → 保守拒绝） |
| §4.2 install | 自动 | test_install（副本内锁存在且只读、仅写副本目录、ER 无 install-* 记录） |
| §6 `--path` 交集 | 自动 | test_candidates + test_exit_code_matrix_s2 |
| §15.8 upgrade_evidence | 自动 | dod_upgrade 5g + test_token（valid 令牌路径字段） |
| 缺 `raw/secret/index.md` | 自动 | group2 ④ + test_indexing + test_manifest |
| §15.4 impact_hash 确定性 | 自动 | test_impact（打乱插入序、1.0/1）+ dod_upgrade 2e/3d |
| §4.2 pack digest 独立复算 == 记录/发布证据 | 自动 | test_packlock + dod_upgrade 5d |
| §8.1 基线捕获失败 → 2 且 ER 未创建 | 自动 | test_baseline + dod_upgrade（坏包 --check） |
| §6 install 写入失败 → 1 | 自动 | test_install（父目录 555） |

## 三、人工签注位（不可机检项，验收报告必须逐条落结论）

- **A1 · parawiki 仓库零改动**：`git -C /Users/pengbin/Documents/1.src/5-myselfware/parawiki status --porcelain` 为空 + 本轮提交只含 pascal-skills 文件。签注：______
- **A2 · 产物归属**：规格 §11 的交付物路径全部落在 `raw/projects/ai-company/` 前缀下。签注：______
- **A3 · 路由判定**：6 段描述由**只读 description 的全新 agent**判「该调用 / 不该调用」，第一栏 ≥5/6；错项要写出是哪一句导致误判。签注：______
- **A4 · 令牌写者身份**：离线文件系统无法证明签发者是谁；缓解是「令牌必须在 `<W>` 外 + 记录写 `token_sha256` + 代码无签发路径 + 签发 dispatch ≠ 执行 dispatch」。签注：______
- **A5 · `wiki/` 正文抽查**：人工看 1–2 页确认只是转向/导航，没有第二份知识正文。签注：______
- **A6 · 归档副本同步**：本片不写 `<ARCHIVE_PACK>`；发布 worker 执行 `pack_tool.py sync-archive` 后跑 `diff -r` 与 `verify`，把结果与 digest 记进发布证据。签注：______

spec_refs: 规格 §3、§4、§5、§6、§7、§8.1、§8.4、§10.4、§15（逐行映射见上表）
