# 逐 Bot OpenViking 记忆接入（主动召回 + 显式写入）

本目录把 `pilot/openviking/` 的隔离试点推进到本机 6 个 Orca Bot：每个 Bot 通过 Orca 支持的逐 Bot 工具注册（`orca bot tools add`）拿到一个只属于自己的记忆 MCP，而不是共享 OpenViking 的原始 dev MCP。

## 结论

- **6/6 已接入**：每个 Bot 新注册一个名为 `bot-memory` 的 MCP，只有 4 个工具：`memory_find`、`memory_read`、`memory_propose`、`memory_commit`。
- **允许与拒绝都已用真实新会话验证**：6 个 Bot 各自在全新聊天里答出本 Bot 的合成事实，并对另一个 Bot 的合成码字回答“不在我的记忆里”；直接对适配器做 30 组跨 Bot 读取，全部 `scope_denied`。
- **主动召回可用**：Pi 与 Hermes 各取一个 Bot，在问题完全没有提“记忆/工具”的新会话里，仍先调用 `memory_find` → `memory_read` 再回答。
- **不是自动摄入**：适配器没有调用 `remember`、`session_commit` 或 `add_resource`；写入只来自用户确认后的 `memory_propose` → `memory_commit(confirmed=true)`。
- **不把原始全权限 MCP 给 Bot**：`19345/mcp` 的 28 个 dev ROOT 工具没有注册给任何 Bot；每个 Bot 的工具配置里只有 `bot-memory`（个别 Bot 另有既有的其他工具，与本接入无关）。
- **外部摘要端点**：所有记忆写入使用 `processing_mode=vectors_only`，OpenViking 任务记录为 `semantic_status=skipped`、`Semantic.processed=0`；14/14 个验收写入均如此。没有把记忆正文送去做 VLM/摘要。
- **既有记忆保留**：`viking://resources/pilot-synthetic` 与 `viking://resources/ov-pilot-pascal-skills` 原样存在；本接入只写 `viking://resources/orca-bot-memory/<bot-id>/`。
- **未做**：Bot 分组共享、ACL 共享、聊天记录导入、原始回合自动摄入。都保持后置。

## 本机 Bot 与运行时（验收时）

| Bot | 运行时 | 原工具 | 接入后 |
| --- | --- | --- | --- |
| Bot 1 | Pi 1.9.1（Orca `agent=pi`） | 无 | `bot-memory` |
| Bot 2 | Pi 1.9.1 | 无 | `bot-memory` |
| Bot 3 | Pi 1.9.1 | 无 | `bot-memory` |
| Bot 4 | Hermes 1.0.0（Orca `agent=hermes`） | 既有其他工具 | 原工具 + `bot-memory` |
| Bot 5 | Pi 1.9.1 | 无 | `bot-memory` |
| Bot 6 | Hermes 1.0.0 | 无 | `bot-memory` |

Orca 1.4.305。实际 Bot 名称、UUID、聊天数与逐 Bot 映射只留在本机运行时与 `bots/artifacts/` 证据里，公开文档不记录。Bot 目录 `~/.orca/bots/<folder>/`，逐 Bot 工具文件 `<bot>/.orca/bot-tools.json`（mode 0600）。不是每个目录都是 Bot：以 `bot.json` 为准。

## 架构

```text
Orca Bot chat
  └─ Orca per-bot MCP (bot-memory, Streamable HTTP)
       └─ http://127.0.0.1:19347/mcp/<capability-token>
            └─ memory_adapter.py
                 ├─ token → exactly one bot id + one scope (server-side map)
                 ├─ forced target_uri = viking://resources/orca-bot-memory/<bot-id>
                 └─ OpenViking REST (127.0.0.1:19345, held only by the adapter)
```

- **作用域不是客户端参数**：四个工具都不接受 scope/user/peer/target。`memory_find` 的 `target_uri` 由适配器填入；`memory_read` 只接受本作用域前缀内的 URI；跨作用域、`..`、编码绕过、反斜杠都返回 `scope_denied`。
- **能力令牌**：每个 Bot 一个 32 字节随机令牌，放在注册 URL 的路径里。适配器只存 SHA-256，`tokens.json` 存原值（mode 0600）。未知/旧令牌返回 401；`provision.py rotate` 会轮换并实测旧地址 401、新地址 200。
- **不依赖提示词/peer 名/过滤结果**：隔离在适配器进程内按令牌完成；`SOUL.md` 只负责告诉 Bot 何时调用工具，不承担隔离。
- **不暴露原始 MCP**：Bot 的 `bot-tools.json` 里没有 `19345/mcp`；适配器自身调用 OpenViking REST，不把 dev ROOT 端点作为工具暴露。

## 文件

| 文件 | 作用 |
| --- | --- |
| `memory_adapter.py` | MCP 适配器：令牌鉴权、强制作用域、4 个工具、两步确认写入、`vectors_only`。 |
| `provision.py` | 逐 Bot 生成令牌、备份旧 `bot-tools.json`、调用 `orca bot tools add/rm`、轮换、回滚。 |
| `agent_rules.py` | 在 `SOUL.md` 追加/移除“何时用记忆工具”的使用规则；Orca 会重写 `AGENTS.md`，所以规则不写那里。 |
| `run.sh` / `stop.sh` / `status.sh` | 适配器启停与健康检查。 |
| `seed.py` | 给每个 Bot 的独立作用域种入一条合成事实和一个合成码字，生成本地验收矩阵。 |
| `verify.py` | 直连适配器 + 真实 Orca 会话 + OpenViking 任务的合成验收，输出脱敏 JSON/Markdown。 |
| `config.example.json` | 配置形状示例，只含占位符。 |
| `tests/` | 离线单元测试（15 项，不需要 OpenViking/Orca）。 |

运行时数据（不在仓库）：

```text
~/.openviking-bot-memory/
├── config.json          # 令牌哈希 + bot/scope 映射，mode 0600
├── tokens.json          # 原始能力令牌，mode 0600
├── manifest-*.json      # 每次注册/备份记录
├── rotations.json       # 轮换记录（只有哈希与 HTTP 状态）
├── backups/             # 改动前的 bot-tools.json / SOUL.md
├── logs/adapter.log
└── run/adapter.pid
```

## 复跑

```bash
cd pilot/openviking

# 0) 离线测试（不需要服务）
~/openviking-pilot/venv/bin/python -m unittest discover -s bots/tests -v

# 1) 计划（不写任何东西）
~/openviking-pilot/venv/bin/python bots/provision.py plan

# 2) 首次/增量注册：写 config/tokens + 备份 + orca bot tools add
~/openviking-pilot/venv/bin/python bots/provision.py apply

# 3) 适配器启停
./bots/run.sh
./bots/status.sh
./bots/stop.sh

# 4) 使用规则（SOUL.md，带备份）
python3 bots/agent_rules.py plan
python3 bots/agent_rules.py apply
python3 bots/agent_rules.py rollback

# 5) 种合成事实与码字，再做验收（会连 OpenViking + 读 Orca 会话；输出到 bots/artifacts/）
~/openviking-pilot/venv/bin/python bots/seed.py
~/openviking-pilot/venv/bin/python bots/verify.py

# 6) 轮换单个 Bot 的令牌，并验证旧地址失效
~/openviking-pilot/venv/bin/python bots/provision.py rotate --bot '<bot-name-or-id>'
```

## 验收证据（2026-12-13T19:13Z）

- `pilot/openviking/bots/artifacts/verification-20261213T191528Z.json`
- `pilot/openviking/bots/artifacts/verification-20261213T191528Z.md`

要点：

| 检查 | 结果 |
| --- | --- |
| 适配器 6 个 principal，4 个工具 | PASS |
| 每个 Bot 找到并读回自己的合成事实 | PASS |
| 30 组跨 Bot 读取 | 全部 `scope_denied` |
| 跨 Bot `memory_find` 返回的 URI 全部落在本 Bot 作用域，且不含对方码字 | PASS |
| 用 B 的令牌提交 A 的 proposal | `proposal_error`，未写入 |
| 无效令牌 | HTTP 401 |
| 14 个记忆写入 | 14 个 `semantic_status=skipped`，`Semantic.processed=0` |
| `session_commit` 任务 | 0 |
| 既有资源 `pilot-synthetic` / `ov-pilot-pascal-skills` | 保留 |
| 每个 Bot 只注册 `bot-memory`（无原始 OpenViking MCP） | PASS |
| 6 个真实新会话：本 Bot 事实 + 跨 Bot 否认 | 6/6 PASS |
| 无工具提示的主动召回（Pi / Hermes 各一个） | 2/2 PASS |
| 旧令牌 URL | 401（新地址 200） |

6 个真实新会话的会话 ID、工具调用与回答摘要在本机脱敏 evidence JSON 里；公开文档不复述本机 Bot 名与会话 ID。

## 回滚（保留旧配置）

所有改动都有备份，按相反顺序执行：

```bash
cd pilot/openviking

# 1) 移除 SOUL 使用规则（保留备份）
python3 bots/agent_rules.py rollback

# 2) 移除 bot-memory 并恢复各 Bot 原 bot-tools.json
~/openviking-pilot/venv/bin/python bots/provision.py rollback

# 3) 停适配器
./bots/stop.sh
```

`provision.py rollback` 的行为：

- 对每个 Bot 执行 `orca bot tools rm bot-memory --bot <name>`；
- 若改动前存在 `.orca/bot-tools.json` 且当前文件只剩/等于旧内容，恢复备份；
- 若当前文件已有别的后加工具，不覆盖，保留备份路径供人工合并；
- 若改动前没有文件且当前文件为空，删除空文件；
- 写 `~/.openviking-bot-memory/rollback-<时间>.json`。

`agent_rules.py rollback` 只删除带 `<!-- ov-bot-memory:begin/end -->` 的块，不动 SOUL 其他内容；备份在 `~/.openviking-bot-memory/backups/*-soul/`。

服务本身（19345/19346）由另一个 Pi 用 launchd 管理，本接入没有改它的配置；回滚本接入不需要动服务。

## 边界与残余风险

1. **适配器是强制前置作用域，不是 OpenViking 租户权限**：OpenViking 仍是 `auth_mode=dev`（只监听环回），适配器内部以 dev ROOT 访问。Bot 如果主动用 `curl 127.0.0.1:19345` 并知道路径，理论上可以绕过适配器读到其他作用域。正常工具路径已被强制作用域；要堵住“有 shell 的 Bot 主动直连”，需要把服务切到 `api_key` 并为每个 Bot 建 user key + ACL，或每个 Bot 独立 OpenViking 实例。前者要改服务端配置，按任务要求应先和协调/另一 Pi 对齐，不在本次擅自做。
2. **同一 macOS 用户**：Bot 之间共享用户身份，能读到彼此的 `bot-tools.json` 与 `tokens.json`（都是 0600）。令牌只授予自己的作用域，但不能防同用户主动窃取令牌。真正的硬隔离需要不同 OS 用户或服务端身份。
3. **适配器当前是 nohup 进程**，不是 launchd；机器重启后需要 `./bots/run.sh`。服务本身由另一 Pi 的 launchd 常驻。
4. **合成事实仍保留在各 Bot 作用域**（都带 `SYNTHETIC-ONLY`），便于复验；没有导入聊天记录，也没有开启原始回合摄入。若要清空，可在确认后按作用域删除。
5. **分组共享后置**：没有设置 ACL、分组或跨 Bot 共享。

## 为什么不用 Hermes 的 OpenViking 插件

Hermes 自带 `openviking` MemoryProvider（自动召回 + 会话提交），但本机两个 Hermes profile 中它是 disabled，默认 profile 的配置也没有被本次改动。本接入故意不复用它：它会做会话级自动抽取，和“只做经确认的显式写入、不开启原始回合自动摄入”的要求冲突；且它是按 Hermes 进程配置的，不是 Orca 的逐 Bot 工具注册。
