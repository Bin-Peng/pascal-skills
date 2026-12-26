# Coordinator Protocol（Bot 监督与验收协议）

Bot 是协调者、目标所有者和最终验收者；Harness 是当前切片的执行者。本协议规定 Bot 如何维护状态、消费事件、做 Challenge、恢复和收口。Orca CLI 的精确语义以运行时官方 `orchestration` Skill 为准，见 `orca-integration.md`。

## 1. 入口、分层与简单任务硬边界

进入监督式循环前先判断任务属于哪一层：

| 模式 | 判据 | 协议 |
| --- | --- | --- |
| `simple` | 确定性、单步、无需根据中间证据改变方向，无高风险副作用 | 直接做或一次性委派；不建 State、不套 Evidence Packet |
| `supervised-lite` | 普通复杂任务默认；一个问题/假设、可证伪、范围有界、最多一次方向变化、只读或有界本地动作 | 自然语言即可；B1 用真实 `ask` 后结束本轮等 `reply`，或短 Task；Bot 唯一写 append-only 决策记录 |
| `supervised`（full） | 高风险/写操作/共享或生产写入/删除/重启/对外发送、多源冲突、关键反证、跨 worker 依赖、超过一次改向、影响事故定性/对外承诺 | 完整六字段 checkpoints、Evidence Packet、Investigation State、coordinator receipt、独立授权 |

**不得自动降层**：发现范围变化、风险增加、多源冲突或需要关键反证时从 lite 升 full；高风险任务不能降为 lite。旧 `supervised` 省略 `task_mode`、旧六字段和旧模板继续有效。

简单任务例外：

- **确定性**：目标、范围、验收标准已明确；
- **单步**：可直接完成，或一次读取/复现/确定性修改即可验收；
- **无需根据中间证据改变方向**：没有多源证据冲突、关键假设变化、持续采集或中途决策。

三项同时满足时继续直接处理或一次性委派，不创建 Investigation State，不安排 Challenge，也不套用 Evidence Packet 全流程。任一项不满足，或执行中出现不确定性、范围变化、多源依赖、关键假设需要验证，才进入监督式循环。

## 2. 单一协调者与单一写入者

- **Bot 是 Investigation State 和决策记录的唯一写入者**。Bot 写 `state.yaml`、`decisions.jsonl`、`events/`、`operations/` 及 `workers/<worker-id>/` 下的 spec、report 与 receipts 归档；Harness 只写自己的切片证据目录（推荐 `slices/<slice-id>/evidence/`，历史布局见 `evidence/<slice-id>/`）并提交本切片 Evidence Packet/最小证据摘要。`lite` 也不允许 worker 写 `decisions.jsonl`/`events/`。
- 一个任务目录只有一个协调者；同一任务若由另一个 Bot 接手，先确认原协调者已停止处理该 Run，再转移所有权。禁止同一 Run 有两个协调者同时派工。
- 一个协调会话同一时间绑定一个持久 Run，关联一个 `investigation_id`（协议的任务逻辑 ID）。需要并行多个独立任务时，各自开独立协调会话并绑定各自 Run，不在同一协调会话中来回切换。
- Orca 原生 Run/Task/Dispatch 是执行事实的权威来源；`state.yaml` 是 Bot 的业务决策记录，不另造调度系统，也不手工篡改 Orca 完成状态。

## 3. 任务目录（Task Root）

Bot 在派工前确定并下发一个绝对任务根。正式根是 `tasks/<project>/<task>/`；没有项目归属时使用 `tasks/_stable/<task>/`。`task/<...>` 仅是历史/临时兼容路径，不作为推荐规范。任务目录不是公共 Skill 目录；项目根可被 Git 管理，但运行证据按项目规则决定是否纳入 Git，敏感/运行态证据放 `.gitignore` 排除目录。任务根不得位于公共 Skill 目录或 `..` 逃逸路径。

```text
<task-root>/                       # tasks/<project>/<task>/ 或 tasks/_stable/<task>/
  index.md                         # 任务入口（需要时）
  status.md | summary.md           # 进度/总结（按任务需要，可用其一）
  diagnosis.md                     # 诊断结论（排查类任务按需）
  handoff.md                       # 交接上下文（按需）
  evidence.json                    # 机器可读证据索引（按需）
  queries/                         # 查询/SQL 等输入（按需）
  results/                         # 原始结果（按需）
  reports/                         # 面向人的报告（按需）
  evidence/                        # 公共证据聚合/索引（按需）
  state.yaml                       # Bot 的业务状态（监督式任务需要）
  decisions.jsonl                  # Bot 的追加式决策记录（按需）
  events/                          # 事件或可重建元数据（按需）
  operations/                      # 操作意图与回执（按需）
  slices/<slice-id>/               # 按切片组织的证据包与交付（推荐，按需创建）
    evidence/                      # Worker 只写本切片：报告、样本、查询结果
    evidence-packet.yaml           # 本切片 Evidence Packet（Worker 提交，Bot 归档）
    worker-spec.yaml               # 可选：该切片 spec 的只读副本（Bot 写）
    report.md                      # 可选：切片摘要（Bot 汇总或引用 worker 报告）
  workers/<worker-id>/             # 按 worker 组织的运行材料（Bot 写，按需创建）
    spec.yaml                      # 该 worker 的权威 spec/派工契约
    report.md                      # 该 worker 的报告归档
    receipts/                      # 启动、ACK、检查点、停止、完成等回执
  final.md                         # 收口后由 Bot 写入的最终交付与未验项
```

- 上面是**按需创建的推荐结构，不要求所有任务创建全部空文件/目录**；简单任务可以只有任务入口和必要证据，多 worker 任务再展开 `slices/` 与 `workers/`。既有项目工作区常见的 `index.md`、`summary.md`/`status.md`、`diagnosis.md`、`handoff.md`、`evidence.json`、`queries/`、`results/`、`reports/`、`evidence/` 可直接复用。
- 历史多 worker 任务可能使用 `dispatch/w*_spec.md`、`dispatch/launch.sh`、`dispatch/receipts/`；这是仅用于旧任务的可选兼容层，不是新任务强制结构，也不要求或硬编码某个项目专属的启动脚本。
- `state.yaml`：Bot 的业务状态，采用 `../templates/investigation-state.yaml` 的结构。
- `decisions.jsonl`（`lite` 推荐；可选静态 schema 见 `../templates/lite-decision.schema.json`）：Bot 唯一写入的追加式决策记录，不覆盖旧记录；最小字段见 5.6，schema 仅作可选静态辅助，不证明运行时强制。
- `events/`：Bot 写入的 `event_id`/版本去重元数据，可与 `decisions.jsonl` 互相对应；worker 不写。
- `operations/`：派工、改指令、恢复等操作意图与实际回执。
- `slices/<slice-id>/`：切片级工作区。`evidence-packet.yaml` 是本切片 Evidence Packet；`worker-spec.yaml` 是可选的只读 spec 副本；`report.md` 是切片摘要；`evidence/` 仅供 Worker 写本切片原始证据。不同 `slice_id` 不互写。历史项目使用 `evidence/<slice-id>/` 时，可保留该布局并由 Evidence Packet 的 `evidence/<slice-id>/...` 相对路径引用。
- `workers/<worker-id>/`：Worker 级运行材料，由 Bot 写入。`spec.yaml` 是该 worker 的权威派工契约，`report.md` 是报告归档，`receipts/` 存放启动、ACK、停止、完成等原始回执；`state.yaml` 的 `receipt_ref` 可指向 `workers/<worker-id>/receipts/...` 或任务根 `operations/...`。一个 slice 可对应多个 worker，因此 `slices/` 与 `workers/` 是独立维度。
- 每次检查点检查另写一条 coordinator receipt，推荐位于 `workers/<worker-id>/receipts/checkpoint-<receipt-id>.yaml`，结构见 `../templates/coordinator-receipt.yaml`；它是 Bot 的检查记录，不是 Orca 的 API 回执，也不是 Worker 的 `worker_done`。
- **字段兼容**：Evidence Packet 的 `investigation_id` 保留为任务根对应的逻辑任务 ID（沿用 `inv-<slug>` 格式），不是 Orca 的 `task.task_id`；`scope.task_root` 是正式路径字段，历史 `scope.evidence_root` 读取时视为其别名，同时出现时必须一致。

| 产物 | 推荐位置 | 写入/归档者 |
| --- | --- | --- |
| 切片原始证据 | `slices/<slice-id>/evidence/` | Worker（仅本切片；历史可用 `evidence/<slice-id>/`） |
| Evidence Packet | `slices/<slice-id>/evidence-packet.yaml` | Worker 提交，Bot 归档 |
| Worker Spec | `workers/<worker-id>/spec.yaml`（可选只读副本到 `slices/<slice-id>/worker-spec.yaml`） | Bot |
| 切片/Worker 报告 | `workers/<worker-id>/report.md` 或 `slices/<slice-id>/report.md` | Worker 提交，Bot 归档 |
| 操作回执 | `workers/<worker-id>/receipts/` 或 `operations/` | Bot 保存原始回执 |

- `final.md`：收口后由 Bot 写入的最终交付与未验项；已有 `reports/` 惯例时，可由 `reports/final.md` 作为面向人的最终报告。

## 4. Investigation State 与持久化

状态至少包含：`schema_version`、`investigation_id`、Run/协调者引用、递增 `revision`、`status`、`goal`、`acceptance`、`scope`、`budget`、`confirmed_facts`、`hypotheses`、`evidence_gaps`、`workers`（含 `slice_id`/`task_id`/`dispatch_id`/`instruction_version`/`acked_version`/`phase`/`current_checkpoint_id`/`next_checkpoint_due`/`last_checkpoint_receipt_ref`/`receipt_ref`）、`next_action`、`processed_events`、`pending_operations`、停止/等待原因和 `outcome`。模板中的字段是内部协议，不是 Orca API 字段。

写状态时必须遵守：

1. 每个事件处理周期先读最新 `state.yaml`；在调用外部派工或改指令前，先在 `operations/`（或 `workers/<worker-id>/receipts/` 对应的操作记录中）记录操作意图（`operation_id`、预期 `revision`、目标 Task/Dispatch、指令版本、摘要）。
2. 调用 Orca 后保存实际回执和 request ID（如果运行时提供）；拿到结果后才更新 Worker 引用与 `next_action`，并递增 `revision`。
3. `state.yaml` 用同文件系统临时文件 + `rename` 原子替换；`decisions.jsonl` 追加写入。重复事件按 `event_id + slice_id + instruction_version`（或可靠消息 ID / 稳定 `packet_id`）去重，`processed_events` 不重复。
4. Orca 邮件消费与自定义状态写入不是原子事务。若消费后崩溃，必须通过 Run/Task/Dispatch 清单、已存证据、未确认操作和版本支持的消息检查方式核对，不能宣称 exactly-once；恢复后不盲目重派。
5. 创建/发送回执未知时，先按运行时指南核对；支持请求幂等重试时只复用原 request ID 和原参数，不支持时先读状态确认，不用新请求盲目重复。
6. 迟到或重复回报保留作审计；只接纳当前有效切片和指令版本的结果进行验收。旧版本证据若与新问题兼容，只能由 Bot 明确引用并说明限制。
7. `state.yaml` 与 Orca 冲突时，以 Orca 执行状态为准、以原始证据为结论依据，再修复状态；所有恢复和推翻旧决策都留日志。

状态建议使用以下生命周期值：`active`、`waiting_owner`、`waiting_ack`、`blocked`、`closing`、`closed`。`closed` 时必须设置 `outcome` 为 `success`、`partial`、`blocked` 或 `cancelled`；未关闭时 `outcome` 为 `null`。

## 5. 动态监督循环

1. **首次进入**：定义目标、验收、范围、授权和预算；创建或绑定唯一 Run；`full` 写初始 `state.yaml`；`lite` 可只建任务根与 `decisions.jsonl`，不要求完整状态机。
2. **选择下一切片**：优先缩小关键证据缺口；在并发预算内可同时派发独立切片，有依赖的证据顺序执行。
3. **派工**：创建 Task 并采用版本匹配的监督式 dispatch；保存实际 Run/Task/Dispatch ID、指令版本、回执和检查点时间。`worker_done` 是新任务/后续任务，不是复用旧完成事件。
4. **等待事件**：派工后 Bot 结束本轮模型执行，等待 Orca 的 `ask`、`worker_done` 或停止通知唤醒；结束 turn 不等于结束调查。普通 `send/status` 不唤醒、不轮询；收到 `ask` 或 `worker_done` 时回读证据并按 B1/收口检查，不能只在 `worker_done` 汇总，详见 5.2。
5. **核验与重规划**：关键证据到达即可重规划，不必等所有 Worker 完成；`lite` 回读证据并记录 `go/redirect/challenge/stop` 及排除项/剩余缺口/下一行动边界；`full` 按 checkpoint 的 `inspect`/`pass_condition` 写 coordinator receipt 并同步 `state.yaml`，详见 5.4/5.6。没有新有效证据时不要重复同一查询。
6. **收口**：验收通过、预算耗尽、不可恢复阻塞或用户取消时进入收口，按第 9 节处理。

事件与 CLI 的职责边界见 `orca-integration.md`：

- `send` 只作普通通知/新版本指令；**普通 `status/send` 不唤醒协调者，也不算检查点通过**，存储回执不等于已读/已应用。
- `ask` 是真实唤醒动作；`lite` 的 B1/冲突/受阻/到限/拟越界和 `full` 的决策/授权均使用 `ask`，Worker 调用后结束当前 turn 等 `reply`，受影响分支暂停；Bot 在原权限内回答或转 owner。无可靠唤醒时降级短 Task。
- `worker_done` 只表示当前 Dispatch 完成或失败；Bot 必须独立验收，不能等同于用户目标完成。
- `worker-read` 只在必要时有限诊断；`worker-stop` / `worker-release` 后必须核对实际状态；`worker-start --retry-of` 只在确认原尝试无重叠外部动作时使用。

### 5.1 派工前契约（full 硬契约；lite 自然语言最小契约）

- **lite**：派工说明必须写清 `slice_id`、`instruction_version`、待区分解释或未知项、范围/禁止动作/预算/deadline、B1 判据与真实唤醒方式；可自然语言，不强制 YAML/六字段。启动确认是非阻塞范围回显，仅在范围/权限不一致、未知副作用或需要授权时 `ask`。单 slice 只设一个 B1；首条没有区分力的日志只是进度；B1 则用真实 `ask` 后结束本轮等 `reply`，不支持时降级短 Task。
- **full**：`supervised` Worker Spec 必须包含 `checkpoints`（至少一个）；旧 `supervised` 省略 `task_mode` 仍按 full，旧模板/六字段继续有效。简单任务例外写 `task_mode: simple` 且不要求检查点，不得把不确定或高风险任务伪装为 simple/lite。
- **每项至少包含**：`id`、`when`（`event` / `artifact` / `time` 一项或组合）、`inspect`（检查对象）、`pass_condition`、`on_miss`、`next_action`。推荐加 `kind` 标注检查类型。
- **明确区分四类检查**：
  - **启动确认 `startup_confirmation`**：核对 ACK、指令版本、范围、下一检查点与当前安全状态；
  - **阶段产物检查 `stage_artifact`**：关键产物（如 Evidence Packet）落盘后核对可读性、路径、样本量、口径与时间窗；
  - **风险/预算检查 `risk_budget`**：核对预算消耗、授权/安全阻塞、假设被推翻或需要改向的信号；
  - **收口验收 `closure_acceptance`**：收到 `worker_done` 或候选最终产物后由 Bot 独立验收，不能把 Worker 自称完成当成目标完成。
- **派工前必须同时写入**：绝对截止时间（含显式时区）、查询/样本/并发等预算、停止条件、允许/禁止动作、事件上报与 `ask` 暂停条件；不要让 spec 只写“等 worker 完成”。
- **触发原则**：优先事件与产物触发，**不要求固定“每 N 分钟检查”**；`when.time` 只作为绝对截止时间或 stale/stalled 兜底，不得把定时轮询写成硬规则。

完整 full 结构见 `../templates/worker-spec.yaml`，其中至少包含 `worker_started`、`evidence_packet_ready`、`deadline_or_stall` 三类检查点，并可扩展 `risk_budget_guard` 与 `closure_acceptance`；lite 见 `../templates/lite-worker-spec.md`。

### 5.2 事件到达时的检查

事件到达后立即核对对应 checkpoint，不等所有 Worker 完成，也不把事件文本本身当成证据：

| 到达事件 | 立即检查 |
| --- | --- |
| `ask`（lite B1） | Bot 回读证据/路径/样本/时间窗与共同关联键；说明排除项、剩余缺口和下一行动边界；写有理由的 `go/redirect/challenge/stop`（证据不足记 `insufficient`，不机械继续），再 `reply`；去重旧 `event_id + instruction_version` |
| `ask`（full/风险） | 按 checkpoint 核对证据路径、样本、时间口径、是否推翻假设；在原权限内回答，超权限转 owner 并暂停受影响分支，不扩权 |
| `worker_done` | 收口验收：独立核验证据与验收标准，lite 写 `accept/partial/reject`（可抽查），full 写 coordinator receipt；`succeeded` 只表示当前切片完成，不代表用户目标完成 |
| ACK（full） | 启动/改向确认：`instruction_version`、范围、checkpoint plan、下一检查点、是否有未完成外部动作；lite 非阻塞回显不等于强制唤醒 |

到达检查点时，`full` Worker 按现有状态结构提前汇报；`lite` 只在 B1/冲突/受阻/到限/拟越界时用真实 `ask` 结束本轮等待 `reply`。普通 `status/send` 不作为唤醒或通过依据。

### 5.3 无事件时的有限检查与 stale/stalled

禁止高频盲轮询，也禁止把持续读取终端当监督。没有事件时，只允许以下**有限检查**，且每次检查都必须有明确 checkpoint 依据并留下 receipt：

1. 到达 spec 中某个 `when.time`（阶段截止或绝对截止时间）；
2. 到达声明的预算阈值（查询数、样本量、切片数或并发预算）；
3. 一次补偿性状态核对（仅限已声明 `deadline_or_stall` checkpoint，且检查前先确认没有待处理事件）。

若运行环境没有可靠的定时唤醒，不得只在 prompt 中声称“超时自动检查”；应使用短 Task、显式等待或人工恢复，并在 `state.yaml` 中写明等待原因。

**stale 与 stalled 的定义**：

- **stale**：自上次 coordinator receipt 后，没有新的可读产物、结构化状态、ACK、关键发现、`ask` 或 `worker_done`，且已超过该 checkpoint 声明的 `when.time` 或 spec/state 中显式约定的 stale 阈值；
- **stalled**：连续两次有限检查仍 stale，或错过下一检查点/绝对截止时间且没有 `ask`/状态说明，或只有重复空状态而没有新增产物、样本或决策信号。

检查后的动作必须落到以下之一：`send` 纠偏（带递增 `instruction_version`）、补派最小切片、暂停并等待 owner（`ask` / `waiting_owner`）、停止/重试（先核对实际状态，禁止重叠重试）、或收口（`partial` / `blocked` / `cancelled`）。一次 stale 不能证明 Worker 已停止；stalled 后也要按运行时指南核对状态再决定停止、重试或关闭。

### 5.4 Coordinator Receipt 与 Investigation State 同步

每次检查写一条 coordinator receipt（模板 `../templates/coordinator-receipt.yaml`），至少包含：

- `checked_at`（含显式时区的绝对时间）；
- `checkpoint_id` 与可选 `checkpoint_kind`；
- `result`：`pass` / `partial` / `missed` / `blocked` / `contradicted`；
- `evidence_paths`：实际回读的相对证据路径，不能只写事件名；
- `next_action`：检查后的具体动作；
- `observed` 与 `state_revision`：观察摘要和对应的状态版本。

写出 receipt 后，Bot 在同一轮状态更新中原子递增 `state.yaml` 的 `revision`，同步更新对应 worker 的 `current_checkpoint_id`、`next_checkpoint_due`、`last_checkpoint_receipt_ref`、`phase` 与 `next_action`；有方向变化、停止、重试或收口时追加 `decisions.jsonl`。不能只写 receipt 而不更新 state，也不能只改 state 而缺失检查证据。

### 5.5 检查点决策表

| 结果 | 含义 | Coordinator 动作 |
| --- | --- | --- |
| `pass` | 条件满足，证据可回读且口径一致 | 记录 receipt 并同步 state；推进到下一 checkpoint，或仅在独立验收通过后收口 |
| `partial` | 有部分可读产物，但缺口、样本或范围不足 | 保留已得证据；`send` 纠偏补最小缺口，或补派最小切片；不得按完成验收 |
| `missed` | 未产出、超过检查点、缺失路径/字段或条件未达成 | 先做有限状态核对；`send` 纠偏或补派最小切片；必要时停止/重试；不得直接假设 Worker 已停止 |
| `blocked` | 缺权限、环境故障、预算耗尽或需 owner 决策 | 暂停受影响工作；在原权限内缩小切片，超权限则 `ask`/`waiting_owner`；不扩权、不编造结论 |
| `contradicted` | 新证据推翻当前假设或既定方向 | 立即停止受影响方向，记录反证与替代解释，更新假设/缺口，改向或另派最小反证切片 |

### 5.6 `supervised-lite` 决策记录与并发 decision batch

- **唯一写入者**：Bot 只在任务根追加 `decisions.jsonl`（或对应 `events/<event>.json`），Worker 禁止写。`lite` 不要求完整 Investigation State；`full` 继续 Coordinator Receipt/State。
- **最小记录**：`time`、`slice_id`、`instruction_version`、`event_id`、`checkpoint`（如 `evidence_b1`/`closure`）、`evidence_paths`、`decision`（`go|redirect|challenge|stop|accept|partial|reject`）、`reason`、`excluded`、`remaining_gaps`、`next_boundary`。
- **有效判断而非有记录**：Bot 必须回读 `evidence_paths` 对应原始证据，记录排除项、缺口与下一行动边界；只有“有文件/有样本”或只写 `go` 不构成通过。证据不足、冲突或不能改变选择时记 `insufficient` 并选择最小验证、等待独立 B1、改向或停止。`event_id` 可来自真实 Orca message id 或 Bot 捕获的等价事件 ID；不要求 worker 伪造一个不存在的 ID。人工复核可用 `../references/lite-examples.md` 的最低检查表与三个判断对照；**有记录不等于有效判断，静态校验通过不证明判断质量**。
- **可选静态提示**：若记录含 `evidence_read` 且为 `false` 却写 `go`，或 `go` 时 `excluded`/`remaining_gaps` 为空，`validate_lite_decision` 会给出结构矛盾/复核提示；这是可选辅助，不是语义验证，不能证明理由真实、证据支持或主模型已做有效判断。字段齐全但理由空泛仍应人工判 `insufficient` 或补最小对照。
- **去重与版本**：按 `slice_id + instruction_version + event_id` 去重；同一事件不重复触发确认或决策。改向递增 `instruction_version`，旧证据只作历史引用，迟到的旧版本结果不按当前版本验收。
- **并发 decision batch**：多个并发 lite worker 按共同关联键（如任务实例 ID / 请求追踪 ID）与时间窗组成一个 decision batch，一次回读、一次记录多个分支的决定（如 `go(A)`、`stop(B)`）；独立分支互不阻塞。若共享假设、实例标识、时间窗或预算冲突，暂停受影响分支并 `ask`/最小校验，不得先分别 `go` 后拼成伪一致结论。
- **批次字段**：每条记录的 `decision_batch` 含 `batch_id`、共同 `join_key`、`time_window`（含时区）、`slice_ids`（至少两个）和 `isolation: independent|shared_conflict`；同一 `batch_id` 的 `join_key` 与 `time_window` 必须一致，`shared_conflict` 分支不得写 `go`。这是 Bot 侧可选静态记录，不是 Orca 原生批次事件。
- **验收**：`worker_done` 后 Bot 独立抽查/验收并记 `accept|partial|reject`。静态校验通过只表示字段/结构可选辅助，不证明运行时强制或主模型已作出有效判断。

### 5.7 `supervised-lite` 验收与边界

- `worker_done` 只表示当前 Dispatch 结束；Bot 必须回读证据，检查任务实例/分区/时间窗、样本量、**排除项、剩余缺口、下一行动边界**，记录 `accept|partial|reject`，不把“有记录”当“有效判断”。
- `lite` 的 `go` 必须带证据引用、排除项、缺口、下一行动边界和预算内说明；无新证据、冲突、受阻、到限或拟越界时不写空泛 `go`，写 `insufficient` 并按规则 `ask`/停止/降级短 Task。
- 人工复核不是机器判真伪：字段齐全但理由空泛、`evidence_read: false` 仍 `go`、`excluded`/`remaining_gaps` 为空等情况应触发补最小对照或 `insufficient`；可选校验器只能提示结构矛盾，不能验证理由是否真实、证据是否语义支持或模型是否做了有效判断。
- 高风险、写操作、共享/生产写入、删除/重启/对外发送、多源冲突、关键反证或多次改向必须升级 `full` 并使用单独授权；`lite` 不能自动降层。
- 普通 `status/send` 不唤醒、不轮询、不计作 B1/验收通过；静态校验器只是可选离线辅助，不能宣称运行时强制。


## 6. 指令版本与 ACK

- Bot 给活跃 Worker 发改向指令时，必须带 `slice_id`、递增的 `instruction_version`、撤销的旧动作、新范围以及停止/等待条件；是否主动 interrupt 由运行时指南决定，interrupt 可能降级为普通邮件，必须检查回执。
- Worker 在可控检查点读取后应用，并发送包含已应用版本与当前安全状态的 ACK。Bot 收到 ACK 前保持 `waiting_ack`（或相应状态），不按新版要求验收旧结果，不对可能重叠的写操作重复派工。
- 超过约定时间先按官方状态检查/有限诊断规则核对 Worker，再决定等待、停止、恢复或换策略；不要把一次超时直接当成已停止。
- 若运行环境不支持可靠的中途唤醒，降级为短 Task：Worker 完成一个证据包就返回 Bot，由 Bot 重新派发后续 Task。这样仍保持动态闭环，不退回一口气执行到底。
- 已完成 Worker 的深入调查不能假设恢复原会话；随时记录 follow-up 实际回执和新增 ID，重新注入目标、范围与当前证据引用。

## 7. Challenge（反证回合）

Challenge 不是固定每轮，只由证据和风险触发：关键假设开始主导决策、证据矛盾、结论影响大，或连续回合没有新增有效证据。

最小反证任务的流程：

1. 明确要反证的假设、可推翻它的判据和假设边界；
2. 只选最有辨别力的一条独立证据切片，不重做整场调查；
3. 给 Worker 必要上下文，但不把原结论当默认答案；
4. 必要时另派独立 Harness，避免原执行者维护自己的初始判断；
5. 要求返回 Evidence Packet，`finding.status` 只能是 `supports`、`contradicts` 或 `insufficient`。

Bot 写回状态的规则：

- `contradicts`：降低或否决原假设；记录反证引用，重新评估替代解释，必要时改向或补查；不要悄悄删除原假设历史。
- `supports`：提高假设强度，但保留不确定性和适用范围；不要因为一次支持就跳过验收或直接宣布根因。
- `insufficient`：不把“没找到反例”当成“已证实”；继续缩小关键缺口，或记录明确停止理由并收口为相应状态。

## 8. 预算、超时、失败与取消

推荐起点（不是固定规则或 Orca 设置，可按任务调整并在状态中记录）：

| 项 | 起点 |
| --- | --- |
| 并发 | 同一调查最多 2 个独立 Worker |
| 切片预算 | 最多 8 个；简单调查可更少 |
| 无新增有效证据 | 连续 2 个切片后换来源/方法，或部分收口 |
| 单切片失败重试 | 通常 1 次；确定性错误先修原因 |
| 超时 | 每个 Worker 有绝对截止时间和检查点；按复杂度调整 |

- 不因预算临近而编造结论，也不为完成回合数继续消耗；需要明显超出授权时，说明已完成部分、剩余价值和缺口，交给 owner 决策。
- 禁止高频盲轮询或把持续读取终端当正常监督。正常靠事件唤醒；辅助使用有限状态检查和 checkpoint deadline。若没有可靠的定时唤醒机制，使用短回合、显式等待/人工恢复，不只在 prompt 中声称“超时自动检查”。
- 失联、长时间无输出或超时都不能证明 Worker 已停止。先核对状态，必要时按官方指南有限诊断；按官方规则等待、停止、释放或恢复，不使用全局 reset，不关闭无关 terminal。
- 旧 Dispatch 失败且确需重试时，先确认原尝试状态和是否仍有外部操作；读取部分证据，优先续查而非从零开始；使用官方 retry 机制（如 `worker-start --retry-of`，以运行版本为准），禁止重叠重试。
- 用户取消时停止派工、记录取消时间，按实际权限处理活跃 Worker，验证停止结果并保留证据。无法确认停止的 Worker 列为未清理资源，不承诺全部结束。

## 9. 收口与验收

必须区分**执行完成、证据得到、用户目标达成**。

1. 覆盖验收标准中的关键问题；关键路径有可回读证据、正确口径、明确时间窗和一致的任务标识；关键因果结论有必要的反证或独立复核。
2. 每个关键缺口标明已解决、可接受地降级还是阻止结论；没有证据就写未确认，不把查询失败写成空结果。
3. 没有未确认的关键指令、影响验收的待处理事件或无主 Task；对仍在运行的 Worker 决定继续、取消或移交，并验证实际状态。
4. 汇总事实、假设、反证、替代解释、限制和下一步；可以保留“最可能原因”，但不能标作已证实。
5. 由 Bot 写入 `final.md` 与 `outcome`，将 `status` 设为 `closed`；`success` 必须满足验收，`partial` / `blocked` 必须交代缺口与恢复条件，`cancelled` 保留当前进度。
6. 释放已结束且无需复用的 Worker，保存实际清理回执；不为方便清理而影响其他调查或关闭无关 terminal。
7. 最终发布前检查是否含有凭据、token、真实账户或不必要的私密数据；Bot 不直接复制 Worker 的未经核验外部承诺。
