# rules/ 占位

本目录是 wikipara 规则束的落点（规格 §4：索引、分区归位、frontmatter、secret、
lint 五主题，`applies_to:` / `normative:` / `spec_refs:` 三标记，总额 ≤440 行）。

**归属切片：S9（收口）**。S0 只建立目录骨架并让锁覆盖集与 install 复制集在发布前
即包含 `rules/`（规格 §4 硬约束 2），本文件届时被 5 份规则 + `COVERAGE.md` 替换。
不要在 S0–S8 往这里写规则正文。

## S6 已定口径（S9 收口时迁进正式规则文件）

- **篡改运行时副本时的分层放行**（规格 §4.1 / §4.2 B-7）：`plan` / `apply` 一律拒绝
  （退出码 2、零写入，`lock_mismatch` 由 `skillpack.verify_lock(mode="runtime")` 给出）；
  `install`（重装）与 `upgrade`（含 `--check` / `--repair`）**允许运行**，它们就是修复通道。
- **`verify` 的口径**（S6 与协调者确认）：verify 是只读比对，**不因副本 hash 不符而拒绝**，
  保持可读并把状态标注出来——它要在「副本被篡改、apply 被拦」的场景下仍然可用，
  否则连诊断都做不了。篡改事实由 `plan`/`apply` 的拒绝与发布/验收证据承担。
  依据：规格 §4.1「hash 不一致 → plan/apply 拒绝；upgrade/--repair/install 允许运行以完成修复」
  只列举了维护类子命令，verify/rollback 属只读与恢复通道，不得被锁挡住（同 §6「已挂起写死」段
  对 verify/rollback 的处理思路）。
- 运行时副本只读位：文件 444、目录 555；解锁只有 `skillpack.chmod_writable`
  一个入口（install 重装、upgrade 换代、rollback 恢复副本前）。

## S8 已定口径（升级与令牌；S9 收口时迁进正式规则文件）

- **令牌只能由库所有者写**（规格 §15.1/§15.5）：`upgrade-approval-<from>-to-<to>.json`
  与 `upgrade-revocations.json` 由所有者/协调者侧产出；`lib/upgrade.py` 只读它们，
  skill 的 CLI 也不提供任何 mint/issue/sign 子命令——**执行者不得自签**是硬要求，
  生产代码里不存在这条通路（`tests/unit/test_token.py::NoSelfMinting` 钉住）。
  验收测试用 `tests/unit/_owner.py` 模拟所有者签发，仅测试侧存在。
- `--check` 库内零写入，只写库外影响清单；`--approve` 只做清单列出的变更
  （建目录、补 index、重写声明、换代副本）；`--repair` 只重写声明 + 换代副本，
  令牌若配了含目录变更的清单一律 2（要结构迁移就走 `--approve`）。
- 令牌校验顺序与 B7 降级链见 `lib/upgrade.py` 文档串；一律解析后比较时间，
  禁止字符串比较（规格 §8.4）。
- 升级记录命名 `upgrade-<run_id>.json`、清单命名 `upgrade-impact-<impact_hash>.json`；
  两者都不计入连续失败挂起（规格 §8.4 排除）。
