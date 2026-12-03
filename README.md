<div align="center">

<img src="./desktop/AppIcon-1024.png" width="128" height="128" alt="Muse Hub Icon" />

# Muse Hub

**全链路多账号防关联管理中心 · 多语言智能自动登录 · OpenAI 兼容多模态 API 网关 · 跨端实时同步平台**

[![Version](https://img.shields.io/badge/version-2.0.0-2563eb.svg)](#)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776ab.svg)](#)
[![macOS App](https://img.shields.io/badge/macOS-Native%20App-0ea5a5.svg)](#七macos-原生桌面端软件)
[![Cloudflare](https://img.shields.io/badge/Cloudflare-Pages%20%2B%20D1-f38020.svg)](#方式-ccloudflare-pages--d1-全球云端同步中枢)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

*一套代码覆盖 **macOS 原生桌面软件**、**Linux 7×24 云端服务器** 与 **Cloudflare 全球边缘网页**，专为多账号隔离运营、高效取码登录、防封护盾与 OpenAI 兼容多模态调用而生。*

</div>

---

## 目录

- [一、界面预览](#一界面预览)
- [二、系统架构与三端互通](#二系统架构与三端互通)
- [三、完整功能全景](#三完整功能全景)
  - [1. 多账号保险库与免登录建档](#1-多账号保险库与免登录建档)
  - [2. 独立防关联浏览器、指纹隔离与多号共用代理](#2-独立防关联浏览器指纹隔离与多号共用代理)
  - [3. 多语言智能无头自动登录引擎](#3-多语言智能无头自动登录引擎)
  - [4. 全链路防封护盾与智能调度路由](#4-全链路防封护盾与智能调度路由)
  - [5. OpenAI 兼容多模态 API 网关与在线调试台](#5-openai-兼容多模态-api-网关与在线调试台)
  - [6. 任务队列与专业媒体资产库](#6-任务队列与专业媒体资产库)
  - [7. 定时错峰巡检与手机告警推送](#7-定时错峰巡检与手机告警推送)
  - [8. 安全体系、加密备份与权限隔离](#8-安全体系加密备份与权限隔离)
- [四、快速部署指南](#四快速部署指南)
  - [方式 A：macOS 本地运行 + 编译原生桌面软件](#方式-amacos-本地运行--编译原生桌面软件)
  - [方式 B：Linux 云服务器 7×24 完整部署（含 HTTPS）](#方式-blinux-云服务器-724-完整部署含-https)
  - [方式 C：Cloudflare Pages + D1 全球云端同步中枢](#方式-ccloudflare-pages--d1-全球云端同步中枢)
  - [方式 D：Docker 一键部署](#方式-ddocker-一键部署)
- [五、OpenAI 兼容 API 接口速查](#五openai-兼容-api-接口速查)
- [六、环境变量配置参考](#六环境变量配置参考)
- [七、macOS 原生桌面端软件](#七macos-原生桌面端软件)
- [八、项目目录结构与空壳安全说明](#八项目目录结构与空壳安全说明)

---

## 一、界面预览

> 下方全部截图均使用隔离脱敏演示数据渲染，展示真实界面布局与核心交互。

### 1. 账号库总览与底部悬浮 Dock 导航
居中自适应卡片网格搭配底部毛玻璃悬浮 Dock 导航栏，不遮挡两侧内容；支持按地区、分组标签、代理状态、待登录状态实时筛选，单卡片直接完成复制邮箱/密码、按需算 2FA 码、一键收码、查额度与一键拉起独立防关联浏览器。

![Muse Hub 账号库总览](./docs/screenshots/vault-overview.png)

### 2. 多账号共用独立代理与连通性预检
支持任意勾选多个账号统一绑定同一个独立代理节点（HTTP / SOCKS5 含账密），支持一键复用其他账号已保存的代理并自动安全继承密码、先测出口 IP 与国家地区再一键下发，也支持批量 1 对 1 分配与批量移除代理。

![多账号共用独立代理](./docs/screenshots/shared-proxy.png)

### 3. OpenAI 兼容多模态 API 网关与在线调试台
实时展示可用账号数、API 调用统计、任务队列与媒体资产，内置一键接入代码生成（curl / Python SDK / Node.js / Codex & Cherry Studio）以及流式对话 / 生图 / 视频在线调试台。

![OpenAI 兼容 API 网关](./docs/screenshots/gateway-overview.png)

---

## 二、系统架构与三端互通

Muse Hub 支持单机运行，也支持将 **本机 Mac 桌面端**、**Linux 24h 云服务器** 与 **Cloudflare Pages + D1** 组成三端实时互通架构：

```mermaid
flowchart LR
    A["Mac 桌面端 Muse Hub.app<br/>独立防关联 Chrome 窗口 + 菜单栏快控"] <-->|字段级双向增量同步| C["Cloudflare Pages + D1<br/>全球 7×24 云端账号库 / 2FA / 接码"]
    B["Linux 云服务器 (HTTPS)<br/>7×24 API 网关 + 无头自动登录 + 定时巡检"] <-->|字段级双向增量同步| C
    D["手机 / 平板 / 任意浏览器<br/>扫码免密直达 + PWA 响应式管理台"] --> B
    D --> C
    E["AI 客户端<br/>Codex / Cherry Studio / Cursor / Open WebUI"] -->|Bearer 专用子 Key /v1/*| B
    B -->|异常 / 低额度 / 巡检日报| F["手机告警推送<br/>Bark / Telegram / 飞书 / 企微"]
```

- **三端数据无损互通**：完整同步账号基础信息、凭据、最新 Cookie、`allow_api`（仅手工自用）、`first_login_at`（养号期）、`fingerprint`（固定指纹）、`tags`（分组标签）、风控冷却状态与操作事件。
- **独立额度与幂等合并**：额度（`quota`）严格按 `checked_at` 取最新值，修改备注绝不覆盖新查出的额度；合并后保持 `updated_at` 幂等，不触发多端循环刷盘。

---

## 三、完整功能全景

### 1. 多账号保险库与免登录建档

- **底部悬浮 Dock 导航 + 居中全宽视图**：采用 macOS 风格毛玻璃底部悬浮 Dock 导航栏（桌面端居中悬浮、移动端自适应底部安全区标签栏），彻底释放左右视野、绝不遮挡账号卡片，支持明暗主题与 6 套精选配色。
- **极速免登录粘贴入库**：顶部常驻粘贴条，支持直接粘贴、一键读取剪贴板或拖入 `.txt` 文件；自动去噪剥离冗余教程文本，智能识别以下全部格式并自动去重：
  - `邮箱----密码----2FA密钥----说明`
  - `邮箱----接码链接`（含各类 IMAP / HTTP 接码 API 链接）
  - 混合多条挤在一行、JSON 导出备份、标准 Cookie 文本 / cURL 命令等
- **按需静态 2FA 算码**：默认静止不耗资源，点击「生成 2FA」才计算 6 位动态码并显示倒计时进度条，到期自动归静，一键点击复制。
- **接码链接一键取码**：后端代理请求接码 API，自动从 JSON / HTML / 邮件正文中精准提取 6 位验证码，支持一键复制与展开原文预览。
- **视图、搜索与分组管理**：
  - 支持 **卡片视图 / 紧凑列表** 双模式，支持按置顶、运行中、本周余量降序、临期时间、最近添加排序；
  - 支持按邮箱、备注、指纹 ID、地区节点、`#分组标签` 即时检索（快捷键 `/`）；
  - 支持 **收藏置顶 (`★`)**、**卡片色标**、**隐私防窥遮罩**（快捷键 `L`，一键模糊敏感邮箱与备注，悬停临时可见）；
  - 支持 **多选批量工具栏**：一键批量自动登录、批量查额度、**多号共用同一独立代理**、批量 1 对 1 绑代理、批量设「仅手工自用 / 允许 API」、批量加/清标签、批量解冷却、批量设备注与地区节点、批量导出选中卡密、批量删除。
- **真实会话有效期展示**：清晰区分 **主会话有效期（`hatch_sess`，约 30 天）** 与 **工作区令牌自动续签周期（`hatch_vml`，约 48 小时）**，避免误解。

---

### 2. 独立防关联浏览器、指纹隔离与多号共用代理

专为多账号手工使用与灵活代理编排场景设计，做到**每个账号拥有完全独立的浏览器宇宙**：

- **物理存储隔离**：每个账号独享专属 Chrome `user-data-dir` 目录（`data/chrome-profiles/<account_id>`），Cookies、LocalStorage、IndexedDB、缓存、历史记录彻底分离；禁用系统钥匙串与账号同步，杜绝跨窗口串号。
- **确定性独立设备指纹（`FP-XXXXXX`）**：每个账号首次建档时生成固定持久化指纹并支持一键重生成：
  - 独立 User-Agent、屏幕/窗口分辨率、CPU 核心数（`hardwareConcurrency`）、设备内存（`deviceMemory`）；
  - 与账号建议地区自动对齐的时区（`Emulation.setTimezoneOverride`）与语言（`locale`）；
  - 独立 WebGL Vendor / Renderer、Canvas 2D / AudioContext / `getClientRects` 微扰动、MediaDevices 虚拟哈希隔离；
  - 双层防 WebRTC 本地 IP 泄露（Chrome CLI `--force-webrtc-ip-handling-policy=disable_non_proxied_udp` + JS 层守卫）。
- **新标签页防串号守护 + 顶部身份徽章**：后台自动监控同一窗口内新开的标签页并补注同一套指纹；网页顶部显示可折叠的专属身份色条（账号名 + `FP-XXXXXX` + 节点地区 + 代理状态），一眼防混用。
- **灵活的独立代理编排（单号独立 / 多号共用 / 批量 1 对 1）**：
  - **多账号共用同一个独立代理**：支持从顶部「🌐 共用代理」、批量栏「🌐 共用同一代理」或单账号代理弹窗「🌐 多号共用…」进入，自由勾选任意多个账号（支持按邮箱/备注/地区筛选及「仅待登录 / 仅未绑代理」快选）统一绑定至同一条 HTTP / SOCKS5（含账密）代理；支持**一键复用其他账号已有代理并自动后端继承密码**，下发前可先一键实测出口 IP 与归属国家；
  - **1 对 1 独立绑定 & Clash 多端口分流**：支持单号独立绑定代理，也内置 **批量 1 对 1 代理分配器** 与 **Clash / Mihomo 多端口分流配置生成器**，并支持批量移除代理；
  - **出口地区校验**：自动探测代理真实出口 IP 与国家代码，自动预警「代理出口地区 ≠ 账号建议节点」，失败绝不回退直连。
- **开窗前防关联预检**：打开独立浏览器前自动检测是否存在「共用同一代理 / 共用本机直连 IP」的多开冲突、跨区代理或冷却状态，弹出风险提示并可一键关闭冲突窗口。
- **一键打开最佳可用号**：自动挑选本周余量最高、健康、未开启且不与当前运行窗口冲突 IP 的最佳账号直接拉起。
- **环境体检与一键重置**：可查看每个账号的指纹详情、本地缓存体积与最近 15 条风控/操作事件流水，支持一键清空缓存目录并重生成全新指纹。

---

### 3. 多语言智能无头自动登录引擎

针对 **云端无桌面 Linux 服务器** 与 **本机后台批量洗号** 场景深度优化：

- **React 水合等待 + 异步提交解锁**：自动等待 `muse.ai` Next.js/React 完成水合后再填表，严格锁定表单内 `form button[type="submit"]` 并等待其异步解除 `disabled` 状态，避免 SSR 阶段填表丢失或误点导航栏按钮。
- **全多语言识别与隐藏式 OTP 适配**：全面适配 **简体中文 / 英文 / 日语（`ログイン` / `次へ` / `パスワードを使用` / `認証アプリ`）/ 韩语** 界面；原生兼容 `1px × 1px` 隐藏式 `input[autocomplete="one-time-code"]`（`input-otp` 组件）聚焦与 CDP `Input.insertText` + React 受控值校验兜底。
- **三种登录路径智能分流**：
  1. **🔑 密码 + 2FA 模式**：自动填邮箱提交 → 自动识别默认邮箱码页并点击「使用密码 / `パスワードを使用` / `Use password`」→ 自动填密码提交 → 自动识别 **2FA 方式单选组**（如 `MuseAuth (認証アプリ)`）并确认进入动态码页 → 实时计算 6 位 TOTP（自动规避最后 4 秒临界过期）→ 自动处理「信任此设备」确认 → 抓回 `hatch_sess` 入库并刷新初始额度。
  2. **📧 邮箱接码自动取码模式**：启动前先通过代理/直连记录接码链接的历史旧码基线 → 填邮箱触发发码 → 轮询接码链接仅抓取**新到达的 6 位验证码**自动填入提交（SOCKS5 / 账密代理全兼容）。
  3. **✉️ 纯邮箱人机协同模式（无密码无接码链接）**：无头浏览器自动帮填邮箱并触发发码后，进度弹窗自动弹出 **「请输入邮箱收到的 6 位验证码」** 输入框，填完回车即可自动续完登录。
- **快速报错反馈与模式一键切换**：遇到密码或验证码错误即时提取页面 `[role="alert"]` 提示并终止等待；失败后弹窗支持一键「改用密码 / 改用验证码模式重试」；批量自动登录采用 6～12 秒随机间隔低风控顺序执行。

---

### 4. 全链路防封护盾与智能调度路由

同时保护 **手工主力账号** 与 **API 自动化号池**：

- **智能额度感知路由（Quota-Aware Routing）**：API 轮转自动解析每个账号的每周已用占比与周重置日期，**优先消耗「周限额未满且距离周重置更近、剩余比例更高」的健康账号**，最大化利用每周重置免费额度、尽量保留从不过期的额外额度。
- **会话亲和加速（Sticky Session）**：同会话在默认 600 秒窗口内优先复用同一已唤醒 VM 的健康账号，大幅降低首字延迟并使单号请求轨迹贴近真人连续对话。
- **主力号 API 隔离（`🛡 仅手工自用`）**：单号一键开关 `allow_api`，将高价值主力号完全移出 API 轮转池，仅用于独立浏览器手工操作。
- **窗口互斥保护**：当某账号正打开可见独立 Chrome 窗口时，API 调度器自动跳过该账号，杜绝同一账号两端并发操作。
- **24 小时养号期保护**：新登录不足 24 小时的账号标记 `🌱 养号期`，在池内有老号时优先避开自动 API 轮转。
- **拟人节奏与频控熔断**：
  - 同账号连续 API 请求强制施加随机冷却延迟（默认 3～6 秒）；
  - 支持设置单号每小时最大调用次数上限（默认 30 次/小时）；
  - 连续报错达到阈值自动触发熔断冷却（默认 30 分钟），冷却期内自动摘除调度并支持手动一键解冻。
- **全库防封体检（0～100 分评分）与内置 Muse 封号手册**：
  - 一键扫描全库同 IP 关联风险、单代理高密度池子聚集（≥ 8 个号）、跨区代理、未隔离主力号、冷却异常与高风险多开组合，逐条给出整改建议；
  - 内置 **「📖 Muse 封号全原因与防封手册」**，系统梳理 IP 污染与登录速率、指纹/时区冲突、关闭「自动批准 Skill」与电商越权墙、24～48h 养号期、年龄验证黑卡与跨号支付连坐、自拍视频验证申诉避坑、接码/邀请码连坐等 7 大封控诱因与 10 条保号铁律；
  - 在 **批量自动登录（> 5 个）** 与 **多号共用同一独立代理（> 5 个）** 等高风险操作节点实时弹出防封提醒，降低误操作封号风险。

---

### 5. OpenAI 兼容多模态 API 网关与在线调试台

- **完整 OpenAI 协议兼容**：可直接接入 **Codex CLI、Cherry Studio、Cursor、Open WebUI、LobeChat、Cline、Python/Node OpenAI SDK**：
  - `POST /v1/chat/completions`（支持真流式 SSE 吐字、平滑微流式、非流式、多轮历史、可选 `stream_options.include_usage` 估算用量）
  - `POST /v1/responses`（兼容 Codex CLI Responses 协议）
  - `POST /v1/images/generations`（同步 / 异步文生图、多画幅比例控制、URL / Base64 返回）
  - `POST /v1/images/edits`（图生图与多模态编辑，支持 `multipart/form-data` 与 JSON，支持最多多张图片 / 视频 / 音频 / 文档混合参考素材）
  - `POST /v1/images/tasks` & `GET /v1/images/tasks/{id}`（带 `Idempotency-Key` 幂等保护的异步生图）
  - `POST /v1/videos` & `GET /v1/videos/{id}`（文生视频 / 首帧图生视频 / 过载自动双号竞速对冲）
  - `GET /v1/models` & `GET /v1/media/{name}`
- **内置多模态在线调试台（Playground）**：直接在网页测试流式对话、上传参考图生图/编辑、上传首帧图生视频，实时进度条与成品预览。
- **一键接入代码生成器**：自动填充当前域名与密钥，一键复制 **curl / Python SDK / Node.js / Codex & Cherry Studio** 配置模板。
- **实时 API 遥测与调用流水**：实时统计总调用数、成功率、平均耗时与最近 40 条请求流水（端点、模型、真实执行账号、耗时与状态）。

---

### 6. 任务队列与专业媒体资产库

- **任务中心**：活动任务自动 3 秒轮询刷新进度条，支持状态/类型筛选、关键词搜索、失败任务 **一键重试**、详情弹窗查看完整参数与耗时、以及安全范围清理（仅清已结束 / 仅清失败 / 清空全部）。
- **媒体库**：自动归档所有生成的图片与视频（含自动视频缩略图），支持专业全屏键盘灯箱（`←`/`→`/`Esc`）、搜索与排序、多选 **一键打包 ZIP 下载**、批量删除，以及 **一键将成品图送回调试台作为图生图或视频首帧参考图**。

---

### 7. 定时错峰巡检与手机告警推送

- **多通道手机推送**：支持 **iOS Bark**、**Telegram Bot**、**飞书 / 企业微信 / 钉钉自定义 JSON Webhook**，内置一键测试推送与同类告警 30 分钟防刷屏去重。
- **自动异常告警**：当账号 API 会话失效、连续报错触发熔断冷却、或健康可用账号数跌破设定阈值时立即推送通知。
- **每日定时低频错峰巡检**：设定每日触发小时与账号间隔（默认 25 秒/号），在云端低风控逐个续签临期会话并更新每周/额外额度，完成后自动发送巡检日报。

---

### 8. 安全体系、加密备份与权限隔离

- **双层密钥权限隔离**：
  - **主管理密钥（`MUSE2API_KEY`）**：拥有完整管理后台与 API 权限；
  - **专用 API 子 Key（`m2a_sub_...`）**：仅允许调用 `/v1/*` 接口，**禁止访问 `/admin/*` 及任何账号密码/2FA 数据**，支持记录调用次数与随时单独吊销。
- **公网防爆破安全加固**：全站鉴权使用 `hmac.compare_digest` 恒定时间比对，内置单真实 IP 防爆破限流（15 分钟内连续 8 次认证失败自动封锁 15 分钟返回 HTTP 429）。
- **认证加密保险库备份（`.musevault`）**：使用 **PBKDF2-HMAC-SHA256 + SHA256-CTR + HMAC-SHA256 防篡改认证加密**，自定义口令导出/解密还原完整账号库，适合安全存网盘或 U 盘。
- **每日 7 天自动滚动快照**：账号发生变更时每天自动留存 1 份 `0600` 权限本地快照（保留最近 7 天），支持随时手动拍快照与一键增量回滚合并。
- **前后端体验细节**：后台标签页自动暂停轮询省电省内存、切回前台立即刷新；移动端底部安全区导航与 PWA 全屏适配。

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

## 七、macOS 原生桌面端软件

源码位于 [desktop/MuseHubApp.swift](./desktop/MuseHubApp.swift) 与矢量图标生成器 [desktop/generate_icon.swift](./desktop/generate_icon.swift)，执行 `bash desktop/build_app.sh` 即可无外部依赖直接编译安装为 `/Applications/Muse Hub.app`：

- **原生高清 Squircle 应用图标**：严格遵循 Apple macOS 规范自动生成全 10 套 Retina `.icns` 尺寸；
- **自适应菜单栏矢量模板图标**：完美匹配深浅色菜单栏，实时显示当前运行中的独立浏览器窗口数量；
- **菜单栏 & 程序坞右键快捷操作**：
  - ⚡ 一键打开最佳可用号 / 切换前台 / 关闭全部独立窗口
  - 📋 从剪贴板一键免登录入库卡密
  - 🔑 一键复制管理密钥 & 🔗 一键复制免密直达链接（存书签永久免登）
  - 📱 生成多端扫码访问二维码（`⌘⇧Q`）
  - 🔄 一键切换本机服务（`⌘1`）与云端节点（`⌘2`）
  - 🖥 原生全屏（`⌘F`）、页面缩放（`⌘+`/`⌘-`/`⌘0`）与启动磨砂加载过渡

---

## 八、项目目录结构与空壳安全说明

```text
muse-hub/
├── app.py                   # FastAPI 主应用：OpenAI 兼容网关、管理接口、共用代理编排、鉴权防爆破、告警巡检
├── engine.py                # 无头 Chromium CDP 驱动引擎（对话 / 生图 / 视频 / 额度解析 / 会话续签）
├── store.py                 # 账号池与任务原子存储、智能额度路由、防封配置、双向增量合并、7 天快照
├── browser_profiles.py      # 独立防关联 Chrome 窗口管理 + 多语言无头智能自动登录状态机
├── browser_fingerprint.py   # 确定性硬件/WebGL/Canvas/Audio/WebRTC 指纹生成器与 CDP 注入器
├── card_parser.py           # 多格式混合卡密解析去噪、TOTP 2FA 算法与接码验证码提取器
├── vault_crypto.py          # PBKDF2-HMAC-SHA256 + HMAC 认证加密保险库（.musevault）
├── config.py / proxy.py     # 环境变量配置自动探测与本地代理认证中继
├── web/                     # 底部悬浮 Dock 响应式前端管理面板（明暗主题、多配色、移动端 PWA）
├── cloud/                   # Cloudflare Pages Functions + D1 云端同步版本与部署模板
├── desktop/                 # macOS 原生 App（Swift AppKit + WKWebView + CoreGraphics 图标生成器）
├── deploy/                  # Linux systemd 服务与 Nginx 纯 TCP 443 HTTP/2 反向代理模板
├── docs/screenshots/        # 脱敏演示截图（零个人隐私数据）
├── tools/ & extension/      # 油猴脚本与浏览器 Cookie 辅助工具
├── data/                    # 运行时数据目录（仓库仅含 .gitkeep 与脱敏示例文件）
├── start.sh                 # 本地一键启停管理脚本
└── deploy-all.sh            # 本机 + Linux 服务器 + Cloudflare 三端同步发布脚本
```

### 空壳仓库与安全承诺

本仓库为**纯净空壳源码模板**：
- `.gitignore` 已强制隔离 `.env`、`data/*`、`*.musevault`、`cloud/wrangler.toml`、`cloud/.wrangler/`、`dist/` 与所有日志及浏览器缓存目录；
- 部署前请务必修改 `.env` 中的随机高强度 `MUSE2API_KEY`，对外提供 API 给第三方客户端时强烈建议在后台签发独立的 **专用 API 子 Key**。

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源，仅供个人学习与技术研究使用。
