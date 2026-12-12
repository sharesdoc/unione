// 控制服务 HTTP 客户端（菜单栏用）：令牌换 Cookie、读概览、触发动作。
import Foundation

/// 概览 events 里的一条事件（kind 有 context_exceeded 与 model_unavailable）。
struct CtlEvent {
    var id: String        // 日志游标 YYYYMMDD:偏移（或 mu:<单调号>），同一事件恒定，用来去重
    var kind: String
    var service: String
    /// 以下四项只在 model_unavailable 事件里有值（旧控制服务/其它事件为空串）。
    var provider = ""
    var model = ""
    var detail = ""       // 供应商报错摘要（服务端已遮密钥、≤200 字）
    var reason = ""       // 固定短语（detail 为空时通知用它）
}

/// 概览的菜单栏所需子集。
struct OverviewInfo {
    var serviceState: String   // app.service.state
    var port: Int
    var policy: String         // order / random
    var dockerRunning: Bool
    var events: [CtlEvent] = []   // 最近 5 分钟的“上下文超限”事件
    /// 以下三项供菜单栏图标变色/闪烁。
    var scanRunning = false       // app.scan_running：扫描任务进行中
    var modelsDegraded = false    // 任一服务 available_count < enabled_count（有已启用模型不可用）
    var syncPending = false       // app.sync.state 不是 synced（配置尚未同步到网关）
    var uiLang: String? = nil     // app.ui_lang：设置页选定的界面语言 zh / en；nil = 跟随系统（旧控制服务也为 nil）
}

/// 轻量同步/异步客户端。会话 Cookie 保存在专用 URLSession 的 cookie 存储里。
final class CtlClient {
    private let session: URLSession
    private var authed = false

    init() {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 4
        cfg.httpCookieAcceptPolicy = .always
        session = URLSession(configuration: cfg)
    }

    /// 用 run/ctl.token 换会话 Cookie（GET /ui?t=，302 后 Cookie 入库）。
    private func login(_ done: @escaping (Bool) -> Void) {
        guard let t = AppConfig.token,
              let url = URL(string: AppConfig.baseURL.absoluteString + "/ui?t=" + t) else { done(false); return }
        session.dataTask(with: url) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            self.authed = ok
            done(ok)
        }.resume()
    }

    /// 带自动登录的请求：未登录或 401 时重新换 Cookie 再试一次。
    private func request(_ method: String, _ path: String, retry: Bool = true,
                         _ done: @escaping (Int, Data?) -> Void) {
        func go() {
            var req = URLRequest(url: URL(string: AppConfig.baseURL.absoluteString + path)!)
            req.httpMethod = method
            req.setValue(L10n.lang, forHTTPHeaderField: "Accept-Language")
            if method == "POST" { req.timeoutInterval = 120 } // 启停重启阻塞到稳定
            session.dataTask(with: req) { data, resp, _ in
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                if code == 401 && retry {
                    self.authed = false
                    self.request(method, path, retry: false, done)
                } else { done(code, data) }
            }.resume()
        }
        if authed { go() } else { login { ok in if ok { go() } else { done(0, nil) } } }
    }

    /// 读概览；失败（不可达/未授权）返回 nil。
    func overview(_ done: @escaping (OverviewInfo?) -> Void) {
        request("GET", "/api/overview") { code, data in
            guard code == 200, let d = data,
                  let j = try? JSONSerialization.jsonObject(with: d) as? [String: Any],
                  let app = j["app"] as? [String: Any],
                  let svc = app["service"] as? [String: Any],
                  let docker = j["docker"] as? [String: Any] else { done(nil); return }
            // events 缺失（旧控制服务）按空处理。
            let events: [CtlEvent] = (j["events"] as? [[String: Any]] ?? []).compactMap { e in
                guard let id = e["id"] as? String, let kind = e["kind"] as? String else { return nil }
                return CtlEvent(id: id, kind: kind, service: e["service"] as? String ?? "",
                                provider: e["provider"] as? String ?? "", model: e["model"] as? String ?? "",
                                detail: e["detail"] as? String ?? "", reason: e["reason"] as? String ?? "")
            }
            // 缺字段（旧控制服务）一律按“无问题”处理。
            let degraded = (j["services"] as? [[String: Any]] ?? []).contains { c in
                (c["available_count"] as? Int ?? 0) < (c["enabled_count"] as? Int ?? 0)
            }
            let syncState = (app["sync"] as? [String: Any])?["state"] as? String
            done(OverviewInfo(serviceState: svc["state"] as? String ?? "error",
                              port: app["port"] as? Int ?? 0,
                              policy: app["policy"] as? String ?? "order",
                              dockerRunning: docker["running"] as? Bool ?? false,
                              events: events,
                              scanRunning: app["scan_running"] as? Bool ?? false,
                              modelsDegraded: degraded,
                              syncPending: syncState != nil && syncState != "synced",
                              uiLang: ["zh", "en"].contains(app["ui_lang"] as? String ?? "") ? app["ui_lang"] as? String : nil))
        }
    }

    /// 启停重启。
    func serviceAction(_ action: String, _ done: @escaping (Bool) -> Void) {
        request("POST", "/api/service/actions/" + action) { code, _ in done((200..<300).contains(code)) }
    }

    /// 启动 Docker，只在点击时调用。
    func startDocker(_ done: @escaping (Bool) -> Void) {
        request("POST", "/api/dependencies/docker/start") { code, _ in done((200..<300).contains(code)) }
    }
}
