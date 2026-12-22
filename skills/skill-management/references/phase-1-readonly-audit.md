# skillManage 阶段 1 只读扫描验收记录（2026-12-22）

本记录对应 `skills/skill-management/scripts/skill_assets.py`（统一只读扫描）与 `scripts/skill-browser.py`（接入 API / 页面 / 静态导出）。

> 注：阶段 2 已补齐 MCP/Plugin/Hook/CLI 只读发现与 Marketplace Provider 结构，见同目录 `phase-2-readonly-adapters.md`；本文保留阶段 1 当时的范围与证据，其中“阶段 1 只完整发现 Skill”等表述已被阶段 2 增量取代。

## 范围与实现

- **Provider 接口**：`Provider.capabilities()/supports()/describe()/discover_sources()`；已实现 `PascalLocalProvider`、`BuiltinMarketProvider`（skills.sh、anthropics/skills），HarnessKit Marketplace 保留 `unverified` 占位（D3 待定）。
- **AssetAdapter 接口**：`AssetAdapter.discover()/describe_asset()/check_health()/supports_write()/plan_install()/plan_update()/plan_uninstall()/apply()/rollback()`；阶段 1 仅 `SkillAdapter` 发现 Skill，`McpAdapter` / `PluginAdapter` / `HookAdapter` / `CliAdapter` 当时为 `supported=false`，已由阶段 2 补齐（见 phase-2 记录）。
- **统一 Asset 字段**：名称、类型、层级、`agents[]`、`occurrences[]`、来源（`source_ref` / 脱敏 `source_url`）、版本、更新状态（`version_recorded` / `unknown`）、权限（frontmatter `metadata.requires`）、健康/审计、启用状态、路径/真身、`merge_key` 与错误。
- **归并策略（D7 默认）**：同一 `真实路径 + 类型 + 来源` 归并到同一资产，记录 `occurrences[]`，客户端投影通过 `agents[]` / `referenced_by[]` 归属；同名不同路径只标 `same_name_conflict`，不自动合并、不删除。
- **脱敏**：`sanitize_source_url()` 在进入领域模型前移除 userinfo、query、fragment；HTTP 访问日志再做一次正则脱敏；测试用假凭据断言模型、API、页面、导出均不出现原文。
- **只读**：`scan_inventory()` 仅调用 `stat`/`read`/`listdir`/`resolve`；阶段 1 新增端点均为 GET；现有市场写端点未改动。

## 本机真实扫描样例（2026-12-22，当前 worktree 对应机器）

执行：

```bash
python3 -B skills/skill-management/scripts/skill-browser.py --export /tmp/skillmanage-phase1.html
```

结果：`public=15 toplevel=1 bot=9 project=69 clients=5 anomalies=4`，静态快照约 1.0 MB，包含 `schema_version=1`、`sources`、`assets`、`providers`、`adapters`、`diagnostics`。

统一扫描统计：

| 项目 | 值 |
| --- | --- |
| 来源（sources） | 25：local_source 5、bot_root 6、client_root 5、project_root 4、market_provider 5 |
| 来源状态 | available 24、unverified 1（HarnessKit Marketplace 占位） |
| 统一资产（assets） | 94，全部为 `skill`（阶段 1 只完整扫描 Skill） |
| 资产层级 | public 15、toplevel 1、bot 9、project 69 |
| 更新状态 | version_recorded 20、unknown 74（阶段 1 不联网检查） |
| 健康/审计 | same_name_conflict 6（ambition-gate 跨 6 个 Bot）、upstream_external 2（ego-browser 分类目录 + 顶层入口）、known_exception 1 |
| 投影 | 5 个客户端根，20 个投影条目；Claude/Codex/Pi/DSH/OpenCode 均覆盖 |

典型样例：

- `archify`：1 个资产，`source_id=pool-root:0`，`agents=[claude, codex]`，`version=2.16`，`update_status=version_recorded`。
- `ego-browser`：2 个资产（分类目录入口与已知例外顶层入口），真实路径相同但归并键按来源区分；顶层入口带 `known_exception`（info）和 `upstream_external`（info）。
- 说明：本机 `ego-browser` 分类入口指向分类目录真身，顶层入口指向 ego lite 外置 bundle，真实路径不同，因此不归并；若两处真身相同且来源相同，会合并为一条资产并保留 `occurrences[]`（夹具测试 `test_same_real_path_and_source_merges_with_occurrences` 覆盖）。
- `skill-management`：1 个资产，位于公共池 `general`，`agents=[claude, codex]`，版本字段未知（`update_status=unknown`）。
- `ambition-gate`：6 个 Bot 私有实体路径不同，全部标 `same_name_conflict`（warning），不自动合并。

环境证据：`python3 --version` 为 Python 3.14.6；`command -v cargo` / `command -v rustc` 均为空（本机无 Rust 工具链），扫描与导出未调用 Rust 或网络。

## 与 HarnessKit-pascal 的对照差异（只读参考）

参考位置：`/Users/pengbin/orca/workspaces/HarnessKit-pascal/leatherjacket/crates/hk-core/src/pascal_sources.rs`、`scanner.rs`、`models.rs`。阶段 1 未修改该工作树。

| 能力 | HarnessKit-pascal | skillManage 阶段 1 | 差异/原因 |
| --- | --- | --- | --- |
| 本地来源根 | 4 分类池 + bots + 5 客户端 + registry sources/projects | 相同，并额外生成 `client_root` 来源记录 | 以 skillManage 现有三层与审计脚本为准；客户端根同时作为来源展示 |
| 市场 Provider | skills.sh 三视图 + anthropics 缓存元数据 | 相同，另保留 HarnessKit Marketplace 占位 | HarnessKit 的 D3 来源映射尚未确认，不伪造能力 |
| 市场索引 | 按 entry 生成 `market-index:*` 来源，URL 去 userinfo/query/fragment | 同样生成来源，并把来源/版本挂到对应 Asset | skillManage 额外做资产归并和 provenance 关联 |
| 资产发现 | Skill/MCP/Plugin/Hook/CLI 五类（Rust scanner） | 仅 Skill 完整发现；其余 Adapter 明确 `supported=false` | 符合阶段 1 范围与 D1；失败不误报为无资产 |
| 健康检查 | 扩展级 health/audit 与权限推断 | Skill 的悬空软链、缺失 frontmatter/name、同名冲突、外置、已知例外 | 阶段 2 再扩展 MCP/Hook/Plugin/CLI 规则与权限面 |
| URL 脱敏 | 去 userinfo/query/fragment，含单测 | 同等脱敏，新增 `sanitized_url` 状态与 API/导出/日志负向测试 | Rust 的 `sanitize_url` 不保留 IPv6 方括号等边界；Python `urlsplit` 保留主机与路径 |
| 许可证/代码 | Apache-2.0 主体（Artwork 例外） | 全量 Python 独立实现，不复制 Rust/Tauri | 遵循 D5 的默认保守假设；无需引入 Rust 工具链 |

## D1–D8 采用的默认假设（最小可逆、可扩展，不阻塞阶段 1）

| 编号 | 阶段 1 默认假设 |
| --- | --- |
| D1 | 阶段 1 只完整发现 Skill；MCP/Plugin/Hook/CLI 在 Adapter 中声明未支持，阶段 2 再逐类接入 |
| D2 | 阶段 1 统一资产页只读；既有市场写端点语义不变，不新增类型写操作 |
| D3 | HarnessKit Marketplace 只做 `unverified` 占位，不启用网络请求，不假设 Smithery/CLI 来源 |
| D4 | 写目标继续沿用既有 Skill 白名单；阶段 1 不扩大到 agent 配置文件 |
| D5 | 以行为参照、Python 独立实现，不复制 HarnessKit Rust/Tauri 代码 |
| D6 | `pascal-skills` 等来源保持只读；更新状态仅显示记录/未知，不执行回写 |
| D7 | 按「真实路径 + 类型 + 来源」归并；同名不同路径并列并标 `same_name_conflict`，不自动合并 |
| D8 | 延续 `ego-browser` 等 known exception（info 级别）；不自动清理，不升级为错误 |

## 已知限制与后续

- MCP/Plugin/Hook/CLI 的实际本地配置发现、权限推断与审计规则属于阶段 2（现已实现只读发现；写操作仍未实现）。
- 阶段 1 不联网检查更新，`update_status` 仅反映是否有本地记录的版本/commit；阶段 3 再接入 `UpdateCandidate` 状态机。
- HarnessKit Marketplace 与 Smithery / Agent-first CLI 的具体映射待 D3。
- 现有 `skill-browser.py` 的旧市场面板没有改动；新增统一资产/来源页签与 API 只读取同一份扫描模型。
