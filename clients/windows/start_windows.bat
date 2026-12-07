@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0..\.."

echo [Muse Hub Windows] 正在检查 Python 虚拟环境与依赖...
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv
)

call ".venv\Scripts\activate.bat"
python -m pip install -q -r requirements.txt
python -m pip install -q -r clients\windows\requirements-win.txt

echo [Muse Hub Windows] 正在启动原生 Edge WebView2 桌面客户端...
start "" ".venv\Scripts\pythonw.exe" "clients\windows\muse_hub_win.py"
endlocal
