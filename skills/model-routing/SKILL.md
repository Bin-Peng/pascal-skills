---
name: model-routing
description: magpie 路由组的用法与选组判据。当需要给 worker 指定模型、手动切某个 agent 的模型、判断「这个活该用哪个组/哪条 harness」，或某个 agent 明显变慢变笨要排查路由时使用。组与 agent 的当前映射要现查、覆盖默认组的时机、命令、以及五个已知坑都在这里。
metadata:
  requires:
    - magpie            # 路由组本体；`magpie groups` / `magpie ls` 现查
  related:
    - incident-dispatch # 排查类任务的分工判据，本 skill §2 不重复
---

# magpie 路由组：选哪个

> 事实来源：`magpie groups` / `magpie ls` / `magpie visible`（每次现查，别凭记忆）。
> 最后核对：2026-12-08，magpie 0.1.5560（组定义与成员会变，下表只是当时的快照）。
> 适用范围：本机任何接在 magpie 上的 harness（claude / codex / hermes / dsh / pi / opencode / agy / antigravity / vscode / zcode 等）。`magpie ls` 里 model 为「provider —」的 agent 没接 magpie，用不了组。

先确认请求针对哪一个客户端、profile、会话或 worker：区分客户端默认、会话覆盖、路由组首选和实际服务模型。缺少请求级记录时，最终命中成员写「未核实」，不要凭组定义倒推。只问选型或排查时，只读观察、不落更改。

## 1. 组的分工

组成员与挂载关系都是本机状态，用命令现查；这里只留每组的**用途**，那是不变的部分。

| 组 | 用途 | 什么时候用 |
| --- | --- | --- |
| `group/coding` | 日常编码默认组 | 写代码、改文件，绝大多数任务的首选 |
| `group/tools` | 工具调用为主 | 要开网页、连 MCP、跑外部系统取证 |
| `group/fast` | 快而省 | 纯机械改造（改名、格式化、粘模板、批量替换） |
| `group/reason` | 硬推理，首字慢（十几秒级） | 架构取舍、疑难根因、形式化推导；别用在交互式小任务 |
| `group/long` | 长输入（≥400k 自动切长上下文成员） | 整库扫描、长日志、超大文档 |
| `group/vision` | 图像输入 | 看图、截图分析 |
| `group/trial` | 试用新模型 | 手动挑，**不给任何 agent 设默认** |
| 单成员组（按模型族分） | 指定某个模型族 | 需要明确族别时 |
| 备份组 | 手动备份路径 | 保留不删 |

查当前状态：

```bash
magpie groups      # 每个组当前的成员顺序、levels、context
magpie ls          # 每个 agent 现在挂在哪个组
magpie visible     # 每个 agent 的模型可见范围
```

**选组的基本套路**：各组第一成员通常同一档便宜模型，所以默认不用纠结，差别只在**回落给谁**——回落给强模型的是「难活组」，回落给快模型的是「快活组」。换机 / 换配置后先跑一遍上面三条命令，别按快照认。

组名以现场列表为准；不要把自动生成的 `auto/*` 名称写进持久配置（它们是自动派生物，重扫会变）。组上限（`context` / `levels`）未必对每个成员都成立，逐成员核。

## 2. 什么时候要覆盖默认组

只在下面几种情况指定 `--model group/<x>`，其余交给 agent 自己的默认组：

- **要长输入**（>200k 的文档、整库扫描、长日志）：`group/long`。别把几百 k 喂给快组，主成员扛得住但回落那次会崩。
- **要图像**：`group/vision`。
- **要硬推理且不怕慢**（架构取舍、疑难根因、形式化推导）：`group/reason`。
- **纯机械**（改名、格式化、粘模板、批量替换）：`group/fast`。省钱省时，别为这种活烧强模型。
- **试用新模型**：`group/trial`，手动挑，**不给任何 agent 设默认**。
- 取证 / 排查类任务的分工判据看 `incident-dispatch` skill §2，不在这里重复。

## 3. 命令

**不依赖 Orca 的用法**（任何接在 magpie 上的 harness 都适用）：组的 id 就是模型 id，直接当模型名传进去，或在 agent 自己的模型选择器里挑「coding / tools / … · routing group」那一项。

```bash
# 任何接在 magpie 上的 agent：临时/永久改它的组
magpie claude group/tools     # 写进 ~/.claude/settings.json
magpie hermes group/tools     # 写进 ~/.hermes/config.yaml（多档：profile:xxx / aux:xxx）
magpie dsh group/coding
magpie <agent> group/<x>      # agent 名看 magpie ls
```

**在 Orca 里派 worker 时**（worker 跑完就退出，不污染 agent 默认值）：

```bash
orca orchestration worker-start --agent pi --model group/reason --item <n> --spec '...'

# 临时改某个 agent 的默认组
magpie pi group/reason
magpie claude group/tools          # 可能写成 group/tools[1m] 这种带后缀的形式

# 一条命令切回迁移前的整套 agent 设置
magpie use <之前 save 过的快照名>

# 组定义退回（profile 不含组！见坑 1）
cp ~/backups/magpie-providers-<日期>.json ~/.config/magpie/providers.json
```

## 4. 五个已知坑（都踩过）

1. **`magpie save/use` 只存 agent 设置，不含组定义。** 回滚组要拷 `providers.json`。改组之前先备份它。
2. **组的 `levels` 默认是各成员的交集。** 交集窄的组只给 agent 提供那一档，要 high 会被静默降级、不报错。新建组时一律
   `magpie group set <id> levels=low,medium,high,xhigh,max`（`ultra` 不是 magpie 档位）。
3. **`context` 默认是最大成员。** 组里第一个成员上下文只有 512k 时，要把 context 显式降下来，否则对外报 1M 是假的。
4. **`magpie visible <agent> <group/x>` 不是「让它看见这个组」**，是按 family 名过滤，会把该 agent 的可见列表清空。原状态是「只显示点选过的」用 `magpie visible <agent> all` 放开，或在 Agents 页点选。
5. **探活别把 `max_tokens` 压到 16**：reasoning tokens 会把它吃光，响应看着是空的，像故障。至少 64。

## 5. 排查「某个 agent 变慢/变笨」的顺序

1. `magpie <agent>` → 它现在在哪个组；和上次核对的值不一样，就是有人改过。
2. `magpie groups` → 那个组的第一成员是否可用（`not served: provider off` 表示该提供商关着，回落就会换人）。
3. `magpie visible` → 若是「only models picked」，新建的组不会被它看见，选择器里也换不过去。
4. 旧会话读不到新设置：Hermes / Antigravity / DSH 都要重启会话或客户端；Claude Code、Pi 的新会话才生效。
5. 都不是，再看 `~/.config/magpie/usage.jsonl` 里那个 agent 的错误率与首字（口径：status≥400 计失败，排除 499 与 status 0）。

固定任务、窗口和 profile 再看：首字、总耗时、重试次数、输入量和**实际回退到哪个成员**。取消、无状态（session 丢失）和上游失败分开计数，别合并成一个「变慢」；空响应先查推理与输出预算（见坑 5）。

## 6. 别做的事

- 别给 `trial` 设默认组：试用的那几个样本极少。
- 别动 Claude Code 的 `haiku` 字段：它当前可能是 Claude Code 自己的、不在 magpie 上，改它会把 Orca 的 Claude 一并从 magpie 摘掉。
- **观察期内别手动改 magpie 配置做「试试」**：分组埋点要归因，改动会让数据失去意义。试组用 `--model` 或 `group/trial`，不动默认值。
- 改动前先记旧值与恢复方法：路由组与客户端设置分开备份，`save/use` 不覆盖组定义。改完用新会话 + 无敏感数据的小样例验一遍，报告默认值、临时覆盖、实测结果与未验项；失败只回滚本次改的字段。