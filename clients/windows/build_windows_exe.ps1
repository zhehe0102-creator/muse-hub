# Muse Hub Windows 原生安装包构建脚本（生成独立目录版 MuseHub.exe）
# 在项目根目录的 PowerShell 中执行：
#   powershell -ExecutionPolicy Bypass -File clients/windows/build_windows_exe.ps1

$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
Set-Location $Root

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    python -m venv .venv
}

& ".venv\Scripts\python.exe" -m pip install -r requirements.txt
& ".venv\Scripts\python.exe" -m pip install -r clients/windows/requirements-win.txt

Write-Host "[Muse Hub] 正在使用 PyInstaller 打包 Windows 原生客户端..." -ForegroundColor Cyan
& ".venv\Scripts\pyinstaller.exe" `
    --noconfirm `
    --clean `
    --windowed `
    --onedir `
    --paths "." `
    --name "MuseHub" `
    --add-data "web;web" `
    --add-data "routers;routers" `
    --add-data "version.json;." `
    --add-data "admin.html;." `
    --add-data "extension;extension" `
    --collect-submodules "uvicorn" `
    --collect-submodules "routers" `
    --hidden-import "app" `
    --hidden-import "fastapi" `
    --hidden-import "schemas" `
    --hidden-import "store" `
    --hidden-import "engine" `
    --hidden-import "cdp" `
    --hidden-import "proxy" `
    --hidden-import "config" `
    --hidden-import "browser_profiles" `
    --hidden-import "browser_fingerprint" `
    --hidden-import "card_parser" `
    --hidden-import "vault_crypto" `
    --hidden-import "muse_protocol" `
    --hidden-import "desktop_workspace" `
    --hidden-import "thumbnails" `
    --hidden-import "generation_timing" `
    --hidden-import "media_continuity" `
    --hidden-import "thread_store" `
    --hidden-import "canvas_store" `
    --hidden-import "llm_providers" `
    --hidden-import "prompt_builders" `
    --hidden-import "prompt_director" `
    --hidden-import "prompt_studio_store" `
    clients/windows/muse_hub_win.py

Write-Host "[Muse Hub] 构建完成！输出目录：dist\MuseHub\MuseHub.exe" -ForegroundColor Green
