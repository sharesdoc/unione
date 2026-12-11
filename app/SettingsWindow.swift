// SettingsWindow；（剪贴板桥接）
// 设置窗口：NSWindow + NSToolbar（同款菜单入口）+ WKWebView 加载控制服务页面。
import AppKit
import WebKit

final class SettingsWindow: NSObject, NSToolbarDelegate, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
    /// URL 是否属于控制服务同源（http://127.0.0.1:<当前端口>）。
    /// 设计未规定外链处理，按保守策略：非同源一律拒绝（不交系统浏览器）。
    /// - Parameter u: 待判断 URL。
    static func isSameOrigin(_ u: URL?, port: Int) -> Bool {
        guard let u = u else { return false }
        return u.scheme == "http" && u.host == "127.0.0.1" && (u.port ?? 80) == port
    }

    private let window: NSWindow
    /// 供下载扩展弹出“存储”对话框用（window 是 private）。
    fileprivate var settingsWindowForSheet: NSWindow { window }
    /// 进行中的导出下载：强引用 WKDownload（其 delegate 为弱引用），记录临时文件与最终目标。
    fileprivate var pendingDownloads: [ObjectIdentifier: (AnyObject, URL, URL)] = [:]
    private let web: WKWebView
    private let status: StatusController
    private var toolbarItem: NSMenuToolbarItem?
    private var loadedToken: String?
    private var loadedPort: Int = 0
    private var loadFailed = true

    /// 剪贴板桥接脚本：页面优先走原生 navigator.clipboard；若被 WKWebView 拒绝则回退到 Swift 写剪贴板。
    /// 页面代码无需改动（ui.js 已自带 execCommand 兜底，此处是第二层保险）。
    private static let bridgeJS = """
    (function(){
      var post=function(t){try{window.webkit.messageHandlers.unioneCopy.postMessage(String(t));}catch(e){}};
      var c=navigator.clipboard; if(!c) return;
      var w=c.writeText&&c.writeText.bind(c), wr=c.write&&c.write.bind(c);
      if(w){c.writeText=function(t){return w(t).catch(function(){post(t);});};}
      if(wr){c.write=function(items){return wr(items).catch(function(){
        return Promise.all(items.map(function(i){return i.getType('text/plain').then(function(b){return b.text();});}))
          .then(function(a){post(a.join(''));});});};}
    })();
    """

    init(status: StatusController) {
        self.status = status
        let cfg = WKWebViewConfiguration()
        let ucc = WKUserContentController()
        ucc.addUserScript(WKUserScript(source: SettingsWindow.bridgeJS, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        cfg.userContentController = ucc
        web = WKWebView(frame: .zero, configuration: cfg)
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1100, height: 760),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable],
                          backing: .buffered, defer: false)
        super.init()
        window.appearance = Self.appearance(for: Self.savedTheme)   // 沿用上次选的外观
        ucc.add(self, name: "unioneCopy")
        web.navigationDelegate = self
        web.uiDelegate = self   // <input type=file> 需要它才能弹出“打开”对话框
        window.title = "UniOne"
        window.contentView = web
        window.isReleasedWhenClosed = false          // 关闭只隐藏，保留页面状态
        // 最小 900×600；默认尺寸以参考屏宽 1728 点为基准按屏幕宽度等比放大（只放大窗口，不缩放文字）。
        window.contentMinSize = NSSize(width: Self.minSize.width, height: Self.minSize.height)
        let restored = window.setFrameUsingName("UniOneSettings")   // 有保存过的位置与大小则先恢复
        window.setFrameAutosaveName("UniOneSettings")
        fitToScreen(force: !restored)                                // 首次打开按屏幕算默认尺寸
        if !restored { window.center() }
        let tb = NSToolbar(identifier: "UniOneToolbar")
        tb.delegate = self
        tb.displayMode = .iconOnly
        window.toolbar = tb
        // 窗口被拖到另一块屏幕时，按新屏幕宽度重新等比放大。
        NotificationCenter.default.addObserver(forName: NSWindow.didChangeScreenNotification, object: window,
                                               queue: .main) { [weak self] _ in self?.fitToScreen(force: true) }
        status.onIconChange = { [weak self] img in self?.toolbarItem?.image = img }
        status.onMenuChange = { [weak self] in
            guard let s = self else { return }
            s.toolbarItem?.menu = s.status.makeMenu(forSettingsWindow: true)
        }
    }

    /// 冷启动用。等控制服务就绪（概览读取成功）后再 show，
    /// 每秒检查一次，最多 maxTries 次；超时也 show()（落到提示页，用户可再次打开设置）。
    /// - Parameter tries: 已尝试次数（递归用，外部不传）。
    func showWhenReady(tries: Int = 0) {
        let maxTries = 30
        if tries < maxTries && !(status.isReachable && AppConfig.token != nil) {
            status.poll()
            DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in self?.showWhenReady(tries: tries + 1) }
            return
        }
        show()
    }

    /// 窗口最小内容尺寸（宽 900、高 600），用户确认的下限。
    static let minSize = CGSize(width: 900, height: 600)
    /// 参考屏幕宽度（点）：用户当前显示器 1728×1117；在该屏上默认窗口为 baseSize。
    static let referenceScreenWidth: CGFloat = 1728
    /// 参考屏上的默认内容尺寸。
    static let baseSize = CGSize(width: 1100, height: 760)

    /// 按当前屏幕计算默认内容尺寸：baseSize × (屏宽 / 参考屏宽)，不小于 minSize，不超过屏幕可用区域。
    /// - Parameter screen: 目标屏幕；nil 时取主屏。
    /// - Returns: 内容区尺寸（点）。
    static func preferredSize(for screen: NSScreen?) -> CGSize {
        guard let vf = (screen ?? NSScreen.main)?.visibleFrame else { return baseSize }
        let k = vf.width / referenceScreenWidth
        var w = (baseSize.width * k).rounded(), h = (baseSize.height * k).rounded()
        w = max(minSize.width, min(w, vf.width - 40))
        h = max(minSize.height, min(h, vf.height - 80))
        return CGSize(width: w, height: h)
    }

    /// 让窗口适配所在屏幕。
    /// - Parameter force: true 时总是改成该屏的默认尺寸（换到另一块屏幕时）；
    ///   false 时只修正过小（小于最小尺寸，如旧版保存的窗口）的情况，保留用户手动调整过的大小。
    private func fitToScreen(force: Bool) {
        let cur = window.contentRect(forFrameRect: window.frame).size
        guard force || cur.width < Self.minSize.width || cur.height < Self.minSize.height else { return }
        window.setContentSize(Self.preferredSize(for: window.screen))
    }

    /// 打开设置窗口。令牌或端口变了（后台重启过）或上次载入失败时重新载入。
    /// 后台尚未就绪时不再让用户手动“重启控制服务后重新打开”，
    /// 而是先显示“正在启动”，并自动等待就绪后载入。
    func show() {
        let token = AppConfig.token
        if loadFailed || token != loadedToken || AppConfig.port != loadedPort { load() }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
    }

    /// 等待后台就绪的重试次数（每秒一次）；超过后改为提示，但仍每 3 秒继续尝试。
    private var waitTries = 0
    private var waiting = false

    /// 载入 /ui?t=令牌：后台校验后发 HttpOnly Cookie 并 302 到 /ui。
    /// 后台未就绪（无令牌或概览不可读）时显示等待页并自动重试，就绪后自动载入。
    private func load() {
        guard status.isReachable, let token = AppConfig.token,
              let url = URL(string: AppConfig.baseURL.absoluteString + "/ui?t=" + token) else {
            loadedToken = nil; loadFailed = true
            web.loadHTMLString(Self.notice(waitTries < 30 ? L("waitStarting") : L("waitLong")), baseURL: nil)
            scheduleRetry()
            return
        }
        waitTries = 0
        loadedToken = token; loadedPort = AppConfig.port; loadFailed = false
        web.load(URLRequest(url: url))
    }

    /// 窗口可见且未载入成功时安排下一次尝试：前 30 次每秒一次，之后每 3 秒一次。
    private func scheduleRetry() {
        guard !waiting else { return }
        waiting = true
        let delay: TimeInterval = waitTries < 30 ? 1 : 3
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            guard let s = self else { return }
            s.waiting = false
            guard s.window.isVisible, s.loadFailed else { s.waitTries = 0; return }
            s.waitTries += 1
            s.status.poll()
            s.load()
        }
    }

    private static func notice(_ text: String) -> String {
        "<meta name=color-scheme content='light dark'><body style='font:15px -apple-system;display:flex;align-items:center;justify-content:center;height:90vh;opacity:.7'>\(text)</body>"
    }

    // ---- WKNavigationDelegate ----
    func webView(_ w: WKWebView, didFinish n: WKNavigation!) { runSelfTest(w) }

    /// 导航白名单：仅放行同源 URL 与应用自己载入的 about:blank（loadHTMLString 提示页）；其余拒绝。
    func webView(_ w: WKWebView, decidePolicyFor a: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        let u = a.request.url
        if u?.absoluteString == "about:blank" || Self.isSameOrigin(u, port: AppConfig.port) {
            // 带 download 属性的同源链接（模型页“导出”）转为下载，弹“存储”对话框。
            if #available(macOS 11.3, *), a.shouldPerformDownload, a.request.httpMethod?.uppercased() ?? "GET" == "GET" {
                decisionHandler(.download)
                return
            }
            decisionHandler(.allow)
        } else {
            NSLog("UniOne: 拒绝非同源导航 %@", u?.scheme ?? "?")   // 不记完整 URL，避免令牌/外部地址入日志
            decisionHandler(.cancel)
        }
    }

    /// 页面返回 401/403（令牌过期，如控制服务刚重启而 run/ctl.token 仍是旧值）时标记失败，
    /// 下次打开设置会按最新令牌重新载入； 令牌失效态由页面自身的"会话已失效"提示承担。
    func webView(_ w: WKWebView, decidePolicyFor r: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        if let h = r.response as? HTTPURLResponse, h.statusCode == 401 || h.statusCode == 403, r.isForMainFrame {
            loadFailed = true
            // 后台重启后令牌已换，自动按新令牌重新载入，不要求用户重开窗口。
            if AppConfig.token != loadedToken {
                DispatchQueue.main.async { [weak self] in self?.load() }
            }
        }
        // 附件响应（Content-Disposition: attachment）转为下载，不在窗口里打开。
        // 只有成功响应（200）才转下载；会话失效或后台报错时不弹存储框、不存下错误内容。
        if #available(macOS 11.3, *), let h = r.response as? HTTPURLResponse, h.statusCode == 200,
           let cd = h.value(forHTTPHeaderField: "Content-Disposition"),
           cd.trimmingCharacters(in: .whitespaces).lowercased().hasPrefix("attachment") {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    // ---- 下载与文件选择（模型页导出 / 导入） ----

    @available(macOS 11.3, *)
    func webView(_ w: WKWebView, navigationAction a: WKNavigationAction, didBecome d: WKDownload) { d.delegate = self }

    @available(macOS 11.3, *)
    func webView(_ w: WKWebView, navigationResponse r: WKNavigationResponse, didBecome d: WKDownload) { d.delegate = self }

    /// 页面里 <input type=file> 被点击：弹出系统“打开”对话框，选中的文件交回页面；取消则交回 nil。
    func webView(_ w: WKWebView, runOpenPanelWith p: WKOpenPanelParameters, initiatedByFrame f: WKFrameInfo,
                 completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = p.allowsMultipleSelection
        panel.canChooseDirectories = p.allowsDirectories
        panel.canChooseFiles = true
        panel.beginSheetModal(for: window) { resp in completionHandler(resp == .OK ? panel.urls : nil) }
    }

    /// 联调自检（仅当环境变量 UNIONE_APP_SELFTEST=copy 时执行）：在页面里依次用 ClipboardItem、writeText
    /// 写剪贴板，把"JS 是否成功 + 系统剪贴板实际内容"写入 <home>/logs/app-selftest.txt（实测）。
    private var selfTested = false
    private func runSelfTest(_ w: WKWebView) {
        let mode = ProcessInfo.processInfo.environment["UNIONE_APP_SELFTEST"]
        guard !selfTested, mode == "copy" || mode == "nav", w.url?.path == "/ui" else { return }
        selfTested = true
        let out = AppConfig.home + "/logs/app-selftest.txt"
        func record(_ line: String) {
            let old = (try? String(contentsOfFile: out, encoding: .utf8)) ?? ""
            try? (old + line + "\n").write(toFile: out, atomically: true, encoding: .utf8)
        }
        if mode == "nav" {
            // 回归：页面内脚本跳转到外部地址应被拒绝，窗口仍停在 /ui
            w.evaluateJavaScript("location.href='http://example.com/'") { _, _ in }
            DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
                record("nav: url=\(w.url?.absoluteString ?? "nil") stayed=\(w.url?.host == "127.0.0.1")")
            }
            return
        }
        let js1 = "(async()=>{try{await navigator.clipboard.write([new ClipboardItem({'text/plain':new Blob(['item-ok'],{type:'text/plain'})})]);return 'resolved'}catch(e){return 'rejected:'+e.name}})()"
        let js2 = "(async()=>{try{await navigator.clipboard.writeText('text-ok');return 'resolved'}catch(e){return 'rejected:'+e.name}})()"
        w.callAsyncJavaScript(js1, in: nil, in: .page) { r in
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                record("ClipboardItem: \(r) pasteboard=\(NSPasteboard.general.string(forType: .string) ?? "nil")")
                w.callAsyncJavaScript(js2, in: nil, in: .page) { r2 in
                    DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) {
                        record("writeText: \(r2) pasteboard=\(NSPasteboard.general.string(forType: .string) ?? "nil")")
                    }
                }
            }
        }
    }

    func webView(_ w: WKWebView, didFailProvisionalNavigation n: WKNavigation!, withError e: Error) {
        // 后台正在重启等原因连不上时，进入等待并自动重试。
        loadFailed = true
        loadedToken = nil
        load()
    }

    // ---- 剪贴板桥接 ----
    func userContentController(_ c: WKUserContentController, didReceive m: WKScriptMessage) {
        // 仅接受同源主框架发来的消息
        guard m.name == "unioneCopy", m.frameInfo.isMainFrame,
              Self.isSameOrigin(m.frameInfo.request.url, port: AppConfig.port),
              let s = m.body as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(s, forType: .string)
    }

    // ---- 外观切换----
    /// 外观选项：(保存值, 图标 SF Symbol, 名称)。顺序即工具栏中从左到右的顺序。
    static let themes: [(value: String, symbol: String, label: String)] = [
        ("light", "sun.max.fill", L("themeLight")), ("dark", "moon.fill", L("themeDark")), ("system", "circle.lefthalf.filled", L("themeSystem")),
    ]
    /// UserDefaults 键：保存用户选的外观（light / dark / system），默认 system。
    static let themeKey = "UniOneTheme"
    /// 当前保存的外观；未保存或非法值时为 "system"。
    static var savedTheme: String {
        let v = UserDefaults.standard.string(forKey: themeKey) ?? "system"
        return themes.contains { $0.value == v } ? v : "system"
    }
    /// 外观值 → 窗口外观：light=浅色、dark=深色、其他=nil（跟随系统）。
    /// 页面里的 WKWebView 随窗口外观切换 prefers-color-scheme，因此网页配色无需改动即同步；
    /// 跟随系统时系统切换深浅色，窗口与页面即时跟随。
    /// - Parameter theme: 外观值。
    static func appearance(for theme: String) -> NSAppearance? {
        switch theme {
        case "light": return NSAppearance(named: .aqua)
        case "dark": return NSAppearance(named: .darkAqua)
        default: return nil
        }
    }

    /// 工具栏外观图标组被点击：保存所选外观并立即应用到窗口。
    /// - Parameter g: 外观图标组（单选），selectedIndex 对应 themes 下标；越界时忽略。
    @objc private func themePicked(_ g: NSToolbarItemGroup) {
        guard Self.themes.indices.contains(g.selectedIndex) else { return }
        let v = Self.themes[g.selectedIndex].value
        UserDefaults.standard.set(v, forKey: Self.themeKey)
        window.appearance = Self.appearance(for: v)
    }

    // ---- NSToolbarDelegate：右侧依次为外观图标组（白天/夜晚/跟随系统）与"服务状态"菜单按钮----
    private static let menuItemID = NSToolbarItem.Identifier("UniOneStatusMenu")
    private static let themeItemID = NSToolbarItem.Identifier("UniOneTheme")
    func toolbarAllowedItemIdentifiers(_ t: NSToolbar) -> [NSToolbarItem.Identifier] { [.flexibleSpace, Self.themeItemID, Self.menuItemID] }
    func toolbarDefaultItemIdentifiers(_ t: NSToolbar) -> [NSToolbarItem.Identifier] { [.flexibleSpace, Self.themeItemID, Self.menuItemID] }
    func toolbar(_ t: NSToolbar, itemForItemIdentifier id: NSToolbarItem.Identifier,
                 willBeInsertedIntoToolbar flag: Bool) -> NSToolbarItem? {
        if id == Self.themeItemID {
            // 三个图标单选，悬停显示名称，当前外观为选中态
            // 三个图标同为实心风格，统一字号与粗细，保证视觉大小一致
            let cfg = NSImage.SymbolConfiguration(pointSize: 13, weight: .medium)
            let imgs = Self.themes.map {
                NSImage(systemSymbolName: $0.symbol, accessibilityDescription: $0.label)?.withSymbolConfiguration(cfg) ?? NSImage()
            }
            let g = NSToolbarItemGroup(itemIdentifier: id, images: imgs, selectionMode: .selectOne,
                                       labels: Self.themes.map { $0.label }, target: self, action: #selector(themePicked(_:)))
            g.label = L("appearance")
            g.controlRepresentation = .expanded   // 始终以一组分段按钮展示，选中项高亮
            for (i, sub) in g.subitems.enumerated() { sub.toolTip = Self.themes[i].label }
            g.selectedIndex = Self.themes.firstIndex { $0.value == Self.savedTheme } ?? 2
            return g
        }
        guard id == Self.menuItemID else { return nil }
        let it = NSMenuToolbarItem(itemIdentifier: id)
        it.label = L("serviceStatus")
        // 图标与菜单栏同色（随状态变化/闪烁），并去掉下拉箭头，点图标直接弹菜单。
        it.image = status.statusIcon
        it.menu = status.makeMenu(forSettingsWindow: true)
        it.showsIndicator = false
        toolbarItem = it
        return it
    }
}


// 导出文件的保存位置由用户在系统“存储”对话框里选。
// 先下载到同目录的临时文件，完成后再替换目标：下载失败不会丢掉用户确认替换的原文件；
// 导出文件含密钥明文，落盘后权限设为 0600（只有本人可读写）。
@available(macOS 11.3, *)
extension SettingsWindow: WKDownloadDelegate {
    func download(_ d: WKDownload, decideDestinationUsing r: URLResponse, suggestedFilename name: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = name
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: settingsWindowForSheet) { [weak self] resp in
            guard resp == .OK, let url = panel.url else { completionHandler(nil); return }
            let temp = url.deletingLastPathComponent()
                .appendingPathComponent(".\(url.lastPathComponent).\(UUID().uuidString).part")
            self?.pendingDownloads[ObjectIdentifier(d)] = (d, temp, url)
            completionHandler(temp)
        }
    }

    func downloadDidFinish(_ d: WKDownload) {
        guard let (_, temp, final) = pendingDownloads.removeValue(forKey: ObjectIdentifier(d)) else { return }
        do {
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: temp.path)
            if FileManager.default.fileExists(atPath: final.path) {
                _ = try FileManager.default.replaceItemAt(final, withItemAt: temp)
            } else {
                try FileManager.default.moveItem(at: temp, to: final)
            }
        } catch {
            try? FileManager.default.removeItem(at: temp)
            showExportFailure(error.localizedDescription)
        }
    }

    func download(_ d: WKDownload, didFailWithError e: Error, resumeData: Data?) {
        if let (_, temp, _) = pendingDownloads.removeValue(forKey: ObjectIdentifier(d)) {
            try? FileManager.default.removeItem(at: temp)
        }
        NSLog("UniOne: 导出下载失败 %@", e.localizedDescription)
        showExportFailure(e.localizedDescription)
    }

    private func showExportFailure(_ why: String) {
        let alert = NSAlert()
        alert.messageText = L("exportFailed")
        alert.informativeText = why
        alert.beginSheetModal(for: settingsWindowForSheet, completionHandler: nil)
    }
}
