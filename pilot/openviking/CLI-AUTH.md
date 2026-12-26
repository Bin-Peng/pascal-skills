# CLI / TUI 认证（脱敏运行说明）

本文是运行区 `CLI-AUTH.md` 的脱敏回流版本。真实账号名、用户 key、ROOT key 和主机路径不进入公开仓库。

## 1. 根因

`ovcli.conf` 需要精确字段 `api_key`（不是 `apiKey` 或 `token`）；仅配置 `url` 时会报：

```text
[UNAUTHENTICATED] Missing API Key when resolving identity
```

同一 schema 还接受 `root_api_key` 供 `ov admin --sudo` 使用。

第二层问题是 ROOT key 本身不能访问租户数据 API：

```text
[PERMISSION_DENIED] ROOT API keys cannot access tenant-scoped data APIs in api_key mode.
Use a user/admin API key for data access, or trusted mode for upstream identity assertion.
```

OpenViking 的 ROOT 身份只允许 admin/observer/console/tasks/system/debug 等接口，因此 CLI/TUI 读数据需要账户内用户 key，而不是 ROOT key。

## 2. 配置改动（只在运行区）

运行区 `$OPENVIKING_RUNTIME_HOME/config/ovcli.conf` 应保持 600 权限，包含 URL、用户 API key 和可选的 root key；仓库中的 `config/ovcli.conf` 只有安全的环回 URL 模板，绝不写入 key：

```json
{
  "url": "http://127.0.0.1:19345",
  "api_key": "<账户内用户 key，值只在运行区文件中>",
  "root_api_key": "<从运行区 root-api-key 读取，供 ov admin --sudo 使用>"
}
```

- 运行区用户 key 由维护脚本或 admin API 生成后写入 `ovcli.conf`，不要出现在命令行参数、shell history、日志或仓库文档。
- 改动前保留 600 备份；仓库里的 `config/ovcli.conf` 是模板副本，`ov.sh` 不读取它，而是使用运行镜像中的配置。
- 服务端 `auth_mode=api_key` 保持不变；bot-memory 适配器使用独立的后端用户 key。

注册/验证命令使用占位符（仅在授权运行区执行）：

```bash
export OPENVIKING_RUNTIME_HOME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
./ov.sh admin register-user <account> <user> --role admin
./ov.sh health
./ov.sh config validate
```

## 3. 脱敏验收结果

- `./ov.sh health`：已连接、服务器 ok、版本 `0.5.8`、认证 `API key`；身份为 `<account> / <user> / admin`。
- `./ov.sh config validate`：配置文件有效、服务器可连接、认证已通过、健康状态健康。
- `./ov.sh ls viking://`：可见 `viking://agent`、`viking://resources`、`viking://system`、`viking://user` 等环回目录。
- `./ov.sh ls viking://resources/orca-bot-memory/groups`：可见两个当前组 scope 和两个历史组 scope（实际名称以运行区配置为准）。
- `./ov.sh tree ... -L 3`：当前组和旧组目录均有记忆 Markdown 文件；仅列出路径和大小，不打印正文。
- `./ov.sh find ... --uri ...`：检索返回当前组内的命中 URI；语义检索链路（Ollama `qwen3-embedding:0.6b`）健康，`ov status` 显示 95 次查询、0.0% zero-result rate。

## 4. 最简使用命令

```bash
export OPENVIKING_RUNTIME_HOME="${OPENVIKING_RUNTIME_HOME:-$HOME/Library/Application Support/OpenVikingPilot}"
./ov.sh health
./ov.sh ls viking://resources/orca-bot-memory/groups
./ov.sh tree viking://resources/orca-bot-memory/groups -L 3
./ov.sh find "某个关键词" --uri viking://resources/orca-bot-memory/groups/<group>
./ov.sh tui viking://resources/orca-bot-memory/groups
```

必须通过 `./ov.sh` 启动 CLI/TUI；直接运行 `ov` 可能读取全局 `~/.openviking/ovcli.conf`（如果不存在，会表现为无认证或空目录）。

## 5. TUI 与维护

- TUI 与 CLI 共用运行镜像配置；通过 `./ov.sh tui` 启动。
- TUI 从 `/dev/tty` 读取键盘输入，交互导航需手动操作（`j/k`、`.`、`q`）。
- 换用户 key 时先备份 `ovcli.conf`，重新写入 600 文件并验证 `./ov.sh health`；不要把 key 复制到第二处或提交到 Git。
- 验证 key 文件不泄露可比较文件权限与大小；不要在终端 `echo` 或打印 key 值。
- 更详细的本机运行区操作由维护者按实际环境变量执行；本文不记录真实账号、主机路径或凭据。
