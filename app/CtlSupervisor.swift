// CtlSupervisor
// 以子进程托管控制服务：退出后 3 秒重启，连续 5 次失败后进入"异常"。
import Foundation

/// 看护 `python -m unione_ctl` 子进程。
final class CtlSupervisor {
    /// 看护状态。
    enum State { case stopped, starting, running, external, failed }

    /// 状态变化回调（主线程）。
    var onChange: (() -> Void)?
    private(set) var state: State = .stopped { didSet { if oldValue != state { notify() } } }

    private var process: Process?
    private var failures = 0                // 连续失败次数
    private var startedAt = Date()
    private var wantRunning = false         // 应用是否希望控制服务保持运行（退出/手动停止时为 false）
    private let maxFailures = 5
    private let restartDelay: TimeInterval = 3

    private func notify() { DispatchQueue.main.async { self.onChange?() } }

    /// 启动（或重启）控制服务；清零失败计数。主线程调用。
    func start() {
        wantRunning = true
        failures = 0
        launch()
    }

    /// 重启：先终止现有子进程再启动。用于菜单"重启控制服务"。
    func restart() {
        terminate()
        start()
    }

    /// 应用退出时调用：不再重启，终止子进程（SIGTERM，最多等 5 秒，之后 SIGKILL）。
    /// 只停控制服务，不触碰网关/数据库容器。
    func shutdown() {
        wantRunning = false
        terminate()
    }

    private func terminate() {
        guard let p = process, p.isRunning else { process = nil; return }
        process = nil
        p.terminationHandler = nil
        p.terminate()
        let deadline = Date().addingTimeInterval(5)
        while p.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
        if p.isRunning { kill(p.processIdentifier, SIGKILL); p.waitUntilExit() }
    }

    /// 构造子进程 PATH：继承 PATH 在前，其后追加常见 docker 目录（不写死用户名，用 $HOME）。
    /// 只追加实际存在的目录，已有目录不重复（保持原有优先级）。
    /// - Parameter inherited: 当前进程继承来的 PATH（可能为 nil 或系统最小值）。
    /// - Returns: 以冒号连接的 PATH。
    static func buildPATH(_ inherited: String?) -> String {
        let home = NSHomeDirectory()
        let extras = [
            home + "/.docker/bin",
            "/usr/local/bin",
            "/opt/homebrew/bin",
            "/Applications/Docker.app/Contents/Resources/bin",
        ]
        var parts = (inherited ?? "").split(separator: ":").map(String.init).filter { !$0.isEmpty }
        if parts.isEmpty { parts = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"] }
        var seen = Set(parts)
        for d in extras where !seen.contains(d) {
            var isDir: ObjCBool = false
            if FileManager.default.fileExists(atPath: d, isDirectory: &isDir), isDir.boolValue {
                parts.append(d); seen.insert(d)
            }
        }
        return parts.joined(separator: ":")
    }

    /// 判断 pid 对应进程是否存活（kill(pid,0)：成功或 EPERM 均视为存活）。
    /// - Parameter pid: 进程号。
    static func isAlive(_ pid: Int32) -> Bool {
        guard pid > 0 else { return false }
        return kill(pid, 0) == 0 || errno == EPERM
    }

    /// 拉起子进程。
    private func launch() {
        let repo = AppConfig.repoRoot
        guard !repo.isEmpty, FileManager.default.fileExists(atPath: repo + "/lib/unione_ctl") else {
            NSLog("UniOne: 找不到仓库 lib/unione_ctl（UNIONE_REPO=%@）", repo)
            state = .failed
            return
        }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: AppConfig.python)
        var args = ["-m", "unione_ctl", "--home", AppConfig.home]
        if let port = AppConfig.portOverride { args += ["--port", String(port)] }
        p.arguments = args
        var env = ProcessInfo.processInfo.environment
        env["PYTHONPATH"] = repo + "/lib"
        env["UNIONE_HOME"] = AppConfig.home
        // 登录项/launchd 拉起时 PATH 只有系统最小目录，
        // 补全 docker 常见目录，否则控制服务找不到 docker 而误判"Docker 未运行"。
        env["PATH"] = Self.buildPATH(env["PATH"])
        p.environment = env
        p.currentDirectoryURL = URL(fileURLWithPath: repo)
        // 子进程 stdout/stderr 追加到 logs/app-ctl.out（控制服务自身日志在 logs/ctl.log）
        let logDir = AppConfig.home + "/logs"
        try? FileManager.default.createDirectory(atPath: logDir, withIntermediateDirectories: true,
                                                 attributes: [.posixPermissions: 0o700])
        let outPath = logDir + "/app-ctl.out"
        if !FileManager.default.fileExists(atPath: outPath) {
            FileManager.default.createFile(atPath: outPath, contents: nil, attributes: [.posixPermissions: 0o600])
        }
        if let h = FileHandle(forWritingAtPath: outPath) {
            h.seekToEndOfFile()
            p.standardOutput = h
            p.standardError = h
        }
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async { self?.exited(proc) }
        }
        do {
            try p.run()
            process = p
            startedAt = Date()
            state = .starting
            // 就绪判定交给 StatusController 的概览轮询；这里 2 秒后若仍存活则视为运行中
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
                if let s = self, s.process === p, p.isRunning, s.state == .starting { s.state = .running }
            }
        } catch {
            NSLog("UniOne: 启动控制服务失败：%@", "\(error)")
            registerFailure()
        }
    }

    /// 外部实例不可达（连续多次读不到概览）时由 StatusController 调用。
    /// pid 文件指向的进程已不在 → 清陈旧 run 文件并由本应用自行启动；进程仍存活（挂死）→ 不动，
    /// 菜单显示“控制服务未运行”并提供“重启控制服务”（无法替他人进程善后）。
    func externalLost() {
        guard state == .external, wantRunning else { return }
        if let ps = AppConfig.runFile("ctl.pid"), let pid = Int32(ps), Self.isAlive(pid) { return }
        for n in ["ctl.pid", "ctl.port", "ctl.token"] {
            try? FileManager.default.removeItem(atPath: AppConfig.home + "/run/" + n)
        }
        start()
    }

    /// 子进程退出处理。
    private func exited(_ proc: Process) {
        guard proc === process else { return }   // 已被 terminate()/重启替换
        process = nil
        guard wantRunning else { state = .stopped; return }
        if proc.terminationStatus == 1, let ps = AppConfig.runFile("ctl.pid"), let pid = Int32(ps) {
            if Self.isAlive(pid) {
                // 退出码 1 = 已有实例在运行（B/控制服务约定）：不重启，转为"外部实例"，菜单照常读其状态
                state = .external
                return
            }
            // pid 文件指向的进程已不在 = 陈旧文件
            // （上次被 SIGKILL 遗留）。清理后走下面的失败重启流程，由本应用自行启动。
            for n in ["ctl.pid", "ctl.port", "ctl.token"] {
                try? FileManager.default.removeItem(atPath: AppConfig.home + "/run/" + n)
            }
        }
        if Date().timeIntervalSince(startedAt) > 60 { failures = 0 }  // 稳定运行过则不累计
        registerFailure()
    }

    private func registerFailure() {
        failures += 1
        if failures >= maxFailures { state = .failed; return }
        state = .starting
        DispatchQueue.main.asyncAfter(deadline: .now() + restartDelay) { [weak self] in
            guard let s = self, s.wantRunning, s.process == nil else { return }
            s.launch()
        }
    }
}
