# 更新日志 (Changelog)

本项目遵循语义化版本号，记录每个重要版本的核心功能升级、缺陷修复与架构演进。

---

## [v2.6.0] - 2026-12-08

### 🛡 全栈审查 P0 缺陷清零与安全加固
- **前端核心修复**：修复 `accounts_ops.js` 与 `prompt_studio_tools.js` 末尾语法错误；修复工作台 `workspace.js` 退出二次确认弹窗参数不匹配导致的按钮失效；修复离开画布时 `canvas_batch.js` / `canvas_studio.js` 串行轮询未退出与切板竞态问题。
- **同对话连拍与后端调度修复**：修复 `engine.py` `_current_thread_url()` 误读 `self._page.url` 恒为空与 `/thread/new` 污染；修复 `app.py` `preferred_account_id` 被 `rotate=True` 覆盖、硬指定 `account_id` 失败重试误切他号、`safe_chat_stream` 队列满丢 `done` 死锁；调整 `routers/accounts_admin.py` 路由顺序使 `/admin/accounts/batch/auto-login` 生效；修复 `routers/media_canvas.py` 视频任务重试缺少 `request` 崩溃；修复 `cdp.py` 断连后死循环空转。
- **安全与限流加固**：补齐 `POST /v1/images/edits` 子 Key 禁指定账号校验；加固 `_client_ip()` 取 XFF 最右侧非受信跳并禁止转发头绕过回环限流；Cloudflare Functions 补齐 `fetch-otp` / `sync/remote` SSRF 内网拦截、超时控制与全局 JSON 异常兜底。

### 🎬 音轨保留、资源回收与全端交互优化
- **离线合片保留原声**：修复 `media_continuity.py` 在 Linux/ffmpeg 环境下 `concat=v=1:a=0` 丢弃原声音轨的问题，升级为自动探测音轨、无声片段补 `anullsrc`、与 BGM `amix` 混音及统一分辨率/SAR；`extract_video_keyframes` 升级为原子落盘并加上 `-protocol_whitelist file`。
- **连接池与脚本加固**：`desktop_workspace.py` 新增空闲代理中转 TTL 自动回收及删号/退登即时关闭；`proxy.py` 隧道空闲超时提至 600s 且建立后绝不向 TLS 流写入 502；`deploy-all.sh` 补齐 `admin.html`/`extension`/`tools` 同步；`start.sh` 停止进程前核验确为 `uvicorn app:app`。
- **交互与样式精修**：消除 Safari/WKWebView 触控板双指捏合双重缩放；移除 `canvas.css` 820px 冲突断点恢复 iPad 11 寸与安卓平板键盘避让；修复 `workspace.css` 暗色模式可读性与触屏操作条可见性；移除 `workspace.html` 多余闭合标签。

### 📱 四大原生客户端全面升级
- **iPad 11 英寸原生端（`clients/ipad/`）**：接入 `Network` 框架实现 iOS 17+ 独立沙盒代理绑定与不可达代理 Fail-Closed 防直连；补齐 `WKDownloadDelegate` + `blob:` 下载桥接调起原生分享/保存菜单；增加 4 活页 LRU 内存上限、崩溃自动重载、30s 心跳互斥与 `expires` Cookie 同步修复；将键盘安全区避让与横竖屏物理判定分离，彻底解决键盘遮挡输入框与抖动问题。
- **macOS 原生端（`desktop/`）**：修复 3 处 `Process` 启动失败崩溃、退出前等待释放后端中转端口、修复 OAuth 弹窗 `NotificationCenter` 监听泄漏、采用系统自适应背景色适配深色模式。
- **Windows 原生端（`clients/windows/`）**：修复 `/health`→`/healthz` 探针错误、PyInstaller 打包态改为内嵌守护线程运行 uvicorn 彻底消除 Fork Bomb、补齐完整打包依赖清单与进程树清理。
- **Android 平板原生端（`clients/android-tablet/`）**：补齐 `gradle.properties`、断网原生兜底界面（重试/修改服务器地址）、WebView 生命周期管理与 `MediaStore.Downloads` Blob 导出保存。

---

## [v2.5.0] - 2026-12-07

### ✨ 核心新功能
- **全自动同对话制片台（`web/js/canvas_batch.js` + `POST /admin/canvas/parse-script`）**
  - 直接提交简短场景创意或带全局技术规范的专业长脚本，点「🚀 一键自动拆镜 · 同对话连拍并合成」即可自动完成全流程；
  - AI 自动剥离【画幅/机位/胶片颗粒/调色/角色硬锁】到全局通用尾巴，仅提取真正可拍镜头（含本地离线智能解析兜底）；
  - 全程锁定同一个 Muse 对话线程（`muse_thread_url`）并默认开启尾帧顺延衔接，实现最强前后画风、人物与光影一致；
  - 中途遇 Muse 反问/选项自动确认续接，单号满额 100% 时自动切健康号并携上一镜尾帧 + 全局尾巴无感接力；
  - 拍完自动离线去接缝（0.12s）合成完整长片并放到画布末尾，随时可输入下一段场景点「⏭ 顺延接着拍」在原对话里继续顺延并重新合成。
- **Muse 一致性深度强化 & AI 导演 Pro 升级**
  - 放宽字数与推理上限：单次最大输出支持至 **64K Tokens**、上下文记忆 **50 轮**、自定义目标字数 **40–12000 字**、创作圣经最高 **12000 字**，新增「史诗全案 (850–1600字)」档位、9 项专业增强开关与 4 套一键场景预设；
  - 新增 **「📌 全局固定参数」**（前后端双持久化，刷新页面/新建对话/切换画布绝不恢复默认）与全站所有控制项偏好记忆；
  - 画布新增 **「📌 视觉锚点锁图」**、**「🧲 防崩锁」**、**「🎯 首尾帧过渡」**、提交前零延迟防雷体检、**「🧹 抽尾帧精修」**、**「📽 一键拉片拆镜（4 关键帧反推）」** 与 **最高 50 段可视化合片时间轴**（支持 `#1/#2/#3` 自定义标号命名排序、单镜目标裁剪秒数、BGM 混音与淡入淡出）。
- **多终端软件形态与 11 英寸 iPad 横竖双屏深度适配（`clients/`）**
  - **Windows 原生桌面版**（`clients/windows/`）：Edge WebView2 原生窗口 + 系统托盘守护本地后端 + `Ctrl+` 快捷键自动替换 + 一键打包 `MuseHub.exe`；
  - **iPadOS 原生版与 PWA 双形态**（`clients/ipad/`）：专配 11 英寸 iPad 横屏（`1194×834`）与竖屏（`834×1194`），支持四向旋转、Split View / Stage Manager、防锁屏连拍、妙控键盘快捷键、`visualViewport` 软键盘自动避让；
  - **Android 平板原生版与 PWA 双形态**（`clients/android-tablet/`）：Kotlin Jetpack WebView 平板客户端，支持横竖屏无重载旋转、Edge-to-Edge 手势条安全区、相册多选直传与成片直存系统下载目录；
  - **平板触控手势补齐**：画布原生支持双指捏合缩放、双指平移、长按 520ms 唤出右键快捷菜单与触控大热区；新增 `web/sw.js` Service Worker 实现全端独立 PWA 外壳。

### 🛠 架构重构与 Bug 修复
- **零回归模块化架构重构**（详见 [ARCHITECTURE.md](./ARCHITECTURE.md)）：
  - 后端 `app.py`（9,387 行 → 1,995 行）拆分为 `schemas.py`、`prompt_builders.py` 与 `routers/` 5 大领域路由模块；
  - 前端拆分出 `canvas_actions.js`、`canvas_studio.js`、`canvas_batch.js`、`prompt_studio_tools.js`、`accounts_ops.js`、`platform.js`、`responsive.css`。
- **界面重叠与交互缺陷彻底修复**：
  - 修复视频续拍 20 秒自动拼接上限（改为累计成片滚雪球衔接 + 默认关闭自动合片让用户按序自选合成）；
  - 修复画布顶部工具栏窄屏裁切、35% 低缩放卡片重叠、`workspace.js` 筛选键名拼写错误；
  - 修复左下角 `.cv-zoom-dock` 与底部 `.cv-composer` 重叠（改为左侧居中 42px 竖向悬浮条）、`.cv-minimap` 移至右上角自动避让抽屉、`.toast-wrap` 避开顶栏、全站升级 `100dvh` 防止移动端/平板底部 Dock 裁切；
  - 修复 `deploy-all.sh` 与 `cloud/sync_web.sh` 漏同步新拆分路由目录及 `sw.js` 的问题。

---

## [v2.4.0] - 2026-12-07
- 全新「AI 导演提示词工坊 + 外部多模型 API 中心」（兼容 OpenAI / DeepSeek / Claude / Gemini / OpenRouter / Ollama 等）。
- 支持全协议思考强度、5 维自动打分优化、创作圣经记忆、画布视频尾帧无缝续拍与 Muse 弹窗 A/B/C 选项交互续接。
- 新增 macOS 原生 AVFoundation 视频缩略图提取（免 ffmpeg）。

## [v2.3.0] - 2026-12-06
- 推出无限创意画布（Canvas Studio v2）：Retina 矢量连线、自由拖拽缩放、框选多素材融合、并发抽卡与离线合片。
- 全面安全与稳定性审计修复。

## [v2.2.0] - 2026-12-05
- 新增 macOS 桌面端内置「Muse 多号实时工作台」（独立 `WKWebsiteDataStore` 物理隔离 + 0ms 秒切）。
- 新增 Muse 原生 `Noise_XX_25519_AESGCM_SHA256` 加密直连协议与纯 HTTP 秒查额度、全局前置二级链式代理中继。
