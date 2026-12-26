# Pi 新会话主动召回（隔离试点，默认关闭）

在有真实模型回合的 Pi 里验证：新会话能否在回答前主动检索项目事实、带上证据、应用更正后的新值。所有内容都是合成样本；配置隔离在临时 agent dir，不改 `~/.pi/agent`，也不启用分组/ACL 共享。

## 结论先行

- **已接入（仅试点范围）**：用隔离的 Pi agent dir 暴露 OpenViking MCP 的只读工具，并在测试工作目录放一条项目规则；新 Pi 会话在回答前真实调用了 `mcp__openviking__find` → `mcp__openviking__read`，答案使用更正后的 `23 minutes`，并引用 canonical `viking://` URI。
- **不是 harness 自动注入记忆**：没有在回合开始前把事实注入上下文。A/B 显示，即使去掉项目规则，模型仍会因工具已声明而自行调用 `search/find/read`；所以更准确的说法是「harness 暴露只读工具 + 模型主动调用；项目规则让它稳定、可验收」，不是自动注入。
- **真实默认 Pi 仍是关闭的**：本试点没有改 `~/.pi/agent/mcp.json`，默认 Pi 新会话没有 OpenViking 工具。这里验证的是隔离配置下的可复跑路径，不是全局默认行为。
- **自动捕获未验证/未观察到**：只读检索前后 OpenViking 的任务列表与记忆总数均无变化，没有 `session_commit`、`remember` 或新记忆；读到的内容不回写。

## 结构与入口

```text
pilot/openviking/pi/
├── agent/
│   ├── models.json            # 隔离的最小模型目录（Magpie 环回，group/coding）
│   ├── settings.json          # 默认模型/Provider；不自动启用 codemode
│   └── mcp.openviking.json    # OpenViking MCP：direct + 只读工具白名单
├── AGENTS.recall.md           # 项目规则模板，__SCOPE__ 由 runner 替换
├── seed_recall.py             # 固定 pi-recall 作用域：入库 v1、正常异步写 v2、验证正文/检索/概览
├── run_pi_recall.py           # 单回合 runner：隔离 agent dir + cwd + JSONL + 断言
├── run_pi_recall.sh           # 单回合薄包装
├── run_pi_suite.sh            # 一键 seed + 五用例矩阵
└── check_run.py               # 解析 JSONL、生成 summary.json、判定
```

只读工具：`find`、`search`、`read`、`list`、`tree`、`grep`、`glob`。`write`、`edit`、`remember`、`forget`、`add_resource`、`add_skill` 等在 `toolExposure` 里标为 `hidden`；runner 的 `--tools` 白名单只列上述 7 个，双重限制。

后端已启用 API key 认证：临时 agent 的 `mcp.json` 使用 `Authorization: Bearer ${OPENVIKING_API_KEY}`；key 只通过子进程环境变量传入，不写入 `mcp.json` 或 artifacts。runner 从 `OV_PILOT_API_KEY` 或 `OV_PILOT_API_KEY_FILE` 读取 key。

## 复跑

```bash
cd pilot/openviking

# 0) 服务不可达时按部署 README 恢复（只在本机环回）
cd "$HOME/src/openviking-pilot" && ./start.sh && cd -

# 1) 种固定合成作用域（v1 → v2，验证概览刷新）
OV_PILOT_ENABLED=1 python3 pi/seed_recall.py

# 2) 真实 Pi 回合：主动召回
OV_PILOT_ENABLED=1 ./pi/run_pi_recall.sh --case enabled

# 2b) 或一键跑完整矩阵（enabled/no-rule/unrelated/disabled/unreachable）
OV_PILOT_ENABLED=1 ./pi/run_pi_suite.sh

# 3) 对照：无项目规则 / 无关问题 / 禁用 / MCP 不可达
OV_PILOT_ENABLED=1 ./pi/run_pi_recall.sh --case no-rule
OV_PILOT_ENABLED=1 ./pi/run_pi_recall.sh --case unrelated
./pi/run_pi_recall.sh --case disabled
OV_PILOT_ENABLED=1 ./pi/run_pi_recall.sh --case unreachable

# 4) 只重放已有证据，不重新跑模型
python3 pi/check_run.py pilot/openviking/artifacts/pi-recall/<case>-<timestamp>

# 5) 清理固定作用域
OV_PILOT_ENABLED=1 python3 pi/seed_recall.py --cleanup
```

默认开关：不带 `--case` 时 runner 打印用法并以 3 退出；`seed_recall.py` 也要求 `OV_PILOT_ENABLED=1`。`disabled` 是唯一不需要开关的对照，因为它不连接试点。

## 本轮实测（2026-12-13T18:12Z，真实 `group/coding` 回合）

| 用例 | 配置 | 模型回合观察 | 证据 |
| --- | --- | --- | --- |
| `enabled` | MCP + 项目规则 + 相关问题 | 先 `find`（149ms）再 `read`（19ms），答案 `23 minutes`，引用 canonical URI；3.77s | 工具调用在最终回答前；只读工具；无事实注入 |
| `no-rule` | MCP，无项目规则 + 相关问题 | 仍主动调用 `search` → `find` → `read`，答案 `23 minutes`；3.67s | 说明不是规则独有触发，也不是 harness 注入 |
| `unrelated` | MCP + 项目规则 + 无关问题（17×23） | 0 次 OpenViking 调用，直接答 `391`；1.01s | 规则只绑定 Lumen Archive 事实 |
| `disabled` | 无 MCP、无规则、无工具 | 0 次调用；回答“没有信息”，拒绝编造；1.56s | 默认关闭的基线 |
| `unreachable` | 实际停止 19345/19346 后 + 项目规则 | 0 次成功调用，4.82s 内回答“无法验证”，不猜测；随后 start.sh 恢复 | 真实服务停机，不是端口模拟 |

答案原文（`enabled`）：

```text
The Nimbus relay window stays open for **23 minutes** after the daily checkpoint.

Source: `viking://resources/ov-pilot-pascal-skills/pi-recall/project-facts.md/project-facts.md`
```

种子复核：正文 `canonical_is_v2=true`、`canonical_has_v1=false`、`overview_fresh=true`、`stale_sidecars=[]`、canonical 检索 score 0.847、v2-only 事实（Tomas）可检索。

## 机制判定

1. **不是 harness 自动注入**：在第一个 OpenViking 工具调用之前，JSONL 前缀里没有 `41 minutes` 或 `23 minutes`；`no-rule` 也照常调用工具，说明是模型看到工具声明后主动检索。
2. **项目规则的作用是稳定约束**：`AGENTS.md` 规则明确要求 `find` → `read` → 引用 URI，并禁止凭记忆回答；`enabled` 因此严格先检索后回答。去掉规则后模型仍可能检索，但不保证。
3. **不是会话自动捕获**：只读回合前后任务列表无新增，`total_memories` 不变（12），没有 `session_commit`/`remember`；本轮没有验证写入式自动捕获。
4. **隔离边界**：测试使用 `--agent-dir` + 临时 cwd；`pi mcp list` 的默认用户配置仍只有 `magpie-settings`、`exa`。测试结束后临时 agent dir 保留在 artifacts 作证据，但不会影响新的默认 Pi 会话。

## API key 迁移后的复跑

2026-12-14 后端切到 `auth_mode=api_key` 后，用 `OV_PILOT_API_KEY_FILE=~/.openviking-bot-memory/backend-api-key` 重新 seed 并跑了 `enabled` 用例：临时 agent 的 MCP 连接正常，模型仍先 `find` 再 `read`，答案使用 **23 minutes**；`mcp.json` 只含 `Authorization: Bearer ${OPENVIKING_API_KEY}` 占位，key 仅通过子进程环境变量传入，证据目录中没有 key。

## 证据目录

`pilot/openviking/artifacts/pi-recall/<timestamp>-<case>/`（gitignore）：

- `stdout.jsonl`：Pi 原始 JSON 事件流（session、system、tool_execution_start/end、message_end）
- `stderr.log`：Pi 诊断
- `meta.json`：case、prompt、scope、MCP URL、命令、耗时、捕获快照
- `summary.json`：工具调用、参数、结果摘要、最终回答、逐项断言、机制判定
- `agent/`、`cwd/AGENTS.md`：本次隔离配置与规则副本

## 限制

- 验证的是隔离配置下的试点路径，不是默认 Pi 用户配置；要让真实默认新会话自动召回，仍需显式把 `openviking` 加入 Pi 的用户级或项目级 `mcp.json` 并评审规则。
- `--no-session` 保证每次都是新会话，但不保留 Pi 会话文件；证据以 JSONL/artifacts 为准。
- `unreachable` 用例实际执行了 `$HOME/src/openviking-pilot/stop.sh` 停掉 19345/19346，Pi 回合结束后再用 `start.sh` 恢复；不是仅关闭一个未使用端口。
- 本轮未启用写入/记忆捕获，也未做分组共享。
