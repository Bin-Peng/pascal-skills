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
| `ov_pilot.py` | 最小可复用客户端：健康检查、`find` 检索、`read` 回源、temp upload + add_resource、写入/重建索引、删除、清理；全部 stdlib，带硬超时与 `disabled/degraded` 语义。 |
| `acceptance.py` | 合成验收驱动：干净基线、入库、新会话检索、回源、重复写入、更正、遗忘、故障退化、清理，输出 JSON/Markdown 报告。 |
| `fixtures/` | 4 个虚构样本（事实 v1、事实 v2 更正版、运维手册、无关干扰文）。 |
| `tests/` | 离线测试：本地 HTTP stub 测客户端；内存 fake 跑完整验收驱动。无需服务。 |
| `run.sh` | 复跑入口。 |

## 环境参数

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `OV_PILOT_ENABLED` | 关闭 | 设为 `1` 才允许任何网络调用。 |
| `OV_PILOT_BASE_URL` | `http://127.0.0.1:19345` | 环回服务地址；端口以实际部署为准。 |
| `OV_PILOT_API_KEY` | 空 | 可选；只放环境变量，不写文件、不落日志。dev 模式服务不需要。 |
| `OV_PILOT_NAMESPACE` | `ov-pilot-pascal-skills` | `viking://resources/` 下的项目级命名空间。 |
| `OV_PILOT_TIMEOUT` | `5` | 单请求超时秒数；健康探测最多 3 秒。 |

本次探测到的服务：`OpenViking 0.5.8`，`auth_mode=dev`，`/health` 200、`/ready` 各检查项 ok，默认用户 `default`。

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

# 5) 只清理本试点命名空间下的 run 目录
OV_PILOT_ENABLED=1 ./run.sh cleanup --all
```

退出码：`0` 全通过；`1` 有 FAIL；`2` 有 DEGRADED/SKIP 或服务不可用；`3` 试点开关未打开。

## 验收场景与判定

| 场景 | 判定 | 本次实测 |
| --- | --- | --- |
| `preflight` | 健康、就绪、身份可读 | PASS，0.5.8 / dev |
| `baseline` | run 作用域起于空 | PASS |
| `ingest` | 默认 2 个样本（`--with-runbook` 加第 3 个）经 temp upload + `add_resource`，异步 task 完成，无队列错误 | PASS，20.2s |
| `retrieval` | **新进程**（无会话/无本地缓存）用 `/search/find` 命中项目事实 | PASS，score 0.84，fresh process 0.2s |
| `provenance` | 命中 URI 回读内容与 fixture 规范化后完全一致 | PASS |
| `duplicate_write` | 同一样本二次入库后仍只有 1 个 canonical 文件、1 个 canonical 命中 URI | PASS，2.2s |
| `correction` | 原地写 v2 后回读为新值，并能检索到 v2-only 事实 | PASS |
| `correction_semantics` | 语义 sidecar（L0/L1 摘要）同步更新 | **DEGRADED**：`.overview.md` 仍写 `41 minutes` |
| `forget` | 删除资源根后 canonical 文件不可读、检索无残留命中、父作用域完好 | PASS |
| `degradation` | 开关关闭时零请求；服务不可达时快速、有界失败 | PASS |
| `cleanup` | run 作用域删除 | PASS |

离线测试 7 项全部通过（`python3 -m unittest discover -s tests`）。

**本次报告**：`artifacts/acceptance-20261214-003729-20261214-003705-eb5607.json` / `.md`（服务健康窗口 2026-12-13T17:37Z 生成）。该报告生成时 `correction` 与语义 sidecar 检查还未拆分，所以报告里 `correction` 显示 DEGRADED；当前代码已拆成两项，同一证据会显示 `correction` PASS、`correction_semantics` DEGRADED，复跑后以新报告为准。

**服务现状**：19345 服务于 2026-12-13T17:38Z 进入 `Shutting down`，之后没有监听进程；2026-12-13T17:42Z 复检仍不可达。因此清理探针命名空间这一步尚未完成，恢复后需复跑一次 `live` 与 `cleanup --all`。

## 本次运行发现

1. **`add_resource` 的目标要落到文件资源根。** 传目录 URI（`.../<run-id>`）只会生成目录级 L0/L1，文件本身不会被检索命中；传 `.../<run-id>/<filename>` 才会形成“资源根目录 + 文件”的结构，文件 L2 可检索。验收脚本已按后者实现。
2. **搜索标签是严格 `k=v`。** 直接传 `synthetic` 会被静默丢弃（日志 `invalid search tags discarded`）；必须写 `pilot=synthetic`、`run=<id>`。
3. **不要让 `content/write` 的 `wait=true` 进请求路径。** 在 VLM 不可用的窗口里，该请求会阻塞 60 秒以上并把 HTTP 服务拖到无响应（2026-12-13T17:26Z 实测）。试点统一用 `defer_processing=true` 先落盘，再用 `reindex mode=vectors_only` 重建向量。
4. **`vectors_only` 更正不会重写语义摘要。** 规范文件与新事实都能检索/回读，但资源根下的 `.overview.md` 仍是旧值；要消除它需要 `semantic_and_vectors`，而该模式依赖 VLM，本次尝试时服务正好重启（`JSONDecodeError` / 连接被关闭），因此默认保留 `vectors_only`，把该差异显式记为 DEGRADED，而不是伪报通过。
5. **服务重启/不可用会被正常降级。** 预检失败时全部 live 场景 SKIP，`degradation` 仍 PASS，不会抛栈或挂住；服务中途关闭时 `PilotUnavailable` 被捕获（更正场景会标 DEGRADED）。
6. **“新会话”用无会话的 `/search/find` + 全新子进程模拟**，不依赖任何 session 状态；这比在同进程里复用客户端更接近 agent 新开会话的检索路径。

## 报告与清理

- 每次运行写 `artifacts/acceptance-<时间>-<run-id>.json` 和 `.md`（已 gitignore），含逐项证据、任务队列状态、URI、分数、耗时。
- 默认运行结束删除当次 run 作用域；`--keep` 保留。`cleanup --all` 只删 `viking://resources/ov-pilot-pascal-skills/` 下的子目录，不碰其他命名空间。
- 本次留下的探针命名空间（`pilot-accept-probe*`、`ov-pilot-pascal-skills/probe-correct`）也是合成数据；服务恢复后应清理。`pilot-synthetic` 属于并行部署方，未触碰。

## 后续（不在本次范围）

- 等并行部署稳定后复跑 `live`，确认 `correction_semantics` 是否能转 PASS。
- 若试点保留：按 `skill-management` 的判据决定它是项目 `.agents/skills/` 还是公共池 `general/`；不要把本目录直接复制成第二份真源。
- 若要接入真实项目事实，先另行评审数据边界与脱敏，不要复用本目录的 fixture 通道。
