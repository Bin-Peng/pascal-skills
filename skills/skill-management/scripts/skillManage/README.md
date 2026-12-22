# skillManage.app

一个极小的原生 macOS 外壳，把 `../skill-browser.py`（只读的 Skill 三层浏览器）包成可双击的 App。
不引入第三方依赖，不用 Xcode 工程，一条 `swiftc` 命令出包。

- 窗口标题：`Skill 管理`，默认 1280×860，可缩放
- 菜单：`视图 → 刷新页面 ⌘R`、`视图 → 重新扫描 ⇧⌘R`、`视图 → 显示日志 ⌘L`
- 日志：`~/Library/Logs/skillManage/skill-manage.log`（每次启动重建）

## 主题（深色 / 浅色）

页面主题由同一份 CSS 变量控制，默认 `auto` 跟随系统外观；窗口与 WKWebView 的底色用
`NSColor.windowBackgroundColor`，App 不强制 `NSAppearance`。页面顶部「主题」下拉可手动切
`auto / light / dark`，选择存在 `localStorage` 的 `skill-browser-theme` 键（`--export` 静态快照
同样支持，`file://` 下 localStorage 不可用时自动退回 `auto`，不报错）。

## 两种打开方式

原生窗口不需要也行，源码同时给了两条路，任选一条：

| 方式 | 命令 | 结果 |
| --- | --- | --- |
| 原生 App（WKWebView 窗口） | `./build.sh && open -a skillManage` | 独立窗口，⌘R 刷新，退出时自动收掉 python |
| 浏览器（无原生壳） | `./open-in-browser.sh` | 用默认浏览器打开，Ctrl-C 结束并停掉它拉起的 python |

`open-in-browser.sh` 也做同样的三件事：找 python3、8765–8799 选空闲端口、日志写同一个文件；
`./open-in-browser.sh --stop` 按记录的 PID 停掉上一次拉起的 python（只动那个 PID）。

## 构建

前置：macOS 13+，Xcode command line tools（`swiftc`）。

```bash
cd ~/.agents/skills/general/skill-management/scripts/skillManage
./build.sh                 # 编译 + 装到 /Applications（不可写时退回 ~/Applications）
./build.sh --no-install    # 只产出 ./build/skillManage.app
./build.sh --clean         # 先删 ./build 再构建
```

`build.sh` 做的事：`swiftc -O -target <arch>-apple-macosx13.0 -swift-version 5` 编译 `main.swift`
→ 组装 `.app`（拷 `Info.plist`、写 `PkgInfo`）→ `codesign --force --deep --sign -`（ad-hoc）
→ 拷到 `Applications` → `lsregister` 刷新 LaunchServices。

为什么用 `-swift-version 5`：Swift 6 语言模式下 `Process.terminationHandler`、`Pipe.readabilityHandler`
这些回调的 Sendable 约束会报错（AppKit 侧回调本身不是并发安全的），Swift 5 模式保留同一份源码但不做
严格并发检查；代码里对 UI 和子进程状态仍然用 `@MainActor` 隔离。

## 安装

```bash
./build.sh
open -a skillManage
```

`/Applications` 需要管理员权限时脚本会自动装到 `~/Applications/skillManage.app`（报告里会写明落到哪）。
两个位置都能被 `open -a skillManage` 找到。

## 卸载

```bash
osascript -e 'quit app "skillManage"'
rm -rf /Applications/skillManage.app          # 或 ~/Applications/skillManage.app
rm -rf ~/Library/Logs/skillManage
rm -rf ./build
```

卸载不会删 `skill-browser.py` 和任何 Skill 目录。

## 启动时发生什么

1. 依次找 `/opt/homebrew/bin/python3` → `/usr/local/bin/python3` → `/usr/bin/python3`，
   用 `--version` 确认是 Python 3。
2. 定位 `~/.agents/skills/general/skill-management/scripts/skill-browser.py`（用
   `FileManager.homeDirectoryForCurrentUser` 拼接，不硬编码用户名）。
3. 用 `python3 <script> --help` 真跑一次，确认这个解释器能跑这个脚本。
4. 从 8765 到 8799 逐个 bind 探测 127.0.0.1，选第一个空闲端口；端口被占用只会换下一个，不会失败。
5. 启动 `python3 <script> --port <port> --no-open`，stdout/stderr 全部进日志；
   子进程环境里带 `PYTHONPYCACHEPREFIX=/tmp/pmc`，不会在 `~/.agents` 里留 `__pycache__`。
6. 每 250 ms 轮询 `http://127.0.0.1:<port>/`，最多 15 秒，200 之后用 `WKWebView` 加载。
7. 失败时一定弹窗（并同时把错误写到窗口里，不留白屏）：
   - 找不到 python3：列出试过哪些路径、缺什么；
   - 脚本不存在：给出期望路径和一条终端命令；
   - 15 秒没起来 / python 立刻退出：弹窗里附日志最后 15 行。
8. 退出（⌘Q 或关窗）时 `SIGTERM` 自己拉起的那个 PID，3 秒不退再 `SIGKILL`；只动自己的子进程，
   不会 `pkill python`。服务异常退出时会弹窗提示并附日志。

App 自己不监听任何端口，只访问 `127.0.0.1`；`Info.plist` 里没有 `NSAppTransportSecurity` 例外。

## 已知限制

- 未做 Apple 公证，只有 ad-hoc 签名。本机自用没问题；换机器分发时首次打开可能需要
  右键 → 打开，或在“系统设置 → 隐私与安全性”里允许一次。**不要**关闭 Gatekeeper。
- 只针对本用户的目录结构（`~/.agents`、`~/.orca` 等）设计，不是通用安装包。
- 页面是只读工具；App 额外提供的能力只有刷新/重载视图和打开日志。
- 端口冲突时换端口的探测和 python 真正 bind 之间有一个极短竞态（毫秒级），
  真出现会走“15 秒没起来 + 日志”的失败弹窗，不会白屏。

## 文件

| 文件 | 作用 |
| --- | --- |
| `main.swift` | 全部逻辑：找 python / 找脚本 / 选端口 / 起进程 / 轮询 / WKWebView / 菜单 / 退出清理 |
| `Info.plist` | bundle 模板，构建时原样拷进 `.app` |
| `build.sh` | 一条命令构建 + ad-hoc 签名 + 安装 |
| `open-in-browser.sh` | 浏览器模式：起 python 后用默认浏览器打开，Ctrl-C 收尾 |
| `README.md` | 本文档 |
