# 记忆分组共享（group memory，脱敏运行说明）

本文是运行区 `GROUP-MEMORY.md` 的脱敏回流版本。组名、bot 名、UUID、操作 ID 和资源文件名已替换为通用标签；真实映射只在运行区 `config.json` 和本机验收记录中。

## 1. 配置驱动映射

两个组在 `~/.openviking-bot-memory/config.json` 的 `groups` 中声明，示例如下：

| 组 | scope 模式 | 成员（别名） | agent |
| --- | --- | --- | --- |
| `group-a` | `viking://resources/orca-bot-memory/groups/group-a` | bot-a、bot-b、bot-c | pi、pi、codex |
| `group-b` | `viking://resources/orca-bot-memory/groups/group-b` | bot-d、bot-e | hermes、codex |

- 组名必须匹配 `^[a-z][a-z0-9-]{1,31}$`，scope 必须位于 `SCOPE_ROOT` 下且每段通过适配器校验。
- each principal 用 `scope` 指向自己的 bot scope 或 `groups` 中声明的组 scope，并用 `group` 标记所属组；`bot_id`/`token_sha256` 为运行区私有数据。
- 旧组 scope 和旧 per-bot scope 保留为历史副本，不再被任何 token 指向；适配器不会因历史数据放宽校验。

## 2. 2026-12-19 组重命名（脱敏记录）

### 2.1 备份与约束

运行区改前备份在 `~/.openviking-bot-memory/backups/<stamp>/`（目录 700、文件 600），包含 `config.json`、`memory_adapter.py`、`tokens.json`、文档、脚本和报告。备份不进入公开仓库，也不打印 token 或 memory 正文。

### 2.2 数据迁移（复制，不删旧数据）

- 使用 OpenViking API `POST /api/v1/fs/cp`（`recursive=true`）将旧组 scope 复制到新组 scope；旧数据不删除、不移动。
- 脱敏验收计数：group-a 复制 `7` 条记忆（另有 `.abstract.md`、`.overview.md` 和目录项），group-b 复制 `4` 条记忆（另有 2 个目录摘要和目录项）；合计 `11` 条记忆。
- 逐文件校验文件名、字节数和正文 sha256：合计 11/11 一致，`missing_in_target=0`、`extra_in_target=0`、`content_mismatch=0`。
- 目录摘要为派生文件：`.abstract.md` 的 front matter 指向新目录；`.overview.md` 的 H1 只在复制后按新组名重写一行标题，不改写记忆正文。
- 可复现脚本是 `scripts/group_rename.py`（`inventory` / `copy` / `labels` / `verify`）。运行前设置 `OV_GROUP_RENAME_MAP='{"old-group-a":"group-a","old-group-b":"group-b"}'`（通用示例），并使用 `OV_BOT_MEMORY_CONFIG` 指向运行区配置；报告输出到 `OV_GROUP_REPORTS_DIR`。

### 2.3 配置与代码改动

| 位置 | 变更（脱敏） |
| --- | --- |
| 运行区 `config.json` | `groups` 改为当前的 `group-a` / `group-b`；principal 的 `group`/`scope` 指向新组；`token_sha256`、`bot_id`、监听地址和 defaults 未变 |
| 运行区 `app/memory_adapter.py` | 仅更新 docstring 示例 scope；逻辑配置驱动，无硬编码组名，scope 校验未放宽 |
| `scripts/group_rename.py` | 从 env 读取重命名映射，执行清点、复制、概览标题修复和 sha256 校验 |
| `scripts/group_memory_migrate.py` | 从 `OV_BOT_MEMORY_CONFIG` 读取组与成员，迁移 legacy per-bot scope 到当前组 scope |
| `scripts/group_memory_check.py` | 从配置读取读者/同伴，写入合成标记并检查组内可读、组间零命中 |
| `reports/*.json` | 运行区报告被脱敏为计数/布尔概要；原始资源 ID/名称不进入仓库 |

### 2.4 重启与验收

```bash
# 仅在运行区执行；仓库脚本本身不修改运行中的服务
launchctl kickstart -k "gui/$(id -u)/local.openviking.bot-memory"
curl -s http://127.0.0.1:19347/health
```

健康结果示例：status ok、adapter 0.2.0、OpenViking 0.5.8、5 个 principal、两个组分别 3 和 2 个成员。组内标记写入使用 `memory_propose` + `memory_commit(confirmed=true)`；验证只用 `memory_find`/`memory_read`，不打印 memory 正文。清理使用定向 `DELETE /api/v1/fs` 删除测试标记；搜索索引回收是异步的。

检查脚本示例（报告写到仓库外的 `OV_GROUP_REPORTS_DIR`）：

```bash
export OV_BOT_MEMORY_CONFIG="$HOME/.openviking-bot-memory/config.json"
python3 scripts/group_rename.py inventory
python3 scripts/group_rename.py verify
python3 scripts/group_memory_migrate.py inventory
"$HOME/Library/Application Support/OpenVikingPilot/venv/bin/python" scripts/group_memory_check.py health
```

## 3. 2026-12-18 首次分组共享（历史摘要）

- 首次共享将 5 个 per-bot scope 的 11 个文件复制到两个组 scope（7 + 4），0 去重、0 冲突、0 失败，逐条字节一致。
- 写入使用 `processing_mode=vectors_only`，标签记录 `origin=group-migration`、`group=<group>`、`migrated_from=<bot-id>`。
- 该历史阶段的旧组 scope 与旧 per-bot scope 现在均为只读历史；摘要见 `reports/group-memory-migration.json` 和 `reports/group-share-check.json`。

## 4. 回滚注意

运行区回滚使用改前备份目录，不应从公开仓库恢复密钥或 token。通用步骤：

```bash
BDIR="$HOME/.openviking-bot-memory/backups/<stamp>"
# 仅在确认备份完整后，由运行区维护者执行：
# cp -p "$BDIR/config.json" "$HOME/.openviking-bot-memory/config.json"
# cp -p "$BDIR/memory_adapter.py" "$HOME/.openviking-bot-memory/app/memory_adapter.py"
# launchctl kickstart -k "gui/$(id -u)/local.openviking.bot-memory"
```

回滚前确认 `config.json`、备份路径和新旧 scope；不要删除历史数据或把真实配置写回仓库。
