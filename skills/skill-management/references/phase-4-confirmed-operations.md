# skillManage 阶段 4 受控操作验收记录（2026-12-22）

本记录对应 `scripts/skill_ops.py`（统一 OperationPlan/OperationRecord 与写入执行）、`scripts/skill-browser.py` 的 `/api/ops/*` 端点与页面入口。

## 范围与实现

- **仅 Skill 可写**：`install` / `update` / `uninstall` / `rollback`；`enable` / `disable` 明确不支持（未证明可安全回滚，D2 未定）。
- **MCP / Plugin / Hook / CLI**：`plan_operation` 返回 `supported=false`、`can_execute=false` 的只读预览与 `blocked_reason`；无 `plan_id`/`confirm_token`，执行被拒绝。能力矩阵见 `GET /api/ops/capabilities`。
- **统一 OperationPlan（dry-run）**：`POST /api/ops/plan` 只读生成计划，包含 `action`、`asset_type`、`name`、`target`（layer/category/bot/project/path/root）、`source`（脱敏 URL/仓库/commit/路径）、`version`、`files`（path/size/sha256）、`before`/`after`、`changes`（added/modified/removed）、`risks`、`warnings`、`backup`（归档根与备份路径）、`rollback` 动作说明、`plan_id`、`confirm_token`、`expires_at`。默认 900s 过期。
- **显式确认**：`POST /api/ops/execute` 必须带 `confirm=true` + 匹配 `plan_id` 的 `confirm_token`，并继续要求 `X-SkillManage-Token` 与 Host/Origin/Referer 同源检查。确认 token 一次性；重复使用返回 409；缺失/错误 token 返回 403/400；目标或来源在计划后变化（重算 `signature` 不一致）拒绝执行。
- **来源支持**：
  - Marketplace：复用 `skill_market` 的 `resolve_skill_source` / `fetch_skill_files`（skills.sh / anthropics），保留 git blob sha 校验与 `SKILL.md` name 校验。
  - 本地路径（`source.type=local_path`）：只读扫描本地目录，拒绝软链、路径穿越、`.env`/`id_rsa` 等敏感文件名、非普通文件与超限文件。
  - 本地 Git 仓库（`source.type=git`）：仅接受本地绝对路径仓库（远程 URL 暂不支持），用 `git archive` 只读提取指定 `subpath`/`ref`，拒绝 archive 中软链/硬链/路径越界，并记录解析后的 commit。
- **备份与回滚**：写入前在 `~/orca-archives/skill-installs/<timestamp>-<name>/` 创建 `backup/` 与 `manifest.json`；`manifest` 保存 `OperationRecord`（`record_id`、`plan_id`、before/after、`before_backup_dir`、`before_index_entry`、文件哈希、`rollback_available`、日志）。写入采用同父临时目录 + 原子 rename；落盘后校验树哈希；失败自动回滚并写入 `rolled_back` 状态的 manifest。
- **回滚**：`POST /api/ops/plan` + `execute` 的 `action=rollback` 接受 `record_id` 或 `manifest_path`；回滚前校验操作后目标树哈希未漂移、操作前备份逐文件校验一致，回滚本身先备份当前状态，因此可再次恢复。卸载回滚会恢复目录与市场索引条目。
- **安全边界**：复用 `skill_market.validate_target`/`_resolve_by_key`/`_project_real` 的 realpath 白名单（公共池分类、Bot `skills/`、项目 `.agents/skills/`），拒绝软链目标、`..`、根目录、受管目录内项目根与参数注入；归档只写 `~/orca-archives` 白名单根；日志与 manifest 经 URL/凭据字段脱敏，不记录秘密。
- **旧功能不变**：`/api/market/plan|install|update|uninstall` 与 `skill_market.py` 未改；旧市场面板浏览/详情/计划/备份/回滚流程保持原样。

## 隔离夹具验收（不触碰本机真实 Skill）

所有测试使用 `tempfile.TemporaryDirectory()` 构造的临时 HOME，并把 `skill_market` 的 `HOME/POOL/BOTS_ROOT/ARCHIVE_ROOT/MARKET_ROOT/INDEX_FILE/CACHE_DIR` 指向夹具；验收结束后未触碰 `~/.agents/skills`、`~/.orca`、`~/orca-archives` 等真实路径。

测试覆盖：

- 计划 dry-run：`/api/ops/plan` 未创建目标目录、归档目录、索引或文件；未确认/缺 token/错 token 均被拒绝。
- 本地路径安装、本地 Git 安装（含 commit 解析）、Marketplace 离线夹具安装（mock `resolve_skill_source`/`fetch_skill_files`）。
- 更新：备份旧版本、文件变更预览、原子替换、更新后回滚恢复逐文件一致的 v1 树；本地有改动默认阻止更新，`allow_local_modified=true` 才可覆盖。
- 卸载：备份后删除目录与索引条目；回滚从备份恢复目录与索引，树哈希与原始一致。
- 失败注入：模拟 `_swap_in` 半写后抛错，自动回滚清理半成品并记录 `rolled_back`；确认 token 二次使用被拒绝。
- 路径安全：本地源含 `../`、`.env`、`id_rsa`、软链文件、目标分类 `../outside`、白名单外路径、归档根作为目标等均被拒绝。
- 计划后目标漂移：创建同名目标后确认执行被拒绝。
- 归档脱敏：manifest 包含目标/来源/文件哈希但无凭据/token 值。

执行结果：

```bash
python3 -B -m unittest discover -s skills/skill-management/scripts/tests -t skills/skill-management/scripts -v
# Ran 35 tests ... OK
```

HTTP 端到端（隔离 HOME，本机 127.0.0.1 临时端口）：

- 无 `X-SkillManage-Token`：`POST /api/ops/plan` → 403
- 预览：`POST /api/ops/plan` → 200，`dry_run=true`，生成目标 `/…/.agents/skills/general/<name>`
- 执行：`POST /api/ops/execute`（confirm+plan_id+token）→ 200 `status=success`
- 二次执行同 token → 409 `conflict`
- 回滚：`rollback` plan + execute → 200 `status=success`，目标目录回到安装前（不存在）
- `GET /api/ops/records` → 返回操作记录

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

- 远程 Git 仓库 / 远程 Git URL 安装暂不支持（只做本地 Git archive 只读提取）；需要先补 allowlist 与网络边界评审。
- Marketplace 更新检查复用 `skill_market.check_updates`；`/api/ops` 的 update 仍需显式传来源（本地路径或 Marketplace provider/skill_id），不自动把在线更新候选转成写操作。
- MCP/Plugin/Hook/CLI 的安装/启用/禁用/配置改写不在阶段 4（D2/D4 未定）。
- 旧市场面板保留既有安装/更新/卸载流程；新 `/api/ops/*` 是其之外独立增量，不替代旧接口。
- 归档 manifest 与操作日志保留在 `~/orca-archives/skill-installs/`，不会自动清理旧归档。
