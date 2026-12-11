// UniOne 菜单栏常驻应用入口。LSUIElement=1：无 Dock 图标。
//
// 命令行（均可选，主要供测试使用）:
//   UniOne --home 目录   数据目录（默认 $UNIONE_HOME 或 ~/.unione）
//   UniOne --port 端口   透传给控制服务
//   UniOne --show-settings  启动后立即打开设置窗口
// 环境变量: UNIONE_HOME / UNIONE_REPO（仓库根）/ UNIONE_PYTHON
import AppKit

final class AppDelegate: NSObject, NSApplicationDelegate {
    let supervisor = CtlSupervisor()
    var status: StatusController!
    var settings: SettingsWindow!

    /// 先注册 URL scheme 处理（必须早于 didFinishLaunching，否则冷启动的 open unione://settings 会丢）。
    func applicationWillFinishLaunching(_ n: Notification) {
        NSAppleEventManager.shared().setEventHandler(self, andSelector: #selector(handleURL(_:reply:)),
                                                     forEventClass: AEEventClass(kInternetEventClass),
                                                     andEventID: AEEventID(kAEGetURL))
    }

    func applicationDidFinishLaunching(_ n: Notification) {
        // 单实例：已有同 bundle id 的另一实例则唤起它并退出
        if let bid = Bundle.main.bundleIdentifier {
            let others = NSRunningApplication.runningApplications(withBundleIdentifier: bid)
                .filter { $0.processIdentifier != ProcessInfo.processInfo.processIdentifier }
            if let o = others.first { o.activate(); exit(0) }
        }
        buildMainMenu()
        supervisor.start()
        status = StatusController(supervisor: supervisor)
        settings = SettingsWindow(status: status)
        status.openSettings = { [weak self] in self?.settings.show() }
        if CommandLine.arguments.contains("--show-settings") || pendingSettings {
            // 控制服务刚拉起，等其就绪（令牌出现且概览可读，最多 30 秒）再载入
            settings.showWhenReady()
        }
    }

    /// 退出时只停控制服务子进程，不停网关/数据库容器。
    func applicationWillTerminate(_ n: Notification) { supervisor.shutdown() }

    private var pendingSettings = false
    /// unione://settings：打开设置窗口；其他 host 忽略（unione://quit 已删除）。
    @objc func handleURL(_ event: NSAppleEventDescriptor, reply: NSAppleEventDescriptor) {
        guard let s = event.paramDescriptor(forKeyword: AEKeyword(keyDirectObject))?.stringValue,
              let u = URL(string: s), u.scheme == "unione", u.host == "settings" else { return }
        if settings == nil { pendingSettings = true } else { settings.show() }
    }

    /// 最小主菜单：⌘Q 退出 + 编辑菜单（WKWebView 内 ⌘C/⌘V/⌘A 依赖响应链上的编辑菜单项）。
    private func buildMainMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem(); main.addItem(appItem)
        let appMenu = NSMenu(); appItem.submenu = appMenu
        appMenu.addItem(withTitle: L("quit"), action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        let editItem = NSMenuItem(); main.addItem(editItem)
        let edit = NSMenu(title: L("edit")); editItem.submenu = edit
        edit.addItem(withTitle: L("cut"), action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        edit.addItem(withTitle: L("copy"), action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        edit.addItem(withTitle: L("paste"), action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        edit.addItem(withTitle: L("selectAll"), action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        NSApp.mainMenu = main
    }
}

// SIGTERM/SIGINT（如 kill、关机脚本）走正常退出路径，保证 applicationWillTerminate 里停掉控制服务子进程
var signalSources: [DispatchSourceSignal] = []
for sig in [SIGTERM, SIGINT] {
    signal(sig, SIG_IGN)
    let src = DispatchSource.makeSignalSource(signal: sig, queue: .main)
    src.setEventHandler { NSApp.terminate(nil) }
    src.resume()
    signalSources.append(src)
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
