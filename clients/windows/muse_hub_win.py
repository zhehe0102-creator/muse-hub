"""
Muse Hub · Windows 原生桌面客户端 (Edge WebView2 + 系统托盘 + 后端守护)

用法：
    python clients/windows/muse_hub_win.py
或双击：
    clients/windows/start_windows.bat
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[2]
CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "MuseHub"
WINDOW_STATE_FILE = CONFIG_DIR / "window_state.json"

DEFAULT_HOST = os.environ.get("MUSE_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("MUSE_PORT", "18620"))
REMOTE_URL = os.environ.get("MUSE_REMOTE_URL", "").strip()


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_backend_ready(base_url: str, timeout_sec: float = 35.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    health_url = f"{base_url.rstrip('/')}/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.45)
    return False


def _load_window_state() -> dict:
    try:
        if WINDOW_STATE_FILE.is_file():
            data = json.loads(WINDOW_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"width": 1380, "height": 880}


def _save_window_state(width: int, height: int) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        WINDOW_STATE_FILE.write_text(
            json.dumps({"width": max(960, int(width)), "height": max(640, int(height))}, indent=2),
            encoding="utf-8",
        )
    except Exception:
        pass


class BackendSupervisor:
    """自动拉起并守护本地 Muse Hub FastAPI 服务（仅在未配置远程 URL 时启用）。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.proc: subprocess.Popen | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> None:
        if _is_port_open(self.host, self.port):
            return
        py_exe = sys.executable
        venv_py = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
        if venv_py.is_file():
            py_exe = str(venv_py)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        self.proc = subprocess.Popen(
            [py_exe, "-m", "uvicorn", "app:app", "--host", self.host, "--port", str(self.port)],
            cwd=str(ROOT_DIR),
            env=env,
            creationflags=creation_flags,
        )
        _wait_backend_ready(self.base_url)

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None

    def restart(self) -> None:
        self.stop()
        self.start()


class WindowsJsBridge:
    """暴露给前端 window.pywebview.api 的原生 Windows 能力。"""

    def __init__(self, supervisor: BackendSupervisor | None, target_url: str) -> None:
        self._sup = supervisor
        self._url = target_url

    def open_external(self, url: str) -> bool:
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)
            return True
        return False

    def open_media_folder(self) -> bool:
        media_dir = ROOT_DIR / "data" / "media"
        media_dir.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(media_dir))  # type: ignore[attr-defined]
            return True
        return False

    def restart_backend(self) -> dict:
        if self._sup:
            self._sup.restart()
            return {"ok": True, "url": self._url}
        return {"ok": False, "reason": "remote_mode"}


def _start_tray(window, supervisor: BackendSupervisor | None, target_url: str) -> None:
    """可选系统托盘（安装了 pystray + pillow 时自动启用）。"""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return

    img = Image.new("RGBA", (64, 64), (29, 78, 216, 255))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(29, 78, 216, 255))
    draw.text((22, 18), "M", fill=(255, 255, 255, 255))

    def on_show(icon, item):
        window.show()
        window.restore()

    def on_browser(icon, item):
        webbrowser.open(target_url)

    def on_restart(icon, item):
        if supervisor:
            threading.Thread(target=supervisor.restart, daemon=True).start()

    def on_quit(icon, item):
        icon.stop()
        if supervisor:
            supervisor.stop()
        window.destroy()

    tray = pystray.Icon(
        "MuseHub",
        img,
        "Muse Hub · Windows 桌面版",
        menu=pystray.Menu(
            pystray.MenuItem("显示主窗口", on_show, default=True),
            pystray.MenuItem("在浏览器中打开", on_browser),
            pystray.MenuItem("重启本地后端", on_restart),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("完全退出", on_quit),
        ),
    )
    threading.Thread(target=tray.run, daemon=True).start()


def main() -> None:
    try:
        import webview
    except ImportError:
        print("[Muse Hub Windows] 未检测到 pywebview，请先执行：pip install -r clients/windows/requirements-win.txt")
        sys.exit(1)

    supervisor: BackendSupervisor | None = None
    if REMOTE_URL:
        target_url = REMOTE_URL
    else:
        supervisor = BackendSupervisor(DEFAULT_HOST, DEFAULT_PORT)
        supervisor.start()
        target_url = f"{supervisor.base_url}/admin"

    st = _load_window_state()
    bridge = WindowsJsBridge(supervisor, target_url)
    window = webview.create_window(
        title="Muse Hub · 多账号创作工作台与 API 网关",
        url=target_url,
        width=int(st.get("width", 1380)),
        height=int(st.get("height", 880)),
        min_size=(960, 640),
        resizable=True,
        text_select=True,
        js_api=bridge,
    )

    def on_loaded():
        try:
            window.evaluate_js("window.MuseWindows = true;")
        except Exception:
            pass

    def on_closing():
        try:
            _save_window_state(window.width, window.height)
        except Exception:
            pass
        if supervisor:
            supervisor.stop()

    window.events.loaded += on_loaded
    window.events.closing += on_closing

    _start_tray(window, supervisor, target_url)
    try:
        webview.start(gui="edgechromium", debug=False)
    finally:
        if supervisor:
            supervisor.stop()


if __name__ == "__main__":
    main()
