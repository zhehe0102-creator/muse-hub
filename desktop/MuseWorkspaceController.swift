import AppKit
import CryptoKit
import Foundation
import Network
import WebKit

/// 隔离世界（WKContentWorld.defaultClient）被动额度感知代理：避免强引用循环，且 muse.ai 页面脚本零可见性。
private final class PassiveQuotaScriptProxy: NSObject, WKScriptMessageHandler {
    weak var owner: MuseWorkspaceController?
    let accountId: String

    init(owner: MuseWorkspaceController, accountId: String) {
        self.owner = owner
        self.accountId = accountId
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any] else { return }
        owner?.handlePassiveQuotaReport(accountId: accountId, payload: body)
    }
}

/// 单个 Muse 账号在桌面工作台中的常驻独立浏览器会话（独立 DataStore + 与独立 Chrome 100% 一致的代理与指纹）。
final class MuseAccountWebSession: NSObject {
    let accountId: String
    var displayTitle: String
    let webView: WKWebView
    let dataStore: WKWebsiteDataStore
    var acceptLanguage: String = ""
    var lastActiveAt: Date = Date()
    var lastCookieSignature: String = ""
    var lastPassiveQuotaSig: String = ""
    var proxySignature: String = ""
    var sessionSignature: String = ""
    var autoRetryCount: Int = 0
    var popupWindows: [NSWindow] = []
    var popupObservers: [ObjectIdentifier: NSObjectProtocol] = [:]

    init(accountId: String, displayTitle: String, webView: WKWebView, dataStore: WKWebsiteDataStore) {
        self.accountId = accountId
        self.displayTitle = displayTitle
        self.webView = webView
        self.dataStore = dataStore
        super.init()
    }
}

/// 侧栏与右侧主舞台之间的可拉伸分隔条：
/// - 视觉仅 1px 优雅淡灰线，交互热区宽 9px（极易抓握）；
/// - 鼠标悬停/拖动时亮起 2px 蓝色指示线并切换左右拉伸光标；
/// - 双击一键恢复默认舒适宽度，松手回调持久化宽度。
final class WorkspaceDividerView: NSView {
    var onDragDelta: ((CGFloat) -> Void)?
    var onDragEnded: (() -> Void)?
    var onDoubleClick: (() -> Void)?

    private let hairline = CALayer()
    private var tracking: NSTrackingArea?
    private var lastX: CGFloat = 0
    private var isDragging = false

    private let normalColor = NSColor(calibratedRed: 0.90, green: 0.92, blue: 0.95, alpha: 1).cgColor
    private let activeColor = NSColor(calibratedRed: 0.23, green: 0.51, blue: 0.96, alpha: 0.88).cgColor

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.backgroundColor = NSColor.clear.cgColor
        hairline.backgroundColor = normalColor
        layer?.addSublayer(hairline)
    }

    required init?(coder: NSCoder) { fatalError("init(coder:) has not been implemented") }

    override func layout() {
        super.layout()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        let w: CGFloat = isDragging ? 2.0 : 1.0
        hairline.frame = CGRect(x: floor((bounds.width - w) / 2.0), y: 0, width: w, height: bounds.height)
        CATransaction.commit()
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let t = tracking { removeTrackingArea(t) }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        tracking = area
    }

    override func resetCursorRects() {
        addCursorRect(bounds, cursor: .resizeLeftRight)
    }

    private func setHighlighted(_ on: Bool) {
        CATransaction.begin()
        CATransaction.setAnimationDuration(0.12)
        let w: CGFloat = on ? 2.0 : 1.0
        hairline.backgroundColor = on ? activeColor : normalColor
        hairline.frame = CGRect(x: floor((bounds.width - w) / 2.0), y: 0, width: w, height: bounds.height)
        CATransaction.commit()
    }

    override func mouseEntered(with event: NSEvent) {
        setHighlighted(true)
        NSCursor.resizeLeftRight.set()
    }

    override func mouseExited(with event: NSEvent) {
        if !isDragging {
            setHighlighted(false)
            NSCursor.arrow.set()
        }
    }

    override func mouseDown(with event: NSEvent) {
        if event.clickCount == 2 {
            onDoubleClick?()
            return
        }
        guard let win = self.window else { return }
        isDragging = true
        lastX = event.locationInWindow.x
        setHighlighted(true)
        NSCursor.resizeLeftRight.push()
        // 使用 AppKit 模态事件追踪循环，即使鼠标快速甩进左右 WKWebView 也绝不脱手、光标不闪烁
        win.trackEvents(matching: [.leftMouseDragged, .leftMouseUp], timeout: NSEvent.foreverDuration, mode: .eventTracking) { ev, stop in
            guard let ev = ev else { return }
            switch ev.type {
            case .leftMouseDragged:
                let curX = ev.locationInWindow.x
                let delta = curX - self.lastX
                self.lastX = curX
                if abs(delta) > 0.01 {
                    self.onDragDelta?(delta)
                }
            case .leftMouseUp:
                stop.pointee = true
            default:
                break
            }
        }
        isDragging = false
        NSCursor.pop()
        setHighlighted(false)
        onDragEnded?()
    }
}

/// 独立的「Muse 多号实时工作台」原生控制器：
/// - 左侧默认 356px（支持 9px 宽热区顺滑拉伸 272~580px，自动记忆宽度，双击复位）；
/// - 与独立 Chrome 浏览器 100% 共享同一份账号指纹（UA / Accept-Language / 时区 / 语言 / 屏幕 / CPU / 内存 / WebGL / Canvas / Audio / MediaDevices / ClientRects / WebRTC）与代理路由（SOCKS5 / HTTP / {account} 模板 / 前置二级中转，失败绝不回退直连）；
/// - 自动同步独立 Chrome 登录态与代理变更，并维持 browser_mutex 互斥保护。
final class MuseWorkspaceController: NSObject, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private static let widthDefaultsKey = "MuseHubWorkspaceSidebarWidth"
    private static let defaultSidebarWidth: CGFloat = 356
    private static let minSidebarWidth: CGFloat = 272
    private static let maxSidebarWidth: CGFloat = 580
    private static let maxLiveSessions = 16

    let containerView: NSView
    let sidebarWebView: WKWebView
    private var sidebarWidthConstraint: NSLayoutConstraint!
    private let dividerView: WorkspaceDividerView
    private let stageView: NSView
    private let placeholderView: NSView
    private let placeholderTitle: NSTextField
    private let placeholderSub: NSTextField
    private let placeholderSpinner: NSProgressIndicator

    private var sessions: [String: MuseAccountWebSession] = [:]
    private var pendingWipes: [String: [() -> Void]] = [:]
    private(set) var activeAccountId: String?
    var activeDisplayTitle: String? {
        guard let aid = activeAccountId else { return nil }
        return sessions[aid]?.displayTitle
    }
    private var cookieSyncTimer: Timer?
    private var heartbeatTimer: Timer?
    private var activeDownloads: [ObjectIdentifier: URL] = [:]

    var onTitleChange: ((String) -> Void)?
    var onRequestAdmin: (() -> Void)?
    var onSidebarReady: (() -> Void)?
    weak var hostWindow: NSWindow?

    private lazy var localApiSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 12.0
        return URLSession(configuration: cfg)
    }()

    private lazy var remoteApiSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15.0
        return URLSession(configuration: cfg)
    }()

    private func apiSession(for url: URL?) -> URLSession {
        let host = (url?.host ?? "").lowercased()
        if host == "127.0.0.1" || host == "localhost" || host == "::1" {
            return localApiSession
        }
        return remoteApiSession
    }

    init(frame: NSRect, scriptHandler: WKScriptMessageHandler) {
        containerView = NSView(frame: frame)
        containerView.autoresizingMask = [.width, .height]

        let savedW = CGFloat(UserDefaults.standard.double(forKey: Self.widthDefaultsKey))
        let initialWidth = (savedW >= Self.minSidebarWidth && savedW <= Self.maxSidebarWidth)
            ? savedW
            : Self.defaultSidebarWidth

        // 左侧双栏工作台（56px 图标轨 + 可拉伸账号面板）
        let sideCfg = WKWebViewConfiguration()
        sideCfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        sideCfg.userContentController.add(scriptHandler, name: "museDesktop")
        sidebarWebView = WKWebView(frame: .zero, configuration: sideCfg)
        sidebarWebView.translatesAutoresizingMaskIntoConstraints = false
        sidebarWebView.setValue(false, forKey: "drawsBackground")

        // 右侧多号真实 Muse 网页舞台（使用系统自适应背景色，深色模式下零白闪）
        stageView = NSView(frame: .zero)
        stageView.translatesAutoresizingMaskIntoConstraints = false
        stageView.wantsLayer = true
        stageView.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor

        // 9px 宽隐形热区 + 1px 细线分隔条（浮于分界线上，极易抓取拉伸）
        dividerView = WorkspaceDividerView(frame: .zero)
        dividerView.translatesAutoresizingMaskIntoConstraints = false

        // 右侧未选号/加载中极简占位提示
        placeholderView = NSView(frame: .zero)
        placeholderView.translatesAutoresizingMaskIntoConstraints = false
        placeholderView.wantsLayer = true
        placeholderView.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 10
        stack.translatesAutoresizingMaskIntoConstraints = false

        placeholderSpinner = NSProgressIndicator()
        placeholderSpinner.style = .spinning
        placeholderSpinner.controlSize = .regular

        placeholderTitle = NSTextField(labelWithString: "Muse 多号实时工作台")
        placeholderTitle.font = NSFont.systemFont(ofSize: 16, weight: .semibold)
        placeholderTitle.textColor = NSColor.labelColor

        placeholderSub = NSTextField(labelWithString: "点击左侧任意账号，即刻在独立隔离沙盒中打开并秒切")
        placeholderSub.font = NSFont.systemFont(ofSize: 12.5)
        placeholderSub.textColor = NSColor.secondaryLabelColor

        stack.addArrangedSubview(placeholderSpinner)
        stack.addArrangedSubview(placeholderTitle)
        stack.addArrangedSubview(placeholderSub)
        placeholderView.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: placeholderView.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: placeholderView.centerYAnchor),
        ])
        stageView.addSubview(placeholderView)
        NSLayoutConstraint.activate([
            placeholderView.leadingAnchor.constraint(equalTo: stageView.leadingAnchor),
            placeholderView.trailingAnchor.constraint(equalTo: stageView.trailingAnchor),
            placeholderView.topAnchor.constraint(equalTo: stageView.topAnchor),
            placeholderView.bottomAnchor.constraint(equalTo: stageView.bottomAnchor),
        ])

        containerView.addSubview(sidebarWebView)
        containerView.addSubview(stageView)
        // dividerView 最后添加，确保 9px 热区在最顶层响应拖拽
        containerView.addSubview(dividerView)

        super.init()

        sidebarWidthConstraint = sidebarWebView.widthAnchor.constraint(equalToConstant: initialWidth)
        NSLayoutConstraint.activate([
            sidebarWebView.leadingAnchor.constraint(equalTo: containerView.leadingAnchor),
            sidebarWebView.topAnchor.constraint(equalTo: containerView.topAnchor),
            sidebarWebView.bottomAnchor.constraint(equalTo: containerView.bottomAnchor),
            sidebarWidthConstraint,

            stageView.leadingAnchor.constraint(equalTo: sidebarWebView.trailingAnchor, constant: 1),
            stageView.trailingAnchor.constraint(equalTo: containerView.trailingAnchor),
            stageView.topAnchor.constraint(equalTo: containerView.topAnchor),
            stageView.bottomAnchor.constraint(equalTo: containerView.bottomAnchor),

            dividerView.centerXAnchor.constraint(equalTo: sidebarWebView.trailingAnchor),
            dividerView.topAnchor.constraint(equalTo: containerView.topAnchor),
            dividerView.bottomAnchor.constraint(equalTo: containerView.bottomAnchor),
            dividerView.widthAnchor.constraint(equalToConstant: 9),
        ])

        dividerView.onDragDelta = { [weak self] dx in
            guard let self = self else { return }
            let maxW = min(Self.maxSidebarWidth, max(Self.minSidebarWidth, self.containerView.bounds.width - 420))
            let nextW = max(Self.minSidebarWidth, min(maxW, self.sidebarWidthConstraint.constant + dx))
            self.sidebarWidthConstraint.constant = nextW
        }
        dividerView.onDragEnded = { [weak self] in
            guard let self = self else { return }
            UserDefaults.standard.set(Double(self.sidebarWidthConstraint.constant), forKey: Self.widthDefaultsKey)
        }
        dividerView.onDoubleClick = { [weak self] in
            guard let self = self else { return }
            self.sidebarWidthConstraint.constant = Self.defaultSidebarWidth
            UserDefaults.standard.set(Double(Self.defaultSidebarWidth), forKey: Self.widthDefaultsKey)
        }

        sidebarWebView.navigationDelegate = self
        sidebarWebView.uiDelegate = self
        startTimers()
    }

    deinit {
        cookieSyncTimer?.invalidate()
        heartbeatTimer?.invalidate()
    }

    // MARK: - 侧边栏加载与双向状态推送

    func loadSidebar() {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        let ucc = sidebarWebView.configuration.userContentController
        ucc.removeAllUserScripts()
        if !key.isEmpty,
           let jsonData = try? JSONSerialization.data(withJSONObject: [key]),
           let jsonArr = String(data: jsonData, encoding: .utf8),
           jsonArr.count >= 4 {
            let escaped = String(jsonArr.dropFirst().dropLast())
            let js = "try { localStorage.setItem('muse_hub_key', \(escaped)); } catch(e) {}"
            ucc.addUserScript(WKUserScript(source: js, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        }
        guard let url = URL(string: "\(base)/workspace-sidebar") else { return }
        sidebarWebView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
    }

    func refreshSidebarList() {
        sidebarWebView.evaluateJavaScript("if(window.__museWorkspace){window.__museWorkspace.refresh();}", completionHandler: nil)
    }

    func notifySidebarMode(_ mode: String) {
        let safe = (mode == "admin") ? "admin" : "muse"
        sidebarWebView.evaluateJavaScript("if(window.__museWorkspace){window.__museWorkspace.setMode('\(safe)');}", completionHandler: nil)
    }

    private func notifySidebarLiveSessions() {
        let ids = Array(sessions.keys)
        guard let data = try? JSONSerialization.data(withJSONObject: ids),
              let jsonStr = String(data: data, encoding: .utf8) else { return }
        sidebarWebView.evaluateJavaScript("if(window.__museWorkspace&&window.__museWorkspace.setLiveIds){window.__museWorkspace.setLiveIds(\(jsonStr));}", completionHandler: nil)
    }

    private func notifySidebarSessionMeta(_ payload: [String: Any]) {
        guard let fp = payload["fingerprint"] as? [String: Any] else { return }
        let meta: [String: Any] = [
            "account_id": (payload["account_id"] as? String) ?? "",
            "fp_id": (fp["fp_id"] as? String) ?? "",
            "proxy_mode": (payload["proxy_mode"] as? String) ?? "本机直连",
            "chrome_open": (payload["chrome_open"] as? Bool) ?? false,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: meta),
              let jsonStr = String(data: data, encoding: .utf8) else { return }
        sidebarWebView.evaluateJavaScript("if(window.__museWorkspace&&window.__museWorkspace.setActiveMeta){window.__museWorkspace.setActiveMeta(\(jsonStr));}", completionHandler: nil)
    }

    // MARK: - 稳定按账号派生独立隔离 DataStore UUID

    private static func stableUUID(for accountId: String) -> UUID {
        let digest = SHA256.hash(data: Data("muse-hub-webview-store:\(accountId)".utf8))
        var bytes = Array(digest.prefix(16))
        bytes[6] = (bytes[6] & 0x0F) | 0x50
        bytes[8] = (bytes[8] & 0x3F) | 0x80
        let tuple: uuid_t = (
            bytes[0], bytes[1], bytes[2], bytes[3],
            bytes[4], bytes[5], bytes[6], bytes[7],
            bytes[8], bytes[9], bytes[10], bytes[11],
            bytes[12], bytes[13], bytes[14], bytes[15]
        )
        return UUID(uuid: tuple)
    }

    // MARK: - 账号切换核心逻辑（秒切不重载 + 代理/登录态变更自动热重建）

    private func teardownSession(_ sess: MuseAccountWebSession) {
        for (_, obs) in sess.popupObservers {
            NotificationCenter.default.removeObserver(obs)
        }
        sess.popupObservers.removeAll()
        for win in sess.popupWindows {
            win.close()
        }
        sess.popupWindows.removeAll()
        sess.webView.stopLoading()
        sess.webView.navigationDelegate = nil
        sess.webView.uiDelegate = nil
        sess.webView.configuration.userContentController.removeScriptMessageHandler(forName: "musePassiveQuota", contentWorld: .defaultClient)
        sess.webView.removeFromSuperview()
    }

    func selectAccount(accountId: String, title: String, forceRefresh: Bool = false) {
        activeAccountId = accountId
        onTitleChange?("Muse · \(title)")

        if forceRefresh {
            if let old = sessions.removeValue(forKey: accountId) {
                teardownSession(old)
                notifySidebarLiveSessions()
            }
            showPlaceholder(title: "正在无感切入 \(title) …", subtitle: "已同步最新登录会话、独立指纹与代理配置，正在打开 Muse", spinning: true)
            fetchBootstrapAndMount(accountId: accountId, title: title, forceReload: true)
            return
        }

        if let existing = sessions[accountId] {
            existing.displayTitle = title
            existing.lastActiveAt = Date()
            showWebView(existing.webView)
            sendHeartbeat(accountId: accountId)
            verifySessionConsistencyIfNeeded(existing)
            return
        }

        showPlaceholder(title: "正在准备 \(title) …", subtitle: "正在同步与独立浏览器一致的指纹、代理与隔离沙盒", spinning: true)
        fetchBootstrapAndMount(accountId: accountId, title: title, forceReload: false)
    }

    private func startTrackedWipe(accountId: String, dataStore: WKWebsiteDataStore) {
        let alreadyWiping = (pendingWipes[accountId] != nil)
        if !alreadyWiping {
            pendingWipes[accountId] = []
        }
        let allTypes = WKWebsiteDataStore.allWebsiteDataTypes()
        dataStore.removeData(ofTypes: allTypes, modifiedSince: .distantPast) { [weak self] in
            DispatchQueue.main.async {
                guard let self = self else { return }
                let callbacks = self.pendingWipes.removeValue(forKey: accountId) ?? []
                callbacks.forEach { $0() }
            }
        }
    }

    private func runAfterPendingWipe(accountId: String, _ work: @escaping () -> Void) {
        if var list = pendingWipes[accountId] {
            list.append(work)
            pendingWipes[accountId] = list
        } else {
            work()
        }
    }

    /// 工作台一键退出登录：彻底销毁内存 WebView、清空该号独立 WKWebsiteDataStore 沙盒并释放代理中转，绝不重新加载登录页（防后台挂活）。
    func logoutAccountSession(accountId: String, displayName: String = "") {
        let wasActive = (activeAccountId == accountId)
        let title = displayName.isEmpty ? (sessions[accountId]?.displayTitle ?? accountId) : displayName
        if let sess = sessions.removeValue(forKey: accountId) {
            teardownSession(sess)
            startTrackedWipe(accountId: accountId, dataStore: sess.dataStore)
        } else if #available(macOS 14.0, *) {
            let ds = WKWebsiteDataStore(forIdentifier: Self.stableUUID(for: accountId))
            startTrackedWipe(accountId: accountId, dataStore: ds)
        }
        notifySidebarLiveSessions()
        notifyBackendCloseSession(accountId: accountId)
        if wasActive {
            activeAccountId = nil
            onTitleChange?("Muse Hub · 多号实时工作台")
            showPlaceholder(
                title: "已安全退出 \(title)",
                subtitle: "该账号的隔离沙盒与登录态已彻底清空，点击左侧任意账号即可切换或一键自动登录",
                spinning: false
            )
        }
    }

    func reloadAccount(accountId: String) {
        if let existing = sessions[accountId] {
            existing.autoRetryCount = 0
            if activeAccountId == accountId {
                showWebView(existing.webView)
            }
            clearStaleGatewayCookie(in: existing.dataStore) { [weak self, weak existing] in
                guard let self = self, let existing = existing else { return }
                let curUrl = existing.webView.url?.absoluteString ?? ""
                if curUrl.isEmpty || curUrl == "about:blank" {
                    let target = URL(string: "https://muse.ai/")!
                    existing.webView.load(self.makeMuseRequest(url: target, acceptLanguage: existing.acceptLanguage))
                } else {
                    existing.webView.reload()
                }
            }
        } else {
            selectAccount(accountId: accountId, title: accountId)
        }
    }

    func resetAccountSession(accountId: String) {
        let prevTitle = sessions[accountId]?.displayTitle ?? accountId
        closeAccountSession(accountId: accountId, wipeDataStore: true, clearActiveIfMatched: false, notifyBackend: true)
        runAfterPendingWipe(accountId: accountId) { [weak self] in
            guard let self = self, self.activeAccountId == accountId else { return }
            self.fetchBootstrapAndMount(accountId: accountId, title: prevTitle, forceReload: true)
        }
    }

    func closeAccountSession(accountId: String, wipeDataStore: Bool = false, clearActiveIfMatched: Bool = true, notifyBackend: Bool = true) {
        if let sess = sessions.removeValue(forKey: accountId) {
            teardownSession(sess)
            if wipeDataStore {
                startTrackedWipe(accountId: accountId, dataStore: sess.dataStore)
            }
        } else if wipeDataStore {
            if #available(macOS 14.0, *) {
                let ds = WKWebsiteDataStore(forIdentifier: Self.stableUUID(for: accountId))
                startTrackedWipe(accountId: accountId, dataStore: ds)
            }
        }
        notifySidebarLiveSessions()
        if notifyBackend {
            notifyBackendCloseSession(accountId: accountId)
        }
        if clearActiveIfMatched && activeAccountId == accountId {
            activeAccountId = nil
            showPlaceholder(title: "Muse 多号实时工作台", subtitle: "点击左侧任意账号即可开始", spinning: false)
        }
    }

    func closeAllSessions(completion: (() -> Void)? = nil) {
        let ids = Array(sessions.keys)
        for aid in ids {
            if let sess = sessions.removeValue(forKey: aid) {
                teardownSession(sess)
            }
        }
        activeAccountId = nil
        notifySidebarLiveSessions()
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let url = URL(string: "\(base)/admin/webview-sessions/close-all") else {
            completion?()
            return
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.timeoutInterval = 1.0
        if !key.isEmpty { req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
        apiSession(for: req.url).dataTask(with: req) { _, _, _ in
            completion?()
        }.resume()
    }

    func zoomActiveWebView(delta: CGFloat? = nil) {
        guard let aid = activeAccountId, let sess = sessions[aid] else { return }
        if let d = delta {
            sess.webView.pageZoom = max(0.7, min(1.8, sess.webView.pageZoom + d))
        } else {
            sess.webView.pageZoom = 1.0
        }
    }

    private func showPlaceholder(title: String, subtitle: String, spinning: Bool) {
        for sess in sessions.values {
            sess.webView.isHidden = true
        }
        placeholderTitle.stringValue = title
        placeholderSub.stringValue = subtitle
        placeholderView.isHidden = false
        if spinning {
            placeholderSpinner.isHidden = false
            placeholderSpinner.startAnimation(nil)
        } else {
            placeholderSpinner.stopAnimation(nil)
            placeholderSpinner.isHidden = true
        }
    }

    private func showWebView(_ target: WKWebView) {
        placeholderSpinner.stopAnimation(nil)
        placeholderView.isHidden = true
        let wasHidden = target.isHidden
        for sess in sessions.values {
            sess.webView.isHidden = (sess.webView !== target)
        }
        target.isHidden = false
        // GPU 合成层极轻淡入（0.14s），秒切账号视觉丝滑无生硬跳闪
        if wasHidden {
            target.wantsLayer = true
            if let layer = target.layer {
                let anim = CABasicAnimation(keyPath: "opacity")
                anim.fromValue = 0.86
                anim.toValue = 1.0
                anim.duration = 0.14
                anim.timingFunction = CAMediaTimingFunction(name: .easeOut)
                layer.add(anim, forKey: "wsSwitchFade")
            }
        }
    }

    private func evictLRUSessionIfNeeded(keeping keepId: String) {
        while sessions.count >= Self.maxLiveSessions {
            let candidate = sessions.values
                .filter { $0.accountId != keepId }
                .min { $0.lastActiveAt < $1.lastActiveAt }
            guard let victim = candidate else { break }
            closeAccountSession(accountId: victim.accountId, wipeDataStore: false)
        }
    }

    private func clearStaleGatewayCookie(in dataStore: WKWebsiteDataStore, completion: @escaping () -> Void) {
        let cookieStore = dataStore.httpCookieStore
        cookieStore.getAllCookies { cookies in
            let stale = cookies.filter {
                $0.name == "hatch_gw" && ($0.domain.lowercased() == "muse.ai" || $0.domain.lowercased().hasSuffix(".muse.ai"))
            }
            if stale.isEmpty {
                DispatchQueue.main.async { completion() }
                return
            }
            let group = DispatchGroup()
            for ck in stale {
                group.enter()
                cookieStore.delete(ck) { group.leave() }
            }
            group.notify(queue: .main) { completion() }
        }
    }

    private func makeMuseRequest(url: URL, acceptLanguage: String) -> URLRequest {
        var req = URLRequest(url: url)
        if !acceptLanguage.isEmpty {
            req.setValue(acceptLanguage, forHTTPHeaderField: "Accept-Language")
        }
        return req
    }

    // MARK: - 后端会话准备 + 创建隔离 WKWebView

    private func fetchBootstrap(accountId: String, completion: @escaping (Result<[String: Any], Error>) -> Void) {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(base)/admin/accounts/\(encoded)/webview-session") else {
            completion(.failure(NSError(domain: "MuseWorkspace", code: 400, userInfo: [NSLocalizedDescriptionKey: "账号 ID 无效"])))
            return
        }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !key.isEmpty {
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        apiSession(for: req.url).dataTask(with: req) { data, resp, err in
            if let err = err {
                completion(.failure(err))
                return
            }
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let json = (data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            if code >= 200 && code < 300 {
                completion(.success(json))
            } else {
                let msg = (json["detail"] as? String) ?? "HTTP \(code)"
                completion(.failure(NSError(domain: "MuseWorkspace", code: code, userInfo: [NSLocalizedDescriptionKey: msg])))
            }
        }.resume()
    }

    private func fetchBootstrapAndMount(accountId: String, title: String, forceReload: Bool) {
        fetchBootstrap(accountId: accountId) { [weak self] result in
            DispatchQueue.main.async {
                guard let self = self else { return }
                switch result {
                case .failure(let err):
                    if self.activeAccountId == accountId {
                        self.showPlaceholder(title: "无法打开 \(title)", subtitle: err.localizedDescription, spinning: false)
                    }
                case .success(let payload):
                    self.mountSession(accountId: accountId, title: title, payload: payload, forceReload: forceReload)
                }
            }
        }
    }

    /// 切回常驻会话时后台核验：若该号在管理台修改了代理/前置中转，或在独立 Chrome 中重新登录了新会话，则自动热重建对齐！
    private func verifySessionConsistencyIfNeeded(_ sess: MuseAccountWebSession) {
        fetchBootstrap(accountId: sess.accountId) { [weak self, weak sess] result in
            guard let self = self, let sess = sess, case .success(let payload) = result else { return }
            let pSig = (payload["proxy_signature"] as? String) ?? ""
            let pScheme = (payload["proxy_scheme"] as? String) ?? ""
            let pHost = (payload["proxy_host"] as? String) ?? ""
            let pPort = (payload["proxy_port"] as? Int) ?? 0
            let fullProxySig = "\(pSig)|\(pScheme)://\(pHost):\(pPort)"
            let newSessSig = (payload["session_signature"] as? String) ?? ""

            DispatchQueue.main.async {
                guard self.sessions[sess.accountId] === sess else { return }
                self.notifySidebarSessionMeta(payload)
                let proxyChanged = (fullProxySig != sess.proxySignature)
                let sessionRefreshedExternally = (!newSessSig.isEmpty && newSessSig != sess.sessionSignature)
                if proxyChanged || sessionRefreshedExternally {
                    let title = sess.displayTitle
                    // 关键修复：热重建时既不清空 activeAccountId，也不关闭后端刚刚准备好的代理中转端口
                    self.closeAccountSession(accountId: sess.accountId, wipeDataStore: false, clearActiveIfMatched: false, notifyBackend: false)
                    self.mountSession(accountId: sess.accountId, title: title, payload: payload, forceReload: true)
                }
            }
        }
    }

    private func mountSession(accountId: String, title: String, payload: [String: Any], forceReload: Bool) {
        runAfterPendingWipe(accountId: accountId) { [weak self] in
            self?.performMountSession(accountId: accountId, title: title, payload: payload, forceReload: forceReload)
        }
    }

    private func performMountSession(accountId: String, title: String, payload: [String: Any], forceReload: Bool) {
        if !forceReload, let existing = sessions[accountId] {
            existing.lastActiveAt = Date()
            if activeAccountId == accountId {
                showWebView(existing.webView)
                notifySidebarSessionMeta(payload)
            }
            return
        }
        // forceReload 重建前先彻底移除旧 WKWebView，防止孤立视图叠加与内存泄漏
        if let old = sessions.removeValue(forKey: accountId) {
            teardownSession(old)
        }

        // 强安全保护：若账号配置了代理，绝不允许因系统/端口异常而静默降级直连
        let proxyConfigured = (payload["proxy_configured"] as? Bool) ?? false
        let proxyScheme = (payload["proxy_scheme"] as? String) ?? ""
        let proxyHost = (payload["proxy_host"] as? String) ?? ""
        let proxyPort = (payload["proxy_port"] as? Int) ?? 0
        if proxyConfigured {
            if #available(macOS 14.0, *) {
                guard !proxyHost.isEmpty, proxyPort > 0, proxyPort <= 65535,
                      NWEndpoint.Port(rawValue: UInt16(proxyPort)) != nil else {
                    if activeAccountId == accountId {
                        showPlaceholder(title: "代理配置异常（已拒绝直连）", subtitle: "未获取到有效代理端点，请检查该账号的代理设置", spinning: false)
                    }
                    return
                }
            } else {
                if activeAccountId == accountId {
                    showPlaceholder(title: "当前 macOS 版本不支持 WebView 独立代理", subtitle: "为防泄露真实 IP 已拒绝直连，请使用独立 Chrome 窗口打开", spinning: false)
                }
                return
            }
        }

        evictLRUSessionIfNeeded(keeping: accountId)

        let config = WKWebViewConfiguration()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        config.preferences.javaScriptCanOpenWindowsAutomatically = true

        let dataStore: WKWebsiteDataStore
        if #available(macOS 14.0, *) {
            dataStore = WKWebsiteDataStore(forIdentifier: Self.stableUUID(for: accountId))
            if proxyConfigured, let nwPort = NWEndpoint.Port(rawValue: UInt16(proxyPort)) {
                let endpoint = NWEndpoint.hostPort(host: NWEndpoint.Host(proxyHost), port: nwPort)
                if proxyScheme == "socks5" {
                    dataStore.proxyConfigurations = [ProxyConfiguration(socksv5Proxy: endpoint)]
                } else {
                    dataStore.proxyConfigurations = [ProxyConfiguration(httpCONNECTProxy: endpoint)]
                }
            } else {
                dataStore.proxyConfigurations = []
            }
        } else {
            dataStore = WKWebsiteDataStore.nonPersistent()
        }
        config.websiteDataStore = dataStore

        // 注入与独立 Chrome 浏览器 100% 共享的账号防关联指纹脚本
        if let stealth = payload["stealth_script"] as? String, !stealth.isEmpty {
            let script = WKUserScript(source: stealth, injectionTime: .atDocumentStart, forMainFrameOnly: false)
            config.userContentController.addUserScript(script)
        }

        // 在隔离世界 WKContentWorld.defaultClient 注入零请求被动额度读取器：
        // muse.ai 页面脚本完全不可见、绝不发任何额外网络请求；仅锁定 Settings/Usage 弹窗区块，严防聊天正文误污染
        let quotaProxy = PassiveQuotaScriptProxy(owner: self, accountId: accountId)
        config.userContentController.add(quotaProxy, contentWorld: .defaultClient, name: "musePassiveQuota")
        let passiveQuotaJS = """
        (function(){
          if(window.__musePassiveQuotaInstalled) return;
          window.__musePassiveQuotaInstalled = true;
          var timer = null, lastSig = '';
          function pickUsageScope(){
            // 仅扫描打开的弹窗/对话框，绝不扫描 main 聊天正文，避免滑动聊天时触发全页同步布局重排与抽搐
            var dialogs = document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog');
            for(var i = dialogs.length - 1; i >= 0; i--){
              var t = dialogs[i] && dialogs[i].innerText ? dialogs[i].innerText : '';
              if(/Usage|使用额度|用量|周限额|每[周週]上限|每星期上限/i.test(t) && /Settings|设置|設定|General|通用|一般|Language|语言|語言|Meta/i.test(t)){
                return t;
              }
            }
            return '';
          }
          function scan(){
            try {
              var full = pickUsageScope();
              if(!full) return;
              // 截取 Usage/用量 到 Language/Appearance 之间的纯净区块，绝不碰对话正文
              var startIdx = full.search(/(?:^|\\n)\\s*(?:Usage|使用额度|用量)\\s*(?:\\n|$)/i);
              var seg = startIdx >= 0 ? full.slice(startIdx, startIdx + 1200) : full.slice(0, 1400);
              var endIdx = seg.search(/(?:^|\\n)\\s*(?:Language|语言|語言|Appearance|外观|外觀)\\s*(?:\\n|$)/i);
              if(endIdx > 40) seg = seg.slice(0, endIdx);

              var mPct = seg.match(/(?:免费版|免費版|Free|Plus|Pro|Max|Team)[\\s\\S]{0,140}?(?:已使?用\\s*(\\d{1,3}(?:\\.\\d+)?)\\s*%|(\\d{1,3}(?:\\.\\d+)?)\\s*%\\s*used)/i)
                || seg.match(/(?:周限额|每[周週]上限|每星期上限|Weekly)[\\s\\S]{0,100}?(?:已使?用\\s*(\\d{1,3}(?:\\.\\d+)?)\\s*%|(\\d{1,3}(?:\\.\\d+)?)\\s*%\\s*used)/i);
              if(!mPct) return;
              var weeklyPct = parseFloat(mPct[1] || mPct[2]);
              if(!(isFinite(weeklyPct) && weeklyPct >= 0 && weeklyPct <= 100)) return;
              var payload = { weekly_used_pct: Math.round(weeklyPct * 10) / 10 };

              var mPlan = seg.match(/(免费版|免費版|Free|Plus|Pro|Max|Team)/i);
              if(mPlan) payload.plan = mPlan[1].trim();

              var mReset = seg.match(/(?:周限额重置时间|每[周週]上限将于|每星期上限會於)[：:\\s]*([^\\n]{2,32})/)
                || seg.match(/Resets?\\s+(?:on\\s+)?([A-Za-z0-9 ,]{3,28})/i);
              if(mReset) payload.weekly_reset = mReset[1].replace(/重置|重設/g, '').trim();

              var mExtra = seg.match(/(?:额外的使用额度|额外令牌|額外的符元|Additional\\s+tokens|Extra\\s+(?:usage|tokens))[\\s\\S]{0,160}?(?:已使?用\\s*(\\d{1,3}(?:\\.\\d+)?)\\s*%|(\\d{1,3}(?:\\.\\d+)?)\\s*%\\s*used)(?:[\\s（(]*(?:剩余|剩餘|remaining|left)\\s*([^）)\\n]{1,28}))?/i);
              if(mExtra){
                var ep = parseFloat(mExtra[1] || mExtra[2]);
                if(isFinite(ep) && ep >= 0 && ep <= 100) payload.extra_used_pct = Math.round(ep * 10) / 10;
                if(mExtra[3]){
                  var cleanExtra = '余 ' + mExtra[3].replace(/个词元|词元|個詞元|詞元|tokens?/gi,'').trim();
                  payload.extra_left = cleanExtra;
                  payload.extra_remaining = cleanExtra;
                }
              }
              var sig = JSON.stringify(payload);
              if(sig === lastSig) return;
              lastSig = sig;
              if(window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.musePassiveQuota){
                window.webkit.messageHandlers.musePassiveQuota.postMessage(payload);
              }
            } catch(e){}
          }
          function sched(){ clearTimeout(timer); timer = setTimeout(scan, 1000); }
          var obs = new MutationObserver(sched);
          if(document.body) obs.observe(document.body, { childList: true, subtree: true });
          window.addEventListener('load', sched);
          sched();
        })();
        """
        config.userContentController.addUserScript(
            WKUserScript(source: passiveQuotaJS, injectionTime: .atDocumentEnd, forMainFrameOnly: true, in: .defaultClient)
        )

        let wv = WKWebView(frame: .zero, configuration: config)
        wv.translatesAutoresizingMaskIntoConstraints = false
        wv.allowsMagnification = false
        wv.navigationDelegate = self
        wv.uiDelegate = self
        if let ua = payload["user_agent"] as? String, !ua.isEmpty {
            wv.customUserAgent = ua
        }
        wv.isHidden = (activeAccountId != accountId)
        stageView.addSubview(wv)
        NSLayoutConstraint.activate([
            wv.leadingAnchor.constraint(equalTo: stageView.leadingAnchor),
            wv.trailingAnchor.constraint(equalTo: stageView.trailingAnchor),
            wv.topAnchor.constraint(equalTo: stageView.topAnchor),
            wv.bottomAnchor.constraint(equalTo: stageView.bottomAnchor),
        ])

        let display = (payload["email"] as? String).flatMap({ $0.isEmpty ? nil : $0 })
            ?? (payload["label"] as? String)
            ?? title
        let acceptLang = (payload["accept_language"] as? String) ?? ""
        let sess = MuseAccountWebSession(accountId: accountId, displayTitle: display, webView: wv, dataStore: dataStore)
        sess.acceptLanguage = acceptLang
        let pSig = (payload["proxy_signature"] as? String) ?? ""
        sess.proxySignature = "\(pSig)|\(proxyScheme)://\(proxyHost):\(proxyPort)"
        sess.sessionSignature = (payload["session_signature"] as? String) ?? ""
        sessions[accountId] = sess
        notifySidebarLiveSessions()

        let cookies = (payload["cookies"] as? [String: String]) ?? [:]
        let exps = (payload["cookies_exp"] as? [String: Any]) ?? [:]
        let siteStr = (payload["site_url"] as? String) ?? "https://muse.ai/"
        let targetURL = URL(string: siteStr) ?? URL(string: "https://muse.ai/")!

        let loadPage = { [weak self, weak wv] in
            guard let self = self, let wv = wv else { return }
            wv.load(self.makeMuseRequest(url: targetURL, acceptLanguage: acceptLang))
            if self.activeAccountId == accountId {
                self.onTitleChange?("Muse · \(display)")
                self.showWebView(wv)
                self.notifySidebarSessionMeta(payload)
            }
        }

        clearStaleGatewayCookie(in: dataStore) {
            if cookies.isEmpty {
                loadPage()
                return
            }
            let group = DispatchGroup()
            let cookieStore = dataStore.httpCookieStore
            for (name, value) in cookies {
                guard !name.isEmpty, !value.isEmpty, name != "hatch_gw" else { continue }
                let cookieDomain = name.hasPrefix("__Host-") ? "muse.ai" : ".muse.ai"
                var props: [HTTPCookiePropertyKey: Any] = [
                    .name: name,
                    .value: value,
                    .domain: cookieDomain,
                    .path: "/",
                    .secure: "TRUE",
                ]
                if let rawExp = exps[name] {
                    let ts: Double? = (rawExp as? Double) ?? (rawExp as? Int).map(Double.init)
                    if let ts = ts, ts > Date().timeIntervalSince1970 {
                        props[.expires] = Date(timeIntervalSince1970: ts)
                    }
                }
                if let ck = HTTPCookie(properties: props) {
                    group.enter()
                    cookieStore.setCookie(ck) { group.leave() }
                }
            }
            group.notify(queue: .main) {
                loadPage()
            }
        }
    }

    private func sendHeartbeat(accountId: String) {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(base)/admin/accounts/\(encoded)/webview-heartbeat") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        if !key.isEmpty { req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
        apiSession(for: req.url).dataTask(with: req) { _, _, _ in }.resume()
    }

    private func notifyBackendCloseSession(accountId: String) {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(base)/admin/accounts/\(encoded)/webview-session") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "DELETE"
        if !key.isEmpty { req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
        apiSession(for: req.url).dataTask(with: req) { _, _, _ in }.resume()
    }

    // MARK: - 定时 Cookie 同步 & 活跃账号互斥心跳

    private func startTimers() {
        cookieSyncTimer = Timer.scheduledTimer(withTimeInterval: 8.0, repeats: true) { [weak self] _ in
            guard let self = self,
                  let aid = self.activeAccountId,
                  let sess = self.sessions[aid],
                  !self.containerView.isHidden else { return }
            self.syncCookiesBack(for: sess)
        }
        heartbeatTimer = Timer.scheduledTimer(withTimeInterval: 30.0, repeats: true) { [weak self] _ in
            guard let self = self, !self.containerView.isHidden else { return }
            for aid in self.sessions.keys {
                self.sendHeartbeat(accountId: aid)
            }
        }
    }

    private func syncCookiesBack(for sess: MuseAccountWebSession) {
        sess.dataStore.httpCookieStore.getAllCookies { [weak self, weak sess] allCookies in
            guard let self = self, let sess = sess else { return }
            // 防竞态保护：若期间账号已被退出/重置/关闭，立刻丢弃旧回调，防止已退账号 Cookie 复活
            guard self.sessions[sess.accountId] === sess else { return }
            var ckMap: [String: String] = [:]
            var expMap: [String: Int] = [:]
            for c in allCookies {
                let dom = c.domain.lowercased()
                guard dom == "muse.ai" || dom.hasSuffix(".muse.ai") else { continue }
                if !c.name.isEmpty && !c.value.isEmpty {
                    ckMap[c.name] = c.value
                    if let exp = c.expiresDate {
                        let ts = Int(exp.timeIntervalSince1970)
                        if ts > 0 { expMap[c.name] = ts }
                    }
                }
            }
            guard let hatchSess = ckMap["hatch_sess"], !hatchSess.isEmpty else { return }
            let sig = "\(hatchSess)|\(ckMap["hatch_vml"] ?? "")|\(expMap["hatch_vml"] ?? 0)|\(ckMap.count)"
            if sig == sess.lastCookieSignature { return }

            let base = AppConfig.activeBaseURL()
            let key = AppConfig.activeAPIKey()
            guard let encoded = sess.accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
                  let url = URL(string: "\(base)/admin/accounts/\(encoded)/webview-cookies") else { return }
            var req = URLRequest(url: url)
            req.httpMethod = "POST"
            req.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if !key.isEmpty { req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
            req.httpBody = try? JSONSerialization.data(withJSONObject: [
                "cookies": ckMap,
                "expires": expMap,
            ])
            let digest = SHA256.hash(data: Data(hatchSess.utf8))
            let newSessSig = digest.prefix(8).map { String(format: "%02x", $0) }.joined()
            self.apiSession(for: req.url).dataTask(with: req) { [weak self, weak sess] data, resp, _ in
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                guard code >= 200 && code < 300 else { return }
                DispatchQueue.main.async {
                    guard let self = self, let sess = sess, self.sessions[sess.accountId] === sess else { return }
                    sess.lastCookieSignature = sig
                    sess.sessionSignature = newSessSig
                    if let data = data,
                       let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       (json["updated"] as? Bool) == true {
                        self.refreshSidebarList()
                        DispatchQueue.main.asyncAfter(deadline: .now() + 2.2) { [weak self] in
                            self?.refreshSidebarList()
                        }
                    }
                }
            }.resume()
        }
    }

    func handlePassiveQuotaReport(accountId: String, payload: [String: Any]) {
        guard let sess = sessions[accountId] else { return }
        guard let data = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys]),
              let sig = String(data: data, encoding: .utf8) else { return }
        if sig == sess.lastPassiveQuotaSig { return }

        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let encoded = accountId.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed),
              let url = URL(string: "\(base)/admin/accounts/\(encoded)/quota-passive") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !key.isEmpty { req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization") }
        req.httpBody = data
        apiSession(for: url).dataTask(with: req) { [weak self, weak sess] respData, resp, _ in
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            guard code >= 200 && code < 300 else { return }
            DispatchQueue.main.async {
                guard let self = self, let sess = sess, self.sessions[accountId] === sess else { return }
                sess.lastPassiveQuotaSig = sig
                if let respData = respData,
                   let json = try? JSONSerialization.jsonObject(with: respData) as? [String: Any],
                   (json["updated"] as? Bool) == true {
                    self.refreshSidebarList()
                }
            }
        }.resume()
    }

    private func session(for webView: WKWebView) -> MuseAccountWebSession? {
        return sessions.values.first { $0.webView === webView }
    }

    // MARK: - WKNavigationDelegate

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView === sidebarWebView {
            onSidebarReady?()
            notifySidebarLiveSessions()
            return
        }
        if let sess = session(for: webView) {
            syncCookiesBack(for: sess)
            webView.evaluateJavaScript("(document.body && document.body.innerText || '').trim().slice(0, 120)") { [weak self, weak sess] val, _ in
                guard let self = self, let sess = sess, let txt = val as? String else { return }
                if txt.hasPrefix("AsyncSocketException") && sess.autoRetryCount < 2 {
                    sess.autoRetryCount += 1
                    self.clearStaleGatewayCookie(in: sess.dataStore) { [weak self, weak sess] in
                        DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self, weak sess] in
                            guard let self = self, let sess = sess, self.sessions[sess.accountId] === sess else { return }
                            sess.webView.load(self.makeMuseRequest(url: URL(string: "https://muse.ai/")!, acceptLanguage: sess.acceptLanguage))
                        }
                    }
                } else if !txt.isEmpty && !txt.hasPrefix("AsyncSocketException") {
                    sess.autoRetryCount = 0
                }
            }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        guard webView !== sidebarWebView, let sess = session(for: webView) else { return }
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        if sess.autoRetryCount < 2 {
            sess.autoRetryCount += 1
            clearStaleGatewayCookie(in: sess.dataStore) { [weak self, weak sess] in
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.9) { [weak self, weak sess] in
                    guard let self = self, let sess = sess, self.sessions[sess.accountId] === sess else { return }
                    sess.webView.load(self.makeMuseRequest(url: URL(string: "https://muse.ai/")!, acceptLanguage: sess.acceptLanguage))
                }
            }
            return
        }
        if activeAccountId == sess.accountId {
            showPlaceholder(
                title: "页面加载失败（\(sess.displayTitle)）",
                subtitle: "\(error.localizedDescription) · 请检查该账号代理节点连通性，或点击左侧顶部刷新按钮重试",
                spinning: false
            )
        }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        guard webView !== sidebarWebView, let sess = session(for: webView) else { return }
        let nsErr = error as NSError
        if nsErr.code == NSURLErrorCancelled { return }
        if sess.autoRetryCount < 1 {
            sess.autoRetryCount += 1
            clearStaleGatewayCookie(in: sess.dataStore) { [weak self, weak sess] in
                DispatchQueue.main.asyncAfter(deadline: .now() + 0.8) { [weak self, weak sess] in
                    guard let self = self, let sess = sess, self.sessions[sess.accountId] === sess else { return }
                    sess.webView.load(self.makeMuseRequest(url: URL(string: "https://muse.ai/")!, acceptLanguage: sess.acceptLanguage))
                }
            }
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if webView === sidebarWebView {
            loadSidebar()
            return
        }
        guard let sess = session(for: webView) else { return }
        clearStaleGatewayCookie(in: sess.dataStore) { [weak self, weak sess] in
            guard let self = self, let sess = sess, self.sessions[sess.accountId] === sess else { return }
            sess.webView.load(self.makeMuseRequest(url: URL(string: "https://muse.ai/")!, acceptLanguage: sess.acceptLanguage))
        }
    }

    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        if webView === sidebarWebView {
            if let url = navigationAction.request.url {
                let activeHost = URL(string: AppConfig.activeBaseURL())?.host?.lowercased()
                if let h = url.host?.lowercased(), let ah = activeHost, h != ah {
                    NSWorkspace.shared.open(url)
                    decisionHandler(.cancel)
                    return
                }
            }
            decisionHandler(.allow)
            return
        }
        decisionHandler(.allow)
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    private func safeDownloadDestination(suggestedFilename: String) -> URL {
        let downloads = FileManager.default.urls(for: .downloadsDirectory, in: .userDomainMask).first
            ?? URL(fileURLWithPath: NSHomeDirectory() + "/Downloads")
        var safeName = URL(fileURLWithPath: suggestedFilename).lastPathComponent
        safeName = safeName.replacingOccurrences(of: "/", with: "_").replacingOccurrences(of: ":", with: "_")
        if safeName.isEmpty || safeName == "." || safeName == ".." {
            safeName = "muse-download-\(Int(Date().timeIntervalSince1970))"
        }
        var dest = downloads.appendingPathComponent(safeName)
        if FileManager.default.fileExists(atPath: dest.path) {
            let ext = dest.pathExtension
            let stem = dest.deletingPathExtension().lastPathComponent
            for idx in 1...999 {
                let candidateName = ext.isEmpty ? "\(stem) (\(idx))" : "\(stem) (\(idx)).\(ext)"
                let cand = downloads.appendingPathComponent(candidateName)
                if !FileManager.default.fileExists(atPath: cand.path) {
                    dest = cand
                    break
                }
            }
        }
        return dest
    }

    func download(_ download: WKDownload,
                  decideDestinationUsing response: URLResponse,
                  suggestedFilename: String,
                  completionHandler: @escaping (URL?) -> Void) {
        let dest = safeDownloadDestination(suggestedFilename: suggestedFilename)
        activeDownloads[ObjectIdentifier(download)] = dest
        completionHandler(dest)
    }

    func downloadDidFinish(_ download: WKDownload) {
        if let dest = activeDownloads.removeValue(forKey: ObjectIdentifier(download)) {
            NSWorkspace.shared.activateFileViewerSelecting([dest])
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        activeDownloads.removeValue(forKey: ObjectIdentifier(download))
    }

    // MARK: - WKUIDelegate（同隔离沙盒 OAuth 登录弹窗 + 文件上传）

    func webView(_ webView: WKWebView,
                 createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if webView === sidebarWebView {
            if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
            return nil
        }
        let popupRect = NSRect(x: 0, y: 0, width: 520, height: 680)
        let popupWin = NSWindow(
            contentRect: popupRect,
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        popupWin.title = "登录授权"
        popupWin.isReleasedWhenClosed = false
        popupWin.center()
        let popupWV = WKWebView(frame: popupRect, configuration: configuration)
        popupWV.autoresizingMask = [.width, .height]
        popupWV.uiDelegate = self
        popupWV.navigationDelegate = self
        popupWin.contentView = popupWV
        popupWin.makeKeyAndOrderFront(nil)
        if let sess = session(for: webView) {
            sess.popupWindows.append(popupWin)
            let winKey = ObjectIdentifier(popupWin)
            let obs = NotificationCenter.default.addObserver(forName: NSWindow.willCloseNotification, object: popupWin, queue: .main) { [weak self, weak sess, weak popupWin] _ in
                if let sess = sess {
                    if let token = sess.popupObservers.removeValue(forKey: winKey) {
                        NotificationCenter.default.removeObserver(token)
                    }
                    if let win = popupWin {
                        sess.popupWindows.removeAll { $0 === win }
                    }
                    if let self = self, self.sessions[sess.accountId] === sess {
                        self.syncCookiesBack(for: sess)
                    }
                }
            }
            sess.popupObservers[winKey] = obs
        }
        return popupWV
    }

    func webViewDidClose(_ webView: WKWebView) {
        if let win = webView.window, win !== hostWindow {
            win.close()
            for sess in sessions.values {
                sess.popupWindows.removeAll { $0 === win }
            }
            if let aid = activeAccountId, let sess = sessions[aid] {
                syncCookiesBack(for: sess)
            }
        }
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "Muse"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.runModal()
        completionHandler()
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = "确认"
        alert.informativeText = message
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        completionHandler(alert.runModal() == .alertFirstButtonReturn)
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        let input = NSTextField(frame: NSRect(x: 0, y: 0, width: 320, height: 24))
        input.stringValue = defaultText ?? ""
        alert.accessoryView = input
        alert.addButton(withTitle: "确定")
        alert.addButton(withTitle: "取消")
        alert.window.initialFirstResponder = input
        if alert.runModal() == .alertFirstButtonReturn {
            completionHandler(input.stringValue)
        } else {
            completionHandler(nil)
        }
    }

    func webView(_ webView: WKWebView,
                 runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        if let win = webView.window ?? hostWindow {
            panel.beginSheetModal(for: win) { resp in
                completionHandler(resp == .OK ? panel.urls : nil)
            }
        } else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
        }
    }
}
