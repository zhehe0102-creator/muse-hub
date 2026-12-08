@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

where python >nul 2>nul
if errorlevel 1 (
    echo [Muse Hub Windows] 未检测到 Python，请先安装 Python 3.10+ 并勾选 Add Python to PATH。
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [Muse Hub Windows] 首次运行：正在创建 Python 虚拟环境...
    python -m venv .venv
    if errorlevel 1 (
        echo [Muse Hub Windows] 创建虚拟环境失败！
        pause
        exit /b 1
    )
)

call ".venv\Scripts\activate.bat"

set "DEPS_STAMP=.venv\.deps_v26_ok"
if not exist "%DEPS_STAMP%" (
    echo [Muse Hub Windows] 正在安装依赖（仅首次或升级时执行）...
    python -m pip install -q -r requirements.txt
    if errorlevel 1 (
        echo [Muse Hub Windows] 安装核心依赖失败，请检查网络连接！
        pause
        exit /b 1
    )
    python -m pip install -q -r clients\windows\requirements-win.txt
    if errorlevel 1 (
        echo [Muse Hub Windows] 安装 Windows 桌面依赖失败！
        pause
        exit /b 1
    )
    echo ok > "%DEPS_STAMP%"
)

echo [Muse Hub Windows] 正在启动原生 Edge WebView2 桌面客户端...
start "" ".venv\Scripts\pythonw.exe" "clients\windows\muse_hub_win.py"
endlocal
