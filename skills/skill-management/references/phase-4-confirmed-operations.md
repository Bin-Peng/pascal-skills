# skillManage 阶段 4 受控操作验收记录（2026-12-22）

本记录对应 `scripts/skill_ops.py`（统一 OperationPlan/OperationRecord 与写入执行）、
`scripts/skill_assets.py`（资产元数据/项目根与能力标注）、`scripts/skill-browser.py`
（`/api/ops/*` 端点与页面入口），以及 `scripts/tests/test_skill_assets.py` 的隔离夹具测试。

## 范围与实现

- **仅 Skill 可写**：`install` / `update` / `uninstall` / `rollback`；`enable` / `disable`
  明确不支持（未证明可安全回滚，D2 未定）。
- **MCP / Plugin / Hook / CLI**：`plan_operation` 返回 `supported=false`、`can_execute=false`
  的只读预览与 `blocked_reason`；无 `plan_id`/`confirm_token`，执行被拒绝。能力矩阵见
  `GET /api/ops/capabilities`。
- **默认 dry-run**：`POST /api/ops/plan` 只读生成计划，包含 `action`、`asset_type`、`name`、
  `target`（layer/category/bot/project/path/root）、`source`（脱敏 URL/仓库/commit/路径）、
  `version`、`files`（path/size/sha256）、`before`/`after`、`changes`（added/modified/removed）、
  `risks`、`warnings`、`backup`（归档根与计划备份路径）、`rollback` 动作说明、合并后的
  `preview`、`plan_id`、`confirm_token`、`expires_at`。默认 900s 过期。计划阶段不创建目标、
  归档或索引。
- **显式确认**：`POST /api/ops/execute` 必须带 `confirm=true` + 匹配 `plan_id` 的
  `confirm_token`，并继续要求 `X-SkillManage-Token` 与 Host/Origin/Referer/Sec-Fetch-Site
  同源检查。确认 token 一次性；重复使用返回 409；缺失/错误 token 返回 403/400；目标或来源在
  计划后变化（重算 `signature` 不一致）拒绝执行。执行串行化，避免同进程并发写互相覆盖。
- **来源支持**：
  - Marketplace：复用 `skill_market.resolve_skill_source` / `fetch_skill_files`
    （skills.sh / anthropics），保留固定主机白名单、重定向校验、git blob sha 校验与
    `SKILL.md` name 校验；不执行远程脚本/命令。
  - 本地路径（`source.type=local_path`）：只读扫描本地目录，拒绝软链、路径穿越、
    `.env`/`.vmrc`/私钥/凭据等敏感文件名、非普通文件、敏感目录与超限文件。
  - 本地 Git 仓库（`source.type=git`）：仅接受本地绝对路径仓库（远程 URL 暂不支持），用
    `git archive` 只读提取指定 `subpath`/`ref`，拒绝 archive 中软链/硬链/路径越界，并记录
    解析后的 commit。
- **支持动作**：
  - `install`：可显式 `overwrite`；覆盖前展示新增/修改/删除文件、旧版本备份与
    `overwrite_existing_target` / `overwrite_local_changes` 风险。
  - `update`：默认拒绝覆盖本地有改动或缺少可信安装基线哈希的目标；用户核对预览后可显式传
    `allow_local_modified=true`，旧版本仍先备份。
  - `uninstall`：只删除该 Skill 本层目录，不自动改客户端软链；目录先完整备份。
  - `rollback`：按 `record_id` 或 `manifest_path`；仅 `status=success` 且有
    `rollback_available` 的记录可回滚。
- **备份与恢复**：写入前在 `~/orca-archives/skill-installs/<timestamp>-<name>/` 创建
  `backup/` 与 `manifest.json`；manifest 保存 `OperationRecord`（`record_id`、`plan_id`、
  before/after、`before_backup_dir`、`previous_files`、`before_index_entry`、文件哈希、
  `rollback_available`、日志）。写入采用同父临时目录 + 原子 rename，落盘后校验 tree_hash；
  备份、写入、索引保存或回滚落盘失败都会尝试恢复旧状态并再次校验，只有校验通过才标记
  `rolled_back`。回滚前校验操作后目标 tree_hash 未漂移、备份逐文件哈希与 manifest 一致，
  且回滚本身先备份当前状态，因此可再次恢复；卸载回滚恢复目录与市场索引条目。
- **路径与公共池边界**：复用 `skill_market.validate_target`/`_resolve_by_key`/`_project_real`
  的 realpath 白名单（公共池分类、Bot `skills/`、项目 `.agents/skills/`），拒绝软链目标、
  `..`、根目录、受管目录内项目根与参数注入；`target` 与 `key` 必须一致；项目资产携带精确
  `project_root`，不按 basename 猜项目根；公共池顶层、客户端投影和 `ego-browser` 例外不进入
  写操作；归档只写 `~/orca-archives` 白名单根，manifest 与 backup 目录做归属校验；日志与
  manifest 经 URL/凭据字段脱敏，不记录秘密。
- **旧功能不变**：`/api/market/plan|install|update|uninstall` 与 `skill_market.py` 未改；
  旧市场面板浏览/详情/计划/备份/回滚流程保持原样。

## 页面与 API 交互

- **资产页签**：
  - 未选中资产时右栏展示「Skill 安装」表单（本地路径 / 本地 Git / Marketplace）与「操作记录」
    面板；安装先 dry-run，弹窗展示目标、来源、版本、文件差异、风险、备份位置、回滚动作与
    有效期，确认按钮才调用 `/api/ops/execute`。
  - 选中可写 Skill 实体时提供更新预览（本地路径 / 本地 Git / Marketplace provider/repo/
    skill_id，以及「允许覆盖本地改动」勾选）和卸载预览；可返回安装与操作记录面板。
  - 操作记录仅对 `success + rollback_available` 显示「预览回滚」按钮；先弹窗展示回滚计划，
    确认才执行。
  - 软链、池顶层、客户端投影与 MCP/Plugin/Hook/CLI 资产不提供写按钮或明确只读说明。
- **只读端点**：`GET /api/ops/capabilities`、`GET /api/ops/meta`、`GET /api/ops/records`；
  写端点仍只有 `POST /api/ops/plan|execute`，受进程 token 与同源校验保护。
- **静态导出**：`--export` 注入 `__STATIC__` 与空 token；不包含操作记录，所有写按钮禁用。

## 隔离夹具验收（不触碰本机真实 Skill）

所有测试使用 `tempfile.TemporaryDirectory()` 构造临时 HOME，并把 `skill_market` 的
`HOME/POOL/BOTS_ROOT/ARCHIVE_ROOT/MARKET_ROOT/INDEX_FILE/CACHE_DIR` 与
`skill_browser.inventory` 的扫描上下文都指向夹具；验收结束后未触碰真实 `~/.agents/skills`、
`~/.orca`、`~/orca-archives` 等路径。

测试覆盖（44 项）：

- 计划 dry-run：未创建目标目录、归档目录、索引或文件；未确认/缺 token/错 token 均被拒绝。
- 本地路径安装、本地 Git 安装（含 commit 解析）、Marketplace 离线夹具安装
  （mock `resolve_skill_source`/`fetch_skill_files`）。
- 覆盖安装：文件差异预览、旧版本备份、覆盖后回滚恢复逐文件一致的旧树。
- 更新：备份旧版本、文件变更预览、原子替换、更新后回滚恢复 v1 树；本地有改动默认阻止；
  无索引基线默认阻断（`unknown_local_baseline`），显式允许后才可执行。
- 卸载：备份后删除目录与索引条目；回滚从备份恢复目录与索引，tree_hash 与原始一致。
- 失败注入：`_swap_in` 半写、归档目录创建失败、卸载时索引保存失败、回滚时索引保存失败均
  不留半成品并保留正确状态记录；确认 token 二次使用被拒绝。
- 项目根：资产携带精确 `project_root`，`target` 与 `key` 漂移或路径不一致被拒绝。
- 路径安全：本地源 `../`、`.env`、`id_rsa`、软链文件、敏感目录、目标分类 `../outside`、
  白名单外路径、归档根/子路径作为目标等均被拒绝。
- 目标漂移：计划后目标变化、操作后目标漂移、备份被篡改或 manifest 不匹配均拒绝回滚。
- 隔离性：`skill_browser.inventory` 使用 `skill_market` 夹具路径，不读真实 HOME。
- 能力拒绝：MCP/Plugin/Hook/CLI 与 enable/disable 均只读/不支持。
- 归档脱敏：manifest 包含目标/来源/文件哈希但无凭据/token 值；HTTP 错误同样脱敏。
- HTTP 端到端：无 `X-SkillManage-Token` → 403；带 token + 同源头完成 plan/execute；同 token
  二次执行 → 409；capabilities/records 可读；无 token 静态导出无写能力。

执行结果：

```bash
python3 -B -m unittest discover -s skills/skill-management/scripts/tests -t skills/skill-management/scripts -v
# Ran 44 tests ... OK
node --check /tmp/skillmanage_page.js
python3 -B -m py_compile skills/skill-management/scripts/*.py skills/skill-management/scripts/tests/test_skill_assets.py
git diff --check
```

临时 HOME 真实进程 E2E（`HOME=<tmp>`，127.0.0.1 临时端口）：

- 无 `X-SkillManage-Token`：`POST /api/ops/plan` → 403。
- 预览：`POST /api/ops/plan` → 200，`dry_run=true`，生成目标
  `<project>/.agents/skills/<name>`，预览时目标不存在。
- 执行：`POST /api/ops/execute`（confirm+plan_id+token）→ 200 `status=success`。
- 更新 → 回滚 → 卸载 → 回滚全部成功，最终恢复 v1 文件；`/api/ops/records` 返回记录。
- 无头浏览器（Chrome + Playwright，临时 HOME）：资产页「预览安装计划」→ 预览弹窗字段齐全
  → 「明确确认并执行」→ 选中项目 Skill →「预览卸载计划」→ 页面刷新后记录面板可见
  `SUCCESS` 与「预览回滚此操作」按钮，无 pageerror。

## D1–D8 的默认假设（阶段 4）

| 编号 | 采用的可逆默认 |
| --- | --- |
| D1 | 首版只让 Skill 全流程可写；MCP/Plugin/Hook/CLI 维持只读预览/不支持 |
| D2 | enable/disable 不实现；仅提供拒绝说明，等待逐类型语义确认 |
| D3 | HarnessKit Marketplace 仍未验证；阶段 4 写来源不引入未确认 Provider |
| D4 | 写目标仍只允许 Skill 白名单（公共池分类 / Bot skills / 项目 `.agents/skills`）；不改 agent 配置 |
| D5 | Python 独立实现，不复制 HarnessKit Rust/Tauri 代码 |
| D6 | `pascal-skills` 等来源只读，更新只改运行副本；不回写来源仓库 |
| D7 | 同实体按既有归并规则；写操作拒绝覆盖仍在位且无确认的目标，不自动合并/删除 |
| D8 | 已知例外维持 info 降级，不自动清理 |

## 已知限制与后续

- 远程 Git 仓库 / 远程 Git URL 安装暂不支持（只做本地 Git archive 只读提取）；需要先补
  allowlist 与网络边界评审。
- Marketplace 更新检查复用 `skill_market.check_updates`；`/api/ops` 的 update 仍需显式传来源
  （本地路径、本地 Git 或 Marketplace provider/repo/skill_id），不自动把在线更新候选转成写操作。
- MCP/Plugin/Hook/CLI 的安装/启用/禁用/配置改写不在阶段 4（D2/D4 未定）。
- 旧市场面板保留既有安装/更新/卸载流程；新 `/api/ops/*` 是其之外独立增量，不替代旧接口。
- 归档 manifest 与操作日志保留在 `~/orca-archives/skill-installs/`，不会自动清理旧归档。
- 不自动修改客户端投影软链；卸载后若发现悬空投影，由审计提示人工处理。
- 本机真实 Skill 未执行安装/更新/卸载，仅只读扫描与零变化核对。
