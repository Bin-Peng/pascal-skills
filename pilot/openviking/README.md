# OpenViking 隔离试点（pascal-skills）

> 本目录来自运行区回流（2026-12-26）；权威运行位置是 `~/.openviking-bot-memory/app/memory_adapter.py`；`main` 分支为当前维护基线；旧 `Bin-Peng/openviking-pilot` 分支保留为历史参考。

本目录是独立于 Hermes、既有隧道和全局 harness 配置的 OpenViking 试点层。服务只监听环回地址；数据、模型、密钥、日志和 venv 均不进入公开仓库。当前后端为 `auth_mode=api_key`，`main` 基线保持可直接审阅、可离线检查的脱敏形态。

## 运行区快照（2026-12-26）

| 项 | 当前值 / 说明 |
| --- | --- |
| 权威适配器 | `~/.openviking-bot-memory/app/memory_adapter.py` |
| 仓库副本 | `bots/memory_adapter.py`（逐字节副本；sha256 `8bca84f69e9f4318f46baf031ce74427f190eb25222787938b5c24c890233267`） |
| 适配器版本 / 端口 | `0.2.0` / `127.0.0.1:19347` |
| OpenViking | `0.5.8` / `127.0.0.1:19345`，`GET /health`、`GET /ready` |
| Ollama embedding | `127.0.0.1:19346`，独立端口与独立模型目录，`OLLAMA_KEEP_ALIVE=-1` |
| 本地 VLM 路由 | Magpie `127.0.0.1:3425/v1`，循环地址不要求真实 key |
| 客户端 MCP | `127.0.0.1:19345/mcp`；逐 Bot 只经适配器 `/mcp/<capability-token>` 暴露四个工具 |
| 运行镜像 | `$OPENVIKING_RUNTIME_HOME`，默认 `~/Library/Application Support/OpenVikingPilot` |
| 适配器运行目录 | `~/.openviking-bot-memory`，含配置、token 哈希、后端 key、稳定副本和日志 |

## 路径环境变量

公开仓库不保存本机绝对路径；脚本从下列环境变量派生路径：

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `OPENVIKING_SOURCE_HOME` | `$HOME/src/openviking-pilot` | 源/数据目录；部署时请指向本机实际运行区源目录 |
| `OPENVIKING_DATA_DIR` | `$OPENVIKING_SOURCE_HOME/data` | OpenViking workspace，建议显式设置并在部署环境保持一致 |
| `OPENVIKING_RUNTIME_HOME` | `$HOME/Library/Application Support/OpenVikingPilot` | launchd 运行镜像：配置、venv、wrapper、日志 |
| `OV_BOT_MEMORY_HOME` | `~/.openviking-bot-memory` | 适配器运行目录 |
| `OV_BOT_MEMORY_CONFIG` | `$OV_BOT_MEMORY_HOME/config.json` | 适配器配置（不进入仓库） |
| `OV_GROUP_REPORTS_DIR` | `$OV_BOT_MEMORY_HOME/reports` | 分组脚本的报告输出目录（不写入公开仓库） |
| `OPENVIKING_ROOT_API_KEY_FILE` | `$OPENVIKING_RUNTIME_HOME/config/root-api-key` | ROOT key 文件，运行时必须为 0600/0400 |

`config/ov.conf` 只保留环境变量占位符（`${OPENVIKING_ROOT_API_KEY}`、`${OPENVIKING_DATA_DIR}`、`${MAGPIE_API_KEY}`）。`launchd/*.plist` 是模板，使用 `__HOME__`、`__SUPPORT__`、`__SOURCE_HOME__`、`__DATA_DIR__` 占位，`./install-launchd.sh` 安装时渲染到 `~/Library/LaunchAgents/`，避免把用户名写入仓库。

## 记忆分组与工具

- 当前组成员关系由运行区 `config.json` 的 `groups` 和每个 principal 的 `scope`/`group` 决定；仓库示例使用通用名称 `group-a` / `group-b`，不代表真实组名。
- scope 规则为 `viking://resources/orca-bot-memory/groups/<group>`，只允许位于 `SCOPE_ROOT` 下且每段通过校验；适配器只接受自己的 bot scope 或已声明的组 scope，否则拒绝启动或返回 `scope_denied`。
- 四个工具：`memory_find`、`memory_read`、`memory_propose`、`memory_commit`。`memory_find` 强制使用 token 绑定的 scope；`memory_read` 只接受该 scope 内的 URI；写入必须先 propose，再由用户确认 `memory_commit(confirmed=true)`。
- 写入使用 `processing_mode=vectors_only`，不调用外部 VLM/摘要端点；搜索索引由后台异步更新。
- 旧 per-bot scope、旧组 scope 保留为历史副本；适配器逻辑是配置驱动，未放宽 scope 校验。

## 目录

```text
pilot/openviking/
├── README.md / GROUP-MEMORY.md / CLI-AUTH.md   # 脱敏运行说明
├── bots/
│   ├── memory_adapter.py                       # 运行区当前版逐字节副本
│   └── config.example.json                     # 只含 REPLACE-WITH-... 占位
├── config/
│   ├── ov.conf                                 # 环境变量占位模板
│   └── ovcli.conf                              # 仅环回 URL，无 key
├── launchd/
│   ├── local.openviking.pilot.server.plist     # 模板
│   ├── local.openviking.pilot.ollama.plist     # 模板
│   └── openviking-run.sh                       # 前台 wrapper
├── scripts/
│   ├── group_memory_check.py                   # 组内读取/组间隔离检查
│   ├── group_memory_migrate.py                 # legacy per-bot → 当前组 scope
│   └── group_rename.py                         # 组名复制、概览标题修复、校验
├── reports/                                    # 运行区验收记录的脱敏概要
├── testdata/                                   # 仅合成样本
├── install-launchd.sh / rollback-launchd.sh
├── start.sh / stop.sh / status.sh / ov.sh
├── ollama-run.sh
└── legacy/                                     # 旧分支历史参考，见 legacy/README.md
```

运行区数据目录（`OPENVIKING_DATA_DIR`）保存 `viking://` 文件、向量库、会话和记忆；运行镜像只放配置、key 文件、venv、wrapper 和日志。`data/`、`logs/`、`venv/`、`models/`、`__pycache__/`、`*.pyc`、真实 key/token/配置/备份均不进入本仓库。

## 启动、停止、检查

```bash
export OPENVIKING_SOURCE_HOME="$HOME/src/openviking-pilot"  # 替换为本机实际源目录
export OPENVIKING_DATA_DIR="$OPENVIKING_SOURCE_HOME/data"

./install-launchd.sh  # 渲染 plist 到 ~/Library/LaunchAgents/，重载两个 job 并等待 health/ready
./start.sh            # launchd 已安装则 bootstrap/kickstart；否则走 legacy nohup
./status.sh           # launchd、既有隧道、端口、health、ready、Magpie、磁盘
./stop.sh             # 停止当前实例；plist 保留
./rollback-launchd.sh # 移除两个 pilot LaunchAgent，回到手动模式
```

CLI 必须通过 `./ov.sh`，以使用运行镜像中的 `$OPENVIKING_RUNTIME_HOME/config/ovcli.conf`，不要直接使用全局 `ov`：

```bash
./ov.sh health
./ov.sh ls viking://
./ov.sh find "某个关键词" --uri viking://resources/<scope>
./ov.sh read "viking://resources/<scope>/<file>"
```

## 认证与安全边界

- `server.auth_mode=api_key`；ROOT key 只用于 admin 接口，不能访问 tenant data API。数据 API 需要账户内用户 key。
- 仓库只出现字段名和占位符：`REPLACE-WITH-...`、`${OPENVIKING_ROOT_API_KEY}`、`${MAGPIE_API_KEY}`、`~/.openviking-bot-memory/backend-api-key`、`local-loopback-no-key`。真实 `root-api-key`、`ovcli.conf` key、`tokens.json`、`rotations.json`、真实 bot UUID/token 哈希、真实 memory 内容和运行区 manifest 不进入仓库。
- `bots/memory_adapter.py` 中的 `token_sha256` 是字段名，`sk-[A-Za-z0-9_-]{20,}` 等是秘密检测正则，不是实际凭据。
- 同一 macOS 用户下的进程可读取 0600 key 文件；API key 只保护没有凭据的网络客户端，不是同用户进程隔离。要进一步隔离需独立 OS 用户/沙箱或签名 Keychain/secret broker。

## 验收与历史归档

- `reports/*.json` 是运行区验收结果的脱敏概要，只保留计数、布尔结论和通用标签；真实资源 ID、路径、组名和 bot ID 已移除。
- `testdata/` 为合成测试样本，可直接用于离线检查。
- `legacy/` 保存运行区没有、但旧分支仍有参考价值的文件（离线 tests、Pi 实验、fixtures、旧 bot 脚本）；详见 `legacy/README.md`。旧适配器不重复保留，唯一活动副本为 `bots/memory_adapter.py`。
- 旧 `Bin-Peng/openviking-pilot` 分支保留为历史参考；当前维护基线是 `main`，本目录由 `refresh/openviking-runtime-20261226` 回流。
