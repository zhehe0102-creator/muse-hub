import SwiftUI
import WebKit
import UIKit

/// Muse Hub · iPadOS 原生客户端（专配 11 英寸 iPad Pro / iPad Air 横屏 1194×834 与竖屏 834×1194）
/// 内置两大模式，与 macOS 客户端体验对齐：
/// 1. 完整管理台 / 无限创意画布（/admin）
/// 2. 原生「Muse 多号实时工作台」：左侧 /workspace-sidebar + 右侧按账号物理隔离 WKWebsiteDataStore(forIdentifier:) 的实时 muse.ai 网页
///    - 11" 横屏：左右双栏实时秒切（支持一键折叠侧栏全屏看 Muse）
///    - 11" 竖屏：全屏 Muse 网页 + 左侧滑出账号抽屉，选号后自动收起抽屉
@main
struct MuseHubIPadApp: App {
    @AppStorage("muse_server_url") private var serverURL: String = "http://192.168.31.9:18620/admin"
    @AppStorage("muse_keep_awake") private var keepAwake: Bool = true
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

    @Published var mode: Mode = .admin
    @Published var isLoading: Bool = false
    @Published var loadError: String? = nil
    @Published var activeAccountId: String = ""
    @Published var activeAccountTitle: String = ""
    @Published var statusBanner: String? = nil
    @Published var showPortraitDrawer: Bool = true
    @Published var collapseLandscapeSidebar: Bool = false
    @Published var activeMuseWebView: WKWebView? = nil

    private(set) var baseOrigin: String = "http://192.168.31.9:18620"
    private(set) var adminURL: String = "http://192.168.31.9:18620/admin"
    private var cachedApiKey: String = ""

    let adminWebView: WKWebView
    let sidebarWebView: WKWebView
    private var accountWebViews: [String: WKWebView] = [:]
    private var accountSignatures: [String: String] = [:]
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

        let ua = "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1 MuseHubIPad/2.5"
        for wv in [adminWebView, sidebarWebView] {
            wv.configuration.userContentController.add(WeakMessageProxy(target: self), name: "museDesktop")
            wv.configuration.userContentController.add(WeakMessageProxy(target: self), name: "museIPad")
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

    func selectAccount(accountId: String, title: String, forceRefresh: Bool = false) {
        guard !accountId.isEmpty else { return }
        activeAccountId = accountId
        activeAccountTitle = title.isEmpty ? accountId : title
        showPortraitDrawer = false

        if !forceRefresh, let existing = accountWebViews[accountId] {
            activeMuseWebView = existing
            statusBanner = nil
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

            URLSession.shared.dataTask(with: req) { data, resp, err in
                DispatchQueue.main.async {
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
        let siteUrlStr = (session["site_url"] as? String) ?? "https://muse.ai/"
        let cookies = (session["cookies"] as? [String: String]) ?? [:]
        let cookiesExp = (session["cookies_exp"] as? [String: Any]) ?? [:]
        let stealthScript = (session["stealth_script"] as? String) ?? ""
        let sessionSig = (session["session_signature"] as? String) ?? ""
        let fp = (session["fingerprint"] as? [String: Any]) ?? [:]
        let sandboxUuidStr = (fp["sandbox_uuid"] as? String) ?? ""

        // 将元数据回传侧边栏底部状态条
        if let metaData = try? JSONSerialization.data(withJSONObject: [
            "account_id": accountId,
            "label": (session["label"] as? String) ?? activeAccountTitle,
            "proxy_mode": (session["proxy_mode"] as? String) ?? "本机直连",
            "fingerprint": fp
        ]), let metaJson = String(data: metaData, encoding: .utf8) {
            sidebarWebView.evaluateJavaScript("if(window.__museWorkspace&&window.__museWorkspace.setActiveMeta){window.__museWorkspace.setActiveMeta(\(metaJson));}", completionHandler: nil)
        }

        let needRebuild = forceReload || accountWebViews[accountId] == nil || accountSignatures[accountId] != sessionSig
        let webView: WKWebView
        if !needRebuild, let existing = accountWebViews[accountId] {
            webView = existing
        } else {
            let cfg = WKWebViewConfiguration()
            cfg.allowsInlineMediaPlayback = true
            cfg.mediaTypesRequiringUserActionForPlayback = []
            cfg.allowsPictureInPictureMediaPlayback = true
            cfg.defaultWebpagePreferences.preferredContentMode = .desktop
            if #available(iOS 17.0, *), let uuid = UUID(uuidString: sandboxUuidStr) {
                cfg.websiteDataStore = WKWebsiteDataStore(forIdentifier: uuid)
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

        activeMuseWebView = webView
        syncLiveIdsToSidebar()

        let cookieStore = webView.configuration.websiteDataStore.httpCookieStore
        let group = DispatchGroup()
        for (name, value) in cookies {
            var props: [HTTPCookiePropertyKey: Any] = [
                .name: name,
                .value: value,
                .domain: ".muse.ai",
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
        group.notify(queue: .main) {
            self.statusBanner = nil
            if let u = URL(string: siteUrlStr) {
                webView.load(URLRequest(url: u))
            }
        }
    }

    func closeAccountSession(accountId: String, clearCookies: Bool = false) {
        if let wv = accountWebViews.removeValue(forKey: accountId) {
            if clearCookies {
                let types = WKWebsiteDataStore.allWebsiteDataTypes()
                wv.configuration.websiteDataStore.removeData(ofTypes: types, modifiedSince: .distantPast) {}
            }
            if activeMuseWebView === wv {
                activeMuseWebView = accountWebViews.values.first
                if activeMuseWebView == nil {
                    activeAccountId = ""
                    activeAccountTitle = ""
                }
            }
        }
        accountSignatures.removeValue(forKey: accountId)
        syncLiveIdsToSidebar()
    }

    /// 每次 Muse 页面加载完成后，自动将最新 Cookie 回写给 Mac 后端（在 iPad 登录或刷新会话时立即同步）
    private func syncCookiesBackToBackend(for webView: WKWebView) {
        guard let aid = accountWebViews.first(where: { $0.value === webView })?.key else { return }
        webView.configuration.websiteDataStore.httpCookieStore.getAllCookies { [weak self] all in
            guard let self else { return }
            let museCookies = all.filter { $0.domain.lowercased().contains("muse.ai") }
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
                self.fetchApiKey { apiKey in
                    let encoded = aid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? aid
                    guard let url = URL(string: "\(self.baseOrigin)/admin/accounts/\(encoded)/webview-cookies") else { return }
                    var req = URLRequest(url: url)
                    req.httpMethod = "POST"
                    req.setValue("application/json", forHTTPHeaderField: "Content-Type")
                    if !apiKey.isEmpty {
                        req.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
                    }
                    let body: [String: Any] = ["cookies": cookieDict, "cookies_exp": expDict]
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
        case "closeAccountSession":
            let aid = (dict["account_id"] as? String) ?? ""
            if !aid.isEmpty { closeAccountSession(accountId: aid, clearCookies: false) }
        case "logoutAccountSession":
            let aid = (dict["account_id"] as? String) ?? ""
            if !aid.isEmpty { closeAccountSession(accountId: aid, clearCookies: true) }
        case "updateTitle":
            if let t = dict["title"] as? String, !t.isEmpty { activeAccountTitle = t }
        case "share":
            if let urlStr = dict["url"] as? String, let u = URL(string: urlStr) {
                presentShareSheet(url: u)
            }
        default:
            break
        }
    }

    private func presentShareSheet(url: URL) {
        guard let scene = UIApplication.shared.connectedScenes.first as? UIWindowScene,
              let rootVC = scene.windows.first?.rootViewController else { return }
        let av = UIActivityViewController(activityItems: [url], applicationActivities: nil)
        av.popoverPresentationController?.sourceView = rootVC.view
        rootVC.present(av, animated: true)
    }
}

extension MuseIPadController: WKNavigationDelegate, WKUIDelegate {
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

    var body: some View {
        // 用忽略键盘的窗口物理尺寸判定横竖屏，防止竖屏弹出软键盘时把 isLandscape 误翻转导致整页剧烈抖动重绘！
        GeometryReader { outerGeo in
            let isLandscape = outerGeo.size.width >= outerGeo.size.height

            // 采用结构化 VStack（独立 38pt 顶部原生控制条 + 下方主内容区），
            // 从布局架构上彻底杜绝任何原生按钮与 muse.ai 或画布四角按钮重叠！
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
            .background(Color(UIColor.systemBackground).ignoresSafeArea())
        }
        .ignoresSafeArea(.keyboard, edges: .bottom)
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
            // 左侧：工作台侧栏开关 + 模式切换 + 当前账号名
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

            // 右侧：强刷 + 交互模型切换 + 服务器/防锁屏设置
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

    @ViewBuilder
    private func workspaceBody(isLandscape: Bool) -> some View {
        if isLandscape {
            // 11 英寸 iPad 横屏（1194×834）：真双栏实时多号工作台
            HStack(spacing: 0) {
                if !hub.collapseLandscapeSidebar {
                    HostedWebView(webView: hub.sidebarWebView)
                        .frame(width: 316)
                        .overlay(alignment: .trailing) {
                            Divider()
                        }
                }
                museStageView(isLandscape: true)
            }
            .ignoresSafeArea(.container, edges: .bottom)
        } else {
            // 11 英寸 iPad 竖屏（834×1194）：全屏 Muse + 左侧滑出账号抽屉
            ZStack(alignment: .leading) {
                museStageView(isLandscape: false)

                if hub.showPortraitDrawer {
                    Color.black.opacity(0.28)
                        .ignoresSafeArea()
                        .onTapGesture {
                            withAnimation(.spring(response: 0.25, dampingFraction: 0.88)) {
                                hub.showPortraitDrawer = false
                            }
                        }

                    HostedWebView(webView: hub.sidebarWebView)
                        .frame(width: 326)
                        .background(Color(UIColor.systemBackground))
                        .clipShape(RoundedRectangle(cornerRadius: 16, style: .continuous))
                        .shadow(color: .black.opacity(0.22), radius: 20, x: 4, y: 0)
                        .padding(.vertical, 8)
                        .padding(.leading, 8)
                        .transition(.move(edge: .leading))
                }
            }
            .ignoresSafeArea(.container, edges: .bottom)
        }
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
                    TextField("http://192.168.31.9:18620/admin", text: $draftURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Button("一键填入本机 Mac 局域网地址 (192.168.31.9:18620)") {
                        draftURL = "http://192.168.31.9:18620/admin"
                    }
                    .font(.footnote)
                    Text("提示：也可在电脑端「互通/设置」页面查看最新局域网、Tailscale 或公网地址。")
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
