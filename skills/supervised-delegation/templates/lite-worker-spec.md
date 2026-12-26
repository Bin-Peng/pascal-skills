# supervised-lite 派工模板（自然语言即可，不强制完整 YAML/六字段）

> 可选静态辅助：以下字段可自然语言表达，不是运行时强制，也不替代 Orca `ask → reply` 的真实唤醒。不要把普通 `status/send` 或本模板填写当作监督生效的证明。

## 最小派工说明

- `slice_id`: S01
- `instruction_version`: 1
- **问题 / 待区分解释或未知项**：这一片要区分哪两个解释、排除哪个未知项。
- **最小对照**：为区分它们最少需要哪一组查询/样本/对比；首条没有区分力的日志只是进度。
- **范围 / 禁止动作 / 预算 / deadline**：
  - 环境与时间窗（含时区）：
  - 允许动作：
  - 禁止动作：写库、删除、重启、对外发送、越出任务根等（按任务裁剪）
  - 查询或样本预算：
  - 绝对 deadline：
- **B1 判据**：首个能改变后续选择的最小可读证据（支持/推翻假设、区分 A/B，或已确认受阻/空结果并保留失败证据）；产物写到：`slices/S01/evidence/<artifact>`。
- **真实唤醒方式**：B1 到达、预定对照仍无结论、证据冲突、受阻、预算/时间到限或拟越界时，调用真实 `orca orchestration ask`，附证据路径/观察/选项，随后结束当前 turn 等 Bot `reply`；若当前 harness 不能可靠唤醒，降级为短 Task，以 `worker_done` 返回边界。普通进度只写文件/`task-update --note`，不轮询、不靠普通 `status` 唤醒。
- **收口**：完成/无法完成时发送一次 `worker_done`，附证据路径与未决项；Bot 回读并记录 `accept|partial|reject`，不把 `worker_done` 当作用户目标完成。

## 可选的最小结构化形态（仅当任务根采用文件记录时）

```yaml
schema_version: 1
task_mode: supervised-lite
slice_id: S01
instruction_version: 1
question: "Which bounded comparison separates H1 from H2?"
scope:
  environment: "example-test-environment"
  time_window: {start: "2026-01-01T10:00:00+07:00", end: "2026-01-01T10:15:00+07:00", timezone: "+07:00"}
  allowed: [read_only_queries]
  prohibited: [write_database, restart_service, external_send]
  budget: "<= 6 queries; <= 2 sample windows"
b1:
  criterion: "First bounded comparison that distinguishes H1 from H2, or a retained failed/empty query with evidence."
  artifact: "slices/S01/evidence/b1.json"
  wake_method: ask
  event_id: "<actual-ask-message-id>"
deadline: "2026-01-01T10:20:00+07:00"
```

`event_id` 无实际 Orca message id 时可省略于自然语言派工，由 Bot 用真实消息 ID 去重；有结构化记录时建议写明。
