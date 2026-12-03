# 云服务器 / Linux 节点一键接入指南

当云端 Cloudflare 主账号库（`https://<your-domain>` 或 `https://<your-project>.pages.dev`）上线后，在 Linux 云服务器上运行完整版 `Muse Hub`，即可负责**无头自动登录、查询每周剩余与额外额度、提供 7×24 OpenAI 兼容网关**，并与云端及 Mac 桌面端自动双向同步：

## 1. 在 Linux / Ubuntu / Debian 上部署 Muse Hub

```bash
# 安装基础依赖（若已安装可跳过）
sudo apt update && sudo apt install -y python3 python3-venv chromium

# 克隆仓库并安装依赖
git clone https://github.com/<your-username>/muse-hub.git ~/muse-hub
cd ~/muse-hub
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 启动本地服务（默认端口 18620）
./start.sh
```

## 2. 配置自动双向同步到云端

打开管理面板切到「**互通 / 设置**」：
1. 在「远程 Muse Hub 节点地址」填入：`https://<your-domain>`（或 `https://<your-project>.pages.dev`）
2. 在「远程管理密钥」填入你的 `MUSE2API_KEY`
3. 勾选「**每次新增、编辑或删除账号后，后台自动双向同步到远程节点**」
4. 点「**保存同步配置**」→「**立即双向同步**」

此后：
- 云端网页 / 手机 / Mac 软件新增的账号会自动同步到云端服务器；
- 在服务器上自动登录抓到的 Cookie 和查到的「每周剩余 / 额外使用额度」会自动回传到全端。
