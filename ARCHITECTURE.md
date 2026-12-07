# Muse Hub 开发者代码架构与扩展地图（ARCHITECTURE）

本文件用于帮助开发者在 **10 秒内定位任何功能所在的模块**，并说明如何在不影响现有运行与测试的前提下安全新增或修改功能。

---

## 一、功能 → 文件位置速查表

| 你想改什么功能？ | 后端文件 | 前端文件 |
|---|---|---|
| **OpenAI 兼容 API（生图 / 生视频 / 对话 / Responses）** | `routers/openai_gateway.py`、`schemas.py`、`prompt_builders.py` | `web/js/dashboard.js` |
| **Muse 提示词封装、防变形锁、首尾帧双约束** | `prompt_builders.py` | `web/js/canvas.js`、`web/js/canvas_actions.js` |
| **视频续拍、离线抽帧、拉片拆镜、50段合片/BGM/淡入淡出** | `media_continuity.py`、`routers/media_canvas.py` | `web/js/canvas_studio.js` |
| **画布视口、节点卡片、标号/自定义命名、右键菜单、视觉锚点** | `canvas_store.py`、`routers/media_canvas.py` | `web/js/canvas.js`、`web/js/canvas_actions.js`、`web/css/canvas.css` |
| **画布一键串行连拍成片、可视化合片时间轴弹窗、自动排版** | `routers/media_canvas.py` | `web/js/canvas_studio.js` |
| **AI 导演对话、场景套组、自定义字数、增强开关、记忆圣经** | `prompt_director.py`、`prompt_studio_store.py`、`routers/prompt_studio.py` | `web/js/prompt_studio.js`、`web/css/prompt_studio.css` |
| **AI 导演五维优化、外部多模型 API 供应商管理与测速** | `llm_providers.py`、`routers/prompt_studio.py` | `web/js/prompt_studio_tools.js` |
| **账号池列表、导入导出、批量操作、2FA/凭证/额度** | `store.py`、`card_parser.py`、`routers/accounts_admin.py` | `web/js/accounts.js`、`web/js/import.js` |
| **独立浏览器隔离、指纹、代理测速、无头自动登录、防封审计** | `browser_profiles.py`、`browser_fingerprint.py`、`proxy.py`、`routers/accounts_admin.py` | `web/js/accounts_ops.js` |
| **Muse 底层协议、会话续签、额度查询、防并发锁** | `engine.py`、`muse_protocol.py`、`app.py` | `web/js/workspace.js` |
| **跨端双向同步、Cookie 保活、每日巡检、在线更新/Git 推送** | `routers/sync_ops.py`、`app.py` | `web/js/settings.js` |
| **全自动同对话制片台（AI 拆镜 / 尾帧顺延 / 自动合片）** | `routers/prompt_studio.py`（`/admin/canvas/parse-script`）、`engine.py`、`routers/openai_gateway.py` | `web/js/canvas_batch.js` |
| **多终端自适应（Win / iPad 11" 横竖屏 / 安卓平板 / PWA）** | `routers/sync_ops.py`（`/manifest.json`、`/sw.js`） | `web/js/platform.js`、`web/css/responsive.css`、`web/sw.js`、`clients/` |
| **macOS 原生桌面端（多号独立 WKWebView + 被动额度同步）** | `desktop_workspace.py` | `desktop/MuseHubApp.swift`、`desktop/MuseWorkspaceController.swift` |
| **Cloudflare Pages 云端前端与反向代理函数** | `cloud/functions/admin/[[path]].js` | `cloud/public/`（由 `bash cloud/sync_web.sh` 同步） |

---

## 二、后端分层架构（Python / FastAPI）

```text
app.py                  ← 启动入口（uvicorn app:app）、鉴权、全局统计、核心调度器、生命周期钩子
├── schemas.py          ← 全部 Pydantic 请求模型（ImageRequest / VideoRequest / ChatRequest 等）
├── prompt_builders.py  ← 生图/生视频/对话/工具调用提示词组装与 Muse 一致性硬约束
├── routers/            ← 5 个按业务域拆分的 FastAPI APIRouter
│   ├── _core.py        ← 动态核心代理 `core`（零循环导入 + 100% 兼容测试 monkeypatch）
│   ├── __init__.py     ← `mount_all_routers(app_module)` 统一挂载与向后兼容导出
│   ├── openai_gateway.py   ← /healthz、/v1/*、/admin/generation-queue
│   ├── accounts_admin.py   ← /admin/accounts/*、代理、浏览器、自动登录、防封、备份、额度、扩展
│   ├── media_canvas.py     ← /admin/media/*、/admin/canvases/*、/admin/tasks/*、/admin/threads/*
│   ├── prompt_studio.py    ← /admin/llm/*、/admin/prompt-studio/*、/admin/canvas/enhance-prompt
│   └── sync_ops.py         ← /static/*、/、/admin、同步、保活续期、网络模式、在线更新
├── engine.py / muse_protocol.py      ← Muse 浏览器与原生协议执行引擎
├── media_continuity.py / thumbnails.py ← 离线抽帧、拉片、合片/BGM（macOS AVFoundation + ffmpeg）
├── prompt_director.py / llm_providers.py ← AI 导演提示词引擎与外部大模型适配器
└── store.py / canvas_store.py / thread_store.py / prompt_studio_store.py ← 原子 JSON 持久化层
```

### 如何新增一个后端接口？
1. 若需要新的请求结构，在 `schemas.py` 中新增 `BaseModel` 并加入 `__all__`；
2. 打开对应的业务路由文件（如画布/媒体相关进 `routers/media_canvas.py`），直接写 `@router.post("/admin/...")`；
3. 访问全局单例（如 `store`、`CFG`、`engine`、`auth`、`api_auth`）统一通过 `core.store`、`core.CFG`、`Depends(core.auth)`；
4. 若新增了全新的独立 `.py` 文件，记得同步加入 [Dockerfile](file:///Users/zps/.gemini/antigravity/scratch/muse-hub/Dockerfile) 的 `COPY` 行与 `app.py` 的 `TRACKED_REPO_PATHS`。

---

## 三、前端模块化架构（零构建原生 JS）

前端不依赖 Webpack/Vite，采用 `<script defer>` 按确定顺序加载，大型模块通过 `Object.assign()` 按职责拆分，**所有全局命名空间（`Canvas`、`PromptStudio`、`Accounts`）和 HTML 事件调用保持不变**：

```text
web/index.html (主控制台入口)
├── web/js/core.js                 ← 全局状态 State、api() 封装、toast、模态框、命令面板
├── web/js/platform.js             ← 终端与横竖屏感知（iPad 11"/安卓平板/Win）、软键盘避让、PWA 注册
├── web/js/dashboard.js            ← API 网关概览、一键测通、Playground 调试台
├── web/js/accounts.js             ← 账号池列表、筛选、批量操作、卡片与凭证
│   └── web/js/accounts_ops.js     ← 独立浏览器、代理池测速、防封审计、环境与备份弹窗
├── web/js/import.js               ← 批量账号导入与卡片解析
├── web/js/tasks.js / media.js     ← 任务历史与媒体库管理页
├── web/js/canvas.js               ← 画布核心：视口投影、节点/边渲染、标号命名、防雷体检、锚点栏
│   ├── web/js/canvas_actions.js   ← 任务派发/轮询、Muse 续接、标号编辑、抽帧/修尾帧、导演联动
│   ├── web/js/canvas_studio.js    ← 串行自动连拍、可视化合片时间轴弹窗（含单镜裁剪）、拉片拆镜、排版
│   └── web/js/canvas_batch.js     ← 批量分镜制片台（多镜脚本解析、统一尾巴、分批多号并发、续拍合片）
├── web/js/prompt_studio.js        ← AI 导演抽屉、会话管理、高级参数/场景预设/字数控制、流式卡片
│   └── web/js/prompt_studio_tools.js ← 五维诊断优化、创作圣经压缩、外部多模型 API 供应商管理
└── web/js/settings.js / app.js    ← 系统设置、同步/更新与应用启动引导
```

### 修改前端后的必做两步
1. 递增 [web/index.html](file:///Users/zps/.gemini/antigravity/scratch/muse-hub/web/index.html) 里的 `?v=XX` 资源版本号，防止浏览器与桌面端缓存旧脚本；
2. 运行 `bash cloud/sync_web.sh` 将 `web/` 完整同步至 `cloud/public/`。

---

## 四、测试、运行与发布命令速查

- **本地开发启动**：`bash start.sh` 或 `.venv/bin/python -m uvicorn app:app --host 127.0.0.1 --port 18620`
- **运行单元测试**：`.venv/bin/pytest`（`pytest.ini` 已自动跳过 4 个需手动传参的独立浏览器端到端 CLI 脚本）
- **同步云端前端镜像**：`bash cloud/sync_web.sh`
- **重新打包 macOS 桌面应用**：`bash desktop/build_app.sh`
- **Docker 容器构建**：`docker compose up -d --build`
