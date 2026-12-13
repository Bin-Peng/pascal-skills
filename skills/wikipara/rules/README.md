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
