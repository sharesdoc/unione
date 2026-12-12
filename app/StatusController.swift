// StatusController； 菜单栏下拉菜单
// 菜单栏图标 + 状态菜单；每 5 秒读 /api/overview。
import AppKit
import UserNotifications

/// 系统通知发送器。
/// 先用 UNUserNotificationCenter；用户已拒绝授权时什么都不做（日志照常，由控制服务写）；
/// 授权请求本身出错（如 ad-hoc 签名的应用系统不予登记）时，退到 osascript 的 display notification。
final class Notifier: NSObject, UNUserNotificationCenterDelegate {
    override init() {
        super.init()
        UNUserNotificationCenter.current().delegate = self
    }

    /// 应用在前台时也显示横幅。
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner])
    }

    /// 发一条通知；任何失败都只吞掉，不影响菜单栏。
    func post(_ text: String) {
        let center = UNUserNotificationCenter.current()
        center.getNotificationSettings { settings in
            switch settings.authorizationStatus {
            case .denied: return                         // 用户拒绝：尊重，不再打扰
            case .notDetermined:
                center.requestAuthorization(options: [.alert]) { granted, error in
                    if error != nil { self.fallback(text) } else if granted { self.deliver(text) }
                }
            default: self.deliver(text)
            }
        }
    }

    private func deliver(_ text: String) {
        let content = UNMutableNotificationContent()
        content.title = "UniOne"
        content.body = text
        let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
        UNUserNotificationCenter.current().add(req) { error in if error != nil { self.fallback(text) } }
    }

    /// osascript 兜底：文本走 argv，避免引号注入。
    private func fallback(_ text: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        p.arguments = ["-e", "on run argv", "-e", "display notification (item 1 of argv) with title \"UniOne\"",
                       "-e", "end run", "--", text]
        try? p.run()
    }
}

/// 菜单栏的总体显示状态（对应 的四种图标状态 + 启动中）。
enum Shown {
    case running, stopped, dockerDown, ctlDown, starting, busy(String)
}

final class StatusController: NSObject {
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let client = CtlClient()
    private let supervisor: CtlSupervisor
    private var timer: Timer?
    private var info: OverviewInfo?
    private var polling = false
    /// 超限事件通知。首次读到概览只记基线不弹；同类通知 60 秒内最多一次。
    private let notifier = Notifier()
    private var seenEvents = Set<String>()
    private var eventsBaselined = false
    private var lastNotified: [String: Date] = [:]
    private let notifyInterval: TimeInterval = 60
    /// 节流期内尚未发出的“模型不可用”事件（按供应商）与补发定时器
    private var pendingMU: [String: [CtlEvent]] = [:]
    private var muTimer: Timer?
    /// 连续读不到概览的次数（读到即清零）。
    private var misses = 0
    /// external 态连续不可达多少次后判定外部实例已消失/挂死（5 秒一次，约 15 秒）。
    private let externalMissLimit = 3
    /// 控制服务是否已可达（概览读取成功），供设置窗口冷启动等待就绪用。
    var isReachable: Bool { info != nil }
    /// 点击"打开设置"的回调（由 AppDelegate 注入）。
    var openSettings: () -> Void = {}
    /// 菜单内容变化时通知（设置窗口工具栏同步重建同款菜单）。
    var onMenuChange: (() -> Void)?
    /// 图标变色/闪烁时通知（设置窗口工具栏图标同步）。
    var onIconChange: ((NSImage) -> Void)?
    /// 当前应显示的状态图标（含闪烁相位）。
    private(set) var statusIcon = NSImage()
    private var blinkTimer: Timer?
    private var blinkDim = false
    /// 本应用刚发出启停重启/启动 Docker 请求、尚未返回：此间视为忙碌，保证点击后立刻闪烁。
    private var actionPending = false
    private var pollInterval: TimeInterval = 5
    private let idleInterval: TimeInterval = 5
    private let busyInterval: TimeInterval = 1    // 忙碌时加快轮询，结束后能及时停闪
    private let blinkInterval: TimeInterval = 0.6

    init(supervisor: CtlSupervisor) {
        self.supervisor = supervisor
        super.init()
        supervisor.onChange = { [weak self] in self?.refreshUI() }
        item.button?.imagePosition = .imageOnly   // 不再带“●”标题
        // 左键点击直接打开设置窗口，不弹菜单；
        // 右键（或按住 Control 点击）仍弹出菜单，作为设置页打不开（控制服务未运行）时的兜底入口。
        item.button?.target = self
        item.button?.action = #selector(statusClicked(_:))
        item.button?.sendAction(on: [.leftMouseUp, .rightMouseUp])
        refreshUI()
        setPollInterval(idleInterval)
        poll()
    }

    /// 重设轮询定时器（忙碌 1 秒，空闲 5 秒）。
    private func setPollInterval(_ t: TimeInterval) {
        pollInterval = t
        timer?.invalidate()
        timer = Timer.scheduledTimer(withTimeInterval: t, repeats: true) { [weak self] _ in self?.poll() }
    }

    /// 读概览并刷新界面；上一次未结束则跳过。
    func poll() {
        if polling { return }
        polling = true
        client.overview { [weak self] info in
            DispatchQueue.main.async {
                guard let s = self else { return }
                s.polling = false
                s.info = info
                // 先应用设置页选定的语言，再处理事件与重建菜单，通知与菜单项下一次刷新即换语言
                if let i = info { L10n.override = i.uiLang; s.handleEvents(i.events) }
                s.misses = info == nil ? s.misses + 1 : 0
                // 外部实例退出后由本应用接管（pid 已死）；仍存活则保持
                // 不可达，shown 转 ctlDown 并提供“重启控制服务”。
                if s.misses == s.externalMissLimit, s.supervisor.state == .external { s.supervisor.externalLost() }
                s.refreshUI()
            }
        }
    }

    /// 处理概览里的新事件，按种类节流后弹系统通知。
    private func handleEvents(_ events: [CtlEvent]) {
        let fresh = events.filter { !seenEvents.contains($0.id) }
        for e in fresh { seenEvents.insert(e.id) }
        if seenEvents.count > 500 { seenEvents = Set(events.map { $0.id }) }
        if !eventsBaselined { eventsBaselined = true; return }   // 启动前已发生的旧事件不补弹
        // 模型变为不可用。按供应商分组，每个供应商 60 秒内最多一条；
        // 同一批里同供应商的多个模型合并成一条“<供应商> 的 N 个模型不可用：<摘要>”。持续不可用不会再产生事件，所以不会重复弹。
        // 节流窗口内到达的事件不丢弃，按供应商排队，窗口一开就合并成一条补发。
        for e in fresh where e.kind == "model_unavailable" { pendingMU[e.provider, default: []].append(e) }
        flushPendingMU()
        // 自动停用只在停用那一刻产生一次事件，直接通知；文案只含对象与结论。
        for e in fresh where e.kind == "auto_disabled" {
            let pname = e.provider.isEmpty ? "UniOne" : e.provider
            notifier.post(e.reason == "model_missing" ? L10n.f("adModel", pname, e.model) : L10n.f("adAuth", pname))
        }
        for e in fresh where e.kind == "context_exceeded" {
            let now = Date()
            if let last = lastNotified[e.kind], now.timeIntervalSince(last) < notifyInterval { continue }
            lastNotified[e.kind] = now
            let name = e.service.isEmpty ? "UniOne" : e.service
            notifier.post(L10n.f("ctxExceeded", name))
        }
    }

    /// 把各供应商排队中的不可用事件发出去（每个供应商 60 秒内最多一条，合并多个模型）；
    /// 仍在窗口内的保留队列，并安排一次定时器在最近的窗口结束时再来一遍，保证事件不丢。
    private func flushPendingMU() {
        let now = Date()
        var wait: TimeInterval? = nil
        for provider in pendingMU.keys.sorted() {
            guard let list = pendingMU[provider], let first = list.first else { pendingMU[provider] = nil; continue }
            let key = "mu:" + provider
            if let last = lastNotified[key], now.timeIntervalSince(last) < notifyInterval {
                let remain = notifyInterval - now.timeIntervalSince(last)
                wait = min(wait ?? remain, remain)
                continue
            }
            lastNotified[key] = now
            pendingMU[provider] = nil
            // 通知只说明“哪个供应商的哪个模型不可用”，不带原因与报错原文（原因在设置页悬停查看）。
            let pname = provider.isEmpty ? "UniOne" : provider
            if list.count == 1 {
                notifier.post(L10n.f("muOne", pname, first.model))
            } else {
                var seen = Set<String>(); let names = list.map { $0.model }.filter { seen.insert($0).inserted }
                notifier.post(L10n.f("muMany", pname, names.joined(separator: L10n.lang == "zh" ? "、" : ", ")))
            }
        }
        muTimer?.invalidate(); muTimer = nil
        if let w = wait {
            muTimer = Timer.scheduledTimer(withTimeInterval: w + 0.5, repeats: false) { [weak self] _ in
                self?.muTimer = nil
                self?.flushPendingMU()
            }
        }
    }

    /// 由当前概览与看护状态推出显示状态。
    private var shown: Shown {
        if supervisor.state == .failed { return .ctlDown }
        guard let i = info else {
            if supervisor.state == .stopped { return .ctlDown }
            // external 态长时间不可达不再显示“启动中”，改为控制服务未运行（带重启入口）
            if supervisor.state == .external && misses >= externalMissLimit { return .ctlDown }
            return .starting
        }
        if !i.dockerRunning { return .dockerDown }
        switch i.serviceState {
        case "running": return .running
        case "stopped", "not_installed": return .stopped
        case "starting": return .busy(L("svcStarting"))
        case "stopping": return .busy(L("svcStopping"))
        case "installing", "uninstalling", "reinstalling": return .busy(L("svcBusy"))
        default: return .stopped
        }
    }

    /// 是否忙碌（服务启动/停止/重启/安装中、控制服务启动中、扫描进行中、刚点了动作）。
    private var isBusy: Bool {
        switch shown {
        case .starting, .busy: return true
        default: break
        }
        return actionPending || (info?.scanRunning ?? false)
    }

    /// 图标状态色。
    /// 红=网关未运行/控制服务不可达/Docker 未运行；黄=运行中但有已启用模型不可用或配置待同步（过渡态也用黄）；绿=一切正常。
    private var stateColor: NSColor {
        switch shown {
        case .stopped, .ctlDown, .dockerDown: return .systemRed
        case .starting, .busy: return .systemYellow
        case .running:
            if let i = info, i.modelsDegraded || i.syncPending { return .systemYellow }
            return .systemGreen
        }
    }

    /// 生成当前相位的图标：非模板 SF Symbol，调色板单色着色；闪烁暗相位降低透明度。
    /// 系统色 systemRed/Yellow/Green 随外观自动调整，浅/深色菜单栏下都可辨识。
    private func makeIcon() -> NSImage {
        var color = stateColor
        if isBusy && blinkDim { color = color.withAlphaComponent(0.25) }
        let cfg = NSImage.SymbolConfiguration(paletteColors: [color])
        let base = NSImage(systemSymbolName: "circle.hexagongrid.fill", accessibilityDescription: "UniOne")
        let img = base?.withSymbolConfiguration(cfg) ?? NSImage()
        img.isTemplate = false
        return img
    }

    /// 应用当前图标到菜单栏与设置窗口工具栏。
    private func applyIcon() {
        statusIcon = makeIcon()
        item.button?.image = statusIcon
        onIconChange?(statusIcon)
    }

    /// 按忙碌与否启停闪烁定时器、切换轮询频率。
    private func updateBlink() {
        if isBusy {
            if blinkTimer == nil {
                blinkTimer = Timer.scheduledTimer(withTimeInterval: blinkInterval, repeats: true) { [weak self] _ in
                    guard let s = self else { return }
                    s.blinkDim.toggle()
                    s.applyIcon()
                }
            }
            if pollInterval != busyInterval { setPollInterval(busyInterval) }
        } else {
            blinkTimer?.invalidate(); blinkTimer = nil; blinkDim = false
            if pollInterval != idleInterval { setPollInterval(idleInterval) }
        }
    }

    /// 刷新图标与菜单。
    private func refreshUI() {
        guard item.button != nil else { return }
        updateBlink()
        applyIcon()
        // 菜单栏图标不再常挂菜单（否则左键会弹菜单），菜单只在右键时临时挂上。
        onMenuChange?()
    }

    /// 生成一份新菜单（NSMenuItem 不能挂在两个菜单上，工具栏入口需单独生成）。
    /// - Parameter forSettingsWindow: true 表示给设置窗口右上角图标用，
    ///   此时省略“打开设置…”（窗口已打开），只保留状态、启动、停止、重启、退出等操作。
    func makeMenu(forSettingsWindow: Bool = false) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        var statusText = "", sub: String? = nil
        var canStart = false, canStop = false, canRestart = false
        var ctlProblem = false, dockerDown = false
        switch shown {
        case .running:
            statusText = L("running"); canStop = true; canRestart = true
            if let i = info { sub = L10n.f("portPolicy", String(i.port), L(i.policy == "random" ? "policyRandom" : "policyOrder")) }
        case .stopped: statusText = L("stopped"); canStart = true
        case .dockerDown: statusText = L("dockerDown"); dockerDown = true
        case .ctlDown: statusText = L("ctlDown"); ctlProblem = true
        case .starting: statusText = L("starting")
        case .busy(let t): statusText = t
        }
        let head = NSMenuItem(title: statusText, action: nil, keyEquivalent: "")
        head.isEnabled = false
        menu.addItem(head)
        if let s = sub {
            let m = NSMenuItem(title: s, action: nil, keyEquivalent: ""); m.isEnabled = false; menu.addItem(m)
        }
        menu.addItem(.separator())
        if ctlProblem {
            menu.addItem(entry(L("restartUniOne"), #selector(restartCtl), enabled: true))   // 不对用户暴露“控制服务”概念
        } else {
            menu.addItem(entry(L("start"), #selector(startSvc), enabled: canStart))
            menu.addItem(entry(L("stop"), #selector(stopSvc), enabled: canStop))
            menu.addItem(entry(L("restart"), #selector(restartSvc), enabled: canRestart))
            if dockerDown { menu.addItem(entry(L("startDocker"), #selector(startDocker), enabled: true)) }
        }
        menu.addItem(.separator())
        if !forSettingsWindow {
            let open = entry(L("openSettings"), #selector(openSettingsAction), enabled: true)
            open.keyEquivalent = ","
            menu.addItem(open)
        }
        let quit = entry(L("quit"), #selector(quitApp), enabled: true)
        quit.keyEquivalent = "q"
        menu.addItem(quit)
        return menu
    }

    private func entry(_ title: String, _ sel: Selector, enabled: Bool) -> NSMenuItem {
        let m = NSMenuItem(title: title, action: sel, keyEquivalent: "")
        m.target = self
        m.isEnabled = enabled
        return m
    }

    // ---- 动作 ----
    @objc private func startSvc() { act("start") }
    @objc private func stopSvc() { act("stop") }
    @objc private func restartSvc() { act("restart") }
    private func act(_ action: String) {
        actionPending = true; refreshUI()   // 点击后立刻闪烁
        client.serviceAction(action) { [weak self] _ in
            DispatchQueue.main.async { self?.actionPending = false; self?.poll() }
        }
    }
    @objc private func startDocker() {
        client.startDocker { [weak self] _ in DispatchQueue.main.async { self?.poll() } }
    }
    @objc private func restartCtl() { misses = 0; supervisor.restart() }
    @objc private func openSettingsAction() { openSettings() }

    /// 菜单栏图标点击。
    /// - 左键：直接打开设置窗口。
    /// - 右键或 Control+左键：临时挂上菜单并弹出，关闭后摘下，保证下次左键仍是打开设置。
    /// - Parameter sender: 状态栏按钮。
    @objc private func statusClicked(_ sender: Any?) {
        let ev = NSApp.currentEvent
        let secondary = ev?.type == .rightMouseUp || ev?.modifierFlags.contains(.control) == true
        guard secondary else { openSettings(); return }
        item.menu = makeMenu()
        item.button?.performClick(nil)
        item.menu = nil
    }
    /// 退出：AppDelegate.applicationWillTerminate 里停控制服务子进程，不停容器。
    @objc private func quitApp() { NSApp.terminate(nil) }
}
