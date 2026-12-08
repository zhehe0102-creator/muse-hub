import AppKit
import CoreImage
import Foundation
import WebKit

final class AppConfig {
    static let modeKey = "MuseHubConnectionMode" // "local" | "remote"
    static let remoteURLKey = "MuseHubRemoteURL"
    static let remoteKeyKey = "MuseHubRemoteAPIKey"

    static var projectRoot: String {
        if let root = Bundle.main.object(forInfoDictionaryKey: "MuseHubRoot") as? String,
           FileManager.default.fileExists(atPath: root + "/app.py") {
            return root
        }
        let bundleParent = URL(fileURLWithPath: Bundle.main.bundlePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent().path
        if FileManager.default.fileExists(atPath: bundleParent + "/app.py") {
            return bundleParent
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("muse-hub").path
    }

    static var connectionMode: String {
        get { UserDefaults.standard.string(forKey: modeKey) ?? "local" }
        set { UserDefaults.standard.set(newValue, forKey: modeKey) }
    }

    static var remoteURL: String {
        get { (UserDefaults.standard.string(forKey: remoteURLKey) ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
        set { UserDefaults.standard.set(newValue, forKey: remoteURLKey) }
    }

    static var remoteAPIKey: String {
        get { (UserDefaults.standard.string(forKey: remoteKeyKey) ?? "").trimmingCharacters(in: .whitespacesAndNewlines) }
        set { UserDefaults.standard.set(newValue, forKey: remoteKeyKey) }
    }

    static func readDotEnv() -> [String: String] {
        let envPath = projectRoot + "/.env"
        guard let content = try? String(contentsOfFile: envPath, encoding: .utf8) else { return [:] }
        var map: [String: String] = [:]
        for line in content.components(separatedBy: .newlines) {
            let s = line.trimmingCharacters(in: .whitespaces)
            if s.isEmpty || s.hasPrefix("#") || !s.contains("=") { continue }
            let parts = s.split(separator: "=", maxSplits: 1)
            if parts.count == 2 {
                let k = String(parts[0]).trimmingCharacters(in: .whitespaces)
                var v = String(parts[1]).trimmingCharacters(in: .whitespaces)
                // 去除非引号包裹时的行尾注释（如 18620 # port）
                if !v.hasPrefix("'") && !v.hasPrefix("\""), let hashIdx = v.firstIndex(of: "#") {
                    v = String(v[..<hashIdx]).trimmingCharacters(in: .whitespaces)
                }
                v = v.trimmingCharacters(in: CharacterSet(charactersIn: "'\""))
                map[k] = v
            }
        }
        return map
    }

    static func localBaseURL() -> String {
        let env = readDotEnv()
        let rawPort = (env["MUSE2API_PORT"] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let portNum = Int(rawPort).flatMap { (1...65535).contains($0) ? $0 : nil } ?? 18620
        return "http://127.0.0.1:\(portNum)"
    }

    static func localAPIKey() -> String {
        return readDotEnv()["MUSE2API_KEY"] ?? ""
    }

    static func activeBaseURL() -> String {
        if connectionMode == "remote", !remoteURL.isEmpty {
            return remoteURL.hasSuffix("/") ? String(remoteURL.dropLast()) : remoteURL
        }
        return localBaseURL()
    }

    static func activeAPIKey() -> String {
        if connectionMode == "remote" {
            return remoteAPIKey.isEmpty ? localAPIKey() : remoteAPIKey
        }
        return localAPIKey()
    }

    static func configuredCloudURL() -> String {
        let env = readDotEnv()
        let raw = (env["MUSE2API_CLOUD_URL"] ?? env["MUSE2API_PUBLIC_BASE"] ?? remoteURL).trimmingCharacters(in: .whitespacesAndNewlines)
        return raw.hasSuffix("/") ? String(raw.dropLast()) : raw
    }

    static func cloudNodeLabel() -> String {
        let u = configuredCloudURL()
        if let host = URL(string: u)?.host, !host.isEmpty {
            return "云端节点 (\(host))"
        }
        return "远程云端节点…"
    }
}

/// 弱引用桥接，避免 WKUserContentController 与 MuseHubDelegate 之间形成强引用环。
private final class WeakDesktopScriptProxy: NSObject, WKScriptMessageHandler {
    weak var target: WKScriptMessageHandler?
    init(target: WKScriptMessageHandler) { self.target = target }
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        target?.userContentController(userContentController, didReceive: message)
    }
}

final class MuseHubDelegate: NSObject, NSApplicationDelegate, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate, WKScriptMessageHandler, NSMenuDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var workspaceController: MuseWorkspaceController!
    private var activeAppMode: String = "workspace" // "workspace"（截图同款独立多号工作台）| "admin"（原完整管理台）
    private var hasLoadedAdminView: Bool = false
    private var splashView: NSView?
    private var splashLabel: NSTextField?
    private var statusItem: NSStatusItem!
    private var statusMenu: NSMenu!
    private var activeDownloads: [ObjectIdentifier: URL] = [:]
    private var cachedOpenBrowsers: [(id: String, title: String)] = []
    private var isFetchingBrowsers = false
    private var lastAutoRecoverAt: Date = .distantPast
    private var activityToken: NSObjectProtocol?
    private lazy var directSession: URLSession = {
        let cfg = URLSessionConfiguration.ephemeral
        cfg.connectionProxyDictionary = [:]
        cfg.timeoutIntervalForRequest = 4.0
        return URLSession(configuration: cfg)
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        // 禁用 macOS App Nap，防止桌面端切到后台时 WKWebView 网络进程被挂起导致本地长连接断开
        activityToken = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical],
            reason: "Keep Muse Hub local WebView networking responsive"
        )
        if let appIcon = Bundle.main.image(forResource: NSImage.Name("AppIcon")) {
            NSApp.applicationIconImage = appIcon
        }
        buildMainMenu()
        buildStatusItem()
        buildWindow()
        loadInitialPage()
        refreshOpenBrowsersAsync()
    }

    func applicationDockMenu(_ sender: NSApplication) -> NSMenu? {
        let m = NSMenu()
        m.addItem(withTitle: "⚡ 一键打开最佳可用号", action: #selector(openBestBrowserFromMenu), keyEquivalent: "")
        m.addItem(withTitle: "📋 从剪贴板一键入库账号", action: #selector(importFromClipboard), keyEquivalent: "")
        m.addItem(withTitle: "🔄 立即云端双向同步", action: #selector(syncCloudFromMenu), keyEquivalent: "")
        m.addItem(.separator())
        let localItem = NSMenuItem(title: "切换到本机服务", action: #selector(switchToLocalMode), keyEquivalent: "")
        localItem.state = (AppConfig.connectionMode != "remote") ? .on : .off
        m.addItem(localItem)
        let cloudURL = AppConfig.configuredCloudURL()
        let cloudItem = NSMenuItem(title: "切换到\(AppConfig.cloudNodeLabel())", action: #selector(switchToOriginCloudMode), keyEquivalent: "")
        cloudItem.state = (AppConfig.connectionMode == "remote" && !cloudURL.isEmpty && AppConfig.activeBaseURL() == cloudURL) ? .on : .off
        m.addItem(cloudItem)
        m.items.forEach { if $0.action != nil { $0.target = self } }
        return m
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showMainWindow()
        return true
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        window.orderOut(nil)
        return false
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        if let token = activityToken {
            ProcessInfo.processInfo.endActivity(token)
            activityToken = nil
        }
        guard let ws = workspaceController else { return .terminateNow }
        var replied = false
        let finish = {
            DispatchQueue.main.async {
                if !replied {
                    replied = true
                    NSApp.reply(toApplicationShouldTerminate: true)
                }
            }
        }
        ws.closeAllSessions(completion: finish)
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.2, execute: finish)
        return .terminateLater
    }

    private func runProjectScript(_ arguments: [String]) {
        let root = AppConfig.projectRoot
        let scriptPath = root + "/start.sh"
        guard FileManager.default.fileExists(atPath: scriptPath) else { return }
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/bin/bash")
        proc.arguments = arguments
        proc.currentDirectoryURL = URL(fileURLWithPath: root)
        do {
            try proc.run()
            proc.waitUntilExit()
        } catch {
            // 忽略启动失败，避免未启动 Process 调用 waitUntilExit 触发 NSInvalidArgumentException 崩溃
        }
    }

    private func buildMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "关于 Muse Hub", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "极速登记新账号", action: #selector(focusQuickAdd), keyEquivalent: "n")
        let clipItem = appMenu.addItem(withTitle: "从剪贴板一键入库账号", action: #selector(importFromClipboard), keyEquivalent: "V")
        clipItem.keyEquivalentModifierMask = [.command, .shift]
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "连接设置（本地 / 远程互通）…", action: #selector(openConnectionSettings), keyEquivalent: ",")
        let qrItem = appMenu.addItem(withTitle: "手机 / 多端扫码访问…", action: #selector(showQRCodeSheet), keyEquivalent: "Q")
        qrItem.keyEquivalentModifierMask = [.command, .shift]
        appMenu.addItem(withTitle: "刷新页面", action: #selector(reloadWebView), keyEquivalent: "r")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "重启本地后台服务", action: #selector(restartLocalService), keyEquivalent: "")
        appMenu.addItem(withTitle: "在默认浏览器中打开", action: #selector(openInBrowser), keyEquivalent: "o")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "隐藏主窗口", action: #selector(hideMainWindow), keyEquivalent: "w")
        appMenu.addItem(withTitle: "退出 Muse Hub（保留后台服务）", action: #selector(quitKeepDaemon), keyEquivalent: "q")
        appMenu.addItem(withTitle: "停止后台服务并退出", action: #selector(quitAndStopDaemon), keyEquivalent: "")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        // 标准编辑菜单，保证 WebView 内 Cmd+C / Cmd+V / Cmd+A 正常工作
        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "撤销", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "重做", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        // 显示与缩放菜单
        let viewMenuItem = NSMenuItem()
        let viewMenu = NSMenu(title: "显示")
        let wsItem = viewMenu.addItem(withTitle: "打开：Muse 多号实时工作台", action: #selector(enterWorkspaceMode), keyEquivalent: "M")
        wsItem.keyEquivalentModifierMask = [.command, .shift]
        let admItem = viewMenu.addItem(withTitle: "打开：完整管理后台", action: #selector(enterAdminMode), keyEquivalent: "A")
        admItem.keyEquivalentModifierMask = [.command, .shift]
        viewMenu.addItem(.separator())
        viewMenu.addItem(withTitle: "放大界面", action: #selector(zoomIn), keyEquivalent: "+")
        viewMenu.addItem(withTitle: "缩小界面", action: #selector(zoomOut), keyEquivalent: "-")
        viewMenu.addItem(withTitle: "恢复默认缩放", action: #selector(zoomReset), keyEquivalent: "0")
        viewMenu.addItem(.separator())
        let localItem = viewMenu.addItem(withTitle: "切换到本机服务", action: #selector(switchToLocalMode), keyEquivalent: "1")
        localItem.keyEquivalentModifierMask = [.option, .command]
        let cloudItem = viewMenu.addItem(withTitle: "切换到\(AppConfig.cloudNodeLabel())", action: #selector(switchToOriginCloudMode), keyEquivalent: "2")
        cloudItem.keyEquivalentModifierMask = [.option, .command]
        viewMenu.addItem(.separator())
        let fsItem = viewMenu.addItem(withTitle: "进入 / 退出全屏", action: #selector(NSWindow.toggleFullScreen(_:)), keyEquivalent: "f")
        fsItem.keyEquivalentModifierMask = [.control, .command]
        viewMenuItem.submenu = viewMenu
        mainMenu.addItem(viewMenuItem)

        NSApp.mainMenu = mainMenu
    }

    private func makeStatusBarIcon() -> NSImage {
        let size = NSSize(width: 18, height: 18)
        let img = NSImage(size: size, flipped: false) { rect in
            NSColor.labelColor.setStroke()
            NSColor.labelColor.setFill()
            // 极简 M 折线枢纽轮廓
            let p = NSBezierPath()
            p.lineWidth = 2.1
            p.lineCapStyle = .round
            p.lineJoinStyle = .round
            p.move(to: NSPoint(x: 3.0, y: 3.6))
            p.line(to: NSPoint(x: 3.0, y: 13.6))
            p.line(to: NSPoint(x: 9.0, y: 8.0))
            p.line(to: NSPoint(x: 15.0, y: 13.6))
            p.line(to: NSPoint(x: 15.0, y: 3.6))
            p.stroke()
            // 底部中心枢纽圆点
            let dot = NSBezierPath(ovalIn: NSRect(x: 7.4, y: 2.2, width: 3.2, height: 3.2))
            dot.fill()
            // 右上角迷你星芒
            let s = NSBezierPath()
            s.move(to: NSPoint(x: 15.6, y: 17.2))
            s.line(to: NSPoint(x: 16.2, y: 15.8))
            s.line(to: NSPoint(x: 17.6, y: 15.2))
            s.line(to: NSPoint(x: 16.2, y: 14.6))
            s.line(to: NSPoint(x: 15.6, y: 13.2))
            s.line(to: NSPoint(x: 15.0, y: 14.6))
            s.line(to: NSPoint(x: 13.6, y: 15.2))
            s.line(to: NSPoint(x: 15.0, y: 15.8))
            s.close()
            s.fill()
            return true
        }
        img.isTemplate = true
        return img
    }

    private func buildStatusItem() {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let btn = statusItem.button {
            btn.image = makeStatusBarIcon()
            btn.imagePosition = .imageLeading
            btn.title = ""
            btn.font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .semibold)
            btn.toolTip = "Muse Hub · 多账号管理与 API 网关"
        }
        statusMenu = NSMenu()
        statusMenu.delegate = self
        rebuildStatusMenu(openBrowsers: [])
        statusItem.menu = statusMenu
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        guard menu === statusMenu else { return }
        // 立即用缓存渲染菜单（零主线程阻塞），同时在后台异步拉取最新运行窗口列表
        rebuildStatusMenu(openBrowsers: cachedOpenBrowsers)
        refreshOpenBrowsersAsync()
    }

    private func adminSession(for url: URL) -> URLSession {
        let host = (url.host ?? "").lowercased()
        if host == "127.0.0.1" || host == "localhost" || host == "::1" {
            return directSession
        }
        return URLSession.shared
    }

    private func refreshOpenBrowsersAsync() {
        if isFetchingBrowsers { return }
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let reqURL = URL(string: "\(base)/admin/browsers") else {
            cachedOpenBrowsers = []
            return
        }
        isFetchingBrowsers = true
        var req = URLRequest(url: reqURL)
        req.timeoutInterval = 2.0
        if !key.isEmpty {
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        adminSession(for: reqURL).dataTask(with: req) { [weak self] data, _, _ in
            var list: [(id: String, title: String)] = []
            if let data = data,
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let browsers = json["browsers"] as? [String: [String: Any]] {
                for (aid, info) in browsers {
                    let lbl = (info["label"] as? String) ?? (info["email"] as? String) ?? aid
                    let fp = (info["fp_id"] as? String) ?? ""
                    let shortLbl = lbl.count > 24 ? String(lbl.prefix(24)) + "…" : lbl
                    let title = fp.isEmpty ? shortLbl : "\(shortLbl) (\(fp))"
                    list.append((id: aid, title: title))
                }
                list.sort { $0.title < $1.title }
            }
            DispatchQueue.main.async {
                guard let self = self else { return }
                self.isFetchingBrowsers = false
                self.cachedOpenBrowsers = list
                self.rebuildStatusMenu(openBrowsers: list)
            }
        }.resume()
    }

    private func rebuildStatusMenu(openBrowsers: [(id: String, title: String)]) {
        if let btn = statusItem.button {
            btn.title = openBrowsers.isEmpty ? "" : " \(openBrowsers.count)"
        }
        statusMenu.removeAllItems()
        let isRemote = (AppConfig.connectionMode == "remote" && !AppConfig.remoteURL.isEmpty)
        let modeBadge = NSMenuItem(
            title: isRemote ? "☁️ 当前节点：\(AppConfig.activeBaseURL())" : "🏠 当前节点：本机服务",
            action: nil, keyEquivalent: ""
        )
        modeBadge.isEnabled = false
        statusMenu.addItem(modeBadge)
        statusMenu.addItem(.separator())

        statusMenu.addItem(withTitle: "显示主窗口", action: #selector(showMainWindow), keyEquivalent: "")
        statusMenu.addItem(withTitle: "✨ Muse 多号实时工作台", action: #selector(enterWorkspaceMode), keyEquivalent: "")
        statusMenu.addItem(withTitle: "⚙️ 完整管理后台", action: #selector(enterAdminMode), keyEquivalent: "")
        statusMenu.addItem(withTitle: "⚡ 一键打开最佳可用号", action: #selector(openBestBrowserFromMenu), keyEquivalent: "")
        statusMenu.addItem(withTitle: "📋 从剪贴板一键入库账号", action: #selector(importFromClipboard), keyEquivalent: "")
        statusMenu.addItem(withTitle: "🔑 一键复制管理密钥", action: #selector(copyAPIKeyFromMenu), keyEquivalent: "")
        statusMenu.addItem(withTitle: "🔗 复制免密直达网页链接", action: #selector(copyDirectLinkFromMenu), keyEquivalent: "")
        statusMenu.addItem(withTitle: "🔄 立即云端双向同步", action: #selector(syncCloudFromMenu), keyEquivalent: "")
        statusMenu.addItem(.separator())

        if !openBrowsers.isEmpty {
            let header = NSMenuItem(title: "🟢 运行中的独立浏览器 (\(openBrowsers.count))", action: nil, keyEquivalent: "")
            header.isEnabled = false
            statusMenu.addItem(header)
            for b in openBrowsers {
                let item = NSMenuItem(title: "   ↳ \(b.title)", action: #selector(focusBrowserFromMenu(_:)), keyEquivalent: "")
                item.representedObject = b.id
                item.target = self
                statusMenu.addItem(item)
            }
            statusMenu.addItem(withTitle: "⏹ 关闭全部独立窗口", action: #selector(closeAllBrowsersFromMenu), keyEquivalent: "")
            statusMenu.addItem(.separator())
        }

        let localItem = NSMenuItem(title: "切换：本机 Mac 服务", action: #selector(switchToLocalMode), keyEquivalent: "")
        localItem.state = !isRemote ? .on : .off
        statusMenu.addItem(localItem)
        let cloudURL = AppConfig.configuredCloudURL()
        let cloudItem = NSMenuItem(title: "切换：\(AppConfig.cloudNodeLabel())", action: #selector(switchToOriginCloudMode), keyEquivalent: "")
        cloudItem.state = (isRemote && !cloudURL.isEmpty && AppConfig.activeBaseURL() == cloudURL) ? .on : .off
        statusMenu.addItem(cloudItem)
        statusMenu.addItem(withTitle: "自定义远程连接设置…", action: #selector(openConnectionSettings), keyEquivalent: "")
        statusMenu.addItem(withTitle: "手机 / 多端扫码访问…", action: #selector(showQRCodeSheet), keyEquivalent: "")
        statusMenu.addItem(.separator())
        statusMenu.addItem(withTitle: "在浏览器中打开网页版", action: #selector(openInBrowser), keyEquivalent: "")
        statusMenu.addItem(withTitle: "重启本地后台服务", action: #selector(restartLocalService), keyEquivalent: "")
        statusMenu.addItem(.separator())
        statusMenu.addItem(withTitle: "退出（保留后台服务）", action: #selector(quitKeepDaemon), keyEquivalent: "")
        statusMenu.addItem(withTitle: "停止后台服务并退出", action: #selector(quitAndStopDaemon), keyEquivalent: "")
        statusMenu.items.forEach { if $0.action != nil { $0.target = self } }
    }

    private func buildWindow() {
        let rect = NSRect(x: 0, y: 0, width: 1320, height: 860)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Muse Hub · 多账号管理与 API 网关"
        window.minSize = NSSize(width: 960, height: 640)
        window.collectionBehavior = [.fullScreenPrimary]
        window.center()
        window.setFrameAutosaveName("MuseHubMainWindow")
        window.delegate = self

        let rootView = NSView(frame: rect)
        rootView.autoresizingMask = [.width, .height]

        let config = WKWebViewConfiguration()
        config.preferences.setValue(true, forKey: "developerExtrasEnabled")
        config.userContentController.add(WeakDesktopScriptProxy(target: self), name: "museDesktop")
        webView = WKWebView(frame: rect, configuration: config)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsMagnification = false
        webView.allowsBackForwardNavigationGestures = false
        webView.autoresizingMask = [.width, .height]
        webView.setValue(false, forKey: "drawsBackground")
        webView.isHidden = (activeAppMode != "admin")
        rootView.addSubview(webView)

        // 独立「Muse 多号实时工作台」模块（1:1 截图布局 + 右侧真实隔离多号 WKWebView 池）
        workspaceController = MuseWorkspaceController(frame: rect, scriptHandler: WeakDesktopScriptProxy(target: self))
        workspaceController.hostWindow = window
        workspaceController.containerView.isHidden = (activeAppMode != "workspace")
        workspaceController.onTitleChange = { [weak self] newTitle in
            DispatchQueue.main.async {
                if self?.activeAppMode == "workspace" {
                    self?.window.title = newTitle
                }
            }
        }
        workspaceController.onRequestAdmin = { [weak self] in
            DispatchQueue.main.async {
                self?.enterAdminMode()
            }
        }
        workspaceController.onSidebarReady = { [weak self] in
            DispatchQueue.main.async {
                self?.hideSplash()
            }
        }
        rootView.addSubview(workspaceController.containerView)

        // 优雅原生启动加载层（避免首屏冷启动白屏闪烁）
        let splash = NSVisualEffectView(frame: rect)
        splash.autoresizingMask = [.width, .height]
        splash.material = .windowBackground
        splash.blendingMode = .withinWindow
        splash.state = .active

        let stack = NSStackView()
        stack.orientation = .vertical
        stack.alignment = .centerX
        stack.spacing = 14
        stack.translatesAutoresizingMaskIntoConstraints = false

        let iv = NSImageView()
        iv.image = Bundle.main.image(forResource: NSImage.Name("AppIcon")) ?? NSApp.applicationIconImage
        iv.imageScaling = .scaleProportionallyUpOrDown
        iv.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
            iv.widthAnchor.constraint(equalToConstant: 96),
            iv.heightAnchor.constraint(equalToConstant: 96),
        ])

        let titleLbl = NSTextField(labelWithString: "Muse Hub")
        titleLbl.font = NSFont.systemFont(ofSize: 22, weight: .bold)

        let subLbl = NSTextField(labelWithString: "正在连接后台服务，请稍候…")
        subLbl.font = NSFont.systemFont(ofSize: 13)
        subLbl.textColor = .secondaryLabelColor

        let spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .small
        spinner.startAnimation(nil)

        stack.addArrangedSubview(iv)
        stack.addArrangedSubview(titleLbl)
        stack.addArrangedSubview(subLbl)
        stack.addArrangedSubview(spinner)
        splash.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.centerXAnchor.constraint(equalTo: splash.centerXAnchor),
            stack.centerYAnchor.constraint(equalTo: splash.centerYAnchor),
        ])
        rootView.addSubview(splash)
        self.splashView = splash
        self.splashLabel = subLbl

        window.contentView = rootView
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private func hideSplash() {
        guard let splash = splashView, !splash.isHidden else { return }
        NSAnimationContext.runAnimationGroup({ ctx in
            ctx.duration = 0.25
            splash.animator().alphaValue = 0
        }, completionHandler: {
            splash.isHidden = true
            splash.alphaValue = 1
        })
    }

    private func showSplash(_ text: String) {
        splashLabel?.stringValue = text
        splashView?.alphaValue = 1
        splashView?.isHidden = false
    }

    private func injectAPIKeyScript(_ apiKey: String) {
        let ucc = webView.configuration.userContentController
        ucc.removeAllUserScripts()
        guard !apiKey.isEmpty else { return }
        if let jsonData = try? JSONSerialization.data(withJSONObject: [apiKey]),
           let jsonArr = String(data: jsonData, encoding: .utf8),
           jsonArr.count >= 4 {
            let escaped = String(jsonArr.dropFirst().dropLast())
            let js = "try { localStorage.setItem('muse_hub_key', \(escaped)); } catch(e) {}"
            ucc.addUserScript(WKUserScript(source: js, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        }
    }

    private func loadInitialPage() {
        if AppConfig.connectionMode == "remote", !AppConfig.remoteURL.isEmpty {
            window.title = "Muse Hub · 云端互通 (\(AppConfig.activeBaseURL()))"
            showSplash("正在连接远程节点 \(AppConfig.activeBaseURL()) …")
            loadTargetURL()
            return
        }
        window.title = "Muse Hub · 本地与多端互通"
        showSplash("正在启动并连接本地 Muse Hub 服务…")
        ensureLocalServiceRunning { [weak self] ok in
            DispatchQueue.main.async {
                guard let self = self else { return }
                if ok {
                    self.loadTargetURL()
                } else {
                    self.hideSplash()
                    self.showStartupFailureAlert()
                }
            }
        }
    }

    private func ensureAdminLoadedIfNeeded(forceReload: Bool = false) {
        if hasLoadedAdminView && !forceReload { return }
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        injectAPIKeyScript(key)
        if let url = URL(string: "\(base)/admin") {
            hasLoadedAdminView = true
            webView.load(URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData))
        }
    }

    private func loadTargetURL() {
        hasLoadedAdminView = false
        // 性能优化：启动处于工作台模式时仅加载轻量的工作台侧栏，管理台按需懒加载（冷启动提速 2~3x）
        workspaceController.loadSidebar()
        if activeAppMode == "admin" {
            ensureAdminLoadedIfNeeded(forceReload: true)
        }
        applyActiveAppMode(animated: false)
    }

    private func applyActiveAppMode(animated: Bool = true) {
        let isWs = (activeAppMode == "workspace")
        if !isWs {
            ensureAdminLoadedIfNeeded(forceReload: false)
        }
        let targetView: NSView = isWs ? workspaceController.containerView : webView
        let wasHidden = targetView.isHidden
        workspaceController.containerView.isHidden = !isWs
        webView.isHidden = isWs
        if animated && wasHidden {
            targetView.wantsLayer = true
            if let layer = targetView.layer {
                let anim = CABasicAnimation(keyPath: "opacity")
                anim.fromValue = 0.85
                anim.toValue = 1.0
                anim.duration = 0.16
                anim.timingFunction = CAMediaTimingFunction(name: .easeOut)
                layer.add(anim, forKey: "modeFade")
            }
        }
        if isWs {
            workspaceController.notifySidebarMode("muse")
            workspaceController.refreshSidebarList()
            if let t = workspaceController.activeDisplayTitle, !t.isEmpty {
                window.title = "Muse · \(t)"
            } else {
                window.title = "Muse · 多号实时工作台"
            }
        } else {
            window.title = (AppConfig.connectionMode == "remote" && !AppConfig.remoteURL.isEmpty)
                ? "Muse Hub · 云端互通 (\(AppConfig.activeBaseURL()))"
                : "Muse Hub · 多账号管理与 API 网关"
            webView.evaluateJavaScript("if(typeof reloadActiveViews==='function'){reloadActiveViews();}", completionHandler: nil)
        }
    }

    @objc private func enterWorkspaceMode() {
        showMainWindow()
        activeAppMode = "workspace"
        applyActiveAppMode()
    }

    @objc private func enterAdminMode() {
        showMainWindow()
        activeAppMode = "admin"
        applyActiveAppMode()
    }

    // MARK: - WKScriptMessageHandler（前端工作台 & 管理台与原生多号 WKWebView 池桥接）
    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "museDesktop",
              let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }
        switch action {
        case "enterWorkspace":
            enterWorkspaceMode()
        case "showAdmin":
            enterAdminMode()
        case "selectAccount":
            let aid = (body["account_id"] as? String) ?? ""
            let title = (body["title"] as? String) ?? aid
            let forceRefresh = (body["force_refresh"] as? Bool) ?? false
            if !aid.isEmpty {
                activeAppMode = "workspace"
                workspaceController.containerView.isHidden = false
                webView.isHidden = true
                workspaceController.selectAccount(accountId: aid, title: title, forceRefresh: forceRefresh)
            }
        case "reloadAccount":
            if let aid = body["account_id"] as? String, !aid.isEmpty {
                workspaceController.reloadAccount(accountId: aid)
            }
        case "logoutAccountSession":
            if let aid = (body["account_id"] as? String) ?? (body["accountId"] as? String), !aid.isEmpty {
                let title = (body["title"] as? String) ?? ""
                workspaceController.logoutAccountSession(accountId: aid, displayName: title)
            }
        case "resetAccountSession":
            if let aid = (body["account_id"] as? String) ?? (body["accountId"] as? String), !aid.isEmpty {
                workspaceController.resetAccountSession(accountId: aid)
            }
        case "closeAccountSession":
            if let aid = (body["account_id"] as? String) ?? (body["accountId"] as? String), !aid.isEmpty {
                workspaceController.closeAccountSession(accountId: aid, wipeDataStore: true)
            }
        case "updateTitle":
            if let t = body["title"] as? String, !t.isEmpty, activeAppMode == "workspace" {
                window.title = "Muse · \(t)"
            }
        default:
            break
        }
    }

    private func ensureLocalServiceRunning(completion: @escaping (Bool) -> Void) {
        guard let healthURL = URL(string: "\(AppConfig.localBaseURL())/healthz") else {
            completion(false)
            return
        }
        checkHealth(url: healthURL) { alive in
            if alive {
                completion(true)
                return
            }
            DispatchQueue.global(qos: .userInitiated).async {
                self.runProjectScript(["start.sh"])

                for _ in 0..<25 {
                    let sem = DispatchSemaphore(value: 0)
                    var ok = false
                    self.checkHealth(url: healthURL) { res in
                        ok = res
                        sem.signal()
                    }
                    _ = sem.wait(timeout: .now() + 2.5)
                    if ok {
                        completion(true)
                        return
                    }
                    Thread.sleep(forTimeInterval: 0.3)
                }
                completion(false)
            }
        }
    }

    private func checkHealth(url: URL, completion: @escaping (Bool) -> Void) {
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        let sess = (url.host == "127.0.0.1" || url.host == "localhost") ? directSession : URLSession.shared
        sess.dataTask(with: req) { _, resp, _ in
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            completion(code == 200)
        }.resume()
    }

    private func showStartupFailureAlert() {
        let alert = NSAlert()
        alert.messageText = "无法连接本地 Muse Hub 服务"
        alert.informativeText = "请确认项目目录存在且已安装环境：\n\(AppConfig.projectRoot)"
        alert.addButton(withTitle: "重试")
        alert.addButton(withTitle: "切换远程服务")
        if alert.runModal() == .alertFirstButtonReturn {
            loadInitialPage()
        } else {
            openConnectionSettings()
        }
    }

    @objc private func showMainWindow() {
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    @objc private func hideMainWindow() {
        window.orderOut(nil)
    }

    @objc private func focusQuickAdd() {
        enterAdminMode()
        webView.evaluateJavaScript("if(typeof goPage==='function'){goPage('accounts');} setTimeout(function(){var el=document.getElementById('quickAddInput');if(el){el.focus();el.scrollIntoView({behavior:'smooth',block:'center'});}},80);", completionHandler: nil)
    }

    @objc private func importFromClipboard() {
        guard let raw = NSPasteboard.general.string(forType: .string)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !raw.isEmpty else {
            let alert = NSAlert()
            alert.messageText = "剪贴板为空"
            alert.informativeText = "请先复制包含 Muse 邮箱、密码、2FA 或接码链接的文本，再点击一键入库。"
            alert.runModal()
            return
        }
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let url = URL(string: "\(base)/admin/accounts/cards/import") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !key.isEmpty {
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        req.httpBody = try? JSONSerialization.data(withJSONObject: ["content": raw, "skip_existing": true])

        adminSession(for: url).dataTask(with: req) { data, resp, err in
            DispatchQueue.main.async {
                let alert = NSAlert()
                if let err = err {
                    alert.messageText = "入库失败"
                    alert.informativeText = err.localizedDescription
                    alert.runModal()
                    return
                }
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
                let json = (data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
                if code >= 200 && code < 300 {
                    let added = json["count"] as? Int ?? 0
                    let skipped = json["skipped_count"] as? Int ?? 0
                    alert.messageText = "免登录建档完成"
                    alert.informativeText = "成功新增 \(added) 个账号\(skipped > 0 ? "（跳过重复 \(skipped) 个）" : "")，全程未触发登录。"
                    self.webView.evaluateJavaScript("if(typeof Accounts!=='undefined'){Accounts.load();}", completionHandler: nil)
                    self.workspaceController.refreshSidebarList()
                } else {
                    alert.messageText = "未识别出有效账号"
                    alert.informativeText = (json["detail"] as? String) ?? "HTTP \(code)"
                }
                alert.runModal()
            }
        }.resume()
    }

    private func postAdminAction(path: String, body: [String: Any] = [:], onSuccess: ((String) -> Void)? = nil) {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let url = URL(string: "\(base)\(path)") else { return }
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if !key.isEmpty {
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)
        adminSession(for: url).dataTask(with: req) { data, resp, _ in
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let json = (data.flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }) ?? [:]
            let msg = (json["message"] as? String) ?? (json["detail"] as? String) ?? ""
            DispatchQueue.main.async {
                if code >= 200 && code < 300 {
                    self.webView.evaluateJavaScript("if(typeof reloadActiveViews==='function'){reloadActiveViews();}", completionHandler: nil)
                    onSuccess?(msg)
                } else if !msg.isEmpty {
                    let alert = NSAlert()
                    alert.messageText = "操作提示"
                    alert.informativeText = msg
                    alert.runModal()
                }
            }
        }.resume()
    }

    @objc private func openBestBrowserFromMenu() {
        postAdminAction(path: "/admin/browsers/open-best")
    }

    @objc private func focusBrowserFromMenu(_ sender: NSMenuItem) {
        guard let aid = sender.representedObject as? String, !aid.isEmpty,
              let encoded = aid.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) else { return }
        postAdminAction(path: "/admin/accounts/\(encoded)/browser/open")
    }

    @objc private func closeAllBrowsersFromMenu() {
        postAdminAction(path: "/admin/browsers/close-all")
    }

    @objc private func syncCloudFromMenu() {
        postAdminAction(path: "/admin/sync/remote") { msg in
            if !msg.isEmpty {
                let alert = NSAlert()
                alert.messageText = "云端同步完成"
                alert.informativeText = msg
                alert.runModal()
            }
        }
    }

    @objc private func reloadWebView() {
        if AppConfig.connectionMode != "remote" {
            ensureLocalServiceRunning { [weak self] ok in
                DispatchQueue.main.async {
                    guard let self = self else { return }
                    if ok {
                        self.loadTargetURL()
                    } else {
                        self.showStartupFailureAlert()
                    }
                }
            }
            return
        }
        loadTargetURL()
    }

    @objc private func copyAPIKeyFromMenu() {
        let key = AppConfig.activeAPIKey()
        guard !key.isEmpty else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(key, forType: .string)
    }

    @objc private func copyDirectLinkFromMenu() {
        let base = AppConfig.configuredCloudURL().isEmpty ? AppConfig.activeBaseURL() : AppConfig.configuredCloudURL()
        let key = AppConfig.activeAPIKey()
        let encoded = key.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? key
        let url = key.isEmpty ? "\(base)/admin" : "\(base)/admin?key=\(encoded)"
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(url, forType: .string)
    }

    @objc private func zoomIn() {
        if activeAppMode == "workspace" {
            workspaceController.zoomActiveWebView(delta: 0.1)
        } else {
            webView.pageZoom = min(1.8, webView.pageZoom + 0.1)
        }
    }

    @objc private func zoomOut() {
        if activeAppMode == "workspace" {
            workspaceController.zoomActiveWebView(delta: -0.1)
        } else {
            webView.pageZoom = max(0.7, webView.pageZoom - 0.1)
        }
    }

    @objc private func zoomReset() {
        if activeAppMode == "workspace" {
            workspaceController.zoomActiveWebView(delta: nil)
        } else {
            webView.pageZoom = 1.0
        }
    }

    @objc private func switchToLocalMode() {
        AppConfig.connectionMode = "local"
        workspaceController.closeAllSessions()
        showMainWindow()
        loadInitialPage()
        refreshOpenBrowsersAsync()
    }

    @objc private func switchToOriginCloudMode() {
        let target = AppConfig.configuredCloudURL()
        guard !target.isEmpty else {
            openConnectionSettings()
            return
        }
        AppConfig.connectionMode = "remote"
        AppConfig.remoteURL = target
        if AppConfig.remoteAPIKey.isEmpty {
            AppConfig.remoteAPIKey = AppConfig.localAPIKey()
        }
        workspaceController.closeAllSessions()
        showMainWindow()
        loadInitialPage()
        refreshOpenBrowsersAsync()
    }

    @objc private func openInBrowser() {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        let str = key.isEmpty ? "\(base)/admin" : "\(base)/admin?key=\(key.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? key)"
        if let url = URL(string: str) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc private func restartLocalService() {
        DispatchQueue.global(qos: .userInitiated).async {
            self.runProjectScript(["start.sh", "restart"])
            DispatchQueue.main.async {
                self.loadInitialPage()
            }
        }
    }

    @objc private func openConnectionSettings() {
        let alert = NSAlert()
        alert.messageText = "连接模式设置（实现跨平台/跨地区互通）"
        alert.informativeText = "选择「本地服务」会连接本机数据库；选择「远程节点」可让本桌面软件与手机/其他电脑网页共用同一个云端或异地 Muse Hub。"

        let container = NSView(frame: NSRect(x: 0, y: 0, width: 420, height: 112))
        let modeSeg = NSSegmentedControl(labels: ["本地服务（本机）", "远程服务（云端/异地互通）"], trackingMode: .selectOne, target: nil, action: nil)
        modeSeg.frame = NSRect(x: 0, y: 82, width: 420, height: 26)
        modeSeg.selectedSegment = (AppConfig.connectionMode == "remote") ? 1 : 0

        let urlField = NSTextField(frame: NSRect(x: 0, y: 44, width: 420, height: 24))
        urlField.placeholderString = "远程地址，例如 https://muse.yourdomain.com 或 http://100.x.x.x:18620"
        urlField.stringValue = AppConfig.remoteURL

        let keyField = NSSecureTextField(frame: NSRect(x: 0, y: 10, width: 420, height: 24))
        keyField.placeholderString = "远程管理密钥 (MUSE2API_KEY)"
        keyField.stringValue = AppConfig.remoteAPIKey

        container.addSubview(modeSeg)
        container.addSubview(urlField)
        container.addSubview(keyField)
        alert.accessoryView = container
        alert.addButton(withTitle: "保存并连接")
        alert.addButton(withTitle: "取消")

        if alert.runModal() == .alertFirstButtonReturn {
            AppConfig.connectionMode = (modeSeg.selectedSegment == 1) ? "remote" : "local"
            AppConfig.remoteURL = urlField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            AppConfig.remoteAPIKey = keyField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
            workspaceController.closeAllSessions()
            loadInitialPage()
            refreshOpenBrowsersAsync()
        }
    }

    @objc private func showQRCodeSheet() {
        let base = AppConfig.activeBaseURL()
        let key = AppConfig.activeAPIKey()
        guard let reqURL = URL(string: "\(base)/admin/network-info") else { return }
        var req = URLRequest(url: reqURL)
        if !key.isEmpty {
            req.setValue("Bearer \(key)", forHTTPHeaderField: "Authorization")
        }
        adminSession(for: reqURL).dataTask(with: req) { data, _, _ in
            var targetURL = "\(base)/admin"
            var hint = "若需要在手机打开，请先在「设置 -> 多平台/多地区互通」开启多端访问或连接 Tailscale/公网地址。"
            if let data = data,
               let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let urls = json["urls"] as? [[String: Any]] {
                let preferred = urls.first(where: { ($0["kind"] as? String) == "public" })
                    ?? urls.first(where: { ($0["kind"] as? String) == "tailscale" })
                    ?? urls.first(where: { ($0["kind"] as? String) == "lan" })
                    ?? urls.first
                if let u = preferred?["url"] as? String {
                    targetURL = u
                }
                let listText = urls.compactMap { item -> String? in
                    guard let l = item["label"] as? String, let u = item["url"] as? String else { return nil }
                    return "• \(l): \(u)"
                }.joined(separator: "\n")
                if !listText.isEmpty {
                    hint = listText
                }
            }
            let directURL = key.isEmpty
                ? targetURL
                : "\(targetURL)?key=\(key.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? key)"

            DispatchQueue.main.async {
                let alert = NSAlert()
                alert.messageText = "任意终端扫码打开网页版"
                alert.informativeText = "手机/平板相机扫码即可免输密钥直达（与桌面软件实时共享同一账号库）：\n\n\(hint)"
                if let qr = self.makeQRCodeImage(directURL, size: 220) {
                    let iv = NSImageView(frame: NSRect(x: 0, y: 0, width: 220, height: 220))
                    iv.image = qr
                    alert.accessoryView = iv
                }
                alert.addButton(withTitle: "复制直达链接")
                alert.addButton(withTitle: "关闭")
                if alert.runModal() == .alertFirstButtonReturn {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(directURL, forType: .string)
                }
            }
        }.resume()
    }

    private func makeQRCodeImage(_ text: String, size: CGFloat) -> NSImage? {
        guard let data = text.data(using: .utf8),
              let filter = CIFilter(name: "CIQRCodeGenerator") else { return nil }
        filter.setValue(data, forKey: "inputMessage")
        filter.setValue("M", forKey: "inputCorrectionLevel")
        guard let output = filter.outputImage else { return nil }
        let scaleX = size / output.extent.size.width
        let scaleY = size / output.extent.size.height
        let transformed = output.transformed(by: CGAffineTransform(scaleX: scaleX, y: scaleY))
        let rep = NSCIImageRep(ciImage: transformed)
        let img = NSImage(size: rep.size)
        img.addRepresentation(rep)
        return img
    }

    @objc private func quitKeepDaemon() {
        NSApp.terminate(nil)
    }

    @objc private func quitAndStopDaemon() {
        workspaceController.closeAllSessions { [weak self] in
            DispatchQueue.global(qos: .userInitiated).async {
                self?.runProjectScript(["start.sh", "stop"])
                DispatchQueue.main.async {
                    NSApp.terminate(nil)
                }
            }
        }
    }

    // MARK: - WKNavigationDelegate & WKUIDelegate
    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        hideSplash()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        hideSplash()
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        let nsErr = error as NSError
        // 本地模式若后台服务意外退出导致无法连接，自动拉起本地服务并重载一次
        if AppConfig.connectionMode != "remote",
           nsErr.domain == NSURLErrorDomain,
           [NSURLErrorCannotConnectToHost, NSURLErrorTimedOut, NSURLErrorNetworkConnectionLost].contains(nsErr.code),
           Date().timeIntervalSince(lastAutoRecoverAt) > 10 {
            lastAutoRecoverAt = Date()
            showSplash("检测到本地服务未启动，正在自动拉起并重连…")
            ensureLocalServiceRunning { [weak self] ok in
                DispatchQueue.main.async {
                    guard let self = self else { return }
                    if ok {
                        self.loadTargetURL()
                    } else {
                        self.hideSplash()
                        self.showStartupFailureAlert()
                    }
                }
            }
            return
        }
        hideSplash()
    }

    func webView(_ webView: WKWebView,
                 decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        if navigationAction.shouldPerformDownload {
            decisionHandler(.download)
            return
        }
        guard let url = navigationAction.request.url else {
            decisionHandler(.allow)
            return
        }
        let activeHost = URL(string: AppConfig.activeBaseURL())?.host?.lowercased()
        let reqHost = url.host?.lowercased()
        let isMainFrame = navigationAction.targetFrame?.isMainFrame ?? true
        if isMainFrame, let reqHost = reqHost, let activeHost = activeHost, reqHost != activeHost {
            NSWorkspace.shared.open(url)
            decisionHandler(.cancel)
            return
        }
        if url.path.hasPrefix("/admin/export")
            || url.path.hasPrefix("/admin/extension")
            || url.path.hasPrefix("/admin/vault/export")
            || url.path.hasPrefix("/admin/media/download-zip") {
            decisionHandler(.download)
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

    func webView(_ webView: WKWebView,
                 createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction,
                 windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            NSWorkspace.shared.open(url)
        }
        return nil
    }

    func webView(_ webView: WKWebView,
                 runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = "Muse Hub"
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
        panel.beginSheetModal(for: webView.window ?? window) { resp in
            completionHandler(resp == .OK ? panel.urls : nil)
        }
    }
}

@main
struct MuseHubMain {
    static func main() {
        let app = NSApplication.shared
        app.setActivationPolicy(.regular)
        let delegate = MuseHubDelegate()
        app.delegate = delegate
        app.run()
    }
}
