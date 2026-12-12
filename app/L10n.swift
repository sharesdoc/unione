// 界面文案本地化：按系统首选语言（Locale.preferredLanguages.first）选 zh / en。
// 以 zh 开头 → 中文；其他任何语言 → 英文。不依赖 .lproj，便于 swiftc 直接编译。
import Foundation

enum L10n {
    /// 系统首选语言推出的界面语言："zh" 或 "en"。
    private static let system: String = {
        let first = Locale.preferredLanguages.first?.lowercased() ?? ""
        return first.hasPrefix("zh") ? "zh" : "en"
    }()

    /// 用户在设置页国旗开关里选定的语言（来自 /api/overview 的 app.ui_lang，由主线程轮询写入）；
    /// nil 表示跟随系统。控制服务不可达时保持上一次的值。
    static var override: String?

    /// 当前界面语言："zh" 或 "en"：已选定则用选定值，否则跟随系统。
    static var lang: String { override ?? system }

    /// 文案表：key → (中文, 英文)。含 %@ / %d 占位符的条目配合 `f(_:_:)` 使用。
    private static let table: [String: (zh: String, en: String)] = [
        // 菜单栏状态行
        "running": ("服务运行中", "Service Running"),
        "stopped": ("服务已停止", "Service Stopped"),
        "dockerDown": ("Docker 未运行", "Docker Is Not Running"),
        "ctlDown": ("UniOne 后台未就绪", "UniOne Backend Not Ready"),
        "starting": ("UniOne 启动中…", "Starting UniOne…"),
        "svcStarting": ("服务启动中", "Service Starting…"),
        "svcStopping": ("服务停止中", "Service Stopping…"),
        "svcBusy": ("安装/卸载处理中", "Installing / Uninstalling…"),
        "portPolicy": ("端口 %@ · 策略：%@", "Port %@ · Policy: %@"),
        "policyRandom": ("随机", "Random"),
        "policyOrder": ("顺序", "Sequential"),
        // 菜单项
        "restartUniOne": ("重新启动 UniOne", "Restart UniOne"),
        "start": ("启动", "Start"),
        "stop": ("停止", "Stop"),
        "restart": ("重启", "Restart"),
        "startDocker": ("启动 Docker", "Start Docker"),
        "openSettings": ("打开设置…", "Open Settings…"),
        "quit": ("退出 UniOne", "Quit UniOne"),
        // 应用主菜单（编辑）
        "edit": ("编辑", "Edit"),
        "cut": ("剪切", "Cut"),
        "copy": ("复制", "Copy"),
        "paste": ("粘贴", "Paste"),
        "selectAll": ("全选", "Select All"),
        // 系统通知
        "ctxExceeded": ("上下文超限：%@，请更换大模型", "Context limit exceeded: %@. Please switch to another model."),
        "muOne": ("%@ / %@ 不可用", "%@ / %@ is unavailable"),
        "muMany": ("%@ / %@ 不可用", "%@ / %@ are unavailable"),
        "adAuth": ("%@ 已自动停用：密钥已失效", "%@ was automatically disabled: the key is no longer valid"),
        "adModel": ("%@ / %@ 已自动停用：模型不存在", "%@ / %@ was automatically disabled: the model does not exist"),
        // 设置窗口
        "waitStarting": ("UniOne 正在启动，请稍候…", "UniOne is starting. Please wait…"),
        "waitLong": ("UniOne 还没有启动起来，正在继续尝试。也可以右键点击菜单栏图标，选择“重新启动 UniOne”。",
                     "UniOne has not started yet. Still trying. You can also right-click the menu bar icon and choose “Restart UniOne”."),
        "themeLight": ("白天", "Light"),
        "themeDark": ("夜晚", "Dark"),
        "themeSystem": ("跟随系统", "Match System"),
        "appearance": ("外观", "Appearance"),
        "serviceStatus": ("服务状态", "Service Status"),
        "exportFailed": ("导出失败", "Export Failed"),
    ]

    /// 取文案；key 缺失时返回 key 本身。
    static func t(_ key: String) -> String {
        guard let v = table[key] else { return key }
        return lang == "zh" ? v.zh : v.en
    }

    /// 取带占位符的文案并按顺序代入参数（%@ 字符串、%d 整数）。
    static func f(_ key: String, _ args: CVarArg...) -> String {
        String(format: t(key), arguments: args)
    }
}

/// 简写：L("key")。
func L(_ key: String) -> String { L10n.t(key) }
