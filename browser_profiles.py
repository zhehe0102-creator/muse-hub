"""每账号独立 Chrome 分身管理与双模式快速登录（macOS 真实浏览器防串号）。"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field

import requests

from browser_fingerprint import (
    apply_cdp_fingerprint,
    chrome_isolation_flags,
    ensure_fingerprint,
    generate_fingerprint,
)
from card_parser import extract_otp_codes, generate_totp
from cdp import CDP
from engine import MuseAuthError, MuseEngine, MuseGenerationError, MuseSessionUnavailable
from proxy import HTTPProxyRelay, expand_proxy_template, request_proxy_context

log = logging.getLogger("muse2api.profiles")


class GuiUnavailableError(RuntimeError):
    """当前运行环境无图形界面（例如云端无桌面 Linux 服务器），无法弹出可见桌面浏览器。"""


def has_gui_environment() -> bool:
    """判断当前宿主机是否具备桌面图形界面环境（macOS/Windows 为 True，Linux 检查 DISPLAY/WAYLAND_DISPLAY）。"""
    if sys.platform in ("darwin", "win32"):
        return True
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _local_json(url: str, timeout: float = 2.0):
    with requests.Session() as sess:
        sess.trust_env = False
        r = sess.get(url, timeout=timeout)
        r.raise_for_status()
        return r.json()


def _resolve_chrome(cfg) -> str:
    candidates = [
        getattr(cfg, "chromium", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        "google-chrome",
        "chromium",
    ]
    for c in candidates:
        if not c:
            continue
        if os.path.isfile(c):
            return c
        found = shutil.which(c)
        if found:
            return found
    raise FileNotFoundError("未找到可用的 Chrome / Chromium 可执行文件，请检查 MUSE2API_CHROMIUM")


def _owner_pid_file(profile_dir: str) -> str:
    return os.path.join(profile_dir, ".owner.pid")


def _active_profile_pid(profile_dir: str) -> int | None:
    """检查该 profile_dir 是否仍有存活的 Chrome 进程持有，避免重启后误删锁文件启动双实例。"""
    p = _owner_pid_file(profile_dir)
    if not os.path.isfile(p):
        return None
    try:
        pid = int(open(p, encoding="utf-8").read().strip())
        if pid <= 0:
            return None
        os.kill(pid, 0)
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True, text=True, timeout=2, check=False,
        )
        cmd = res.stdout or ""
        if profile_dir in cmd or os.path.realpath(profile_dir) in cmd:
            return pid
    except Exception:  # noqa: BLE001
        return None
    return None


def _write_profile_pid(profile_dir: str, pid: int):
    try:
        os.makedirs(profile_dir, exist_ok=True)
        with open(_owner_pid_file(profile_dir), "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except OSError:
        pass


def _clear_profile_pid(profile_dir: str):
    try:
        p = _owner_pid_file(profile_dir)
        if os.path.exists(p):
            os.unlink(p)
    except OSError:
        pass


def _rotate_log_if_needed(log_path: str, max_bytes: int = 5 * 1024 * 1024):
    try:
        if os.path.isfile(log_path) and os.path.getsize(log_path) > max_bytes:
            try:
                os.replace(log_path, f"{log_path}.1")
            except OSError:
                pass
    except OSError:
        pass


def _needs_headless_no_sandbox() -> bool:
    if os.environ.get("MUSE2API_NO_SANDBOX", "").strip() == "1":
        return True
    if not sys.platform.startswith("linux"):
        return False
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    return os.path.exists("/.dockerenv")


def _cleanup_locks(profile_dir: str):
    alive_pid = _active_profile_pid(profile_dir)
    if alive_pid:
        raise RuntimeError(
            f"该账号的独立 Chrome 仍在运行 (PID {alive_pid})，为防 Profile 损坏已阻止启动第二个实例；请先关闭该窗口"
        )
    _clear_profile_pid(profile_dir)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = os.path.join(profile_dir, name)
        if os.path.exists(p) or os.path.islink(p):
            try:
                os.unlink(p)
            except OSError:
                pass


def _focus_pid(pid: int):
    if sys.platform != "darwin" or not pid:
        return
    try:
        subprocess.run(
            [
                "osascript",
                "-e",
                f'tell application "System Events" to set frontmost of first process whose unix id is {int(pid)} to true',
            ],
            capture_output=True,
            timeout=2,
            check=False,
        )
    except Exception:  # noqa: BLE001
        pass


def _reap_process(proc: subprocess.Popen | None, log_fp=None, relay: HTTPProxyRelay | None = None):
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass
    if log_fp is not None:
        try:
            log_fp.close()
        except Exception:  # noqa: BLE001
            pass
    if relay is not None:
        try:
            relay.close()
        except Exception:  # noqa: BLE001
            pass


def _connect_page_cdp(cdp_port: int, proc: subprocess.Popen | None = None,
                      timeout: float = 15.0) -> CDP:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("浏览器窗口已关闭")
        try:
            tabs = _local_json(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.5)
            page_tab = next(
                (t for t in tabs if t.get("type") == "page" and t.get("webSocketDebuggerUrl")),
                None,
            )
            if page_tab:
                return CDP(page_tab["webSocketDebuggerUrl"], timeout=15)
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(0.25)
    raise TimeoutError(f"等待浏览器调试端口就绪超时: {last_err}")


def _read_muse_cookies(cdp: CDP, site_url: str) -> tuple[dict[str, str], dict[str, int]]:
    msg = cdp.send("Network.getCookies", {"urls": [site_url, "https://www.muse.ai/"]}, timeout=10)
    cookies: dict[str, str] = {}
    exps: dict[str, int] = {}
    for c in (msg.get("result", {}).get("cookies") or []):
        name = (c.get("name") or "").strip()
        val = c.get("value")
        if not name or val is None or val == "":
            continue
        cookies[name] = str(val)
        try:
            exp = int(float(c.get("expires", -1)))
        except (TypeError, ValueError):
            exp = -1
        if exp > 0:
            exps[name] = exp
    return cookies, exps


def _inject_muse_cookies(cdp: CDP, cookies: dict, cookies_exp: dict | None = None) -> dict[str, tuple[str, int]]:
    now = time.time()
    fake_exps: dict[str, tuple[str, int]] = {}
    for name, value in (cookies or {}).items():
        if not value:
            continue
        raw_exp = (cookies_exp or {}).get(name)
        is_synthetic = False
        try:
            if raw_exp and float(raw_exp) > now + 3600:
                exp_val = float(raw_exp)
            else:
                exp_val = now + 7 * 86400
                is_synthetic = True
        except (TypeError, ValueError):
            exp_val = now + 7 * 86400
            is_synthetic = True
        if is_synthetic:
            fake_exps[name] = (str(value), int(exp_val))
        for dom in (".muse.ai", "muse.ai"):
            try:
                cdp.send(
                    "Network.setCookie",
                    {
                        "name": name,
                        "value": value,
                        "domain": dom,
                        "path": "/",
                        "secure": True,
                        "expires": exp_val,
                    },
                    timeout=5,
                )
            except Exception:  # noqa: BLE001
                pass
    return fake_exps


def _filter_synthetic_exps(
    cookies: dict[str, str],
    exps: dict[str, int],
    fake_exps: dict[str, tuple[str, int]] | None,
) -> dict[str, int]:
    """过滤掉由 _inject_muse_cookies 注入的占位 +7d 假过期时间，避免覆盖账号库权威 expires。"""
    if not fake_exps:
        return dict(exps)
    out: dict[str, int] = {}
    for name, exp in exps.items():
        fake = fake_exps.get(name)
        if fake and cookies.get(name) == fake[0] and abs(int(exp) - fake[1]) <= 5:
            continue
        out[name] = exp
    return out


_DIR_SIZE_CACHE: dict[str, tuple[float, int]] = {}
_DIR_SIZE_TTL = 120.0


def _invalidate_dir_size(path: str):
    if path:
        _DIR_SIZE_CACHE.pop(path, None)


def _dir_size_bytes(path: str) -> int:
    if not path or not os.path.isdir(path):
        return 0
    now = time.monotonic()
    cached = _DIR_SIZE_CACHE.get(path)
    if cached and (now - cached[0]) < _DIR_SIZE_TTL:
        return cached[1]
    total = 0
    try:
        for root, _dirs, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    except OSError:
        pass
    if len(_DIR_SIZE_CACHE) > 256:
        _DIR_SIZE_CACHE.clear()
    _DIR_SIZE_CACHE[path] = (now, total)
    return total


def _build_badge_info(label: str, email: str, fp: dict, region: str = "",
                      color: str = "", has_proxy: bool = False) -> dict:
    raw_name = (label or email or "Muse").strip()
    if "@" in raw_name and len(raw_name) > 20:
        local_part, dom = raw_name.split("@", 1)
        short_name = f"{local_part[:10]}…@{dom[:10]}"
    else:
        short_name = raw_name[:18]
    return {
        "shortName": short_name,
        "fpId": fp.get("fp_id") or "",
        "region": (region or fp.get("region") or "").upper(),
        "color": color or "#10b981",
        "proxy": bool(has_proxy),
    }


def _start_tab_shield_watcher(
    cdp_port: int,
    proc: subprocess.Popen,
    fp: dict,
    badge_info: dict,
    stop_event: threading.Event,
    initial_target_ids: set[str] | None = None,
):
    """后台轻守护：监控该独立窗口内新开的标签页/弹窗，自动注入同一份独立指纹与防串号徽章。"""
    seen: set[str] = set(initial_target_ids or ())

    def _loop():
        while not stop_event.is_set() and proc.poll() is None:
            try:
                tabs = _local_json(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.5)
                for tab in tabs:
                    if tab.get("type") != "page":
                        continue
                    tid = tab.get("id")
                    ws_url = tab.get("webSocketDebuggerUrl")
                    if not tid or not ws_url or tid in seen:
                        continue
                    seen.add(tid)
                    t_cdp: CDP | None = None
                    try:
                        t_cdp = CDP(ws_url, timeout=6)
                        apply_cdp_fingerprint(t_cdp, fp, badge_info=badge_info)
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        if t_cdp is not None:
                            t_cdp.close()
            except Exception:  # noqa: BLE001
                pass
            stop_event.wait(2.0)

    threading.Thread(target=_loop, daemon=True).start()


@dataclass
class OpenBrowserSession:
    account_id: str
    proc: subprocess.Popen
    cdp_port: int
    profile_dir: str
    relay: HTTPProxyRelay | None = None
    log_fp: object | None = None
    fingerprint: dict = field(default_factory=dict)
    injected_fake_exps: dict[str, tuple[str, int]] = field(default_factory=dict)
    stop_event: threading.Event = field(default_factory=threading.Event)
    started_at: int = field(default_factory=lambda: int(time.time()))


@dataclass
class QuickLoginSession:
    login_id: str
    account_id: str
    is_relogin: bool
    label: str
    remark: str
    color: str
    proxy: dict | None
    profile_dir: str
    fingerprint: dict = field(default_factory=dict)
    region_hint: str = ""
    email: str = ""
    auto_close: bool = True
    status: str = "starting"  # starting | waiting_login | verifying | succeeded | cancelled | timeout | error
    message: str = "正在启动独立防关联浏览器窗口…"
    proc: subprocess.Popen | None = None
    cdp_port: int = 0
    relay: HTTPProxyRelay | None = None
    log_fp: object | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    created_at: int = field(default_factory=lambda: int(time.time()))
    finished_at: int | None = None
    result: dict | None = None

    def to_public(self) -> dict:
        return {
            "login_id": self.login_id,
            "account_id": self.account_id,
            "is_relogin": self.is_relogin,
            "label": self.label,
            "status": self.status,
            "message": self.message,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "result": self.result,
        }


class BrowserProfileManager:
    """管理每个账号的可见独立 Chrome 窗口（快速登录抓取 + 一键免密打开工作区）。"""

    def __init__(self, cfg, store):
        self.cfg = cfg
        self.store = store
        self._lock = threading.Lock()
        self._browsers: dict[str, OpenBrowserSession] = {}
        self._logins: dict[str, QuickLoginSession] = {}
        self._auto_logins: dict[str, dict] = {}
        self._auto_login_lock = threading.Lock()
        self.on_account_changed = None

    def _notify_changed(self):
        cb = self.on_account_changed
        if callable(cb):
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def _prune_dead_browsers(self):
        dead_ids = [
            aid for aid, sess in self._browsers.items()
            if sess.proc is None or sess.proc.poll() is not None
        ]
        for aid in dead_ids:
            sess = self._browsers.pop(aid, None)
            if sess:
                sess.stop_event.set()
                _reap_process(sess.proc, sess.log_fp, sess.relay)
                _clear_profile_pid(sess.profile_dir)
                _invalidate_dir_size(sess.profile_dir)

    def is_account_open(self, aid: str) -> bool:
        """检查该账号是否正打开独立可见 Chrome 窗口（包含重启遗留的活跃进程）。"""
        with self._lock:
            self._prune_dead_browsers()
            sess = self._browsers.get(aid)
            if sess is not None and sess.proc is not None and sess.proc.poll() is None:
                return True
        profile_dir = self.store.account_profile_dir(aid)
        return bool(_active_profile_pid(profile_dir))

    def is_auto_login_running(self, aid: str) -> bool:
        with self._auto_login_lock:
            for job in self._auto_logins.values():
                if job.get("status") not in ("running", "waiting_code"):
                    continue
                if job.get("account_id") == aid:
                    return True
                if aid in (job.get("account_ids") or []):
                    return True
        return False

    def list_open_browsers(self) -> dict[str, dict]:
        with self._lock:
            self._prune_dead_browsers()
            out: dict[str, dict] = {}
            for aid, sess in self._browsers.items():
                acc = self.store.get_account(aid) or {}
                fp = sess.fingerprint or ensure_fingerprint(acc)
                out[aid] = {
                    "account_id": aid,
                    "label": acc.get("label") or acc.get("email") or aid,
                    "email": acc.get("email") or "",
                    "color": acc.get("color") or "",
                    "region_hint": acc.get("region_hint") or fp.get("region") or "",
                    "fp_id": fp.get("fp_id") or "",
                    "pid": sess.proc.pid,
                    "cdp_port": sess.cdp_port,
                    "profile_dir": sess.profile_dir,
                    "started_at": sess.started_at,
                    "proxy_active": bool(sess.relay),
                }
            return out

    def _resolve_proxy(self, proxy: dict | None, account_id: str = "", email: str = "") -> dict | None:
        if not proxy or not proxy.get("server"):
            return None
        fp_getter = getattr(self.store, "get_front_proxy", None)
        front_proxy = fp_getter() if callable(fp_getter) else None
        return expand_proxy_template(proxy, account_id=account_id, email=email, front_proxy=front_proxy)

    def _spawn_visible_chrome(self, profile_dir: str, start_url: str,
                              proxy: dict | None = None,
                              fingerprint: dict | None = None,
                              log_name: str = "profile.log") -> tuple[subprocess.Popen, int, HTTPProxyRelay | None, object]:
        if not has_gui_environment():
            raise GuiUnavailableError(
                "当前节点为无桌面云端 Linux 服务器，无法弹出本地桌面浏览器窗口；"
                "请点击「🤖 自动登录」在云端无头自动登录，或在本地 Mac 桌面端打开独立窗口。"
            )
        chrome_bin = _resolve_chrome(self.cfg)
        os.makedirs(profile_dir, exist_ok=True)
        _cleanup_locks(profile_dir)

        relay = HTTPProxyRelay(proxy) if proxy and proxy.get("server") else None
        cdp_port = _free_port()
        fp = fingerprint or {}
        args = [
            chrome_bin,
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={cdp_port}",
            "--no-first-run",
            "--no-default-browser-check",
            *chrome_isolation_flags(fp, headless=False),
        ]
        if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
            args.append("--no-sandbox")
        if relay:
            args.append(f"--proxy-server={relay.url}")
            args.append("--proxy-bypass-list=<-loopback>")
        args.append(start_url)

        log_path = os.path.join(profile_dir, log_name)
        _rotate_log_if_needed(log_path)
        log_fp = open(log_path, "ab", buffering=0)
        try:
            proc = subprocess.Popen(
                args,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _write_profile_pid(profile_dir, proc.pid)
            return proc, cdp_port, relay, log_fp
        except Exception:
            _reap_process(None, log_fp, relay)
            raise

    def _spawn_headless_chrome(self, profile_dir: str, start_url: str,
                               proxy: dict | None = None,
                               fingerprint: dict | None = None,
                               log_name: str = "autologin.log") -> tuple[subprocess.Popen, int, HTTPProxyRelay | None, object]:
        """启动隔离指纹的无头 Chromium（适用于云端 Linux 与本地后台全自动登录）。"""
        chrome_bin = _resolve_chrome(self.cfg)
        os.makedirs(profile_dir, exist_ok=True)
        _cleanup_locks(profile_dir)

        relay = HTTPProxyRelay(proxy) if proxy and proxy.get("server") else None
        cdp_port = _free_port()
        fp = fingerprint or {}
        args = [
            chrome_bin,
            "--headless=new",
            *(["--no-sandbox"] if _needs_headless_no_sandbox() else []),
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--user-data-dir={profile_dir}",
            f"--remote-debugging-port={cdp_port}",
            "--no-first-run",
            "--no-default-browser-check",
            *chrome_isolation_flags(fp, headless=True),
        ]
        if relay:
            args.append(f"--proxy-server={relay.url}")
            args.append("--proxy-bypass-list=<-loopback>")
        args.append(start_url)

        log_path = os.path.join(profile_dir, log_name)
        _rotate_log_if_needed(log_path)
        log_fp = open(log_path, "ab", buffering=0)
        try:
            proc = subprocess.Popen(
                args,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            _write_profile_pid(profile_dir, proc.pid)
            return proc, cdp_port, relay, log_fp
        except Exception:
            _reap_process(None, log_fp, relay)
            raise

    # ---------------- 模式 1：一键快速登录（新增 / 重登） ----------------
    def start_quick_login(
        self,
        label: str = "",
        remark: str = "",
        color: str = "",
        proxy: dict | None = None,
        account_id: str | None = None,
        auto_close: bool = True,
        reset_cookies: bool = True,
        timeout: int = 420,
    ) -> dict:
        with self._lock:
            self._prune_dead_browsers()
            is_relogin = bool(account_id)
            if account_id:
                acc = self.store.get_account(account_id)
                if not acc:
                    raise KeyError(account_id)
                if account_id in self._browsers:
                    old = self._browsers.pop(account_id)
                    old.stop_event.set()
                    _reap_process(old.proc, old.log_fp, old.relay)
                    _clear_profile_pid(old.profile_dir)
                aid = account_id
                effective_label = (label or acc.get("label") or aid).strip()
                effective_remark = remark if remark != "" else (acc.get("remark") or "")
                effective_color = color if color != "" else (acc.get("color") or "")
                effective_proxy = proxy if proxy is not None else (acc.get("proxy") or None)
                prev_sess = (acc.get("cookies") or {}).get("hatch_sess") or ""
                effective_region = (acc.get("region_hint") or "").strip().upper()
                effective_email = (acc.get("email") or "").strip().lower()
                fp = self.store.ensure_account_fingerprint(aid)
            else:
                aid = uuid.uuid4().hex[:12]
                effective_label = (label or f"Muse-{aid[:6]}").strip()
                effective_remark = remark.strip()
                effective_color = color.strip()
                effective_proxy = proxy if proxy and proxy.get("server") else None
                prev_sess = ""
                effective_region = ""
                effective_email = ""
                fp = generate_fingerprint(aid)

            profile_dir = self.store.account_profile_dir(aid)
            login_id = "ql_" + uuid.uuid4().hex[:12]
            sess = QuickLoginSession(
                login_id=login_id,
                account_id=aid,
                is_relogin=is_relogin,
                label=effective_label,
                remark=effective_remark,
                color=effective_color,
                proxy=effective_proxy,
                profile_dir=profile_dir,
                fingerprint=fp,
                region_hint=effective_region,
                email=effective_email,
                auto_close=auto_close,
            )
            self._logins[login_id] = sess

        threading.Thread(
            target=self._run_quick_login_worker,
            args=(sess, prev_sess, reset_cookies, timeout),
            daemon=True,
        ).start()
        return sess.to_public()

    def _run_quick_login_worker(self, sess: QuickLoginSession, prev_sess: str,
                                reset_cookies: bool, timeout: int):
        created_new_dir = not os.path.exists(sess.profile_dir)
        cdp: CDP | None = None
        keep_open = False
        tab_stop = threading.Event()
        try:
            fp = sess.fingerprint or generate_fingerprint(sess.account_id, region_hint=sess.region_hint)
            badge = _build_badge_info(
                sess.label, sess.email, fp,
                region=sess.region_hint, color=sess.color, has_proxy=bool(sess.proxy),
            )
            # 先在 about:blank 完成指纹与防关联脚本注入，再跳转到 muse.ai
            resolved_proxy = self._resolve_proxy(sess.proxy, account_id=sess.account_id, email=sess.email)
            proc, cdp_port, relay, log_fp = self._spawn_visible_chrome(
                sess.profile_dir,
                start_url="about:blank",
                proxy=resolved_proxy,
                fingerprint=fp,
                log_name="quick-login.log",
            )
            sess.proc = proc
            sess.cdp_port = cdp_port
            sess.relay = relay
            sess.log_fp = log_fp

            cdp = _connect_page_cdp(cdp_port, proc=proc, timeout=20.0)
            cdp.send("Network.enable")
            cdp.send("Page.enable")
            apply_cdp_fingerprint(cdp, fp, badge_info=badge)
            if sess.is_relogin and reset_cookies:
                try:
                    cdp.send("Network.clearBrowserCookies")
                except Exception:  # noqa: BLE001
                    pass
            cdp.send("Page.navigate", {"url": self.cfg.site_url})
            _start_tab_shield_watcher(cdp_port, proc, fp, badge, tab_stop)

            sess.status = "waiting_login"
            sess.message = "浏览器已打开，请在窗口内登录 muse.ai…"
            _focus_pid(proc.pid)

            deadline = time.monotonic() + max(30, timeout)
            unavailable_seen = 0
            while time.monotonic() < deadline:
                if sess.cancel_event.is_set():
                    sess.status = "cancelled"
                    sess.message = "已取消快速登录"
                    return
                if proc.poll() is not None:
                    sess.status = "cancelled"
                    sess.message = "浏览器窗口已关闭，未完成登录"
                    return

                try:
                    cookies, exps = _read_muse_cookies(cdp, self.cfg.site_url)
                except Exception:  # noqa: BLE001
                    time.sleep(1.2)
                    continue

                hatch_sess = cookies.get("hatch_sess") or ""
                if not hatch_sess or (sess.is_relogin and not reset_cookies and hatch_sess == prev_sess):
                    time.sleep(1.5)
                    continue

                sess.status = "verifying"
                sess.message = "已检测到登录 Cookie，正在向 muse.ai 验证会话…"
                now_ts = int(time.time())
                assigned = False
                session_meta: dict = {}
                final_cookies = dict(cookies)
                final_exps = dict(exps)
                try:
                    checked = MuseEngine.renew_session_http(
                        cookies, exps, wake_vm=False,
                        **({"proxy": sess.proxy} if sess.proxy else {}),
                    )
                    assigned = bool(checked.get("ok"))
                    final_cookies = checked.get("cookies") or cookies
                    final_exps = checked.get("cookies_exp") or exps
                    session_meta = checked.get("session_meta") or {}
                except MuseAuthError:
                    # 刚跳转过程中拿到的是旧/半成品 cookie，继续等待用户登录完成
                    sess.status = "waiting_login"
                    sess.message = "等待完成登录验证…"
                    time.sleep(1.8)
                    continue
                except MuseSessionUnavailable as exc:
                    unavailable_seen += 1
                    final_cookies = exc.cookies or cookies
                    final_exps = exc.cookies_exp or exps
                    session_meta = {"status": "unavailable", "checked_at": now_ts}
                    # 刚完成注册/登录时工作区可能 2~3 秒后才就绪，先稍等两轮再落盘
                    if unavailable_seen < 3:
                        time.sleep(1.5)
                        continue
                except MuseGenerationError as exc:
                    sess.status = "error"
                    sess.message = str(exc)[:200]
                    return

                note = (
                    f"快速登录成功 (VM: {session_meta.get('vm_state') or '就绪'})"
                    if assigned
                    else "会话已保存，但 muse.ai 暂未分配工作区 (unavailable)"
                )
                if sess.is_relogin:
                    acc = self.store.update_account(
                        sess.account_id,
                        label=sess.label,
                        remark=sess.remark,
                        color=sess.color,
                        cookies=final_cookies,
                        cookies_exp=final_exps,
                        expiry_anchor=now_ts,
                        ok=(True if assigned else None),
                        synced_at=now_ts,
                        last_keepalive=(now_ts if assigned else None),
                        checked_at=now_ts,
                        session_meta=session_meta,
                        note=note,
                        **({"proxy": sess.proxy} if sess.proxy is not None else {}),
                    )
                else:
                    acc = self.store.add_account(
                        final_cookies,
                        label=sess.label,
                        cookies_exp=final_exps,
                        remark=sess.remark,
                        color=sess.color,
                        account_id=sess.account_id,
                    )
                    update_kw = {
                        "ok": (True if assigned else None),
                        "synced_at": now_ts,
                        "last_keepalive": (now_ts if assigned else None),
                        "checked_at": now_ts,
                        "session_meta": session_meta,
                        "note": note,
                    }
                    if sess.proxy:
                        update_kw["proxy"] = sess.proxy
                    if sess.fingerprint:
                        update_kw["fingerprint"] = sess.fingerprint
                    acc = self.store.update_account(acc["id"], **update_kw) or acc

                self.store.append_event(acc["id"], "login", f"独立窗口快速登录成功（指纹 {sess.fingerprint.get('fp_id') or '-'}）")
                self._notify_changed()
                sess.status = "succeeded"
                sess.message = note
                sess.result = {
                    "account": self.store.public_account(acc),
                    "assigned": assigned,
                    "session_meta": session_meta,
                }
                if not sess.auto_close:
                    keep_open = True
                    with self._lock:
                        self._browsers[sess.account_id] = OpenBrowserSession(
                            account_id=sess.account_id,
                            proc=proc,
                            cdp_port=cdp_port,
                            profile_dir=sess.profile_dir,
                            relay=relay,
                            log_fp=log_fp,
                            fingerprint=sess.fingerprint,
                            stop_event=tab_stop,
                        )
                return

            sess.status = "timeout"
            sess.message = "登录超时，窗口已关闭"
        except Exception as exc:  # noqa: BLE001
            log.warning("快速登录异常: %s", exc)
            sess.status = "error"
            sess.message = str(exc)[:220]
        finally:
            sess.finished_at = int(time.time())
            if cdp is not None:
                cdp.close()
            if not keep_open:
                tab_stop.set()
                _reap_process(sess.proc, sess.log_fp, sess.relay)
                _clear_profile_pid(sess.profile_dir)
                sess.proc = None
                sess.relay = None
                sess.log_fp = None
                if created_new_dir and sess.status != "succeeded" and os.path.isdir(sess.profile_dir):
                    shutil.rmtree(sess.profile_dir, ignore_errors=True)

    def get_quick_login_status(self, login_id: str) -> dict | None:
        with self._lock:
            sess = self._logins.get(login_id)
            return sess.to_public() if sess else None

    def cancel_quick_login(self, login_id: str) -> bool:
        with self._lock:
            sess = self._logins.get(login_id)
            if not sess:
                return False
            sess.cancel_event.set()
            return True

    def autofill_quick_login(self, login_id: str, field: str, value: str) -> dict:
        """通过 CDP 将邮箱、密码或 6 位验证码自动填入正在运行的快速登录 Chrome 窗口（兼容 React 受控输入）。"""
        with self._lock:
            sess = self._logins.get(login_id)
            if not sess or not sess.proc or sess.proc.poll() is not None or not sess.cdp_port:
                raise RuntimeError("请先点击「打开 Chrome 登录」启动独立窗口后再自动填表")
            cdp_port = sess.cdp_port
            proc = sess.proc

        if not value:
            raise ValueError("要填入的内容为空")

        js = f"""(() => {{
            const field = {json.dumps(field)};
            const val = {json.dumps(value)};
            const visible = (el) => {{
                if (!el || el.disabled || el.readOnly) return false;
                const st = getComputedStyle(el);
                if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') return false;
                const r = el.getBoundingClientRect();
                return r.width > 6 && r.height > 6;
            }};
            const nativeSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            const setVal = (el, v) => {{
                el.focus();
                if (nativeSetter) nativeSetter.call(el, v);
                else el.value = v;
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};
            const inputs = [...document.querySelectorAll('input')].filter(visible);
            if (!inputs.length) return JSON.stringify({{ ok: false, reason: '当前页面未检测到可输入的文本框' }});

            if (field === 'code') {{
                const singleBoxes = inputs.filter(el =>
                    el.maxLength === 1 || el.getAttribute('autocomplete') === 'one-time-code' && inputs.filter(x => x.maxLength === 1).length >= 4
                );
                if (singleBoxes.length >= 4 && singleBoxes.length <= 8) {{
                    const chars = String(val).replace(/\\s+/g, '').split('');
                    singleBoxes.forEach((box, idx) => {{
                        if (chars[idx] !== undefined) setVal(box, chars[idx]);
                    }});
                    return JSON.stringify({{ ok: true, matched: 'split-otp', count: singleBoxes.length }});
                }}
                const target = inputs.find(el =>
                    (el.getAttribute('autocomplete') || '').toLowerCase() === 'one-time-code'
                    || /otp|code|totp|2fa|token|verify|验证|动态码/i.test((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || ''))
                ) || inputs.find(el => (el.inputMode || '').toLowerCase() === 'numeric')
                  || (visible(document.activeElement) && document.activeElement.tagName === 'INPUT' ? document.activeElement : null)
                  || inputs[0];
                setVal(target, val);
                return JSON.stringify({{ ok: true, matched: target.name || target.placeholder || 'input' }});
            }}

            if (field === 'password') {{
                const target = inputs.find(el => (el.type || '').toLowerCase() === 'password')
                    || inputs.find(el => /pass|pwd|密码/i.test((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '')));
                if (!target) return JSON.stringify({{ ok: false, reason: '当前页面未找到密码输入框（请先进入密码输入步骤）' }});
                setVal(target, val);
                return JSON.stringify({{ ok: true, matched: 'password' }});
            }}

            // email
            const target = inputs.find(el => (el.type || '').toLowerCase() === 'email')
                || inputs.find(el => /email|mail|user|account|邮箱|账号/i.test((el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + (el.getAttribute('aria-label') || '')))
                || inputs.find(el => !['password', 'checkbox', 'radio', 'hidden', 'submit'].includes((el.type || '').toLowerCase()));
            if (!target) return JSON.stringify({{ ok: false, reason: '当前页面未找到邮箱输入框' }});
            setVal(target, val);
            return JSON.stringify({{ ok: true, matched: 'email' }});
        }})()"""

        cdp = _connect_page_cdp(cdp_port, proc=proc, timeout=5.0)
        try:
            raw = cdp.js(js, timeout=6.0)
            res = json.loads(raw) if isinstance(raw, str) else (raw or {})
            if not res.get("ok"):
                raise RuntimeError(res.get("reason") or "未找到匹配的输入框")
            _focus_pid(proc.pid)
            return res
        finally:
            cdp.close()

    def pick_best_account_for_browser(self) -> dict | None:
        """智能挑选最佳可用账号：已登录、健康、未打开、非冷却、且不与当前已开窗口冲突同代理/直连 IP，按本周余量降序。"""
        with self._lock:
            self._prune_dead_browsers()
            open_ids = set(self._browsers.keys())
        used_proxies: set[str] = set()
        for oid in open_ids:
            oacc = self.store.get_account(oid) or {}
            used_proxies.add(((oacc.get("proxy") or {}).get("server") or "").strip().lower())

        all_pub = self.store.list_accounts()
        candidates = [
            a for a in all_pub
            if not a.get("pending")
            and a.get("enabled", True)
            and a.get("ok") is not False
            and not a.get("cooldown_active")
            and a["id"] not in open_ids
        ]
        if not candidates:
            return None

        # 优先避开与当前运行中窗口同代理/同直连 IP 的账号
        non_conflict = [
            a for a in candidates
            if (((a.get("proxy") or {}).get("server") or "").strip().lower()) not in used_proxies
        ]
        pool = non_conflict if non_conflict else candidates

        def _score(a: dict):
            q = a.get("quota") or {}
            rem = float(q.get("weekly_remaining_pct")) if (q.get("found") and q.get("weekly_remaining_pct") is not None) else 50.0
            has_proxy = 1 if (a.get("proxy") or {}).get("server") else 0
            sess_exp = int(a.get("session_expires_at") or a.get("expires_at") or 0)
            return (rem, has_proxy, sess_exp)

        pool.sort(key=_score, reverse=True)
        return pool[0]

    # ---------------- 模式 2：已存账号一键免密打开独立 Chrome ----------------
    def open_account_browser(self, aid: str) -> dict:
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)

        with self._lock:
            self._prune_dead_browsers()
            existing = self._browsers.get(aid)
            if existing and existing.proc.poll() is None:
                _focus_pid(existing.proc.pid)
                return {
                    "ok": True,
                    "already_open": True,
                    "account_id": aid,
                    "label": acc.get("label", aid),
                    "pid": existing.proc.pid,
                    "profile_dir": existing.profile_dir,
                    "message": "该账号的独立 Chrome 窗口已打开，已为你切到前台",
                }

        profile_dir = self.store.account_profile_dir(aid)
        cookies = acc.get("cookies") or {}
        cookies_exp = acc.get("cookies_exp") or {}
        proxy = self._resolve_proxy(acc.get("proxy") or None, account_id=aid, email=acc.get("email") or "")
        fp = self.store.ensure_account_fingerprint(aid)
        badge = _build_badge_info(
            acc.get("label") or "", acc.get("email") or "", fp,
            region=acc.get("region_hint") or "", color=acc.get("color") or "",
            has_proxy=bool(proxy and proxy.get("server")),
        )

        proc, cdp_port, relay, log_fp = self._spawn_visible_chrome(
            profile_dir,
            start_url="about:blank",
            proxy=proxy,
            fingerprint=fp,
            log_name="browser.log",
        )
        cdp: CDP | None = None
        injected = False
        injected_fake_exps: dict[str, tuple[str, int]] = {}
        try:
            cdp = _connect_page_cdp(cdp_port, proc=proc, timeout=15.0)
            cdp.send("Network.enable")
            cdp.send("Page.enable")
            apply_cdp_fingerprint(cdp, fp, badge_info=badge)
            prof_cookies, _ = _read_muse_cookies(cdp, self.cfg.site_url)
            stored_sess = cookies.get("hatch_sess") or ""
            prof_sess = prof_cookies.get("hatch_sess") or ""
            if stored_sess and stored_sess != prof_sess:
                injected_fake_exps = _inject_muse_cookies(cdp, cookies, cookies_exp)
                injected = True
            cdp.send("Page.navigate", {"url": self.cfg.site_url})
        except Exception:
            if cdp is not None:
                cdp.close()
            _reap_process(proc, log_fp, relay)
            _clear_profile_pid(profile_dir)
            raise
        finally:
            if cdp is not None:
                cdp.close()

        stop_event = threading.Event()
        _start_tab_shield_watcher(cdp_port, proc, fp, badge, stop_event)

        with self._lock:
            self._browsers[aid] = OpenBrowserSession(
                account_id=aid,
                proc=proc,
                cdp_port=cdp_port,
                profile_dir=profile_dir,
                relay=relay,
                log_fp=log_fp,
                fingerprint=fp,
                injected_fake_exps=injected_fake_exps,
                stop_event=stop_event,
            )
        _focus_pid(proc.pid)
        self.store.append_event(
            aid,
            "browser",
            f"打开独立防关联 Chrome（指纹 {fp.get('fp_id')} · {'独立代理' if relay else '本机网络'}）",
        )
        return {
            "ok": True,
            "already_open": False,
            "injected_cookies": injected,
            "account_id": aid,
            "label": acc.get("label", aid),
            "fp_id": fp.get("fp_id"),
            "pid": proc.pid,
            "profile_dir": profile_dir,
            "proxy_active": bool(relay),
            "message": f"已拉起独立防关联 Chrome（指纹 {fp.get('fp_id')}）" + ("并免密打开 muse.ai" if injected else ""),
        }

    def sync_account_browser_cookies(self, aid: str) -> dict:
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        with self._lock:
            self._prune_dead_browsers()
            sess = self._browsers.get(aid)
            if not sess or sess.proc.poll() is not None:
                raise RuntimeError("该账号的独立浏览器窗口尚未打开")
            cdp_port = sess.cdp_port
            proc = sess.proc
            fake_exps = dict(sess.injected_fake_exps)

        cdp = _connect_page_cdp(cdp_port, proc=proc, timeout=6.0)
        try:
            cdp.send("Network.enable")
            cookies, exps = _read_muse_cookies(cdp, self.cfg.site_url)
        finally:
            cdp.close()

        if not cookies.get("hatch_sess"):
            raise RuntimeError("当前浏览器窗口里尚未检测到 muse.ai 登录 Cookie")

        merged = dict(acc.get("cookies") or {})
        merged.update(cookies)
        merged_exp = dict(acc.get("cookies_exp") or {})
        merged_exp.update(_filter_synthetic_exps(cookies, exps, fake_exps))
        now_ts = int(time.time())
        updated = self.store.update_account(
            aid,
            cookies=merged,
            cookies_exp=merged_exp,
            synced_at=now_ts,
            note="已从独立浏览器窗口同步最新 Cookie",
        )
        self._notify_changed()
        return {
            "ok": True,
            "account_id": aid,
            "cookie_count": len(merged),
            "expires_at": (updated or {}).get("expires_at"),
            "message": "已同步独立浏览器最新 Cookie 到账号池",
        }

    def close_account_browser(self, aid: str, sync_cookies: bool = True) -> dict:
        with self._lock:
            self._prune_dead_browsers()
            sess = self._browsers.pop(aid, None)
        if not sess:
            return {"ok": True, "was_open": False}
        sess.stop_event.set()
        synced = False
        if sync_cookies:
            try:
                cdp = _connect_page_cdp(sess.cdp_port, proc=sess.proc, timeout=1.5)
                try:
                    cdp.send("Network.enable")
                    cookies, exps = _read_muse_cookies(cdp, self.cfg.site_url)
                    if cookies.get("hatch_sess"):
                        acc = self.store.get_account(aid) or {}
                        merged = dict(acc.get("cookies") or {})
                        merged.update(cookies)
                        merged_exp = dict(acc.get("cookies_exp") or {})
                        merged_exp.update(_filter_synthetic_exps(cookies, exps, sess.injected_fake_exps))
                        self.store.update_account(aid, cookies=merged, cookies_exp=merged_exp, synced_at=int(time.time()))
                        synced = True
                finally:
                    cdp.close()
            except Exception:  # noqa: BLE001
                pass
        else:
            # 退出登录场景：先清掉窗口内浏览器 Cookie 再关闭，不回写任何会话
            try:
                cdp = _connect_page_cdp(sess.cdp_port, proc=sess.proc, timeout=1.5)
                try:
                    cdp.send("Network.enable")
                    cdp.send("Network.clearBrowserCookies", timeout=3)
                finally:
                    cdp.close()
            except Exception:  # noqa: BLE001
                pass
        _reap_process(sess.proc, sess.log_fp, sess.relay)
        _clear_profile_pid(sess.profile_dir)
        _invalidate_dir_size(sess.profile_dir)
        if synced:
            self._notify_changed()
        return {"ok": True, "was_open": True, "synced": synced}

    def clear_profile_session(self, aid: str) -> dict:
        """退出该账号会话：关闭独立窗口（不回写 Cookie）并清除本地 Profile 中的 Cookie/Session 文件，保留指纹与环境配置。"""
        closed = self.close_account_browser(aid, sync_cookies=False)
        profile_dir = self.store.account_profile_dir(aid)
        default_dir = os.path.join(profile_dir, "Default")
        removed_files = 0
        if os.path.isdir(default_dir):
            targets = (
                "Cookies",
                "Cookies-journal",
                os.path.join("Network", "Cookies"),
                os.path.join("Network", "Cookies-journal"),
                "Session Storage",
                "Sessions",
            )
            for rel in targets:
                p = os.path.join(default_dir, rel)
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                    removed_files += 1
                elif os.path.isfile(p):
                    try:
                        os.unlink(p)
                        removed_files += 1
                    except OSError:
                        pass
            _invalidate_dir_size(profile_dir)
        return {"was_open": bool(closed.get("was_open")), "removed_session_items": removed_files}

    def close_all_open_browsers(self) -> dict:
        """优雅关闭全部已打开的账号独立 Chrome 窗口（关闭前自动同步 Cookie）。"""
        with self._lock:
            self._prune_dead_browsers()
            ids = list(self._browsers.keys())
        closed = 0
        synced = 0
        for aid in ids:
            res = self.close_account_browser(aid)
            if res.get("was_open"):
                closed += 1
            if res.get("synced"):
                synced += 1
        return {"ok": True, "closed": closed, "synced": synced}

    def preflight_open_browser(self, aid: str) -> dict:
        """打开独立浏览器前的防关联体检：检查同 IP 并发多开冲突、跨地区代理与冷却状态。"""
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        ab = self.store.get_antiban_config()
        with self._lock:
            self._prune_dead_browsers()
            if aid in self._browsers and self._browsers[aid].proc.poll() is None:
                return {"safe": True, "already_open": True, "warnings": [], "conflicts": []}
            running_ids = list(self._browsers.keys())

        srv = ((acc.get("proxy") or {}).get("server") or "").strip().lower()
        conflicts: list[dict] = []
        warnings: list[dict] = []

        if ab.get("preflight_ip_check", True):
            for other_id in running_ids:
                other = self.store.get_account(other_id) or {}
                other_srv = ((other.get("proxy") or {}).get("server") or "").strip().lower()
                if srv == other_srv:
                    conflicts.append({
                        "account_id": other_id,
                        "label": other.get("email") or other.get("label") or other_id,
                        "same_direct": not bool(srv),
                    })
            if conflicts:
                names = "、".join(c["label"] for c in conflicts[:3])
                if srv:
                    warnings.append({
                        "code": "shared_proxy_open",
                        "level": "high",
                        "message": f"已有运行中窗口（{names}）使用相同代理节点，同时多开易触发同 IP 关联风控。",
                    })
                else:
                    warnings.append({
                        "code": "direct_ip_open",
                        "level": "high",
                        "message": f"当前窗口与运行中窗口（{names}）均未绑定独立代理，将共用本机同一公网 IP 同时在线。",
                    })

        ps = acc.get("proxy_status") or {}
        exit_cc = (ps.get("exit_country") or "").strip().upper()
        hint_reg = (acc.get("region_hint") or "").strip().upper()
        if exit_cc and hint_reg and exit_cc != hint_reg:
            warnings.append({
                "code": "region_mismatch",
                "level": "medium",
                "message": f"已测代理出口地区为 {exit_cc}，与账号建议节点 {hint_reg} 不一致，登录易触发风控或自拍验证。",
            })

        cd_until = int(acc.get("cooldown_until") or 0)
        if cd_until > int(time.time()):
            mins = max(1, (cd_until - int(time.time()) + 59) // 60)
            warnings.append({
                "code": "cooldown_active",
                "level": "medium",
                "message": f"该账号当前处于风控冷却期（剩余约 {mins} 分钟）：{acc.get('cooldown_reason') or '近期连续异常'}。",
            })

        return {
            "safe": len(warnings) == 0,
            "already_open": False,
            "warnings": warnings,
            "conflicts": conflicts,
        }

    def get_environment_info(self, aid: str) -> dict:
        """读取账号独立隔离环境的详细指纹、缓存体积、代理、风控与事件日志。"""
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        fp = self.store.ensure_account_fingerprint(aid)
        profile_dir = self.store.account_profile_dir(aid)
        with self._lock:
            self._prune_dead_browsers()
            sess = self._browsers.get(aid)
            is_open = bool(sess and sess.proc.poll() is None)
            pid = sess.proc.pid if is_open else None
        pub = self.store.public_account(acc)
        return {
            "account_id": aid,
            "label": acc.get("label") or acc.get("email") or aid,
            "email": acc.get("email") or "",
            "region_hint": acc.get("region_hint") or "",
            "allow_api": pub.get("allow_api", True),
            "warmup_active": pub.get("warmup_active", False),
            "warmup_hours_left": pub.get("warmup_hours_left", 0),
            "cooldown_active": pub.get("cooldown_active", False),
            "cooldown_minutes_left": pub.get("cooldown_minutes_left", 0),
            "cooldown_reason": pub.get("cooldown_reason", ""),
            "events": pub.get("events") or [],
            "is_open": is_open,
            "pid": pid,
            "profile_dir": profile_dir,
            "profile_exists": os.path.isdir(profile_dir),
            "profile_size_bytes": _dir_size_bytes(profile_dir),
            "fingerprint": fp,
            "proxy": pub.get("proxy"),
            "proxy_status": acc.get("proxy_status") or {},
        }

    def reset_account_environment(self, aid: str, regenerate_fp: bool = True,
                                  clear_cookies: bool = False) -> dict:
        """关闭该账号浏览器、彻底清空本地 Profile 缓存目录，并可选重新生成独立指纹。"""
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        self.close_account_browser(aid)
        profile_dir = self.store.account_profile_dir(aid)
        removed_dir = False
        if os.path.isdir(profile_dir):
            shutil.rmtree(profile_dir, ignore_errors=True)
            removed_dir = not os.path.exists(profile_dir)
        _invalidate_dir_size(profile_dir)
        fp = (
            self.store.regenerate_fingerprint(aid)
            if regenerate_fp
            else self.store.ensure_account_fingerprint(aid)
        )
        if clear_cookies:
            self.store.update_account(
                aid,
                cookies={},
                cookies_exp={},
                expires_at=None,
                first_login_at=None,
                synced_at=None,
                expiry_anchor=None,
                ok=None,
                note="已清空环境与会话，待重新登录",
            )
        self._notify_changed()
        return {
            "ok": True,
            "account_id": aid,
            "removed_profile": removed_dir,
            "fingerprint": fp,
            "cleared_cookies": clear_cookies,
            "message": f"独立环境已重置（新指纹 {fp.get('fp_id')}）" if regenerate_fp else "本地浏览器缓存已清空",
        }

    # ---------------- 模式 3：云端 / 后台无头全自动登录（智能分流：密码+2FA / 接码自动取码 / 人工补码协同） ----------------
    def get_auto_login(self, job_id: str) -> dict | None:
        with self._auto_login_lock:
            job = self._auto_logins.get(job_id)
            if not job:
                return None
            return {k: v for k, v in job.items() if not k.startswith("_")}

    def list_auto_logins(self) -> list[dict]:
        with self._auto_login_lock:
            items = sorted(self._auto_logins.values(), key=lambda x: x.get("created_at") or 0, reverse=True)
            return [{k: v for k, v in x.items() if not k.startswith("_")} for x in items[:20]]

    def _update_auto_job(self, job_id: str, **kw):
        with self._auto_login_lock:
            job = self._auto_logins.get(job_id)
            if job is not None:
                job.update(kw)
                job["updated_at"] = int(time.time())

    def submit_auto_login_code(self, job_id: str, code: str) -> dict:
        """人机协同补码：当纯邮箱号无接码链接或接码超时时，用户可在弹窗里输入 6 位验证码由无头浏览器续完登录。"""
        clean = "".join(ch for ch in str(code or "") if ch.isalnum()).strip()
        if len(clean) < 4:
            raise ValueError("请输入有效的验证码（至少 4 位）")
        with self._auto_login_lock:
            job = self._auto_logins.get(job_id)
            if not job:
                raise KeyError(job_id)
            if job.get("status") not in ("running", "waiting_code"):
                raise ValueError("该自动登录任务已结束，无法继续提交验证码")
            ev = job.get("_code_event")
            job["_manual_code"] = clean
            job["status"] = "running"
            job["stage"] = f"已收到人工输入的验证码 ({clean[:2]}****)，正在自动填入提交…"
            job["updated_at"] = int(time.time())
            if isinstance(ev, threading.Event):
                ev.set()
            return {k: v for k, v in job.items() if not k.startswith("_")}

    @staticmethod
    def _resolve_auto_login_mode(acc: dict, requested_mode: str = "auto") -> str:
        req = (requested_mode or "auto").strip().lower()
        if req in ("password", "otp"):
            return req
        ltype = (acc.get("login_type") or "").strip().lower()
        has_pwd = bool((acc.get("password") or "").strip())
        has_totp = bool((acc.get("totp_secret") or "").strip())
        has_vurl = bool((acc.get("verify_url") or "").strip())
        if ltype in ("password_2fa", "password") or (has_pwd and (has_totp or not has_vurl)):
            return "password"
        if ltype == "password_otp" and has_pwd:
            return "password"
        return "otp"

    @staticmethod
    def can_unattended_auto_login(acc: dict) -> tuple[bool, str]:
        """判断账号是否具备无人值守无头自动登录能力，返回 (是否支持, 策略标识)。"""
        if not isinstance(acc, dict):
            return False, "manual_only"
        email = (acc.get("email") or "").strip()
        if not email:
            return False, "manual_only"
        eff_mode = BrowserProfileManager._resolve_auto_login_mode(acc, "auto")
        if eff_mode == "password" and (acc.get("password") or "").strip():
            return True, ("password_2fa" if (acc.get("totp_secret") or "").strip() else "password")
        if (acc.get("verify_url") or "").strip():
            return True, "verify_url"
        if (acc.get("password") or "").strip():
            return True, "password"
        return False, "manual_only"

    def run_auto_login_sync(self, aid: str, post_login_cb=None, mode: str = "auto") -> dict:
        """同步执行单号无人值守无头续登（供后台临期自动续登守护进程调用）。"""
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        eligible, strategy = self.can_unattended_auto_login(acc)
        if not eligible:
            raise ValueError("该账号缺少密码或接码链接，不支持后台无人值守自动续登")
        if self.is_account_open(aid):
            raise RuntimeError("该账号正在使用独立可见 Chrome 窗口，跳过后台无头续登")
        if self.is_auto_login_running(aid):
            raise RuntimeError("该账号已有自动登录任务正在运行")
        eff_mode = self._resolve_auto_login_mode(acc, mode)
        res = self._run_single_auto_login(aid, job_id=None, post_login_cb=post_login_cb, mode=eff_mode)
        res["strategy"] = strategy
        return res

    def start_auto_login(self, aid: str, post_login_cb=None, mode: str = "auto") -> dict:
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        email = (acc.get("email") or "").strip()
        if not email:
            raise ValueError("该账号缺少邮箱地址，无法自动登录")
        eff_mode = self._resolve_auto_login_mode(acc, mode)
        if eff_mode == "password" and not (acc.get("password") or "").strip():
            raise ValueError("已选择密码登录模式，但该账号未保存密码；请切换为「验证码登录」或补充密码")

        mode_label = (
            "密码 + 2FA" if (eff_mode == "password" and acc.get("totp_secret"))
            else ("密码登录" if eff_mode == "password"
                  else ("邮箱接码自动取码" if acc.get("verify_url") else "邮箱验证码（弹窗手动补码）"))
        )

        job_id = "al_" + uuid.uuid4().hex[:12]
        now = int(time.time())
        job = {
            "job_id": job_id,
            "kind": "single",
            "account_id": aid,
            "label": acc.get("label") or email,
            "mode": eff_mode,
            "mode_label": mode_label,
            "status": "running",
            "stage": f"准备启动隔离无头浏览器（策略：{mode_label}）…",
            "page_hint": "",
            "progress": 10,
            "created_at": now,
            "updated_at": now,
            "finished_at": None,
            "error": "",
            "result": None,
            "_code_event": threading.Event(),
            "_manual_code": "",
        }
        with self._auto_login_lock:
            self._auto_logins[job_id] = job
            if len(self._auto_logins) > 40:
                oldest = sorted(self._auto_logins.items(), key=lambda kv: kv[1].get("created_at") or 0)
                for old_k, _ in oldest[:-30]:
                    self._auto_logins.pop(old_k, None)

        def _worker():
            try:
                res = self._run_single_auto_login(aid, job_id=job_id, post_login_cb=post_login_cb, mode=eff_mode)
                self._update_auto_job(
                    job_id, status="succeeded", stage="自动登录成功并已入库",
                    progress=100, finished_at=int(time.time()), result=res,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("自动登录失败 (%s, mode=%s): %s", aid, eff_mode, exc)
                self._update_auto_job(
                    job_id, status="failed", stage="自动登录失败",
                    progress=100, finished_at=int(time.time()), error=str(exc)[:360],
                )

        threading.Thread(target=_worker, daemon=True).start()
        return self.get_auto_login(job_id) or {}

    def start_batch_auto_login(self, account_ids: list[str], post_login_cb=None) -> dict:
        valid_ids = []
        for aid in account_ids:
            acc = self.store.get_account(aid)
            if acc and (acc.get("email") or "").strip() and (acc.get("password") or acc.get("verify_url")):
                valid_ids.append(aid)
        if not valid_ids:
            raise ValueError("所选账号中没有同时包含邮箱与密码/接码链接的可自动登录账号（纯手工收码邮箱请单号点「🤖 自动登录」）")

        job_id = "alb_" + uuid.uuid4().hex[:12]
        now = int(time.time())
        job = {
            "job_id": job_id,
            "kind": "batch",
            "account_ids": valid_ids,
            "total": len(valid_ids),
            "done": 0,
            "succeeded": 0,
            "failed": 0,
            "current_account": "",
            "status": "running",
            "stage": f"准备批量自动登录 {len(valid_ids)} 个账号（自动识别密码/接码，低风控顺序执行）…",
            "progress": 5,
            "created_at": now,
            "updated_at": now,
            "finished_at": None,
            "items": [],
            "error": "",
        }
        with self._auto_login_lock:
            self._auto_logins[job_id] = job

        def _batch_worker():
            import random
            items = []
            ok_cnt = 0
            fail_cnt = 0
            for idx, aid in enumerate(valid_ids):
                acc = self.store.get_account(aid) or {}
                lbl = acc.get("email") or acc.get("label") or aid
                eff_mode = self._resolve_auto_login_mode(acc, "auto")
                m_tag = "密码+2FA" if (eff_mode == "password" and acc.get("totp_secret")) else ("密码" if eff_mode == "password" else "接码")
                self._update_auto_job(
                    job_id,
                    current_account=lbl,
                    stage=f"[{idx + 1}/{len(valid_ids)}] 正在自动登录 {lbl}（{m_tag}模式）…",
                    progress=max(5, int((idx / max(1, len(valid_ids))) * 95)),
                )
                try:
                    res = self._run_single_auto_login(aid, job_id=None, post_login_cb=post_login_cb, mode=eff_mode)
                    ok_cnt += 1
                    items.append({"account_id": aid, "label": lbl, "ok": True, "message": f"[{m_tag}] {res.get('message') or '登录成功'}"})
                except Exception as exc:  # noqa: BLE001
                    fail_cnt += 1
                    items.append({"account_id": aid, "label": lbl, "ok": False, "message": f"[{m_tag}] {str(exc)[:180]}"})
                self._update_auto_job(
                    job_id,
                    done=idx + 1,
                    succeeded=ok_cnt,
                    failed=fail_cnt,
                    items=list(items),
                    progress=min(99, int(((idx + 1) / max(1, len(valid_ids))) * 100)),
                )
                if idx + 1 < len(valid_ids):
                    time.sleep(random.uniform(6.0, 12.0))
            self._update_auto_job(
                job_id,
                status="succeeded" if fail_cnt == 0 else ("partial" if ok_cnt > 0 else "failed"),
                stage=f"批量自动登录结束：成功 {ok_cnt} 个，失败 {fail_cnt} 个",
                progress=100,
                finished_at=int(time.time()),
                items=items,
            )

        threading.Thread(target=_batch_worker, daemon=True).start()
        return self.get_auto_login(job_id) or {}

    def _fetch_verify_codes(self, verify_url: str, proxy: dict | None = None) -> list[str]:
        if not verify_url or not verify_url.lower().startswith(("http://", "https://")):
            return []
        try:
            with request_proxy_context(proxy) as proxy_options, requests.Session() as sess:
                sess.trust_env = False
                r = sess.get(
                    verify_url,
                    headers={"User-Agent": "Mozilla/5.0 MuseHub/2.0"},
                    timeout=12,
                    **proxy_options,
                )
                raw = (r.text or "")[:120000]
                try:
                    raw = json.dumps(json.loads(raw), ensure_ascii=False)
                except Exception:
                    pass
                return extract_otp_codes(raw)
        except Exception:  # noqa: BLE001
            return []

    def _wait_manual_code(self, job_id: str | None, prompt_msg: str, timeout: float = 120.0) -> str:
        if not job_id:
            return ""
        with self._auto_login_lock:
            job = self._auto_logins.get(job_id)
            if not job:
                return ""
            ev = job.get("_code_event")
            if isinstance(ev, threading.Event):
                ev.clear()
            job["_manual_code"] = ""
            job["status"] = "waiting_code"
            job["stage"] = prompt_msg
            job["progress"] = 74
            job["updated_at"] = int(time.time())
        if isinstance(ev, threading.Event) and ev.wait(timeout=timeout):
            with self._auto_login_lock:
                job = self._auto_logins.get(job_id) or {}
                code = str(job.get("_manual_code") or "").strip()
                job["_manual_code"] = ""
                if job:
                    job["status"] = "running"
                return code
        return ""

    def _run_single_auto_login(self, aid: str, job_id: str | None = None,
                               post_login_cb=None, mode: str = "auto") -> dict:
        acc = self.store.get_account(aid)
        if not acc:
            raise KeyError(aid)
        email = (acc.get("email") or "").strip()
        password = acc.get("password") or ""
        totp_secret = (acc.get("totp_secret") or "").strip()
        verify_url = (acc.get("verify_url") or "").strip()
        eff_mode = self._resolve_auto_login_mode(acc, mode)
        proxy = self._resolve_proxy(acc.get("proxy") or None, account_id=aid, email=acc.get("email") or "")
        fp = self.store.ensure_account_fingerprint(aid)
        profile_dir = self.store.account_profile_dir(aid)

        def _stage(msg: str, pct: int, hint: str | None = None):
            if job_id:
                kw = {"stage": msg, "progress": pct}
                if hint is not None:
                    kw["page_hint"] = hint[:220]
                self._update_auto_job(job_id, **kw)

        # 关闭该号可能打开的桌面窗口，避免 Profile 锁冲突
        self.close_account_browser(aid)

        # 邮箱接码模式：先记录历史旧验证码基线，避免误填过期旧码
        baseline_codes: set[str] = set()
        if verify_url:
            _stage("正在读取接码链接历史基线（防误填过期旧码）…", 12)
            baseline_codes = set(self._fetch_verify_codes(verify_url, proxy=proxy))

        _stage("正在启动隔离指纹无头浏览器…", 18)
        proc, cdp_port, relay, log_fp = self._spawn_headless_chrome(
            profile_dir,
            start_url="about:blank",
            proxy=proxy,
            fingerprint=fp,
            log_name="autologin.log",
        )
        cdp: CDP | None = None
        try:
            cdp = _connect_page_cdp(cdp_port, proc=proc, timeout=20.0)
            cdp.send("Network.enable")
            cdp.send("Page.enable")
            apply_cdp_fingerprint(cdp, fp, badge_info=None)
            # 清理旧 muse.ai cookie，确保执行全新有效登录
            try:
                old_cookies, _ = _read_muse_cookies(cdp, self.cfg.site_url)
                for cname in list(old_cookies.keys()):
                    for dom in (".muse.ai", "muse.ai", "www.muse.ai"):
                        try:
                            cdp.send("Network.deleteCookies", {"name": cname, "domain": dom}, timeout=3)
                        except Exception:
                            pass
            except Exception:
                pass

            _stage("正在打开 Muse 登录页面并等待渲染就绪…", 26)
            cdp.send("Page.navigate", {"url": self.cfg.site_url}, timeout=35.0)

            def _eval(js: str):
                try:
                    raw = cdp.js(js, timeout=8.0)
                    return json.loads(raw) if isinstance(raw, str) else raw
                except Exception:
                    return None

            # 等待 Next.js / React 水合完成（SSR 阶段直接填表会被水合清空且提交按钮一直 disabled）
            hyd_deadline = time.monotonic() + 26.0
            while time.monotonic() < hyd_deadline:
                cookies_pre, exps_pre = _read_muse_cookies(cdp, self.cfg.site_url)
                if cookies_pre.get("hatch_sess"):
                    break
                hinfo = _eval("""(() => {
                    const inp = document.querySelector('form input, input[type="email"], input[type="text"]');
                    const rkeys = inp ? Object.keys(inp).filter(k => k.startsWith('__react')) : [];
                    const btn = document.querySelector('button');
                    const bkeys = btn ? Object.keys(btn).filter(k => k.startsWith('__react')) : [];
                    return JSON.stringify({
                        rs: document.readyState,
                        hydrated: rkeys.length > 0 || bkeys.length > 0,
                        hasInp: !!inp,
                    });
                })()""")
                if isinstance(hinfo, dict) and hinfo.get("rs") == "complete" and hinfo.get("hydrated"):
                    time.sleep(0.6)
                    break
                time.sleep(0.8)

            def _cdp_click_xy(x: float, y: float):
                try:
                    cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=4)
                    cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1}, timeout=4)
                    cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1}, timeout=4)
                except Exception:
                    pass

            def _cdp_press_enter():
                try:
                    cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}, timeout=4)
                    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}, timeout=4)
                except Exception:
                    pass

            def _clear_and_type_input(kind: str, x: float, y: float, text: str, is_tiny: bool = False):
                # 1) 聚焦目标输入框（对 1x1 隐藏式 input-otp 必须用 JS focus 而不能只靠盲点坐标）
                focus_js = f"""(() => {{
                    const kind = {json.dumps(kind)};
                    let el = null;
                    if (kind === 'otp') {{
                        el = document.querySelector('input[autocomplete="one-time-code"]:not([disabled])')
                          || document.querySelector('form input[maxlength="6"]:not([disabled]):not([type="password"])')
                          || document.querySelector('input[maxlength="6"]:not([disabled]):not([type="password"])');
                    }} else if (kind === 'password') {{
                        el = document.querySelector('form input[type="password"]:not([disabled])')
                          || document.querySelector('input[type="password"]:not([disabled])');
                    }} else if (kind === 'email') {{
                        el = document.querySelector('form input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="password"]):not([disabled])')
                          || document.querySelector('input[autocomplete*="username"]:not([disabled])')
                          || document.querySelector('input[type="email"]:not([disabled])');
                    }}
                    if (el) {{
                        try {{ el.scrollIntoView({{ block: 'center' }}); }} catch (e) {{}}
                        el.focus();
                        try {{ if (el.select) el.select(); }} catch (e) {{}}
                        const r = el.getBoundingClientRect();
                        return JSON.stringify({{ ok: true, x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height }});
                    }}
                    return JSON.stringify({{ ok: false }});
                }})()"""
                fres = _eval(focus_js)
                if not is_tiny and isinstance(fres, dict) and fres.get("ok") and (fres.get("w") or 0) > 6 and (fres.get("h") or 0) > 6:
                    _cdp_click_xy(float(fres["x"]), float(fres["y"]))
                elif not is_tiny and x > 0 and y > 0:
                    _cdp_click_xy(x, y)
                time.sleep(0.15)

                # 2) 用 JS 选中已有文本并用 Backspace 清空（避免 macOS Ctrl+A 失效）
                _eval("""(() => {
                    const el = document.activeElement;
                    if (el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA')) {
                        try { el.setSelectionRange(0, (el.value || '').length); } catch (e) {}
                    }
                    return JSON.stringify({ ok: true });
                })()""")
                try:
                    cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8}, timeout=3)
                    cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Backspace", "code": "Backspace", "windowsVirtualKeyCode": 8}, timeout=3)
                    cdp.send("Input.insertText", {"text": text}, timeout=5)
                except Exception:
                    pass
                time.sleep(0.25)

                # 3) 校验 React 受控值是否真的写入；若未写入则用原生 setter + InputEvent 兜底
                chk = _eval(f"""(() => {{
                    const kind = {json.dumps(kind)};
                    const targetLen = {len(text)};
                    let el = document.activeElement;
                    if (!el || el.tagName !== 'INPUT') {{
                        if (kind === 'otp') el = document.querySelector('input[autocomplete="one-time-code"], form input[maxlength="6"]');
                        else if (kind === 'password') el = document.querySelector('input[type="password"]');
                        else el = document.querySelector('form input:not([type="hidden"]):not([type="checkbox"]):not([type="radio"]):not([type="password"])');
                    }}
                    if (!el) return JSON.stringify({{ len: 0 }});
                    if ((el.value || '').length < targetLen) {{
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')?.set;
                        el.focus();
                        if (setter) setter.call(el, {json.dumps(text)});
                        else el.value = {json.dumps(text)};
                        el.dispatchEvent(new InputEvent('input', {{ bubbles: true, data: {json.dumps(text)}, inputType: 'insertText' }}));
                        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
                    }}
                    return JSON.stringify({{ len: (el.value || '').length }});
                }})()""")
                return isinstance(chk, dict) and (chk.get("len") or 0) >= len(text)

            def _wait_form_submit_and_click(timeout: float = 10.0) -> str:
                """等待表单内主提交按钮从 disabled 变为可点击（Muse 会在输入后 1~3 秒异步解锁按钮），再点击。"""
                t_end = time.monotonic() + timeout
                while time.monotonic() < t_end:
                    cookies_now, _ = _read_muse_cookies(cdp, self.cfg.site_url)
                    if cookies_now.get("hatch_sess"):
                        return "已自动完成"
                    sbtn = _eval("""(() => {
                        const sub = document.querySelector('form button[type="submit"], form input[type="submit"]');
                        if (!sub) return JSON.stringify({ found: false });
                        try { sub.scrollIntoView({ block: 'center' }); } catch (e) {}
                        const r = sub.getBoundingClientRect();
                        const dis = !!sub.disabled || sub.getAttribute('aria-disabled') === 'true';
                        const txt = (sub.innerText || sub.value || '').replace(/\\s+/g, ' ').trim().slice(0, 40);
                        return JSON.stringify({ found: r.width > 4 && r.height > 4, disabled: dis, text: txt, x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2) });
                    })()""")
                    if isinstance(sbtn, dict) and sbtn.get("found") and not sbtn.get("disabled"):
                        _cdp_click_xy(float(sbtn["x"]), float(sbtn["y"]))
                        return sbtn.get("text") or "提交"
                    if isinstance(sbtn, dict) and not sbtn.get("found"):
                        break
                    time.sleep(0.4)
                # 兜底：若没有标准 form submit 按钮，尝试非导航栏主提交按钮或回车
                st_fb = _eval(inspect_page_js)
                if isinstance(st_fb, dict):
                    sub = st_fb.get("submit")
                    if isinstance(sub, dict) and not sub.get("disabled") and sub.get("x") and sub.get("y"):
                        _cdp_click_xy(float(sub["x"]), float(sub["y"]))
                        return sub.get("text") or "submit"
                _cdp_press_enter()
                return "Enter"

            # 多语言统一页面探测器：精准识别当前页面阶段、1x1 隐藏式 OTP 输入框、2FA 单选组与表单提交按钮
            inspect_page_js = """(() => {
                const vis = el => {
                    if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 6 && r.height > 6;
                };
                const otpVis = el => {
                    if (!el || el.disabled || el.readOnly) return false;
                    const st = getComputedStyle(el);
                    if (st.display === 'none' || st.visibility === 'hidden') return false;
                    const r = el.getBoundingClientRect();
                    return r.width >= 1 && r.height >= 1;
                };
                const center = el => {
                    const r = el.getBoundingClientRect();
                    return { x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2), w: Math.round(r.width), h: Math.round(r.height) };
                };
                const labelOf = el => {
                    const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim();
                    return t.slice(0, 60);
                };
                const inputHint = el => {
                    const aria = el.getAttribute('aria-label') || '';
                    const lbl = el.id ? (document.querySelector('label[for="' + CSS.escape(el.id) + '"]')?.innerText || '') : '';
                    const parentText = (el.closest('label, div')?.innerText || '').slice(0, 80);
                    return ((el.type || '') + ' ' + (el.name || '') + ' ' + (el.id || '') + ' ' + (el.placeholder || '') + ' ' + aria + ' ' + lbl + ' ' + parentText).toLowerCase();
                };

                const nonTextTypes = ['checkbox', 'radio', 'hidden', 'submit', 'button', 'file', 'image', 'reset'];
                const bodyText = (document.body?.innerText || '').replace(/\\s+/g, ' ').trim();
                const allInputs = Array.from(document.querySelectorAll('input'));
                const inputs = allInputs.filter(el => !el.readOnly && !nonTextTypes.includes((el.type || '').toLowerCase()) && vis(el));
                const clickables = Array.from(document.querySelectorAll('button, [role="button"], input[type="submit"], a')).filter(vis);

                const pwdInput = inputs.find(el => (el.type || '').toLowerCase() === 'password')
                    || inputs.find(el => /password|passwd|pwd|密码|パスワード|비밀번호/i.test(inputHint(el)));

                const splitOtp = inputs.filter(el => el !== pwdInput && (el.maxLength === 1 || el.getAttribute('maxlength') === '1'));
                // 兼容 Muse/Radix input-otp 的 1x1 SR-only 实际 <input autocomplete="one-time-code" maxlength="6">
                const singleOtp = allInputs.find(el => el !== pwdInput && !splitOtp.includes(el)
                    && !nonTextTypes.includes((el.type || '').toLowerCase())
                    && otpVis(el)
                    && (
                        (el.getAttribute('autocomplete') || '').toLowerCase() === 'one-time-code'
                        || (el.maxLength >= 4 && el.maxLength <= 8 && !/email|mail|phone|user/i.test(inputHint(el)))
                        || /otp|code|totp|2fa|token|verify|验证|动态码|確認コード|認証コード|セキュリティコード|コード|인증/i.test(inputHint(el))
                        || ((el.inputMode || '').toLowerCase() === 'numeric' && !/phone|tel|携帯|電話|手机/i.test(inputHint(el)))
                    ));

                const emailInput = inputs.find(el => el !== pwdInput && el !== singleOtp && !splitOtp.includes(el) && (
                    (el.type || '').toLowerCase() === 'email'
                    || (el.getAttribute('autocomplete') || '').toLowerCase().includes('username')
                    || /email|mail|phone|mobile|user|account|邮箱|邮件|手机|账号|メール|携帯|アカウント|이메일/i.test(inputHint(el))
                )) || inputs.find(el => el !== pwdInput && el !== singleOtp && !splitOtp.includes(el));

                // 2FA 验证方式单选组（如 MuseAuth 認証アプリ / リカバリーコード）
                const twoFactorRadios = allInputs
                    .filter(el => (el.type || '').toLowerCase() === 'radio' && !el.disabled)
                    .map((el, idx) => {
                        const row = el.closest('label, li, [role="radio"], div') || el.parentElement;
                        const txt = ((row?.innerText || el.value || el.name || '')).replace(/\\s+/g, ' ').trim().slice(0, 80);
                        return { idx, name: el.name || '', checked: !!el.checked, label: txt, ...center(el) };
                    })
                    .filter(r => r.w > 0 && r.h > 0);

                const findBtn = (re, maxLen = 44) => {
                    const hit = clickables.find(el => {
                        const t = labelOf(el);
                        return t && t.length <= maxLen && re.test(t);
                    });
                    return hit ? { text: labelOf(hit), ...center(hit), inForm: !!hit.closest('form') } : null;
                };

                // 提交按钮严格优先：1) 表单内 type=submit（即使暂 disabled 也返回状态，防止误点右上角导航栏「ログイン/登录」）
                const formSubmitEl = document.querySelector('form button[type="submit"], form input[type="submit"]');
                let submitInfo = null;
                if (formSubmitEl) {
                    const r = formSubmitEl.getBoundingClientRect();
                    if (r.width > 4 && r.height > 4) {
                        submitInfo = {
                            text: labelOf(formSubmitEl),
                            ...center(formSubmitEl),
                            disabled: !!formSubmitEl.disabled || formSubmitEl.getAttribute('aria-disabled') === 'true',
                            inForm: true,
                        };
                    }
                }
                if (!submitInfo) {
                    const submitRe = /^(次へ|続行|送信|確認|検証|完了|继续|下一步|提交|确认|验证|continue|next|verify|submit|confirm|send\\s*code|ログイン|サインイン|登录|登陆|log\\s*in|sign\\s*in)$/i;
                    const badRe = /(google|apple|facebook|github|作成|create|register|注册|忘|forgot|表示|show|hide|再送信|resend|重新发送|戻る|back|返回|privacy|プライバシー|terms|規約)/i;
                    const formCand = clickables.find(el => el.closest('form') && el.tagName !== 'A' && submitRe.test(labelOf(el)) && !badRe.test(labelOf(el)));
                    const pageCand = (!emailInput && !pwdInput && !singleOtp && !splitOtp.length)
                        ? clickables.find(el => el.tagName !== 'A' && submitRe.test(labelOf(el)) && !badRe.test(labelOf(el)) && el.getBoundingClientRect().top > 72)
                        : null;
                    const picked = formCand || pageCand;
                    if (picked) {
                        submitInfo = { text: labelOf(picked), ...center(picked), disabled: false, inForm: !!picked.closest('form') };
                    }
                }

                const hasAnyInput = Boolean(emailInput || pwdInput || singleOtp || splitOtp.length || twoFactorRadios.length);
                const loginEntryBtn = (!hasAnyInput) ? findBtn(/(ログイン|サインイン|登录|登陆|log\\s*in|sign\\s*in|開始|开始使用)/i, 24) : null;
                const usePwdBtn = findBtn(/(パスワードを使用|パスワードで|パスワードを使|改用密码|使用密码|密码登录|use\\s*password|log\\s*in\\s*with\\s*password|enter\\s*password|비밀번호.*사용)/i, 44);
                const useOtpBtn = findBtn(/(メールでコード|ワンタイム|コードを送信|確認コードを|認証コードを|验证码登录|邮箱验证码|发送验证码|获取验证码|send\\s*code|email.*code|one-time\\s*code|get\\s*a?\\s*code|login\\s*code)/i, 44);
                const tryAnotherBtn = findBtn(/(別の方法|他の方法|尝试其他方式|其他验证方式|其他方式|try\\s*another\\s*way|other\\s*ways|choose\\s*another)/i, 40);
                const authAppBtn = findBtn(/(認証アプリ|museauth|authenticator|身份验证器|验证器应用|code\\s*generator)/i, 44);
                const trustBtn = (!hasAnyInput) ? findBtn(/(このデバイスを信頼|信頼する|保存する|保存しない|後で|スキップ|信任此设备|信任|以后再说|暂不|跳过|trust\\s*this\\s*device|trust|not\\s*now|skip|save\\s*info|continue)/i, 32) : null;

                const isTotpContext = /(認証アプリ|museauth|authenticator|2段階|二段階|two-factor|2fa|totp|身份验证器|双重验证|ワンタイムパスワード|アプリ.*コード|app.*code|인증\\s*앱)/i.test(bodyText);
                const isEmailCodeContext = /(メール.*コード|に送信されたコード|コードを再送信|受信トレイ|inbox|resend.*code|重新发送|sent\\s*to|sent.*email|check\\s*your\\s*email|发送到.*邮箱|查看.*邮箱|邮箱验证码|確認コード.*送信|이메일.*코드)/i.test(bodyText);
                const alertEl = document.querySelector('[role="alert"], [aria-live="assertive"], .text-destructive, .text-red-500');
                const alertText = (alertEl?.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 140);
                const hasError = Boolean(alertText) || /(incorrect|wrong\\s*password|invalid\\s*code|too\\s*many|正しくありません|間違って|無効なコード|失敗しました|密码.*错|密码不正确|验证码.*错|验证码无效|次数过多)/i.test(bodyText);

                return JSON.stringify({
                    url: location.href,
                    body: bodyText.slice(0, 260),
                    email: emailInput ? { ...center(emailInput), val: emailInput.value || '' } : null,
                    pwd: pwdInput ? { ...center(pwdInput), valLen: (pwdInput.value || '').length } : null,
                    splitOtp: splitOtp.length >= 4 ? splitOtp.map(el => center(el)) : [],
                    singleOtp: singleOtp ? { ...center(singleOtp), val: singleOtp.value || '', isTiny: (singleOtp.getBoundingClientRect().width <= 6 || singleOtp.getBoundingClientRect().height <= 6) } : null,
                    twoFactorRadios,
                    submit: submitInfo,
                    loginEntry: loginEntryBtn,
                    usePwd: usePwdBtn,
                    useOtp: useOtpBtn,
                    tryAnother: tryAnotherBtn,
                    authApp: authAppBtn,
                    trust: trustBtn,
                    isTotpContext,
                    isEmailCodeContext,
                    hasError,
                    alertText,
                });
            })()"""

            deadline = time.monotonic() + 150.0
            email_attempts = 0
            pwd_attempts = 0
            code_attempts = 0
            radio_attempts = 0
            switch_clicks = 0
            used_codes: set[str] = set()
            captured_cookies: dict[str, str] = {}
            captured_exps: dict[str, int] = {}
            last_body_hint = ""
            last_alert_text = ""

            while time.monotonic() < deadline:
                cookies, exps = _read_muse_cookies(cdp, self.cfg.site_url)
                if cookies.get("hatch_sess"):
                    captured_cookies, captured_exps = cookies, exps
                    break

                st = _eval(inspect_page_js)
                if not isinstance(st, dict):
                    time.sleep(1.5)
                    continue

                body_hint = st.get("body") or ""
                if body_hint:
                    last_body_hint = body_hint
                if st.get("alertText"):
                    last_alert_text = st["alertText"]

                # 0) 首页未进入登录表单时，点击「登录 / ログイン / Log in」
                if st.get("loginEntry") and not st.get("email") and not st.get("pwd") and not st.get("singleOtp") and not st.get("splitOtp") and not st.get("twoFactorRadios"):
                    btn = st["loginEntry"]
                    _stage(f"点击登录入口（{btn.get('text')}）…", 30, body_hint)
                    _cdp_click_xy(btn["x"], btn["y"])
                    time.sleep(2.5)
                    continue

                # 1) 登录后可能出现的「信任此设备 / 以后再说 / 保存登录信息」提示页
                if st.get("trust") and (pwd_attempts > 0 or code_attempts > 0):
                    btn = st["trust"]
                    _stage(f"处理安全确认步骤（{btn.get('text')}）…", 84, body_hint)
                    _cdp_click_xy(btn["x"], btn["y"])
                    time.sleep(2.5)
                    continue

                # 2) 邮箱输入页（最多重试 3 次，输入后等待表单提交按钮异步启用再点）
                if st.get("email") and not st.get("pwd") and not st.get("singleOtp") and not st.get("splitOtp"):
                    if email_attempts < 3:
                        el = st["email"]
                        _stage(f"正在输入邮箱并等待提交按钮就绪（第 {email_attempts + 1} 次）…", 36, body_hint)
                        _clear_and_type_input("email", float(el["x"]), float(el["y"]), email, is_tiny=False)
                        clicked = _wait_form_submit_and_click(timeout=10.0)
                        email_attempts += 1
                        _stage(f"已填写邮箱并点击「{clicked}」，等待进入验证页…", 44, body_hint)
                        # 等待离开邮箱页（Muse 会先显示「コードを送信中...」再切换至下页）
                        for _ in range(10):
                            time.sleep(0.8)
                            st_chk = _eval(inspect_page_js)
                            if isinstance(st_chk, dict) and (
                                st_chk.get("pwd") or st_chk.get("singleOtp") or st_chk.get("splitOtp")
                                or st_chk.get("usePwd") or st_chk.get("twoFactorRadios") or not st_chk.get("email")
                            ):
                                break
                        continue

                # 3) 模式分流：密码模式但在默认邮箱验证码页 -> 点击「パスワードを使用 / 使用密码 / Use password」
                if eff_mode == "password" and password and pwd_attempts == 0 and not st.get("pwd"):
                    if st.get("usePwd") and switch_clicks < 4:
                        btn = st["usePwd"]
                        _stage(f"切换到密码登录方式（{btn.get('text')}）…", 50, body_hint)
                        _cdp_click_xy(btn["x"], btn["y"])
                        switch_clicks += 1
                        time.sleep(2.2)
                        continue
                    if (st.get("singleOtp") or st.get("splitOtp")) and st.get("tryAnother") and switch_clicks < 4 and not st.get("isTotpContext"):
                        btn = st["tryAnother"]
                        _stage(f"页面默认进入验证码，正在切换密码方式（{btn.get('text')}）…", 50, body_hint)
                        _cdp_click_xy(btn["x"], btn["y"])
                        switch_clicks += 1
                        time.sleep(2.2)
                        continue

                # 4) 模式分流：邮箱验证码模式但页面在密码页 -> 切回邮箱验证码
                if eff_mode == "otp" and not st.get("singleOtp") and not st.get("splitOtp"):
                    if st.get("useOtp") and switch_clicks < 4:
                        btn = st["useOtp"]
                        _stage(f"切换到邮箱验证码登录（{btn.get('text')}）…", 52, body_hint)
                        _cdp_click_xy(btn["x"], btn["y"])
                        switch_clicks += 1
                        time.sleep(2.8)
                        continue
                    if st.get("pwd") and st.get("tryAnother") and switch_clicks < 4:
                        btn = st["tryAnother"]
                        _stage(f"尝试切换到邮箱验证码方式（{btn.get('text')}）…", 52, body_hint)
                        _cdp_click_xy(btn["x"], btn["y"])
                        switch_clicks += 1
                        time.sleep(2.2)
                        continue

                # 5) 密码输入页
                if st.get("pwd") and password:
                    if pwd_attempts >= 2 and st.get("hasError"):
                        raise RuntimeError(f"密码校验未通过：{last_alert_text or body_hint[:140]}")
                    if pwd_attempts < 2:
                        el = st["pwd"]
                        _stage("检测到密码输入框，正在自动填入密码并提交…", 58, body_hint)
                        _clear_and_type_input("password", float(el["x"]), float(el["y"]), password, is_tiny=False)
                        clicked = _wait_form_submit_and_click(timeout=10.0)
                        pwd_attempts += 1
                        _stage(f"已提交密码（{clicked}），等待 2FA 或登录完成…", 65, body_hint)
                        for _ in range(10):
                            time.sleep(0.9)
                            c_now, _ = _read_muse_cookies(cdp, self.cfg.site_url)
                            if c_now.get("hatch_sess"):
                                break
                            st_chk = _eval(inspect_page_js)
                            if isinstance(st_chk, dict) and (
                                not st_chk.get("pwd") or st_chk.get("twoFactorRadios")
                                or st_chk.get("singleOtp") or st_chk.get("splitOtp") or st_chk.get("hasError")
                            ):
                                break
                        continue

                # 6) 2FA 验证方式选择页（单选框组如 MuseAuth (認証アプリ) / 按钮选择）
                radios = st.get("twoFactorRadios") or []
                if radios and not st.get("pwd") and not st.get("singleOtp") and not st.get("splitOtp") and radio_attempts < 3:
                    # 优先选择身份验证器（MuseAuth / 認証アプリ / Authenticator）
                    target_radio = next(
                        (r for r in radios if re.search(r"museauth|認証アプリ|authenticator|身份验证器|验证器|totp|app", r.get("label") or "", re.I)),
                        radios[0],
                    )
                    if not target_radio.get("checked"):
                        _stage(f"选择 2FA 验证方式（{target_radio.get('label') or '身份验证器'}）…", 68, body_hint)
                        _cdp_click_xy(float(target_radio["x"]), float(target_radio["y"]))
                        time.sleep(0.5)
                    clicked = _wait_form_submit_and_click(timeout=8.0)
                    radio_attempts += 1
                    _stage(f"已确认 2FA 验证方式并点击「{clicked}」，等待验证码输入框…", 71, body_hint)
                    time.sleep(2.5)
                    continue

                if pwd_attempts > 0 and totp_secret and not st.get("singleOtp") and not st.get("splitOtp") and st.get("authApp") and switch_clicks < 5:
                    btn = st["authApp"]
                    _stage(f"选择 2FA 身份验证器（{btn.get('text')}）…", 68, body_hint)
                    _cdp_click_xy(btn["x"], btn["y"])
                    switch_clicks += 1
                    time.sleep(2.5)
                    continue

                # 7) 验证码 / 2FA 输入页（支持 1x1 隐藏式 input-otp、单框与分格框）
                if (st.get("splitOtp") or st.get("singleOtp")):
                    if code_attempts >= 3 and st.get("hasError"):
                        raise RuntimeError(f"验证码 / 2FA 校验未通过：{last_alert_text or body_hint[:140]}")
                    if code_attempts < 4:
                        use_totp = False
                        if totp_secret:
                            if st.get("isTotpContext") or (eff_mode == "password" and pwd_attempts > 0 and not st.get("isEmailCodeContext")):
                                use_totp = True
                            elif not verify_url and not st.get("isEmailCodeContext"):
                                use_totp = True

                        code_val = ""
                        source_name = ""
                        if use_totp:
                            _stage("检测到 2FA 验证步骤，正在自动计算 6 位动态码…", 74, body_hint)
                            t_info = generate_totp(totp_secret)
                            if t_info and t_info.get("code"):
                                if t_info["code"] in used_codes or (t_info.get("remaining") or 30) <= 4:
                                    wait_s = min(32, max(2, int(t_info.get("remaining") or 4) + 1))
                                    _stage(f"等待下一个 2FA 动态码周期（约 {wait_s} 秒）…", 75, body_hint)
                                    time.sleep(wait_s)
                                    t_info = generate_totp(totp_secret) or t_info
                                code_val = t_info.get("code") or ""
                                source_name = "2FA 动态码"
                        elif verify_url:
                            _stage("检测到邮箱验证码步骤，正在轮询接码链接等待新验证码…", 74, body_hint)
                            fallback_code = ""
                            for poll_i in range(10):
                                codes = self._fetch_verify_codes(verify_url, proxy=proxy)
                                fresh = next((c for c in codes if c not in baseline_codes and c not in used_codes), "")
                                if fresh:
                                    code_val = fresh
                                    source_name = "接码新验证码"
                                    break
                                if not fallback_code:
                                    cand = next((c for c in codes if c not in used_codes), "")
                                    if cand:
                                        fallback_code = cand
                                _stage(f"正在等待邮箱新验证码到达（第 {poll_i + 1}/10 次轮询）…", 74 + min(6, poll_i), body_hint)
                                time.sleep(4.0)
                            if not code_val and fallback_code:
                                code_val = fallback_code
                                source_name = "接码最新验证码"

                        if not code_val and job_id:
                            code_val = self._wait_manual_code(
                                job_id,
                                "已进入邮箱验证码步骤，请在下方输入邮箱收到的 6 位验证码并点「提交验证码」：",
                                timeout=120.0,
                            )
                            source_name = "手动提交验证码"

                        if code_val and code_val not in used_codes:
                            used_codes.add(code_val)
                            code_attempts += 1
                            _stage(f"正在填入{source_name}（{code_val[:2]}****）并提交…", 82, body_hint)
                            if st.get("splitOtp"):
                                boxes = st["splitOtp"]
                                chars = list(code_val.replace(" ", ""))
                                for idx, box in enumerate(boxes):
                                    if idx < len(chars):
                                        _cdp_click_xy(float(box["x"]), float(box["y"]))
                                        time.sleep(0.08)
                                        cdp.send("Input.insertText", {"text": chars[idx]}, timeout=4)
                                        time.sleep(0.08)
                            elif st.get("singleOtp"):
                                box = st["singleOtp"]
                                _clear_and_type_input(
                                    "otp",
                                    float(box["x"]),
                                    float(box["y"]),
                                    code_val.replace(" ", ""),
                                    is_tiny=bool(box.get("isTiny")),
                                )
                            clicked = _wait_form_submit_and_click(timeout=7.0)
                            _stage(f"已提交{source_name}（{clicked}），等待下发会话凭证…", 87, body_hint)
                            for _ in range(10):
                                time.sleep(0.9)
                                c_now, _ = _read_muse_cookies(cdp, self.cfg.site_url)
                                if c_now.get("hatch_sess"):
                                    break
                            continue

                # 8) 过渡确认页（无任何输入框，但有可点击的表单主提交按钮）
                sub_only = st.get("submit")
                if (
                    not st.get("email") and not st.get("pwd") and not st.get("singleOtp")
                    and not st.get("splitOtp") and not radios
                    and isinstance(sub_only, dict) and not sub_only.get("disabled")
                    and switch_clicks < 6
                ):
                    _stage(f"点击确认/继续（{sub_only.get('text')}）…", 76, body_hint)
                    _cdp_click_xy(float(sub_only["x"]), float(sub_only["y"]))
                    switch_clicks += 1
                    time.sleep(2.5)
                    continue

                time.sleep(1.5)

            if not captured_cookies.get("hatch_sess"):
                page_hint = _eval("JSON.stringify({ text: (document.body?.innerText || '').replace(/\\s+/g,' ').trim().slice(0, 220) })")
                snippet = (page_hint or {}).get("text") if isinstance(page_hint, dict) else last_body_hint
                raise RuntimeError(
                    f"未能在超时前获取到登录凭证（当前模式：{eff_mode}；若该号实际使用另一种登录方式，请在弹窗中切换模式重试，或检查地区节点/人机验证）。页面提示：{snippet or '无'}"
                )

            _stage("已捕获登录凭证，正在核验会话有效性…", 90)
            eng = MuseEngine(self.cfg)
            verified_ok: bool | None = None
            try:
                verified = eng.renew_session_http(
                    captured_cookies,
                    captured_exps,
                    wake_vm=False,
                    **({"proxy": proxy} if proxy and proxy.get("server") else {}),
                )
                if verified.get("cookies"):
                    captured_cookies.update(verified["cookies"])
                if verified.get("cookies_exp"):
                    captured_exps.update(verified["cookies_exp"])
                verified_ok = True if verified.get("ok") else None
            except Exception as exc:
                log.warning("自动登录核验会话警告 (%s): %s", aid, exc)
                verified_ok = None

            now_ts = int(time.time())
            self.store.update_account(
                aid,
                cookies=captured_cookies,
                cookies_exp=captured_exps,
                expiry_anchor=now_ts,
                synced_at=now_ts,
                ok=verified_ok,
                note=(
                    f"已通过无头自动登录入库（{eff_mode}）"
                    if verified_ok
                    else f"已通过无头自动登录入库（{eff_mode}，会话待进一步核验）"
                ),
            )
            self.store.append_event(aid, "login", f"通过无头自动登录获取最新会话凭证（{eff_mode}模式）")
            self._notify_changed()

            if callable(post_login_cb):
                _stage("登录成功，正在自动刷新初始额度…", 95)
                try:
                    post_login_cb(aid)
                except Exception:
                    pass

            return {
                "ok": True,
                "account_id": aid,
                "mode": eff_mode,
                "cookie_count": len(captured_cookies),
                "message": "自动登录成功并已入库",
            }
        finally:
            if cdp is not None:
                try:
                    cdp.close()
                except Exception:
                    pass
            _reap_process(proc, log_fp, relay)
            _clear_profile_pid(profile_dir)

    def close_all(self):
        with self._lock:
            for login_sess in self._logins.values():
                login_sess.cancel_event.set()
                _reap_process(login_sess.proc, login_sess.log_fp, login_sess.relay)
                _clear_profile_pid(login_sess.profile_dir)
            for aid, sess in list(self._browsers.items()):
                sess.stop_event.set()
                _reap_process(sess.proc, sess.log_fp, sess.relay)
                _clear_profile_pid(sess.profile_dir)
            self._browsers.clear()
