# skillManage.app

一个极小的原生 macOS 外壳，把 `../skill-browser.py`（Skill 三层浏览 + 市场）包成可双击的 App。
不引入第三方依赖，不用 Xcode 工程，一条 `swiftc` 命令出包。

## 市场页签（浏览 / 安装 / 更新 / 卸载）

页面顶部除「浏览」「审计」外新增「市场」页签，内置 `skills.sh`（解析页面内嵌 `initialSkills`，约 568 条）与
`anthropics/skills`（GitHub API tree + raw，19 个 `skills/<name>`）两个来源：

- 浏览：热门榜/趋势视图、搜索过滤、来源/安装次数/官方标记/是否已安装、SKILL.md 预览。
- 安装：选公共池分类 / Bot 私有 / 项目根，先展示计划（目标路径、文件清单/大小、来源 URL/commit），确认后执行；同名冲突默认拒绝，覆盖先备份；每个文件校验 git blob sha，`SKILL.md` front matter `name` 必须等于目录名。
- 更新：来源元数据集中在 `~/.agents/skill-market/index.json`，对比上游 commit 与文件 blob sha，显示有更新/已最新/来源未知/本地有改动；更新先备份→替换→校验，失败自动回滚；支持全部更新（先列计划确认）。
- 卸载：先看路径与文件清单，确认后先备份到 `~/orca-archives/skill-installs/<timestamp>-<name>/backup/` 再删除；只允许公共池分类目录 / Bot skills / 项目 `.agents/skills` 下的一层 skill 目录，realpath 校验，拒绝软链与 `..`/根目录。
- 写安全：服务仍只监听 `127.0.0.1`；每次启动生成随机 token 注入页面，写端点必须带 `X-SkillManage-Token` 并通过 Host/Origin/Referer 同源检查，否则 403；出站网络只允许固定主机白名单（skills.sh、api.github.com、raw.githubusercontent.com、github.com archive 等）；写入先落同父临时目录再原子 rename，归档目录含 `manifest.json`（来源、commit、文件 sha256、旧版本备份、日志与状态）。
- `--export` 静态快照与无 token 页面禁用市场写按钮；App 外壳 `main.swift` 本身不需要改动，写操作由页面 + 本地 `skill_market.py` 完成。

## 资产页签受控写入（阶段 4）

资产页签的「Skill 安装」表单与 Skill 详情里的操作入口，使用 `skill_ops.py` 的统一
`OperationPlan` / `OperationRecord` 流程，先预览、后确认、再备份执行：

- **来源**：本地路径、本地 Git 仓库（`git archive` 只读提取）以及 Marketplace（`skills.sh` / `anthropics`，复用既有白名单下载与校验，不执行远程脚本或命令）。
- **预览字段**：目标层级与绝对路径、来源与脱敏 URL、版本/commit/tree_hash、文件数/大小、新增/修改/删除差异、风险与提示、计划备份位置、回滚动作、plan_id 与过期时间。
- **确认与执行**：确认弹窗里显式点击「明确确认并执行」才会调用 `/api/ops/execute`；仍要求页面进程 token、同源检查和一次性 `confirm_token`。预览阶段不创建目标、归档或索引。
- **更新**：可填写本地源、本地 Git 或 Marketplace（provider/repo/skill_id）；本地有改动或缺少可信安装基线时默认阻断，勾选「允许覆盖本地改动」后才生成可执行计划，旧版本仍先备份。
- **卸载**：只删除 Skill 本层目录，不自动改客户端软链；先备份到 `~/orca-archives/skill-installs/` 再删除。
- **记录与回滚**：未选中资产时显示操作记录（`GET /api/ops/records`），仅 `success` 且带备份的记录可「预览回滚」；回滚前校验操作后 tree_hash 未漂移、备份与 manifest 一致，回滚本身也会先备份当前状态。
- **限制**：MCP/Plugin/Hook/CLI 及 enable/disable 明确返回只读/不支持；软链目标、公共池顶层、`ego-browser` 例外与路径穿越均拒绝写入；远程 Git URL 需后续单独评审扩展。

- 窗口标题：`Skill 管理`，默认 1280×860，可缩放
- 分栏与列宽：资产页左侧筛选栏、右侧详情栏各有可拖动分隔条（键盘 ←/→ 微调，Shift 加速，Home 复位）；表头和可见资产行的 6 列边界各提供 10px 拖动手柄，单元格不换行，窄窗口下表格区横向滚动、表头同步；布局保存在 `localStorage` 的 `skill-browser-layout`，只影响页面显示
- 菜单：`视图 → 刷新页面 ⌘R`、`视图 → 重新扫描 ⇧⌘R`、`视图 → 显示日志 ⌘L`
- 日志：`~/Library/Logs/skillManage/skill-manage.log`（每次启动重建）

## 主题（深色 / 浅色）

页面主题由同一份 CSS 变量控制，默认 `auto` 跟随系统外观；窗口与 WKWebView 的底色用
`NSColor.windowBackgroundColor`，App 不强制 `NSAppearance`。页面顶部「主题」下拉可手动切
`auto / light / dark`，选择存在 `localStorage` 的 `skill-browser-theme` 键（`--export` 静态快照
同样支持，`file://` 下 localStorage 不可用时自动退回 `auto`，不报错）。资产页布局（左右栏宽度、6 列表宽）同样只在浏览器端使用 `localStorage` 的 `skill-browser-layout`，不改变后端扫描与写安全边界；WKWebView 当前使用非持久化数据存储，App 重启后回到默认宽度，普通浏览器刷新/重开可保留。Skill 详情中的「自动翻译 / 翻译补充」只调用本机 Provider 状态接口；若 macOS 语言包未安装，显示不可用与重试入口，不发送原文、不伪造译文，原文保持可见。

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

版本号来自 `skills/skill-management/VERSION`，App build 号来自
`skills/skill-management/BUILD`；`Info.plist` 模板中的 `__SKILL_VERSION__` /
`__SKILL_BUILD__` 会在构建时被替换，不在脚本里写死旧值。

`build.sh` 做的事：读取并校验 `VERSION`/`BUILD`（若已安装 App 的 build 更高则拒绝回退）
→ `swiftc -O -target <arch>-apple-macosx13.0 -swift-version 5` 编译 `main.swift`
→ 组装 `.app`（拷 `Info.plist`、注入 `CFBundleShortVersionString`/`CFBundleVersion`、写 `PkgInfo`）→ `codesign --force --deep --sign -`（ad-hoc）
→ 拷到 `Applications` → `lsregister` 刷新 LaunchServices。

版本发布与校验流程见 `../CHANGELOG.md`、`../verify-version.sh`；以后每次发布需同步递增
`VERSION`、`BUILD`、Git tag 并重建 App。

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
- 浏览/审计只读；市场页签的安装/更新/卸载是确认式写操作（先列计划、页面内确认、写前备份）。App 额外提供的能力还有刷新/重载视图和打开日志。
- 市场依赖 GitHub 公开 API（无 token 时 60 次/小时）与 skills.sh 页面内嵌数据，其官方 API 需要 Vercel OIDC token，本机不可用；未装 `npx` 不影响使用（不调用 `npx skills`）。
- 端口冲突时换端口的探测和 python 真正 bind 之间有一个极短竞态（毫秒级），
  真出现会走“15 秒没起来 + 日志”的失败弹窗，不会白屏。

## 文件

| 文件 | 作用 |
| --- | --- |
| `main.swift` | 全部逻辑：找 python / 找脚本 / 选端口 / 起进程 / 轮询 / WKWebView / 菜单 / 退出清理 |
| `Info.plist` | bundle 模板，构建时注入 `VERSION`/`BUILD` 后拷进 `.app` |
| `build.sh` | 读取版本源、一条命令构建 + ad-hoc 签名 + 安装 |
| `open-in-browser.sh` | 浏览器模式：起 python 后用默认浏览器打开，Ctrl-C 收尾 |
| `README.md` | 本文档 |
