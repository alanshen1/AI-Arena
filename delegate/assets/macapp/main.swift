// Delegate.app: start the service, open the page, confirm logins in a native window.
//
// A login is approved only when the person clicks 确认; nothing is approved
// automatically and Return never approves. The service is reached only through
// the Unix socket inside the data root. Build with ./build.sh.
//
// Arguments other than --no-browser and --data-root are passed to the service.
import AppKit

struct Pending { let id: String; let origin: String; let expires: Date }

// ---------------------------------------------------------------- control channel
func controlCall(_ path: String, _ message: [String: Any]) -> [String: Any]? {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { return nil }
    defer { close(fd) }
    var tv = timeval(tv_sec: 3, tv_usec: 0)
    var on: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))
    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let bytes = Array(path.utf8)
    guard bytes.count < MemoryLayout.size(ofValue: addr.sun_path) else { return nil }
    withUnsafeMutableBytes(of: &addr.sun_path) { $0.copyBytes(from: bytes) }
    let connected = withUnsafePointer(to: &addr) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard connected == 0, var out = try? JSONSerialization.data(withJSONObject: message) else { return nil }
    out.append(10)
    guard out.withUnsafeBytes({ write(fd, $0.baseAddress, $0.count) }) == out.count else { return nil }
    var reply = Data()
    var buf = [UInt8](repeating: 0, count: 4096)
    while !reply.contains(10) {
        let n = read(fd, &buf, buf.count)
        if n <= 0 { break }
        reply.append(contentsOf: buf[0..<n])
    }
    return (try? JSONSerialization.jsonObject(with: reply)) as? [String: Any]
}

// ---------------------------------------------------------------- login shell environment
/// Finder gives apps a minimal environment. Use what a Terminal window would
/// have, so that python3, claude and codex resolve to the same programs.
///
/// The shell's startup files are the user's and can do anything: start an agent
/// that keeps the shell's output open after the shell has exited, or wait for
/// input that never comes. Reading "to end of file" then never returns and the
/// app sits there with no service and no message. So the read stops when the
/// output ends, or half a second after the shell has exited, or after 15
/// seconds, whichever comes first, and what was read by then is used.
final class ShellOutput {
    let lock = NSLock()
    var data = Data()
    func append(_ chunk: Data) { lock.lock(); data.append(chunk); lock.unlock() }
    func text() -> String { lock.lock(); defer { lock.unlock() }; return String(decoding: data, as: UTF8.self) }
}

func loginEnvironment(_ note: (String) -> Void) -> [String: String] {
    var env = ProcessInfo.processInfo.environment
    let marker = "__DELEGATE_ENV__"
    let p = Process()
    p.executableURL = URL(fileURLWithPath: env["SHELL"] ?? "/bin/zsh")
    p.arguments = ["-ilc", "printf '\(marker)'; /usr/bin/env -0"]
    p.standardInput = FileHandle.nullDevice
    p.standardError = FileHandle.nullDevice
    let pipe = Pipe()
    p.standardOutput = pipe
    let reader = pipe.fileHandleForReading
    let output = ShellOutput()
    let ended = DispatchSemaphore(value: 0)
    reader.readabilityHandler = { handle in
        let chunk = handle.availableData
        if chunk.isEmpty { handle.readabilityHandler = nil; ended.signal() } else { output.append(chunk) }
    }
    if (try? p.run()) != nil {
        let deadline = Date().addingTimeInterval(15)
        var exited: Date?
        while ended.wait(timeout: .now() + 0.1) == .timedOut {
            if !p.isRunning {
                // The shell is done. Whatever still holds its output is not going to print the environment.
                if let since = exited { if Date().timeIntervalSince(since) > 0.5 { break } } else { exited = Date() }
            } else if Date() > deadline {
                kill(p.processIdentifier, SIGKILL)
                note("login shell did not finish within 15 s; continuing with the environment read so far")
                break
            }
        }
        reader.readabilityHandler = nil
        p.waitUntilExit()
        let text = output.text()
        if let r = text.range(of: marker) {
            var items = text[r.upperBound...].split(separator: "\0", omittingEmptySubsequences: false)
            if !items.isEmpty { items.removeLast() }       // every entry ends with NUL; a cut-off last one is dropped
            for item in items {
                guard let eq = item.firstIndex(of: "=") else { continue }
                env[String(item[..<eq])] = String(item[item.index(after: eq)...])
            }
        } else {
            note("login shell printed no environment; python3 and the model tools are looked up on the default PATH")
        }
    } else {
        reader.readabilityHandler = nil
    }
    env["PATH"] = (env["PATH"] ?? "") + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    if env["LANG"] == nil { env["LANG"] = "en_US.UTF-8" }
    for key in ["PWD", "OLDPWD", "SHLVL", "_"] { env[key] = nil }
    env["PYTHONUNBUFFERED"] = "1"          // the log must be complete if startup fails
    return env
}

// ---------------------------------------------------------------- app
final class AppDelegate: NSObject, NSApplicationDelegate {
    // A packaged app carries the service in Contents/Resources/delegate and runs that copy
    // wherever the app is put. A development build has none and runs the delegate folder
    // it sits next to.
    let project: URL = {
        if let bundled = Bundle.main.resourceURL, FileManager.default.fileExists(
            atPath: bundled.appendingPathComponent("delegate/delegate_server.py").path) {
            return bundled
        }
        return Bundle.main.bundleURL.deletingLastPathComponent()
    }()
    // DELEGATE_LOG_PATH is for trying the app out without touching the real log.
    let logURL: URL = {
        if let path = ProcessInfo.processInfo.environment["DELEGATE_LOG_PATH"], !path.isEmpty {
            return URL(fileURLWithPath: path)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Logs/AI Arena Delegate.log")
    }()
    static let logLimit: UInt64 = 5 * 1024 * 1024
    let work = DispatchQueue(label: "delegate.control")
    var root = ""
    var openBrowser = true
    var serverArgs: [String] = []
    var child: Process?                     // set only if this app started the service
    var port: Int?
    var stopping = false
    var failures = 0
    var seen = Set<String>()
    var queue: [Pending] = []
    var current: Pending?
    var alert: NSAlert?
    var signals: [DispatchSourceSignal] = []

    var socketPath: String { root + "/control.sock" }

    func status() -> [String: Any]? {
        guard let r = controlCall(socketPath, ["op": "status"]), r["ok"] as? Bool == true else { return nil }
        return r
    }

    func applicationDidFinishLaunching(_ note: Notification) {
        parseArguments()
        for sig in [SIGTERM, SIGINT, SIGHUP] {
            signal(sig, SIG_IGN)
            let s = DispatchSource.makeSignalSource(signal: sig, queue: .main)
            s.setEventHandler { self.quit() }
            s.resume()
            signals.append(s)
        }
        work.async { self.start() }
    }

    func parseArguments() {
        root = ProcessInfo.processInfo.environment["DELEGATE_DATA_ROOT"] ?? ""
        var args = Array(CommandLine.arguments.dropFirst())
        while !args.isEmpty {
            let a = args.removeFirst()
            if a == "--no-browser" { openBrowser = false }
            else if a == "--data-root", !args.isEmpty { root = args.removeFirst() }
            else if a.hasPrefix("--data-root=") { root = String(a.dropFirst(12)) }
            else if a.hasPrefix("-psn_") { continue }
            else { serverArgs.append(a) }
        }
        if root.isEmpty {
            root = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent("Library/Application Support/AI Arena Delegate").path
        }
        root = URL(fileURLWithPath: (root as NSString).expandingTildeInPath).path
    }

    // -- start (background queue) ------------------------------------------
    func start() {
        var info = status()
        if info == nil {
            guard FileManager.default.fileExists(
                atPath: project.appendingPathComponent("delegate/delegate_server.py").path) else {
                return fail("找不到 Delegate 服务",
                            "应用包里没有服务，旁边也没有 delegate 文件夹。请重新安装 Delegate.app，"
                            + "或把它和 delegate 文件夹放在同一个文件夹里。")
            }
            prepareLog()
            note("服务目录：\(project.appendingPathComponent("delegate").path)")
            let env = loginEnvironment { self.note($0) }
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/usr/bin/env")
            // Every pattern is offered, so both P2 switches are on (D96). The service itself
            // keeps them off by default: started from a terminal without them it runs as P1.
            p.arguments = ["python3", "-B", "-m", "delegate.delegate_server", "--data-root", root,
                           "--enable-review", "--enable-coordination"] + serverArgs
            p.currentDirectoryURL = project
            p.environment = env
            p.standardInput = FileHandle.nullDevice
            let log = try? FileHandle(forWritingTo: logURL)
            let offset = (try? log?.seekToEnd()) ?? 0
            p.standardOutput = log ?? FileHandle.nullDevice
            p.standardError = log ?? FileHandle.nullDevice
            // Publish the child on the main thread, unless Quit came first.
            let launched: Bool = DispatchQueue.main.sync {
                if stopping { return false }
                guard (try? p.run()) != nil else { return false }
                child = p
                return true
            }
            if !launched {
                return fail("Delegate 没有启动成功", "无法运行 python3。")
            }
            let deadline = Date().addingTimeInterval(30)
            while info == nil {
                if !p.isRunning || Date() > deadline {
                    return fail("Delegate 没有启动成功", logTail(from: offset))
                }
                Thread.sleep(forTimeInterval: 0.3)
                info = status()
            }
        }
        let p = info?["port"] as? Int
        DispatchQueue.main.async {
            self.port = p
            if self.openBrowser { self.openPage() }
        }
        poll()
    }

    /// The log only ever grew. Keep one earlier file: past 5 MB the current log becomes
    /// ".1", replacing the one before it, and a new log starts. Done only here, before the
    /// service is handed the file, and only by the app that starts the service.
    func prepareLog() {
        let fm = FileManager.default
        try? fm.createDirectory(at: logURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        let size = ((try? fm.attributesOfItem(atPath: logURL.path))?[.size] as? NSNumber)?.uint64Value ?? 0
        if size > AppDelegate.logLimit {
            let earlier = logURL.appendingPathExtension("1")
            try? fm.removeItem(at: earlier)
            try? fm.moveItem(at: logURL, to: earlier)
        }
        if !fm.fileExists(atPath: logURL.path) {
            fm.createFile(atPath: logURL.path, contents: nil, attributes: [.posixPermissions: 0o600])
        }
    }

    /// One line from the app itself, so a start that went wrong can be explained afterwards.
    func note(_ text: String) {
        guard let h = try? FileHandle(forWritingTo: logURL) else { return }
        defer { try? h.close() }
        _ = try? h.seekToEnd()
        let stamp = ISO8601DateFormatter().string(from: Date())
        h.write(Data("[\(stamp)] Delegate.app: \(text)\n".utf8))
    }

    func logTail(from offset: UInt64) -> String {
        guard let h = try? FileHandle(forReadingFrom: logURL) else { return "日志：\(logURL.path)" }
        try? h.seek(toOffset: offset)
        let text = String(decoding: h.readDataToEndOfFile(), as: UTF8.self)
        let lines = text.split(separator: "\n").suffix(6).joined(separator: "\n")
        return (lines.isEmpty ? "服务没有输出。" : lines) + "\n\n日志：\(logURL.path)"
    }

    func fail(_ title: String, _ detail: String) {
        DispatchQueue.main.async {
            if self.stopping { return }
            NSApp.activate(ignoringOtherApps: true)
            let a = NSAlert()
            a.alertStyle = .critical
            a.messageText = title
            a.informativeText = detail
            a.addButton(withTitle: "退出")
            a.runModal()
            self.quit()
        }
    }

    // -- poll (background queue) -------------------------------------------
    func poll() {
        let reply = controlCall(socketPath, ["op": "pending"])
        DispatchQueue.main.async { self.received(reply) }
        work.asyncAfter(deadline: .now() + 1) { self.poll() }
    }

    func received(_ reply: [String: Any]?) {
        if stopping { return }
        guard let items = reply?["pending"] as? [[String: Any]] else {
            failures += 1
            // Only our own child having exited proves the service is gone; then three misses
            // are enough. In every other case it may be restarting: a restart from the page
            // keeps the process id and is silent for several seconds, and an app that attached
            // to a service it did not start has no process to ask. Allow about a minute.
            let childGone = child != nil && !(child?.isRunning ?? false)
            if failures >= (childGone ? 3 : 60) { quit() }     // the service has stopped
            return
        }
        if failures > 0 {                      // back after a gap, possibly a restart: ask where it listens now
            work.async {
                guard let p = self.status()?["port"] as? Int else { return }
                DispatchQueue.main.async { self.port = p }
            }
        }
        failures = 0
        var live = Set<String>()
        for item in items {
            guard let id = item["request_id"] as? String else { continue }
            live.insert(id)
            if seen.insert(id).inserted {
                queue.append(Pending(id: id, origin: item["origin"] as? String ?? "未知",
                                     expires: Date().addingTimeInterval(Double(item["expires_in"] as? Int ?? 60))))
            }
        }
        seen.formIntersection(live)
        queue.removeAll { !live.contains($0.id) }
        if let c = current, !live.contains(c.id) { closeAlert() }     // expired
        showNext()
    }

    // -- login window ------------------------------------------------------
    func showNext() {
        guard current == nil, !queue.isEmpty else { return }
        let item = queue.removeFirst()
        current = item
        let a = NSAlert()
        a.messageText = "确认登录 Delegate？"
        a.informativeText = "登录编号：\(item.id)\n来自：\(item.origin)\n\n编号与页面显示的一致时才点“确认”。"
        let yes = a.addButton(withTitle: "确认")
        let no = a.addButton(withTitle: "拒绝")
        yes.keyEquivalent = ""                // Return must never approve
        no.keyEquivalent = "\u{1b}"
        a.layout()
        // Shown without runModal so that Quit keeps working while it is open.
        yes.target = self; yes.action = #selector(approve)
        no.target = self; no.action = #selector(deny)
        alert = a
        let w = a.window
        w.title = "Delegate"
        w.level = .floating
        w.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        w.initialFirstResponder = nil
        w.center()
        NSApp.activate(ignoringOtherApps: true)
        w.makeKeyAndOrderFront(nil)
        w.orderFrontRegardless()
        w.makeFirstResponder(nil)
        NSApp.requestUserAttention(.criticalRequest)
    }

    func closeAlert() {
        alert?.window.orderOut(nil)
        alert = nil
        current = nil
    }

    @objc func approve() { decide("approve") }
    @objc func deny() { decide("deny") }

    func decide(_ op: String) {
        guard let item = current else { return }
        closeAlert()
        work.async {
            let ok = controlCall(self.socketPath, ["op": op, "id": item.id])?["ok"] as? Bool ?? false
            DispatchQueue.main.async {
                if self.stopping { return }
                if !ok {
                    let a = NSAlert()
                    a.messageText = "该编号已过期"
                    a.informativeText = "请刷新页面后重试。"
                    a.runModal()
                } else if op == "approve", self.queue.isEmpty {
                    NSApp.hide(nil)           // give focus back to the browser
                }
                self.showNext()
            }
        }
    }

    // -- menu, Dock and quit -----------------------------------------------
    @objc func openPage() {
        if let port = port, let url = URL(string: "http://127.0.0.1:\(port)") { NSWorkspace.shared.open(url) }
    }

    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        if let w = alert?.window { w.makeKeyAndOrderFront(nil) } else { openPage() }
        return false
    }

    /// Quit from code that runs on the main dispatch queue. `terminate` waits in a
    /// nested run loop for the reply below; the main queue is serial, so a block
    /// that calls it directly keeps every later main-queue block from running.
    /// Run-loop blocks are not part of that queue and still run while it waits.
    func onRunLoop(_ block: @escaping () -> Void) {
        RunLoop.main.perform(inModes: [.common, .default, .modalPanel], block: block)
        CFRunLoopWakeUp(CFRunLoopGetMain())
    }

    func quit() { onRunLoop { NSApp.terminate(nil) } }

    func applicationShouldTerminate(_ app: NSApplication) -> NSApplication.TerminateReply {
        if stopping { return .terminateLater }
        stopping = true
        closeAlert()
        guard let p = child, p.isRunning else { return .terminateNow }
        p.terminate()
        DispatchQueue.global().async {
            let deadline = Date().addingTimeInterval(30)
            while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.1) }
            self.onRunLoop {
                if p.isRunning {
                    let a = NSAlert()
                    a.messageText = "Delegate 仍在收尾"
                    a.informativeText = "服务进程号 \(p.processIdentifier)，收尾完成后会自行退出。"
                    a.runModal()
                }
                NSApp.reply(toApplicationShouldTerminate: true)
            }
        }
        return .terminateLater
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
let bar = NSMenu(), slot = NSMenuItem(), menu = NSMenu()
let open = menu.addItem(withTitle: "打开页面", action: #selector(AppDelegate.openPage), keyEquivalent: "o")
open.target = delegate
menu.addItem(.separator())
menu.addItem(withTitle: "退出 Delegate", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
slot.submenu = menu
bar.addItem(slot)
app.mainMenu = bar
app.run()
