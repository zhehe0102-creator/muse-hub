"""Muse Hub 桌面端一体化多账号工作台 — 独立后端模块。

职责：
1. 提供 /workspace-sidebar 独立工作台左侧双栏页面；
2. 为桌面端原生 WKWebView 池生成「WebKit/Safari 原生一致」的账号独立防关联指纹
   （真实 Safari UA、Apple WebGL、Intl/Date 时区隔离、Canvas/Audio/ClientRects/MediaDevices
   确定性隔离、WebRTC 双重防泄露），避免 Chrome UA 塞进 WebKit 内核导致的指纹撕裂；
3. 为每个账号托管独立的本地 HTTPProxyRelay 端口（兼容 SOCKS5 / 账密 / {account} 模板 /
   全局前置二级中转，失败绝不回退直连）；
4. 与主服务 browser_mutex 互斥联动：桌面工作台正在使用的账号自动避开后台 API 轮转；
5. 接收桌面端 WKWebView 捕获的新登录态或轮换 Cookie，回写账号库并自动纯 HTTP 刷额度。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

from fastapi import Body, Depends, HTTPException
from fastapi.responses import HTMLResponse

from browser_fingerprint import build_stealth_script
from muse_protocol import fetch_muse_quota_http
from proxy import HTTPProxyRelay

log = logging.getLogger("desktop_workspace")

_RELAY_LOCK = threading.Lock()
# account_id -> (resolved_proxy_dict, HTTPProxyRelay, last_used_monotonic)
_WEBVIEW_RELAYS: dict[str, tuple[dict, HTTPProxyRelay, float]] = {}
_RELAY_IDLE_TTL_SEC = 1800.0

_ACTIVE_LOCK = threading.Lock()
# account_id -> last_heartbeat_monotonic（超过 90 秒无心跳自动过期，防软件异常退出导致永久互斥）
_ACTIVE_WEBVIEW_ACCOUNTS: dict[str, float] = {}
_ACTIVE_TTL_SEC = 90.0

# 真实 macOS Safari 版本池（与 WKWebView WebKit 605.1.15 内核及 CFNetwork TLS 指纹完全一致）
_SAFARI_VERSIONS = (
    "17.4.1",
    "17.5",
    "17.6",
    "18.0.1",
    "18.1",
    "18.2",
    "18.3",
    "18.4",
)


def _reap_idle_relays():
    """回收长时间无心跳且已闲置超过 TTL 的本地中转端口，防止文件描述符与端口泄漏。"""
    now = time.monotonic()
    with _ACTIVE_LOCK:
        active_ids = {aid for aid, ts in _ACTIVE_WEBVIEW_ACCOUNTS.items() if (now - ts) <= _ACTIVE_TTL_SEC}
    stale: list[HTTPProxyRelay] = []
    with _RELAY_LOCK:
        for aid in list(_WEBVIEW_RELAYS.keys()):
            if aid in active_ids:
                continue
            proxy_cfg, relay, last_ts = _WEBVIEW_RELAYS[aid]
            if relay.closed or (now - last_ts) > _RELAY_IDLE_TTL_SEC:
                _WEBVIEW_RELAYS.pop(aid, None)
                stale.append(relay)
    for relay in stale:
        try:
            relay.close()
        except Exception:  # noqa: BLE001
            pass


def active_webview_account_ids() -> set[str]:
    """返回当前在桌面工作台处于打开/活跃状态的账号 ID（供 browser_mutex 避让 API 轮转）。"""
    now = time.monotonic()
    out: set[str] = set()
    expired: list[str] = []
    with _ACTIVE_LOCK:
        for aid, ts in _ACTIVE_WEBVIEW_ACCOUNTS.items():
            if (now - ts) <= _ACTIVE_TTL_SEC:
                out.add(aid)
            else:
                expired.append(aid)
        for aid in expired:
            _ACTIVE_WEBVIEW_ACCOUNTS.pop(aid, None)
    _reap_idle_relays()
    return out


def _mark_webview_active(aid: str):
    now = time.monotonic()
    with _ACTIVE_LOCK:
        _ACTIVE_WEBVIEW_ACCOUNTS[aid] = now
    with _RELAY_LOCK:
        entry = _WEBVIEW_RELAYS.get(aid)
        if entry:
            _WEBVIEW_RELAYS[aid] = (entry[0], entry[1], now)


def _unmark_webview_active(aid: str):
    with _ACTIVE_LOCK:
        _ACTIVE_WEBVIEW_ACCOUNTS.pop(aid, None)


def _clear_all_webview_active():
    with _ACTIVE_LOCK:
        _ACTIVE_WEBVIEW_ACCOUNTS.clear()


def _close_relay_for(aid: str):
    _unmark_webview_active(aid)
    with _RELAY_LOCK:
        entry = _WEBVIEW_RELAYS.pop(aid, None)
    if entry:
        relay = entry[1]
        try:
            relay.close()
        except Exception:  # noqa: BLE001
            pass


close_webview_relay = _close_relay_for


def close_all_webview_relays():
    _clear_all_webview_active()
    with _RELAY_LOCK:
        items = list(_WEBVIEW_RELAYS.values())
        _WEBVIEW_RELAYS.clear()
    for entry in items:
        relay = entry[1]
        try:
            relay.close()
        except Exception:  # noqa: BLE001
            pass


atexit.register(close_all_webview_relays)


def _ensure_relay_for(aid: str, resolved_proxy: dict | None) -> tuple[str | None, int | None]:
    """为指定账号确保一个托管的本地 HTTP CONNECT 中转端口（供 WKWebsiteDataStore.proxyConfigurations 使用）。"""
    _reap_idle_relays()
    if not resolved_proxy or not resolved_proxy.get("server"):
        with _RELAY_LOCK:
            entry = _WEBVIEW_RELAYS.pop(aid, None)
        if entry:
            try:
                entry[1].close()
            except Exception:  # noqa: BLE001
                pass
        return None, None

    now = time.monotonic()
    old_relay = None
    with _RELAY_LOCK:
        existing = _WEBVIEW_RELAYS.get(aid)
        if existing and existing[0] == resolved_proxy and not existing[1].closed:
            _WEBVIEW_RELAYS[aid] = (existing[0], existing[1], now)
            parsed = urlsplit(existing[1].url)
            return parsed.hostname, parsed.port
        if existing:
            old_relay = existing[1]
            _WEBVIEW_RELAYS.pop(aid, None)

    if old_relay is not None:
        try:
            old_relay.close()
        except Exception:  # noqa: BLE001
            pass

    relay = HTTPProxyRelay(resolved_proxy)
    redundant_relay = None
    with _RELAY_LOCK:
        prev = _WEBVIEW_RELAYS.get(aid)
        if prev and prev[0] == resolved_proxy and not prev[1].closed:
            # 并发调用方已建成同代理中转，关闭冗余实例并复用已返回端口，避免打断对方连接
            redundant_relay = relay
            relay = prev[1]
            _WEBVIEW_RELAYS[aid] = (prev[0], prev[1], now)
        else:
            if prev:
                redundant_relay = prev[1]
            _WEBVIEW_RELAYS[aid] = (dict(resolved_proxy), relay, now)
    if redundant_relay is not None:
        try:
            redundant_relay.close()
        except Exception:  # noqa: BLE001
            pass
    parsed = urlsplit(relay.url)
    return parsed.hostname, parsed.port


def build_unified_fingerprint_profile(fp: dict) -> tuple[str, str, str, dict]:
    """与独立 Chrome 浏览器 100% 共享同一份账号指纹（UA / Accept-Language / 屏幕 / CPU / 内存 / 时区 / 语言 / WebGL / Canvas / Audio / MediaDevices / ClientRects / WebRTC）。"""
    seed = int(fp.get("seed") or 1337)
    ua = str(fp.get("user_agent") or "")
    accept_lang = str(fp.get("accept_language") or fp.get("locale") or "en-US,en;q=0.9")
    stealth_script = build_stealth_script(fp, badge_info=None)
    summary = {
        "fp_id": str(fp.get("fp_id") or f"FP-{seed & 0xFFFF:04X}"),
        "sync_mode": "与独立 Chrome 浏览器 100% 一致",
        "user_agent": ua,
        "accept_language": accept_lang,
        "platform": str(fp.get("platform") or "MacIntel"),
        "timezone": str(fp.get("timezone") or "America/Los_Angeles"),
        "locale": str(fp.get("locale") or "en-US"),
        "screen": f"{int(fp.get('screen_width') or 1440)}×{int(fp.get('screen_height') or 900)}",
        "cores": int(fp.get("hardware_concurrency") or 8),
        "memory": int(fp.get("device_memory") or 8),
        "webgl": f"{fp.get('webgl_vendor') or ''} / {fp.get('webgl_renderer') or ''}",
        "seed_hash": f"{seed & 0xFFFFFFFF:08x}",
    }
    return ua, accept_lang, stealth_script, summary


def _stable_sandbox_uuid(aid: str) -> str:
    """与 macOS Swift 侧 SHA256(muse-hub-webview-store:<aid>) 保持完全一致的 UUID 字符串，便于核验展示。"""
    raw = bytearray(hashlib.sha256(f"muse-hub-webview-store:{aid}".encode("utf-8")).digest()[:16])
    raw[6] = (raw[6] & 0x0F) | 0x50
    raw[8] = (raw[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(raw))).upper()


def _proxy_config_signature(resolved_proxy: dict | None) -> str:
    """生成包含账号代理 + {account} 展开后账密 + 全局前置中转链在内的完整路由摘要，任何代理变更都能立刻触发工作台热更新。"""
    if not resolved_proxy or not resolved_proxy.get("server"):
        return "direct"
    blob = json.dumps(resolved_proxy, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:20]


def register_workspace_routes(
    app,
    *,
    cfg,
    store,
    auth,
    static_dir: str,
    resolve_effective_proxy,
    schedule_auto_sync,
    profiles=None,
):
    """将独立多号工作台路由挂载到 FastAPI 主应用（对原管理模块零侵入）。"""

    @app.get("/workspace-sidebar", response_class=HTMLResponse)
    def workspace_sidebar_page():
        path = os.path.join(static_dir, "workspace.html")
        try:
            with open(path, encoding="utf-8") as f:
                return HTMLResponse(f.read(), headers={"Cache-Control": "no-cache"})
        except OSError as exc:
            raise HTTPException(404, "工作台侧边栏页面缺失") from exc

    @app.get("/admin/accounts/{aid}/webview-fingerprint")
    def inspect_webview_fingerprint(aid: str, _=Depends(auth)):
        """纯只读核验该账号的独立指纹、沙盒 UUID 与代理路由（零副作用：不启中转端口、不触发活跃互斥）。"""
        acc = store.get_account(aid)
        if not acc:
            raise HTTPException(404, "账号不存在")
        resolved_proxy = resolve_effective_proxy(acc)
        proxy_mode = "本机直连"
        if resolved_proxy:
            parsed_p = urlsplit(resolved_proxy["server"])
            has_auth = bool(resolved_proxy.get("username") or resolved_proxy.get("password"))
            has_chain = bool(isinstance(resolved_proxy.get("upstream_chain"), dict) and resolved_proxy["upstream_chain"].get("server"))
            if parsed_p.scheme in ("socks5", "socks5h") and not has_auth and not has_chain:
                proxy_mode = "独立代理 (原生 SOCKS5)"
            elif has_chain:
                proxy_mode = "前置二级中转"
            else:
                proxy_mode = "独立代理"
        fp = store.ensure_account_fingerprint(aid)
        _, _, _, fp_summary = build_unified_fingerprint_profile(fp)
        fp_summary["proxy_mode"] = proxy_mode
        fp_summary["proxy_server"] = (acc.get("proxy") or {}).get("server") or ""
        fp_summary["sandbox_uuid"] = _stable_sandbox_uuid(aid)
        fp_summary["use_front_proxy"] = bool((acc.get("proxy") or {}).get("use_front_proxy"))
        chrome_open = False
        if profiles is not None:
            try:
                chrome_open = aid in profiles.list_open_browsers()
            except Exception:  # noqa: BLE001
                chrome_open = False
        return {
            "ok": True,
            "account_id": aid,
            "fingerprint": fp_summary,
            "proxy_mode": proxy_mode,
            "chrome_open": chrome_open,
        }

    @app.post("/admin/accounts/{aid}/webview-session")
    def prepare_webview_session(aid: str, _=Depends(auth)):
        """为桌面端内嵌 WKWebView 准备单个账号的隔离运行参数（Cookie + WebKit 一致指纹 + 代理中转端口）。"""
        acc = store.get_account(aid)
        if not acc:
            raise HTTPException(404, "账号不存在")

        resolved_proxy = resolve_effective_proxy(acc)
        proxy_scheme: str | None = None
        proxy_host: str | None = None
        proxy_port: int | None = None
        proxy_mode = "本机直连"
        if resolved_proxy:
            parsed_p = urlsplit(resolved_proxy["server"])
            has_auth = bool(resolved_proxy.get("username") or resolved_proxy.get("password"))
            has_chain = bool(isinstance(resolved_proxy.get("upstream_chain"), dict) and resolved_proxy["upstream_chain"].get("server"))
            # 无账密且无前置中转的本地/直连 SOCKS5 代理，直接交由 macOS 原生 Network.ProxyConfiguration(socksv5Proxy:) 内核级转发，避免多一层中转导致长连接 reset
            if parsed_p.scheme in ("socks5", "socks5h") and not has_auth and not has_chain:
                with _RELAY_LOCK:
                    entry = _WEBVIEW_RELAYS.pop(aid, None)
                if entry:
                    try:
                        entry[1].close()
                    except Exception:  # noqa: BLE001
                        pass
                proxy_scheme = "socks5"
                proxy_host = parsed_p.hostname
                proxy_port = parsed_p.port or 1080
                proxy_mode = "独立代理 (原生 SOCKS5)"
            else:
                try:
                    proxy_host, proxy_port = _ensure_relay_for(aid, resolved_proxy)
                    proxy_scheme = "http"
                    proxy_mode = "前置二级中转" if has_chain else "独立代理"
                except Exception as exc:  # noqa: BLE001
                    log.warning("为账号 %s 启动 WebView 代理中转失败: %s", aid, type(exc).__name__)
                    raise HTTPException(502, f"账号代理初始化失败（已拒绝直连）: {exc}") from exc
        else:
            with _RELAY_LOCK:
                entry = _WEBVIEW_RELAYS.pop(aid, None)
            if entry:
                try:
                    entry[1].close()
                except Exception:  # noqa: BLE001
                    pass

        _mark_webview_active(aid)
        fp = store.ensure_account_fingerprint(aid)
        unified_ua, accept_lang, stealth_script, fp_summary = build_unified_fingerprint_profile(fp)
        fp_summary["proxy_mode"] = proxy_mode
        fp_summary["proxy_server"] = (acc.get("proxy") or {}).get("server") or ""
        fp_summary["sandbox_uuid"] = _stable_sandbox_uuid(aid)
        fp_summary["use_front_proxy"] = bool((acc.get("proxy") or {}).get("use_front_proxy"))
        chrome_open = False
        if profiles is not None:
            try:
                chrome_open = aid in profiles.list_open_browsers()
            except Exception:  # noqa: BLE001
                chrome_open = False

        # 仅注入 Muse 核心会话与偏好 Cookie；严禁注入过期的 hatch_gw（旧 VM 路由缓存会触发 Proxygen AsyncSocketException errno=104）
        _SKIP_INJECT = {"hatch_gw", "__stripe_mid", "__stripe_sid", "ps_l", "ps_n", "datr", "wd", "dpr", "_fbp"}
        cookies = {
            str(k): str(v)
            for k, v in (acc.get("cookies") or {}).items()
            if k and v and str(k) not in _SKIP_INJECT
        }
        cookies_exp = {
            str(k): int(v)
            for k, v in (acc.get("cookies_exp") or {}).items()
            if k in cookies and isinstance(v, (int, float)) and int(v) > 0
        }
        sess_token = cookies.get("hatch_sess") or ""
        session_sig = hashlib.sha256(sess_token.encode("utf-8")).hexdigest()[:16] if sess_token else ""
        return {
            "ok": True,
            "account_id": aid,
            "label": acc.get("label") or acc.get("email") or aid,
            "email": acc.get("email") or "",
            "site_url": getattr(cfg, "site_url", "https://muse.ai/"),
            "cookies": cookies,
            "cookies_exp": cookies_exp,
            "session_signature": session_sig,
            "stealth_script": stealth_script,
            "user_agent": unified_ua,
            "accept_language": accept_lang,
            "fingerprint": fp_summary,
            "chrome_open": chrome_open,
            "proxy_configured": bool(resolved_proxy),
            "proxy_mode": proxy_mode,
            "proxy_signature": _proxy_config_signature(resolved_proxy),
            "proxy_scheme": proxy_scheme,
            "proxy_host": proxy_host,
            "proxy_port": proxy_port,
        }

    @app.post("/admin/accounts/{aid}/webview-heartbeat")
    def webview_heartbeat(aid: str, _=Depends(auth)):
        """刷新工作台活跃账号互斥租约（防止后台 API 轮转与桌面窗口撞号）。"""
        if store.get_account(aid):
            _mark_webview_active(aid)
        return {"ok": True}

    @app.post("/admin/accounts/{aid}/webview-cookies")
    def sync_webview_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
        """接收桌面端 WKWebView 捕获的最新 muse.ai Cookie，静默回写并按需刷新纯 HTTP 额度。"""
        acc = store.get_account(aid)
        if not acc:
            raise HTTPException(404, "账号不存在")

        _mark_webview_active(aid)
        raw_cookies = payload.get("cookies")
        raw_exps = payload.get("expires") or {}
        if not isinstance(raw_cookies, dict):
            raise HTTPException(400, "cookies 必须是对象")

        clean_cookies: dict[str, str] = {}
        for k, v in raw_cookies.items():
            ks = str(k or "").strip()
            vs = str(v or "").strip()
            if ks and vs:
                clean_cookies[ks] = vs

        if not clean_cookies.get("hatch_sess"):
            return {"ok": True, "updated": False, "reason": "no_session"}

        clean_exps: dict[str, int] = {}
        if isinstance(raw_exps, dict):
            for k, v in raw_exps.items():
                try:
                    iv = int(float(v))
                    if iv > 0:
                        clean_exps[str(k)] = iv
                except (TypeError, ValueError):
                    continue

        old_cookies = acc.get("cookies") or {}
        old_exps = acc.get("cookies_exp") or {}
        was_pending = not bool(old_cookies.get("hatch_sess"))
        sess_changed = old_cookies.get("hatch_sess") != clean_cookies.get("hatch_sess")
        vml_changed = old_cookies.get("hatch_vml") != clean_cookies.get("hatch_vml")
        exp_changed = (
            clean_exps.get("hatch_vml")
            and int(old_exps.get("hatch_vml") or 0) != int(clean_exps["hatch_vml"])
        )

        if not (was_pending or sess_changed or vml_changed or exp_changed or len(clean_cookies) > len(old_cookies)):
            return {"ok": True, "updated": False}

        merged_cookies = dict(old_cookies)
        merged_cookies.update(clean_cookies)
        merged_exps = dict(old_exps)
        merged_exps.update(clean_exps)

        now_ts = int(time.time())
        upd = {
            "cookies": merged_cookies,
            "cookies_exp": merged_exps,
            "synced_at": now_ts,
            "ok": True,
            "note": "桌面工作台实时同步会话",
        }
        if was_pending:
            upd["first_login_at"] = now_ts
        store.update_account(aid, **upd)
        schedule_auto_sync()

        need_quota = was_pending or sess_changed or not (acc.get("quota") or {}).get("found")
        if need_quota:
            def _bg_quota():
                try:
                    latest = store.get_account(aid)
                    if not latest:
                        return
                    q = fetch_muse_quota_http(latest.get("cookies") or {}, proxy=resolve_effective_proxy(latest))
                    if isinstance(q, dict) and q.get("found"):
                        q["checked_at"] = int(time.time())
                        store.update_account(aid, quota=q, ok=True)
                        schedule_auto_sync()
                except Exception as exc:  # noqa: BLE001
                    log.debug("桌面工作台后台刷额度跳过 (%s): %s", aid, type(exc).__name__)
            threading.Thread(target=_bg_quota, daemon=True, name=f"ws-quota-{aid}").start()

        return {"ok": True, "updated": True, "was_pending": was_pending}

    @app.delete("/admin/accounts/{aid}/webview-session")
    def close_webview_session(aid: str, _=Depends(auth)):
        """关闭指定账号的桌面 WebView 代理中转并解除 API 互斥。"""
        _close_relay_for(aid)
        return {"ok": True}

    @app.post("/admin/webview-sessions/close-all")
    def close_all_webview_sessions(_=Depends(auth)):
        """关闭所有桌面 WebView 托管代理中转并解除全部 API 互斥。"""
        close_all_webview_relays()
        return {"ok": True}
