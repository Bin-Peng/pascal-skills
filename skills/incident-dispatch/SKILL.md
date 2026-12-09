---
name: incident-dispatch
description: 多源取证默认使用的多 harness 并行分工协议：现象跨两个以上信息面、或同一面有多个独立条目时，主 agent 先用 Orca 并行派工；每个 worker 只交事实与指针，再调用项目已有的 incident-* 流程完成本系统查询，最后由一个汇总方出结论。单一信息面、巡检或处置动作不用本 skill。
metadata:
  requires:
    - orca-cli        # worker-start / 回传报告
  related:
    - model-routing   # 哪类活派给哪条 harness / 哪个模型组
---

# 排查调度（多 harness 取证 + 单点汇总）

> **与项目 incident-* 的关系是两层，不是二选一**：本 skill 负责外层「分几路、派给谁、怎么汇总」；项目自带的 `incident-orchestrator` / `incident-log` / `incident-db` / `incident-code` 负责内层「在这个系统里怎么查」。多源任务先按本 skill 派工，每个 worker 再调用对应的项目 skill。项目 skill 对连接方式、字段和边界的规定优先，本 skill 不复制它们。

## 0. 先看你是谁

- **你是被派出来的 worker**：只做 spec 给你的那一条线，按 §3 交证据包，不要再去派 worker、不要出根因。
- **你是主 agent**：按 §1 派工、按 §4 汇总。

## 0.1 什么时候用、什么时候不用

用：

- 现象跨了至少两个信息面（平台日志 / 本机运行态 / 代码与提交历史），单个 harness 要么看不到，要么只看到一半。
- 结论要能被人复核，而不只是「我觉得是这里」。
- 任务本身是横向排序或对账（同一时间窗的作业耗时排名、慢 SQL 归因、成本拆分），数据源天然分散。
- 同一取数面内有多个互相独立的横向条目（N 个慢作业、多台机器、多个仓），每个条目用同一套方法过一遍。
- 预计要串行跑十几次查询才能凑齐结果；到这个步数说明取证面本来就宽，默认分发，不要一个人从头查到尾。

**多源取证默认分发，这是默认工作方式，不是优化选项。** 主 agent 先按信息面拆任务，再并行派工；不要串行查完三个面之后才补派。自查信号：同一轮已经连查三个以上取数面，立即停下，把已得事实写进每份 spec 的「已知事实」段后改为派工。

**同一个通道里反复试错语法，是最强的分发信号。** 连续两三轮在同一种查询语法或字段名上被打回，说明每条线的学习成本要各自付一遍；分发后每个 worker 自己承担一次，汇总方只付一次汇总成本。

**不用**：

- 单一信息面就能查清（只有日志平台，或只有本机进程）。直接派一个 worker，别套协议。
- 还没有明确现象，只是在做「巡检」。那是另一个问题。
- 要动生产、改配置、发消息——协议只管取证，不管处置。

## 1. 分工：三条线，固定 3 个 worker

| 线 | harness 要求 | 只负责 | 交给汇总方的交付 |
| --- | --- | --- | --- |
| 网页 / 日志取证 | 已配置浏览器或登录态连接、能连日志与告警平台的 harness（按现场 MCP/连接清单现查） | 日志平台、告警平台、带登录态的后台页 | 查询语句 + 时间窗 + 关联 id 清单 + 原始片段 |
| 本机 / 环境取证 | 短命令密集、可回滚试错（Pi 等） | 进程、端口、依赖、配置、磁盘、网络 | 命令 + 原始输出 + 时间戳 |
| 代码取证 | 代码能力最强的 harness（Claude Code、Codex 等） | 调用链、改动历史、相关测试 | `file:line` + diff + 测试输出 |

**默认三条线，按任务裁剪；只有确实没有该信息面时才省掉一线。** worker 数不因为任务难就加到 4–5。多一条取证线只是多一份自信，不会多一份证据。

每条线的边界必须写进 spec：只取证，不给根因，不改任何东西。worker 必须调用项目已有的对应 `incident-*` skill；项目没有该流程时，才按本 skill 的通用判据执行。

**同一面横向多条目是例外**：多条任务共享一个取数面、彼此无依赖时，可以按条目分派同一 harness 多次，必要时扩到 4 个。先派一个能力盘点型 worker 确认该面到底能取到什么（索引、SQL 日志、字段名），它的结论决定其余 worker 的证据强度；能力不够时，其余结果只能标「推断」，不能标「证实」。

## 2. 派活的判据（单条可用，不依赖 §1）

- **代码深挖** → 代码类 harness（Claude Code / Codex 系）。
- **工具 / 外部系统取证**（日志平台、告警、MCP、需要登录态的后台）→ 先查连接，再选 harness：谁已配置对应浏览器、数据库或日志平台的 MCP，就派给谁。不要把「工具榜分数」当成连接能力；没有连接，分数再高也做不了。
- **环境快查**（依赖、端口、进程、配置）→ 短命令密集、允许试错的 harness（Pi 系）。
- **出结论** → 幻觉率最低的模型族；**别让幻觉率高的模型族出结论**（具体厂商与实测见 `model-routing` skill）。
- **日志 / 长文本** → 先按 traceId / 时间窗收窄再喂，不整段塞；要长窗口用长上下文模型。
- **换模型族必须重测 harness**：同一 harness 跨模型波动可达十几点，别假设上次的结论还在。
- **省成本先减步数**，不是减提示词。

组与 agent 的当前映射、何时覆盖默认组、命令和已知坑，见 `model-routing` skill。项目已有的 `incident-*` skill 优先规定本系统的查询方法与边界。

打折扣：工具类榜单每格只有 29–30 题，1–2 题差不是结论；榜单口径不同，跨表不可直接比；用时先重查。

## 3. 证据包格式（worker 必须照此返回）

```yaml
claim: "消费者 14:03 起 502 激增"
evidence:
  - type: log            # log | metric | code | config | sql | commit
    source: kibana       # 具体平台名
    query: "service:consumer AND status:502"
    window: "2026-12-08T14:00+07 ~ 14:10+07"
    trace_ids: [abc123, def456]
    count: 1284
    raw_excerpt: "…"
  - type: code
    file: src/consumer/handler.go
    line: 142
    commit: 9f3c2a1
confidence: medium        # low | medium | high
open_questions: ["是否与 14:00 的发布有关，需比对 release 记录"]
```

硬要求：

- 每条 evidence 必须能被人按 query / file:line 重新取到；取不到的写进 `open_questions`，不要包装成证据。
- `raw_excerpt` 只放最小可核对片段，不要整段日志。
- `confidence` 是这条 claim 的证据强度，不是 worker 的语气强度。

## 4. 汇总（一个人做，不投票）

1. **worker 不给根因判断，只给事实与指针。**
2. 汇总方每条结论必须引用至少一条证据指针；引不出就不写。
3. **禁止多 harness 各自出结论后投票**——同一批模型的幻觉是相关的，投票只会放大自信。
4. **证据不足时写「未定」是合法结论。** 不因为要交差就补一个根因；把缺哪条证据、怎么补写清楚。
5. 汇总输入是证据包摘要，不是 worker 的散文。
6. 出结论前过项目既有的校验（如 `incident-validator` 一类）；汇总结果落到项目的 LOG / STATE 或对应 issue / item 上。

## 5. Orca 落地

先确认三件事，否则 worker 会起不来或起错地方：

1. **spec 写文件，用 `--spec-file`**，不要内联长文本。
2. **`--worktree` 指向项目工作区**，不是 bot 自己的 folder 家目录。用 `orca worktree ps --since 7d` 找到项目对应的 `id:<repoId>::<项目绝对路径>`，原样传递。
3. **`--name` 只属于 `new-child` / `new-top-level`**；配已有 worktree 或 `current` 会报 Creation/setup 参数错误。

最小可用命令：

```bash
ORCA="${ORCA_CLI_COMMAND:-orca}"
$ORCA orchestration worker-start --environment local \
  --spec-file dispatch/w1.md --worktree 'id:<repoId>::<项目绝对路径>' \
  --task-title '日志侧取证' --agent hermes
```

并行拉起三条线，每条 receipt 单独落盘：

```bash
d=dispatch/receipts; mkdir -p "$d"
$ORCA orchestration worker-start --environment local --spec-file dispatch/w1.md \
  --worktree "$WT" --task-title '日志侧取证' --agent hermes >"$d/w1.out" 2>"$d/w1.err" & p1=$!
$ORCA orchestration worker-start --environment local --spec-file dispatch/w2.md \
  --worktree "$WT" --task-title '环境侧取证' --agent pi     >"$d/w2.out" 2>"$d/w2.err" & p2=$!
$ORCA orchestration worker-start --environment local --spec-file dispatch/w3.md \
  --worktree "$WT" --task-title '代码侧取证' --agent claude >"$d/w3.out" 2>"$d/w3.err" & p3=$!
for p in $p1 $p2 $p3; do wait "$p"; echo "worker $p exit $?"; done
```

读 receipt 的规则：

- 失败先看 `.err` 原文，按报错改 flag，不要盲目重试同一串参数。
- `state=ready` 且有 `dispatchId=` 才算启动。收到「Orca wakes you when workers report」就结束本轮等唤醒，不轮询 terminal。
- `--agent hermes` 在某些 bot home 下可能回落为 terminal 模式；receipt 的 `modeDetail` 会说明，这是降级不是失败。
- 在 Orca bot 的 item 场景下，每个 worker 都加 `--item <n>`；独立排查没有 item 时可省，不要为了凑参数另建状态文件。
- 回传走 Orca worker 报告与 `--file`；不建 `.agent/results` 目录、不建第二个 STATE。
- 只有排查对象本身带 `.agent/` 协议且需要跨会话接续时，才套该项目的接力协议。

### spec 必须包含

- **已知事实段**：已查实的实例 ID、时间窗、行数、字段单位、库表名，原样写进每份 spec，注明「可直接用，不必重查」。
- **已知坑段**：通道的已知失败模式、时间字段格式、schema 要求、禁用通道，以及汇总方已踩过的语法错。worker 只读 spec，不写它会再撞一次。
- **基础数据表**：横向多条目时列出每条目的主键、机器/线程、耗时、行数、重试次数，让 worker 自己能看出反例。
- **编号问题清单**：5–8 条必须回答的问题，每条要求附实际数据行，避免交回不可核验的散文。
- **只读边界与自检命令**：例如要求结束时 `git status --porcelain` 为 0。

## 6. 止损

- 每个 worker 最多 3 轮工具循环，无新增证据即收工。
- 连续两次未推进，停止并报告阻塞，不无限重试。
- 单 worker 墙钟上限 10 分钟，超时返回已得证据。

## 7. 用起来之后

本协议未做 A/B，按小范围上线后的真实使用复核：

- 前 3 次真实使用逐次留记录：派了几个 worker、各自几条证据、汇总结论能否指到原始数据、墙钟。
- 3 次后回看：命中率没有明显好于「一个强 harness 全包」的话，只保留工具可达性那半（能开网页的那条、能跑本机命令的那条），不做多 harness 汇总。
- RCA 类任务的已知天花板要记住：公开基准上 Medium 任务最好约 25%、Hard 约 10%，失败里多数以「自信的最终答案」收场。任何调度都改不了这个上限，只能减少「本来能查到却没查」。