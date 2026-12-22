# skillManage 阶段 2 只读适配验收记录（2026-12-22）

本记录对应 `scripts/skill_assets.py`（统一只读扫描）与 `scripts/skill-browser.py`（API / 页面 / 静态导出）的阶段 2 增量。

## 范围与实现

- **AssetAdapter**：五类均已接入只读发现；`capabilities().supported=true`、`supports_write=false`；`plan_install/plan_update/plan_uninstall/apply/rollback` 全部返回不支持。
- **MCP**：Codex `~/.codex/config.toml [mcp_servers]`、Claude `~/.claude.json`（顶层及 `projects[*].mcpServers`）、Pi `~/.pi/agent/mcp.json`、OpenCode `~/.config/opencode/opencode.json [mcp]`、Claude `settings.json`（如存在）。只读名称、transport（stdio/http）、enabled、脱敏 URL、命令摘要；`env`/`http_headers`/`headers` 只记录“存在凭据声明”，不读取值。
- **Plugin**：Claude `plugins/installed_plugins.json`、`settings.json#enabledPlugins`、Codex `[plugins]`、OpenCode `plugins/`、DSH `profiles/*/cordis*.yml` 的 plugins 包名；缺失安装路径 → `missing_path`，禁用 → `disabled`。
- **Hook**：Claude `settings.json#hooks`、Codex `hooks.json` + `config.toml [hooks.state]`；同一事件与序号合并为一条并保留 executable/state 标记；命令摘要仅显示可读标签，不返回参数或环境内容。
- **CLI**：仅扫描 `PATH` 与受控候选清单（含 node/npm/python3/git/gh/magpie/orca/codex/claude/swiftc/browser-use/ego-browser 等）；只检查文件与可执行位，不运行 `--version`，不做安装/升级。
- **Marketplace Provider**：`skills.sh`、`anthropics`、`pascal_local`、`harnesskit_marketplace`。HarnessKit 默认 `unverified`；允许通过 `~/.agents/skill-manage/providers.json` 配置地址（仍为 `unverified`，不联网验证，不伪造能力）。
- **筛选/健康**：`/api/assets` 支持 `q/type/layer/agent/status/source/transport`；`state=disabled` 与 `multi_agent` 标记；`shared_asset` 仅作 info，不误报为错误。
- **脱敏**：URL userinfo/query/fragment 在进入领域模型前移除；命令摘要不含参数；凭据字段只输出布尔 `credentials_present`。

## 本机真实扫描（2026-12-22）

```bash
python3 -B skills/skill-management/scripts/skill-browser.py --export /tmp/skillmanage-phase2.html
```

结果：`public=15 toplevel=1 bot=9 project=69 clients=5 anomalies=4`，静态快照约 1.31 MB，包含五类资产与 Provider/Adapter 诊断。

统一扫描统计：

| 项目 | 值 |
| --- | --- |
| 资产总数 | 217 |
| Skill | 94（公共 15、池顶层 1、Bot 9、项目 69） |
| MCP | 20（Claude 5、Codex 7、OpenCode 4、Pi 4；含 1 个项目级 `project_probe` 来自 Claude 项目配置） |
| Plugin | 57（Claude 8、Codex 15、OpenCode 5、DSH 29） |
| Hook | 25（Claude 16、Codex 9：`hooks.json` 与 `hooks.state` 已按事件+序号合并） |
| CLI | 21（`PATH` 受控候选） |
| 来源 | 41：本地池 5、Bot 6、客户端 5、项目 4、资产配置 16、市场 Provider 5 |
| 健康/审计 | `shared_asset` 20（info）、`same_name_conflict` 6（Skill 跨 Bot）、`missing_path` 3（Claude 插件安装目录缺失）、`upstream_external` 2、`disabled` 1（`computer-use` MCP）、`known_exception` 1 |

样例：

- MCP `chatgpt-exa`：Claude/Codex/Pi/OpenCode 各一条，`transport=http`，`endpoint=https://mcp.exa.ai/mcp`，`credentials_present=false`；四者通过 `shared_asset` info 提示跨 agent 共享。
- MCP `env_mcp`（夹具）：`credentials_present=true`，仅输出 `env/headers (values are not read into the model)`，不包含 header 值。
- Hook `codex:pre_tool_use:0`：合并 `hooks.json`（可执行）与 `config.toml hooks.state`（启用），`command=orca-agent-hook`，`flags=[hook, executable, state]`。
- Plugin `@deepseek-ai/dsh-tool-fs`：由 DSH `profiles/acp/cordis.patch.yml` 的嵌套 `plugins:` 读取包名；`@deepseek-ai/dsh-tool-fs` 等 29 项。
- CLI `magpie`、`orca`、`codex`、`claude`、`swiftc`、`browser-use`、`ego-browser` 等 21 项，全部 `transport=executable`，只做 stat/权限检查。

环境证据：Python 3.14.6；`cargo`/`rustc` 不在 PATH；扫描未联网、未写配置、未调用 Rust。

## 与 HarnessKit-pascal 的阶段 2 对照（只读参考）

参考：`crates/hk-core/src/scanner.rs`、`models.rs`、`pascal_sources.rs`（未修改工作树）。

| 能力 | HarnessKit-pascal | skillManage 阶段 2 | 差异/原因 |
| --- | --- | --- | --- |
| MCP | 各 agent 配置 / server 定义 / transport / 启用 | Codex/Claude/Pi/OpenCode 配置只读发现，transport/enabled/脱敏 URL | 未读取 env/header 值；DSH 暂无 MCP 配置入口，标为无发现而非“无资产” |
| Plugin | 插件目录、缓存、清单、启用 | Claude installed + enabled、Codex `[plugins]`、OpenCode 目录、DSH 声明 | 阶段 2 不做插件写操作，不做市场更新 |
| Hook | hook 配置、事件、命令、启用 | Claude/Codex hooks + Codex trust state；命令仅摘要 | 不返回脚本正文/参数，降低泄露面 |
| CLI | 可执行文件、版本、来源、KNOWN_CLIS | PATH + 受控候选、可执行位、来源 | 不执行二进制、不跑版本命令（只读优先） |
| 市场 Provider | skills.sh/anthropics 等 | skills.sh/anthropics/Pascal Local/HarnessKit 占位 | HarnessKit Marketplace 待 D3，不伪造地址或数据 |
| 权限/审计 | 扩展级权限推断与风险规则 | `permissions` 仅显式声明与“存在凭据声明”；未做语义推测 | 避免把未知误报为确定权限 |

## 阶段 2 对 D1–D8 的默认假设更新

| 编号 | 阶段 2 假设 |
| --- | --- |
| D1 | 五类均做只读发现；不做任何 MCP/Plugin/Hook/CLI 写操作，写能力待 D2 |
| D2 | MCP/Plugin/Hook/CLI 的启用/禁用/安装/升级继续只读展示，不自动写配置 |
| D3 | HarnessKit Marketplace 保持 `unverified` + 可配置占位，不假设具体外部来源 |
| D4 | 写目标仍只保留在既有 Skill 白名单；阶段 2 不扩展 |
| D5 | 行为参照 + Python 独立实现，不复制 Rust/Tauri |
| D6 | 版本源与运行副本保持只读；不执行回写 |
| D7 | 同一真实路径+类型+来源自动归并；跨 agent 同名配置标 `shared_asset`（info）与 `multi_agent`，不自动删除 |
| D8 | `ego-browser` 等 known exception 继续 info；不自动清理 |

## 已知限制与后续

- 阶段 2 不联网；`update_status` 对 MCP/Plugin/Hook/CLI 统一为 `not_checked`，Skill 仍为 `version_recorded/unknown`。
- 不读取 `~/.claude.json` 中非 MCP 的个人内容，不读取 OpenCode/Pi/DSH 的凭据与 env 值；仅扫描列出的配置结构。
- MCP 的 `args`、Hook 的完整命令、DSH 插件的配置内容均不展示。
- DSH profile 的插件列表来自 YAML 结构扫描，未执行 JS 表达式或解析 `!!js` 条件。
- CLI 版本与更新检查、真实 HarnessKit Marketplace 接入、Marketplace 更新检查属于阶段 3。
