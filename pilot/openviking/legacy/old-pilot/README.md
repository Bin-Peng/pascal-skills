# OpenViking 项目级试点接入（默认关闭）

本目录是 pascal-skills 工作树里的**独立试点层**：验证“项目级、可开关、只放合成样本”的 OpenViking 记忆接入，供后续调度决定是否提升为正式 skill 或接入全局 harness。它不属于 `skills/` 归档契约，也不改变仓库既有的“只收 skill 文本”规则；验证结束后可整体删除或迁移。

## 边界（必须保持）

- **默认关闭**：`OV_PILOT_ENABLED` 未设为 `1` 时，客户端不发任何网络请求；`preflight`/`live` 直接退出码 3。
- **只处理合成样本**：`fixtures/` 全部带 `SYNTHETIC-ONLY` 标记，客户端拒绝 fixtures 目录之外的路径和缺标记的文件；不导入仓库、历史、凭据。
- **独立接入**：只通过环境参数连环回地址，不读写 `~/.openviking`、不改全局 harness、不配置 Bot 分组或 ACL 共享。
- **项目级命名空间**：所有数据落在 `viking://resources/ov-pilot-pascal-skills/<run-id>/`；每次验收一个 run，结束清理，不动其他命名空间。

## 依据与前置

- 本工作树和主仓库都**没有 `AGENTS.md`**，也没有 `.codegraph` 目录；因此没有可用的 CodeGraph，未执行代码图检索。
- 读了仓库 `README.md`、公共池 `~/.agents/skills/AGENTS.md`（归属/分类/单一真身规则）和 `general/skill-management/SKILL.md`（归档层与项目层的分界）。
- 参考了同机既有 OpenViking 接入文档中的工具语义与 `viking://` 路径约定，但没有复制任何项目内容、凭据或历史。

## 入口

| 文件 | 作用 |
| --- | --- |
| `ov_pilot.py` | 最小可复用客户端：健康检查、`find` 检索、`read` 回源、temp upload + add_resource、正常异步写入/重建索引、删除、清理；全部 stdlib，带硬超时与 `disabled/degraded` 语义。 |
| `acceptance.py` | 合成验收驱动：干净基线、入库、新会话检索、回源、重复写入、更正（正文 + 检索 + 概览）、遗忘、故障退化、清理，输出 JSON/Markdown 报告。 |
| `fixtures/` | 4 个虚构样本（事实 v1、事实 v2 更正版、运维手册、无关干扰文）。 |
| `tests/` | 离线测试：本地 HTTP stub 测客户端；内存 fake 跑完整验收驱动。无需服务。 |
| `run.sh` | 复跑入口。 |
| `pi/` | 隔离 Pi 主动召回试点：只读 MCP、项目规则、真实模型回合、证据与断言；默认关闭。见 [`pi/README.md`](pi/README.md)。 |

## 环境参数

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `OV_PILOT_ENABLED` | 关闭 | 设为 `1` 才允许任何网络调用。 |
| `OV_PILOT_BASE_URL` | `http://127.0.0.1:19345` | 环回服务地址；端口以实际部署为准。 |
| `OV_PILOT_API_KEY` | 空 | 可选；只放环境变量，不写文件、不落日志。API key 模式下由 `run.sh` 自动读取下面的文件；显式设置时优先。 |
| `OV_PILOT_API_KEY_FILE` | 空（`run.sh` 默认 `~/.openviking-bot-memory/backend-api-key`） | 0600 key 文件路径；用于 `auth_mode=api_key` 的数据 API。 |
| `OV_PILOT_NAMESPACE` | `ov-pilot-pascal-skills` | `viking://resources/` 下的项目级命名空间。 |
| `OV_PILOT_TIMEOUT` | `5` | 单请求超时秒数；健康探测最多 3 秒。 |

本轮实测服务：`OpenViking 0.5.8`，`auth_mode=api_key`；`/health` 200、`/ready` 的 `agfs/vectordb/api_key_manager/embedding/ollama` 全 ok。数据 API 无凭据 401；`run.sh` 默认用 `~/.openviking-bot-memory/backend-api-key`（0600）读取适配器用户 key，也可以用 `OV_PILOT_API_KEY` 显式覆盖。VLM/摘要走本机 Magpie 的 `ais-deepseek/deepseek-v4.1-flash`，embedding 走 `127.0.0.1:19346` 的 `qwen3-embedding:0.6b`。

## 服务生命周期（本轮）

| 时点（UTC） | 事件 |
| --- | --- |
| 2026-12-13T17:51Z | 入口检查：19345 无监听，`/health` 连接拒绝；按旧试点 README 恢复（旧路径，已迁移）。 |
| 2026-12-13T17:52:07Z | 旧试点 `start.sh` 启动独立 Ollama（pid 58418）与 OpenViking（pid 58435）；`/health` 200。 |
| 2026-12-13T17:52:19Z | `/ready` 全 ok；`openviking-server doctor` 全 PASS（Config/Python/Native/AGFS/Auth/Embedding/VLM/Ollama）。 |
| 2026-12-13T17:56:35Z | 最终验收生成，11 项全 PASS。 |
| 2026-12-13T17:57:10Z | 复检 `/health`、`/ready` 仍 ok。 |
| 2026-12-13T18:04Z | 复检发现 17:58Z 后进程已退出，19345/19346 无监听；再次执行 `start.sh`。 |
| 2026-12-13T18:04:41Z | 重启独立 Ollama（pid 62215）与 OpenViking（pid 62235）；`/health` 200，`/ready` 全 ok。 |
| 2026-12-13T18:12:03Z | Pi 主动召回 5 个用例（enabled/no-rule/unrelated/disabled/unreachable）全部通过。 |
| 2026-12-13T18:12:47Z | 为不可达对照执行 `stop.sh` 停掉 19345/19346，Pi 回合在无工具下拒绝猜测；随后 `start.sh` 恢复。 |
| 2026-12-13T18:13Z | 恢复后复检 `/health` 200；新 pid 63810（OpenViking）/63790（Ollama）。 |

服务**当前保持运行**，并由用户级 launchd 常驻（`local.openviking.pilot.ollama` / `local.openviking.pilot.server`）。数据在 `$HOME/src/openviking-pilot/data`；launchd 运行镜像在 `~/Library/Application Support/OpenVikingPilot`（配置、ROOT key、venv、wrapper、日志）。2026-12-14 起后端切到 `auth_mode=api_key`：ROOT key 在运行镜像的 `config/root-api-key`（0600），`ov.conf` 只写 `${OPENVIKING_ROOT_API_KEY}` 占位；launchd wrapper 启动前读取。无凭据数据 API 返回 401。

## 数据目录与运行镜像

- 数据目录：`$HOME/src/openviking-pilot/data`（OpenViking workspace；迁移后保留，不复制到 Application Support）。
- 运行镜像：`$OPENVIKING_RUNTIME_HOME`（默认示例 `~/Library/Application Support/OpenVikingPilot`；launchd 可读；放 `config/ov.conf`、`config/root-api-key`、`launchd/openviking-run.sh`、`venv` 和日志）。macOS launchd 不能直接读取用户 Documents 目录，所以服务进程、配置和 key 从运行镜像读取；`ov.conf` 的 workspace 仍指向 Documents 数据目录。
- 适配器运行时：`~/.openviking-bot-memory`；稳定代码副本在 `app/memory_adapter.py`，能力令牌与后端用户 key 均为 0600，不进入仓库/命令行/报告。
- 旧 `~/openviking-pilot` 现在只剩空的 `data/vectordb/context/index` 遗留目录；按要求未删除、未使用。

## 复跑

```bash
cd pilot/openviking

# 1) 离线测试：不需要服务，验证默认关闭、超时退化、合成样本守卫、完整验收驱动
./run.sh offline

# 2) 只探测服务，不入库
OV_PILOT_ENABLED=1 ./run.sh preflight

# 3) 真实合成验收（默认清理 run 作用域；加 --keep 保留现场）
OV_PILOT_ENABLED=1 ./run.sh live --deadline 420

# 4) 手工查询一个作用域（新进程，无会话上下文）
OV_PILOT_ENABLED=1 ./run.sh query "Nimbus relay window duration" \
  --target viking://resources/ov-pilot-pascal-skills/<run-id>

# 5) 隔离 Pi 主动召回全矩阵（真实模型回合；默认关闭，需显式开关）
OV_PILOT_ENABLED=1 ./run.sh pi

# 6) 只清理本试点命名空间下的 run 目录
OV_PILOT_ENABLED=1 ./run.sh cleanup --all
```

退出码：`0` 全通过；`1` 有 FAIL；`2` 有 DEGRADED/SKIP 或服务不可用；`3` 试点开关未打开。

## 验收场景与判定

| 场景 | 判定 | 本次实测 |
| --- | --- | --- |
| `preflight` | 健康、就绪、身份可读 | PASS，0.5.8 / api_key（2026-12-14 复跑） |
| `baseline` | run 作用域起于空 | PASS |
| `ingest` | 默认 2 个样本（`--with-runbook` 加第 3 个）经 temp upload + `add_resource`，异步 task 完成，无队列错误 | PASS，24.3s |
| `retrieval` | **新进程**（无会话/无本地缓存）用 `/search/find` 命中项目事实 | PASS，score 0.84，fresh process 0.2s |
| `provenance` | 命中 URI 回读内容与 fixture 规范化后完全一致 | PASS，sha256 相同 |
| `duplicate_write` | 同一样本二次入库后仍只有 1 个 canonical 文件、1 个 canonical 命中 URI | PASS，2.2s |
| `correction` | 正常异步写 v2 后，正文回读为新值，并能检索到 v2-only 事实 | PASS，12.2s（含 content_write task） |
| `correction_semantics` | 资源根 `.overview.md` 刷新为新值，且所有 sidecar 不再含旧值 | PASS，`.overview.md` 含 `23 minutes`，无 `41 minutes` |
| `forget` | 删除资源根后 canonical 文件不可读、检索无残留命中、父作用域完好 | PASS |
| `degradation` | 开关关闭时零请求；服务不可达时快速、有界失败 | PASS |
| `cleanup` | run 作用域删除 | PASS |

离线测试 7 项全部通过（`python3 -m unittest discover -s tests`）。

**最终报告**：`artifacts/acceptance-20261214-005635-20261214-005556-efbce5.json` / `.md`（2026-12-13T17:56:35Z）。结果 **11/11 PASS**，总耗时 39.1s。更正证据：`stored_matches_v2=true`、`v2_only_fact_retrieved=true`、`stale_sidecars=[]`；`.overview.md` 的 `has_v2=true`、`has_v1=false`；原查询命中 canonical 文件 score 0.840，v2-only 查询命中 score 0.766。

## 本次运行发现

1. **`add_resource` 的目标要落到文件资源根。** 传目录 URI（`.../<run-id>`）只会生成目录级 L0/L1，文件本身不会被检索命中；传 `.../<run-id>/<filename>` 才会形成“资源根目录 + 文件”的结构，文件 L2 可检索。验收脚本已按后者实现。
2. **搜索标签是严格 `k=v`。** 直接传 `synthetic` 会被静默丢弃（日志 `invalid search tags discarded`）；必须写 `pilot=synthetic`、`run=<id>`。
3. **更正用正常异步写，不要 `wait=true`，也不要用 `defer_processing=true` 代替。** `content/write`（`wait=false`、`defer_processing=false`）会立刻返回 `task_id`，后台 task 完成后既刷新文件语义，也 `enqueue_directory_refresh` 刷新资源根摘要；实测 12s 级。`wait=true` 在 VLM 不可用时曾阻塞 60 秒以上并拖死服务；`defer_processing=true` + `vectors_only` 只更新正文/向量，不重写 `.overview.md`，所以旧版本才会把 `correction_semantics` 记为 DEGRADED。
4. **`.overview.md` 是资源根摘要，`.abstract.md` 是目录级概述。** 更正后要扫两者：前者应出现新值，两者都不应再出现旧值；`abstract` 可能本来就不含具体事实，不能用“必须出现新值”去要求它。
5. **`fs/tree` 默认隐藏点文件。** 扫 sidecar 必须带 `show_all_hidden=true`，否则会得到“没有 sidecar”的假阴性。
6. **服务重启/不可用会被正常降级。** 预检失败时全部 live 场景 SKIP，`degradation` 仍 PASS，不会抛栈或挂住；正常异步写在语义 worker 失败时会回退为 `defer_processing=true` + `vectors_only`，正文仍可更正，但 `correction_semantics` 会明确记为 DEGRADED。
7. **验收驱动里的“新会话”是脚本显式检索**：用无会话的 `/search/find` + 全新子进程模拟，不依赖 session 状态；它不等同于 Pi 新会话的自动召回。Pi 侧另做了隔离试点，见下节与 [`pi/README.md`](pi/README.md)。

## Pi 新会话主动召回状态

**试点路径已接入并用真实 Pi 模型回合验证；默认 Pi 配置仍未改动。**

- 隔离入口在 `pi/`：私有 agent dir（只含 minimal `models.json`/`settings.json`/`mcp.json`）、临时 cwd、项目 `AGENTS.md` 规则；默认不带 `--case` 即退出 3，不跑模型、不连服务。
- MCP 只暴露 7 个只读工具（`find/search/read/list/tree/grep/glob`），`write/edit/remember/forget/add_resource` 等在 `toolExposure` 中为 `hidden`；runner 的 `--tools` 白名单同时只列这 7 个。
- 真实 `group/coding` 回合（2026-12-13T18:12Z）：相关问题上，模型在最终回答前调用 `mcp__openviking__find` → `mcp__openviking__read`，答案使用更正后的 **23 minutes**，并引用 canonical URI；无关问题 0 次调用，禁用基线 0 次调用且拒绝编造，实际停机后 4.82s 内回答“无法验证”。
- **不是 harness 自动注入**：首个工具调用前的 JSONL 前缀没有事实值；去掉项目规则（`no-rule`）后模型仍会自行调用 `search/find/read`，说明是 harness 暴露工具 + 模型主动调用，项目规则用于稳定约束“先检索、再引用”。
- **自动捕获未验证/未观察到**：只读回合前后 OpenViking 任务列表无新增、`total_memories` 不变（12），没有 `session_commit`/`remember`。
- **默认 Pi 仍是关闭的**：`~/.pi/agent/mcp.json` 只有 `magpie-settings`、`exa`；本项目没有 `.pi/mcp.json`，`~/.pi/agent/skills/` 为空。要改变真实默认新会话，需另行显式配置并评审，而不是本次试点自动生效。

## 逐 Bot 接入状态（迁移后当前 5 个 Orca Bot）

**已接入并验收；只做主动召回与经确认的显式写入，未做分组共享/自动摄入。本轮最初为 6 个，用户随后要求删除一个 Pi Bot，当前运行配置为 5。**

- 入口与设计见 [`bots/README.md`](bots/README.md)：每个 Bot 通过 Orca 的逐 Bot 工具注册拿到独立的 `bot-memory` MCP（4 个工具），适配器按能力令牌强制到 `viking://resources/orca-bot-memory/<bot-id>/`，不把后端 MCP 的 28 个工具注册给 Bot。适配器自身是用户级 launchd（`local.openviking.bot-memory`），从稳定路径运行。
- 当前 5/5 Bot 用真实新会话验证：本 Bot 合成事实可召回并引用 URI，另一个 Bot 的合成码字回答“不在我的记忆里”；直连适配器的当前矩阵（5 Bot × 4 对端 = 20 组）全部 `scope_denied`。删除前也完成了 6 Bot/30 组验收。
- 主动召回在 Pi 和 Hermes 各一个 Bot 的无工具提示新会话里都触发了 `memory_find` → `memory_read`；使用规则写在 `SOUL.md`（`AGENTS.md` 会被 Orca 重写），隔离仍由适配器执行，规则不承担隔离。
- 写入使用 `processing_mode=vectors_only`：验收的 15 个 `content_write` 任务全部 `semantic_status=skipped`、`Semantic.processed=0`，没有把记忆正文送到 VLM/摘要端点；没有 `session_commit`/`remember` 任务。认证后另做了一次显式写入，仍为 `vectors_only` 并可检索/回读。
- 既有 `pilot-synthetic` 与 `ov-pilot-pascal-skills` 资源保留；没有导入聊天记录，没有开启原始回合自动摄入。
- 后端认证：无凭据/错误凭据 401，适配器用户 key 200，ROOT key 仅用于 admin；ROOT 在 api_key 模式下不能访问 tenant data API。适配器使用既有 `default` 账号下的用户 key，避免换账号看到空 resources。
- 常驻验收：适配器 `kill -9` 后 0.59s 自动恢复；OpenViking launchd 重启 5.75s 后 `/ready` 全 ok 且仍是 api_key。
- 会话证据：`bots/session_probe.py` 为当前 Bot 新建会话并生成 `current-sessions.json`，`verify.py` 不再依赖旧 mailbox 历史。
- 同 macOS 用户边界：0600 key 文件对同用户进程可读（实测 true）；后端认证保护网络客户端，不是同用户进程隔离。详见 `bots/README.md`。
- 验收证据：`bots/artifacts/verification-20261214T041502Z.json` / `.md`（gitignore，本机）。回滚、备份与残余风险见 `bots/README.md`。

## 报告与清理

- 每次运行写 `artifacts/acceptance-<时间>-<run-id>.json` 和 `.md`（已 gitignore），含逐项证据、任务队列状态、URI、分数、耗时。
- 默认运行结束删除当次 run 作用域；`--keep` 保留。`cleanup --all` 只删 `viking://resources/ov-pilot-pascal-skills/` 下的子目录，不碰其他命名空间。
- 本次手工探针命名空间与历史探针已清理；`pilot-synthetic` 属于并行部署方，未触碰。

## 后续（不在本次范围）

- 若要把“Pi 新会话主动召回”推到默认用户配置：先显式加 `openviking` MCP server、补检索时机规则，再用真实新会话复跑 `pi/` 的对照；仍需只喂合成样本。
- 若试点保留：按 `skill-management` 的判据决定它是项目 `.agents/skills/` 还是公共池 `general/`；不要把本目录直接复制成第二份真源。
- 分组共享/ACL 仍未启用；如要扩大，另行评审数据边界、身份与脱敏。
