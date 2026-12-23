---
name: skill-management
description: 管理 skill 的归属、迁移与验收。新建、搬迁、合并或删除 skill，判断它该放项目 `.agents/skills/`、bot 私有目录还是公共池，规划 Codex/Claude/Hermes 投影与配置路径，排查同名双实体、悬空软链、索引失效与凭据误入库时使用。只写某个 skill 的正文、或只做一次普通业务任务时不用。
metadata:
  requires:
    - ~/.agents/skills/AGENTS.md                        # 公共池归属、分类、迁移、凭据的现行规则
    - 目标项目根 AGENTS.md 与 .agents/skills/index.md    # 项目级落点与登记
  related:
    - cross-agent-skill-library                         # cc-switch 与跨 Agent 发现机制，不重复
---

# skill 管理：放哪、怎么搬、怎么验

> 本 skill 管 skill 的**归属与生命周期**，不管某个业务 skill 的具体内容。
> 归属、分类、投影、凭据的现行规则写在运行库的 `AGENTS.md` 里；本 skill 只给判断顺序、迁移动作和验收清单，不复制规则正文。
> 冲突时：运行库现行 `AGENTS.md` > 本 skill；owner 的当场决定 > 两者。

## 0. 什么时候用

**用**：

- 新建 skill，先要决定放哪一层。
- 把 skill 从公共池下沉到项目、从项目提回公共池、或在 bot 之间转交。
- 出现同名 skill、两个真身、悬空软链、投影不生效、索引链接断掉。
- 迁移收尾验收，或周期性审计技能库。

**不用**：

- 只是给某个 skill 补一段正文、改一个命令。
- 普通业务任务，skill 只是被调用。
- 第三方 skill 的上游升级——按公共池 `AGENTS.md` 的 `external/` 流程走。

**不要并行拆给多个 worker**：一个 skill 的真身、投影、索引必须由同一个人按顺序改。只读盘点可以并行，写动作不要。

## 1. 先分层，再分类

### 1.1 两个问题定归属

问两句：

1. **换一个项目，它还有用吗？**
2. **换一个 bot，它还有用吗？**

| 换项目仍有用 | 换 bot 仍有用 | 归属 | 落点 |
| --- | --- | --- | --- |
| 是 | 是 | 公共池 | `~/.agents/skills/<category>/<name>/`（2026-12-20 起顶层不再建一级软链） |
| 是 | 否 | bot 专属 | `~/.orca/bots/<bot>/skills/<name>/` |
| 否 | 是 / 否 | 项目专属 | `<project>/.agents/skills/<name>/` |
| 否 | 否 | 不做成 skill | 写进当次任务文档，不建目录 |

判据只认这两个问题，不认「谁写的」「哪个聊天里先用」「目录里有没有 LICENSE」。

一句话版：**项目专属放项目 `.agents/skills/`，bot 专属放 bot 私有目录，两个都是「有」才进公共池。**

### 1.2 公共池内部再分类

进了公共池，再按 `~/.agents/skills/AGENTS.md` §3 分：

- `external/`：skill 描述的能力由外部方发布，跟着上游发版升级。
- `general/`：自建通用能力层，不绑定固定业务场景。
- `scenario/`：自建场景流程，绑定具体业务情形。

`general/` 与 `scenario/` 的分界只问一句：**换一个业务场景，它还有用吗？** 有用 → `general/`；没用 → `scenario/`。

分类看的是**技能描述的那个能力/产品**，不是文件特征。详细判据和误判案例以公共池 `AGENTS.md` §3 为准，这里不复制。

### 1.3 pascal-skills 是归档层，不是第四层运行库

- `pascal-skills` 是**跨项目自建 skill** 的版本化权威副本；它不被 agent 加载，也不软链到运行库。
- 项目专属 skill 由项目仓库版本管理；bot 专属 skill 由 bot 目录管理。**不要**再把它们复制进 `pascal-skills`，那会多出第二份真源。
- 公共池里的自建 skill：正文在 `pascal-skills` 改，再复制到运行库；运行副本的改动按周回流。外部 skill 不归档到这里。
- 归档约定以 `pascal-skills/README.md` 为准。

## 2. 单一真身与投影

运行库里一个 skill **只能有一个实体目录**，其余位置全是软链：

| 位置 | 形态 | 说明 |
| --- | --- | --- |
| 公共池分类目录 | 实体 | 真身；新 skill 必须放这里 |
| 公共池顶层 | 不建入口（2026-12-20 起） | 分类目录即唯一入口；旧机器残留的顶层兼容软链只报 `legacy top-level alias`，`ego-browser` 是已知例外 |
| `~/.codex/skills/<name>` | 软链 | 指向真身 |
| `~/.claude/skills/<name>` | 软链 | 指向真身 |
| 项目 `.agents/skills/` | 实体 | 项目专属 skill 的真身；不要再放公共池 |
| bot `skills/` | 实体 | bot 专属；不向其他 agent 投影 |

硬规则：

- 移动一律 `mv`，不用 `cp`。`cp` 只允许一个场景：从 `pascal-skills` 归档复制到运行库。
- 顶层实体目录只应是历史遗留或安装器直接写入；新增自建 skill 只放分类目录，**不再建一级软链**，也不要复制这个形态。
- 出现同名两份实体，Hermes 会拒绝解析裸名（`Ambiguous skill name`），该技能对所有 agent 失效。
- Orca 的 `skills installed` 会把同一个名字从多个来源各列一行，这本身不是冲突；判断冲突看**实体目录**是否两份。
- 跨根投影用绝对路径可以跑，但项目目录一移动就断；迁移后必须用 `realpath` 两侧对比，不能只看单侧。

cc-switch、Hermes 分层和 Orca 来源标注的机制不在本 skill 展开，见 Hermes 的 `cross-agent-skill-library`。

### 2.1 各类客户端的入口形态（2026-12-20 起）

公共池顶层只放 `external/`、`general/`、`scenario/`、`learned/` 和 `AGENTS.md`。递归扫描的 Harness（Codex、Pi、OpenCode、Hermes）直接读分类目录；只扫一层的 DSH 用 profile 里的 `customSkillDirs` 注册三个分类目录；只读自身目录的 Claude Code 在 `~/.claude/skills/` 建软链，直接指向分类真身（如 `../../.agents/skills/external/mole`），不要指向公共池顶层路径。`~/.agents/skills/ego-browser` 是 ego lite 自动重建的已知例外。

## 3. 迁移步骤

### 3.1 先盘依赖

公共池 `AGENTS.md` §5.1 列出的依赖；迁移前逐项确认，缺一项都不算完成：

1. 公共池分类目录里的真身与入口（顶层已无一级软链，2026-12-20 起）。
2. `~/.codex/skills`、`~/.claude/skills` 投影。
3. 状态目录里的兼容软链。
4. Hermes `config.yaml` / profile 里的 MCP 脚本路径。
5. 插件或脚本里硬编码的 `~/.agents/skills/<skill>/...`。
6. skill 正文和 references 里的旧路径。

第 6 类最容易漏：它不报错，只误导下一个 agent。

### 3.2 再动手

```bash
# 0) 先读现行规则，别凭记忆
cat ~/.agents/skills/AGENTS.md

# 1) 迁移前计数与备份
find ~/.agents/skills -name SKILL.md | wc -l
find ~/.agents/skills -type f ! -name AGENTS.md | wc -l
tar -czf /tmp/skills-backup-$(date +%Y%m%d-%H%M%S).tar.gz -C ~/.agents/skills <skill>

# 2) 实体移动（不是 cp）
mkdir -p <project>/.agents/skills
mv ~/.agents/skills/<category>/<skill> <project>/.agents/skills/<skill>

# 3) 重建投影
ln -sfn <project>/.agents/skills/<skill> ~/.codex/skills/<skill>
ln -sfn <project>/.agents/skills/<skill> ~/.claude/skills/<skill>

# 4) 两侧收敛
diff <(realpath ~/.codex/skills/<skill>) <(realpath <project>/.agents/skills/<skill>)
```

要点：

- 先 `mv` 真身，再改投影；顺序反了会有一段时间所有入口都断。
- 迁移期间不要在新旧两个位置各留一份实体。
- 运行态、缓存、取证输出、凭据留在磁盘，按项目 `.gitignore` 排除，不要跟着 `git add`。
- 项目里的 skill 索引（如 `.agents/skills/index.md`）同步登记：清单、数量、迁移日期、来源与去向。
- 公共池 `AGENTS.md` 里描述该 skill 归属的段落要同步改；否则下一个 agent 会按旧路径找。

### 3.3 迁移后必须改的引用

- 公共池 `AGENTS.md` 的清单/特例章节。
- 项目根 `AGENTS.md` 与 `.agents/skills/index.md`。
- Hermes `config.yaml` 与各 profile 的 `mcp_servers.*.args`。
- 插件、脚本、cron/automation 里的绝对路径。
- skill 正文、references、示例命令里的旧路径。

## 4. 凭据与运行态

- 明文凭据只放在 skill 内 600 权限的配置文件（如 `.vmrc`），随真身移动；不得写进 `SKILL.md`、references、脚本硬编码、环境变量或 shell profile。
- 运行态、缓存、取证输出、日志不入库；用 `.gitignore` 排除，不要删除。
- 移动带凭据的 skill 后，跑该 skill 的凭据自检（例如 `check-creds.sh` 期望 `PASS`）。
- 提交前 `git check-ignore -v <file>` 确认凭据文件被忽略；发现已入库的凭据，停下问 owner，不要自行改写历史。
- 只读工具也会「带出」内容：`skill-browser.py --export` 的快照含各层 front matter 与正文预览，对外分享前先确认没有凭据、本机配置、客户信息与历史证据。

## 5. 校验清单

迁移收尾逐项过；任何一项有输出都要解释或修掉，**空输出才算干净**。

| # | 检查 | 通过标准 |
| --- | --- | --- |
| 1 | 计数 | 迁移前后 `SKILL.md` 数与文件数只按预期变化；没有凭空多出/少掉 |
| 2 | 分类入口 | 分类目录里每个 skill 都有可读 `SKILL.md`，front matter 的 `name` 与目录名一致；顶层不再建兼容软链（`ego-browser` 为已知例外） |
| 3 | 悬空软链 | 公共池、Codex/Claude 根、状态目录均无悬空链接 |
| 4 | 同名双实体 | 公共池 / 项目 / bot / agent 根里同一 skill 名只有一份实体目录 |
| 5 | 投影收敛 | `realpath` 两侧一致；不是「能打开」就算 |
| 6 | 索引链接 | 项目 `index.md` 的相对链接全部可达 |
| 7 | 凭据 | 凭据/运行态文件都被 `git check-ignore` 命中 |
| 8 | 真实加载 | `hermes skills list` 能看到且 enabled；`external_dirs` 来源统一显示 `external`，不要拿它判断子分类；DSH profile 的 `customSkillDirs` 覆盖三个分类目录；实际跑一次自带脚本或真实调用 |
| 9 | 旧路径 | 正文、配置、插件里没有指向旧位置的 `agents/skills/<skill>` |
| 10 | 提交范围 | `git status --porcelain` 只有预期文件；没有把别的项目/工作区带进来 |

### 一键核对脚本（随包发布）

检查器是 `scripts/skill-audit.sh`（只读，Python 内联，不落临时文件），不再把整段脚本贴进正文：

```bash
# 从本 skill 目录执行
bash scripts/skill-audit.sh                                             # 读可选的 ~/.agents/skill-audit.json
bash scripts/skill-audit.sh --project "$PROJECT" --source "$SOURCE_ROOT/skills"
```

`~/.agents/skill-audit.json` 只放本机，不随包分发：`projects` 是项目根路径数组，`sources` 是源码包父目录数组；显式传参替代本机清单。

它核对五件事（2026-12-20 池模型起）：

1. 分类目录（`external/`、`general/`、`scenario/`）里每个 skill 目录都有可读 `SKILL.md`，且 front matter 的 `name` 与目录名一致。
2. 池内同名 skill 只有一个真身。
3. 客户端投影（`~/.claude/skills`、`~/.codex/skills`、`~/.pi/agent/skills`、`~/.dsh/skills`、`~/.config/opencode/skills`）落在分类目录，不是池根或已退役的顶层路径。
4. DSH profile 的 `customSkillDirs` 覆盖三个分类目录（`acp` / `dsh-tui` / `headless` 必查；`desktop` / `web` 的缺口按 owner 决定只提示）。
5. 项目 / bot 侧不把源码包链成全局可见。

输出是 TSV。`CHECK` 是需要处理的问题，退出码 1；`INFO` 只说明情况、不影响退出码——别的机器还是旧布局（顶层留着兼容软链）只报 `legacy top-level alias`，本机顶层 `ego-browser` 软链（ego lite 每次启动/升级重建）报 `known exception`，都不算违例。`review same name` 与 `source vs runtime SKILL.md` 是人工复核项，不是失败。

第 2 项（一级别名）随之退役：分类目录即唯一入口，`TOP-LEVEL-REAL` 只剩历史遗留或安装器直接落盘的实例。

### 三层浏览 + Skill 市场

按「公共池分类 / Bot 私有 / 项目」三层看本机 Skill，并显示每个 Skill 被哪些客户端软链引用、软链是否落在分类目录、是否悬空：

```bash
# 从本 skill 目录执行；运行库里的位置是 ~/.agents/skills/general/skill-management/scripts/
python3 scripts/skill-browser.py                        # 127.0.0.1:8765
python3 scripts/skill-browser.py --port 8799
python3 scripts/skill-browser.py --export /tmp/skills.html
```

覆盖的客户端投影：`~/.claude/skills`、`~/.codex/skills`、`~/.pi/agent/skills`、`~/.dsh/skills`、`~/.config/opencode/skills`。浏览与审计保持只读（仅 GET/HEAD；`/api/skill` 只读白名单根内的 `SKILL.md`）；「审计」页签等价于跑一次 `scripts/skill-audit.sh`（只读子进程），结论应与本页异常页一致：都是 0 `CHECK` 才算干净。页面支持深浅色主题与 `auto / light / dark` 手动切换（默认跟随系统，`--export` 静态快照同样支持）。资产页支持左右分栏分隔条拖动（左栏 180–420px、右详情栏 260–760px）与表格 6 列列宽拖动（表头和可见行边界均提供 10px 命中手柄，单元格强制不换行，窄表格横向滚动且表头/行同步），宽度保存到 `localStorage` 的 `skill-browser-layout`（仅浏览器存储，不写被扫描目录）。Skill 详情会附加显示 `/api/translation` 的本机 Provider 状态；原始名称、description、SKILL.md 永不覆盖，当前系统语言包未安装时明确显示不可用且不发送原文。`--export` 生成的是静态快照，**里面带各层 Skill 的 front matter 与正文预览**（含 Bot / 项目私有内容），且不含市场写操作（市场页签只显示禁用说明）。要对外分享先确认这三层都能公开，或只截单项页面。

#### 阶段 1 统一只读扫描（资产 / 来源）

`scripts/skill_assets.py` 是只读统一扫描层，提供可扩展的 Provider（外部来源/市场）与 AssetAdapter（Skill/MCP/Plugin/Hook/CLI）接口；`scripts/skill-browser.py` 的 `/api/assets`、`/api/sources`、页面「资产」「来源」页签和 `--export` 使用同一份领域模型。阶段 1 完成 Skill；阶段 2（2026-12-22）已补齐五类只读发现：

- **来源**：公共分类池、Bot 私有、项目（`skill-audit.json` 的 `projects`）、源码（`sources`）、五个客户端投影根、市场索引（`skill-market/index.json`）与内置市场缓存元数据（`skills.sh`、`anthropics/skills`）。HarnessKit Marketplace 仅保留 `unverified` 占位，等待 D3。
- **资产字段**：名称、类型、所属 agent、来源（脱敏 URL/仓库）、版本与更新状态（阶段 1 仅区分「已记录版本 / 未知」，不联网检查）、权限（frontmatter `requires`）、健康/审计、启用状态、路径、错误。归并键为 `真实路径 + 类型 + 来源`；同名不同路径只标 `same_name_conflict`，不自动合并。
- **健康规则**：悬空软链（`broken_symlink`）、缺失 frontmatter/name（`missing_metadata`）、名称不一致、同名多实体、上游外置、已知例外（`ego-browser` 只做 info 提示）。
- **脱敏**：URL 进入领域模型前即去掉 userinfo/query/fragment；页面、API、导出与 HTTP 日志均不出现原始敏感段。
- **阶段 2 MCP**：Codex `config.toml [mcp_servers]`、Claude `~/.claude.json`（含 `projects[*].mcpServers`）、Pi `mcp.json`、OpenCode `opencode.json`；仅解析名称、transport、启用状态与脱敏 URL/命令摘要，`env`/`http_headers`/`headers` 的值不进入模型。
- **阶段 2 Plugin**：Claude `plugins/installed_plugins.json` + `settings.json#enabledPlugins`、Codex `[plugins]`、OpenCode `plugins/`、DSH `profiles/*/cordis*.yml` 的插件包名；缺失安装路径/禁用状态分别标 `missing_path`/`disabled`。
- **阶段 2 Hook**：Claude `settings.json#hooks`、Codex `hooks.json` + `config.toml hooks.state`（同一事件+序号合并为一条并同时保留 executable/state 标记）；命令只保留可读摘要（如 `claude-hook.sh`、`orca-agent-hook`），不返回脚本正文或参数。
- **阶段 2 CLI**：从 `PATH` 与受控候选清单（node/npm/python3/git/gh/magpie/orca/codex/claude 等）发现可执行文件；不执行 `--version`，不探测网络，不做安装/升级。
- **阶段 2 Marketplace**：Provider 结构包含 `skills.sh`、`anthropics`、`Pascal Local`、`HarnessKit Marketplace`；前三者复用现有市场能力，HarnessKit Marketplace 默认 `unverified` 占位，可在 `~/.agents/skill-manage/providers.json` 配置地址但阶段 2 仍不联网验证、不伪造数据。
- **只读**：扫描不发网络请求、不写被扫描目录；`--export` 继续保持只读；现有市场写端点（显式确认 + token + 备份/回滚）保持不变。

新增只读查询端点：`GET /api/assets`（支持 `q/type/layer/agent/status/source/transport`）、`GET /api/sources`（支持 `q/category/status`）；`GET /api/inventory` 在原有三层字段之外增加 `assets/sources/providers/adapters/diagnostics`（含 `assets_by_type`）。离线夹具测试见 `scripts/tests/test_skill_assets.py`。

#### 阶段 3 统一 Marketplace Provider 与只读更新候选

阶段 3（2026-12-22）在现有轻量 Python 架构上把市场能力统一到 Provider 接口，**不新增任何自动写操作**：

- **Provider 结构**：`pascal_local`（本机公共池 / Bot / 项目 Skill，94 类已安装视图）、`skills.sh`、`anthropics`、`harnesskit_marketplace`；统一 `capabilities` 声明 browse/search/detail/update_check/download_plan，不支持的能力明确返回 `unsupported`，不伪造数据。
- **复用现有安全实现**：skills.sh / anthropics 的浏览、详情、缓存、白名单主机、重定向校验与 GitHub API 限流回退继续由 `skill_market.py` 实现；Provider 层只做规范化、脱敏与统一结构。
- **HarnessKit Marketplace**：D3 未定，默认保持 `unverified`；只有本地 `~/.agents/skill-manage/providers.json` 显式配置且标记 `verified=true` 才允许后续接入。阶段 3 对未验证来源返回可解释的 `unverified`，不发起网络请求、不编造地址或条目。
- **只读更新候选**：`GET /api/provider/updates` 汇总 Provider 的只读比较，状态统一为 `update_available / up_to_date / unknown_source / local_modified / uncheckable`（缺失目录另标 `missing`）。本地改动判断复用 `skill_market.local_tree_info` 的树哈希，不修改任何安装目录，不自动更新。
- **统一端点**：`GET /api/providers`、`GET /api/provider/browse`、`GET /api/provider/search`、`GET /api/provider/detail`、`GET /api/provider/updates`；旧 `/api/market`、`/api/market/detail`、`/api/market/updates` 与安装/更新/卸载写端点保持兼容不变。
- **页面**：市场页签增加「统一 Provider」区域（skills.sh、anthropics、Pascal Local、HarnessKit 占位）与「统一更新候选（只读）」视图；现有市场面板的浏览、预览、计划、安装/更新/卸载不变。
- **脱敏**：Provider 返回的 URL 统一经 `sanitize_source_url` 处理，userinfo/query/fragment 不进入页面、API、缓存、日志或导出。

#### 阶段 4 受控 Skill 写入（预览 / 确认 / 备份 / 回滚）

阶段 4（2026-12-22）在保留旧市场写安全机制的前提下，新增独立 `scripts/skill_ops.py` 提供统一 `OperationPlan` / `OperationRecord` 写入层；仅覆盖 **Skill**，MCP/Plugin/Hook/CLI 与 enable/disable 明确返回只读预览/不支持：

- **默认 dry-run**：`POST /api/ops/plan` 只生成计划（目标、来源、版本、文件清单/大小/哈希、before/after、变化、风险、备份位置、回滚动作），不落盘；计划响应包含一次性 `confirm_token` 与 `plan_id`，默认 15 分钟（900s）过期。
- **显式确认**：`POST /api/ops/execute` 必须同时带 `confirm=true`、`plan_id`、`confirm_token`，并仍需既有 `X-SkillManage-Token` 与同源检查；缺少确认/凭证返回 400/403，重复使用或过期返回 409/403。执行前重新计算计划，目标或来源漂移即拒绝。
- **支持来源**：Marketplace（复用 skills.sh / anthropics）、本地路径（`source.type=local_path`）与本地 Git 仓库（`source.type=git`，`git archive` 只读提取，远程 URL 暂不支持）。本地源拒绝软链、路径穿越、`.env`/私钥/凭据文件与超限文件。
- **支持动作**：`install`（可显式 `overwrite`，覆盖前展示文件差异/风险）、`update`（默认拒绝覆盖本地有改动或缺少可信基线哈希的目标，核对预览后可显式 `allow_local_modified=true`）、`uninstall`、`rollback`（按 `record_id` 或 `manifest_path` 回滚）。
- **备份与回滚**：写入前在 `~/orca-archives/skill-installs/<timestamp>-<name>/` 创建 `backup/` 与 `manifest.json`（记录 `OperationRecord`：`record_id`、`plan_id`、before/after、文件哈希、`before_index_entry`、日志、`rollback_available`）；写入采用同父临时目录 + 原子 rename，落盘与恢复后都校验 tree_hash；失败自动恢复旧状态并保留 `rolled_back` 或 `failed` 记录。`GET /api/ops/records` 只读列出归档记录，仅 `success + rollback_available` 记录可再次预览/回滚。
- **能力矩阵**：`GET /api/ops/capabilities` 明确 Skill 可写（install/update/uninstall/rollback，enable/disable 不支持）与 MCP/Plugin/Hook/CLI 只读预览。
- **安全边界**：复用 `skill_market` 的 realpath 白名单（公共池分类 / Bot skills / 项目 `.agents/skills`）、归档根限制与大小限制；`target`/`key` 必须一致且项目层使用完整项目根、不允许写到公共池顶层或 `ego-browser` 例外；归档 manifest 路径与备份目录做双重校验；日志/清单脱敏，不记录凭据值。旧 `/api/market/*` 的安装/更新/卸载计划、备份与原子写入能力保持不变。
- **页面**：资产页签提供受控安装表单（本地路径 / 本地 Git / Marketplace），Skill 详情提供更新/卸载预览与确认，操作记录区提供回滚预览/确认；所有写入口先展示 dry-run 预览，只有明确确认才调用 `/api/ops/execute`。无 token、静态快照或不支持的条目禁用写按钮。
- **只读核对**：`GET /api/ops/capabilities`、`GET /api/ops/meta`、`GET /api/ops/records` 只读；`--export` 仍不包含可写 token 或操作记录。

#### Skill 市场页签（浏览 / 安装 / 更新 / 卸载）

「市场」页签内置两个来源，只读浏览与写操作都在同一页面完成：

| 来源 | 接入方式 | 说明 |
| --- | --- | --- |
| `skills.sh` | 抓取 `https://www.skills.sh/`（`/hot`、`/trending`）HTML 内嵌的 Next.js RSC `initialSkills`（约 568 个可解析 GitHub 条目），内存 + `~/.agents/skill-market/cache/` 缓存 | `https://skills.sh/api/v1/*` 需要 Vercel OIDC token，本机不可用；官方 CLI `npx skills add <owner/repo>` 会往扁平目录/客户端软链写入，**不直接调用它**，改为解析来源 repo 后用本机治理路径下载安装 |
| `anthropics/skills` | GitHub API `repos/anthropics/skills` + `git/trees/<commit>?recursive=1`（ETag 磁盘缓存），`raw.githubusercontent.com` 取 `skills/<name>/SKILL.md` 与全部文件 | 当前 19 个 `skills/<name>`；记录 commit sha；无 token 时 60 次/小时限流，命中限流会返回明确错误并尽量使用旧缓存 |

- 浏览：列表显示名称、来源 repo、安装次数/星数、是否官方、是否已安装（与本机公共池/Bot/项目三层及市场索引比对）；支持搜索过滤（skills.sh 搜索在本地 568 条缓存内过滤，服务端也支持 `?q=`），点条目查看 SKILL.md 预览（优先读本机已装副本，否则按 commit sha 从来源抓取）。
- 安装：目标层级可选 **公共池分类**（`external/general/scenario/learned`）、**Bot 私有**（`~/.orca/bots/<bot>/skills/`）、**项目**（`~/.agents/skill-audit.json` 的 projects 或手填项目根）。前端先调 `/api/market/plan` 展示计划（写入路径、文件清单/大小/sha256、来源 URL/commit），用户点确认后才带 `plan_id` 执行；同名冲突默认拒绝，显式勾选覆盖才先备份旧版本。下载的每个文件都会校验 git blob sha 与 `SKILL.md` front matter `name` == 目录名。
- 更新：来源元数据集中记在 `~/.agents/skill-market/index.json`（不往 skill 目录塞 `.skill-source.json`，避免污染 skill 目录造成 Git/审计困惑）；按已记录 repo/commit/文件 blob sha 与上游对比，给出「有更新 / 已最新 / 来源未知 / 错误」，本地文件被改动会标出 `本地有改动`。更新先备份旧版本，再原子替换并校验；失败自动回滚。支持全部更新（先列计划再确认）。
- 卸载：先展示将删除的路径与文件清单，确认后先完整备份再 `shutil.rmtree`；只允许删除 `<pool>/{external,general,scenario,learned}/<name>`、`~/.orca/bots/<bot>/skills/<name>`、`<project>/.agents/skills/<name>` 这一层，用 realpath 校验且拒绝软链；不会自动改客户端投影，若仍有软链指向它由审计提示。
- 安全边界（实现位置：`scripts/skill_market.py` + `scripts/skill-browser.py` 的 `Handler`）：服务只监听 `127.0.0.1`；每个进程启动生成随机 token 注入页面，写端点强制 `X-SkillManage-Token` 头 + Host/Origin/Referer/Sec-Fetch-Site 同源检查，无 token 或跨源 403；所有写目标经 realpath 白名单校验（禁止 `..`、根目录、软链逃逸，删除目标深度必须精确）；出站 HTTP 只允许固定主机白名单（`www.skills.sh`、`api.github.com`、`raw.githubusercontent.com`、`github.com` 的 archive/release、`codeload.github.com` 等），不接受页面传入任意 URL；下载按 git tree 只取目录内相对路径、拒绝软链/非普通文件并校验 blob sha，防 zip-slip/路径穿越；写入先落同父目录临时目录再原子 rename，归档在 `~/orca-archives/skill-installs/<timestamp>-<name>/` 并写 `manifest.json`（来源、commit、文件 sha256、旧版本备份 `backup/`、日志、状态 success/failed/rolled_back）。
- 只读降级：`--export` 静态快照与无 token 页面禁用市场写按钮；未装 `npx` 不影响本工具（完全不依赖外部 CLI），页面显示的 `npx skills add ...` 仅作来源说明。

### 图形入口（skillManage.app，可选）

`scripts/skillManage/` 是 `skill-browser.py` 的 macOS 原生壳（Swift + WKWebView，无第三方依赖）：双击启动，自动挑一个空闲端口拉起脚本，把页面装进窗口；只读语义与命令行版完全一致。源码随本 skill 归档，`.app` 只是**可选构建产物**——不入库、不随包分发，要用就自己编一次：

```bash
# 从本 skill 目录执行
bash scripts/skillManage/build.sh            # swiftc 编译 + 组装 bundle + ad-hoc 签名（默认装到 /Applications，不可写则退 ~/Applications）
cp -R build/skillManage.app /Applications/   # 只要产物、不让它自动安装时用这条
open -a skillManage
```

### 版本号治理（skillManage）

- **单一版本源**：`VERSION`（semver，当前 `1.1.0`）与 `BUILD`（单调递增 App build，当前 `2`）在 `skills/skill-management/` 根目录。
- **共同读取**：`scripts/skill_version.py` 供 `skill-browser.py` 与 `skill_market.py` 读取；`scripts/skillManage/build.sh` 读取同一对文件并注入 `Info.plist`（`__SKILL_VERSION__` / `__SKILL_BUILD__` 占位符）。
- **服务端入口**：HTTP `Server` 头（`skill-browser/<VERSION>`）、`/api/version`、`/api/health` 返回同一版本与 build；原有 API 不变。
- **自动校验**：`bash scripts/verify-version.sh --git` 检查版本源、App Info.plist、HTTP header/端点、Git annotated tag 与远端一致性；单元测试见 `scripts/tests/test_version.py`。
- **每次发布**：同步递增 `VERSION`、`BUILD`，更新 `CHANGELOG.md`，在 main 最终 commit 打 annotated tag `v<semver>` 并推送，备份后同步运行库并用 `build.sh` 重建 App（详见 `CHANGELOG.md`）。

边界：**仅本机自用**，ad-hoc 签名、未 Apple 公证——换机器首次打开可能要在「系统设置 → 隐私与安全性」里放行一次；它按本机目录结构（`~/.agents/skills/<category>/<name>/scripts/`）定位脚本，不是通用安装包。App 只访问 `127.0.0.1`，额外能力仅有刷新视图与打开日志。

### 归档与运行库双向同步验收

本 skill 的归档版（`pascal-skills/skills/skill-management/`）是脱敏副本，运行库版带本机参数，两侧**不会**逐字节相同。做「归档 → 运行库」回流、「运行库 → 归档」合入，或判断「两侧是否等价」时，按 `references/archive-sync-verification.md` 执行：它把「看起来一样」变成可机器验证的等价证明（`git apply` 等价、判据句锚点、AST 结构指纹、文档示例实跑、零站点 token 扫描、mtime 取证），并给出回流方向的最小同步白名单与「既有失败」定级规则。本节 §5 的十项检查在同步时逐项复跑。

## 6. 真实案例：16 个运维 skill 从公共池下沉到项目（2026-12-07）

- **背景**：某运维分身专用的事故排查、批量、日志、DB、VM 能力共 16 个，原先放在公共池 `~/.agents/skills/`，会被所有扫公共池的 harness 读到，触发词与项目自带流程重叠。
- **归属判定**：换项目不再有用 → 项目级；落 `<workspace>/.agents/skills/`，不留在公共池。
- **第一次做错**：只把公共池的软链改指项目，真身仍留在公共池。公共池还是真身，项目只是入口；项目一移动就断，公共池也仍被扫到。当天改为 `mv` 实体迁移。
- **迁移收尾**：公共池真身与一级别名删除；Codex/Claude 的 16 个投影改指项目真身；Hermes 的 VM DBX MCP 脚本路径同步改指；项目 `.agents/skills/index.md` 登记清单与迁移说明。此后如为兼容再建跨根别名，必须登记例外；旧版脚本会把它标为 `ABSOLUTE`（该检查已随一级别名退役，见 §5）。
- **校验数字**：迁移当时公共池 `SKILL.md` 27→11、文件 1510→349、一级软链 23→7；16 个 skill 在 Codex/Claude 的投影 `realpath` 收敛；无悬空软链；索引链接可达；带凭据的 VM 工具 skill 自检 PASS。
- **运行态隔离**：事故排查 skill 的 `outputs/`、VM 工具 skill 的 `.vmrc` 等按项目 `.gitignore` 留在磁盘不入库。
- **现行规则来源**：公共池 `AGENTS.md` §5（迁移五类依赖与强制校验）、§6.2（企微投影）、§6.5（本例 16 个）；项目 `.agents/skills/index.md`（清单与迁移登记）。
- **教训**：迁移完成后再扫一遍一级别名是否绝对路径。跨根绝对软链能跑，但目标工作区一移动就断，也不符合公共池「一级别名必须相对路径」的约定。

本 skill 就是这次迁移的复盘产物；下一次迁移时按 §5 跑一遍，把新发现的坑回写到 §5/§7。（案例是 2026-12-07 的记录：当时公共池还有一级相对软链，2026-12-20 池模型改为分类目录即唯一入口。）

## 7. 常见错误

| 症状 | 原因 | 处理 |
| --- | --- | --- |
| 技能突然 `Ambiguous skill name` | 同名两份实体 | 保留一份真身，另一份 `mv` 走/删；不要只改软链 |
| 改了 skill 不生效 | 读到的是另一份实体 | 按根 `find` 同名 `SKILL.md`，确认唯一真身 |
| Codex/Claude 看不到 | 投影缺失或悬空 | 重建软链，`realpath` 两侧对比 |
| 项目一移动全断 | 投影用了绝对路径 | 重跑投影；能改相对就改相对 |
| 迁移后正文命令还指旧路径 | 只改了索引 | `grep -rn 'agents/skills/<skill>'` 全仓扫 |
| 凭据被提交 | 没先看 gitignore | `git check-ignore -v`；已入库则停下问 owner |
| 索引链接 404 | 迁移后没改相对链接 | 跑 §5 第 6 项 |

## 8. 边界

- 不删除任何 skill；删除要 owner 明确同意，先备份，再改索引（市场页签的卸载是逐次确认 + 自动备份的特例）。
- 不擅自改其他 bot 的私有 skill 目录；跨 bot 转交要 owner 决定。
- 不替 owner 决定命名、合并、下线；本 skill 只给判据和影响。
- 不在别人的工作区里做迁移；只改被授权的那一个仓库/目录。
- 发现凭据已进 git 历史，停下报告，不要自行改写历史。
