applies_to: `<W>/**/index.md`、`<W>/.agents/skills/wikipara/**`（运行时副本）
normative: MUST（标 SHOULD 的是风格建议，不进门禁）

# 索引规则

目录 `index.md` 是**派生物**，不是内容。它的正确性只由
`python3 scripts/update_indexes.py --vault <W> --check` 的退出码判定，
不做逐字节比对，也不需要人复核内容。

## 谁能写

1. **只有 auto-apply 能重建索引**（规格 §5）。`apply` 的一次运行里重建动作恰好一次，
   且只写 `index.md`——正文、来源页、`AGENTS.md` 一律不在 auto-apply 范围内改动。
2. 写入必须走全仓唯一入口 `lib/indexing.write_index()`。任何其它地方 `open(..., "w")`
   写 `index.md` 都是实现缺陷（`test_write_choke_points` 类断言的落点）。
3. `raw/secret/index.md` **永不重建**（见 `secret-handling.md`）：缺失不判不合规，
   stale 只作仅登记型报告，写模式下字节与 mtime 必须不变。
4. 记录里的 `evidence_surface.indexes_rebuilt` 必须与实际发生的改写集合**相等**；
   多报或漏报判 `failed`（规格 §7）。阻断型待批运行恒为 `[]`。

## 生成格式（MUST）

- 自动块用双标记包住：`<!-- AUTO-INDEX:START -->` … `<!-- AUTO-INDEX:END -->`。
  块外内容（人写的说明、标题、frontmatter）永远保留，重建只替换块内。
- 每个子目录 index 带父回链，格式固定：
  `> 上级索引：[[<父目录路径>/index|<父标题>]]`；库根的父级标签写 `Home`，
  库根自己不写回链。
- 标题来源**只有一处**：`templates/index-titles.json`（键为库内 POSIX 相对路径，
  `.` 表示库根）。表里没有的目录按名字派生：`-`/`_` 转空格 + ` Index`。
  已存在的 H1 优先——不要因为改名而覆盖作者写好的标题。
- 链接一律用 `<...>` 包裹并做 URL 转义（`quote()`），空格与中文都不破链。
- `raw/inbox/` 整棵不索引（临时暂存区）；`raw/inbox/Unsorted` 只索引集合根，
  其下导入的整包（报告站、解包目录）不逐层建索引。
- 空目录也要有 index（`- 暂无条目。`），但隐藏目录（`.` 开头）、`__pycache__`、`.DS_Store` 不生成。
- **目录符号链接一律不跟随、不索引**（D-14）：① 跟随会把索引写到库外（旧实现踩过越界写
  `index.md`）；② 沿链接进 `raw/secret` 等于绕过 secret 防护。条目里也不列这类链接
  （`dirlink/index.md` 会把读者引偏）；文件级链接解析后落在 `raw/secret/**` 的同样跳过
  （威胁模型见 `secret-handling.md`）。

## 副本与锁的口径（S6/S8 收口，从 `rules/README.md` 迁来）

- 三层副本：权威源 `pascal-skills/skills/wikipara`（版本与 hash 唯一写点）→
  运行时副本 `<W>/.agents/skills/wikipara`（受锁只读）→ 归档副本（发布时同步）。
  版本与 hash **只在权威源改**。
- 运行时副本是只读的：文件 444、目录 555。解锁只经 `skillpack.chmod_writable()`
  一个入口（install 重装、upgrade 换代、rollback 复原副本前）。
- **篡改副本只拦 `plan` / `apply`**（退出码 2、零写入）；`install`（重装）与
  `upgrade`（含 `--check` / `--repair`）必须能运行——它们就是修复通道（规格 §4.1 B-7）。
- `verify` **不因副本 hash 不符而拒绝**：它是只读诊断，锁住它就连问题都看不见。
  篡改事实由 `plan`/`apply` 的拒绝与发布证据承担（规格 §6 只写死了 plan/apply 的拦截面）。
- 三个集合必须同源：`skills-lock.json` 的 `files` 键集 == `skillpack.locked_file_set()`
  == install 实际复制集。`tests/` 与锁文件自身、`__pycache__`、`.DS_Store` 都不在内
  （`test_locked_set_matches_install_set` 钉住）。
- 锁覆盖集就是规格 §4 硬约束 2 列举的四目录 + `SKILL.md` + `default-manifest.json`；
  测试代码放在 `<pack>/tests/`（不在这四个目录内），因此入不入锁都不需要豁免。

## 并发与证据根的可视口径（D-2 / D-3）

- **同一库/同一运行时副本同时只允许一次维护运行**：锁在**证据根侧**
  `<ER>/<vid>/.run.lock`（带 pid + 起始时间；持锁进程已死或超时可回收），
  **绝不放进被维护库**（库内零过程产物）。并发时后来者 `Refused(vault_busy)` →
  退出码 2、零写入、**不写 failed 记录**，因此不会把健康库推入挂起。
- **证据根状态必须可见**：每次 apply/upgrade 都输出 `evidence_root` /
  `evidence_root_changed` / `evidence_root_fresh` 三行。换证据根（含换一个全新 ER）
  会被明确告警：挂起状态只存在于记录里，不会随库迁移——这是 R7 已知限制，
  限制可以存在，但必须看得见（审批记录第 30 条）。

## 运维口径（规格 §8.3 + §6.2 的直接后果，不是 bug）

回滚只删文件、不递归删目录：升级新建的目录在回滚后会留下空目录（`cleanup_hint`
就是给这条用的），收尾重建又会按现存内容派生 `index.md`——判据是「`--check` 相对基线
不新增 missing/stale」，不是「目录消失」。若库所有者从未提交 `.agents/skills/wikipara/`，
回滚升级记录里的副本文件会走删除分支（等价卸载），之后 `install` 或 `upgrade --repair` 重装。


spec_refs: 规格 §3、§5、§7、§4.1–§4.2、§15.6；技术方案 §6.2、§7.3、§9.2、§11.1
