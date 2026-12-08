#!/usr/bin/env bash
# 一键三端同步发布脚本：本机服务 + 远程 Linux 服务器 (通过 .env 的 MUSE_VPS_HOST 指定) + Cloudflare Pages
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$ROOT/.env" ]; then
  # 仅读取部署相关变量，避免打印敏感凭据
  _vps_from_env="$(grep '^MUSE_VPS_HOST=' "$ROOT/.env" | head -n 1 | cut -d= -f2- | tr -d "\"'\r\n" || true)"
  _dir_from_env="$(grep '^MUSE_VPS_DIR=' "$ROOT/.env" | head -n 1 | cut -d= -f2- | tr -d "\"'\r\n" || true)"
  _cf_proj_from_env="$(grep '^MUSE_CF_PAGES_PROJECT=' "$ROOT/.env" | head -n 1 | cut -d= -f2- | tr -d "\"'\r\n" || true)"
fi
VPS_HOST="${MUSE_VPS_HOST:-${_vps_from_env:-}}"
VPS_DIR="${MUSE_VPS_DIR:-${_dir_from_env:-/opt/muse-hub}}"
CF_PROJECT="${MUSE_CF_PAGES_PROJECT:-${_cf_proj_from_env:-muse-hub-cloud}}"

echo "==> [1/4] 同步前端静态资源到 cloud/public/"
cp -f "$ROOT/web/index.html" "$ROOT/cloud/public/index.html"
cp -f "$ROOT/web/workspace.html" "$ROOT/cloud/public/workspace.html"
cp -f "$ROOT/web/manifest.json" "$ROOT/cloud/public/manifest.json"
cp -f "$ROOT/web/sw.js" "$ROOT/cloud/public/sw.js"
mkdir -p "$ROOT/cloud/public/static/css" "$ROOT/cloud/public/static/js"
cp -f "$ROOT/web/icon.svg" "$ROOT/cloud/public/static/icon.svg"
cp -f "$ROOT/web/css/"*.css "$ROOT/cloud/public/static/css/"
cp -f "$ROOT/web/js/"*.js "$ROOT/cloud/public/static/js/"

echo "==> [2/4] 重启本机 Muse Hub 服务"
"$ROOT/start.sh" restart

if [ -n "$VPS_HOST" ]; then
  echo "==> [3/4] 同步核心代码到远程服务器 ($VPS_HOST:$VPS_DIR) 并重启 muse-hub.service"
  COPYFILE_DISABLE=1 tar -C "$ROOT" -czf - \
    app.py schemas.py prompt_builders.py routers store.py engine.py browser_profiles.py browser_fingerprint.py \
    card_parser.py vault_crypto.py config.py cdp.py proxy.py muse_protocol.py desktop_workspace.py thumbnails.py \
    generation_timing.py media_continuity.py thread_store.py canvas_store.py \
    llm_providers.py prompt_director.py prompt_studio_store.py requirements.txt version.json admin.html extension tools web \
    | ssh -o BatchMode=yes "$VPS_HOST" "tar -C \"$VPS_DIR\" -xzf - && find \"$VPS_DIR\" -name '._*' -delete && systemctl restart muse-hub && sleep 2 && systemctl is-active muse-hub nginx"
else
  echo "==> [3/4] 未配置 MUSE_VPS_HOST，跳过远程 Linux 服务器同步"
fi

if [ -f "$ROOT/cloud/wrangler.toml" ]; then
  echo "==> [4/4] 部署 Cloudflare Pages ($CF_PROJECT)"
  (cd "$ROOT/cloud" && npx --yes wrangler pages deploy public --project-name "$CF_PROJECT" --branch main)
else
  echo "==> [4/4] 未检测到 cloud/wrangler.toml，跳过 Cloudflare Pages 部署"
fi

echo "✓ 同步发布完成！"
