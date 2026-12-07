import SwiftUI
import WebKit
import UIKit

/// Muse Hub · iPadOS 原生客户端（专配 11 英寸 iPad Pro / iPad Air 横屏 1194×834 与竖屏 834×1194）
/// 支持：全方向旋转、Split View / Stage Manager、防锁屏连拍守护、局域网/公网服务器切换、
/// 妙控键盘快捷键（⌘R 刷新 / ⌘, 切换服务器）、视频内联播放与原生分享保存成片。
@main
struct MuseHubIPadApp: App {
    @AppStorage("muse_server_url") private var serverURL: String = "http://192.168.1.100:8765/admin"
    @AppStorage("muse_keep_awake") private var keepAwake: Bool = true
    @State private var showServerSheet = false
    @State private var reloadTrigger = UUID()

    var body: some Scene {
        WindowGroup {
            MuseIPadRootView(
                serverURL: $serverURL,
                keepAwake: $keepAwake,
                showServerSheet: $showServerSheet,
                reloadTrigger: $reloadTrigger
            )
            .ignoresSafeArea(.container, edges: [])
            .onAppear {
                UIApplication.shared.isIdleTimerDisabled = keepAwake
                if !serverURL.hasPrefix("http") {
                    showServerSheet = true
                }
            }
            .onChange(of: keepAwake) { newValue in
                UIApplication.shared.isIdleTimerDisabled = newValue
            }
        }
        .commands {
            CommandGroup(replacing: .appSettings) {
                Button("服务器与终端设置…") {
                    showServerSheet = true
                }
                .keyboardShortcut(",", modifiers: .command)
            }
            CommandGroup(after: .toolbar) {
                Button("刷新当前画面") {
                    reloadTrigger = UUID()
                }
                .keyboardShortcut("r", modifiers: .command)
            }
        }
    }
}

struct MuseIPadRootView: View {
    @Binding var serverURL: String
    @Binding var keepAwake: Bool
    @Binding var showServerSheet: Bool
    @Binding var reloadTrigger: UUID
    @State private var isLoading = true
    @State private var loadError: String? = nil

    var body: some View {
        ZStack(alignment: .topTrailing) {
            Color(UIColor.systemBackground).ignoresSafeArea()

            MuseIPadWebView(
                urlString: serverURL,
                reloadTrigger: reloadTrigger,
                isLoading: $isLoading,
                loadError: $loadError
            )
            .ignoresSafeArea(.keyboard, edges: [])

            // 右上角极小隐形触发圆点（长按或轻点可切换后端地址/刷新/防锁屏，绝不遮挡画布顶栏）
            Menu {
                Button {
                    reloadTrigger = UUID()
                } label: {
                    Label("刷新画布", systemImage: "arrow.clockwise")
                }
                Button {
                    keepAwake.toggle()
                } label: {
                    Label(keepAwake ? "已开启防锁屏连拍" : "开启防锁屏连拍", systemImage: keepAwake ? "sun.max.fill" : "moon.zzz")
                }
                Divider()
                Button {
                    showServerSheet = true
                } label: {
                    Label("配置后端服务器地址", systemImage: "server.rack")
                }
            } label: {
                Image(systemName: "ellipsis.circle.fill")
                    .font(.system(size: 20))
                    .foregroundStyle(.secondary.opacity(0.65))
                    .padding(6)
                    .background(.ultraThinMaterial, in: Circle())
            }
            .padding(.top, 8)
            .padding(.trailing, 8)

            if let err = loadError {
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
                    HStack(spacing: 12) {
                        Button("重试连接") {
                            loadError = nil
                            reloadTrigger = UUID()
                        }
                        .buttonStyle(.borderedProminent)
                        Button("修改服务器地址") {
                            showServerSheet = true
                        }
                        .buttonStyle(.bordered)
                    }
                }
                .padding(28)
                .background(.regularMaterial, in: RoundedRectangle(cornerRadius: 20))
                .shadow(radius: 16)
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .sheet(isPresented: $showServerSheet) {
            ServerConfigSheet(
                serverURL: $serverURL,
                keepAwake: $keepAwake,
                onSave: {
                    loadError = nil
                    reloadTrigger = UUID()
                }
            )
            .presentationDetents([.medium])
        }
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
                Section("Muse Hub 后端地址（支持局域网 IP / Tailscale / Cloudflare 公网）") {
                    TextField("http://192.168.1.100:8765/admin", text: $draftURL)
                        .keyboardType(.URL)
                        .textInputAutocapitalization(.never)
                        .autocorrectionDisabled()
                    Text("提示：可在 Mac / Windows 端「互通/设置」页面查看局域网与 Tailscale 直连地址。")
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
                        if !cleaned.hasSuffix("/admin") && !cleaned.contains("/admin") {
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

struct MuseIPadWebView: UIViewRepresentable {
    let urlString: String
    let reloadTrigger: UUID
    @Binding var isLoading: Bool
    @Binding var loadError: String?

    func makeCoordinator() -> Coordinator {
        Coordinator(self)
    }

    func makeUIView(context: Context) -> WKWebView {
        let cfg = WKWebViewConfiguration()
        cfg.allowsInlineMediaPlayback = true
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.allowsPictureInPictureMediaPlayback = true
        cfg.defaultWebpagePreferences.preferredContentMode = .desktop
        cfg.userContentController.add(context.coordinator, name: "museIPad")

        let webView = WKWebView(frame: .zero, configuration: cfg)
        webView.navigationDelegate = context.coordinator
        webView.uiDelegate = context.coordinator
        webView.allowsBackForwardNavigationGestures = false
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.scrollView.bounces = false
        webView.isOpaque = false
        webView.backgroundColor = .clear
        webView.customUserAgent = "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1 MuseHubIPad/1.0"

        context.coordinator.lastLoadedKey = "\(urlString)#\(reloadTrigger.uuidString)"
        if let url = URL(string: urlString) {
            webView.load(URLRequest(url: url))
        }
        return webView
    }

    func updateUIView(_ webView: WKWebView, context: Context) {
        let key = "\(urlString)#\(reloadTrigger.uuidString)"
        if context.coordinator.lastLoadedKey != key {
            context.coordinator.lastLoadedKey = key
            if let url = URL(string: urlString) {
                webView.load(URLRequest(url: url))
            }
        }
    }

    class Coordinator: NSObject, WKNavigationDelegate, WKUIDelegate, WKScriptMessageHandler {
        var parent: MuseIPadWebView
        var lastLoadedKey: String = ""

        init(_ parent: MuseIPadWebView) {
            self.parent = parent
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            guard message.name == "museIPad", let body = message.body as? [String: Any] else { return }
            if let action = body["action"] as? String, action == "share", let urlStr = body["url"] as? String, let url = URL(string: urlStr) {
                DispatchQueue.main.async {
                    guard let scene = UIApplication.shared.connectedScenes.first as? UIWindowScene,
                          let rootVC = scene.windows.first?.rootViewController else { return }
                    let av = UIActivityViewController(activityItems: [url], applicationActivities: nil)
                    av.popoverPresentationController?.sourceView = rootVC.view
                    rootVC.present(av, animated: true)
                }
            }
        }

        func webView(_ webView: WKWebView, didStartProvisionalNavigation navigation: WKNavigation!) {
            DispatchQueue.main.async {
                self.parent.isLoading = true
                self.parent.loadError = nil
            }
        }

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            DispatchQueue.main.async {
                self.parent.isLoading = false
                self.parent.loadError = nil
            }
        }

        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            DispatchQueue.main.async {
                self.parent.isLoading = false
                self.parent.loadError = error.localizedDescription
            }
        }
    }
}
