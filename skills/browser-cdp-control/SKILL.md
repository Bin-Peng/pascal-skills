---
name: browser-cdp-control
description: "Use when driving web pages via CDP (Kibana, Grafana, admin consoles): connect + page actions only. 只管连接与页面动作；页面专属查询语言/选择器属于各自场景技能，内网桥接属于环境技能。"
version: 0.4.0
platforms: [macos, linux]
author: Local
license: MIT
metadata:
  tags: [cdp, browser, chrome, automation, transport-agnostic, vmci, batch]
  related_skills: [browser-exec-playbook]
---

# 浏览器 CDP 控制（与页面无关）

只管「连上浏览器、在页面里执行动作」。日志平台的 KQL、监控面板、管控端菜单，都放在各自任务的技能里。

传输层共五种（`--transport`）：`http`（本机调试端口）、`vm`（外部 bridge driver 模块）、
`ego-lite-vm`（Windows guest 内的 ego lite，走 VMCI）、`browser-use` / `browser-use-vm`
（官方 Browser Use CLI/daemon，本机或 guest）。`scripts/` 内各适配器只读依赖环境变量，
**不含任何具体站点**；接入新环境 = 设环境变量或给 `--driver`，不改代码。

## 环境变量（归档版全部显式化）

| 变量 | 作用 | 缺省 |
|---|---|---|
| `BROWSER_CDP_URL` | http 传输的 CDP 端点 | 自动探测 `DevToolsActivePort` → `127.0.0.1:9222` |
| `BROWSER_VM_DRIVER` | vm 传输的 bridge driver 模块路径 | 空（归档版**无内置默认**，必须显式给） |
| `VM_SH` | VMCI 桥脚本（`run` / `cmd` 两个子命令） | `~/.agents/skills/<vm-guest-bridge>/scripts/vm.sh` 占位 |
| `EGO_GUEST_EXE` | guest 内 ego-browser.exe 路径 | `<vendor>` 占位，必须显式设 |
| `EGO_ALLOWED_HOSTS` | 导航白名单（逗号分隔） | 空 = 普通导航不过滤；`EGO_ENTRY_URL` 自动导航要求非空且命中 |
| `EGO_SPACE` | ego task space 默认名 | `generic-egoweb` |
| `EGO_ENTRY_URL` | 空间无 http 标签页时的入口页（`targets`/`evaluate` 恢复共用） | **空 = 永不自动导航**（防惊讶式翻页）；设置后 host 必须命中非空 `EGO_ALLOWED_HOSTS`，否则 fail closed |
| `EGO_ADAPTER_DIR` | ego_web.py 加载适配器的目录 | 本技能 `scripts/` |
| `BU_ALLOWED_HOSTS` / `BU_GUEST_DIR` | browser-use-vm 白名单 / guest 部署目录 | 空 / `browser-use-local` |

## Browser Use 查询适配

需要长会话、登录态复用且能接受 daemon 常驻时用 Browser Use 传输；两者实际执行官方
Browser Use CLI，由其 daemon 维持连接。适配器在 `scripts/browser_use_transport.py` /
`scripts/browser_use_vm.py`（guest 侧需要预先部署固定 runtime，脚本 fail closed，不会拉新
Chromium 顶掉登录态）。**下文 `http` / `vm`、常驻桥和自建标签约定只用于旧脚本兼容与回归，
不代表 Browser Use 的实现；Browser Use 自建标签按其官方 `new_tab` / `close_tab` 约定，
不要套用旧 bridge 的 `background` 限制。** 新适配器拒绝隐式首标签选择，必须明确 `target-id`
或唯一的 `url-match`。

```bash
D=<skill_dir>/scripts
python3 $D/cdp.py targets --transport browser-use
python3 $D/cdp.py info --transport browser-use-vm --target-id '<targetId>'
# 独立命令打开 / 清理同一 agent 标签：已登记的 targetId 跨进程有效
python3 $D/cdp.py open  --transport browser-use-vm --url 'https://<your-app-host>/app/home'
python3 $D/cdp.py close --transport browser-use-vm --target-id '<上一步返回的targetId>'
```

自建标签归属登记在运行主机的用户私有 `~/.local/state/browser-use-owned-tabs/<daemon>/`；
关闭时校验目标 ID 与 daemon PID，即使本任务标签跳转到原站点以外，仍仅允许关闭该登记目标。
daemon 重启导致 PID 变化时拒绝自动关闭，以免误关新会话；这类遗留需先人工核对。
适配器单次页面 fetch 最多 45 秒，Browser Use 页面/CDP 单步最多等 30 秒、等待页面 Promise
的单步最多 75 秒，所有步骤共享一次调用的单调截止时间并保留清理预算；超时或结果未知不可
当零命中，也不能对可能已执行的提交动作盲目重试。

## When to Use

- 要用真实浏览器访问需要登录态的页面：日志平台/Discover、监控面板、管控端、内部工单系统。
- 页面数据靠 API 拿不到，只能读渲染后的 DOM，或需要在页面上点击/填表/导出。
- 目标环境只能从 Windows VM 的浏览器访问（配合 vm / ego-lite-vm / browser-use-vm 传输）。

不适用：纯 HTTP 接口能拿到数据的场景（直接用接口，不要绕浏览器）。

## 四条铁律

1. **优先共享用户当前开着的浏览器，不另起实例、不复制 profile。**
   用户日常 Chrome 用 `chrome://inspect/#remote-debugging` 打开开关后，会在 profile 目录写
   `DevToolsActivePort`；`cdp.py` / `chrome_session.py` 默认自动探测这个文件。登录态、书签、
   窗口全都不动。
2. **只有明确要一次性隔离环境时才 `--isolated`。**
   隔离实例**没有登录态**，通常只会把任务卡在登录页，接着就会诱使人去点 Guest 登录。
   端点探测不到是常态（开关只对当次进程有效，Chrome 重启即失效），**不可达 ≠ 需要新实例**。
3. **遇到登录页 / 授权弹窗就停下问用户。**
   不点 “Continue as Guest”、不填凭据、不重启浏览器、不改系统 DNS。授权类弹窗由用户点「允许」，
   助手只负责重新发起。
4. **内网域名解析异常用实例级参数解决，不动全局。**
   Clash/TUN 的 Fake-IP 会把内网域名解析成 `198.18.x.x`，表现为页面停在 `about:blank` 或证书错。
   用 `--arg '--host-resolver-rules=MAP host <真实IP>'` 只影响本次实例。

5. **默认自己开标签，用完自己关；不要长期占用用户正在看的标签。**
   共用用户那个标签的唯一理由是省一次导航，代价是把 agent 的动作和人的动作混在同一个
   `targetId` 上——一旦要防「覆盖用户现场」，就得给每次求值套状态检查、可信事件监测、
   暂停/恢复，复杂度远超它省下的时间。
   自己开的标签归 agent 所有，可以放心直接操作。**前提是能可靠回收**，做法见下节。

## 自建标签的回收：命名登记表（不是原生分组）

**CDP 没有标签分组能力，别再试着建 Chrome 原生 tab group。** 已实测确认这条路不可行。

用 `Target.createTarget` 自己开标签时，按下面三条做，否则会漏关或误关：

1. **参数只传 `{url}`。不要传 `background: true`** —— 后台创建的 target 停在 `about:blank`
   且不导航，就绪轮询只会等到超时。前台创建才会真正 commit 导航。
2. **在 run-dir 里维护一张登记表**（JSON：`targetId` → 用途 + 创建时间）。回收时只关登记表里的
   id，绝不按标题模糊匹配（用户可能开着同名页面）。
3. **回收放在 `finally`**，任务异常退出也要关。用 `Target.closeTarget` 逐条关，关完从登记表删除。
   脚本中途崩溃时，下次启动先读登记表把残留清掉。

这套「自建标签 + 登记表回收」是 CDP 层的通用做法，不是某个环境专利；具体环境的参数
（默认 session 名、app URL 白名单）留在各自环境技能里，不复制到本层。

## 常驻桥：解决「一直弹允许」

共享模式下**每新建一条 CDP 连接，Chrome 就弹一次授权**。一条命令一个进程 = 一次弹窗。
所以默认走常驻桥（`cdp_bridge.py serve`），它保持**一个**浏览器级连接，所有命令经 unix socket 复用它：

```bash
python3 $D/cdp_bridge.py status     # 看桥是否在跑、pid、模式
python3 $D/cdp_bridge.py stop       # 停桥（下次调用会自动重起）
tail -20 ~/.cache/browser-cdp-control/cdp-bridge.log
```

- 预期效果：**整个 Chrome 生命周期只授权一次**。
- `BROWSER_CDP_BRIDGE=0` 可退回直连（调试用，会恢复“每条命令弹一次”）。
- 桥起不来时先看日志：`websocket-client missing` 说明选错解释器、`unrecognized arguments` 说明
  参数位置错（`--sock/--cdp` 必须放在子命令前）。详见 `references/transport.md`。
- 桥进程**不能挂在一次性的前台命令下**：命令结束后进程组会被清理，`status` 立刻回到
  `running:false`，下一次调用又得新建连接、再弹一次授权。要它常驻就用 `background=true` 启动并
  复查 `status` 的 pid 是否稳定。

## 命令

```bash
D=<skill_dir>/scripts

# 浏览器在哪（共享实例优先）——注意 --port 是全局参数，必须写在子命令【前】
python3 $D/chrome_session.py --port 9222 status

# 共享实例不存在时的正确动作：让用户开一次远程调试，而不是自己拉一个
#   用户操作：chrome://inspect/#remote-debugging -> 打开开关 -> 允许

# 确实需要隔离实例（登录态自理）
python3 $D/chrome_session.py --port 9223 ensure --isolated \
  --user-data-dir /abs/throwaway-profile

# 页面级操作
python3 $D/cdp.py targets
python3 $D/cdp.py open   --url https://grafana.example/d/xxx
python3 $D/cdp.py info   --url-match grafana.example
python3 $D/cdp.py eval   --url-match grafana.example --js "document.title"
python3 $D/cdp.py eval   --js-file /abs/probe.js --target-id <ID>
python3 $D/cdp.py click  --url-match grafana.example --selector '[data-testid="x"]'
python3 $D/cdp.py fill   --url-match grafana.example --selector 'input[name=q]' --text abc
python3 $D/cdp.py shot   --url-match grafana.example --out /abs/page.png
```

- `--cdp` 省略时自动探测：`BROWSER_CDP_URL` 环境变量 → 日常 profile 的 `DevToolsActivePort` → `http://127.0.0.1:9222`。
- 所有子命令都接受 `--url-match` / `--target-id`；参数写在子命令后面也生效。
- 多标签同 URL 时显式给 `--target-id`，不要靠顺序猜。

## 传输层

同一套原语多种后端，页面任务只换 `--transport`：

| transport | 需要 | 说明 |
|---|---|---|
| `http` | 本机浏览器已开调试端口 | 两种模式自动切换：`/json/list` 可用 → 经典模式；**`/json/version`、`/json/list` 返回 404 → 共享模式**（Chrome 从 `chrome://inspect` 打开开关后就是这样），此时走 `DevToolsActivePort` 第二行的 browser WS + `Target.attachToTarget {flatten:true}`，每次求值带 `sessionId` |
| `vm` | `--driver` / `BROWSER_VM_DRIVER` 指向 bridge driver 模块 | 归档版**无内置默认 driver**——桥接实现属于具体环境；设 `BROWSER_VM_DRIVER=<abs path>` 或 `--driver <path>` 后使用 |
| `ego-lite-vm` | `VM_SH` + `EGO_GUEST_EXE`（guest 桥与 ego 可执行文件就位） | `scripts/ego_lite_vm.py`；不需要 host→guest 网络（VMCI 通道），预算规则见下文 |
| `browser-use` / `browser-use-vm` | 官方 browser-use CLI（uv tool 安装） | 本机 / guest 内 daemon 维持连接；guest 侧拒绝隐式起新实例 |

**`/json/*` 404 是共享模式的正常形态，不要判定成“CDP 没开”或去另起实例。** 判据是
`DevToolsActivePort` 文件是否存在，不是 HTTP 端点。

driver 契约：`call(method, params=None, label="call", target_id=None) -> {"ok","result","error"}`。

探测顺序、`DevToolsActivePort` 位置、隔离实例边界、Fake-IP 修正、vm driver 完整契约见
`references/transport.md`。

## Python 用法

```python
import cdp                      # 或 importlib 从 skill 路径加载
tp = cdp.make_transport("http", cdp.detect_cdp(), None, 60)
tp.targets()                    # [{"targetId","url","title"}]
tp.evaluate("document.title", want_url="grafana.")
cdp.click(tp, "#submit", want_url="grafana.")
cdp.fill(tp, "input[name=q]", "abc", want_url="grafana.")
tp.screenshot("/abs/page.png", want_url="grafana.")
```

## ego lite over VMCI：ego_web.py 批量 / ego_lite_vm.py 单动作（实测数字）

### ⚠️ 先看这张表：1s 目标的实测结论（2026-12-17，四轮真机）

**账已经算清了：通道不再是瓶颈，`guest 侧怎么查` 才是。**

| 段 | 实测 | 说明 |
|---|---:|---|
| 单次调用固定通道（不起进程） | **353ms** | `fileExistsInGuest`，中位 |
| `vmrun` 进程本身 | 10ms | 可忽略 |
| Fusion RPC | 152ms | — |
| 创建 `cmd.exe` | **1503ms** | 增量 +1150ms ← 旧架构的主要成本 |
| PowerShell 引擎 | 1592ms | 相对 cmd 只 +89ms（**不是**启动大头） |
| `vm.sh` 脚本体 | 2363ms | +820ms，改脚本骨架可省 |
| `put` 1KiB | 511ms | — |
| `get` 1KiB | 632ms | — |
| `-noWait` 只投递 | 490ms | min 381 |

**常驻 worker + 结果走文件名的实测（这是当前最优架构）：**

| 项 | 实测 |
|---|---|
| 计数类端到端（guest 工作量 ≤200ms） | **67/67 轮 ≤1000ms**，min 624 / 中位 769 / max 930 |
| guest 侧真实 8-label HTTP 查询 | **中位 109ms**（ES 命中 took 6–8ms 时 104–145ms） |
| 端到端（真实查询，32 轮） | **24/32 ≤1000ms**，min 707 / 中位 873 / max 2359 |
| 明细类（必须 `get`） | 7 轮 1169–1384ms，**0/7** |
| 常驻进程存活 | 361.5s（6min01s）13/13 探测全通，PID 未变 |

**验收口径（已与负责人确认为「方案 A」）：**

- **计数类：ES 命中时 85%（23/27）≤1s，整体 24/32（75%）。**
- **已知例外，不算缺陷**：① ES 冷查询（`took` ≥200ms，4 轮）——ES 侧问题，guest/传输层无法优化；② VMCI `put` 抖动（631–849ms，3 轮）——vmrun 固有波动。
- **明细类 1s 不可达**，下界 `put + listdir + get ≈ 1169ms`，且随数据量扩大（1MiB get 为 1857ms）。

**分水岭是「结果能不能塞进文件名」，不是通道快慢：**

- 结果编码进文件名 → `put + listdir` ≈ 769ms → **进 1s**
- 结果必须 `get` 回来 → ≈ 1169ms → **超 1s**

**文件名硬边界**：Windows 路径总长 259，文件名上限 **247** 字符（248 起 guest 侧 `Set-Content` **静默失败**，必须 `Test-Path` 复核）。8 个 label × 9 位数用 124 字符，仍有余量；16 label 或长 label 名会撞顶。

**常驻 worker 必须自带凭据**（这条对架构有决定性）：ego 读不到 cookie——`document.cookie` 返回 0 个（全 HttpOnly）、`Network.getAllCookies`/`Storage.getCookies` 被策略拒绝（需 `ego://flags/#allow-ego-node-cdp-cookie-reads`）、ego cookie SQLite 被浏览器独占锁。实测 Kibana 的 `/internal/search/es` **直接接受 `Authorization: Basic`**（`/internal/security/login` 换 `sid` 也通，但会过期）。**这意味着凭据要下发到 guest 并轮换，是一个真实的安全暴露面。**

**未验项（不要当成已证）**：并发多请求、常驻进程锁屏/注销后存活、Basic 凭据的生产下发与轮换、明细类走 HTTP 的端到端、ES 冷热切换成因。

`scripts/ego_lite_vm.py` 一次 VMCI 往返只做一件事；`scripts/ego_web.py` 复用它的传输层
（只读 import，环境变量 `EGO_ADAPTER_DIR` 缺省即本目录），把 N 个动作塞进 guest 内一次循环，
只付一次往返。固定成本在往返（桥传输 + ego-browser 进程启动；快窗 3.3–3.6 s，慢窗 5–10 s），
单动作页面执行只要 2–20 ms——**提效唯一杠杆是「一次往返做多件事」**，不是把单步写快：
10 个轻动作串行 35.27 s → 一批 3.64 s（9.7x）；200 个 eval 一批 3.46 s；自有表单页
fill→click→waitfor→回读，串行 33.43 s → 一批 8.13 s（4.11x），回读值逐项一致。

```bash
D=<skill_dir>/scripts
printf '%s' '[{"op":"goto","url":"https://example.com"},{"op":"eval","expr":"document.title"}]' > /abs/actions.json
python3 $D/ego_web.py batch --actions-file /abs/actions.json --space my-bench --budget-ms 12000 --indent 0
python3 $D/ego_web.py targets --space my-bench
python3 $D/ego_lite_vm.py targets --space my-bench
python3 $D/ego_lite_vm.py evaluate --space my-bench --target-id p1 --js-file /abs/probe.js
```

### 两个 CLI 的 targets 返回结构不同（先查 ok，再取值）

两个命令**都不是裸标签数组**，但信封层级不同，取错就拿到 `None` / 抛 `KeyError`：

| 命令 | 顶层 | 标签在哪 | 取值前必须检查 |
|---|---|---|---|
| `ego_web.py targets`（批量路径） | 批处理信封 `{results, remaining_skipped, n_ok, budget_used_ms, budget_ms, n_actions, shared_page, _host}` | `results[0]["result"]` | **先查 `results[0]["ok"]`**；失败动作只有 `error`，没有 `result` 键 |
| `ego_lite_vm.py targets`（单动作） | 传输信封 `{ok, value, timing, used}` | `value` | **先查顶层 `ok`**；`ok=false` 时只有 `error`，没有 `value` 键 |

```python
# 批量路径
env = json.loads(out)
rec = env["results"][0]
tabs = rec["result"] if rec["ok"] else (_ for _ in ()).throw(RuntimeError(rec["error"]))

# 单动作路径
env = json.loads(out)
if not env["ok"]:
    raise RuntimeError(env["error"])
tabs = env["value"]
```

`results[0].ok=false` 时 `results[0]` 里**根本没有** `result` 键（只有 `error` / `guest_ms`）；
单动作 `ok=false` 时顶层只有 `error`。两条路径都必须先判 ok，再取值——直接下标取会
`KeyError` 或静默拿到 `None`。

**缺 space 与空空间判据**：两条 `targets` 路径都会在 space 不存在时自动创建（不再报
`no task space ...; create one with goto`）。`ego_lite_vm.py targets`（单动作路径）在空间
没有 http 标签页且显式配置了 `EGO_ENTRY_URL` 时，先按 `EGO_ALLOWED_HOSTS` 校验 host
（白名单为空或未命中即 fail closed），再 `goto` 入口页并等加载完成后列出标签；已有 http
标签页时绝不导航；未配置 `EGO_ENTRY_URL` 时新建空空间返回当前标签列表（可能为空），不报错。
**首次调用会更慢**（自动创建 space + 可能导航入口页），**第二次起复用**已创建的 space/页面。

动作类型各自独立成败：`goto{url}`、`eval{expr}`、`fill{selector,text}`、`click{selector}`、
`waitfor{fn,timeout_ms}`、`tabs`、`wait{ms}`、`shot{path}`、`newpage{url?}`、`closepage{}`。

### 明确目标

- 目标必须显式：批级 `--target-id` / `--want-url`，或动作级 `target_id` / `want_url`。
  `want_url` **必须唯一命中**：0 个 → `target_url_not_found`，多个 → `target_url_ambiguous`
  （带 matched + available 清单，提示改用 `target_id`）。
- **没有兜底导航**：显式目标失效就报错并列出可用标签，绝不把用户标签页当替补。不给目标的
  `eval/click/fill` 只落到本批 `goto` 自建的共享页；本批没有自建页时报 `no_page`。
- `goto` 只导航本批 `task.newPage()` 建的页，并优先复用本空间内 agent 自建的 `http:/file:` 页
  （`reused: true`），避免同批反复建页累积标签。
- 先 `targets` 看 label/targetId/url，再按 id 操作；多标签同 URL 时只认 `target_id`。

### 失败回读

- 返回 `{results:[{index,op,ok,result|error,guest_ms}], remaining_skipped, n_ok, budget_used_ms,
  shared_page}`；**一个动作失败不影响其余**，必须逐条看 `ok`，不能拿进程退出码当结论。
- `remaining_skipped` 是被预算闸门挡下的动作，不是失败——拆到下一批。
- 往返级失败带 `diag=<guest 阶段轨迹>`（`vmci_round_trip_timeout`、`invalid or missing VMCI
  response`）；`target_*` / `no_target` 属契约错误，跳过 diag 拉取（不再多付一次往返）。
- 动作后独立回读：`click/fill` 的返回值不是成功证明，再 `eval` 读回输出文本或 `location.href` 核对。
- 一次往返是独立进程组，超时 SIGKILL 整组；残留检查 `pgrep -fl "vmrun|vm.sh run"` 应为空。
  裸 `subprocess.run(timeout=)` 只杀直接子进程，会留桥进程孤儿占住会话、拖慢后续每一次往返
  （实测泄漏十几条）。

### 软预算

- ego 对**一次页面执行**有实测硬顶：报错文本是 `timed out after 15000ms`，实际可用约 14000 ms，
  不可配（`page.evaluate` 第二参是页面实参不是选项，传 `{timeout}` 报
  `string expression does not accept an argument`）；撞顶只杀该动作、page 仍可用。
  >15 s 的页面脚本在此 transport 直接不可用，缩小服务端工作量，不要试图绕。
- `budget_ms` 是**一批动作的入场闸门**，不是强杀闹钟：闸门放行的最后一个动作仍可再跑满硬顶，
  规划 host 上界按 `往返 + budget + 页面硬顶` 预留。
- adapter 的 `budget_ms()` / `check_budget()` 是四个超时数字的**唯一来源**，调用方不得另抄一份：
  `page_abort(≤12000) < ego_eval(15000) < guest_wait = timeout+2s < host_bound = timeout+5s`；
  `--timeout` 低于 14 s 直接被拒（报全部四值）。历史教训：调用方自算 `0.8×timeout=32000ms` 的
  页面 abort 永远排在 ego 15 s 上限之后，从未触发过。批量默认 `--budget-ms 12000`、`--host-timeout 45`。
- 耗时只认 **host wall**（runner 用 `performance.now()` 单调钟；VM 挂起后 guest 墙钟跳变，
  实测 guestTotal=912s vs hostWall=18.2s，`_fmt_timing` 对 guest>host 打 `WARN guest clock skew`）。
- guest 侧 PowerShell 双流必须**并发读**（`ReadToEndAsync`）：顺序读在结果 >4KB 时管道死锁
  （实测 184KB 响应挂死 240 s，修后 10 s；4MB 可通，更大需分页）。

### 拆批

- 一批控制在 `budget_ms` 内：纯 `eval` 可塞 200 个；含 `goto`/`waitfor` 这类秒级动作时按
  5–10 个一段切，别让一个慢动作吃掉整批。
- 同批内保持「先 `goto`，后 `fill/click/waitfor/eval`」，它们共享同一个页；跨页动作显式给 `target_id`。
- 与其他 agent 共用 guest 内唯一 ego 会话时用独立 `--space` 隔离；轻量往返突然 >20 s 视为并发污染，
  停止取数，先 `targets` 核对空间与标签——不要在这种窗口下记数字。
- 被弃的 fetch 会污染同源连接池：之后所有 `await fetch` 不再 settle（同步求值仍正常）；恢复办法是
  对同一 URL 重新导航重建连接池。
- 收尾：自建页用 `closepage`（显式 target_id）关，空间用 adapter 的 `finish` 收；不留标签、不留进程。
- 归档版站点参数全部走环境变量（见开头表格）；`EGO_ENTRY_URL` 缺省为空 = 永不自动导航。
  设置后仅当其 host 命中非空 `EGO_ALLOWED_HOSTS` 时，才会在空空间 `targets`/`evaluate`
  恢复时导航入口页；已有 http 标签页不导航。`targets` 缺 space 自动创建，首次更慢、二次复用。


## 页面内查询结果的完整性门禁（跨平台通用）

批量执行器只负责「把动作塞进一次往返」，**不负责判断查询结果是否完整**。只要拿回的是日志/检索
类的分片响应，就必须在**消费点**过门禁——不是只在批量入口外面套一层。

**延迟数字与完整性证明必须绑在一起统计**：一条样本要进「耗时达标」的分子，必须 `rc==0`、
墙钟有效（一次真实往返）、操作结构通过、且拿到完整证明；否则归 `fail` / `invalid` / `unproven`，
一律不进分子。只看墙钟会把失败请求算成达标（实测一批 40 条里 5 条 `rc=1` 被标成 ≤4000/≤5000 达标）。

**分片响应逐项判据（全部成立才算完整）**：

| 检查项 | 通过条件 |
|---|---|
| `hits.total.relation` | **只认 `eq`**；`gte` 一律不完整。字段缺失时仅「裸整数 total」可等价视为 `eq` |
| `_shards` 四键 | `total` / `successful` / `skipped` / `failed` **必须都存在**，缺一即不完整 |
| `_shards` 值类型 | 必须是非布尔整数——`True`/`False` 是 `bool`（`isinstance(True, int)` 为真），不能当整数 |
| 关系 | `successful == total`、`failed == 0`、`0 <= skipped <= successful` |
| `timed_out` | **必须显式 `false`**；缺项/`null`/`true` 都不算通过 |
| `terminated_early` | 存在时必须显式 `false`；原始响应里确实可能没有该键，此时记 `<absent>`，不记「已验证」 |
| 信封 | 有 `isPartial` / `isRunning` 时必须非 true；展开行时 `hits.hits` 必须是数组 |

未知、部分、失败、提前终止、无效耗时**一律不算达标**。批量按**整批墙钟**统计，不均摊到条目；
批内每一条各自过判据，整批 `rc=0` 不代表每条都完整。

**入口等价性**：普通 `search`、单次 `--data-view`、`count-filters`、`batch-search` 必须共用同一套
硬规则。曾经的回归正是「批量入口有门禁、`search` 没接」——同一批 fixture 要四条路径**各自** 33/33，
任何一条路径「不支持」都不算覆盖。

**固定往返成本先量，再谈秒数**：用「宿主墙钟 − guest 内自报执行时间」估通道固定开销，逐条取中位。
实测某虚拟化通道上这批固定开销中位约 4.2 s（2.7–7.3 s 漂移），已经超过 4 s 门槛——此时
「全类 ≤4 s」在该通道上不可达，要如实写进结论，靠调页面脚本够不到；降成本的正确方向是
**减少往返次数**（把「解析 + 查询」压成一次），不是把单步写快。

> 完整规则与一次真机验收的台账（含未达标项、未测项、复算方法）见
> 归档台账在 pascal-skills 仓 `skills/browser-cdp-control/versions/v6-kibana-merged/`：`REPORT.md`、`ACCEPTANCE-RULES.md`、`EVIDENCE-INDEX.md`（运行副本不带 versions/）。

## 验收纪律

- 每次动作后独立回读（`info`、`eval` 读值、`shot` 看图），不拿 click 返回值当成功。
- **刚新开的标签先回读 `location.href`**：`/json/list` 已显示目标 URL，但文档可能还是
  `about:blank`，此时同源请求会打空。
- 等待加载：先 `document.readyState`，再检查具体业务条件（清单条数、表格行数、按钮禁用态），
  不要用固定 sleep 当验证。大型 SPA 的 `readyState=complete` 与内容就绪无关，不能当判据。
- **页面侧辅助函数必须显式带目标**：`evaluate/click/fill` 不传 `--url-match`/`--target-id` 时会落到
  `tabs[0]`；日常浏览器开着十几个标签时，那是**别的站点**，同源请求会打到错的 origin，表现为纯
  文本 `404 page not found` 或读到无关 DOM。可疑时先 `targets` 打印选中项、再 `eval "location.href"`
  核对，别当成路由不存在或权限问题。
- 页面级任务失败时先分清：连不上浏览器？选错标签？页面没登录？选择器变了？网络不通？
  五种结论不能混写。
- 一次调用一个目标：预算、超时、重试都要有上限；无预算的批处理不算完成设计。
- 只读优先；需要提交/删除/发布这类副作用动作，先向用户确认。
- 干完把自己起的隔离实例关掉（`python3 $D/chrome_session.py --port <port> stop`，`--port` 写在
  子命令前），把自己建的 task space
  `finish` 收尾，不要给用户桌面留进程或残留空间。

## 离线自检（零网络、零 VM）

```bash
python3 <skill_dir>/tests/offline_selftest.py
```

断言集合（全部离线可跑，已实测）：预算链对所有 `--timeout≥14` 严格单调、`40→page_abort=12000`
（而非 32000）、`<14` 拒绝并报四个值、`_run_bounded` 杀进程组（孙进程实测死亡）、批处理请求
构造与 op 分派、`RUNNER_JS` 无 options-form `page.evaluate` 且用单调钟、归档版脚本零站点硬编码。
跑不过就不要把这份副本装回任何运行库。

## 与其他技能的分工

| 技能 | 负责 |
|---|---|
| 本技能 | CDP 连接、标签管理、页面求值、点击/填表、截图、VMCI 批量执行器与预算链 |
| 场景技能（日志平台 / 监控 / 管控端） | 各自的数据视图、查询语言、内部接口、选择器 |
| 环境桥技能（guest 桥接 / VM 工具） | VMCI/虚拟化通道、环境入口、导出目录、SLO 验收 |
