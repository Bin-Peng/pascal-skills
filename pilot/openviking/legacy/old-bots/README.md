# 逐 Bot OpenViking 记忆接入（API key + 强制作用域 + 常驻）

本目录把 `pilot/openviking/` 的隔离试点推进到本机 Orca Bot（本轮最初 6 个；用户随后要求删除一个 Pi Bot，当前运行副本 5 个）：每个 Bot 通过 Orca 支持的逐 Bot 工具注册（`orca bot tools add`）拿到一个只属于自己的记忆 MCP，而不是共享 OpenViking 的原始 MCP。后端已从 `auth_mode=dev` 切到官方 API key 认证；适配器作为常驻 LaunchAgent 运行。

## 结论

- **5/5 已接入（迁移前曾为 6/6）**：每个 Bot 新注册一个名为 `bot-memory` 的 MCP，只有 4 个工具：`memory_find`、`memory_read`、`memory_propose`、`memory_commit`。
- **后端认证已启用**：OpenViking `auth_mode=api_key`，无凭据/错误凭据访问数据 API 返回 HTTP 401；ROOT key 只用于 admin，适配器用 `default` 账号下的 `bot-memory` 用户 key 访问数据。ROOT key 在 api_key 模式下被官方禁止访问 tenant data API。
- **允许与拒绝都已用真实新会话验证**：当前 5 个 Bot 各自在全新聊天里答出本 Bot 的合成事实，并对另一个 Bot 的合成码字回答“不在我的记忆里”；直接对适配器做当前矩阵的 20 组跨 Bot 读取，全部 `scope_denied`（删除前的 6 Bot/30 组矩阵也已通过）。
- **主动召回可用**：Pi 与 Hermes 各取一个 Bot，在问题完全没有提“记忆/工具”的新会话里，仍先调用 `memory_find` → `memory_read` 再回答。
- **不是自动摄入**：适配器没有调用 `remember`、`session_commit` 或 `add_resource`；写入只来自用户确认后的 `memory_propose` → `memory_commit(confirmed=true)`。
- **不把原始全权限 MCP 给 Bot**：`19345/mcp` 的 28 个工具没有注册给任何 Bot；每个 Bot 的工具配置里只有 `bot-memory`（个别 Bot 另有既有的其他工具，与本接入无关）。
- **外部摘要端点**：所有记忆写入使用 `processing_mode=vectors_only`，OpenViking 任务记录为 `semantic_status=skipped`、`Semantic.processed=0`；验收的 15/15 个写入均如此。没有把记忆正文送去做 VLM/摘要。
- **既有记忆保留**：`viking://resources/pilot-synthetic` 与 `viking://resources/ov-pilot-pascal-skills` 仍可读；本接入只写 `viking://resources/orca-bot-memory/<bot-id>/`。
- **常驻**：OpenViking 服务与 memory 适配器都由用户级 launchd 管理；适配器从稳定路径 `~/.openviking-bot-memory/app/memory_adapter.py` 运行，`kill -9` 后自动恢复。
- **未做**：Bot 分组共享、ACL 共享、聊天记录导入、原始回合自动摄入。都保持后置。

## 本机 Bot 与运行时（验收时）

当前 5 个：

| Bot | 运行时 | 原工具 | 接入后 |
| --- | --- | --- | --- |
| Bot 1 | Pi 1.9.1（Orca `agent=pi`） | 无 | `bot-memory` |
| Bot 2 | Pi 1.9.1 | 无 | `bot-memory` |
| Bot 3 | Pi 1.9.1 | 无 | `bot-memory` |
| Bot 4 | Hermes 1.0.0（Orca `agent=hermes`） | 既有其他工具 | 原工具 + `bot-memory` |
| Bot 5 | Hermes 1.0.0 | 无 | `bot-memory` |

任务开始时另有 Bot 6（Pi），已通过 6/6 验收；用户随后要求直接删除该 Bot，已用 Orca 内部 `bots.delete({deleteFolder:true})` 删除其 Bot 记录和目录。适配器配置/令牌已收敛为 5，OpenViking 中该 Bot 的旧合成作用域数据未删除。

Orca 1.4.305。实际 Bot 名称、UUID、聊天数与逐 Bot 映射只留在本机运行时与 `bots/artifacts/` 证据里，公开文档不记录。Bot 目录 `~/.orca/bots/<folder>/`，逐 Bot 工具文件 `<bot>/.orca/bot-tools.json`（mode 0600）。不是每个目录都是 Bot：以 `bot.json` 为准。

## 架构

```text
Orca Bot chat
  └─ Orca per-bot MCP (bot-memory, Streamable HTTP)
       └─ http://127.0.0.1:19347/mcp/<capability-token>
            └─ memory_adapter.py  (LaunchAgent local.openviking.bot-memory)
                 ├─ token → exactly one bot id + one scope (server-side map)
                 ├─ forced target_uri = viking://resources/orca-bot-memory/<bot-id>
                 └─ OpenViking REST 127.0.0.1:19345
                      └─ X-API-Key from ~/.openviking-bot-memory/backend-api-key
```

### 目录布局（迁移后）

| 用途 | 路径 |
| --- | --- |
| OpenViking 数据 | `$HOME/src/openviking-pilot/data` |
| launchd 运行镜像 | `$OPENVIKING_RUNTIME_HOME`（默认示例 `~/Library/Application Support/OpenVikingPilot`；config/root-api-key/venv/launchd wrapper/logs） |
| 源与测试入口 | `$HOME/src/openviking-pilot`（code、testdata、install 脚本；不要把 launchd 指到这里） |
| 适配器运行时 | `~/.openviking-bot-memory`（config、tokens、backend key、stable app） |
| 旧试点根 | `~/openviking-pilot`（迁移后只剩空 `data/vectordb/context/index`；未删除、未使用） |

macOS 的 launchd 不能直接读取用户 Documents 目录，所以服务配置、root key、venv 和 launchd wrapper 放在 Application Support；数据仍留在 Documents，服务通过绝对路径访问。不要把数据复制进 Application Support。

### 后端认证

- `~/Library/Application Support/OpenVikingPilot/config/ov.conf` 中：
  - `server.auth_mode = "api_key"`
  - `server.root_api_key = "${OPENVIKING_ROOT_API_KEY}"`（不是明文）
- `~/Library/Application Support/OpenVikingPilot/config/root-api-key`（mode 0600）保存 ROOT key；launchd wrapper 与 `start.sh` 在启动前读取并导出环境变量，不把 key 写进 plist 或命令行。
- ROOT key 只能用于 `/api/v1/admin/*`、`/api/v1/tasks` 等管理接口；OpenViking 明确拒绝 ROOT 访问 tenant data API。
- 适配器使用 `default` 账号下 `bot-memory` 用户的 API key（`~/.openviking-bot-memory/backend-api-key`，mode 0600）。选 `default` 是因为既有数据在 `data/viking/default/resources`；换新账号会看到空的 resources。
- `setup_api_key.py` 用 ROOT key 创建/轮换该用户 key，写 0600 文件，并测试既有资源可读；不打印 key。

### 启用/复现 API key（当前已启用）

1. 生成 ROOT key 到 `~/Library/Application Support/OpenVikingPilot/config/root-api-key`，mode 0600（不打印值）。
2. `config/ov.conf` 写 `server.auth_mode="api_key"` 与 `server.root_api_key="${OPENVIKING_ROOT_API_KEY}"`。
3. `launchd/openviking-run.sh` 与 `start.sh` 启动前检查 key 文件 mode 0600/0400 并导出 `OPENVIKING_ROOT_API_KEY`；plist 不含 key。
4. `launchctl kickstart -k gui/$(id -u)/local.openviking.pilot.server`，确认 `/ready` 的 `api_key_manager=ok`、无凭据数据 API 401。
5. `"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/setup_api_key.py` 创建/轮换 `default/bot-memory` 用户 key，写 `~/.openviking-bot-memory/backend-api-key`，并自动重启适配器 LaunchAgent。
6. 不要用 ROOT key 做数据 API：OpenViking 在 api_key 模式下会以 403 拒绝 ROOT 访问 tenant data API。

### 作用域与工具

- **作用域不是客户端参数**：四个工具都不接受 scope/user/peer/target。`memory_find` 的 `target_uri` 由适配器填入；`memory_read` 只接受本作用域前缀内的 URI；跨作用域、`..`、编码绕过、反斜杠都返回 `scope_denied`。
- **能力令牌**：每个 Bot 一个 32 字节随机令牌，放在注册 URL 的路径里。适配器只存 SHA-256，`tokens.json` 存原值（mode 0600）。未知/旧令牌返回 401；`provision.py rotate` 会轮换并实测旧地址 401、新地址 200。
- **不依赖提示词/peer 名/过滤结果**：隔离在适配器进程内按令牌完成；`SOUL.md` 只负责告诉 Bot 何时调用工具，不承担隔离。
- **不暴露原始 MCP**：Bot 的 `bot-tools.json` 里没有 `19345/mcp`；适配器自身调用 OpenViking REST，不把后端工具暴露给 Bot。

## 文件

| 文件 | 作用 |
| --- | --- |
| `memory_adapter.py` | MCP 适配器：令牌鉴权、强制作用域、4 个工具、两步确认写入、`vectors_only`、后端 API key。 |
| `provision.py` | 逐 Bot 生成令牌、备份旧 `bot-tools.json`、调用 `orca bot tools add/rm`、轮换、回滚。 |
| `agent_rules.py` | 在 `SOUL.md` 追加/移除“何时用记忆工具”的使用规则；Orca 会重写 `AGENTS.md`，所以规则不写那里。 |
| `setup_api_key.py` | 用 ROOT key 创建/轮换适配器的 `default/bot-memory` 用户 key，写 0600 文件并验证。 |
| `run.sh` / `stop.sh` / `status.sh` | 适配器手动启停与健康检查；launchd 在场时会提示改用 launchctl。 |
| `install-adapter-launchd.sh` / `uninstall-adapter-launchd.sh` | 把适配器安装到稳定路径并由用户 launchd 常驻，或卸载。 |
| `rollback-auth.sh` | 从指定或最新 `backups/<stamp>-auth` 恢复运行配置/脚本/plist，并禁用 key 文件；默认 dry-run。 |
| `seed.py` | 给每个 Bot 的独立作用域种入合成事实和码字，生成本地验收矩阵；按 bot_id 保留旧标题/值，不依赖固定顺序。 |
| `session_probe.py` | 创建当前 Bot 新会话，等待回答并写 `current-sessions.json`；不读取历史 mailbox 作为通过依据。 |
| `verify.py` | 直连适配器 + 真实 Orca 会话 + 后端认证/launchd/任务状态的合成验收，输出脱敏 JSON/Markdown。 |
| `config.example.json` | 配置形状示例，只含占位符。 |
| `tests/` | 离线单元测试（16 项，不需要 OpenViking/Orca）。 |

运行时数据（不在仓库）：

```text
~/.openviking-bot-memory/
├── config.json          # 令牌哈希 + bot/scope 映射 + api_key_file 路径，mode 0600
├── tokens.json          # 原始能力令牌，mode 0600
├── backend-api-key      # 适配器后端 API key，mode 0600
├── app/memory_adapter.py# launchd 运行的稳定副本
├── manifest-*.json      # 每次注册/备份记录
├── rotations.json       # 轮换记录（只有哈希与 HTTP 状态）
├── backups/             # bot-tools.json / SOUL.md / 认证前配置 / key 轮换
├── logs/                # 适配器与 launchd 日志
└── run/adapter.pid      # 仅手动 nohup 模式使用
```

## 复跑

```bash
cd pilot/openviking

# 0) 离线测试（不需要服务）
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" -m unittest discover -s bots/tests -v

# 1) 计划（不写任何东西）
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/provision.py plan

# 2) 首次/增量注册：写 config/tokens + 备份 + orca bot tools add
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/provision.py apply

# 3) 适配器常驻（推荐）
./bots/install-adapter-launchd.sh
./bots/status.sh

#    手动模式（不装 launchd 时）
# ./bots/run.sh
# ./bots/stop.sh

# 4) 使用规则（SOUL.md，带备份）
python3 bots/agent_rules.py plan
python3 bots/agent_rules.py apply
python3 bots/agent_rules.py rollback

# 5) 后端 key（服务已是 api_key 模式时）
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/setup_api_key.py --check
# 轮换 key 后适配器会被 launchd 自动重启：
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/setup_api_key.py

# 6) 合成验收（会连 OpenViking + 创建当前 Orca 会话；输出到 bots/artifacts/）
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/seed.py
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/session_probe.py --from-handle '<orca-session-id>'
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/verify.py

# 7) 轮换单个 Bot 的能力令牌，并验证旧地址失效
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/provision.py rotate --bot '<bot-name-or-id>'
```

## 验收证据（迁移后）

- `pilot/openviking/bots/artifacts/verification-20261213T193127Z.json`
- `pilot/openviking/bots/artifacts/verification-20261213T193127Z.md`
- `pilot/openviking/bots/artifacts/adapter-launchd-recovery.json`
- `pilot/openviking/bots/artifacts/service-restart.json`
- `pilot/openviking/bots/artifacts/post-auth-write.json`

要点（26 项检查全部 PASS）：

| 检查 | 结果 |
| --- | --- |
| 适配器 6 个 principal，4 个工具 | PASS |
| 每个 Bot 找到并读回自己的合成事实 | PASS |
| 当前 5 Bot 的 20 组跨 Bot 读取 | 全部 `scope_denied` |
| 跨 Bot `memory_find` 返回的 URI 全部落在本 Bot 作用域，且不含对方码字 | PASS |
| 用 B 的令牌提交 A 的 proposal | `proposal_error`，未写入 |
| 无效能力令牌 | HTTP 401 |
| 15 个记忆写入 | 15 个 `semantic_status=skipped`，`Semantic.processed=0` |
| `session_commit` 任务 | 0 |
| 既有资源 `pilot-synthetic` / `ov-pilot-pascal-skills` | 保留，HTTP 200 |
| 每个 Bot 只注册 `bot-memory` | PASS |
| 当前 5 个真实新会话：本 Bot 事实 + 跨 Bot 否认 | 5/5 PASS |
| 无工具提示的主动召回（Pi / Hermes 各一个） | 2/2 PASS |
| 当前会话证据新鲜，不依赖历史 mailbox | PASS |
| 旧能力令牌 URL | 401（新地址 200） |
| 后端无凭据 / 错误凭据 | 401 / 401 |
| 适配器后端 key | 200；ROOT admin 200 |
| OpenViking `/ready` | agfs/vectordb/api_key_manager/embedding/ollama 全 ok |
| 适配器 launchd 退出自恢复 | pid 变化，0.59s 恢复 |
| OpenViking launchd 重启 | pid 变化，5.75s 恢复，api_key 保持 |
| 认证后显式写入 | written，semantic skipped，可检索并回读新值 |
| key 文件 mode / 仓库中凭据 | 0600 / 0 |

当前 5 个真实新会话（以及删除前 6 个会话）的会话 ID、工具调用与回答摘要在本机脱敏 evidence JSON 里；公开文档不复述 Bot 名与会话 ID。`session_probe.py` 直接创建当前会话并写 `current-sessions.json`，不再从历史 mailbox 取证据。

## 回滚（保留旧配置）

所有改动都有备份。顺序按需要选择：

### 回滚后端认证（本次新增）

```bash
cd pilot/openviking

# 先看将恢复哪些文件，不改动
./bots/rollback-auth.sh

# 执行：从最新 *-auth 备份恢复 ov.conf、wrapper、启动脚本、launchd plist 与适配器配置；
# 重启服务/适配器；把 root/backend key 移到该备份的 disabled-keys 子目录
./bots/rollback-auth.sh --apply

# 回滚到某个更早的 auth 配置（例如 pre-auth dev）：
./bots/rollback-auth.sh --apply --backup '<backup-dir>'
```

当前备份：`~/.openviking-bot-memory/backups/20261214T041238Z-auth/`，内容包含 `ov.conf`（只有 key 占位）、`openviking-run.sh`、`start.sh`、`status.sh`、两个 pilot plist 和适配器 `config.json`（只有 principal 哈希，不含令牌）。更早的 pre-auth 备份仍保留，但其中的旧路径只作历史回滚参考。回滚不删除 OpenViking 数据或账号。

### 回滚逐 Bot 接入（原有）

```bash
cd pilot/openviking
python3 bots/agent_rules.py rollback          # 移除 SOUL 使用规则，保留备份
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" bots/provision.py rollback  # 移除 bot-memory 并恢复旧 bot-tools.json
./bots/uninstall-adapter-launchd.sh           # 移除适配器 LaunchAgent
./bots/stop.sh                                # 若仍在手动模式
```

`provision.py rollback` 的行为：

- 对每个 Bot 执行 `orca bot tools rm bot-memory --bot <name>`；
- 若改动前存在 `.orca/bot-tools.json` 且当前文件只剩/等于旧内容，恢复备份；
- 若当前文件已有别的后加工具，不覆盖，保留备份路径供人工合并；
- 若改动前没有文件且当前文件为空，删除空文件；
- 写 `~/.openviking-bot-memory/rollback-<时间>.json`。

`agent_rules.py rollback` 只删除带 `<!-- ov-bot-memory:begin/end -->` 的块，不动 SOUL 其他内容；备份在 `~/.openviking-bot-memory/backups/*-soul/`。

## 本地信任边界（实测）

- **已实现**：后端 API key 阻止无凭据/错误凭据的网络调用；ROOT key 与适配器用户 key 分离；所有 key 文件 mode 0600；key 不在命令行、plist、报告或 Git 中；`verify.py` 扫描仓库，凭据文件数 0。
- **限制**：服务、适配器、Bot 都运行在同一个 macOS 用户下。任何同用户进程（包括有 shell 的 Bot）都能读取 0600 的 `root-api-key` 与 `backend-api-key`，也能读取彼此的 `tokens.json`、`bot-tools.json`。API key 只保护“没有凭据的网络客户端”，不是同用户进程隔离。
- **实测**：`verify.py` 记录 `same_user_can_read_adapter_key=true`、`same_user_can_read_root_key=true`；这是有意测量的边界，不是漏洞报告遗漏。
- **要变成硬隔离**：需要把适配器放到不同 OS 用户/沙箱，或用只允许特定签名程序访问的 Keychain/secret broker，并限制 Bot 的 shell。当前不满足“同用户恶意 Bot”场景；正常工具路径仍由适配器按 token 作用域隔离。
- **后端 key 的权限**：适配器的 `default/bot-memory` 是账号 admin，且 shared resources 默认 ACL 为 `user:*` manage，所以该 key 能访问整个 shared resources；它只被适配器持有。若要更小权限，需为每个 Bot 单独后端 key + ACL，属于后续工作。

## 为什么不用 Hermes 的 OpenViking 插件

Hermes 自带 `openviking` MemoryProvider（自动召回 + 会话提交），但本机两个 Hermes profile 中它是 disabled，默认 profile 的配置也没有被本次改动。本接入故意不复用它：它会做会话级自动抽取，和“只做经确认的显式写入、不开启原始回合自动摄入”的要求冲突；且它是按 Hermes 进程配置的，不是 Orca 的逐 Bot 工具注册。
