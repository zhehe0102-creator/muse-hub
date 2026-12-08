"""Muse Hub 前端静态资源、跨端双向同步、网络模式、Cookie 静默保活续期与在线更新路由。"""
from __future__ import annotations

from typing import Any
import asyncio
import base64
import io
import ipaddress
import json
import os
import re
import shutil
import threading
import time
import urllib.parse

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from engine import MuseAuthError, MuseGenerationError, MuseSessionUnavailable
from muse_protocol import fetch_muse_quota_http
from routers._core import core

router = APIRouter()


# ------------------------- 前端页面 -------------------------
STATIC_DIR = os.path.join(core.BASE_DIR, "web")


@router.get("/static/{path:path}")
def static_files(path: str, request: Request):
    full = os.path.normpath(os.path.join(STATIC_DIR, path))
    if not full.startswith(os.path.normpath(STATIC_DIR) + os.sep):
        raise HTTPException(400, "invalid path")
    if not os.path.isfile(full):
        raise HTTPException(404, "not found")
    st = os.stat(full)
    etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return core.Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    ctype = ("text/css" if full.endswith(".css")
             else "application/javascript" if full.endswith(".js")
             else "image/svg+xml" if full.endswith(".svg")
             else "application/json" if full.endswith(".json")
             else "text/html; charset=utf-8" if full.endswith(".html")
             else "application/octet-stream")
    return FileResponse(full, media_type=ctype, headers={"Cache-Control": "no-cache", "ETag": etag})


@router.get("/manifest.json")
def web_manifest():
    p = os.path.join(STATIC_DIR, "manifest.json")
    if not os.path.isfile(p):
        raise HTTPException(404, "manifest missing")
    return FileResponse(p, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@router.get("/sw.js")
def web_service_worker():
    p = os.path.join(STATIC_DIR, "sw.js")
    if not os.path.isfile(p):
        raise HTTPException(404, "sw missing")
    return FileResponse(
        p,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


def _detect_lan_ips() -> list[str]:
    import socket
    ips: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.append(ip)
        finally:
            s.close()
    except OSError:
        pass
    try:
        hostname_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in hostname_ips:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def _detect_tailscale() -> dict:
    import subprocess
    ts_bin = shutil.which("tailscale") or ("/usr/local/bin/tailscale" if os.path.isfile("/usr/local/bin/tailscale") else "")
    if not ts_bin:
        return {"installed": False, "running": False, "ip": "", "dns": ""}
    try:
        out = subprocess.check_output([ts_bin, "status", "--json"], timeout=1.5, stderr=subprocess.DEVNULL)
        data = json.loads(out.decode("utf-8", errors="ignore"))
        self_node = data.get("Self") or {}
        ts_ips = [x for x in (self_node.get("TailscaleIPs") or []) if "." in str(x)]
        dns = str(self_node.get("DNSName") or "").rstrip(".")
        state = str(data.get("BackendState") or "")
        return {
            "installed": True,
            "running": state == "Running" and bool(ts_ips),
            "state": state,
            "ip": ts_ips[0] if ts_ips else "",
            "dns": dns,
        }
    except Exception:  # noqa: BLE001
        return {"installed": True, "running": False, "ip": "", "dns": ""}


@router.get("/admin/network-info")
def network_info(_=Depends(core.auth)):
    lan_ips = _detect_lan_ips()
    ts = _detect_tailscale()
    port = core.CFG.port
    lan_enabled = core.CFG.host in ("0.0.0.0", "::")
    public_base = (core.CFG.public_base or "").strip().rstrip("/")
    urls = [{"label": "本机访问", "url": f"http://127.0.0.1:{port}/admin", "kind": "local"}]
    if lan_enabled:
        for ip in lan_ips:
            urls.append({"label": f"局域网 ({ip})", "url": f"http://{ip}:{port}/admin", "kind": "lan"})
    if ts.get("running"):
        if ts.get("dns"):
            urls.append({"label": "Tailscale 跨网域名", "url": f"http://{ts['dns']}:{port}/admin", "kind": "tailscale"})
        if ts.get("ip"):
            urls.append({"label": "Tailscale IP", "url": f"http://{ts['ip']}:{port}/admin", "kind": "tailscale"})
    if public_base:
        urls.append({"label": "公网 / 穿透地址", "url": f"{public_base}/admin", "kind": "public"})
    return {
        "host": core.CFG.host,
        "port": port,
        "lan_enabled": lan_enabled,
        "lan_ips": lan_ips,
        "tailscale": ts,
        "public_base": public_base,
        "urls": urls,
    }


@router.post("/admin/network-mode")
def update_network_mode(payload: dict = Body(...), _=Depends(core.auth)):
    changes = []
    if "lan_enabled" in payload:
        target_host = "0.0.0.0" if bool(payload.get("lan_enabled")) else "127.0.0.1"
        core._persist_env("MUSE2API_HOST", target_host)
        changes.append(f"MUSE2API_HOST={target_host}")
    if "public_base" in payload and payload.get("public_base") is not None:
        pb = str(payload.get("public_base")).strip().rstrip("/")
        core._persist_env("MUSE2API_PUBLIC_BASE", pb)
        core.CFG.public_base = pb
        changes.append("MUSE2API_PUBLIC_BASE")
    return {
        "ok": True,
        "changes": changes,
        "restart_required": "lan_enabled" in payload,
        "message": "配置已写入 .env；若切换了监听地址请重启服务生效",
    }


@router.post("/admin/server/restart")
def restart_server_self(_=Depends(core.auth)):
    """网页端一键重启本地后台服务（无需手动执行命令行脚本）。"""
    import subprocess
    script = os.path.join(core.BASE_DIR, "start.sh")
    if not os.path.isfile(script):
        raise HTTPException(400, "当前运行环境无 start.sh（如为 Docker 部署请由容器编排重启）")
    cmd = f"sleep 0.6; cd {json.dumps(core.BASE_DIR)} && /bin/bash ./start.sh restart >/dev/null 2>&1"
    subprocess.Popen(
        ["/bin/bash", "-c", cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"ok": True, "message": "正在后台重启服务，页面将在 2 秒后自动恢复连接…"}


_AUTO_SYNC_LOCK = threading.Lock()
_AUTO_SYNC_RUNNING = False


def _is_private_or_tailscale_host(host: str) -> bool:
    h = (host or "").strip().lower()
    if not h or h in ("localhost", "127.0.0.1", "::1") or h.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_link_local:
            return False
        if ip.is_loopback or ip.is_private:
            return True
        # Tailscale / CGNAT 100.64.0.0/10
        if isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
    except ValueError:
        return False
    return False


def _validate_remote_sync_url(url: str, allow_insecure_http: bool = False):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "远程地址必须以 http:// 或 https:// 开头")
    if url.startswith("http://"):
        parsed = urllib.parse.urlsplit(url)
        env_allow = os.environ.get("MUSE2API_ALLOW_INSECURE_SYNC", "").strip() == "1"
        if not (allow_insecure_http or env_allow or _is_private_or_tailscale_host(parsed.hostname or "")):
            raise HTTPException(
                400,
                "出于账号凭据安全考虑，公网远程同步必须使用 https://（仅本机、私网或 Tailscale 内网允许 http://）",
            )


def _run_auto_sync_once() -> dict | None:
    """带互斥锁执行一次远端双向同步（供写后推送、定时拉取与前端点刷新时复用）。"""
    global _AUTO_SYNC_RUNNING
    cfg = core.store.get_setting("remote_sync", {}) or {}
    if not cfg.get("auto_sync") or not (cfg.get("remote_url") or "").strip():
        return None
    with _AUTO_SYNC_LOCK:
        if _AUTO_SYNC_RUNNING:
            return None
        _AUTO_SYNC_RUNNING = True
    try:
        return _execute_remote_sync({}, periodic=True)
    finally:
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_RUNNING = False


def _schedule_auto_sync():
    """若已开启自动双向同步，则在后台线程静默同步到远程节点（绝不阻塞前端请求）。"""
    cfg = core.store.get_setting("remote_sync", {}) or {}
    if not cfg.get("auto_sync") or not (cfg.get("remote_url") or "").strip():
        return

    def _run():
        try:
            _run_auto_sync_once()
        except Exception as exc:  # noqa: BLE001
            core.log.warning("自动远程同步失败: %s", exc)

    threading.Thread(target=_run, daemon=True, name="muse-auto-sync").start()


async def _periodic_sync_loop():
    """后台定时双向拉取与推送循环（每 45 秒静默同步一次，确保 Mac / VPS / Cloudflare 三端全自动一致）。"""
    await asyncio.sleep(4)
    while True:
        try:
            cfg = core.store.get_setting("remote_sync", {}) or {}
            if cfg.get("auto_sync") and (cfg.get("remote_url") or "").strip():
                res = await asyncio.to_thread(_run_auto_sync_once)
                if isinstance(res, dict):
                    loc = res.get("local") or {}
                    rem = res.get("remote") or {}
                    if (loc.get("added") or loc.get("updated") or rem.get("added") or rem.get("updated")):
                        core.log.info("【多端自动同步】%s", res.get("message") or "已同步")
        except Exception as exc:  # noqa: BLE001
            core.log.warning("【多端定时同步】异常: %s", exc)
        await asyncio.sleep(45)


@router.get("/admin/sync/export")
def export_sync_snapshot(_=Depends(core.auth)):
    return core.store.export_sync_snapshot()


@router.post("/admin/sync/merge")
def merge_sync_snapshot_endpoint(payload: dict = Body(...), _=Depends(core.auth)):
    accounts = payload.get("accounts")
    deleted = payload.get("deleted")
    if not isinstance(accounts, list):
        raise HTTPException(400, "accounts 必须是列表")
    local_cfg = core.store.get_setting("remote_sync", {}) or {}
    # 双方均同意才同步代理：本机关闭 include_proxy 时永远拒绝远端覆盖本机代理
    local_allow = bool(local_cfg.get("include_proxy", False))
    req_inc = payload.get("include_proxy")
    include_proxy = local_allow and (bool(req_inc) if req_inc is not None else True)
    res = core.store.merge_sync_snapshot(
        accounts,
        deleted if isinstance(deleted, dict) else None,
        include_proxy=include_proxy,
    )
    snap = core.store.export_sync_snapshot()
    return {"ok": True, "summary": res, "snapshot": snap}


@router.get("/admin/sync/config")
def get_sync_config(_=Depends(core.auth)):
    cfg = core.store.get_setting("remote_sync", {}) or {}
    return {
        "remote_url": cfg.get("remote_url") or "",
        "has_key": bool(cfg.get("remote_key")),
        "auto_sync": bool(cfg.get("auto_sync")),
        "include_proxy": bool(cfg.get("include_proxy", False)),
        "last_sync_at": cfg.get("last_sync_at"),
        "last_result": cfg.get("last_result") or "",
    }


@router.put("/admin/sync/config")
def put_sync_config(payload: dict = Body(...), _=Depends(core.auth)):
    prev = core.store.get_setting("remote_sync", {}) or {}
    remote_url = str(payload.get("remote_url") or "").strip().rstrip("/")
    remote_key = payload.get("remote_key")
    if remote_key is None or remote_key == "":
        resolved_key = prev.get("remote_key") or "" if remote_url == prev.get("remote_url") else ""
    else:
        resolved_key = str(remote_key).strip()
    auto_sync = bool(payload["auto_sync"]) if "auto_sync" in payload else bool(prev.get("auto_sync"))
    include_proxy = bool(payload["include_proxy"]) if "include_proxy" in payload else bool(prev.get("include_proxy", False))
    new_cfg = {
        "remote_url": remote_url,
        "remote_key": resolved_key,
        "auto_sync": auto_sync,
        "include_proxy": include_proxy,
        "last_sync_at": prev.get("last_sync_at"),
        "last_result": prev.get("last_result") or "",
    }
    if remote_url:
        _validate_remote_sync_url(remote_url, allow_insecure_http=bool(payload.get("allow_insecure_http")))
    core.store.set_setting("remote_sync", new_cfg)
    return {
        "ok": True,
        "remote_url": remote_url,
        "has_key": bool(resolved_key),
        "auto_sync": auto_sync,
        "include_proxy": include_proxy,
    }


def _execute_remote_sync(payload: dict, periodic: bool = False) -> dict:
    """与远程 Muse Hub 节点执行双向增量同步（拉取合并后推送回远端）。"""
    import requests

    cfg = core.store.get_setting("remote_sync", {}) or {}
    remote_url = str(payload.get("remote_url") or cfg.get("remote_url") or "").strip().rstrip("/")
    remote_key = str(payload.get("remote_key") or cfg.get("remote_key") or "").strip()
    include_proxy = bool(payload["include_proxy"]) if "include_proxy" in payload else bool(cfg.get("include_proxy", False))
    if not remote_url:
        raise HTTPException(400, "请先填写远程 Muse Hub 地址（例如 https://your-host:18620）")
    _validate_remote_sync_url(remote_url, allow_insecure_http=bool(payload.get("allow_insecure_http")))

    headers = {"Content-Type": "application/json"}
    if remote_key:
        headers["Authorization"] = f"Bearer {remote_key}"

    try:
        r_pull = requests.get(f"{remote_url}/admin/sync/export", headers=headers, timeout=15, allow_redirects=False)
        if r_pull.status_code in (301, 302, 303, 307, 308):
            raise HTTPException(400, "远程节点返回重定向，已出于密钥安全拦截（请填写最终直连地址）")
        if r_pull.status_code == 401:
            raise HTTPException(400, "远程节点密钥验证失败 (401)")
        r_pull.raise_for_status()
        remote_snap = r_pull.json()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"连接远程节点失败: {exc}") from exc

    local_summary = core.store.merge_sync_snapshot(
        remote_snap.get("accounts") or [],
        remote_snap.get("deleted") if isinstance(remote_snap.get("deleted"), dict) else None,
        include_proxy=include_proxy,
    )
    merged_snap = core.store.export_sync_snapshot()
    push_accounts = merged_snap["accounts"]
    if not include_proxy:
        # 剥离本机代理再推送，确保不把 Mac 的 127.0.0.1 代理覆盖到远端 VPS
        push_accounts = [
            {k: v for k, v in a.items() if k not in ("proxy", "proxy_status")}
            for a in push_accounts
        ]

    try:
        r_push = requests.post(
            f"{remote_url}/admin/sync/merge",
            headers=headers,
            json={
                "accounts": push_accounts,
                "deleted": merged_snap["deleted"],
                "include_proxy": include_proxy,
            },
            timeout=15,
            allow_redirects=False,
        )
        if r_push.status_code in (301, 302, 303, 307, 308):
            raise HTTPException(400, "远程同步接口返回重定向，已出于安全拦截")
        r_push.raise_for_status()
        push_data = r_push.json()
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"本地已合入远端数据，但回推远端失败: {exc}") from exc

    now_ts = int(time.time())
    remote_summary = push_data.get("summary") or {}
    any_change = bool(
        local_summary.get("added") or local_summary.get("updated") or local_summary.get("deleted")
        or remote_summary.get("added") or remote_summary.get("updated") or remote_summary.get("deleted")
    )
    msg = (
        f"同步成功 · 本地(+{local_summary['added']}/更新{local_summary['updated']})"
        f" · 远端(+{remote_summary.get('added', 0)}/更新{remote_summary.get('updated', 0)})"
        + ("" if include_proxy else " · 已保留各端本机代理")
    )
    # 定时空同步不再每 45 秒重写 settings.json，仅在有实际变更、手动触发或间隔超 10 分钟时落盘；回写前重读最新配置防覆盖
    latest_cfg = core.store.get_setting("remote_sync", {}) or {}
    prev_sync_at = int(latest_cfg.get("last_sync_at") or cfg.get("last_sync_at") or 0)
    if (not periodic) or any_change or (now_ts - prev_sync_at >= 600):
        merged_cfg = dict(latest_cfg)
        if not periodic:
            merged_cfg["remote_url"] = remote_url
            merged_cfg["remote_key"] = remote_key
            merged_cfg["include_proxy"] = include_proxy
        else:
            merged_cfg.setdefault("remote_url", remote_url)
            merged_cfg.setdefault("remote_key", remote_key)
            merged_cfg.setdefault("include_proxy", include_proxy)
        merged_cfg["auto_sync"] = bool(latest_cfg.get("auto_sync", cfg.get("auto_sync")))
        merged_cfg["last_sync_at"] = now_ts
        merged_cfg["last_result"] = msg
        core.store.set_setting("remote_sync", merged_cfg)
    return {
        "ok": True,
        "local": local_summary,
        "remote": remote_summary,
        "last_sync_at": now_ts,
        "message": msg,
    }


@router.post("/admin/sync/remote")
def sync_with_remote(payload: dict = Body(default={}), _=Depends(core.auth)):
    """与远程 Muse Hub 节点执行双向增量同步（拉取合并后推送回远端，与定时同步共享互斥锁）。"""
    global _AUTO_SYNC_RUNNING
    with _AUTO_SYNC_LOCK:
        if _AUTO_SYNC_RUNNING:
            raise HTTPException(409, "当前已有远程同步正在执行，请稍后再试")
        _AUTO_SYNC_RUNNING = True
    try:
        return _execute_remote_sync(payload, periodic=False)
    finally:
        with _AUTO_SYNC_LOCK:
            _AUTO_SYNC_RUNNING = False


def _admin_html() -> str:
    for p in (os.path.join(STATIC_DIR, "index.html"), os.path.join(core.BASE_DIR, "admin.html")):
        try:
            with open(p, encoding="utf-8") as f:
                return f.read()
        except OSError:
            continue
    return ("<!doctype html><meta charset=utf-8><body style='background:#0b0f19;"
            "color:#e6e8ee;font-family:system-ui;padding:40px'>"
            "<h2>Muse Hub</h2><p>管理页面文件缺失。</p>"
            "<p>接口可用：<code>/v1/images/generations</code>、"
            "<code>/v1/videos</code></p></body>")


@router.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@router.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@router.get("/classic", response_class=HTMLResponse)
def classic_admin_page():
    p = os.path.join(core.BASE_DIR, "admin.html")
    try:
        with open(p, encoding="utf-8") as f:
            return HTMLResponse(f.read(), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    except OSError:
        raise HTTPException(404, "经典版管理页面文件不存在") from None



# ------------------------- 账号自动保活与静默续期 -------------------------
KEEPALIVE_LOCK = asyncio.Lock()
KEEPALIVE_STATE = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "next_run": None,
}


def _probe_account_sync(aid: str, check_quota: bool = False, wake_vm: bool | None = None) -> dict:
    """Verify the upstream session through this account's saved route."""
    try:
        with core._account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            should_wake = (not getattr(core.CFG, "conservative_mode", False)) if wake_vm is None else wake_vm
            res = core.engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=should_wake,
                                            **({"proxy": core._account_proxy(acc)} if core._account_proxy(acc) else {}))
            meta = res.get("session_meta") or {}
            res_ok = bool(res.get("ok"))
            core.store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=res_ok,
                synced_at=int(time.time()),
                session_meta=meta,
            )
            vm_state = res.get("vm_state") or "RUNNING"
            core.store.touch_keepalive(
                aid,
                res_ok,
                f"会话有效 · 自动保活 (VM: {vm_state})"
                if res_ok
                else f"保活状态异常 ({res.get('status') or 'unknown'})",
            )
            quota = acc.get("quota")
            if check_quota:
                try:
                    http_q = fetch_muse_quota_http(res["cookies"], proxy=core._account_proxy(acc))
                    if isinstance(http_q, dict) and http_q.get("found"):
                        http_q["checked_at"] = int(time.time())
                        quota = http_q
                        core.store.update_account(aid, quota=quota)
                    elif core.GEN_LOCK.acquire(blocking=False):
                        try:
                            core.engine.start()
                            quota = core.engine.quota(res["cookies"], res["cookies_exp"],
                                                 account_id=aid, prefer_http=False)
                            if not quota.get("found"):
                                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                            quota["checked_at"] = int(time.time())
                            core.store.update_account(aid, quota=quota)
                        finally:
                            core.GEN_LOCK.release()
                except Exception as qe:  # noqa: BLE001
                    core.log.warning("读取账号 %s 额度失败: %s", aid, qe)
            updated = core.store.get_account(aid) or {}
            return {
                "ok": True,
                "id": aid,
                "label": acc.get("label", aid),
                "vm_id": res.get("vm_id"),
                "vm_state": vm_state,
                "wake_ok": res.get("wake_ok"),
                "expires_at": updated.get("expires_at"),
                "quota": quota,
            }
    except HTTPException as exc:
        return {"ok": False, "id": aid, "busy": exc.status_code == 409, "error": str(exc.detail)}
    except MuseAuthError as exc:
        core.store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        core._persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        core.store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        core.store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}


async def run_keepalive_all(force: bool = False) -> dict:
    """执行账号保活：force=True 时强制刷新所有启用账号，否则刷新临期/未检账号并保持 VM 热备。"""
    async with KEEPALIVE_LOCK:
        now = int(time.time())
        KEEPALIVE_STATE["running"] = True
        KEEPALIVE_STATE["last_run"] = now
        results = []
        skipped = []

        try:
            include_disabled = getattr(core.CFG, "keepalive_disabled_accounts", False)
            conservative = getattr(core.CFG, "conservative_mode", False)
            ab_cfg = core.store.get_antiban_config()
            same_proxy_limit = bool(ab_cfg.get("same_proxy_one_per_cycle", True)) and not force
            interval_min = int(ab_cfg.get("keepalive_interval_min", 15))
            interval_sec = 12 * 3600 if conservative else 6 * 3600
            expiry_window = 24 * 3600 if conservative else 36 * 3600
            accounts = [
                a for a in core.store.list_accounts()
                if (include_disabled or a.get("enabled", True)) and not a.get("pending") and a.get("cookie_count")
            ]
            # 紧急程度排序：异常/未检 > 最临期 > 最久未保活，保证同代理防限流时优先续期最紧急的号
            accounts.sort(key=lambda a: (
                0 if a.get("ok") is not True else 1,
                int(a.get("expires_at") or (now + 9999999)),
                int(a.get("last_keepalive") or 0),
            ))
            seen_proxy_keys: set[str] = set()
            for a in accounts:
                aid = a["id"]
                label = a.get("label", aid)
                exp_at = a.get("expires_at")
                last_ka = a.get("last_keepalive") or 0

                needs_run = (
                    force
                    or not last_ka
                    or ((now - last_ka) > interval_sec and
                        (not exp_at or exp_at - now < expiry_window or
                         a.get("ok") is not True))
                )
                if not needs_run:
                    skipped.append({"id": aid, "label": label, "reason": "会话充足且近期已保活"})
                    continue

                # 若账号正忙或打开了独立窗口，跳过且不消耗该代理本轮的同代理防限流名额
                if aid in core.ACCOUNT_POOL.busy_snapshot() or aid in core.profiles.list_open_browsers():
                    skipped.append({"id": aid, "label": label, "reason": "账号正在使用中，跳过本轮保活"})
                    continue

                if same_proxy_limit:
                    p_info = a.get("proxy") if isinstance(a.get("proxy"), dict) else {}
                    p_srv = str(p_info.get("server") or "").strip().lower()
                    # 带 {account} 模板的代理每个账号都有独立会话出口，不视为同代理冲突
                    p_usr = str(p_info.get("username") or "")
                    has_dyn_tpl = "{account" in p_usr or "{email_user}" in p_usr
                    proxy_key = "direct" if not p_srv else (f"tpl:{aid}" if has_dyn_tpl else f"{p_srv}|{p_usr}")
                    if proxy_key in seen_proxy_keys:
                        skipped.append({"id": aid, "label": label, "reason": "同代理防限流：本轮该代理已执行保活，顺延下轮"})
                        continue
                    seen_proxy_keys.add(proxy_key)

                core.log.info("【自动保活】正在为账号 %s (%s) 执行轻量续期...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                core.log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
                await asyncio.sleep(0.5)

            summary = {
                "checked_at": now,
                "refreshed_count": len(results),
                "refreshed": results,
                "skipped_count": len(skipped),
                "skipped": skipped,
                "same_proxy_one_per_cycle": same_proxy_limit,
            }
            KEEPALIVE_STATE["last_result"] = summary
            KEEPALIVE_STATE["interval_min"] = interval_min
            KEEPALIVE_STATE["next_run"] = (now + interval_min * 60) if interval_min > 0 else None
            return summary
        finally:
            KEEPALIVE_STATE["running"] = False


def _warmup_browser_sync():
    """后台静默预热浏览器与首个可用账号的 WebSocket 隧道，使重启后首条请求也秒回。"""
    if getattr(core.engine, "current_acc_id", None) and core.engine.page is not None:
        return
    if not core.GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = core.ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        core.log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        core._bind_account_proxy(acc)
        refreshed = core._renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        core.engine.start()
        core.engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        core.log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        core.log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        try:
            core.engine.close_current_page()
        except Exception:  # noqa: BLE001
            pass
        try:
            core._clear_account_proxy()
        except Exception:  # noqa: BLE001
            pass
        if acc:
            try:
                core.ACCOUNT_POOL.release(acc["id"])
            except Exception:  # noqa: BLE001
                pass
        try:
            core.GEN_LOCK.release()
        except Exception:  # noqa: BLE001
            pass


AUTO_RELOGIN_LOCK = asyncio.Lock()
AUTO_RELOGIN_STATE: dict[str, Any] = {
    "running": False,
    "last_run": None,
    "last_result": None,
    "current_account": "",
}


def _classify_cookie_tier(acc: dict, now_ts: int, lead_hours: int) -> str:
    """将账号按 Cookie 健康寿命分为红/黄/绿/灰四档：critical | warn | ok | pending。"""
    if acc.get("pending") or not acc.get("cookie_count"):
        return "pending"
    if acc.get("ok") is False:
        return "critical"
    exp_at = acc.get("expires_at")
    if not exp_at:
        return "warn"
    left_sec = int(exp_at) - now_ts
    if left_sec <= max(1, lead_hours) * 3600:
        return "critical"
    if left_sec <= 24 * 3600:
        return "warn"
    return "ok"


def _build_cookie_lifecycle_payload() -> dict:
    """组装 Cookie 实测/估算生命周期看板数据（按剩余寿命升序排列）。"""
    now_ts = int(time.time())
    cfg = core.store.get_auto_relogin_config()
    lead_h = int(cfg.get("lead_hours") or 6)
    max_fails = int(cfg.get("max_consecutive_fails") or 3)
    open_map = core.profiles.list_open_browsers()
    all_accounts = core.store.list_accounts()

    counts = {
        "total": len(all_accounts),
        "logged_in": 0,
        "critical": 0,
        "warn": 0,
        "ok": 0,
        "pending": 0,
        "measured": 0,
        "estimated": 0,
        "unknown": 0,
        "auto_eligible": 0,
    }
    rows: list[dict] = []
    for a in all_accounts:
        aid = a["id"]
        tier = _classify_cookie_tier(a, now_ts, lead_h)
        counts[tier] += 1
        if not a.get("pending") and a.get("cookie_count"):
            counts["logged_in"] += 1
            src = a.get("expiry_source") or "unknown"
            if src in ("measured", "estimated", "unknown"):
                counts[src] += 1
        if a.get("auto_relogin_eligible"):
            counts["auto_eligible"] += 1

        exp_at = a.get("expires_at")
        left_sec = (int(exp_at) - now_ts) if exp_at else None
        sess_at = a.get("session_expires_at")
        sess_left_sec = (int(sess_at) - now_ts) if sess_at else None
        ar = a.get("auto_relogin") or {}
        paused_by_fails = int(ar.get("fail_count") or 0) >= max_fails
        recommended_renew_at = (int(exp_at) - lead_h * 3600) if exp_at else None
        rows.append({
            "id": aid,
            "label": a.get("label") or a.get("email") or aid,
            "email": a.get("email") or "",
            "enabled": bool(a.get("enabled", True)),
            "pending": bool(a.get("pending")),
            "ok": a.get("ok"),
            "tier": tier,
            "expires_at": exp_at,
            "vml_expires_at": a.get("vml_expires_at"),
            "left_sec": left_sec,
            "expiry_source": a.get("expiry_source") or "unknown",
            "session_expires_at": sess_at,
            "session_left_sec": sess_left_sec,
            "last_keepalive": a.get("last_keepalive"),
            "synced_at": a.get("synced_at"),
            "recommended_renew_at": recommended_renew_at,
            "is_open": bool(open_map.get(aid)),
            "auto_relogin_eligible": bool(a.get("auto_relogin_eligible")),
            "auto_relogin_strategy": a.get("auto_relogin_strategy") or "manual_only",
            "auto_relogin": {
                **ar,
                "paused": paused_by_fails,
            },
            "note": a.get("note") or "",
        })

    tier_order = {"critical": 0, "warn": 1, "ok": 2, "pending": 3}
    rows.sort(key=lambda r: (
        0 if r["enabled"] else 1,
        tier_order.get(r["tier"], 9),
        r["left_sec"] if r["left_sec"] is not None else 9_999_999_999,
    ))
    return {
        "now": now_ts,
        "summary": counts,
        "config": cfg,
        "state": dict(AUTO_RELOGIN_STATE),
        "keepalive_state": {
            "running": KEEPALIVE_STATE.get("running", False),
            "last_run": KEEPALIVE_STATE.get("last_run"),
            "next_run": KEEPALIVE_STATE.get("next_run"),
        },
        "items": rows,
    }


async def run_auto_relogin_sweep(force_aid: str | None = None, ignore_enabled: bool = False) -> dict:
    """扫描临期或认证失效且具备无人值守凭据的账号，错峰执行无头自动续登。"""
    cfg = core.store.get_auto_relogin_config()
    if not ignore_enabled and not force_aid and not cfg.get("enabled"):
        return {"skipped": True, "reason": "临期自动无头续登未开启"}
    if AUTO_RELOGIN_LOCK.locked():
        return {"busy": True, "message": "已有自动无头续登任务正在运行中，请稍候"}

    async with AUTO_RELOGIN_LOCK:
        now = int(time.time())
        lead_sec = int(cfg.get("lead_hours") or 6) * 3600
        on_auth_error = bool(cfg.get("on_auth_error", True))
        max_fails = int(cfg.get("max_consecutive_fails") or 3)
        interval_sec = int(cfg.get("interval_sec") or 30)
        max_per_cycle = int(cfg.get("max_per_cycle") or 3)

        AUTO_RELOGIN_STATE["running"] = True
        AUTO_RELOGIN_STATE["last_run"] = now
        AUTO_RELOGIN_STATE["current_account"] = ""

        candidates: list[dict] = []
        skipped: list[dict] = []
        results: list[dict] = []

        try:
            accounts = core.store.list_accounts()
            for a in accounts:
                aid = a["id"]
                label = a.get("label") or a.get("email") or aid
                if force_aid and aid != force_aid:
                    continue
                if not a.get("enabled", True) and not force_aid:
                    continue
                if (a.get("pending") or not a.get("cookie_count")) and not force_aid:
                    continue
                if not a.get("auto_relogin_eligible"):
                    if force_aid:
                        skipped.append({"id": aid, "label": label, "reason": "缺少密码或接码链接，不支持无人值守续登"})
                    continue

                ar = a.get("auto_relogin") or {}
                exp_at = a.get("expires_at")
                left_sec = (int(exp_at) - now) if exp_at else None
                is_expiring = (left_sec is not None and left_sec <= lead_sec)
                is_auth_bad = bool(on_auth_error and a.get("ok") is False)

                if not force_aid:
                    if not (is_expiring or is_auth_bad):
                        continue
                    if ar.get("in_cooldown"):
                        skipped.append({"id": aid, "label": label, "reason": "处于失败退避冷却期"})
                        continue
                    if int(ar.get("fail_count") or 0) >= max_fails:
                        skipped.append({"id": aid, "label": label, "reason": f"连续失败已达 {max_fails} 次，已暂停"})
                        continue

                if core.profiles.is_account_open(aid):
                    skipped.append({"id": aid, "label": label, "reason": "独立可见 Chrome 窗口打开中"})
                    continue
                if aid in core.ACCOUNT_POOL.busy_accounts or core.profiles.is_auto_login_running(aid):
                    skipped.append({"id": aid, "label": label, "reason": "账号正忙或已有登录任务"})
                    continue

                reason = "手动触发续登" if force_aid else (
                    "认证失效(ok=False)" if is_auth_bad else f"临期(剩 {round((left_sec or 0) / 3600.0, 1)}h)"
                )
                candidates.append({
                    "id": aid,
                    "label": label,
                    "left_sec": left_sec if left_sec is not None else -1,
                    "reason": reason,
                    "strategy": a.get("auto_relogin_strategy") or "auto",
                    "auth_bad": is_auth_bad,
                })

            candidates.sort(key=lambda c: c["left_sec"])
            if not force_aid:
                candidates = candidates[:max_per_cycle]

            for idx, cand in enumerate(candidates):
                aid = cand["id"]
                label = cand["label"]
                AUTO_RELOGIN_STATE["current_account"] = label

                # 非手动触发且非明确 401 时，先做一次极轻 HTTP 核验，若上游已续签则免去无头登录
                if not force_aid and not cand["auth_bad"]:
                    probe = await asyncio.to_thread(_probe_account_sync, aid, False, False)
                    if probe.get("ok") and probe.get("expires_at"):
                        new_left = int(probe["expires_at"]) - int(time.time())
                        if new_left > lead_sec:
                            results.append({
                                "id": aid,
                                "label": label,
                                "ok": True,
                                "via": "http_probe",
                                "message": f"轻量续签已恢复有效（剩余 {round(new_left / 3600.0, 1)}h），免无头重登",
                            })
                            continue

                core.log.info("【临期自动续登】开始为账号 %s (%s) 执行无头续登（原因：%s，策略：%s）",
                         label, aid, cand["reason"], cand["strategy"])
                try:
                    res = await asyncio.to_thread(
                        core.profiles.run_auto_login_sync,
                        aid,
                        core._refresh_quota_after_login,
                        "auto",
                    )
                    core.store.record_auto_relogin_result(aid, True, res.get("message") or "无头自动续登成功")
                    core.store.append_event(aid, "auto_relogin", f"后台自动无头续登成功（{cand['reason']}）")
                    results.append({
                        "id": aid,
                        "label": label,
                        "ok": True,
                        "via": "headless_relogin",
                        "strategy": res.get("strategy") or cand["strategy"],
                        "message": res.get("message") or "自动续登成功",
                    })
                    core.log.info("【临期自动续登】账号 %s (%s) 续登成功", label, aid)
                except Exception as exc:  # noqa: BLE001
                    err_msg = str(exc)[:220]
                    st = core.store.record_auto_relogin_result(aid, False, err_msg) or {}
                    core.store.append_event(aid, "error", f"后台自动无头续登失败：{err_msg[:120]}")
                    results.append({
                        "id": aid,
                        "label": label,
                        "ok": False,
                        "via": "headless_relogin",
                        "strategy": cand["strategy"],
                        "fail_count": st.get("fail_count", 1),
                        "message": err_msg,
                    })
                    core.log.warning("【临期自动续登】账号 %s (%s) 续登失败: %s", label, aid, err_msg)
                    core._send_alert(
                        "Muse Hub 账号自动续登失败",
                        f"账号 {label} 自动无头续登失败（第 {st.get('fail_count', 1)} 次）：{err_msg}",
                        dedup_key=f"auto_relogin_fail:{aid}",
                        cooldown_sec=3600.0,
                    )

                if idx + 1 < len(candidates) and interval_sec > 0:
                    await asyncio.sleep(interval_sec)

            summary = {
                "checked_at": now,
                "attempted": len(results),
                "succeeded": sum(1 for r in results if r.get("ok")),
                "failed": sum(1 for r in results if not r.get("ok")),
                "skipped_count": len(skipped),
                "results": results,
                "skipped": skipped,
            }
            AUTO_RELOGIN_STATE["last_result"] = summary
            return summary
        finally:
            AUTO_RELOGIN_STATE["running"] = False
            AUTO_RELOGIN_STATE["current_account"] = ""


@router.get("/admin/cookies/lifecycle")
def get_cookie_lifecycle(compact: bool = False, _=Depends(core.auth)):
    """返回 Cookie 实测/估算生命周期看板与自动无头续登状态（compact=1 时省略重复的全量账号列表）。"""
    data = _build_cookie_lifecycle_payload()
    if compact:
        data.pop("items", None)
    return data


@router.patch("/admin/cookies/auto-relogin/config")
def update_auto_relogin_config(payload: dict = Body(...), _=Depends(core.auth)):
    """保存临期自动无头续登策略配置。"""
    cfg = core.store.set_auto_relogin_config(payload or {})
    return {"ok": True, "config": cfg}


@router.post("/admin/cookies/auto-relogin/run")
async def trigger_auto_relogin(payload: dict = Body(default={}), _=Depends(core.auth)):
    """手动触发一轮临期自动无头续登（可选指定 account_id 单号立即续登）。"""
    aid = str((payload or {}).get("account_id") or "").strip() or None
    if aid and not core.store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    return await run_auto_relogin_sweep(force_aid=aid, ignore_enabled=True)


async def _keepalive_loop():
    """后台常驻守护任务：支持自定义保活频控（0=仅手动，1~120 分钟）、同代理防限流与临期自动无头续登。"""
    conservative = getattr(core.CFG, "conservative_mode", False)
    init_interval = int(core.store.get_antiban_config().get("keepalive_interval_min", 15))
    core.log.info("【自动保活守护进程】已启动（保守模式=%s，保活周期: %s）",
             conservative, "仅手动" if init_interval == 0 else f"{init_interval} 分钟")
    await asyncio.sleep(1)
    if not conservative:
        try:
            await asyncio.to_thread(_check_update_sync, True)
        except Exception:
            pass
        try:
            await asyncio.to_thread(_warmup_browser_sync)
        except Exception as e:  # noqa: BLE001
            core.log.warning("【浏览器预热】异常: %s", e)
    last_relogin_check = 0.0
    while True:
        ab_cfg = core.store.get_antiban_config()
        interval_min = max(0, min(120, int(ab_cfg.get("keepalive_interval_min", 15))))
        KEEPALIVE_STATE["interval_min"] = interval_min
        if not conservative:
            try:
                await asyncio.to_thread(_check_update_sync, True)
            except Exception:
                pass
        if interval_min > 0:
            try:
                await run_keepalive_all(force=False)
            except Exception as e:  # noqa: BLE001
                core.log.error("【自动保活守护进程】轮询异常: %s", e)
        else:
            KEEPALIVE_STATE["next_run"] = None

        now_mono = time.monotonic()
        if (now_mono - last_relogin_check) >= 300.0:
            last_relogin_check = now_mono
            try:
                if core.store.get_auto_relogin_config().get("enabled"):
                    await run_auto_relogin_sweep(force_aid=None, ignore_enabled=False)
            except Exception as e:  # noqa: BLE001
                core.log.error("【临期自动续登守护】异常: %s", e)

        # 分段等待（每 15 秒检查一次保活间隔是否被用户动态调整，修改后立即生效）
        sleep_total = (interval_min * 60) if interval_min > 0 else 60
        if interval_min > 0:
            KEEPALIVE_STATE["next_run"] = int(time.time()) + sleep_total
        slept = 0
        while slept < sleep_total:
            step = min(15, sleep_total - slept)
            await asyncio.sleep(step)
            slept += step
            cur_min = max(0, min(120, int(core.store.get_antiban_config().get("keepalive_interval_min", 15))))
            if cur_min != interval_min:
                break


@router.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(core.auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@router.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(core.auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@router.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(core.auth)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "zhehe0102-creator/muse-hub")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"

def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(core.CFG.base_dir, ".env")
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f.read().splitlines():
                s = ln.strip()
                if s.startswith(key + "="):
                    return s.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def _read_local_version() -> dict:
    p = os.path.join(core.BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.5.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(core.CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-c", f"safe.directory={core.BASE_DIR}", *args],
        cwd=core.BASE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _ensure_git_repo(token: str = ""):
    """确保 BASE_DIR 已初始化为绑定当前配置仓库的 Git 仓库（绝不将明文 Token 写入 .git/config）。"""
    git_dir = os.path.join(core.BASE_DIR, ".git")
    clean_url = f"{REPO_URL}.git"
    if not os.path.isdir(git_dir):
        _git(["init", "-b", "main"])
        _git(["remote", "add", "origin", clean_url])
    else:
        _git(["remote", "set-url", "origin", clean_url])
    owner = REPO_SLUG.split("/", 1)[0]
    _git(["config", "user.name", owner])
    _git(["config", "user.email", f"{owner}@users.noreply.github.com"])


def _check_update_sync(force: bool = False, _auto_upgrade: bool = False) -> dict:
    """A check is read-only. Report installed files and remote state separately."""
    now = time.time()
    if not force and core._UPDATE_CACHE["data"] and now - core._UPDATE_CACHE["ts"] < 90:
        return core._UPDATE_CACHE["data"]
    import requests
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(core.BASE_DIR, ".git"))
    if not local_sha and has_git:
        result = _git(["rev-parse", "HEAD"])
        if result.returncode == 0:
            local_sha = result.stdout.strip()
    if not local_sha and os.path.isfile(_installed_sha_file()):
        with open(_installed_sha_file()) as f:
            local_sha = f.read().strip()
    local_sha = local_sha[:7]
    local_dirty = False
    if has_git:
        changed = _git(["status", "--porcelain", "--", *core.TRACKED_REPO_PATHS])
        local_dirty = changed.returncode == 0 and bool(changed.stdout.strip())
    remote_version, remote_sha, remote_commit, remote_msg, remote_time = "", "", "", "", ""
    commits, highlights, highlights_en, errors = [], [], [], []
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "muse2api-updater"}
    token = _read_env_key("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"https://api.github.com/repos/{REPO_SLUG}/commits",
            params={"sha": REPO_REF, "per_page": 5}, headers=headers, timeout=6)
        response.raise_for_status()
        raw_commits = response.json()
        remote_commit = raw_commits[0]["sha"] if raw_commits else ""
        for commit in raw_commits:
            info = commit.get("commit") or {}
            commits.append({"sha": commit["sha"][:7], "message": info.get("message", "").split("\n")[0],
                            "date": (info.get("committer") or {}).get("date", ""),
                            "url": commit.get("html_url") or REPO_URL})
        if commits:
            remote_sha, remote_msg, remote_time = (commits[0][k] for k in ("sha", "message", "date"))
    except Exception:
        errors.append("远端提交读取失败")
    # Pin release notes and version to the same commit as the reported remote SHA.
    try:
        response = requests.get(
            f"https://raw.githubusercontent.com/{REPO_SLUG}/{quote(remote_commit or REPO_REF, safe='')}/version.json",
            timeout=6)
        response.raise_for_status()
        remote = response.json()
        remote_version = str(remote.get("version") or "")
        highlights = list(remote.get("highlights") or [])
        highlights_en = list(remote.get("highlights_en") or [])
    except Exception:
        errors.append("远端版本文件读取失败")
    verified = bool(local_sha and remote_sha and remote_version)
    has_update = bool((local_sha and remote_sha and local_sha != remote_sha) or
                      (remote_version and local_version != remote_version))
    data = {"repo_url": REPO_URL, "repo_ref": REPO_REF, "has_git": has_git,
            "local_version": local_version, "local_sha": local_sha,
            "remote_version": remote_version, "remote_sha": remote_sha, "remote_commit": remote_commit,
            "remote_msg": remote_msg, "remote_time": remote_time,
            "has_update": has_update, "up_to_date": (not has_update and not local_dirty) if verified else None,
            "local_dirty": local_dirty,
            "check_error": "; ".join(errors), "managed_deployment": MANAGED_DEPLOYMENT,
            "highlights": highlights, "highlights_en": highlights_en,
            "recent_commits": commits, "checked_at": int(now)}
    core._UPDATE_CACHE.update(ts=now, data=data)
    return data


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if core.GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in core.store.tasks_snapshot()):
        raise HTTPException(409, "仍有任务排队或运行，请等待任务完成后更新")
    import requests
    import tarfile
    target = _check_update_sync(force=True, _auto_upgrade=False).get("remote_commit", "")
    if not re.fullmatch(r"[0-9a-f]{40}", target):
        raise HTTPException(502, "无法确认远端目标提交，未执行更新")
    upgraded_via = ""
    try:
        _ensure_git_repo(_read_env_key("GITHUB_TOKEN"))
        for command in (["fetch", "origin", REPO_REF],
                        ["checkout", "-f", target, "--", "."],
                        ["reset", "--mixed", target]):
            result = _git(command, timeout=45)
            result.check_returncode()
        upgraded_via = "git"
    except Exception as exc:
        core.log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        response = requests.get(f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}", timeout=60)
        if response.status_code != 200:
            raise HTTPException(502, f"下载更新包失败 (HTTP {response.status_code})")
        base_real = os.path.realpath(core.BASE_DIR)
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                if member.issym() or member.islnk():
                    continue
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel = parts[1].replace("\\", "/")
                if rel.startswith("/") or ".." in rel.split("/") or rel == ".env" or rel.startswith("data/") or rel.startswith(".git/"):
                    continue
                path = os.path.realpath(os.path.join(base_real, rel))
                if not (path == base_real or path.startswith(base_real + os.sep)):
                    continue
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    src = archive.extractfile(member)
                    if src is not None:
                        with src as source, open(path, "wb") as out:
                            out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    core._UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@router.get("/admin/update/check")
@router.get("/admin/repo/status")
async def admin_check_update(force: bool = False, _=Depends(core.auth)):
    """供所有已部署节点实时检测 GitHub 官方仓库是否有新版本更新。"""
    return await asyncio.to_thread(_check_update_sync, force)


@router.post("/admin/update/upgrade")
@router.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(core.auth)):
    """一键从 GitHub 官方仓库拉取最新更新并自动平滑重启服务。"""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                from desktop_workspace import close_all_webview_relays
                close_all_webview_relays()
            except Exception:  # noqa: BLE001
                pass
            try:
                core.engine.stop()
            except Exception:  # noqa: BLE001
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@router.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(core.auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        core._persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in core.TRACKED_REPO_PATHS if os.path.exists(os.path.join(core.BASE_DIR, p))]
        _git(["add", "--", *existing_paths])
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                raise HTTPException(500, f"Git commit 失败: {c_res.stderr or c_res.stdout}")
            committed = True
        push_args = ["push", "origin", "HEAD:main"]
        b64_auth = ""
        if token:
            b64_auth = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            push_args = ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64_auth}", *push_args]
        p_res = _git(push_args, timeout=60)
        if p_res.returncode != 0:
            err = (p_res.stderr or p_res.stdout or "").strip()
            if token:
                err = err.replace(token, "***")
            if b64_auth:
                err = err.replace(b64_auth, "***")
            raise HTTPException(500, f"Git push 失败: {err[:300]}")
        core._UPDATE_CACHE["ts"] = 0.0
        status = _check_update_sync(force=True)
        return {
            "ok": True,
            "committed": committed,
            "message": "已成功提交并推送到 GitHub 仓库",
            "status": status,
        }

    return await asyncio.to_thread(_do_push)


async def _daily_patrol_loop():
    """后台每日定时错峰巡检：按配置的触发小时低频续签并刷新额度，完成后推送日报。"""
    while True:
        try:
            await asyncio.sleep(300)
            cfg = core.store.get_alerts_config()
            if not cfg.get("daily_patrol_enabled"):
                continue
            today = time.strftime("%Y-%m-%d")
            cur_hour = int(time.strftime("%H"))
            raw_hour = cfg.get("daily_patrol_hour")
            target_hour = 4 if raw_hour is None or raw_hour == "" else int(raw_hour)
            if cur_hour >= target_hour and cfg.get("last_patrol_date") != today:
                logged_ids = [a["id"] for a in core.store.accounts if a.get("enabled", True) and a.get("cookies")]
                if logged_ids:
                    core._run_batch_quota_worker(
                        logged_ids,
                        interval_sec=float(cfg.get("patrol_interval_sec") or 25),
                        notify_summary=True,
                    )
        except Exception as exc:  # noqa: BLE001
            core.log.warning("每日巡检循环异常: %s", exc)

__all__ = [
    "router",
    "AUTO_RELOGIN_LOCK",
    "AUTO_RELOGIN_STATE",
    "KEEPALIVE_LOCK",
    "KEEPALIVE_STATE",
    "MANAGED_DEPLOYMENT",
    "REPO_REF",
    "REPO_SLUG",
    "REPO_URL",
    "STATIC_DIR",
    "_AUTO_SYNC_LOCK",
    "_AUTO_SYNC_RUNNING",
    "_admin_html",
    "_build_cookie_lifecycle_payload",
    "_check_update_sync",
    "_classify_cookie_tier",
    "_daily_patrol_loop",
    "_detect_lan_ips",
    "_detect_tailscale",
    "_ensure_git_repo",
    "_execute_remote_sync",
    "_git",
    "_installed_sha_file",
    "_is_private_or_tailscale_host",
    "_keepalive_loop",
    "_periodic_sync_loop",
    "_probe_account_sync",
    "_read_env_key",
    "_read_local_version",
    "_run_auto_sync_once",
    "_schedule_auto_sync",
    "_upgrade_from_github_sync",
    "_validate_remote_sync_url",
    "_warmup_browser_sync",
    "admin_check_update",
    "admin_page",
    "admin_repo_push",
    "admin_upgrade_now",
    "classic_admin_page",
    "export_sync_snapshot",
    "get_cookie_lifecycle",
    "get_keepalive_status",
    "get_sync_config",
    "index",
    "merge_sync_snapshot_endpoint",
    "network_info",
    "put_sync_config",
    "restart_server_self",
    "run_auto_relogin_sweep",
    "run_keepalive_all",
    "static_files",
    "sync_with_remote",
    "trigger_auto_relogin",
    "trigger_keepalive_all",
    "trigger_keepalive_single",
    "update_auto_relogin_config",
    "update_network_mode",
    "web_manifest",
]
