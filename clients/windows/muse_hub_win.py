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
import traceback
import urllib.request
import webbrowser
from pathlib import Path

IS_FROZEN = bool(getattr(sys, "frozen", False))
if IS_FROZEN:
    _MEIPASS = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    ROOT_DIR = _MEIPASS if (_MEIPASS / "web").is_dir() else Path(sys.executable).resolve().parent
    DATA_ROOT = Path(sys.executable).resolve().parent
else:
    ROOT_DIR = Path(__file__).resolve().parents[2]
    DATA_ROOT = ROOT_DIR

CONFIG_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "MuseHub"
WINDOW_STATE_FILE = CONFIG_DIR / "window_state.json"
STARTUP_LOG_FILE = CONFIG_DIR / "startup.log"


def _read_dotenv(base_dir: Path) -> dict[str, str]:
    env_file = base_dir / ".env"
    out: dict[str, str] = {}
    if not env_file.is_file():
        return out
    try:
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip()
            if v and v[0] in ("'", '"') and v[-1] == v[0] and len(v) >= 2:
                v = v[1:-1]
            elif "#" in v:
                v = v.split("#", 1)[0].strip()
            out[k] = v
    except Exception:
        pass
    return out


_DOTENV = _read_dotenv(DATA_ROOT)
DEFAULT_HOST = os.environ.get("MUSE_HOST") or _DOTENV.get("MUSE2API_HOST") or "127.0.0.1"
if DEFAULT_HOST in ("0.0.0.0", "::"):
    DEFAULT_HOST = "127.0.0.1"
try:
    DEFAULT_PORT = int(os.environ.get("MUSE_PORT") or _DOTENV.get("MUSE2API_PORT") or "18620")
except ValueError:
    DEFAULT_PORT = 18620
REMOTE_URL = os.environ.get("MUSE_REMOTE_URL", "").strip()


def _log_error(msg: str) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with STARTUP_LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception:
        pass


def _show_win_alert(title: str, message: str) -> None:
    _log_error(f"{title}: {message}")
    if sys.platform.startswith("win"):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
            return
        except Exception:
            pass
    print(f"[{title}] {message}", file=sys.stderr)


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_backend_ready(base_url: str, timeout_sec: float = 35.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    health_url = f"{base_url.rstrip('/')}/healthz"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.4)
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
    """自动拉起并守护本地 Muse Hub FastAPI 服务（源码模式走子进程，PyInstaller 打包模式走进程内 uvicorn 线程防 Fork Bomb）。"""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.proc: subprocess.Popen | None = None
        self._uv_server = None
        self._uv_thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> bool:
        if _is_port_open(self.host, self.port):
            return True

        if IS_FROZEN:
            # PyInstaller 打包态严禁再次 spawn sys.executable，改为在守护线程直接启动 uvicorn.Server
            if str(ROOT_DIR) not in sys.path:
                sys.path.insert(0, str(ROOT_DIR))
            os.chdir(str(DATA_ROOT))
            try:
                import uvicorn
                import app as muse_app_module

                config = uvicorn.Config(
                    muse_app_module.app,
                    host=self.host,
                    port=self.port,
                    log_level="warning",
                    access_log=False,
                )
                server = uvicorn.Server(config)
                server.install_signal_handlers = lambda: None  # type: ignore[assignment]
                self._uv_server = server

                def _serve():
                    try:
                        server.run()
                    except Exception:
                        _log_error("内嵌 uvicorn 异常退出:\n" + traceback.format_exc())

                t = threading.Thread(target=_serve, daemon=True, name="muse-uvicorn")
                self._uv_thread = t
                t.start()
            except Exception as exc:
                _show_win_alert("Muse Hub 后端启动失败", f"内嵌服务启动异常：{exc}\n详细日志：{STARTUP_LOG_FILE}")
                return False
            ok = _wait_backend_ready(self.base_url)
            if not ok:
                _show_win_alert("Muse Hub 启动超时", f"本地服务在 35 秒内未就绪（端口 {self.port}）。\n请查看日志：{STARTUP_LOG_FILE}")
            return ok

        py_exe = sys.executable
        venv_py = ROOT_DIR / ".venv" / "Scripts" / "python.exe"
        if venv_py.is_file():
            py_exe = str(venv_py)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            log_fh = STARTUP_LOG_FILE.open("ab")
        except Exception:
            log_fh = subprocess.DEVNULL  # type: ignore[assignment]
        self.proc = subprocess.Popen(
            [py_exe, "-m", "uvicorn", "app:app", "--host", self.host, "--port", str(self.port)],
            cwd=str(ROOT_DIR),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            creationflags=creation_flags,
        )
        if hasattr(log_fh, "close"):
            try:
                log_fh.close()
            except Exception:
                pass
        ok = _wait_backend_ready(self.base_url)
        if not ok:
            _show_win_alert("Muse Hub 启动超时", f"本地后端在 35 秒内未响应 /healthz（端口 {self.port}）。\n请查看日志：{STARTUP_LOG_FILE}")
        return ok

    def stop(self) -> None:
        if self._uv_server is not None:
            try:
                self._uv_server.should_exit = True
            except Exception:
                pass
            if self._uv_thread and self._uv_thread.is_alive():
                self._uv_thread.join(timeout=4.0)
            self._uv_server = None
            self._uv_thread = None

        if self.proc and self.proc.poll() is None:
            pid = self.proc.pid
            try:
                self.proc.terminate()
                self.proc.wait(timeout=4)
            except Exception:
                if sys.platform.startswith("win"):
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(pid)],
                            capture_output=True,
                            timeout=5,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            check=False,
                        )
                    except Exception:
                        pass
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
        media_dir = DATA_ROOT / "data" / "media"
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


def _start_tray(window, supervisor: BackendSupervisor | None, target_url: str):
    """可选系统托盘（安装了 pystray + pillow 时自动启用）。"""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        return None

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
        try:
            icon.stop()
        except Exception:
            pass
        if supervisor:
            supervisor.stop()
        try:
            window.destroy()
        except Exception:
            pass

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
    threading.Thread(target=tray.run, daemon=True, name="muse-tray").start()
    return tray


def main() -> None:
    try:
        import webview
    except ImportError:
        _show_win_alert(
            "Muse Hub 缺少桌面依赖",
            "未检测到 pywebview，请先在项目根目录执行：\npip install -r clients/windows/requirements-win.txt",
        )
        sys.exit(1)

    supervisor: BackendSupervisor | None = None
    if REMOTE_URL:
        target_url = REMOTE_URL
    else:
        supervisor = BackendSupervisor(DEFAULT_HOST, DEFAULT_PORT)
        if not supervisor.start():
            sys.exit(1)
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

    tray_ref = {"icon": None}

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
        if tray_ref["icon"] is not None:
            try:
                tray_ref["icon"].stop()
            except Exception:
                pass
        if supervisor:
            supervisor.stop()

    window.events.loaded += on_loaded
    window.events.closing += on_closing

    tray_ref["icon"] = _start_tray(window, supervisor, target_url)
    try:
        webview.start(gui="edgechromium", debug=False)
    except Exception as exc:
        _show_win_alert("Muse Hub 窗口启动失败", f"Edge WebView2 启动异常：{exc}\n请确认已安装 Microsoft Edge WebView2 Runtime。")
        raise
    finally:
        if tray_ref["icon"] is not None:
            try:
                tray_ref["icon"].stop()
            except Exception:
                pass
        if supervisor:
            supervisor.stop()


if __name__ == "__main__":
    main()
