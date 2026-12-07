## 变更摘要

请简述本次 PR 解决的问题或新增的功能：

- 

## 涉及模块

- [ ] 后端路由与核心引擎 (`app.py` / `routers/` / `engine.py`)
- [ ] 前端画布与 AI 导演 (`web/js/` / `web/css/`)
- [ ] 多终端客户端 (`desktop/` / `clients/`)
- [ ] 云端镜像与部署 (`cloud/` / `deploy-all.sh`)
- [ ] 文档与测试 (`README.md` / `ARCHITECTURE.md` / `tests/`)

## 提交前自查清单

- [ ] 若修改了 `web/`，已执行 `bash cloud/sync_web.sh` 同步至 `cloud/public/`
- [ ] 已确认不包含任何真实邮箱、Cookie、API Key、代理密码或真实公网 IP
- [ ] 已通过本地 `pytest` 与前端 JS 语法检查 (`node --check`)
