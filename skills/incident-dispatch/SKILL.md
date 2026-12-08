---
name: incident-dispatch
description: 用多个 harness 并行取证的分工协议：把现象拆成三条互不重叠的取证线（网页日志、本机环境、代码调用链），各 worker 只交事实与指针，由一个汇总方出结论。仅在「一个 harness 看不全、要跨 agent 同时取证」时使用，用 `orca orchestration worker-start` 派工。只查一个信息面、或所在项目已自带 incident-* 系列 skill 时不要用本 skill。
metadata:
  requires:
    - orca-cli        # worker-start / 回传报告
  related:
    - model-routing   # 哪类活派给哪条 harness / 哪个模型组
---

# 排查调度（多 harness 取证 + 单点汇总）

> **先确认该不该用**：所在项目已经自带 `incident-*` 系列（orchestrator / log / db / code / …）时，用那套，它对本系统的连接方式和字段更准。本 skill 只管「跨 harness 派工取证」这一层。

## 0. 先看你是谁

- **你是被派出来的 worker**：只做 spec 给你的那一条线，按 §3 交证据包，不要再去派 worker、不要出根因。
- **你是主 agent**：按 §1 派工、按 §4 汇总。

## 0.1 什么时候用、什么时候不用

用：

- 现象跨了至少两个信息面（平台日志 / 本机运行态 / 代码与提交历史），单个 harness 要么看不到，要么只看到一半。
- 结论要能被人复核，而不只是「我觉得是这里」。

**不用**：

- 单一信息面就能查清（只有日志平台，或只有本机进程）。直接派一个 worker，别套协议。
- 还没有明确现象，只是在做「巡检」。那是另一个问题。
- 要动生产、改配置、发消息——协议只管取证，不管处置。

## 1. 分工：三条线，固定 3 个 worker

| 线 | harness 要求 | 只负责 | 交给汇总方的交付 |
| --- | --- | --- | --- |
| 网页 / 日志取证 | 能开带登录态的页面、能连日志与告警平台（Hermes、Pi 等） | 日志平台、告警平台、带登录态的后台页 | 查询语句 + 时间窗 + 关联 id 清单 + 原始片段 |
| 本机 / 环境取证 | 短命令密集、可回滚试错（Pi 等） | 进程、端口、依赖、配置、磁盘、网络 | 命令 + 原始输出 + 时间戳 |
| 代码取证 | 代码能力最强的 harness（Claude Code、Codex 等） | 调用链、改动历史、相关测试 | `file:line` + diff + 测试输出 |

**worker 数固定 3，不因为难就加到 4–5。** 多一条取证线只是多一份自信，不会多一份证据。真要加，先说明它覆盖的是哪条线看不到的面。

每条线的边界必须写进 spec：只取证，不给根因，不改任何东西。

## 2. 派活的判据（单条可用，不依赖 §1）

- **代码深挖** → 代码类 harness（Claude Code / Codex 系）。
- **工具 / 外部系统取证**（日志平台、告警、MCP、需要登录态的后台）→ 能开网页的 harness（Hermes / Pi 系）；别让只擅长读代码的 harness 去开网页查库。
- **环境快查**（依赖、端口、进程、配置）→ 短命令密集、允许试错的 harness（Pi 系）。
- **出结论** → 幻觉率最低的模型族；**别让幻觉率高的模型族出结论**（具体厂商与实测见 `model-routing` skill）。
- **日志 / 长文本** → 先按 traceId / 时间窗收窄再喂，不整段塞；要长窗口用长上下文模型。
- **换模型族必须重测 harness**：同一 harness 跨模型波动可达十几点，别假设上次的结论还在。
- **省成本先减步数**，不是减提示词。

组与 agent 的当前映射、何时覆盖默认组、命令和已知坑，见 `model-routing` skill。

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

## 5. 落地命令（Orca）

```bash
orca orchestration worker-start --agent hermes --item <n> --spec '只在日志平台取证…（贴 §3 格式）'
orca orchestration worker-start --agent pi     --item <n> --spec '只跑本机诊断命令…（贴 §3 格式）'
orca orchestration worker-start --agent claude --item <n> --spec '只读代码定位调用链…（贴 §3 格式）'
```

- 三个 worker 都挂同一个 item，证据回到 item 上，不另建状态文件。
- 回传走 Orca：worker 报告 + `--file` 附件；**不建 `.agent/results` 目录、不建第二个 STATE**（那是通用接力配方，会和 Orca item 变成两套状态权威）。
- 只有排查对象本身带 `.agent/` 协议、且需要跨会话接续时，才套那份配方。

没有 Orca 时：三份 spec 照 §1 写清边界，分别交给三个会话 / 人或 agent 一次跑完，回执按 §3 收，汇总仍是一人。

## 6. 止损

- 每个 worker 最多 3 轮工具循环，无新增证据即收工。
- 连续两次未推进，停止并报告阻塞，不无限重试。
- 单 worker 墙钟上限 10 分钟，超时返回已得证据。

## 7. 用起来之后

本协议**未做 A/B**。补偿措施：

- 前 3 次真实使用逐次留记录：派了几个 worker、各自几条证据、汇总结论能否指到原始数据、墙钟。
- 3 次后回看：命中率没有明显好于「一个强 harness 全包」的话，只保留工具可达性那半（能开网页的那条、能跑本机命令的那条），不做多 harness 汇总。
- RCA 类任务的已知天花板要记住：公开基准上 Medium 任务最好约 25%、Hard 约 10%，失败里多数以「自信的最终答案」收场。任何调度都改不了这个上限，只能减少「本来能查到却没查」。