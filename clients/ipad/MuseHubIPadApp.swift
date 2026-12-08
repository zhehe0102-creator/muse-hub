import Network
import SwiftUI
import UIKit
import WebKit

/// Muse Hub · iPadOS 原生客户端（专配 11 英寸 iPad Pro / iPad Air 横屏 1194×834 与竖屏 834×1194）
/// 内置两大模式，与 macOS 客户端体验对齐：
/// 1. 完整管理台 / 无限创意画布（/admin）
/// 2. 原生「Muse 多号实时工作台」：左侧 /workspace-sidebar + 右侧按账号物理隔离 WKWebsiteDataStore(forIdentifier:) 的实时 muse.ai 网页
///    - 11" 横屏：左右双栏实时秒切（支持一键折叠侧栏全屏看 Muse）
///    - 11" 竖屏：全屏 Muse 网页 + 左侧滑出账号抽屉，选号后自动收起抽屉
@main
struct MuseHubIPadApp: App {
    @AppStorage("muse_server_url") private var serverURL: String = "http://192.168.1.100:18620/admin"
    @AppStorage("muse_keep_awake") private var keepAwake: Bool = true
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var hub = MuseIPadController()
    @State private var showServerSheet = false

    var body: some Scene {
        WindowGroup {
            MuseIPadRootView(
                hub: hub,
                serverURL: $serverURL,
                keepAwake: $keepAwake,
                showServerSheet: $showServerSheet
            )
            .preferredColorScheme(hub.preferredColorScheme)
            .onAppear {
                UIApplication.shared.isIdleTimerDisabled = keepAwake
                hub.configure(serverURL: serverURL)
                if !serverURL.hasPrefix("http") {
                    showServerSheet = true
                }
            }
            .onChange(of: keepAwake) { newValue in
                UIApplication.shared.isIdleTimerDisabled = newValue
            }
            .onChange(of: serverURL) { newURL in
                hub.configure(serverURL: newURL, forceReload: true)
            }
            .onChange(of: scenePhase) { phase in
                if phase == .background {
                    hub.handleEnterBackground()
                } else if phase == .active {
                    hub.handleBecomeActive()
                }
            }
        }
        .commands {
            CommandGroup(replacing: .appSettings) {
                Button("服务器与终端设置…") { showServerSheet = true }
                    .keyboardShortcut(",", modifiers: .command)
            }
            CommandGroup(after: .toolbar) {
                Button("刷新当前画面") { hub.reloadCurrent() }
                    .keyboardShortcut("r", modifiers: .command)
                Button("切换到：Muse 多号实时工作台") { hub.enterWorkspace() }
                    .keyboardShortcut("m", modifiers: [.command, .shift])
                Button("切换到：完整管理后台 / 画布") { hub.enterAdmin() }
                    .keyboardShortcut("a", modifiers: [.command, .shift])
            }
        }
    }
}

// MARK: - 原生多号工作台与管理台统一控制器

@MainActor
final class MuseIPadController: NSObject, ObservableObject {
    enum Mode { case admin, workspace }
    private static let maxLiveSessions = 4

    @Published var mode: Mode = .admin
    @Published var isLoading: Bool = false
    @Published var loadError: String? = nil
    @Published var activeAccountId: String = ""
    @Published var activeAccountTitle: String = ""
    @Published var statusBanner: String? = nil
    @Published var showPortraitDrawer: Bool = true
    @Published var collapseLandscapeSidebar: Bool = false
    @Published var activeMuseWebView: WKWebView? = nil
    @Published var preferredColorScheme: ColorScheme? = nil

    private(set) var baseOrigin: String = "http://192.168.1.100:18620"
    private(set) var adminURL: String = "http://192.168.1.100:18620/admin"
    private var cachedApiKey: String = ""

    let adminWebView: WKWebView
    let sidebarWebView: WKWebView
    private var accountWebViews: [String: WKWebView] = [:]
    private var accountLastActiveAt: [String: Date] = [:]
    private var accountSignatures: [String: String] = [:]
    private var activeDownloads: [ObjectIdentifier: URL] = [:]
    private var heartbeatTimer: Timer?
    private var sidebarLoaded = false
    private var adminLoaded = false

    override init() {
        let adminCfg = WKWebViewConfiguration()
        adminCfg.allowsInlineMediaPlayback = true
        adminCfg.mediaTypesRequiringUserActionForPlayback = []
        adminCfg.allowsPictureInPictureMediaPlayback = true
        adminCfg.defaultWebpagePreferences.preferredContentMode = .desktop
        self.adminWebView = WKWebView(frame: .zero, configuration: adminCfg)

        let sideCfg = WKWebViewConfiguration()
        sideCfg.allowsInlineMediaPlayback = true
        sideCfg.defaultWebpagePreferences.preferredContentMode = .desktop
        self.sidebarWebView = WKWebView(frame: .zero, configuration: sideCfg)

        super.init()

        // 注入 blob: 下载桥接脚本，让前端 downloadBlob()（如导出卡密 .txt）可直接拉起 iPad 原生分享/保存菜单
        let blobDownloadBridgeJS = """
        (function(){
          if(window.__museIPadBlobBridge) return;
          window.__museIPadBlobBridge = true;
          document.addEventListener('click', function(e){
            var a = e.target && e.target.closest ? e.target.closest('a[href^="blob:"]') : null;
            if(!a || !a.hasAttribute('download')) return;
            var href = a.getAttribute('href') || '';
            var fname = a.getAttribute('download') || 'muse-export.bin';
            if(!href || !window.webkit || !window.webkit.messageHandlers || !window.webkit.messageHandlers.museIPad) return;
            e.preventDefault();
            fetch(href).then(function(r){ return r.blob(); }).then(function(blob){
              var reader = new FileReader();
              reader.onloadend = function(){
                var dataUrl = String(reader.result || '');
                var idx = dataUrl.indexOf(',');
                if(idx > 0){
                  window.webkit.messageHandlers.museIPad.postMessage({
                    action: 'saveBlob',
                    filename: fname,
                    base64: dataUrl.slice(idx + 1)
                  });
                }
              };
              reader.readAsDataURL(blob);
            }).catch(function(){});
          }, true);
        })();
        """

        let ua = "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1 MuseHubIPad/2.6"
        for wv in [adminWebView, sidebarWebView] {
            wv.configuration.userContentController.add(WeakMessageProxy(target: self), name: "museDesktop")
            wv.configuration.userContentController.add(WeakMessageProxy(target: self), name: "museIPad")
            wv.configuration.userContentController.addUserScript(
                WKUserScript(source: blobDownloadBridgeJS, injectionTime: .atDocumentEnd, forMainFrameOnly: true)
            )
            wv.navigationDelegate = self
            wv.uiDelegate = self
            wv.allowsBackForwardNavigationGestures = false
            wv.scrollView.contentInsetAdjustmentBehavior = .never
            wv.scrollView.bounces = false
            wv.scrollView.bouncesZoom = false
            wv.scrollView.minimumZoomScale = 1.0
            wv.scrollView.maximumZoomScale = 1.0
            // 释放 iPadOS 原生 ScrollView 缩放手势，确保妙控键盘触控板双指捏合 100% 流畅透传给无限画布 Retina 矢量缩放
            wv.scrollView.pinchGestureRecognizer?.isEnabled = false
            wv.isOpaque = false
            wv.backgroundColor = .clear
            wv.customUserAgent = ua
        }

        startHeartbeatTimer()
    }

    deinit {
        heartbeatTimer?.invalidate()
    }

    private func startHeartbeatTimer() {
        heartbeatTimer?.invalidate()
        heartbeatTimer = Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            Task { @MainActor [weak self] in
                guard let self, self.mode == .workspace, !self.activeAccountId.isEmpty else { return }
                self.sendHeartbeat(accountId: self.activeAccountId)
            }
        }
    }

    func handleBecomeActive() {
        if mode == .workspace, !activeAccountId.isEmpty {
            sendHeartbeat(accountId: activeAccountId)
        }
    }

    func handleEnterBackground() {
        if !activeAccountId.isEmpty {
            notifyBackendCloseSession(accountId: activeAccountId)
        }
    }

    func configure(serverURL: String, forceReload: Bool = false) {
        let trimmed = serverURL.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, let comps = URLComponents(string: trimmed), let scheme = comps.scheme, let host = comps.host else {
            return
        }
        let portPart = comps.port.map { ":\($0)" } ?? ""
        self.baseOrigin = "\(scheme)://\(host)\(portPart)"
        self.adminURL = trimmed.contains("/admin") ? trimmed : "\(baseOrigin)/admin"

        if forceReload || !adminLoaded {
            adminLoaded = true
            loadError = nil
            if let u = URL(string: adminURL) {
                adminWebView.load(URLRequest(url: u))
            }
        }
        if forceReload && sidebarLoaded {
            loadSidebar()
        }
    }

    func enterWorkspace() {
        mode = .workspace
        if activeAccountId.isEmpty {
            showPortraitDrawer = true
        } else {
            sendHeartbeat(accountId: activeAccountId)
        }
        if !sidebarLoaded {
            loadSidebar()
        } else {
            sidebarWebView.evaluateJavaScript("if(window.__museWorkspace){window.__museWorkspace.setMode('muse');window.__museWorkspace.refresh();}", completionHandler: nil)
        }
    }

    func enterAdmin() {
        mode = .admin
        if !adminLoaded, let u = URL(string: adminURL) {
            adminLoaded = true
            adminWebView.load(URLRequest(url: u))
        }
    }

    func setInputMode(_ mode: String) {
        let safe = mode.replacingOccurrences(of: "'", with: "")
        adminWebView.evaluateJavaScript("if(typeof Platform!=='undefined'){Platform.setInputMode('\(safe)', true);}", completionHandler: nil)
    }

    func reloadCurrent() {
        loadError = nil
        if mode == .admin {
            if adminWebView.url != nil {
                adminWebView.reloadFromOrigin()
            } else if let u = URL(string: adminURL) {
                adminWebView.load(URLRequest(url: u, cachePolicy: .reloadIgnoringLocalCacheData))
            }
        } else {
            if let wv = activeMuseWebView {
                wv.reload()
            }
            if sidebarWebView.url != nil {
                sidebarWebView.reloadFromOrigin()
            }
        }
    }

    private func loadSidebar() {
        sidebarLoaded = true
        let urlStr = "\(baseOrigin)/workspace-sidebar"
        if let u = URL(string: urlStr) {
            sidebarWebView.load(URLRequest(url: u))
        }
    }

    private func syncLiveIdsToSidebar() {
        let ids = Array(accountWebViews.keys)
        if let data = try? JSONSerialization.data(withJSONObject: ids),
           let json = String(data: data, encoding: .utf8) {
            sidebarWebView.evaluateJavaScript("if(window.__museWorkspace&&window.__museWorkspace.setLiveIds){window.__museWorkspace.setLiveIds(\(json));}", completionHandler: nil)
        }
    }

    private func fetchApiKey(completion: @escaping (String) -> Void) {
        let js = "(localStorage.getItem('muse_hub_key') || '').trim()"
        sidebarWebView.evaluateJavaScript(js) { [weak self] val, _ in
            if let k = val as? String, !k.isEmpty {
                self?.cachedApiKey = k
                completion(k)
                return
            }
            self?.adminWebView.evaluateJavaScript(js) { val2, _ in
                if let k2 = val2 as? String, !k2.isEmpty {
                    self?.cachedApiKey = k2
                    completion(k2)
                } else {
                    completion(self?.cachedApiKey ?? "")
                }
            }
        }
    }

    private func sendHeartbeat(accountId: String) {
        fetchApiKey { [weak self] apiKey in
            guard let self else { return }
            let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? accountId
            guard let url = URL(string: "\(self.baseOrigin)/admin/accounts/\(encoded)/webview-heartbeat") else { return }
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if !apiKey.isEmpty {
                req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
            }
            req.httpBody = Data("{}".utf8)
            URLSession.shared.dataTask(with: req).resume()
        }
    }

    private func notifyBackendCloseSession(accountId: String) {
        fetchApiKey { [weak self] apiKey in
            guard let self else { return }
            let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? accountId
            guard let url = URL(string: "\(self.baseOrigin)/admin/accounts/\(encoded)/webview-session") else { return }
            var req = URLRequest(url: url)
            req.httpMethod = "DELETE"
            if !apiKey.isEmpty {
                req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
            }
            URLSession.shared.dataTask(with: req).resume()
        }
    }

    private func evictLRUSessionIfNeeded(keeping keepId: String) {
        while accountWebViews.count >= Self.maxLiveSessions {
            let victimId = accountWebViews.keys
                .filter { $0 != keepId && $0 != activeAccountId }
                .min { (accountLastActiveAt[$0] ?? .distantPast) < (accountLastActiveAt[$1] ?? .distantPast) }
            guard let aid = victimId else { break }
            closeAccountSession(accountId: aid, clearCookies: false)
        }
    }

    private static func isLoopbackHost(_ host: String) -> Bool {
        let h = host.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return h.isEmpty || h == "127.0.0.1" || h == "localhost" || h == "::1" || h == "[::1]"
    }

    func selectAccount(accountId: String, title: String, forceRefresh: Bool = false) {
        guard !accountId.isEmpty else { return }
        activeAccountId = accountId
        activeAccountTitle = title.isEmpty ? accountId : title
        accountLastActiveAt[accountId] = Date()
        showPortraitDrawer = false

        if !forceRefresh, let existing = accountWebViews[accountId] {
            activeMuseWebView = existing
            statusBanner = nil
            sendHeartbeat(accountId: accountId)
            syncLiveIdsToSidebar()
            return
        }

        statusBanner = "正在初始化隔离沙盒：\(activeAccountTitle)…"
        fetchApiKey { [weak self] apiKey in
            guard let self else { return }
            let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? accountId
            guard let url = URL(string: "\(self.baseOrigin)/admin/accounts/\(encoded)/webview-session") else { return }
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if !apiKey.isEmpty {
                req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
            }
            req.httpBody = Data("{}".utf8)

            URLSession.shared.dataTask(with: req) { [weak self] data, resp, err in
                DispatchQueue.main.async {
                    guard let self, self.activeAccountId == accountId else { return }
                    if let err {
                        self.statusBanner = "加载账号会话失败：\(err.localizedDescription)"
                        return
                    }
                    guard let data,
                          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                          (obj["ok"] as? Bool) == true else {
                        let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                        self.statusBanner = "准备账号会话失败 (HTTP \(code))，请确认已在管理台登录密钥"
                        return
                    }
                    self.mountIsolatedAccountWebView(accountId: accountId, session: obj, forceReload: forceRefresh)
                }
            }.resume()
        }
    }

    private func mountIsolatedAccountWebView(accountId: String, session: [String: Any], forceReload: Bool) {
        guard activeAccountId == accountId else { return }
        let siteUrlStr = (session["site_url"] as? String) ?? "https://muse.ai/"
        let cookies = (session["cookies"] as? [String: String]) ?? [:]
        let cookiesExp = (session["cookies_exp"] as? [String: Any]) ?? [:]
        let stealthScript = (session["stealth_script"] as? String) ?? ""
        let sessionSig = (session["session_signature"] as? String) ?? ""
        let fp = (session["fingerprint"] as? [String: Any]) ?? [:]
        let sandboxUuidStr = (fp["sandbox_uuid"] as? String) ?? ""
        let proxyConfigured = (session["proxy_configured"] as? Bool) ?? false
        let proxyScheme = ((session["proxy_scheme"] as? String) ?? "").lowercased()
        let proxyHost = (session["proxy_host"] as? String) ?? ""
        let proxyPort = (session["proxy_port"] as? Int) ?? 0

        // Fail-Closed 代理防直连保护：账号配置了独立代理时，绝不允许在 iPad 端静默裸连真实 IP！
        if proxyConfigured {
            if #available(iOS 17.0, *) {
                guard !Self.isLoopbackHost(proxyHost),
                      proxyPort > 0, proxyPort <= 65535,
                      NWEndpoint.Port(rawValue: UInt16(proxyPort)) != nil else {
                    statusBanner = "🛡 该账号已绑定独立代理（当前中转地址 \(proxyHost) 仅限服务端本机访问），为防泄露真实 IP 已拦截直连"
                    activeMuseWebView = nil
                    return
                }
            } else {
                statusBanner = "🛡 当前 iPadOS 版本低于 17.0，不支持独立沙盒代理；为防泄露真实 IP 已拒绝直连"
                activeMuseWebView = nil
                return
            }
        }

        // 将元数据回传侧边栏底部状态条（包含顶层 fp_id 与 chrome_open，与 macOS 端保持一致）
        if let metaData = try? JSONSerialization.data(withJSONObject: [
            "account_id": accountId,
            "label": (session["label"] as? String) ?? activeAccountTitle,
            "fp_id": (fp["fp_id"] as? String) ?? "",
            "proxy_mode": (session["proxy_mode"] as? String) ?? "本机直连",
            "chrome_open": (session["chrome_open"] as? Bool) ?? false,
            "fingerprint": fp
        ]), let metaJson = String(data: metaData, encoding: .utf8) {
            sidebarWebView.evaluateJavaScript("if(window.__museWorkspace&&window.__museWorkspace.setActiveMeta){window.__museWorkspace.setActiveMeta(\(metaJson));}", completionHandler: nil)
        }

        let needRebuild = forceReload || accountWebViews[accountId] == nil || accountSignatures[accountId] != sessionSig
        let webView: WKWebView
        if !needRebuild, let existing = accountWebViews[accountId] {
            webView = existing
        } else {
            if let old = accountWebViews.removeValue(forKey: accountId) {
                teardownWebView(old)
            }
            evictLRUSessionIfNeeded(keeping: accountId)

            let cfg = WKWebViewConfiguration()
            cfg.allowsInlineMediaPlayback = true
            cfg.mediaTypesRequiringUserActionForPlayback = []
            cfg.allowsPictureInPictureMediaPlayback = true
            cfg.defaultWebpagePreferences.preferredContentMode = .desktop
            if #available(iOS 17.0, *), let uuid = UUID(uuidString: sandboxUuidStr) {
                let ds = WKWebsiteDataStore(forIdentifier: uuid)
                if proxyConfigured, let nwPort = NWEndpoint.Port(rawValue: UInt16(proxyPort)) {
                    let endpoint = NWEndpoint.hostPort(host: NWEndpoint.Host(proxyHost), port: nwPort)
                    if proxyScheme == "socks5" || proxyScheme == "socks5h" {
                        ds.proxyConfigurations = [ProxyConfiguration(socksv5Proxy: endpoint)]
                    } else {
                        ds.proxyConfigurations = [ProxyConfiguration(httpCONNECTProxy: endpoint)]
                    }
                } else {
                    ds.proxyConfigurations = []
                }
                cfg.websiteDataStore = ds
            } else {
                cfg.websiteDataStore = WKWebsiteDataStore.nonPersistent()
            }
            if !stealthScript.isEmpty {
                let script = WKUserScript(source: stealthScript, injectionTime: .atDocumentStart, forMainFrameOnly: false)
                cfg.userContentController.addUserScript(script)
            }
            // iPad 专用稳态脚本：禁止点击输入框触发 iOS 16px 自动缩放、禁止整页橡皮筋回弹抽搐
            let ipadStabilizerJS = """
            (function(){
              if(window.__museIPadStabilizer) return;
              window.__museIPadStabilizer = true;
              var st = document.createElement('style');
              st.textContent = 'html,body{overscroll-behavior:none !important;-webkit-text-size-adjust:100% !important;scroll-behavior:auto !important;} input,textarea,[contenteditable="true"]{font-size:max(16px,1em) !important;}';
              (document.head || document.documentElement).appendChild(st);
            })();
            """
            cfg.userContentController.addUserScript(
                WKUserScript(source: ipadStabilizerJS, injectionTime: .atDocumentEnd, forMainFrameOnly: true)
            )
            webView = WKWebView(frame: .zero, configuration: cfg)
            webView.navigationDelegate = self
            webView.uiDelegate = self
            webView.allowsBackForwardNavigationGestures = false
            webView.scrollView.contentInsetAdjustmentBehavior = .never
            webView.scrollView.bounces = false
            webView.scrollView.bouncesZoom = false
            webView.scrollView.minimumZoomScale = 1.0
            webView.scrollView.maximumZoomScale = 1.0
            webView.scrollView.pinchGestureRecognizer?.isEnabled = false
            // 使用 iPad 桌面级 Safari UA 确保 muse.ai 完整渲染桌面多栏对话界面的全部功能
            webView.customUserAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15"
            accountWebViews[accountId] = webView
            accountSignatures[accountId] = sessionSig
        }

        accountLastActiveAt[accountId] = Date()
        activeMuseWebView = webView
        sendHeartbeat(accountId: accountId)
        syncLiveIdsToSidebar()

        let cookieStore = webView.configuration.websiteDataStore.httpCookieStore
        let group = DispatchGroup()
        for (name, value) in cookies {
            if name == "hatch_gw" { continue }
            let isHostPrefix = name.hasPrefix("__Host-")
            var props: [HTTPCookiePropertyKey: Any] = [
                .name: name,
                .value: value,
                .domain: isHostPrefix ? "muse.ai" : ".muse.ai",
                .path: "/",
                .secure: true
            ]
            if let expNum = cookiesExp[name] as? Double, expNum > 0 {
                props[.expires] = Date(timeIntervalSince1970: expNum)
            } else if let expInt = cookiesExp[name] as? Int, expInt > 0 {
                props[.expires] = Date(timeIntervalSince1970: Double(expInt))
            }
            if let cookie = HTTPCookie(properties: props) {
                group.enter()
                cookieStore.setCookie(cookie) { group.leave() }
            }
        }
        group.notify(queue: .main) { [weak self, weak webView] in
            guard let self, let webView, self.accountWebViews[accountId] === webView else { return }
            if self.activeAccountId == accountId {
                self.statusBanner = nil
            }
            if let u = URL(string: siteUrlStr) {
                webView.load(URLRequest(url: u))
            }
        }
    }

    private func teardownWebView(_ wv: WKWebView) {
        wv.stopLoading()
        wv.navigationDelegate = nil
        wv.uiDelegate = nil
        wv.configuration.userContentController.removeAllScriptMessageHandlers()
    }

    func closeAccountSession(accountId: String, clearCookies: Bool = false) {
        if let wv = accountWebViews.removeValue(forKey: accountId) {
            if clearCookies {
                let types = WKWebsiteDataStore.allWebsiteDataTypes()
                wv.configuration.websiteDataStore.removeData(ofTypes: types, modifiedSince: .distantPast) {}
            }
            teardownWebView(wv)
            if activeMuseWebView === wv {
                let nextPair = accountWebViews.first
                activeMuseWebView = nextPair?.value
                activeAccountId = nextPair?.key ?? ""
                if activeAccountId.isEmpty {
                    activeAccountTitle = ""
                }
            }
        }
        accountLastActiveAt.removeValue(forKey: accountId)
        accountSignatures.removeValue(forKey: accountId)
        notifyBackendCloseSession(accountId: accountId)
        syncLiveIdsToSidebar()
    }

    func resetAccountSession(accountId: String) {
        let title = (activeAccountId == accountId && !activeAccountTitle.isEmpty) ? activeAccountTitle : accountId
        closeAccountSession(accountId: accountId, clearCookies: true)
        selectAccount(accountId: accountId, title: title, forceRefresh: true)
    }

    /// 每次 Muse 页面加载完成后，自动将最新 Cookie 回写给后端（在 iPad 登录或刷新会话时立即同步）
    private func syncCookiesBackToBackend(for webView: WKWebView) {
        guard let aid = accountWebViews.first(where: { $0.value === webView })?.key else { return }
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self, weak webView] all in
            guard let self, let webView else { return }
            let museCookies = all.filter {
                $0.domain.lowercased().contains("muse.ai") && $0.name != "hatch_gw"
            }
            guard museCookies.contains(where: { $0.name == "hatch_sess" || $0.name == "hatch_vml" }) else { return }
            var cookieDict: [String: String] = [:]
            var expDict: [String: Int] = [:]
            for c in museCookies {
                cookieDict[c.name] = c.value
                if let exp = c.expiresDate {
                    expDict[c.name] = Int(exp.timeIntervalSince1970)
                }
            }
            DispatchQueue.main.async {
                guard self.accountWebViews[aid] === webView else { return }
                self.fetchApiKey { apiKey in
                    let encoded = aid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? aid
                    guard let url = URL(string: "\(self.baseOrigin)/admin/accounts/\(encoded)/webview-cookies") else { return }
                    var req = URLRequest(url: url)
                    req.httpMethod = "POST"
                    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                    if !apiKey.isEmpty {
                        req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
                    }
                    // 对齐后端 desktop_workspace.py 期望字段名：expires（而非 cookies_exp）
                    let body: [String: Any] = ["cookies": cookieDict, "expires": expDict]
                    req.httpBody = try? JSONSerialization.data(withJSONObject: body)
                    URLSession.shared.dataTask(with: req).resume()
                }
            }
        }
    }

    func handleJSMessage(name: String, body: Any) {
        guard let dict = body as? [String: Any], let action = dict["action"] as? String else { return }
        switch action {
        case "enterWorkspace":
            enterWorkspace()
        case "showAdmin", "enterAdmin":
            enterAdmin()
        case "selectAccount":
            let aid = (dict["account_id"] as? String) ?? ""
            let title = (dict["title"] as? String) ?? aid
            let force = (dict["force_refresh"] as? Bool) ?? false
            selectAccount(accountId: aid, title: title, forceRefresh: force)
        case "reloadAccount":
            let aid = (dict["account_id"] as? String) ?? activeAccountId
            if let wv = accountWebViews[aid] {
                wv.reload()
            } else if !aid.isEmpty {
                selectAccount(accountId: aid, title: activeAccountTitle, forceRefresh: true)
            }
        case "resetAccountSession":
            let aid = (dict["account_id"] as? String) ?? activeAccountId
            if !aid.isEmpty { resetAccountSession(accountId: aid) }
        case "closeAccountSession":
            let aid = (dict["account_id"] as? String) ?? ""
            if !aid.isEmpty { closeAccountSession(accountId: aid, clearCookies: false) }
        case "logoutAccountSession":
            let aid = (dict["account_id"] as? String) ?? ""
            if !aid.isEmpty { closeAccountSession(accountId: aid, clearCookies: true) }
        case "updateTitle":
            if let t = dict["title"] as? String, !t.isEmpty { activeAccountTitle = t }
        case "themeChanged":
            if let t = dict["theme"] as? String {
                preferredColorScheme = (t == "dark") ? .dark : .light
            }
        case "saveBlob":
            if let b64 = dict["base64"] as? String,
               let data = Data(base64Encoded: b64) {
                let rawName = (dict["filename"] as? String) ?? "muse-export.bin"
                let dest = makeTempDownloadURL(suggestedFilename: rawName)
                if (try? data.write(to: dest, options: .atomic)) != nil {
                    presentShareSheet(items: [dest])
                }
            }
        case "share":
            if let urlStr = dict["url"] as? String, let u = URL(string: urlStr) {
                presentShareSheet(items: [u])
            }
        default:
            break
        }
    }

    private func makeTempDownloadURL(suggestedFilename: String) -> URL {
        var safe = URL(fileURLWithPath: suggestedFilename).lastPathComponent
        safe = safe.replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: ":", with: "_")
        if safe.isEmpty || safe == "." || safe == ".." {
            safe = "muse-download-\(Int(Date().timeIntervalSince1970))"
        }
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("MuseHubDownloads", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let dest = dir.appendingPathComponent("\(Int(Date().timeIntervalSince1970))_\(safe)")
        try? FileManager.default.removeItem(at: dest)
        return dest
    }

    private func topMostViewController() -> UIViewController? {
        guard let scene = UIApplication.shared.connectedScenes
            .compactMap({ $0 as? UIWindowScene })
            .first(where: { $0.activationState == .foregroundActive }) ?? UIApplication.shared.connectedScenes.first as? UIWindowScene,
              let root = scene.windows.first(where: { $0.isKeyWindow })?.rootViewController ?? scene.windows.first?.rootViewController else {
            return nil
        }
        var top = root
        while let presented = top.presentedViewController {
            top = presented
        }
        return top
    }

    private func presentShareSheet(items: [Any]) {
        guard let vc = topMostViewController() else { return }
        let av = UIActivityViewController(activityItems: items, applicationActivities: nil)
        if let pop = av.popoverPresentationController {
            pop.sourceView = vc.view
            pop.sourceRect = CGRect(x: vc.view.bounds.midX, y: vc.view.bounds.midY, width: 1, height: 1)
            pop.permittedArrowDirections = []
        }
        vc.present(av, animated: true)
    }
}

extension MuseIPadController: WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    nonisolated func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
        Task { @MainActor in
            if webView === self.adminWebView {
                self.isLoading = true
                self.loadError = nil
            }
        }
    }

    nonisolated func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        Task { @MainActor in
            if webView === self.adminWebView {
                self.isLoading = false
                self.loadError = nil
            } else if webView !== self.sidebarWebView {
                self.syncCookiesBackToBackend(for: webView)
            }
        }
    }

    nonisolated func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        Task { @MainActor in
            if webView === self.adminWebView {
                self.isLoading = false
                self.loadError = error.localizedDescription
            }
        }
    }

    nonisolated func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        Task { @MainActor in
            if webView === self.adminWebView {
                webView.reload()
            } else if webView === self.sidebarWebView {
                self.loadSidebar()
            } else {
                webView.reload()
            }
        }
    }

    nonisolated func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    nonisolated func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationResponse: WKNavigationResponse,
        decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void
    ) {
        if !navigationResponse.canShowMIMEType {
            decisionHandler(.download)
            return
        }
        decisionHandler(.allow)
    }

    nonisolated func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        Task { @MainActor in
            download.delegate = self
        }
    }

    nonisolated func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        Task { @MainActor in
            download.delegate = self
        }
    }

    nonisolated func download(
        _ download: WKDownload,
        decideDestinationUsing response: URLResponse,
        suggestedFilename: String,
        completionHandler: @escaping (URL?) -> Void
    ) {
        Task { @MainActor in
            let dest = self.makeTempDownloadURL(suggestedFilename: suggestedFilename)
            self.activeDownloads[ObjectIdentifier(download)] = dest
            completionHandler(dest)
        }
    }

    nonisolated func downloadDidFinish(_ download: WKDownload) {
        Task { @MainActor in
            if let dest = self.activeDownloads.removeValue(forKey: ObjectIdentifier(download)) {
                self.presentShareSheet(items: [dest])
            }
        }
    }

    nonisolated func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        Task { @MainActor in
            self.activeDownloads.removeValue(forKey: ObjectIdentifier(download))
            self.statusBanner = "下载失败：\(error.localizedDescription)"
        }
    }

    /// 完整接管 target="_blank" 与 window.open（OAuth 登录弹窗 / 外部预览 / 快捷打开），不再静默失效
    nonisolated func webView(
        _ webView: WKWebView,
        createWebViewWith configuration: WKWebViewConfiguration,
        for navigationAction: WKNavigationAction,
        windowFeatures: WKWindowFeatures
    ) -> WKWebView? {
        if let url = navigationAction.request.url {
            Task { @MainActor in
                if url.path.contains("workspace-sidebar") {
                    self.enterWorkspace()
                } else {
                    webView.load(navigationAction.request)
                }
            }
        }
        return nil
    }

    nonisolated func webView(
        _ webView: WKWebView,
        runJavaScriptAlertPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping () -> Void
    ) {
        Task { @MainActor in
            guard let vc = self.topMostViewController() else {
                completionHandler()
                return
            }
            let alert = UIAlertController(title: "Muse Hub", message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "确定", style: .default) { _ in completionHandler() })
            vc.present(alert, animated: true)
        }
    }

    nonisolated func webView(
        _ webView: WKWebView,
        runJavaScriptConfirmPanelWithMessage message: String,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (Bool) -> Void
    ) {
        Task { @MainActor in
            guard let vc = self.topMostViewController() else {
                completionHandler(false)
                return
            }
            let alert = UIAlertController(title: "确认操作", message: message, preferredStyle: .alert)
            alert.addAction(UIAlertAction(title: "取消", style: .cancel) { _ in completionHandler(false) })
            alert.addAction(UIAlertAction(title: "确定", style: .default) { _ in completionHandler(true) })
            vc.present(alert, animated: true)
        }
    }

    nonisolated func webView(
        _ webView: WKWebView,
        runJavaScriptTextInputPanelWithPrompt prompt: String,
        defaultText: String?,
        initiatedByFrame frame: WKFrameInfo,
        completionHandler: @escaping (String?) -> Void
    ) {
        Task { @MainActor in
            guard let vc = self.topMostViewController() else {
                completionHandler(nil)
                return
            }
            let alert = UIAlertController(title: prompt, message: nil, preferredStyle: .alert)
            alert.addTextField { tf in tf.text = defaultText }
            alert.addAction(UIAlertAction(title: "取消", style: .cancel) { _ in completionHandler(nil) })
            alert.addAction(UIAlertAction(title: "确定", style: .default) { _ in
                completionHandler(alert.textFields?.first?.text)
            })
            vc.present(alert, animated: true)
        }
    }
}

/// 避免 WKUserContentController 强引用循环的轻量桥接代理
final class WeakMessageProxy: NSObject, WKScriptMessageHandler {
    weak var target: MuseIPadController?
    init(target: MuseIPadController) { self.target = target }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        let name = message.name
        let body = message.body
        Task { @MainActor in
            target?.handleJSMessage(name: name, body: body)
        }
    }
}

// MARK: - SwiftUI 视图层（11 英寸 iPad 横屏双栏 + 竖屏抽屉全适配）

struct HostedWebView: UIViewRepresentable {
    let webView: WKWebView
    func makeUIView(context: Context) -> WKWebView { webView }
    func updateUIView(_ uiView: WKWebView, context: Context) {}
}

struct MuseIPadRootView: View {
    @ObservedObject var hub: MuseIPadController
    @Binding var serverURL: String
    @Binding var keepAwake: Bool
    @Binding var showServerSheet: Bool
    @State private var isLandscape: Bool = true

    var body: some View {
        // 架构关键：
        // 1. 仅在后台透明探针 GeometryReader 上加 .ignoresSafeArea(.keyboard) 判定物理横竖屏，
        //    彻底杜绝竖屏弹软键盘时翻转 isLandscape 导致整页剧烈抽搐；
        // 2. 主 VStack 保留正常键盘安全区避让，确保 muse.ai 底部输入框弹起键盘时永远不被遮挡！
        VStack(spacing: 0) {
            nativeTopChromeBar(isLandscape: isLandscape)
            Divider()

            ZStack {
                Color(UIColor.systemBackground)

                if hub.mode == .admin {
                    HostedWebView(webView: hub.adminWebView)
                        .ignoresSafeArea(.container, edges: .bottom)
                } else {
                    workspaceBody(isLandscape: isLandscape)
                }

                if hub.mode == .admin, let err = hub.loadError {
                    errorOverlay(err)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(
            GeometryReader { outerGeo in
                Color(UIColor.systemBackground)
                    .onAppear {
                        isLandscape = outerGeo.size.width >= outerGeo.size.height
                    }
                    .onChange(of: outerGeo.size) { sz in
                        let next = sz.width >= sz.height
                        if next != isLandscape {
                            isLandscape = next
                        }
                    }
            }
            .ignoresSafeArea()
        )
        .sheet(isPresented: $showServerSheet) {
            ServerConfigSheet(
                serverURL: $serverURL,
                keepAwake: $keepAwake,
                onSave: {
                    hub.configure(serverURL: serverURL, forceReload: true)
                }
            )
            .presentationDetents([.medium])
        }
    }

    /// 独立非重叠顶部原生控制条（严格位于状态栏安全区下方、WebView 上方，绝不遮挡网页内任何按键）
    @ViewBuilder
    private func nativeTopChromeBar(isLandscape: Bool) -> some View {
        HStack(spacing: 8) {
            if hub.mode == .workspace {
                Button {
                    withAnimation(.spring(response: 0.25, dampingFraction: 0.88)) {
                        if isLandscape {
                            hub.collapseLandscapeSidebar.toggle()
                        } else {
                            hub.showPortraitDrawer.toggle()
                        }
                    }
                } label: {
                    Image(systemName: "sidebar.left")
                        .font(.system(size: 14, weight: .semibold))
                        .frame(width: 28, height: 26)
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .help("展开或收起多号侧边栏")
            }

            HStack(spacing: 2) {
                Button {
                    hub.enterWorkspace()
                } label: {
                    Text("工作台")
                        .font(.caption.weight(.semibold))
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                        .background(hub.mode == .workspace ? Color.accentColor : Color.clear, in: Capsule())
                        .foregroundStyle(hub.mode == .workspace ? Color.white : Color.primary)
                }
                .buttonStyle(.plain)

                Button {
                    hub.enterAdmin()
                } label: {
                    Text("管理 / 画布")
                        .font(.caption.weight(.semibold))
                        .padding(.horizontal, 10)
                        .padding(.vertical, 5)
                        .background(hub.mode == .admin ? Color.accentColor : Color.clear, in: Capsule())
                        .foregroundStyle(hub.mode == .admin ? Color.white : Color.primary)
                }
                .buttonStyle(.plain)
            }
            .padding(2)
            .background(Color.secondary.opacity(0.14), in: Capsule())

            if hub.mode == .workspace, !hub.activeAccountTitle.isEmpty {
                HStack(spacing: 5) {
                    Circle()
                        .fill(Color.green)
                        .frame(width: 6, height: 6)
                    Text(hub.activeAccountTitle)
                        .font(.caption.weight(.medium))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }
                .frame(maxWidth: isLandscape ? 260 : 160, alignment: .leading)
            }

            Spacer(minLength: 8)

            Button {
                hub.reloadCurrent()
            } label: {
                Image(systemName: "arrow.clockwise")
                    .font(.system(size: 13, weight: .semibold))
                    .frame(width: 28, height: 26)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
            .help("强制刷新当前页面 (⌘R)")

            Menu {
                Button { hub.setInputMode("trackpad") } label: {
                    Label("🎛 触控板模式（妙控键盘推荐）", systemImage: "rectangle.and.hand.point.up.left")
                }
                Button { hub.setInputMode("touch") } label: {
                    Label("🖐 纯触屏模式", systemImage: "hand.draw")
                }
                Button { hub.setInputMode("mouse") } label: {
                    Label("🖱 传统键鼠模式", systemImage: "computermouse")
                }
                Button { hub.setInputMode("auto") } label: {
                    Label("⚡ 自动感知", systemImage: "sparkles")
                }
            } label: {
                Label(isLandscape ? "交互" : "", systemImage: "hand.point.up.left")
                    .font(.caption.weight(.semibold))
                    .frame(height: 26)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)

            Menu {
                Button { keepAwake.toggle() } label: {
                    Label(keepAwake ? "已开启防锁屏连拍" : "开启防锁屏连拍", systemImage: keepAwake ? "sun.max.fill" : "moon.zzz")
                }
                Divider()
                Button { showServerSheet = true } label: {
                    Label("切换后端服务器地址 (⌘,)", systemImage: "server.rack")
                }
            } label: {
                Image(systemName: "gearshape")
                    .font(.system(size: 13, weight: .semibold))
                    .frame(width: 28, height: 26)
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
        }
        .padding(.horizontal, 12)
        .frame(height: 38)
        .background(.bar)
    }

    /// 统一工作台容器：单一 HostedWebView(sidebarWebView) 挂载点，旋转屏幕时不会同时挂载两份相同 WKWebView
    @ViewBuilder
    private func workspaceBody(isLandscape: Bool) -> some View {
        let showSidebar = isLandscape ? !hub.collapseLandscapeSidebar : hub.showPortraitDrawer
        let sidebarWidth: CGFloat = isLandscape ? 316 : 326

        ZStack(alignment: .leading) {
            museStageView(isLandscape: isLandscape)
                .padding(.leading, (isLandscape && showSidebar) ? sidebarWidth : 0)

            if !isLandscape && showSidebar {
                Color.black.opacity(0.28)
                    .ignoresSafeArea()
                    .onTapGesture {
                        withAnimation(.spring(response: 0.25, dampingFraction: 0.88)) {
                            hub.showPortraitDrawer = false
                        }
                    }
            }

            if showSidebar {
                HostedWebView(webView: hub.sidebarWebView)
                    .frame(width: sidebarWidth)
                    .background(Color(UIColor.systemBackground))
                    .clipShape(RoundedRectangle(cornerRadius: isLandscape ? 0 : 16, style: .continuous))
                    .overlay(alignment: .trailing) {
                        if isLandscape { Divider() }
                    }
                    .shadow(color: isLandscape ? .clear : .black.opacity(0.22), radius: isLandscape ? 0 : 20, x: 4, y: 0)
                    .padding(.vertical, isLandscape ? 0 : 8)
                    .padding(.leading, isLandscape ? 0 : 8)
                    .transition(.move(edge: .leading))
            }
        }
        .ignoresSafeArea(.container, edges: .bottom)
    }

    @ViewBuilder
    private func museStageView(isLandscape: Bool) -> some View {
        ZStack {
            if let museWV = hub.activeMuseWebView {
                HostedWebView(webView: museWV)
                    .id(hub.activeAccountId)
            } else {
                VStack(spacing: 14) {
                    Image(systemName: "person.2.crop.square.stack")
                        .font(.system(size: 42))
                        .foregroundStyle(.blue)
                    Text("Muse 多号实时工作台")
                        .font(.title3.bold())
                    Text("请在左侧账号列表中点击任意账号，即可在独立隔离沙盒内实时打开 Muse 网页")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                        .multilineTextAlignment(.center)
                        .padding(.horizontal, 32)
                    HStack(spacing: 10) {
                        if !isLandscape {
                            Button("打开账号列表") {
                                withAnimation(.spring(response: 0.25, dampingFraction: 0.88)) {
                                    hub.showPortraitDrawer = true
                                }
                            }
                            .buttonStyle(.borderedProminent)
                        }
                        Button("返回管理台 / 画布") {
                            hub.enterAdmin()
                        }
                        .buttonStyle(.bordered)
                    }
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }

            if let tip = hub.statusBanner {
                Text(tip)
                    .font(.footnote.weight(.medium))
                    .padding(.horizontal, 14)
                    .padding(.vertical, 8)
                    .background(.ultraThinMaterial, in: Capsule())
                    .shadow(radius: 8)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 16)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
                    .padding(.bottom, 22)
            }
        }
    }

    @ViewBuilder
    private func errorOverlay(_ err: String) -> some View {
        VStack(spacing: 14) {
            Image(systemName: "wifi.exclamationmark")
                .font(.system(size: 40))
                .foregroundStyle(.orange)
            Text("无法连接到 Muse Hub 后端")
                .font(.headline)
            Text(err)
                .font(.footnote)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .padding(.horizontal)
            Text("当前地址：\(serverURL)")
                .font(.caption2)
                .foregroundStyle(.tertiary)
            HStack(spacing: 12) {
                Button("重试连接") { hub.reloadCurrent() }
                    .buttonStyle(.borderedProminent)
                Button("修改服务器地址") { showServerSheet = true }
                    .buttonStyle(.bordered)
            }
        }
        .padding(28)
        .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20))
        .shadow(radius: 16)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }
}

struct ServerConfigSheet: View {
    @Binding var serverURL: String
    @Binding var keepAwake: Bool
    var onSave: () -> Void
    @Environment(\.dismiss) private var dismiss
    @State private var draftURL: String = ""

    var body: some View {
        NavigationStack {
            Form {
                Section("Muse Hub 后端地址（支持局域网 IP / Tailscale / 云端地址）") {
                    TextField("http://192.168.1.100:18620/admin", text: $draftURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Text("提示：请在电脑端 Muse Hub 的「互通/设置」页面查看最新局域网 IP、Tailscale 或公网地址后填入此处。")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Section("11 英寸 iPad 制片优化") {
                    Toggle("批量连拍时保持屏幕常亮（防锁屏断连）", isOn: $keepAwake)
                }
            }
            .navigationTitle("iPad 终端连接设置")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("保存并连接") {
                        var cleaned = draftURL.trimmingCharacters(in: .whitespacesAndNewlines)
                        if !cleaned.hasPrefix("http://") && !cleaned.hasPrefix("https://") {
                            cleaned = "http://" + cleaned
                        }
                        if !cleaned.contains("/admin") {
                            cleaned = cleaned.trimmingCharacters(in: CharacterSet(charactersIn: "/")) + "/admin"
                        }
                        serverURL = cleaned
                        onSave()
                        dismiss()
                    }
                    .fontWeight(.semibold)
                }
            }
            .onAppear {
                draftURL = serverURL
            }
        }
    }
}
