<!-- wikipara: version={version} installed={date} -->
# AGENTS.md

<!-- S0 交付（技术方案 §3.3 / §12.1 R11；规格 §3）。库根薄标记：
     只声明本库由 wikipara skill 建立/维护 + 版本比对依据（上面那行是给
     compliance.declared_version 机读的，双写口径见 R11）。
     规则正文不在库内：本库不承载 schema / 流程 / 脚本 / governance 副本，
     规则入口是 <W>/.agents/skills/wikipara（受锁只读运行时副本）。 -->

本库按 WikiPARA 规则建立并由 **wikipara skill** 维护。

- 规则与脚本：见 `.agents/skills/wikipara/`（受 hash 锁、只读，不得本地编辑）。
- 版本声明：上方注释行由 `install` / `upgrade`（含 `--repair`）维护，手工改动作废。
- 维护动作：`python3 .agents/skills/wikipara/scripts/maintenance.py plan --vault <本库绝对路径>`。
