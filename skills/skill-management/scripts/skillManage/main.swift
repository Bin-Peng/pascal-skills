// skillManage — a tiny native macOS wrapper around skill-browser.py
//
// What it does at launch:
//   1. pick a python3 (/opt/homebrew/bin/python3 -> /usr/local/bin/python3 -> /usr/bin/python3)
//   2. locate ~/.agents/skills/general/skill-management/scripts/skill-browser.py
//   3. bind-probe a free port in 8765...8799 (loopback only)
//   4. spawn `python3 <script> --port <port> --no-open`, tee output into
//      ~/Library/Logs/skillManage/skill-manage.log
//   5. poll http://127.0.0.1:<port>/ until HTTP 200 (15 s budget, 250 ms interval)
//   6. show it in a WKWebView window titled "Skill 管理" (1280x860, resizable)
//   7. on any failure show a readable dialog instead of a blank window
//   8. on quit, terminate only the python child this app started
//
// No third-party dependencies. Build with ./build.sh (swiftc only).

import Cocoa
import WebKit

// MARK: - constants

private let scriptRelativePath = ".agents/skills/general/skill-management/scripts/skill-browser.py"
private let pythonCandidates = [
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    "/usr/bin/python3",
]
private let portRange = 8765...8799
private let startupBudget: TimeInterval = 15
private let pollInterval: TimeInterval = 0.25
private let lastLogLines = 15

private func homeDirectory() -> URL {
    FileManager.default.homeDirectoryForCurrentUser
}

private func logDirectoryURL() -> URL {
    homeDirectory().appendingPathComponent("Library/Logs/skillManage", isDirectory: true)
}

private func timestamp() -> String {
    let fmt = DateFormatter()
    fmt.dateFormat = "yyyy-MM-dd HH:mm:ss"
    return fmt.string(from: Date())
}

// MARK: - log sink

/// Thread-safe append-only log written to disk; the same file the app tails for
/// error dialogs, so what the user is shown is exactly what is on disk.
final class LogStore: @unchecked Sendable {
    let fileURL: URL
    private let lock = NSLock()

    init(directory: URL) {
        fileURL = directory.appendingPathComponent("skill-manage.log")
        try? FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try? "".write(to: fileURL, atomically: true, encoding: .utf8)
    }

    func write(_ text: String) {
        guard !text.isEmpty, let data = text.data(using: .utf8) else { return }
        lock.lock()
        defer { lock.unlock() }
        guard let handle = try? FileHandle(forWritingTo: fileURL) else { return }
        handle.seekToEndOfFile()
        handle.write(data)
        try? handle.close()
    }

    func tail(_ count: Int) -> String {
        lock.lock()
        defer { lock.unlock() }
        guard let text = try? String(contentsOf: fileURL, encoding: .utf8) else {
            return "(日志不可读: \(fileURL.path))"
        }
        let lines = text.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        let trimmed = lines.filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
        if trimmed.isEmpty {
            return "(日志还是空的，python 没有输出任何内容)"
        }
        return trimmed.suffix(count).joined(separator: "\n")
    }
}

// MARK: - system helpers

enum SystemCheck {
    /// Runs a command synchronously and returns (exitCode, combinedOutput).
    static func run(_ executable: String, _ arguments: [String], timeout: TimeInterval = 10)
        -> (status: Int32, output: String)
    {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: executable)
        proc.arguments = arguments
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPYCACHEPREFIX"] = "/tmp/pmc"   // never drop __pycache__ into ~/.agents
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        proc.standardInput = FileHandle.nullDevice
        do {
            try proc.run()
        } catch {
            return (-1, "无法执行 \(executable): \(error.localizedDescription)")
        }
        let deadline = Date().addingTimeInterval(timeout)
        while proc.isRunning && Date() < deadline {
            usleep(20_000)
        }
        if proc.isRunning {
            kill(proc.processIdentifier, SIGKILL)
            proc.waitUntilExit()
            return (-2, "执行超时: \(executable) \(arguments.joined(separator: " "))")
        }
        let data = (try? pipe.fileHandleForReading.readToEnd()) ?? Data()
        let output = String(data: data, encoding: .utf8) ?? ""
        return (proc.terminationStatus, output)
    }

    /// Picks the first python3 that exists AND answers --version with a Python 3.
    static func findPython() -> String? {
        for path in pythonCandidates where FileManager.default.isExecutableFile(atPath: path) {
            let result = run(path, ["--version"])
            if result.status == 0, result.output.lowercased().contains("python 3") {
                return path
            }
        }
        return nil
    }

    /// Probes whether 127.0.0.1:port can be bound right now.
    static func isPortFree(_ port: Int) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(UInt16(port)).bigEndian
        addr.sin_addr.s_addr = inet_addr("127.0.0.1")
        let rc = withUnsafePointer(to: &addr) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockaddrPointer in
                bind(fd, sockaddrPointer, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        return rc == 0
    }

    static func firstFreePort() -> Int? {
        for port in portRange where isPortFree(port) {
            return port
        }
        return nil
    }

    /// Polls http://127.0.0.1:<port>/ every 250 ms until it answers 200 or the deadline passes.
    static func waitForHTTP(
        port: Int,
        deadline: Date,
        completion: @escaping @Sendable (Bool) -> Void
    ) {
        DispatchQueue.global(qos: .userInitiated).async {
            let url = URL(string: "http://127.0.0.1:\(port)/")!
            let config = URLSessionConfiguration.ephemeral
            config.timeoutIntervalForRequest = 2
            config.requestCachePolicy = .reloadIgnoringLocalAndRemoteCacheData
            let session = URLSession(configuration: config)
            defer { session.finishTasksAndInvalidate() }

            while Date() < deadline {
                let semaphore = DispatchSemaphore(value: 0)
                var healthy = false
                let task = session.dataTask(with: url) { _, response, _ in
                    if let http = response as? HTTPURLResponse, http.statusCode == 200 {
                        healthy = true
                    }
                    semaphore.signal()
                }
                task.resume()
                _ = semaphore.wait(timeout: .now() + 2)
                if healthy {
                    completion(true)
                    return
                }
                Thread.sleep(forTimeInterval: pollInterval)
            }
            completion(false)
        }
    }
}

// MARK: - app delegate

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate {
    private enum Phase {
        case starting
        case running
        case failed
        case quitting
    }

    private var window: NSWindow?
    private var webView: WKWebView?
    private var child: Process?
    private var store: LogStore?
    private var phase: Phase = .starting
    private var serviceURL: URL?
    private var port: Int = 0
    private var pythonPath: String?
    private var scriptPath: String?
    private var startupDeadline: Date?

    // MARK: lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        buildMenu()
        makeWindow()
        showPlaceholder("正在启动 skill-browser …")
        NSApp.activate(ignoringOtherApps: true)
        startBackend()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        true
    }

    func applicationWillTerminate(_ notification: Notification) {
        phase = .quitting
        stopChild()
    }

    // MARK: window + web view

    private func makeWindow() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .nonPersistent()   // nothing to persist: static read-only page
        let web = WKWebView(frame: NSRect(x: 0, y: 0, width: 1280, height: 860), configuration: config)
        web.autoresizingMask = [.width, .height]
        web.appearance = nil   // follow the system appearance
        web.underPageBackgroundColor = .windowBackgroundColor

        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        win.title = "Skill 管理"
        win.minSize = NSSize(width: 760, height: 520)
        win.appearance = nil   // follow the system appearance
        win.backgroundColor = .windowBackgroundColor
        win.contentView = web
        win.delegate = self
        win.center()
        win.makeKeyAndOrderFront(nil)

        window = win
        webView = web
    }

    private func showPlaceholder(_ message: String) {
        let html = """
        <!doctype html><html lang="zh"><head><meta charset="utf-8">
        <style>
          :root { color-scheme: light dark; }
          html, body { background: Canvas; color: CanvasText; }
          body { margin:0; height:100vh; display:flex; align-items:center; justify-content:center;
                 font: 15px/1.6 -apple-system, "PingFang SC", sans-serif; }
          .box { text-align:center; opacity:.75; }
          .spin { width:28px; height:28px; margin:0 auto 16px; border:3px solid currentColor;
                  border-top-color:transparent; border-radius:50%; animation:r 1s linear infinite; }
          @keyframes r { to { transform: rotate(360deg); } }
        </style></head><body><div class="box"><div class="spin"></div>\(message)</div></body></html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    private func showErrorPage(title: String, detail: String) {
        let escapedTitle = title.replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
        let escapedDetail = detail.replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
        let html = """
        <!doctype html><html lang="zh"><head><meta charset="utf-8">
        <style>
          :root { color-scheme: light dark; }
          html, body { background: Canvas; color: CanvasText; }
          body { margin:0; padding:40px; font: 14px/1.6 -apple-system, "PingFang SC", sans-serif; }
          h1 { font-size:19px; margin:0 0 14px; }
          pre { background: rgba(127,127,127,.14); padding:14px; border-radius:8px;
                white-space:pre-wrap; word-break:break-word; font-size:12px; }
        </style></head><body><h1>\(escapedTitle)</h1><pre>\(escapedDetail)</pre></body></html>
        """
        webView?.loadHTMLString(html, baseURL: nil)
    }

    // MARK: menu

    private func buildMenu() {
        let mainMenu = NSMenu()

        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(
            withTitle: "关于 skillManage",
            action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)),
            keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏 skillManage", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
        let hideOthers = appMenu.addItem(
            withTitle: "隐藏其他", action: #selector(NSApplication.hideOtherApplications(_:)), keyEquivalent: "h")
        hideOthers.keyEquivalentModifierMask = [.command, .option]
        appMenu.addItem(
            withTitle: "显示全部", action: #selector(NSApplication.unhideAllApplications(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(
            withTitle: "退出 skillManage", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let viewItem = NSMenuItem()
        mainMenu.addItem(viewItem)
        let viewMenu = NSMenu(title: "视图")
        let refresh = viewMenu.addItem(withTitle: "刷新页面", action: #selector(refreshPage(_:)), keyEquivalent: "r")
        refresh.target = self
        let rescan = viewMenu.addItem(withTitle: "重新扫描", action: #selector(rescanPage(_:)), keyEquivalent: "r")
        rescan.keyEquivalentModifierMask = [.command, .shift]
        rescan.target = self
        viewMenu.addItem(.separator())
        let revealLog = viewMenu.addItem(
            withTitle: "显示日志", action: #selector(revealLogFile(_:)), keyEquivalent: "l")
        revealLog.target = self
        viewItem.submenu = viewMenu

        NSApp.mainMenu = mainMenu
    }

    @objc private func refreshPage(_ sender: Any?) {
        guard let url = serviceURL else {
            showPlaceholder("正在启动 skill-browser …")
            return
        }
        webView?.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    /// The page re-reads the skill tree on every request, so a reload is a rescan.
    @objc private func rescanPage(_ sender: Any?) {
        refreshPage(sender)
    }

    @objc private func revealLogFile(_ sender: Any?) {
        if let url = store?.fileURL {
            NSWorkspace.shared.selectFile(url.path, inFileViewerRootedAtPath: url.deletingLastPathComponent().path)
        }
    }

    // MARK: startup

    private func startBackend() {
        let store = LogStore(directory: logDirectoryURL())
        self.store = store
        store.write("=== skillManage launch \(timestamp()) ===\n")
        startupDeadline = Date().addingTimeInterval(startupBudget)

        guard let python = SystemCheck.findPython() else {
            fail(
                title: "找不到可用的 Python 3",
                detail: """
                已尝试的位置（都不存在或无法运行）：
                \(pythonCandidates.map { "  • \($0)" }.joined(separator: "\n"))

                已安装：无可用 python3
                缺失：Python 3 解释器

                修复方式：安装 Homebrew 版 python3（brew install python），
                或者确认 /usr/bin/python3 可执行后重新打开本 App。
                """
            )
            return
        }
        pythonPath = python
        store.write("python: \(python)\n")

        let script = homeDirectory().appendingPathComponent(scriptRelativePath)
        scriptPath = script.path
        guard FileManager.default.fileExists(atPath: script.path) else {
            fail(
                title: "找不到 skill-browser.py",
                detail: """
                期望路径：
                \(script.path)

                这个文件不存在，所以无法启动页面。
                在终端里确认一下：

                  ls -l ~/\(scriptRelativePath)

                如果 skills 仓库还没拉下来，先克隆仓库再重新打开本 App。
                """
            )
            return
        }

        // Confirm this interpreter can actually run the script (argparse --help exits immediately).
        let probe = SystemCheck.run(python, [script.path, "--help"], timeout: 12)
        if probe.status != 0 {
            fail(
                title: "Python 无法运行 skill-browser.py",
                detail: """
                解释器：\(python)
                脚本：\(script.path)
                退出码：\(probe.status)

                输出：
                \(probe.output.isEmpty ? "(无输出)" : probe.output)
                """
            )
            return
        }

        guard let freePort = SystemCheck.firstFreePort() else {
            fail(
                title: "没有可用端口",
                detail: """
                已在 127.0.0.1 上依次尝试 \(portRange.lowerBound)–\(portRange.upperBound)，全部被占用。

                可以先看看是谁占着端口：

                  lsof -nP -iTCP:8765-8799 -sTCP:LISTEN
                """
            )
            return
        }
        port = freePort
        store.write("port: \(port)\n")

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: python)
        proc.arguments = [script.path, "--port", String(port), "--no-open"]
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPYCACHEPREFIX"] = "/tmp/pmc"    // keep ~/.agents free of __pycache__
        env["PYTHONUNBUFFERED"] = "1"
        proc.environment = env

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        proc.standardInput = FileHandle.nullDevice
        pipe.fileHandleForReading.readabilityHandler = { handle in
            let data = handle.availableData
            guard !data.isEmpty else { return }
            if let text = String(data: data, encoding: .utf8) {
                store.write(text.hasSuffix("\n") ? text : text + "\n")
            }
        }
        proc.terminationHandler = { finished in
            let status = finished.terminationStatus
            store.write("\n[skillManage] python 进程退出，status=\(status)\n")
            Task { @MainActor in
                self.childDidExit(status: status)
            }
        }

        do {
            try proc.run()
        } catch {
            fail(
                title: "无法启动 skill-browser.py",
                detail: """
                解释器：\(python)
                脚本：\(script.path)
                错误：\(error.localizedDescription)
                """
            )
            return
        }
        child = proc
        serviceURL = URL(string: "http://127.0.0.1:\(port)/")
        store.write("started pid \(proc.processIdentifier)\n")

        waitForServer(deadline: startupDeadline ?? Date().addingTimeInterval(startupBudget))
    }

    private func waitForServer(deadline: Date) {
        let deadline = deadline
        let port = self.port
        SystemCheck.waitForHTTP(port: port, deadline: deadline) { healthy in
            Task { @MainActor in
                guard self.phase == .starting else { return }
                if healthy {
                    self.phase = .running
                    self.store?.write("[skillManage] 服务就绪 http://127.0.0.1:\(port)/\n")
                    if let url = self.serviceURL {
                        self.webView?.load(URLRequest(url: url))
                    }
                } else {
                    self.fail(
                        title: "15 秒内服务没有起来",
                        detail: """
                        http://127.0.0.1:\(port)/ 一直没有返回 HTTP 200。

                        日志最后 \(lastLogLines) 行（\(self.store?.fileURL.path ?? "")）：
                        \(self.store?.tail(lastLogLines) ?? "(无日志)")
                        """
                    )
                }
            }
        }
    }

    private func childDidExit(status: Int32) {
        guard phase != .quitting, phase != .failed else { return }
        if phase == .starting {
            fail(
                title: "skill-browser.py 启动后立即退出",
                detail: """
                python 以退出码 \(status) 结束，服务没能启动。

                日志最后 \(lastLogLines) 行（\(self.store?.fileURL.path ?? "")）：
                \(self.store?.tail(lastLogLines) ?? "(无日志)")
                """
            )
        } else {
            phase = .failed
            stopChild()
            showErrorPage(
                title: "本地服务已退出（code \(status)）",
                detail: store?.tail(lastLogLines) ?? "(无日志)")
            let alert = NSAlert()
            alert.alertStyle = .critical
            alert.messageText = "本地服务已退出"
            alert.informativeText = """
            skill-browser.py 以退出码 \(status) 结束，页面已不可用。
            日志：\(store?.fileURL.path ?? "")

            日志最后 \(lastLogLines) 行：
            \(store?.tail(lastLogLines) ?? "(无日志)")
            """
            alert.addButton(withTitle: "退出")
            NSApp.activate(ignoringOtherApps: true)
            alert.runModal()
            NSApp.terminate(nil)
        }
    }

    // MARK: failure handling

    private func fail(title: String, detail: String) {
        guard phase != .failed else { return }
        phase = .failed
        store?.write("\n[skillManage] 启动失败：\(title)\n")
        stopChild()
        showErrorPage(title: title, detail: detail)

        let alert = NSAlert()
        alert.alertStyle = .critical
        alert.messageText = title
        alert.informativeText = detail
        alert.addButton(withTitle: "退出")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
        NSApp.terminate(nil)
    }

    // MARK: child process control

    /// Terminates only the python process this app spawned (never `pkill python`).
    private func stopChild() {
        guard let proc = child else { return }
        child = nil
        if proc.isRunning {
            store?.write("[skillManage] 结束 python pid \(proc.processIdentifier)\n")
            proc.terminate()                        // SIGTERM
            let deadline = Date().addingTimeInterval(3)
            while proc.isRunning && Date() < deadline {
                usleep(50_000)
            }
            if proc.isRunning {
                kill(proc.processIdentifier, SIGKILL)   // last resort, same pid only
                proc.waitUntilExit()
            }
        }
    }

    // MARK: window delegate

    func windowWillClose(_ notification: Notification) {
        // The single window closing quits the app; applicationWillTerminate stops the child.
        phase = .quitting
        NSApp.terminate(nil)
    }
}

// MARK: - entry point

// main.swift top-level code is not @MainActor-isolated in Swift 5 language mode,
// but it does run on the main thread, so assumeIsolated is accurate here.
MainActor.assumeIsolated {
    let application = NSApplication.shared
    let appDelegate = AppDelegate()
    application.delegate = appDelegate
    application.setActivationPolicy(.regular)
    application.run()
}
