# Muse Hub 多终端客户端与适配总览

Muse Hub 后端跑在主力电脑（macOS / Windows）或 Linux 服务器上，所有终端统一共享同一套多账号防封池、无限创意画布、AI 导演工坊与全自动同对话制片台，并针对各终端屏幕尺寸与输入方式做了深度适配：

| 终端形态 | 目录 / 安装方式 | 核心特性与专属适配 |
| --- | --- | --- |
| **macOS 桌面版** | `desktop/` (`bash desktop/build_app.sh`) | 原生 Swift WKWebView + 多号隔离实时工作台 |
| **Windows 桌面版** | `clients/windows/` (`start_windows.bat` / `build_windows_exe.ps1`) | Edge WebView2 原生窗口 + 系统托盘守护本地后端 + `Ctrl` 快捷键自动替换 + 支持打包 `MuseHub.exe` |
| **iPad 版（专配 11 英寸横竖屏）** | 原生：`clients/ipad/` (`xcodegen generate`)<br>免编译：Safari 打开地址 → 分享 →「添加到主屏幕」 | 专配 11" 横屏 (`1194×834`) & 竖屏 (`834×1194`)；双指捏合缩放/平移 + 长按唤出右键菜单 + 软键盘 `visualViewport` 自动避让 + 防锁屏连拍 + Split View / Stage Manager + 妙控键盘 `⌘R / ⌘,` |
| **Android 平板版** | 原生：`clients/android-tablet/` (Android Studio / Gradle)<br>免编译：Chrome/Edge →「安装应用」 | 适配 10"–13" 横竖屏旋转无重载 + 分屏多任务 + Edge-to-Edge 手势条安全区 + 相册图片/MP4 多选直传 + 成片直存 `Downloads/MuseHub` |

## 1. Windows 快速启动与打包
```bat
:: 一键运行（自动建虚拟环境 + 拉起本地后端 + 打开原生 WebView2 窗口）
clients\windows\start_windows.bat
```
打包独立 `MuseHub.exe`：
```powershell
powershell -ExecutionPolicy Bypass -File clients/windows/build_windows_exe.ps1
```
若仅作远程客户端连接另一台电脑/服务器，可设置环境变量 `MUSE_REMOTE_URL=https://你的域名/admin` 后启动。

## 2. iPad 11 英寸使用方式（推荐两种）
- **零编译即装即用（推荐）**：在 11 英寸 iPad Safari 打开电脑局域网地址（如 `http://192.168.x.x:8765/admin`）或 Cloudflare 公网地址 → 点击分享图标 → **「添加到主屏幕」**，即可作为全屏独立 App 运行，横竖屏均已深度适配。
- **原生 SwiftUI App（Xcode 编译安装）**：
  ```bash
  cd clients/ipad
  xcodegen generate
  open MuseHubIPad.xcodeproj
  ```
  连接 iPad 选择真机签名运行即可；支持右上角悬浮菜单随时切换局域网/公网后端与开关防锁屏。

## 3. Android 平板使用方式
- **免编译 PWA**：在 Chrome / Edge 打开后端地址 → 菜单 → **「安装应用」**。
- **原生 APK 编译**：用 Android Studio 打开 `clients/android-tablet/` 目录，直接 Build APK 安装到小米平板 / MatePad / Galaxy Tab 等设备。
