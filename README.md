<div align="center">

<img src="./desktop/AppIcon-1024.png" width="128" height="128" alt="Muse Hub Icon" />

# Muse Hub

**全终端多号创作工作台 · 全自动同对话制片台 · OpenAI 兼容防封网关 · 无限创意画布（Canvas Studio v2）· AI 导演工坊**

[![Version](https://img.shields.io/badge/version-2.5.0-2563eb.svg)](./CHANGELOG.md)
[![CI](https://github.com/zhehe0102-creator/muse-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/zhehe0102-creator/muse-hub/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](#)
[![Platforms](https://img.shields.io/badge/Platforms-macOS%20%7C%20Windows%20%7C%20iPad%2011%22%20%7C%20Android%20Tablet-0ea5a5.svg)](#七多终端软件形态与-11-英寸-ipad-横竖屏适配)
[![Cloudflare](https://img.shields.io/badge/Cloudflare-Pages%20%2B%20D1-f38020.svg)](#方式-ccloudflare-pages--d1-全球云端同步中枢)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

*一套代码覆盖 **macOS 原生桌面端**、**Windows 原生桌面端（Edge WebView2）**、**iPad 11 英寸（横竖双屏原生 App + 全屏 PWA）**、**Android 平板端（Kotlin + PWA）**、**Linux 7×24 云端 API 服务器** 与 **Cloudflare 全球边缘同步中枢**；内置物理隔离多号工作台、全自动同对话顺延制片台、Muse 一致性防崩引擎、无限创意画布、AI 导演提示词工坊与 OpenAI 兼容多模态网关。*

[📖 系统架构地图 (ARCHITECTURE.md)](./ARCHITECTURE.md) · [📱 多端客户端指南 (clients/README.md)](./clients/README.md) · [📝 完整更新日志 (CHANGELOG.md)](./CHANGELOG.md)

</div>

---

## 目录

- [一、界面预览](#一界面预览)
- [二、系统架构与三端互通](#二系统架构与三端互通)
- [三、完整功能全景](#三完整功能全景)
  - [1. 桌面端内置「Muse 多号实时工作台」（全新独立模块）](#1-桌面端内置muse-多号实时工作台全新独立模块)
  - [2. Muse 原生加密直连通道与纯 HTTP 秒查额度](#2-muse-原生加密直连通道与纯-http-秒查额度)
  - [3. 多账号保险库、Cookie 生命周期看板与免登录建档](#3-多账号保险库cookie-生命周期看板与免登录建档)
  - [4. 独立防关联浏览器、指纹隔离与链式代理编排](#4-独立防关联浏览器指纹隔离与链式代理编排)
  - [5. 多语言智能无头自动登录与临期自动续登](#5-多语言智能无头自动登录与临期自动续登)
  - [6. 全链路防封护盾、同代理防限流保活与智能调度](#6-全链路防封护盾同代理防限流保活与智能调度)
  - [7. OpenAI 兼容多模态 API 网关与在线调试台](#7-openai-兼容多模态-api-网关与在线调试台)
  - [8. 任务队列、专业媒体资产库与手机告警巡检](#8-任务队列专业媒体资产库与手机告警巡检)
  - [9. 安全体系、加密备份与前端性能体验](#9-安全体系加密备份与前端性能体验)
- [四、快速部署指南](#四快速部署指南)
  - [方式 A：macOS 本地运行 + 编译原生桌面软件](#方式-amacos-本地运行--编译原生桌面软件)
  - [方式 B：Linux 云服务器 7×24 完整部署（含 HTTPS）](#方式-blinux-云服务器-724-完整部署含-https)
  - [方式 C：Cloudflare Pages + D1 全球云端同步中枢](#方式-ccloudflare-pages--d1-全球云端同步中枢)
  - [方式 D：Docker 一键部署](#方式-ddocker-一键部署)
- [五、OpenAI 兼容 API 接口速查](#五openai-兼容-api-接口速查)
- [六、环境变量配置参考](#六环境变量配置参考)
- [七、多终端软件形态与 11 英寸 iPad 横竖屏适配](#七多终端软件形态与-11-英寸-ipad-横竖屏适配)
- [八、项目目录结构、模块化架构与空壳安全说明](#八项目目录结构模块化架构与空壳安全说明)

---

## 最新核心能力（v2.5.0 重磅升级）

- **🎬 全自动同对话制片台（交上场景 → 一键连拍并合成）**：
  - 直接贴上几句话场景想法或带【画幅/胶片/调色/角色硬锁】的专业长脚本，点「🚀 一键自动拆镜 · 同对话连拍并合成」全自动跑完；
  - 后端 `POST /admin/canvas/parse-script` 自动将全局摄影机/胶片/调色/角色硬锁剥离到通用尾巴，只提取真正要拍的连贯镜头（并自带离线智能切分兜底）；
  - **真·同一 Muse 对话线程连拍（`muse_thread_url`）+ 尾帧顺延衔接**：整部片留在同一个 Muse 对话上下文中逐镜出片，画风、角色与光线高度一致；中途遇 Muse 反问/选项自动确认续接；单号满额 100% 时自动无感切健康号并携上一镜尾帧 + 全局风格锁接力；
  - 全部镜头拍完**自动裁去 0.12s 接缝合成完整长片**，且支持随时输入新场景点 **「⏭ 顺延接着拍」** 在原对话里顺延续拍并重新合成。
- **🧲 Muse 一致性深度强化 & AI 导演 Pro（64K / 史诗全案 / 全局固定参数）**：
  - 放宽生成与推理上限：最大输出 **64K Tokens**、上下文记忆 **50 轮**、自定义目标字数 **40–12000 字**、创作圣经 **12000 字**；新增「史诗全案 (850–1600字)」、9 项专业增强开关与 4 套一键场景套组；
  - 新增 **「📌 全局固定参数」** 双层持久化（刷新页面、新建对话、切换画布不再恢复默认）；画布新增 **「📌 视觉锚点锁图」**、**「🧲 防崩锁」**、**「🎯 首尾帧过渡」**、提交前零延迟防雷体检、**「📽 一键拉片拆镜（4 关键帧反推）」** 与 **最高 50 段可视化合片时间轴**（支持 `#1/#2/#3` 自定义标号命名、单镜裁剪秒数、BGM 混音与淡入淡出）。
- **📱 全终端软件形态 & 11 英寸 iPad 横竖双屏精配**：
  - 除 macOS 原生客户端外，全新提供 **Windows 原生桌面版**（Edge WebView2 + 系统托盘 + 一键打包 `MuseHub.exe`）、**iPadOS 原生版与全屏 PWA**（专配 11 英寸横屏 `1194×834` & 竖屏 `834×1194`）、**Android 平板原生版与 PWA**；
  - 画布新增平板**双指捏合缩放/双指平移**、**长按 520ms 唤出右键菜单**、**软键盘 `visualViewport` 自动避让**，并彻底重构悬浮栏布局（左侧 42px 竖向缩放条 + 右上角小地图 + 单行防折行顶栏），杜绝任何尺寸窗口重叠。
- **🧩 零回归模块化架构重构 & GitHub Actions CI**：
  - 后端按业务域拆分为 `routers/`（5 大模块）、`schemas.py`、`prompt_builders.py`；前端拆分为 `canvas_actions.js` / `canvas_studio.js` / `canvas_batch.js` / `prompt_studio_tools.js` / `accounts_ops.js` / `platform.js` / `responsive.css`，配套完整 [ARCHITECTURE.md](./ARCHITECTURE.md) 与自动化 CI 检查。

---

## 一、界面预览

> 以下全部 8 张 2× Retina 高清截图均在**完全隔离的虚拟沙盒环境**中使用 RFC 2606 / RFC 5737 脱敏演示数据实时渲染，零个人隐私信息，呈现 Muse Hub 核心工作台与管理界面（当前最新版本已升级至 `v2.5.0`）。

### 1. macOS 原生「Muse 多号实时工作台」（全新独立模块）
在 `Muse Hub.app` 中直接内嵌真实 `https://muse.ai/` 网页，无需在多个浏览器窗口之间来回切换：
- **三栏极简布局 + 自由拉伸**：最左 56px 极简图标轨（Muse 工作台 / 完整管理后台 / 独立指纹核验 / 检查更新）+ 左侧 **272–580px 可拖拽调宽账号列表**（双击复位、自动记忆）+ 右侧全幅实时 Muse 页面；
- **物理隔离 + 0ms 秒切**：基于原生 `WKWebsiteDataStore(forIdentifier: UUID)` 为每个账号提供独立存储沙盒与常驻 LRU 视图池，点击左侧卡片即刻秒切且不刷新、不丢失输入草稿；
- **额度与状态一眼掌握**：卡片实时呈现每周免费额度进度条、重置日期、额外词元余额与绿色运行呼吸灯，支持 `⌘1`–`⌘9` 快捷切号、`⌘F` 检索与毛玻璃右键菜单。

![macOS 原生 Muse 多号实时工作台](./docs/screenshots/desktop-workspace.png)

---

### 2. 工作台独立指纹与代理一致核验面板
点击左下角「指纹」图标即可随时呼出只读环境核验弹窗，确认当前账号在内置工作台中的运行环境与独立 Chrome 浏览器 **100% 完全一致**：
- 展示同源指纹 ID（`FP-XXXXXX`）、物理沙盒 UUID、代理出口模式（直连 / 原生 SOCKS5 / 前置二级中转）与绑定节点地址；
- 完整列明独立时区（IANA）、`Accept-Language`、虚拟分辨率与硬件核数、WebGL / Canvas 确定性指纹种子、User-Agent 与 WebRTC 防泄露状态，并支持一键拉起同一环境的独立 Chrome 窗口。

![工作台独立指纹与代理一致核验面板](./docs/screenshots/workspace-fingerprint.png)

---

### 3. Muse 多账号保险库总览与底部悬浮 Dock
居中自适应卡片网格搭配底部毛玻璃悬浮 Dock 导航栏，大号库下依旧清爽高效：
- **临期预警与一键续登**：顶部自动提醒 12 小时内即将到期的会话，支持一键触发临期号无头续登；
- **任意格式粘贴去噪入库**：支持 `邮箱----密码----2FA`、`邮箱----接码链接`、长教程混排文本或拖入 `.txt` 一键智能解析建档；
- **单卡全操作闭环**：直接复制邮箱/密码、按需计算 2FA 动态码、一键取接码验证码、纯 HTTP 秒查额度、查看 `实测 / 估算` 令牌寿命、一键拉起独立防关联浏览器或一键安全退出成待登录。

![Muse Hub 账号库总览](./docs/screenshots/vault-overview.png)

---

### 4. 单账号独立代理、`{account}` 动态模板与二级链式转发
为每个账号精细编排独立出口线路，彻底杜绝多号同 IP 关联：
- **动态粘性会话模板**：用户名/密码支持 `{account}`、`{account_id}`、`{email_user}` 占位符（如 Resin 代理填 `user-session-{account}`），一条模板即可按账号自动派生独立粘性出口 IP；
- **前置 → 落地二级链式转发**：勾选「经全局前置中转代理二级链式转发」即可穿透本机 Clash/跳板机直达落地住宅代理，任一跳失败绝不回退直连；
- **快速复用与连通预检**：一键复用其他账号已保存代理并安全继承密码，保存前即可实测出口 IP、归属国家与 Muse 会话连通性。

![单账号独立代理与动态模板设置](./docs/screenshots/account-proxy-template.png)

---

### 5. 多账号共用独立代理与批量编排
针对中大规模号池提供高效的批量代理治理能力：
- 支持任意勾选多个账号统一绑定同一个独立代理节点（HTTP / SOCKS5 含账密），一键复用历史代理并自动安全继承密码；
- 先测出口 IP 与国家代码再一键下发，同样支持批量 1 对 1 分配与一键批量移除代理。

![多账号共用独立代理](./docs/screenshots/shared-proxy.png)

---

### 6. 全链路防封护盾、原生 Noise 直连与 Cookie 生命周期看板
集中掌控风控策略、协议通道与会话寿命，兼顾高并发与高保号率：
- **7 大防封与调度护盾**：一键开关窗口互斥保护、24h 养号期保护、开窗同 IP 预检、macOS 原生桌面通知、智能额度感知路由、**同代理防限流保活（每轮最多 1 号）** 与 **Muse 原生 Noise 加密直连对话**，并可自由调整冷却间隔、每小时上限、熔断阈值、会话亲和时长与 `0–120` 分钟保活周期；
- **Cookie 实测 / 估算生命周期看板**：按红/黄/绿分色清晰区分 `hatch_vml` 工作区令牌的**实测到期**与**估算到期**，支持开启临期/失效无人值守无头自动续登，并可单号触发轻量续签、无头续登或一键退出。

![全链路防封护盾与 Cookie 生命周期看板](./docs/screenshots/antiban-lifecycle.png)

---

### 7. OpenAI 兼容多模态 API 网关与在线调试台
把整个 Muse 多账号池聚合为标准 OpenAI 协议服务，开箱接入主流 AI 客户端：
- 实时统计可用账号数、API 调用量、任务队列与媒体资产；
- 内置一键接入代码生成（`curl` / Python SDK / Node.js / Codex CLI / Cherry Studio），并提供流式对话、文生图、多图参考编辑与视频生成在线调试台（Playground）。

![OpenAI 兼容 API 网关](./docs/screenshots/gateway-overview.png)

---

### 8. 三端双向同步（本机代理防覆盖）与全局前置中转代理
打通本机 Mac 桌面端、Linux 24h 云服务器与 Cloudflare 全球云端中枢，兼顾跨端协作与网络隔离安全：
- **本地代理防覆盖保护**：三端跨机双向增量同步默认关闭「同步时覆盖账号代理配置」，确保本机代理与海外 VPS 代理互不干扰；
- **全局前置中转代理（二级链式）**：集中配置本机 Clash / 海外跳板机作为全局前置入口，并可一键测试前置连通状态；
- **定时错峰巡检与手机告警**：集成 Bark / Telegram / 飞书 / 企微 Webhook，掉线、熔断或可用号低于阈值时秒级推送到手机。

![三端双向同步与全局前置中转代理](./docs/screenshots/proxy-chain-sync.png)

---

## 二、系统架构与三端互通

Muse Hub 支持单机运行，也支持将 **本机 Mac 桌面端**、**Linux 24h 云服务器** 与 **Cloudflare Pages + D1** 组成三端实时互通架构：

```mermaid
flowchart LR
    A["Mac / Windows 原生桌面端<br/>多号隔离工作台 + 无限画布 + 本地后端"] <-->|字段级双向增量同步| C["Cloudflare Pages + D1<br/>全球 7×24 云端账号库 / PWA"]
    B["Linux 云服务器 (HTTPS)<br/>7×24 API 网关 + 同对话制片引擎 + 巡检"] <-->|字段级双向增量同步| C
    D["iPad 11 英寸 (横/竖双屏) & Android 平板<br/>原生客户端 / 全屏 PWA · 捏合缩放触控"] --> A
    D --> B
    E["AI 客户端<br/>Codex / Cherry Studio / Cursor / Open WebUI"] -->|Bearer 专用子 Key /v1/*| B
    B -->|异常 / 低额度 / 巡检日报| F["手机告警推送<br/>Bark / Telegram / 飞书 / 企微"]
```

- **三端数据无损互通与本机代理保护**：完整同步账号基础信息、凭据、最新 Cookie、`logged_out_at`（退出登录防旧 Cookie 复活）、`allow_api`（仅手工自用）、`first_login_at`（养号期）、`fingerprint`（固定指纹）、`tags`（分组标签）、风控冷却状态与操作事件；新增 **「不同步/保留本机代理配置」默认保护开关（`include_proxy=false`）**，跨 Mac 代理与云端 VPS 同步时默认互不覆盖各端代理。
- **独立额度与幂等合并**：额度（`quota`）严格按 `checked_at` 取最新值，修改备注绝不覆盖新查出的额度；合并后保持 `updated_at` 幂等，不触发多端循环刷盘。

---

## 三、完整功能全景

### 1. 桌面端内置「Muse 多号实时工作台」（全新独立模块）

在 macOS 原生客户端 `Muse Hub.app` 中新增独立的三栏实时多号工作台（与原完整管理后台一键互切 `⌘⇧M` / `⌘⇧A`，零侵入原有管理模块）：

- **三栏极简布局 + 顺滑可拉伸侧栏**：最左 56px 极简图标轨（Muse 工作台 / 完整管理台 / 独立指纹核验 / 检查更新）+ 左侧可自由拖拽拉伸的账号列表栏（272–580px，9px 宽热区不脱手，双击复位并自动记忆宽度）+ 右侧全幅内嵌真实 `https://muse.ai/` 网页。
- **多账号实时秒切与物理隔离**：基于 macOS 原生 `WKWebsiteDataStore(forIdentifier: UUID)` 为每个账号分配独立持久化沙盒（Cookie / LocalStorage / IndexedDB / Cache 物理隔离），常驻 LRU WebView 池点击即 0ms 秒切不刷新、不丢对话草稿；支持 `⌘1`–`⌘9` 快捷键切号、`⌘F` 聚焦检索、`全部 / 已登录 / 待登录` 一键筛选与毛玻璃右键菜单。
- **与独立 Chrome 浏览器 100% 全维度一致**：
  - 共用同一份 `browser_fingerprint.py` 账号指纹源（User-Agent、`Accept-Language` 请求头、Platform、CPU 核数、DeviceMemory、屏幕分辨率、IANA 时区与 UTC 偏移、WebGL、Canvas/Audio/MediaDevices/ClientRects 微扰与 WebRTC 防泄露）；
  - 共用同一套代理路由（无账密 SOCKS5 走 macOS 原生 `ProxyConfiguration(socksv5Proxy:)` 内核直通，带账密 / `{account}` 模板 / 全局前置二级中转走托管 `HTTPProxyRelay`，失败绝不回退直连）；
  - 自动清理陈旧 `hatch_gw` 并对上游偶发 `AsyncSocketException` 自动重试自愈；登录或 Cookie 轮换后自动回写后端并纯 HTTP 刷新额度；活跃账号自动纳入 `browser_mutex` 避免与 API 轮转撞号。
- **极致性能与细腻微动效**：冷启动默认按需懒加载管理台（启动提速 2~3 倍）、SWR 本地缓存 <50ms 首屏秒开、骨架屏 Shimmer、GPU 合成层切号淡入与左侧弹簧指示条。

---

### 2. Muse 原生加密直连通道与纯 HTTP 秒查额度

- **Muse 原生直连协议栈（`muse_protocol.py`）**：
  - 完整实现标准 **`Noise_XX_25519_AESGCM_SHA256`** 握手与 Protobuf 帧编解码，直连 `wss://hatch.metaaivm.com/v1/noise` 流式对话，免启动无头浏览器、低延迟低内存；
  - 完整穿透账号独立代理（含 SOCKS5、`{account}` 模板与全局前置二级中转），内置高危工具审批安全阀（安全只读操作 `allow_once`，删除/支付/登出/凭据类高危操作自动 `deny`）；
  - 遇 Confidential VM（`delegation.` / `confidential`）、缺少 `cryptography` 或首字前异常时，自动无感降级至现有无头 Chromium CDP 引擎。
- **纯 HTTP 秒查 Muse 额度（~200ms，不占生成浏览器槽位）**：
  - 直接调用 `POST https://muse.ai/` Next.js Server Action（`fetchSubscriptionAction`），并支持从 `/_next/static/*.js` 自动动态发现最新 `Next-Action` ID；
  - 单号查额度、批量巡检、登录后初查、搭便车刷新与保活均优先走纯 HTTP，不阻塞正在进行的生图/生视频任务；未命中时自动按统一锁序降级 CDP 面板。

---

### 3. 多账号保险库、Cookie 生命周期看板与免登录建档

- **Cookie 实测 / 估算生命周期看板**：清晰区分 `hatch_vml` 工作区令牌的**实测到期**与**估算到期**，按红/黄/绿/灰四档直观呈现健康状态，并支持一键触发全库轻量续签或单号无头重登。
- **单号 / 批量一键退出成待登录**：一键清空已登录账号的会话 Cookie 与独立浏览器缓存并记录 `logged_out_at` 时间戳（三端同步时防止旧 Cookie 复活），有效降低多号长期同时在线的封号风险。
- **Cookie 导入自动识别 `.meta.com` 真实邮箱**：粘贴 EditThisCookie JSON / Netscape txt / Cookie Header 或使用浏览器扩展（`v1.0.4` 可选权限）导入时，自动通过 `accountscenter.meta.com` 识别真实账号邮箱并自动剥离 `.meta.com` 敏感 Cookie，绝不混入 `muse.ai` 会话。
- **极速免登录粘贴入库**：顶部常驻粘贴条，支持直接粘贴、一键读取剪贴板或拖入 `.txt` 文件；自动去噪剥离冗余教程文本，智能识别以下全部格式并自动去重：
  - `邮箱----密码----2FA密钥----说明`
  - `邮箱----接码链接`（含各类 IMAP / HTTP 接码 API 链接）
  - 混合多条挤在一行、JSON 导出备份、标准 Cookie 文本 / cURL 命令等
- **按需静态 2FA 算码 & 接码链接一键取码**：点击「生成 2FA」才计算 6 位动态码与倒计时进度条；后端代理请求接码 API 精准提取 6 位验证码。
- **高效检索、批量编排与快捷交互**：
  - 支持 **卡片视图 / 紧凑列表**、**Shift 批量连选**、**`Cmd/Ctrl + K` 全局命令面板**、**隐私防窥遮罩（`L`）**、收藏置顶、分组标签与多维度排序；
  - 支持多选批量自动登录、批量查额度、批量一键退出、多号共用同一代理、批量 1 对 1 绑代理、批量设「仅手工自用 / 允许 API」、批量导出卡密与删除。

---

### 4. 独立防关联浏览器、指纹隔离与链式代理编排

专为多账号手工使用与灵活代理编排场景设计，做到**每个账号拥有完全独立的浏览器宇宙**：

- **物理存储隔离**：每个账号独享专属 Chrome `user-data-dir` 目录（`data/chrome-profiles/<account_id>`），Cookies、LocalStorage、IndexedDB、缓存、历史记录彻底分离；禁用系统钥匙串与账号同步，杜绝跨窗口串号。
- **确定性独立设备指纹（`FP-XXXXXX`）**：与桌面内置多号工作台 100% 共用同一份指纹源，支持一键重生成：
  - 独立 User-Agent、`Accept-Language`、屏幕/窗口分辨率、CPU 核心数（`hardwareConcurrency`）、设备内存（`deviceMemory`）；
  - 与账号建议地区自动对齐的时区（CDP + `Intl.DateTimeFormat`/`Date.getTimezoneOffset` 双重隔离）与语言（`locale`）；
  - 独立 WebGL Vendor / Renderer、Canvas 2D / AudioContext / `getClientRects` 微扰动、MediaDevices 虚拟哈希隔离；
  - 双层防 WebRTC 本地 IP 泄露（Chrome CLI `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` + JS `addEventListener` / `onicecandidate` 双拦截）。
- **新标签页防串号守护 + 顶部身份徽章**：后台自动监控同一窗口内新开的标签页并补注同一套指纹；网页顶部显示可折叠的专属身份色条（账号名 + `FP-XXXXXX` + 节点地区 + 代理状态），一眼防混用。
- **高级代理编排（`{account}` 动态模板 + 全局前置二级中转 + 多号共用）**：
  - **Resin `{account}` 动态粘性会话模板**：代理用户名/密码支持 `{account}`、`{account_id}`、`{email_user}` 占位符，一条模板自动按账号 ID 派生独立粘性出口 IP；
  - **全局前置中转代理（前置 → 落地二级链式转发）**：在设置页配置全局前置代理（本机 Clash/海外跳板机）并在账号代理勾选二级中转后，流量严格按 `本机 → 前置 → 落地代理 → Muse` 两跳穿透（支持 HTTP/SOCKS5 任意组合），任一跳失败绝不回退直连；
  - **多号共用 / 1 对 1 分配 / Clash 多端口分流**：支持多账号一键共用同一代理（自动安全继承密码并先测出口 IP 与国家代码）、批量 1 对 1 分配与一键移除代理。
- **开窗前防关联预检 & 一键打开最佳可用号**：开窗前自动检测同 IP / 同代理多开冲突、跨区代理或冷却状态，并支持一键拉起本周余量最高且不冲突的最佳可用号。
- **环境体检与一键重置**：可查看每个账号的指纹详情、本地缓存体积与最近 15 条风控/操作事件流水，支持一键清空缓存目录并重生成全新指纹。

---

### 5. 多语言智能无头自动登录与临期自动续登

针对 **云端无桌面 Linux 服务器**、**临期无人值守续命** 与 **本机后台批量洗号** 场景深度优化：

- **临期自动无头续登**：在 Cookie 生命周期看板中开启后，后台保活守护会按提前窗口（1–36 小时）自动对临期或认证失效且具备凭据（密码+2FA / 接码链接）的账号错峰执行无头重登（打开独立窗口/工作台中的账号自动跳过），内置失败退避冷却与连续失败自动暂停保护。
- **React 水合等待 + 异步提交解锁**：自动等待 `muse.ai` Next.js/React 完成水合后再填表，严格锁定表单内 `form button[type="submit"]` 并等待其异步解除 `disabled` 状态，避免 SSR 阶段填表丢失或误点导航栏按钮。
- **全多语言识别与隐藏式 OTP 适配**：全面适配 **简体中文 / 英文 / 日语（`ログイン` / `次へ` / `パスワードを使用` / `認証アプリ`）/ 韩语** 界面；原生兼容 `1px × 1px` 隐藏式 `input[autocomplete="one-time-code"]`（`input-otp` 组件）聚焦与 CDP `Input.insertText` + React 受控值校验兜底。
- **三种登录路径智能分流**：
  1. **🔑 密码 + 2FA 模式**：自动填邮箱提交 → 自动识别默认邮箱码页并点击「使用密码 / `パスワードを使用` / `Use password`」→ 自动填密码提交 → 自动识别 **2FA 方式单选组**（如 `MuseAuth (認証アプリ)`）并确认进入动态码页 → 实时计算 6 位 TOTP（自动规避最后 4 秒临界过期）→ 自动处理「信任此设备」确认 → 抓回 `hatch_sess` 入库并纯 HTTP 刷新初始额度。
  2. **📧 邮箱接码自动取码模式**：启动前先通过代理/直连记录接码链接的历史旧码基线 → 填邮箱触发发码 → 轮询接码链接仅抓取**新到达的 6 位验证码**自动填入提交（SOCKS5 / 账密 / 二级中转代理全兼容）。
  3. **✉️ 纯邮箱人机协同模式（无密码无接码链接）**：无头浏览器自动帮填邮箱并触发发码后，进度弹窗自动弹出 **「请输入邮箱收到的 6 位验证码」** 输入框，填完回车即可自动续完登录。
- **快速报错反馈与模式一键切换**：遇到密码或验证码错误即时提取页面 `[role="alert"]` 提示并终止等待；失败后弹窗支持一键「改用密码 / 改用验证码模式重试」；批量自动登录采用 6～12 秒随机间隔低风控顺序执行。

---

### 6. 全链路防封护盾、同代理防限流保活与智能调度

同时保护 **手工主力账号** 与 **API 自动化号池**：

- **同代理防限流保活 & 自定义保活周期（`0–120` 分钟）**：每轮自动保活对共享同一代理的多个账号最多放行 1 个（优先照顾异常/最临期号，带 `{account}` 动态模板号不受限，忙碌或开窗号不占名额）；保活周期可在界面自由调整（`0` = 仅手动），修改后 15 秒内热生效。
- **智能额度感知路由（Quota-Aware Routing）**：API 轮转自动解析每个账号的每周已用占比与周重置日期，**优先消耗「周限额未满且距离周重置更近、剩余比例更高」的健康账号**，最大化利用每周重置免费额度、尽量保留从不过期的额外额度。
- **会话亲和加速（Sticky Session）**：同会话在默认 600 秒窗口内优先复用同一已唤醒 VM 的健康账号，大幅降低首字延迟并使单号请求轨迹贴近真人连续对话。
- **主力号 API 隔离（`🛡 仅手工自用`）**：单号一键开关 `allow_api`，将高价值主力号完全移出 API 轮转池，仅用于桌面工作台或独立浏览器手工操作。
- **窗口互斥保护**：当某账号正在桌面多号工作台或独立 Chrome 窗口中打开使用时，API 调度器自动跳过该账号，杜绝同一账号两端并发撞号。
- **24 小时养号期保护**：新登录不足 24 小时的账号标记 `🌱 养号期`，在池内有老号时优先避开自动 API 轮转。
- **拟人节奏与频控熔断**：
  - 同账号连续 API 请求强制施加随机冷却延迟（默认 3～6 秒）；
  - 支持设置单号每小时最大调用次数上限（默认 30 次/小时）；
  - 连续报错达到阈值自动触发熔断冷却（默认 30 分钟），冷却期内自动摘除调度并支持手动一键解冻。
- **全库防封体检（0～100 分评分）与内置 Muse 封号手册**：一键扫描全库同 IP 关联风险、单代理高密度池子聚集、跨区代理、未隔离主力号与冷却异常，并内置 7 大封控诱因与 10 条保号铁律手册。

---

### 7. OpenAI 兼容多模态 API 网关与在线调试台

- **完整 OpenAI 协议兼容**：可直接接入 **Codex CLI、Cherry Studio、Cursor、Open WebUI、LobeChat、Cline、Python/Node OpenAI SDK**：
  - `POST /v1/chat/completions`（优先走原生 Noise 加密直连流式吐字，失败无缝回退 CDP，支持多轮历史、并发多号自动避碰与可选 `stream_options.include_usage`）
  - `POST /v1/responses`（兼容 Codex CLI Responses 协议）
  - `POST /v1/images/generations`（同步 / 异步文生图、多画幅比例控制、URL / Base64 返回）
  - `POST /v1/images/edits`（图生图与多模态编辑，支持 `multipart/form-data` 与 JSON，支持多张图片 / 视频 / 音频 / 文档混合参考素材）
  - `POST /v1/images/tasks` & `GET /v1/images/tasks/{id}`（带 `Idempotency-Key` 幂等保护的异步生图）
  - `POST /v1/videos` & `GET /v1/videos/{id}`（文生视频 / 首帧图生视频 / 过载自动双号竞速对冲）
  - `GET /v1/models` & `GET /v1/media/{name}`
- **内置多模态在线调试台（Playground）** & **一键接入代码生成器** & **实时 API 遥测流水**。

---

### 8. 任务队列、专业媒体资产库与手机告警巡检

- **任务中心**：活动任务自动 3 秒轮询刷新进度条，支持状态/类型筛选、关键词搜索、失败任务一键重试、详情查看与安全范围清理。
- **媒体库**：自动归档所有生成的图片与视频（含自动视频缩略图），支持 40 项分页懒加载、全屏键盘/点击缩放灯箱（`←`/`→`/`Esc`）、多选一键打包 ZIP 下载，以及一键将成品图送回调试台作为参考图。
- **定时错峰巡检与多通道手机告警**：支持 **iOS Bark**、**Telegram Bot**、**飞书 / 企业微信 / 钉钉 Webhook**，异常/熔断/低健康池即时通知，每日低频错峰纯 HTTP 巡检并发送日报。

---

### 9. 安全体系、加密备份与前端性能体验

- **双层密钥权限隔离 & 防爆破限流**：主管理密钥（`.env` 强制 `0600` 权限）与专用 `/v1/*` API 子 Key 隔离；`hmac.compare_digest` 恒定时间比对与真实 IP 防爆破限流；损坏账号库自动隔离为 `.corrupt-<ts>` 绝不覆盖丢失。
- **认证加密保险库（`.musevault`）与 7 天滚动快照**：PBKDF2-HMAC-SHA256 + SHA256-CTR + HMAC-SHA256 认证加密导出/还原；账号变动自动留存每日 `0600` 本地快照并支持一键增量回滚。
- **前后端极致性能优化**：`GZipMiddleware`（自动排除 SSE 流）、`/admin/status` 与静态资源 `ETag / 304` 协商缓存、`defer` 脚本加载、`content-visibility: auto`、120ms 防抖搜索索引与局部节点更新，大号库（200+ 账号）操作依旧丝滑流畅。

---

## 四、快速部署指南

### 方式 A：macOS 本地运行 + 编译原生桌面软件

```bash
git clone https://github.com/zhehe0102-creator/muse-hub.git
cd muse-hub

# 1. 一键初始化虚拟环境并启动后台服务（首次运行自动生成 .env 与随机管理密钥）
./start.sh

# 2. （可选）编译带高清图标的 macOS 原生应用并安装到 /Applications/Muse Hub.app
bash desktop/build_app.sh
```

- 启动后访问管理面板：`http://127.0.0.1:18620/admin`
- OpenAI API 地址：`http://127.0.0.1:18620/v1`
- 管理密钥保存在同目录 `.env` 的 `MUSE2API_KEY`（运行 `./start.sh status` 可查看）

---

### 方式 B：Linux 云服务器 7×24 完整部署（含 HTTPS）

推荐 Debian 12 / Ubuntu 22.04+（800MB+ 内存建议开启 2GB Swap 虚拟内存）：

```bash
# 1. 安装基础依赖与 Chromium
sudo apt update && sudo apt install -y python3 python3-venv chromium nginx git curl

# 2. 克隆代码并安装 Python 依赖
git clone https://github.com/zhehe0102-creator/muse-hub.git /opt/muse-hub
cd /opt/muse-hub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 3. 准备配置文件（至少设置 MUSE2API_KEY 与 MUSE2API_PUBLIC_BASE）
cp .env.example .env
nano .env

# 4. 安装 systemd 守护进程（已内置 OOM 保护与 512M 内存上限）
sudo cp deploy/muse-hub.service /etc/systemd/system/muse-hub.service
sudo systemctl daemon-reload
sudo systemctl enable --now muse-hub

# 5. 配置 Nginx 反向代理 + 免费自动续期 HTTPS（参考 deploy/nginx.example.conf）
sudo cp deploy/nginx.example.conf /etc/nginx/sites-available/muse-hub
sudo ln -sf /etc/nginx/sites-available/muse-hub /etc/nginx/sites-enabled/muse-hub
sudo nginx -t && sudo systemctl reload nginx
```

> 提示：`deploy/nginx.example.conf` 仅监听 **TCP 80 / TCP 443（HTTP/2）**，不占用 UDP 443，可与同机运行的 UDP 代理服务和平共存。

---

### 方式 C：Cloudflare Pages + D1 全球云端同步中枢

免费托管一套全球任意地区秒开的云端账号库（支持查号、2FA 算码、接码链接取码、卡密录入、批量管理与三端双向同步）：

```bash
cd cloud
cp wrangler.toml.example wrangler.toml

# 1. 创建 D1 数据库并将生成的 database_id 填入 wrangler.toml
npx wrangler d1 create muse-hub-db
npx wrangler d1 execute muse-hub-db --remote --file=./schema.sql

# 2. 部署 Pages 项目并写入与服务端一致的 MUSE2API_KEY 密钥
npx wrangler pages project create muse-hub-cloud --production-branch main
npx wrangler pages secret put MUSE2API_KEY --project-name muse-hub-cloud
npx wrangler pages deploy public --project-name muse-hub-cloud --branch main
```

部署完成后，在本机与 Linux 节点的「互通/设置」中填入 Cloudflare Pages 地址与密钥并开启「自动双向同步」，即可实现三端实时数据互通。

> 本地维护者也可在 `.env` 配置 `MUSE_VPS_HOST` 后运行 `./deploy-all.sh`，一条命令同步更新本机、远程 Linux 与 Cloudflare Pages。

---

### 方式 D：Docker 一键部署

```bash
cp .env.example .env
docker compose up -d --build
```

---

## 五、OpenAI 兼容 API 接口速查

所有 `/v1/*` 接口均通过 `Authorization: Bearer <MUSE2API_KEY 或 专用子Key>` 鉴权：

| 接口路径 | 用途 | 核心特性 |
| :--- | :--- | :--- |
| `GET /v1/models` | 查询可用模型 | 返回 `muse-spark`、`muse-image`、`muse-video` 及主流模型别名映射 |
| `POST /v1/chat/completions` | 对话补全 | 支持 `stream: true` SSE 流式、多轮历史、会话亲和加速、智能额度选号 |
| `POST /v1/responses` | Responses 协议 | 直接兼容 Codex CLI 等新一代 Agent 客户端 |
| `POST /v1/images/generations` | 文生图 | 支持 `aspect_ratio`、`size`、`response_format`（`url` / `b64_json`）、`async: true` |
| `POST /v1/images/edits` | 图生图 / 多模态编辑 | 兼容 `multipart/form-data` 与 JSON，支持多图/音视频/文档参考素材 |
| `POST /v1/images/tasks` | 异步幂等生图 | 支持 `Idempotency-Key` 防重，返回 `202` 与 `task_id` |
| `POST /v1/videos` | 异步生视频 | 支持文生视频与首帧参考图生视频，轮询 `GET /v1/videos/{task_id}` |
| `GET /v1/media/{name}` | 获取生成媒体 | 返回已归档的高清图片/视频文件 |

---

## 六、环境变量配置参考

完整示例见 [.env.example](./.env.example)，核心常用配置如下：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `MUSE2API_KEY` | 首次启动自动生成 | 主管理密钥（以 `m2a_` 开头），请勿泄漏或提交至 Git |
| `MUSE2API_HOST` / `MUSE2API_PORT` | `127.0.0.1` / `18620` | 服务监听地址与端口 |
| `MUSE2API_PUBLIC_BASE` | 空（自动推断） | 对外公网 HTTPS 域名（如 `https://muse.example.com`） |
| `MUSE2API_CLOUD_URL` | 空 | macOS 桌面端一键切换远程节点的默认云端地址 |
| `MUSE2API_CHROMIUM` | 自动探测 | 指定 Chrome / Chromium 可执行文件路径（Linux 常用 `/usr/bin/chromium`） |
| `MUSE2API_CONSERVATIVE_MODE` | `1` | 低风控保守模式（不预热无头浏览器、保活不盲目唤醒 VM） |
| `MUSE2API_CONCURRENCY` | `1`（小内存建议 `1`） | 最大并发生成槽位数 |
| `MUSE2API_ESTIMATE_USAGE` | `0` | 设为 `1` 时对对话接口按字符粗估 `usage` 并附带 `X-Muse2api-Usage: estimated` |
| `MUSE_VPS_HOST` | 空 | 仅供 `deploy-all.sh` 使用的远程 Linux SSH 目标（如 `root@your-vps-ip`） |

---

## 七、多终端软件形态与 11 英寸 iPad 横竖屏适配

Muse Hub 现已覆盖 4 大原生终端形态与全平台独立 PWA，详细构建与安装命令见 [clients/README.md](./clients/README.md)：

| 终端形态 | 源码与启动方式 | 专属能力与屏幕适配 |
| :--- | :--- | :--- |
| **🍎 macOS 原生桌面版** | `desktop/`（`bash desktop/build_app.sh`） | 原生 Swift `WKWebView` + 物理隔离多号实时工作台（`⌘⇧M` / `⌘⇧A`）+ 菜单栏快控 |
| **🪟 Windows 原生桌面版** | `clients/windows/`（`start_windows.bat` / `build_windows_exe.ps1`） | Edge WebView2 原生窗口 + 系统托盘守护本地后端 + `Ctrl+` 快捷键自动适配 + 一键打包 `MuseHub.exe` |
| **📱 iPad 版（专配 11" 横竖屏）** | 原生：`clients/ipad/`（`xcodegen generate`）<br>免编译：Safari「添加到主屏幕」全屏 PWA | 专配 11 英寸横屏（`1194×834`）与竖屏（`834×1194`）：双指捏合缩放/平移、长按唤出右键菜单、软键盘自动避让、防锁屏连拍、Split View / Stage Manager 与妙控键盘 `⌘R / ⌘,` |
| **🤖 Android 平板版** | 原生：`clients/android-tablet/`（Android Studio）<br>免编译：Chrome/Edge「安装应用」PWA | 适配 10"–13" 平板横竖屏无重载旋转、Edge-to-Edge 手势条安全区、相册多选直传与成片直存 `Downloads/MuseHub` |

### macOS 原生桌面端内置多号工作台亮点

源码位于 [desktop/MuseHubApp.swift](./desktop/MuseHubApp.swift)、[desktop/MuseWorkspaceController.swift](./desktop/MuseWorkspaceController.swift) 与矢量图标生成器 [desktop/generate_icon.swift](./desktop/generate_icon.swift)，执行 `bash desktop/build_app.sh` 即可无外部依赖直接编译安装为 `/Applications/Muse Hub.app`：

- **内置「Muse 多号实时工作台」（macOS 14+ 原生多号隔离沙盒）**：
  - 左侧极简图标轨 + 可拉伸记忆宽度账号面板（272–580px，双击恢复默认）+ 右侧全幅内嵌真实 `https://muse.ai/` 网页，点任意账号 0ms 秒切；
  - 每个账号独占持久化 `WKWebsiteDataStore`，与独立 Chrome 浏览器 100% 共享指纹、时区、语言与代理路由（支持原生 SOCKS5 直通与前置二级中转），支持同沙盒 OAuth 登录弹窗与自动 Cookie 回写；
  - `⌘⇧M` / `⌘⇧A` 一键在「多号工作台」与「完整管理后台」间丝滑互切，启动按需懒加载提速 2~3 倍。
- **菜单栏 & 程序坞右键快捷操作**：一键打开最佳可用号、剪贴板免登录入库卡密、复制管理密钥与免密直达链接、生成多端扫码访问二维码（`⌘⇧Q`）、一键切换本机服务（`⌘1`）与云端节点（`⌘2`）。

---

## 八、项目目录结构、模块化架构与空壳安全说明

完整模块职责与二次开发速查见 [ARCHITECTURE.md](./ARCHITECTURE.md)：

```text
muse-hub/
├── app.py                   # FastAPI 主入口：鉴权防爆破、调度器、核心生命周期与路由挂载
├── schemas.py               # 全部 Pydantic 请求/响应模型定义（含 muse_thread_url 同对话透传）
├── prompt_builders.py       # 生图/生视频/防崩锁/首尾帧双约束与多模态提示词封装
├── routers/                 # 5 大业务域 FastAPI 路由模块（openai_gateway / accounts_admin / media_canvas / prompt_studio / sync_ops）
├── engine.py                # 无头 Chromium CDP 驱动引擎（对话 / 同线程续拍 / 生图 / 视频 / 额度解析）
├── muse_protocol.py         # Muse 原生 Noise_XX_25519_AESGCM_SHA256 + Protobuf 直连协议与纯 HTTP 查额度
├── media_continuity.py      # 离线尾帧提取、4 关键帧拉片、最高 50 段无缝合片/单镜裁剪/BGM 混音
├── prompt_director.py       # AI 导演 5 大模式、64K 长稿参数、五维优化与创作圣经记忆引擎
├── llm_providers.py         # 外部多模型 API 适配器（OpenAI / DeepSeek / Claude / Gemini / Ollama）
├── store.py / *_store.py    # 账号池、任务、画布、对话线程与 AI 导演持久化原子存储层
├── browser_profiles.py      # 独立防关联 Chrome 窗口管理 + 多语言无头智能自动登录
├── browser_fingerprint.py   # 独立 Chrome 与桌面工作台共享的唯一确定性指纹生成器
├── desktop_workspace.py     # macOS 多号工作台后端隔离会话与托管代理中继
├── card_parser.py / vault_crypto.py / config.py / proxy.py
├── web/                     # 零构建响应式前端（含 canvas_batch.js / platform.js / responsive.css / sw.js）
├── desktop/                 # macOS 原生 Swift 客户端（MuseHubApp.swift + MuseWorkspaceController.swift）
├── clients/                 # 多端原生客户端（windows/ Edge WebView2 · ipad/ 11" SwiftUI · android-tablet/ Kotlin）
├── cloud/                   # Cloudflare Pages Functions + D1 云端同步版本（由 bash cloud/sync_web.sh 同步）
├── .github/                 # GitHub Actions 自动化 CI 检查 + Issue / PR 模板
├── deploy/                  # Linux systemd 服务与 Nginx HTTP/2 反向代理模板
├── docs/screenshots/        # 脱敏演示截图（零个人隐私数据）
├── ARCHITECTURE.md          # 开发者架构与扩展地图
├── CHANGELOG.md             # 完整版本更新日志
├── start.sh                 # 本地一键启停管理脚本
└── deploy-all.sh            # 本机 + Linux 服务器 + Cloudflare 三端一键同步发布脚本
```

### 空壳仓库与安全承诺

本仓库为**纯净空壳源码模板**：
- `.gitignore` 已强制隔离 `.env`、`data/*`、`*.musevault`、`cloud/wrangler.toml`、`cloud/.wrangler/`、`dist/` 与所有日志及浏览器缓存目录；
- 部署前请务必修改 `.env` 中的随机高强度 `MUSE2API_KEY`，对外提供 API 给第三方客户端时强烈建议在后台签发独立的 **专用 API 子 Key**。

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源，仅供个人学习与技术研究使用。
