# Coordinator Protocol（Bot 监督与验收协议）

Bot 是协调者、目标所有者和最终验收者；Harness 是当前切片的执行者。本协议规定 Bot 如何维护状态、消费事件、做 Challenge、恢复和收口。Orca CLI 的精确语义以运行时官方 `orchestration` Skill 为准，见 `orca-integration.md`。

## 1. 入口与简单任务硬边界

进入监督式循环前先判断任务是否满足简单任务例外：

- **确定性**：目标、范围、验收标准已明确；
- **单步**：可直接完成，或一次读取/复现/确定性修改即可验收；
- **无需根据中间证据改变方向**：没有多源证据冲突、关键假设变化、持续采集或中途决策。

三项同时满足时继续直接处理或一次性委派，不创建 Investigation State，不安排 Challenge，也不套用 Evidence Packet 全流程。任一项不满足，或执行中出现不确定性、范围变化、多源依赖、关键假设需要验证，才进入监督式循环。

## 2. 单一协调者与单一写入者

- **Bot 是 Investigation State 的唯一写入者**。Bot 写 `state.yaml`、`decisions.jsonl`、`operations/`；Harness 只写自己的 `evidence/<slice-id>/` 并提交 Evidence Packet。
- 一个调查目录只有一个协调者；同一调查若由另一个 Bot 接手，先确认原协调者已停止处理该 Run，再转移所有权。禁止同一 Run 有两个协调者同时派工。
- 一个协调会话同一时间绑定一个持久 Run，关联一个 `investigation_id`。需要并行多个独立调查时，各自开独立协调会话并绑定各自 Run，不在同一协调会话中来回切换。
- Orca 原生 Run/Task/Dispatch 是执行事实的权威来源；`state.yaml` 是 Bot 的业务决策记录，不另造调度系统，也不手工篡改 Orca 完成状态。

## 3. 调查目录

Bot 在派工前确定并下发一个绝对共享调查根；同机试点可选 `~/.orca/bots/<bot>/investigations/<investigation-id>/`，或项目工作区中被 `.gitignore` 排除的目录。不得放在公共 Skill 目录或会被提交的仓库文件；含敏感数据时不写入公开 Git。

```text
<investigation-root>/
  state.yaml
  decisions.jsonl
  events/
  operations/
  evidence/<slice-id>/
  final.md
```

- `state.yaml`：Bot 的业务状态，采用 `../templates/investigation-state.yaml` 的结构。
- `decisions.jsonl`：追加式决策与改向记录，不覆盖旧记录。
- `events/`：事件或可重建的消息元数据。
- `operations/`：派工、改指令、恢复等操作意图与实际回执。
- `evidence/<slice-id>/`：Worker 独立证据目录；不同切片不互写。
- `final.md`：收口后由 Bot 写入的最终交付与未验项。

## 4. Investigation State 与持久化

状态至少包含：`schema_version`、`investigation_id`、Run/协调者引用、递增 `revision`、`status`、`goal`、`acceptance`、`scope`、`budget`、`confirmed_facts`、`hypotheses`、`evidence_gaps`、`workers`（含 `slice_id`/`task_id`/`dispatch_id`/`instruction_version`/`acked_version`/`phase`/`receipt_ref`）、`next_action`、`processed_events`、`pending_operations`、停止/等待原因和 `outcome`。模板中的字段是内部协议，不是 Orca API 字段。

写状态时必须遵守：

1. 每个事件处理周期先读最新 `state.yaml`；在调用外部派工或改指令前，先在 `operations/` 记录操作意图（`operation_id`、预期 `revision`、目标 Task/Dispatch、指令版本、摘要）。
2. 调用 Orca 后保存实际回执和 request ID（如果运行时提供）；拿到结果后才更新 Worker 引用与 `next_action`，并递增 `revision`。
3. `state.yaml` 用同文件系统临时文件 + `rename` 原子替换；`decisions.jsonl` 追加写入。重复事件按可靠消息 ID 或稳定 `packet_id` 去重，`processed_events` 不重复。
4. Orca 邮件消费与自定义状态写入不是原子事务。若消费后崩溃，必须通过 Run/Task/Dispatch 清单、已存证据、未确认操作和版本支持的消息检查方式核对，不能宣称 exactly-once；恢复后不盲目重派。
5. 创建/发送回执未知时，先按运行时指南核对；支持请求幂等重试时只复用原 request ID 和原参数，不支持时先读状态确认，不用新请求盲目重复。
6. 迟到或重复回报保留作审计；只接纳当前有效切片和指令版本的结果进行验收。旧版本证据若与新问题兼容，只能由 Bot 明确引用并说明限制。
7. `state.yaml` 与 Orca 冲突时，以 Orca 执行状态为准、以原始证据为结论依据，再修复状态；所有恢复和推翻旧决策都留日志。

状态建议使用以下生命周期值：`active`、`waiting_owner`、`waiting_ack`、`blocked`、`closing`、`closed`。`closed` 时必须设置 `outcome` 为 `success`、`partial`、`blocked` 或 `cancelled`；未关闭时 `outcome` 为 `null`。

## 5. 动态监督循环

1. **首次进入**：定义目标、验收、范围、授权和预算；创建或绑定唯一 Run；写初始 `state.yaml`。
2. **选择下一切片**：优先缩小关键证据缺口；在并发预算内可同时派发独立切片，有依赖的证据顺序执行。
3. **派工**：创建 Task 并采用版本匹配的监督式 dispatch；保存实际 Run/Task/Dispatch ID、指令版本、回执和检查点时间。`worker_done` 是新任务/后续任务，不是复用旧完成事件。
4. **等待事件**：派工后 Bot 结束本轮模型执行，等待 Orca 的报告、提问或停止通知唤醒；结束 turn 不等于结束调查。收到 inbox 提示时按运行时指南排空当前可处理消息。
5. **核验与重规划**：关键证据到达即可重规划，不必等所有 Worker 完成；读取证据路径、样本量、时间口径和复现步骤，更新事实/假设/缺口。没有新有效证据时不要重复同一查询。
6. **收口**：验收通过、预算耗尽、不可恢复阻塞或用户取消时进入收口，按第 9 节处理。

事件与 CLI 的职责边界见 `orca-integration.md`：

- `send` 用于关键发现、阶段汇报或下发新指令；存储回执不等于已读或已应用。
- `ask` 用于需要决策/授权的事项；Worker 对受影响工作暂停，Bot 在原权限内回答或转 owner。
- `worker_done` 只表示当前 Dispatch 完成或失败；Bot 必须独立验收，不能等同于用户目标完成。
- `worker-read` 只在必要时有限诊断；`worker-stop` / `worker-release` 后必须核对实际状态；`worker-start --retry-of` 只在确认原尝试无重叠外部动作时使用。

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

1. 覆盖验收标准中的关键问题；关键路径有可读证据、正确口径和明确时间窗；关键因果结论有必要的反证或独立复核。
2. 每个关键缺口标明已解决、可接受地降级还是阻止结论；没有证据就写未确认，不把查询失败写成空结果。
3. 没有未确认的关键指令、影响验收的待处理事件或无主 Task；对仍在运行的 Worker 决定继续、取消或移交，并验证实际状态。
4. 汇总事实、假设、反证、替代解释、限制和下一步；可以保留“最可能原因”，但不能标作已证实。
5. 由 Bot 写入 `final.md` 与 `outcome`，将 `status` 设为 `closed`；`success` 必须满足验收，`partial` / `blocked` 必须交代缺口与恢复条件，`cancelled` 保留当前进度。
6. 释放已结束且无需复用的 Worker，保存实际清理回执；不为方便清理而影响其他调查或关闭无关 terminal。
7. 最终发布前检查是否含有凭据、token、真实账户或不必要的私密数据；Bot 不直接复制 Worker 的未经核验外部承诺。
