// 应用配置：数据目录、仓库路径、Python 解释器、控制服务端口/令牌读取。
import Foundation

/// 全应用共用的路径与运行参数解析。
enum AppConfig {
    /// 默认控制服务端口（settings.control_port 默认值）。
    static let defaultPort = 4390

    /// 数据目录。优先级：命令行 `--home 目录` > 环境变量 UNIONE_HOME > $HOME/.unione。
    static var home: String = {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--home"), i + 1 < args.count {
            return (args[i + 1] as NSString).expandingTildeInPath
        }
        if let env = ProcessInfo.processInfo.environment["UNIONE_HOME"], !env.isEmpty {
            return (env as NSString).expandingTildeInPath
        }
        return NSHomeDirectory() + "/.unione"
    }()

    /// 仓库根（其下 lib/ 放 unione_ctl）。优先级：环境变量 UNIONE_REPO > Info.plist 的 UniOneRepoRoot（build.sh 构建时写入）。
    static var repoRoot: String {
        if let env = ProcessInfo.processInfo.environment["UNIONE_REPO"], !env.isEmpty {
            return (env as NSString).expandingTildeInPath
        }
        return (Bundle.main.object(forInfoDictionaryKey: "UniOneRepoRoot") as? String) ?? ""
    }

    /// Python 解释器：环境变量 UNIONE_PYTHON，否则在 PATH 与常见目录（Homebrew、/usr/local、系统）中找第一个 python3。
    static var python: String {
        if let env = ProcessInfo.processInfo.environment["UNIONE_PYTHON"], !env.isEmpty {
            return (env as NSString).expandingTildeInPath
        }
        let path = ProcessInfo.processInfo.environment["PATH"] ?? ""
        let dirs = path.split(separator: ":").map(String.init)
            + ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"]
        for dir in dirs {
            let candidate = dir + "/python3"
            if FileManager.default.isExecutableFile(atPath: candidate) { return candidate }
        }
        return "/usr/bin/python3"
    }

    /// 命令行 `--port 端口`（可选，转交控制服务；测试用以避开 4390）。
    static var portOverride: Int? = {
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--port"), i + 1 < args.count { return Int(args[i + 1]) }
        return nil
    }()

    /// 读取 run/<name> 文件内容（去首尾空白），不存在返回 nil。
    static func runFile(_ name: String) -> String? {
        guard let s = try? String(contentsOfFile: home + "/run/" + name, encoding: .utf8) else { return nil }
        let t = s.trimmingCharacters(in: .whitespacesAndNewlines)
        return t.isEmpty ? nil : t
    }

    /// 当前控制服务端口：run/ctl.port > --port > 默认 4390。
    static var port: Int {
        if let s = runFile("ctl.port"), let p = Int(s) { return p }
        return portOverride ?? defaultPort
    }

    /// 当前会话令牌（run/ctl.token，控制服务每次启动更换）。
    static var token: String? { runFile("ctl.token") }

    /// 控制服务根地址。
    static var baseURL: URL { URL(string: "http://127.0.0.1:\(port)")! }
}
