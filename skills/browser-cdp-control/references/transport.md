# 传输层：同一套动作，两种浏览器归属

页面动作只依赖两个原语：

```python
targets()  -> [{"targetId": ..., "url": ..., "title": ...}, ...]
evaluate(expression, target_id=None, want_url=None, await_promise=True) -> 值
```

新增传输层只实现这两个方法（`screenshot` 可选），其余逻辑全部复用。

## 铁律：先共享，后新建

默认动作是**接管用户已经开着的浏览器**。用户日常 Chrome 打开
`chrome://inspect/#remote-debugging` 的开关后，profile 目录里会出现
`DevToolsActivePort`（两行：端口、`/devtools/browser/...` 路径）。

- 共享实例 = 带着用户的登录态、书签、已开标签，不改变任何窗口。
- 该开关**只对当次进程有效**，Chrome 一重启 `DevToolsActivePort` 就消失；这是常态，不是故障。
- 探测顺序：`BROWSER_CDP_URL` 环境变量 → 各 profile 的 `DevToolsActivePort` → `http://127.0.0.1:9222`。
- 找不到共享端点时：**停下来请用户开一次开关**（开关打开后会有一次原生「允许」确认，由用户点）。
  不要用 `--isolated` 私起一个 profile 顶上——那个实例没有登录态，任务必然卡在登录页。

`--isolated` 只在明确要一次性隔离环境时用（无登录态、用完即弃），启动后日志和文档里都要标注这一点。

## http：本机浏览器的调试端口

### 共享模式：`/json/*` 返回 404 属预期

Chrome 155+ 的共享调试（`chrome://inspect/#remote-debugging`）打开后：

- profile 目录出现 `DevToolsActivePort`（第一行端口，第二行 browser WS 路径）；
- **`/json/version`、`/json/list` 返回 404 是设计行为**，不代表 CDP 没开；
- 必须走浏览器级 WebSocket：`ws://127.0.0.1:<port><path>` → `Target.getTargets` 枚举 →
  `Target.attachToTarget {flatten: true}` 取 sessionId → 之后每次 `Runtime.evaluate` /
  `Page.captureScreenshot` 都带 `sessionId`。

`HttpTransport` 自动识别：`/json/list` 通 → `http` 模式；404 → `shared` 模式。

### 常驻桥：为什么必须有，否则会一直弹「允许」

共享模式下**每建立一条新 CDP 连接，Chrome 都要用户确认一次**。
一条命令一个进程 = 一次弹窗，表现就是「怎么一直在弹」。

```
cdp.py / 任意页面脚本 ──unix socket──▶ cdp_bridge.py serve ──ws──▶ Chrome
```

- socket：`~/.cache/browser-cdp-control/cdp-bridge.sock`（`BROWSER_CDP_SOCK` 覆盖）
- 日志：`.../cache/cdp-bridge.log`（`BROWSER_CDP_BRIDGE_LOG` 覆盖）
- 客户端首次调用自动拉起桥，之后复用同一进程 → **整个 Chrome 生命周期只授权一次**
- `BROWSER_CDP_BRIDGE=0` 退回直连（调试用，会恢复“每条命令弹一次”）

| 现象 | 原因 | 处理 |
|---|---|---|
| `websocket-client missing` | 桥被没有该依赖的解释器拉起 | `ensure_daemon` 探测 `sys.executable` / `/usr/bin/python3` / `/opt/homebrew/bin/python3`，选能 `import websocket` 的 |
| 桥刚起就 `running:false` | socket 写入 `str` 而非 bytes | `_send_line` 必须 `encode("utf-8")` |
| `unrecognized arguments: --sock` | `--sock/--cdp` 是全局参数 | 放在子命令**前**：`cdp_bridge.py --sock X serve` |
| 桥随命令退出 | 被终端工具清理进程组 | 用 `background=true` 启动，或 `start_new_session=True` 后复查 `status` |

```bash
# 共享已有实例（推荐）：只需确认端点
python3 $D/chrome_session.py status --port 9222

# 隔离实例（明确需要时）
python3 $D/chrome_session.py ensure --isolated --port 9223 \
  --user-data-dir /abs/throwaway-profile
```

- 就绪探测：`GET /json/version`；`/json/list` 取 `type=="page"` 的 `webSocketDebuggerUrl`。
- 求值：WebSocket 发 `Runtime.evaluate`（`returnByValue: true, awaitPromise: true`），依赖 `websocket-client`。
- Chrome 157 起 `/json/list` 里混有 `browser_ui`、`background_page`、`service_worker`，只筛 `page`。
- 复用已有标签优先（`--url-match <域名片段>` 或 `--target-id`），**不要每次新开标签**：登录态与 space 都在原标签里。
- 新开标签用 `PUT /json/new?<url>`。刚开出的标签会先短暂处于 `about:blank`，`/json/list` 已显示目标 URL 但 `location.href` 还是空白——**必须回读 `location.href`/`readyState` 再操作**。

### 内网域名被 Fake-IP 劫持

Clash/TUN 常把内网域名解析成 `198.18.x.x`，表现为新标签一直停在 `about:blank`，或证书校验失败。
实例级修正，不动系统 DNS、不改 `/etc/hosts`：

```bash
python3 $D/chrome_session.py ensure --isolated ... \
  --arg '--host-resolver-rules=MAP app.internal.example 10.0.0.20'
```

先确认真实 IP：`dig +short @<企业DNS> <域名>`；`dig` 走系统 resolver 会拿到 Fake-IP，别用它判断“域名不通”。
同样，`curl` 直连拿到 401 说明只能走浏览器会话，不要尝试绕过认证。

## vm：别人提供的 bridge driver

本技能不实现 VM 通道。`--transport vm` 加载 `--driver` 参数或环境变量 `BROWSER_VM_DRIVER`
指定的模块（**没有内置默认**——桥接实现属于具体环境，归档版不指向任何环境路径）。

契约：模块暴露 `call(method, params=None, label="call", target_id=None)`，返回 `{"ok": bool, "result": ..., "error": ...}`。

- 链路通常是 host → VMCI（环境的 `vm.sh` 桥）→ guest PowerShell → guest node WebSocket → guest Chrome。
- bridge 没起时表现为 `guest bridge timeout / no raw`（fail closed，不会静默返回旧结果）。
- VM 侧细节（授权弹窗、bridge 空闲退出、guest 时钟偏差）留在对应环境技能，**不复制到这里**。
- 换 bridge 实现只要换 `--driver`，页面命令一个字都不用改。

## 选择口径

| 场景 | 做法 |
|---|---|
| 目标站点用户本机就能访问，且用户浏览器已登录 | 共享用户浏览器（`http`，自动探测） |
| 用户浏览器没开远程调试 | 请用户开一次 `chrome://inspect/#remote-debugging`；不要私起实例 |
| 目标环境只允许从 Windows VM 访问 | `--transport vm` + 对应环境的 driver |
| 需要干净环境、且登录态自理 | `--isolated`，并明确告知无登录态 |
