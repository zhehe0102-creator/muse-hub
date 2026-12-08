"""Muse Hub 账号池管理路由（导入导出、账号增删改查、代理测速、独立浏览器与快速登录、无头自动登录、防封风控、告警巡检、子 Key、加密备份、额度与扩展下载）。"""
from __future__ import annotations

from typing import Any
import asyncio
import hashlib
import io
import json
import os
import random
import re
import shutil
import tempfile
import threading
import time
import zipfile

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from card_parser import parse_account_cards
from engine import MuseAuthError, MuseGenerationError, MuseProxyError, MuseSessionUnavailable
from muse_protocol import extract_meta_cookies_from_text, fetch_meta_email_http, fetch_muse_quota_http
from proxy import expand_proxy_template, normalize_server, request_proxy_context
from schemas import AccountPatch, AccountProxy, AccountRequest, CardImportRequest, CardPreviewRequest, ProxyTestRequest, QuickLoginRequest
from vault_crypto import decrypt_vault, encrypt_vault
from routers._core import core

router = APIRouter()


# ------------------------- 多方式导入与备份 -------------------------
def _detect_format(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return "空"
    if core._parse_backup_accounts(t) is not None:
        return "账号备份 JSON"
    if t[:1] == "[":
        return "JSON 数组（EditThisCookie / DevTools / Playwright）"
    if t[:1] == "{":
        if '"cookies"' in t or "'cookies'" in t:
            return "JSON（Firefox / 容器格式）"
        return "JSON 对象（name → value）"
    if "\t" in t:
        return "Netscape cookies.txt"
    if "curl " in t.lower():
        return "curl 命令"
    if "set-cookie" in t.lower():
        return "Set-Cookie 响应头"
    if ";" in t:
        return "Cookie 请求头（a=1; b=2）"
    return "键值对（每行一个）"


@router.post("/admin/import/preview")
def import_preview(payload: dict = Body(...), _=Depends(core.auth)):
    text = payload.get("content") or ""
    mode = (payload.get("mode") or "auto").strip()
    entries: list[dict] = []
    backup_items = core._parse_backup_accounts(text) if mode != "batch" else None
    if backup_items:
        for it in backup_items:
            cookies = {str(k): str(v) for k, v in (it.get("cookies") or {}).items() if v}
            entries.append({"label": it.get("label") or "", "cookies": cookies,
                            "expires": it.get("cookies_exp") or {},
                            "missing": core._essential_missing(cookies)})
    elif mode == "batch":
        for label, cookies in core.parse_batch(text):
            entries.append({"label": label, "cookies": cookies,
                            "expires": {}, "missing": core._essential_missing(cookies)})
    else:
        cookies, exps = core.parse_any_format(text)
        if cookies:
            entries.append({"label": payload.get("label") or "", "cookies": cookies,
                            "expires": exps, "missing": core._essential_missing(cookies)})

    for e in entries:
        e["cookie_count"] = len(e["cookies"])
        e["cookie_names"] = sorted(e["cookies"].keys())
        e["masked"] = {k: (v[:6] + "…" + v[-4:] if len(v) > 12 else "…")
                       for k, v in e["cookies"].items()}
    return {"entries": entries, "count": len(entries),
            "format_hint": _detect_format(text)}


_BACKUP_EXTRA_KEYS = (
    "remark", "color", "enabled", "proxy", "quota", "invite",
    "email", "login_type", "password", "totp_secret", "totp_url",
    "verify_url", "region_hint", "login_notes",
)


def _import_entries(entries: list[tuple[str, dict, dict, dict]], skip_existing: bool = True) -> dict:
    existing_sess = set()
    existing_emails = set()
    if skip_existing:
        for a in core.store.accounts:
            sig = (a.get("cookies") or {}).get("hatch_sess")
            if sig:
                existing_sess.add(sig)
            em = (a.get("email") or "").strip().lower()
            if em:
                existing_emails.add(em)
    added: list[dict] = []
    skipped: list[dict] = []
    for label, cookies, exps, extra in entries:
        sig = cookies.get("hatch_sess")
        em = (extra.get("email") or "").strip().lower()
        if skip_existing and sig and sig in existing_sess:
            skipped.append({"label": label, "reason": "该账号已存在（hatch_sess 相同）"})
            continue
        if skip_existing and not sig and em and em in existing_emails:
            skipped.append({"label": label or em, "reason": "该账号已存在（邮箱相同）"})
            continue
        acc = core.store.add_account(
            cookies,
            label,
            cookies_exp=exps or None,
            remark=extra.get("remark") or "",
            color=extra.get("color") or "",
            email=em,
            login_type=extra.get("login_type") or "",
            password=extra.get("password") or "",
            totp_secret=extra.get("totp_secret") or "",
            totp_url=extra.get("totp_url") or "",
            verify_url=extra.get("verify_url") or "",
            region_hint=extra.get("region_hint") or "",
            login_notes=extra.get("login_notes") or "",
        )
        upd = {}
        if extra.get("enabled") is False:
            upd["enabled"] = False
        if isinstance(extra.get("proxy"), dict) and extra["proxy"].get("server"):
            raw_proxy = dict(extra["proxy"])
            try:
                norm_srv = normalize_server(str(raw_proxy["server"]))
                if norm_srv:
                    raw_proxy["server"] = norm_srv
                    upd["proxy"] = raw_proxy
            except ValueError as exc:
                core.log.warning("导入账号 %s 跳过非法代理地址 %r: %s", acc["id"], raw_proxy.get("server"), exc)
        if isinstance(extra.get("quota"), dict) and extra["quota"].get("found"):
            upd["quota"] = extra["quota"]
        if isinstance(extra.get("invite"), dict) and extra["invite"].get("found"):
            upd["invite"] = extra["invite"]
        if upd:
            acc = core.store.update_account(acc["id"], **upd) or acc
        if sig:
            existing_sess.add(sig)
        if em:
            existing_emails.add(em)
        missing = core._essential_missing(cookies) if cookies else []
        added.append({"id": acc["id"], "label": acc["label"],
                      "cookie_count": len(cookies),
                      "pending": not bool(cookies),
                      "expires_at": acc.get("expires_at"),
                      "missing": missing})
    warnings = [a["label"] or a["id"] for a in added if a["missing"]]
    return {
        "added": added,
        "skipped": skipped,
        "count": len(added),
        "skipped_count": len(skipped),
        "warning": (f"{len(warnings)} 个账号缺少核心 cookie（可能无法生成）："
                    + "、".join(warnings[:5])) if warnings else "",
    }


@router.post("/admin/import")
def import_accounts(payload: dict = Body(...), _=Depends(core.auth)):
    text = payload.get("content") or ""
    mode = (payload.get("mode") or "auto").strip()
    skip_existing = payload.get("skip_existing", True)
    entries: list[tuple[str, dict, dict, dict]] = []
    backup_items = core._parse_backup_accounts(text) if mode != "batch" else None
    if backup_items:
        for it in backup_items:
            cookies = {str(k): str(v) for k, v in (it.get("cookies") or {}).items() if v}
            entries.append((
                (it.get("label") or "").strip(),
                cookies,
                it.get("cookies_exp") or {},
                {k: it.get(k) for k in _BACKUP_EXTRA_KEYS},
            ))
    elif mode == "batch":
        for label, cookies in core.parse_batch(text):
            entries.append((label, cookies, {}, {}))
    else:
        cookies, exps = core.parse_any_format(text)
        if cookies:
            extra_meta: dict[str, Any] = {}
            meta_ck = extract_meta_cookies_from_text(text)
            if meta_ck or cookies.get("hatch_sess"):
                try:
                    det_email = fetch_meta_email_http(meta_ck, muse_cookies=cookies, timeout=7.0)
                    if det_email:
                        extra_meta["email"] = det_email
                except Exception:  # noqa: BLE001
                    pass
            lbl = (payload.get("label") or "").strip() or extra_meta.get("email") or ""
            entries.append((lbl, cookies, exps, extra_meta))
    if not entries:
        raise HTTPException(400, "没解析出任何 cookie，请检查粘贴的内容")
    return _import_entries(entries, skip_existing=skip_existing)


@router.post("/admin/import/files")
async def import_files(request: Request, _=Depends(core.auth)):
    form = await request.form()
    uploads = form.getlist("files")
    if not uploads:
        raise HTTPException(400, "没有收到文件")
    mode = (form.get("mode") or "auto").strip()
    results: list[dict] = []
    max_import_bytes = 20 * 1024 * 1024
    for up in uploads:
        filename = getattr(up, "filename", "unknown")
        try:
            chunks: list[bytes] = []
            total_bytes = 0
            too_large = False
            while True:
                buf = await up.read(65536)
                if not buf:
                    break
                total_bytes += len(buf)
                if total_bytes > max_import_bytes:
                    too_large = True
                    break
                chunks.append(buf)
            if too_large:
                results.append({"file": filename, "ok": False, "error": "单个导入文件不能超过 20 MB"})
                continue
            raw = b"".join(chunks)
            text = raw.decode("utf-8", errors="ignore")
        except Exception as exc:  # noqa: BLE001
            results.append({"file": filename, "ok": False, "error": str(exc)[:200]})
            continue

        if filename.lower().endswith(".har"):
            try:
                har = json.loads(text)
                found = []
                for entry in har.get("log", {}).get("entries", []):
                    for hdr in entry.get("request", {}).get("headers", []):
                        if (hdr.get("name") or "").lower() == "cookie":
                            found.append(hdr.get("value") or "")
                text = "\n".join(found)
            except Exception as exc:  # noqa: BLE001
                results.append({"file": filename, "ok": False, "error": f"HAR 解析失败: {exc}"[:200]})
                continue

        try:
            entries = []
            backup_items = core._parse_backup_accounts(text) if mode != "batch" else None
            if backup_items:
                for it in backup_items:
                    cookies = {str(k): str(v) for k, v in (it.get("cookies") or {}).items() if v}
                    entries.append(((it.get("label") or "").strip(), cookies, it.get("cookies_exp") or {},
                                    {k: it.get(k) for k in _BACKUP_EXTRA_KEYS}))
            elif mode == "batch":
                for label, cookies in core.parse_batch(text):
                    entries.append((label or filename.rsplit(".", 1)[0], cookies, {}, {}))
            else:
                cookies, exps = core.parse_any_format(text)
                if cookies:
                    entries.append((filename.rsplit(".", 1)[0], cookies, exps, {}))
            if not entries:
                results.append({"file": filename, "ok": False, "error": "未识别出 cookie"})
                continue
            res = _import_entries(entries, skip_existing=True)
            results.append({"file": filename, "ok": True, "added": res["added"],
                            "skipped": res["skipped"], "format": _detect_format(text)})
        except Exception as exc:  # noqa: BLE001
            results.append({"file": filename, "ok": False, "error": str(exc)[:200]})

    total = sum(len(r.get("added", [])) for r in results if r.get("ok"))
    return {"results": results, "total_added": total,
            "ok_files": sum(1 for r in results if r.get("ok")),
            "fail_files": sum(1 for r in results if not r.get("ok"))}


@router.post("/admin/import/legacy")
def import_legacy_accounts(payload: dict = Body(default={}), _=Depends(core.auth)):
    """只读导入本机/外置盘已有 muse2api/Muse Cockpit 账号（按 hatch_sess 去重）。"""
    req_path = (payload.get("path") or "").strip() if isinstance(payload, dict) else ""
    sources = core._discover_legacy_sources()
    allowed_paths = {s["path"] for s in sources}
    if req_path:
        if req_path not in allowed_paths:
            raise HTTPException(400, "指定迁移来源不在允许列表中")
        target_paths = [req_path]
    else:
        target_paths = [s["path"] for s in sources]
    if not target_paths:
        raise HTTPException(404, "未发现可迁移的历史 accounts.json")

    entries = []
    for path in target_paths:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        items = raw if isinstance(raw, list) else (raw.get("accounts") if isinstance(raw, dict) else [])
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("cookies"), dict) and it["cookies"]:
                entries.append((
                    (it.get("label") or it.get("id") or "").strip(),
                    {str(k): str(v) for k, v in it["cookies"].items() if v},
                    it.get("cookies_exp") or {},
                    {k: it.get(k) for k in ("remark", "color", "enabled", "proxy", "quota", "invite")},
                ))
    res = _import_entries(entries, skip_existing=True)
    res["sources"] = target_paths
    return res


@router.get("/admin/export")
def export_accounts(_=Depends(core.auth)):
    items = []
    for a in core.store.accounts:
        items.append({
            "label": a.get("label"),
            "remark": a.get("remark") or "",
            "color": a.get("color") or "",
            "email": a.get("email") or "",
            "login_type": a.get("login_type") or "",
            "password": a.get("password") or "",
            "totp_secret": a.get("totp_secret") or "",
            "totp_url": a.get("totp_url") or "",
            "verify_url": a.get("verify_url") or "",
            "region_hint": a.get("region_hint") or "",
            "login_notes": a.get("login_notes") or "",
            "cookies": a.get("cookies") or {},
            "cookies_exp": a.get("cookies_exp") or {},
            "note": a.get("note") or "",
            "enabled": a.get("enabled", True),
        })
    body = json.dumps({"version": 1, "exported_at": int(time.time()),
                       "accounts": items}, ensure_ascii=False, indent=2)
    return core.Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="muse-accounts-export.json"'},
    )


# ------------------------- 管理：总览 -------------------------
@router.get("/admin/status")
async def admin_status(request: Request, sync: bool = False, _=Depends(core.auth)):
    if sync:
        cfg = core.store.get_setting("remote_sync", {}) or {}
        last_at = int(cfg.get("last_sync_at") or 0)
        if cfg.get("auto_sync") and (cfg.get("remote_url") or "").strip() and (time.time() - last_at >= 8):
            try:
                await asyncio.to_thread(core._run_auto_sync_once)
            except Exception:
                pass
    base = _public_base()
    payload = {
        "accounts": core.store.list_accounts(),
        "stats": core.store.stats(),
        "active_account_id": core.store.active_account_id(),
        "open_browsers": core.profiles.list_open_browsers(),
        "gui_available": core.has_gui_environment(),
        "conservative_mode": core.CFG.conservative_mode,
        "legacy_sources": core._discover_legacy_sources(),
        "generation_queue": core.QUEUE_POLICY.settings(),
        "tasks": core.store.list_tasks(20),
        "media_count": sum(
            1 for n in os.listdir(core.CFG.media_dir)
            if not n.startswith(".") and os.path.isfile(os.path.join(core.CFG.media_dir, n))
        ) if os.path.isdir(core.CFG.media_dir) else 0,
        "browser_running": bool(core.engine.proc and core.engine.proc.poll() is None),
        "native_protocol_available": core.NATIVE_PROTOCOL_AVAILABLE,
        "essential_cookies": list(core.ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": core.CFG.site_url, "cdp_port": core.CFG.cdp_port,
                   "image_timeout": core.CFG.image_timeout,
                   "video_timeout": core.CFG.video_timeout,
                   "host": core.CFG.host, "port": core.CFG.port,
                   "public_base": base},
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = f'W/"{hashlib.sha1(raw).hexdigest()[:16]}"'
    inm = (request.headers.get("if-none-match") or "").strip()
    if inm and inm == etag:
        return core.Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return core.Response(
        content=raw,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


# ------------------------- 管理：账号池 -------------------------
@router.get("/admin/accounts")
def list_accounts(_=Depends(core.auth)):
    return {"accounts": core.store.list_accounts(), "stats": core.store.stats()}


@router.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(core.auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch:
        for label, cookies in core.parse_batch(req.batch):
            acc = core.store.add_account(cookies, label)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    meta_ck = dict(req.meta_cookies or {})
    if req.cookie_header:
        cookies.update(core.parse_cookie_text(req.cookie_header))
        extracted_meta = extract_meta_cookies_from_text(req.cookie_header)
        if extracted_meta:
            meta_ck.update(extracted_meta)
    # 若直接把 c_user/xs 混进了 cookies dict，分离到 meta_ck 供邮箱识别，不把 .meta.com 敏感 Cookie 留在 muse.ai 会话里
    if cookies.get("c_user") and cookies.get("xs"):
        has_muse_ck = any(k in cookies for k in core.ESSENTIAL_COOKIES) or any(k.startswith("hatch_") for k in cookies)
        for mk in ("c_user", "xs", "datr", "sb", "fr"):
            if cookies.get(mk):
                if mk not in meta_ck:
                    meta_ck[mk] = cookies[mk]
                if has_muse_ck:
                    cookies.pop(mk, None)

    detected_email = None
    if cookies:
        acc = core.store.add_account(cookies, req.label, cookies_exp=req.expires,
                                remark=req.remark, color=req.color)
        seen.append(cookies)
        if proxy:
            core.store.update_account(acc["id"], proxy=proxy)
        # 仅在账号尚未记录邮箱且携带 .meta.com 或 hatch_sess 登录态时尝试轻量自动识别真实邮箱
        if not (acc.get("email") or "").strip() and (meta_ck or cookies.get("hatch_sess")):
            try:
                eff_p = core._resolve_effective_proxy(core.store.get_account(acc["id"]))
                detected_email = fetch_meta_email_http(meta_ck, muse_cookies=cookies, proxy=eff_p, timeout=7.0)
                if detected_email:
                    upd = {"email": detected_email}
                    # 若用户未手动起标签，用真实邮箱作显示标签
                    if not (req.label or "").strip():
                        upd["label"] = detected_email
                    acc = core.store.update_account(acc["id"], **upd) or acc
            except Exception as exc:  # noqa: BLE001
                core.log.debug("自动识别账号邮箱跳过: %s", type(exc).__name__)
        added.append({"id": acc["id"], "label": acc["label"],
                      "email": acc.get("email") or "",
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    if proxy:
        for account in added:
            if not (core.store.get_account(account["id"]) or {}).get("proxy"):
                core.store.update_account(account["id"], proxy=proxy)

    # 只要有一个账号把核心 cookie 凑齐就算通过（批量时按整体判断）
    missing = [n for n in core.ESSENTIAL_COOKIES
               if not any(n in c for c in seen)]
    return {"added": added, "count": len(added),
            "detected_email": detected_email,
            "essential_missing": missing,
            "warning": (f"缺少核心 cookie：{', '.join(missing)}，该账号可能无法生成"
                        if missing else "")}


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return "••••"
    return value[:2] + "•" * min(8, len(value) - 4) + value[-2:]


def _proxy_dict_from_url(raw_url: str) -> dict | None:
    txt = (raw_url or "").strip()
    if not txt:
        return None
    try:
        parsed = AccountProxy.model_validate({"server": txt})
        return parsed.configuration()
    except Exception:  # noqa: BLE001
        return None


@router.post("/admin/accounts/cards/preview")
def preview_account_cards(req: CardPreviewRequest, _=Depends(core.auth)):
    """解析任意杂乱账号卡密文本并返回清洗预览（不写库、不登录）。"""
    parsed = parse_account_cards(req.content)
    preview_entries = []
    for item in parsed["entries"]:
        existing = core.store.get_account_by_email(item.get("email") or "")
        totp = core.generate_totp(item.get("totp_secret")) if item.get("totp_valid") else None
        preview_entries.append({
            "email": item["email"],
            "label": item["label"],
            "login_type": item["login_type"],
            "login_type_label": item["login_type_label"],
            "has_password": bool(item.get("password")),
            "password_masked": _mask_secret(item.get("password") or ""),
            "has_totp": bool(item.get("totp_secret")),
            "totp_valid": bool(item.get("totp_valid")),
            "totp_code": (totp or {}).get("code", ""),
            "totp_url": item.get("totp_url") or "",
            "verify_url": item.get("verify_url") or "",
            "region_hint": item.get("region_hint") or "",
            "login_notes": item.get("login_notes") or "",
            "remark": item.get("remark") or "",
            "proxy_url": item.get("proxy_url") or "",
            "exists": bool(existing),
            "existing_id": existing["id"] if existing else None,
        })
    return {
        "entries": preview_entries,
        "count": len(preview_entries),
        "skipped": parsed["skipped"],
        "skipped_count": len(parsed["skipped"]),
        "noise_stripped_chars": parsed["noise_stripped_chars"],
        "format_hint": parsed["format_hint"],
    }


@router.post("/admin/accounts/cards/import")
def import_account_cards(req: CardImportRequest, _=Depends(core.auth)):
    """免登录建档：写入账号邮箱/密码/2FA/接码链接，不启动浏览器也不发送登录请求。"""
    raw_entries: list[dict] = []
    noise_stripped_chars = 0
    parse_skipped: list[dict] = []

    if req.entries:
        for it in req.entries:
            totp_norm = core.normalize_totp_secret(it.totp_secret)
            raw_entries.append({
                "email": (it.email or "").strip().lower(),
                "label": (it.label or "").strip(),
                "login_type": (it.login_type or "").strip(),
                "password": it.password or "",
                "totp_secret": totp_norm or (it.totp_secret or "").strip(),
                "totp_url": (it.totp_url or "").strip(),
                "verify_url": (it.verify_url or "").strip(),
                "region_hint": (it.region_hint or "").strip().upper(),
                "login_notes": (it.login_notes or "").strip()[:200],
                "remark": (it.remark or req.remark or "").strip(),
                "color": (it.color or req.color or "").strip(),
                "proxy_url": (it.proxy_url or "").strip(),
            })
    elif req.content.strip():
        parsed = parse_account_cards(req.content)
        raw_entries = parsed["entries"]
        parse_skipped = parsed["skipped"]
        noise_stripped_chars = parsed["noise_stripped_chars"]
    else:
        raise HTTPException(400, "请输入账号信息或粘贴卡密内容")

    if not raw_entries:
        raise HTTPException(400, "未识别出有效账号（至少需包含邮箱、密码或接码链接之一）")

    added: list[dict] = []
    updated: list[dict] = []
    skipped: list[dict] = list(parse_skipped)

    for item in raw_entries:
        email = (item.get("email") or "").strip().lower()
        label = (item.get("label") or email or "未命名账号").strip()
        password = item.get("password") or ""
        totp_secret = core.normalize_totp_secret(item.get("totp_secret")) or (item.get("totp_secret") or "").strip()
        totp_url = (item.get("totp_url") or "").strip()
        verify_url = (item.get("verify_url") or "").strip()
        region_hint = (item.get("region_hint") or "").strip().upper()
        login_notes = (item.get("login_notes") or "").strip()[:200]
        remark = (item.get("remark") or req.remark or "").strip()
        color = (item.get("color") or req.color or "").strip()
        login_type = (item.get("login_type") or "").strip()
        if not login_type:
            if totp_secret:
                login_type = "password_2fa"
            elif password and verify_url:
                login_type = "password_otp"
            elif password:
                login_type = "password"
            else:
                login_type = "email_otp"

        if not (email or verify_url or password):
            skipped.append({"label": label, "reason": "缺少邮箱、密码或接码链接"})
            continue

        existing = core.store.get_account_by_email(email) if email else None
        if existing:
            if req.overwrite_existing:
                changes = {
                    "login_type": login_type,
                    "login_notes": login_notes or existing.get("login_notes", ""),
                    "region_hint": region_hint or existing.get("region_hint", ""),
                }
                if password:
                    changes["password"] = password
                if totp_secret:
                    changes["totp_secret"] = totp_secret
                if totp_url:
                    changes["totp_url"] = totp_url
                if verify_url:
                    changes["verify_url"] = verify_url
                if remark:
                    changes["remark"] = remark
                if color:
                    changes["color"] = color
                proxy_cfg = _proxy_dict_from_url(item.get("proxy_url") or "")
                if proxy_cfg:
                    changes["proxy"] = proxy_cfg
                acc = core.store.update_account(existing["id"], **changes) or existing
                updated.append({"id": acc["id"], "label": acc["label"], "email": acc.get("email", "")})
                continue
            if req.skip_existing:
                skipped.append({"label": label, "email": email, "reason": "该邮箱账号已存在"})
                continue

        acc = core.store.add_account(
            cookies={},
            label=label,
            remark=remark,
            color=color,
            email=email,
            login_type=login_type,
            password=password,
            totp_secret=totp_secret,
            totp_url=totp_url,
            verify_url=verify_url,
            region_hint=region_hint,
            login_notes=login_notes,
        )
        proxy_cfg = _proxy_dict_from_url(item.get("proxy_url") or "")
        if proxy_cfg:
            acc = core.store.update_account(acc["id"], proxy=proxy_cfg) or acc
        added.append({
            "id": acc["id"],
            "label": acc["label"],
            "email": acc.get("email", ""),
            "login_type": acc.get("login_type", ""),
            "pending": True,
        })

    if added or updated:
        core._schedule_auto_sync()
    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "count": len(added),
        "updated_count": len(updated),
        "skipped_count": len(skipped),
        "noise_stripped_chars": noise_stripped_chars,
    }


@router.get("/admin/accounts/{aid}/credentials")
def get_account_credentials(aid: str, _=Depends(core.auth)):
    """查看单号登录凭据（含实时 6 位 TOTP 验证码与接码链接）。"""
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    secret = acc.get("totp_secret") or ""
    totp = core.generate_totp(secret) if secret else None
    return {
        "id": acc["id"],
        "label": acc.get("label") or "",
        "email": acc.get("email") or "",
        "login_type": acc.get("login_type") or ("cookie" if acc.get("cookies") else "email_otp"),
        "password": acc.get("password") or "",
        "totp_secret": secret,
        "totp": totp,
        "totp_url": acc.get("totp_url") or "",
        "verify_url": acc.get("verify_url") or "",
        "region_hint": acc.get("region_hint") or "",
        "login_notes": acc.get("login_notes") or "",
        "remark": acc.get("remark") or "",
        "pending": not bool(acc.get("cookies")),
    }


@router.get("/admin/accounts/{aid}/totp")
def get_account_totp(aid: str, _=Depends(core.auth)):
    """实时计算该账号当前的 6 位 2FA 验证码与剩余秒数。"""
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    secret = acc.get("totp_secret") or ""
    if not secret:
        raise HTTPException(400, "该账号未配置 2FA 密钥")
    totp = core.generate_totp(secret)
    if not totp:
        raise HTTPException(400, "2FA 密钥格式无效，无法计算验证码")
    return {"id": aid, **totp}


@router.get("/admin/accounts/totp-all")
def get_all_accounts_totp(_=Depends(core.auth)):
    """批量返回所有已配置 2FA 密钥账号的实时 6 位验证码与剩余秒数。"""
    core.store._reload_if_changed()
    now = time.time()
    codes: dict[str, dict] = {}
    for a in core.store.accounts:
        secret = a.get("totp_secret") or ""
        if not secret:
            continue
        totp = core.generate_totp(secret, for_time=now)
        if totp:
            codes[a["id"]] = totp
    return {"codes": codes, "server_time": int(now)}


def _extract_otp_codes(text: str) -> list[str]:
    """统一委托 card_parser.extract_otp_codes，确保一键收码与自动登录提取结果一致。"""
    return core.extract_otp_codes(text)[:6]


@router.post("/admin/accounts/{aid}/fetch-otp")
async def fetch_account_otp(aid: str, _=Depends(core.auth)):
    """请求该账号的收验证码链接并自动提取最新验证码。"""
    import requests

    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    url = (acc.get("verify_url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        raise HTTPException(400, "该账号未配置有效的收验证码链接")

    def _fetch():
        resp = core._safe_public_request(
            "GET",
            url,
            label="收验证码链接",
            timeout=12,
            headers={"User-Agent": "Mozilla/5.0 MuseHub/1.0"},
        )
        raw_text = (resp.text or "")[:120000]
        readable = raw_text
        try:
            obj = resp.json()
            readable = json.dumps(obj, ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass
        codes = _extract_otp_codes(readable)
        plain_preview = re.sub(r"<[^>]+>", " ", readable)
        plain_preview = re.sub(r"\s+", " ", plain_preview).strip()[:600]
        return {
            "ok": resp.status_code < 400,
            "status_code": resp.status_code,
            "primary_code": codes[0] if codes else "",
            "codes": codes,
            "preview": plain_preview or "(接口返回为空)",
            "fetched_at": int(time.time()),
        }

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"请求接码链接失败: {exc}") from exc


@router.post("/admin/accounts/batch")
def batch_accounts_action(payload: dict = Body(...), _=Depends(core.auth)):
    """批量管理账号：删除 / 启用 / 禁用 / 统一设置备注、地区节点与色标。"""
    ids = payload.get("ids") or []
    action = str(payload.get("action") or "").strip()
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "请先勾选至少一个账号")

    affected = 0
    for aid in ids:
        if action == "delete":
            if core.store.delete_account(aid):
                affected += 1
        elif action == "enable":
            if core.store.update_account(aid, enabled=True):
                affected += 1
        elif action == "disable":
            if core.store.update_account(aid, enabled=False):
                affected += 1
        elif action == "set_allow_api":
            flag = bool(payload.get("allow_api", True))
            if core.store.update_account(aid, allow_api=flag):
                core.store.append_event(aid, "policy", "允许参与 API 调度" if flag else "设为仅浏览器手工自用（隔离 API）")
                affected += 1
        elif action == "tag":
            changes = {}
            if payload.get("remark") is not None and str(payload.get("remark")).strip() != "":
                changes["remark"] = str(payload.get("remark")).strip()
            if payload.get("region_hint") is not None and str(payload.get("region_hint")).strip() != "":
                changes["region_hint"] = str(payload.get("region_hint")).strip().upper()
            if payload.get("color") is not None and str(payload.get("color")) != "__keep__":
                changes["color"] = str(payload.get("color"))
            if changes and core.store.update_account(aid, **changes):
                affected += 1
        elif action in ("assign_proxies", "assign_shared_proxy", "clear_proxy"):
            pass
        else:
            raise HTTPException(400, f"不支持的批量操作: {action}")
    skipped_busy: list[str] = []
    if action == "assign_proxies":
        raw_list = payload.get("proxies")
        if isinstance(raw_list, str):
            proxy_lines = [ln.strip() for ln in raw_list.splitlines() if ln.strip()]
        elif isinstance(raw_list, list):
            proxy_lines = [str(x).strip() for x in raw_list if str(x).strip()]
        else:
            proxy_lines = []
        if not proxy_lines:
            raise HTTPException(400, "请至少提供 1 条代理地址（每行一条）")
        with core.ACCOUNT_POOL.cond:
            for idx, aid in enumerate(ids):
                if idx >= len(proxy_lines):
                    break
                if aid in core.ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                try:
                    cfg = AccountProxy.model_validate({"server": proxy_lines[idx]}).configuration()
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(400, f"第 {idx + 1} 条代理格式有误: {exc}") from None
                if core.store.update_account(aid, proxy=cfg, proxy_status={}, note="已批量绑定独立代理"):
                    core.store.append_event(aid, "proxy", f"已 1对1 绑定独立代理 {cfg['server']}")
                    core.engine._last_http_renew.pop(aid, None)
                    affected += 1
    elif action == "assign_shared_proxy":
        source_aid = str(payload.get("source_account_id") or "").strip()
        raw_proxy = payload.get("proxy")
        cfg: dict | None = None
        inherited_status: dict = {}
        if source_aid:
            src_acc = core.store.get_account(source_aid)
            src_proxy = (src_acc or {}).get("proxy") or {}
            if not src_proxy.get("server"):
                raise HTTPException(400, "所选来源账号尚未配置独立代理")
            cfg = core.copy.deepcopy(src_proxy)
            src_ps = (src_acc or {}).get("proxy_status") or {}
            if src_ps.get("proxy_reachable"):
                inherited_status = {
                    "ok": bool(src_ps.get("ok")),
                    "proxy_configured": True,
                    "proxy_reachable": True,
                    "exit_ip": src_ps.get("exit_ip"),
                    "exit_country": src_ps.get("exit_country"),
                    "checked_at": src_ps.get("checked_at") or int(time.time()),
                    "message": src_ps.get("message") or "继承同代理出口检测结果",
                }
        elif isinstance(raw_proxy, str) and raw_proxy.strip():
            try:
                cfg = AccountProxy.model_validate({"server": raw_proxy.strip()}).configuration()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"代理格式有误: {exc}") from None
        elif isinstance(raw_proxy, dict) and str(raw_proxy.get("server") or "").strip():
            try:
                cfg = AccountProxy.model_validate(raw_proxy).configuration()
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"代理格式有误: {exc}") from None
        else:
            raise HTTPException(400, "请输入一条代理地址或选择要复用的已有代理")

        # 若前端刚刚测过连通性且传回有效 proxy_status，可直接沿用出口 IP/地区
        ps_in = payload.get("proxy_status")
        if isinstance(ps_in, dict) and ps_in.get("proxy_reachable") and ps_in.get("exit_ip"):
            inherited_status = {
                "ok": True,
                "proxy_configured": True,
                "proxy_reachable": True,
                "exit_ip": str(ps_in.get("exit_ip")),
                "exit_country": (str(ps_in.get("exit_country") or "").strip().upper() or None),
                "checked_at": int(ps_in.get("checked_at") or time.time()),
                "message": str(ps_in.get("message") or "共用代理连通性检测通过")[:200],
            }

        with core.ACCOUNT_POOL.cond:
            for aid in ids:
                if aid in core.ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                if core.store.update_account(
                    aid,
                    proxy=core.copy.deepcopy(cfg),
                    proxy_status=dict(inherited_status),
                    note=f"已绑定共用独立代理 ({cfg['server']})",
                ):
                    core.store.append_event(aid, "proxy", f"已批量绑定共用独立代理 {cfg['server']}（共 {len(ids)} 号）")
                    core.engine._last_http_renew.pop(aid, None)
                    affected += 1
    elif action == "clear_proxy":
        with core.ACCOUNT_POOL.cond:
            for aid in ids:
                if aid in core.ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                if core.store.update_account(aid, proxy={}, proxy_status={}, note="已移除独立代理，恢复默认网络"):
                    core.store.append_event(aid, "proxy", "已批量移除独立代理")
                    core.engine._last_http_renew.pop(aid, None)
                    affected += 1
    if affected:
        core._schedule_auto_sync()
    return {"ok": True, "action": action, "affected": affected, "skipped_busy": skipped_busy}


@router.post("/admin/accounts/export-cards")
def export_clean_cards(payload: dict = Body(default={}), _=Depends(core.auth)):
    """导出清洗后的标准文本卡密（不含冗长教程）。"""
    core.store._reload_if_changed()
    id_set = set(payload.get("ids") or [])
    lines: list[str] = []
    for a in core.store.accounts:
        if id_set and a["id"] not in id_set:
            continue
        parts: list[str] = []
        head = a.get("email") or a.get("label") or a["id"]
        parts.append(head)
        if a.get("password"):
            parts.append(f"密码：{a['password']}")
        if a.get("totp_secret"):
            parts.append(f"2FA密钥：{a['totp_secret']}")
        if a.get("verify_url"):
            parts.append(f"接码链接：{a['verify_url']}")
        if a.get("region_hint"):
            parts.append(f"节点：{a['region_hint']}")
        if a.get("remark"):
            parts.append(f"备注：{a['remark']}")
        lines.append("----".join(parts))
    return {"count": len(lines), "text": "\n".join(lines)}


# One short-lived receipt per account; credentials are represented only by a hash.
_PROXY_TEST_RECEIPTS: dict[str, dict] = {}
_PROXY_TEST_RECEIPT_TTL = 300


def _proxy_test_identity(proxy: dict, cookies: dict | None) -> str:
    value = json.dumps({"proxy": proxy, "cookies": cookies or {}},
                       sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(value.encode()).hexdigest()


@router.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(core.auth)):
    with core.ACCOUNT_POOL.cond:
        existing = core.store.get_account(aid)
        if not existing:
            raise HTTPException(404, "账号不存在")
        changes = {
            "label": req.label,
            "remark": req.remark,
            "color": req.color,
            "enabled": req.enabled,
            "starred": req.starred,
            "allow_api": req.allow_api,
            "tags": req.tags,
        }
        for field in ("email", "login_type", "totp_url", "verify_url", "region_hint", "login_notes"):
            if field in req.model_fields_set:
                val = getattr(req, field)
                if val is not None:
                    changes[field] = val.strip()
        if "password" in req.model_fields_set and req.password is not None:
            changes["password"] = req.password
        if "totp_secret" in req.model_fields_set and req.totp_secret is not None:
            raw_totp = req.totp_secret.strip()
            changes["totp_secret"] = (core.normalize_totp_secret(raw_totp) or raw_totp) if raw_totp else ""
        if "proxy" in req.model_fields_set:
            if aid in core.ACCOUNT_POOL.busy_accounts:
                raise HTTPException(409, "账号正在执行任务或检测，请稍后再修改代理")
            proxy = req.proxy.configuration(existing.get("proxy")) if req.proxy else {}
            if proxy != (existing.get("proxy") or {}):
                changes.update(proxy=proxy, synced_at=0, last_keepalive=0,
                               checked_at=0, proxy_status={}, ok=None,
                               note="代理已修改，请重新测试")
                receipt = _PROXY_TEST_RECEIPTS.get(aid)
                if (proxy and receipt and 0 <= time.monotonic() - receipt["at"] <= _PROXY_TEST_RECEIPT_TTL
                        and receipt["identity"] == _proxy_test_identity(proxy, existing.get("cookies"))):
                    changes["proxy_status"] = dict(receipt["result"])
                    changes["note"] = "代理配置已保存，账号浏览器状态待测试"
                core.engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = core.store.update_account(aid, **changes)
        core._schedule_auto_sync()
        return core.store.public_account(acc)


@router.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(core.auth)):
    import ipaddress
    import requests
    with core._account_operation(aid) as acc:
        raw_proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else (acc.get("proxy") or None)
        if not raw_proxy or not raw_proxy.get("server"):
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        proxy = core._resolve_effective_proxy(acc, raw_proxy=raw_proxy)
        identity = _proxy_test_identity(raw_proxy, acc.get("cookies"))
        result = {"ok": False, "proxy_configured": True, "proxy_reachable": False,
                  "exit_ip": None, "exit_country": None, "region_match": None,
                  "session_ok": None, "workspace_status": None,
                  "via_front_proxy": bool(proxy and proxy.get("upstream_chain"))}
        try:
            # 优先探测出口 IP 与国家代码，失败再回退 api.ipify.org
            with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
                session.trust_env = False
                ip_val = None
                country_val = None
                try:
                    geo = session.get("https://ipwho.is/", timeout=(5, 8),
                                      allow_redirects=False, **proxy_options)
                    if geo.status_code == 200:
                        gj = geo.json()
                        if gj.get("ip"):
                            ip_val = str(ipaddress.ip_address(gj["ip"]))
                            cc = (gj.get("country_code") or "").strip().upper()
                            if cc:
                                country_val = cc
                except Exception:  # noqa: BLE001
                    pass
                if not ip_val:
                    response = session.get("https://api.ipify.org?format=json",
                                           timeout=(5, 10), allow_redirects=False,
                                           **proxy_options)
                    if response.status_code != 200:
                        raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
                    ip_val = str(ipaddress.ip_address(response.json()["ip"]))
            result["exit_ip"] = ip_val
            result["exit_country"] = country_val
            result["proxy_reachable"] = True
            hint_region = (acc.get("region_hint") or "").strip().upper()
            if country_val and hint_region:
                result["region_match"] = (country_val == hint_region)
            if not acc.get("cookies"):
                mismatch_tip = (
                    f"（注意：代理地区 {country_val} 与建议节点 {hint_region} 不一致）"
                    if result["region_match"] is False else ""
                )
                result.update(
                    ok=True,
                    session_ok=None,
                    message=f"代理出口可达 ({ip_val}{f' / {country_val}' if country_val else ''})，该账号待登录{mismatch_tip}",
                )
            else:
                checked = core.engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
                                                    wake_vm=False, proxy=proxy)
                mismatch_tip = (
                    f"；注意：出口地区 {country_val} 与建议节点 {hint_region} 不一致"
                    if result["region_match"] is False else ""
                )
                result.update(
                    ok=True, session_ok=True, workspace_status=checked.get("status"),
                    message=f"代理出口与 Muse 会话检查通过 ({ip_val}{f' / {country_val}' if country_val else ''}){mismatch_tip}",
                )
        except MuseAuthError:
            result.update(session_ok=False, message="代理可连接，但 Muse 会话认证失败，请重新导入 Cookie")
        except MuseProxyError as exc:
            result["message"] = str(exc)
        except MuseSessionUnavailable as exc:
            core._persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with core.ACCOUNT_POOL.cond:
            current = core.store.get_account(aid)
            if current and identity == _proxy_test_identity(raw_proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = (raw_proxy == (current.get("proxy") or {}))
                if tested_saved:
                    core.store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@router.get("/admin/proxy/front")
def get_front_proxy_config(_=Depends(core.auth)):
    """获取全局前置中转代理配置（脱敏，不返回明文密码）。"""
    return core.store.public_front_proxy()


@router.put("/admin/proxy/front")
def update_front_proxy_config(payload: dict = Body(...), _=Depends(core.auth)):
    """保存全局前置中转代理（前置 → 落地二级链式代理）。"""
    prev = core.store.get_front_proxy()
    enabled = bool(payload.get("enabled", True))
    server_raw = str(payload.get("server") or "").strip()
    if not server_raw:
        res = core.store.set_front_proxy(None)
        return {"ok": True, "config": res, "message": "已清空并关闭全局前置中转代理"}
    try:
        proxy_model = AccountProxy.model_validate({
            "server": server_raw,
            "username": payload.get("username", ""),
            "password": payload.get("password") if payload.get("password") not in (None, "") else None,
        })
        cfg = proxy_model.configuration(prev if prev.get("server") else None)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"前置代理格式有误: {exc}") from None
    cfg["enabled"] = enabled
    res = core.store.set_front_proxy(cfg)
    return {"ok": True, "config": res, "message": "全局前置中转代理已保存"}


@router.post("/admin/proxy/front/test")
def test_front_proxy_config(payload: dict = Body(default={}), _=Depends(core.auth)):
    """测试全局前置中转代理的连通性与出口 IP。"""
    import ipaddress
    import requests

    prev = core.store.get_front_proxy()
    server_raw = str(payload.get("server") or prev.get("server") or "").strip()
    if not server_raw:
        raise HTTPException(400, "请先填写全局前置代理地址")
    try:
        proxy_model = AccountProxy.model_validate({
            "server": server_raw,
            "username": payload.get("username", prev.get("username", "")),
            "password": payload.get("password") if payload.get("password") not in (None, "") else None,
        })
        cfg = proxy_model.configuration(prev if prev.get("server") else None)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"前置代理格式有误: {exc}") from None

    try:
        with request_proxy_context(cfg) as proxy_options, requests.Session() as session:
            session.trust_env = False
            ip_val = None
            country_val = None
            try:
                geo = session.get("https://ipwho.is/", timeout=(5, 8), allow_redirects=False, **proxy_options)
                if geo.status_code == 200:
                    gj = geo.json()
                    if gj.get("ip"):
                        ip_val = str(ipaddress.ip_address(gj["ip"]))
                        country_val = (gj.get("country_code") or "").strip().upper() or None
            except Exception:  # noqa: BLE001
                pass
            if not ip_val:
                r = session.get("https://api.ipify.org?format=json", timeout=(5, 10), allow_redirects=False, **proxy_options)
                if r.status_code != 200:
                    raise MuseProxyError("前置代理出口检测未成功")
                ip_val = str(ipaddress.ip_address(r.json()["ip"]))
        return {
            "ok": True,
            "exit_ip": ip_val,
            "exit_country": country_val,
            "message": f"前置中转连通正常（出口 IP: {ip_val}{f' / {country_val}' if country_val else ''}）",
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"前置中转连接失败: {type(exc).__name__}"}


@router.post("/admin/proxy/test")
def test_standalone_proxy(payload: dict = Body(...), _=Depends(core.auth)):
    """独立代理连通性与出口地区预检（供多账号共用代理弹窗先测速再一键下发）。"""
    import ipaddress
    import requests

    source_aid = str(payload.get("source_account_id") or "").strip()
    raw_proxy = payload.get("proxy")
    if source_aid:
        src = core.store.get_account(source_aid)
        raw_p = (src or {}).get("proxy") or {}
        if not raw_p.get("server"):
            raise HTTPException(400, "所选来源账号尚未配置独立代理")
        proxy = core._resolve_effective_proxy(src, raw_proxy=raw_p)
    elif isinstance(raw_proxy, str) and raw_proxy.strip():
        try:
            parsed_p = AccountProxy.model_validate({
                "server": raw_proxy.strip(),
                "use_front_proxy": bool(payload.get("use_front_proxy")),
            }).configuration()
            proxy = expand_proxy_template(parsed_p, account_id="test", front_proxy=core.store.get_front_proxy())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"代理格式有误: {exc}") from None
    elif isinstance(raw_proxy, dict) and str(raw_proxy.get("server") or "").strip():
        try:
            parsed_p = AccountProxy.model_validate(raw_proxy).configuration()
            proxy = expand_proxy_template(parsed_p, account_id="test", front_proxy=core.store.get_front_proxy())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"代理格式有误: {exc}") from None
    else:
        raise HTTPException(400, "请输入代理地址后再测试")

    result = {
        "ok": False,
        "proxy_configured": True,
        "proxy_reachable": False,
        "exit_ip": None,
        "exit_country": None,
        "checked_at": int(time.time()),
        "message": "",
    }
    try:
        with request_proxy_context(proxy) as proxy_options, requests.Session() as session:
            session.trust_env = False
            ip_val = None
            country_val = None
            try:
                geo = session.get("https://ipwho.is/", timeout=(5, 8), allow_redirects=False, **proxy_options)
                if geo.status_code == 200:
                    gj = geo.json()
                    if gj.get("ip"):
                        ip_val = str(ipaddress.ip_address(gj["ip"]))
                        cc = (gj.get("country_code") or "").strip().upper()
                        if cc:
                            country_val = cc
            except Exception:  # noqa: BLE001
                pass
            if not ip_val:
                resp = session.get("https://api.ipify.org?format=json", timeout=(5, 10), allow_redirects=False, **proxy_options)
                if resp.status_code != 200:
                    raise MuseProxyError("代理出口检测未成功，请检查代理连接或认证")
                ip_val = str(ipaddress.ip_address(resp.json()["ip"]))
        result.update(
            ok=True,
            proxy_reachable=True,
            exit_ip=ip_val,
            exit_country=country_val,
            checked_at=int(time.time()),
            message=f"代理连通正常（出口 IP: {ip_val}{f' / {country_val}' if country_val else ''}）",
        )
    except MuseProxyError as exc:
        result["message"] = str(exc)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        result["message"] = "代理连接失败，请检查协议（http/socks5）、端口、账密或网络"
    return result


@router.delete("/admin/accounts/{aid}")
def del_account(aid: str, clean_profile: bool = True, _=Depends(core.auth)):
    core.profiles.close_account_browser(aid)
    try:
        from desktop_workspace import close_webview_relay
        close_webview_relay(aid)
    except Exception:  # noqa: BLE001
        pass
    pdir = core.store.account_profile_dir(aid)
    ok = core.store.delete_account(aid)
    if not ok:
        raise HTTPException(404, "账号不存在")
    if clean_profile and os.path.isdir(pdir):
        shutil.rmtree(pdir, ignore_errors=True)
    with core.ACCOUNT_POOL.cond:
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        core.engine._last_http_renew.pop(aid, None)
    core._schedule_auto_sync()
    return {"deleted": True, "id": aid}


def _logout_single_account(aid: str) -> dict:
    with core.ACCOUNT_POOL.cond:
        if aid in core.ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "该账号当前正在执行 API 任务，请稍后再退出")
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        core.engine._last_http_renew.pop(aid, None)
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    prof_res = core.profiles.clear_profile_session(aid)
    try:
        from desktop_workspace import close_webview_relay
        close_webview_relay(aid)
    except Exception:  # noqa: BLE001
        pass
    updated = core.store.logout_account(aid)
    if not updated:
        raise HTTPException(404, "账号不存在")
    return {
        "ok": True,
        "id": aid,
        "was_open": prof_res.get("was_open", False),
        "account": core.store.public_account(updated),
        "message": "已退出登录并转为待登录（凭据、指纹与代理配置已保留）",
    }


@router.post("/admin/accounts/{aid}/logout")
def logout_account_endpoint(aid: str, _=Depends(core.auth)):
    """一键退出账号登录态并转为待登录状态，降低多号同时在线风控风险。"""
    res = _logout_single_account(aid)
    core._schedule_auto_sync()
    return res


@router.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(core.auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with core.GEN_LOCK, core._account_operation(aid) as acc:
            try:
                core.engine.start()
                core.engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = core._sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = core.engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        core.store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                core.store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                core.store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                core.store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@router.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(core.auth)):
    return await test_account(aid, _)


@router.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(core.auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(core.parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if core._pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    acc = core.store.update_account(aid, cookies=cookies, ok=None,
                               note="已更新 cookie",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@router.post("/admin/relogin")
def relogin(_=Depends(core.auth)):
    acc = core.store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with core.GEN_LOCK, core._account_operation(acc["id"]) as selected:
            core.engine.start()
            core.engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：锁定切号 / 轻量会话 / 独立浏览器快速登录 -------------------------
@router.get("/admin/active-account")
def get_active_account(_=Depends(core.auth)):
    aid = core.store.active_account_id()
    acc = core.store.get_account(aid) if aid else None
    return {
        "active_account_id": aid,
        "active_label": (acc or {}).get("label") if acc else None,
        "mode": "locked" if aid else "auto",
    }


@router.post("/admin/active-account")
def set_active_account(payload: dict = Body(...), _=Depends(core.auth)):
    raw = payload.get("account_id")
    aid = (raw or "").strip() or None
    try:
        core.store.set_active_account(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    acc = core.store.get_account(aid) if aid else None
    return {
        "ok": True,
        "active_account_id": aid,
        "active_label": (acc or {}).get("label") if acc else None,
        "mode": "locked" if aid else "auto",
    }


@router.post("/admin/accounts/{aid}/activate")
def activate_account(aid: str, _=Depends(core.auth)):
    return set_active_account({"account_id": aid}, True)


@router.post("/admin/accounts/{aid}/session-check")
async def session_check_account(aid: str, wake_vm: bool = False, _=Depends(core.auth)):
    """纯 HTTP 轻量检测会话、VM 状态与 Cookie 到期时间（不启动无头浏览器）。"""
    def _check():
        with core._account_operation(aid) as acc:
            if not acc.get("cookies"):
                raise HTTPException(400, "该账号没有 cookie")
            proxy = core._account_proxy(acc)
            try:
                res = core.engine.renew_session_http(
                    acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                    **({"proxy": proxy} if proxy else {}),
                )
                now_ts = int(time.time())
                meta = res.get("session_meta") or {}
                res_ok = bool(res.get("ok"))
                note = (
                    f"会话有效 (VM: {res.get('vm_state') or '就绪'})"
                    if res_ok
                    else f"会话状态异常 ({res.get('status') or 'unknown'})"
                )
                core.store.update_account(
                    aid,
                    cookies=res["cookies"],
                    cookies_exp=res["cookies_exp"],
                    ok=res_ok,
                    synced_at=now_ts,
                    session_meta=meta,
                )
                core.store.touch_keepalive(aid, res_ok, note)
                updated = core.store.get_account(aid) or {}
                return {
                    "ok": res_ok,
                    "status": res.get("status"),
                    "vm_state": res.get("vm_state"),
                    "session_meta": meta,
                    "expires_at": updated.get("expires_at"),
                    "message": note,
                }
            except MuseAuthError as exc:
                core.store.touch_keepalive(aid, False, str(exc)[:200])
                return {"ok": False, "auth_error": True, "message": str(exc)[:200]}
            except MuseSessionUnavailable as exc:
                core._persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
                meta = {"status": "unavailable", "checked_at": int(time.time())}
                core.store.update_account(aid, session_meta=meta)
                core.store.touch_keepalive(aid, None, str(exc)[:200])
                return {"ok": False, "status": "unavailable", "session_meta": meta, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                core.store.touch_keepalive(aid, None, f"轻量检测未确认: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    return await asyncio.to_thread(_check)


@router.get("/admin/browsers")
def list_open_browsers(_=Depends(core.auth)):
    return {"browsers": core.profiles.list_open_browsers()}


@router.post("/admin/accounts/quick-login/start")
def start_quick_login(req: QuickLoginRequest = Body(default_factory=QuickLoginRequest), _=Depends(core.auth)):
    """拉起独立真实 Chrome 窗口登录 muse.ai 并自动抓取 Cookie 入库。"""
    if not core.has_gui_environment():
        raise HTTPException(
            400,
            "当前服务器为云端无桌面 Linux 节点，无法弹出本地 Chrome 窗口；请直接点「🤖 自动登录」在云端自动抓号，或在本地 Mac 桌面端打开 Chrome 快登。",
        )
    proxy = req.proxy.configuration() if req.proxy else None
    try:
        return core.profiles.start_quick_login(
            label=req.label,
            remark=req.remark,
            color=req.color,
            proxy=proxy,
            account_id=req.account_id,
            auto_close=req.auto_close,
            reset_cookies=req.reset_cookies,
        )
    except core.GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except FileNotFoundError as exc:
        raise HTTPException(500, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"启动快速登录浏览器失败: {exc}") from None


@router.get("/admin/accounts/quick-login/{login_id}")
def get_quick_login(login_id: str, _=Depends(core.auth)):
    res = core.profiles.get_quick_login_status(login_id)
    if not res:
        raise HTTPException(404, "快速登录会话不存在")
    return res


@router.post("/admin/accounts/quick-login/{login_id}/cancel")
def cancel_quick_login(login_id: str, _=Depends(core.auth)):
    if not core.profiles.cancel_quick_login(login_id):
        raise HTTPException(404, "快速登录会话不存在")
    return {"ok": True}


@router.post("/admin/accounts/quick-login/{login_id}/autofill")
async def autofill_quick_login(login_id: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """向正在运行的快速登录 Chrome 窗口一键自动填入邮箱、密码、实时 2FA 或接码验证码。"""
    field = str(payload.get("field") or "").strip().lower()
    if field not in ("email", "password", "totp", "otp", "code"):
        raise HTTPException(400, "field 仅支持 email / password / totp / otp / code")
    st = core.profiles.get_quick_login_status(login_id)
    if not st:
        raise HTTPException(404, "快速登录会话不存在")
    aid = st.get("account_id")
    acc = core.store.get_account(aid) if aid else None
    val = str(payload.get("value") or "").strip()
    target_field = field

    if field == "email":
        val = val or ((acc or {}).get("email") or "").strip()
    elif field == "password":
        val = val or ((acc or {}).get("password") or "")
    elif field == "totp":
        target_field = "code"
        if not val:
            secret = (acc or {}).get("totp_secret") or ""
            if not secret:
                raise HTTPException(400, "该账号未保存 2FA 密钥")
            totp = core.generate_totp(secret)
            if not totp:
                raise HTTPException(400, "2FA 密钥格式无效")
            val = totp["code"]
    elif field == "otp":
        target_field = "code"
        if not val:
            if not acc or not acc.get("verify_url"):
                raise HTTPException(400, "该账号未配置接码链接")
            otp_res = await fetch_account_otp(aid, True)
            val = otp_res.get("primary_code") or ""
            if not val:
                raise HTTPException(400, "已拉取接码内容但未识别出 6 位数字，请稍后重试")
    else:
        target_field = "code"

    if not val:
        raise HTTPException(400, f"该账号缺少可填入的 {field} 内容")
    try:
        res = await asyncio.to_thread(core.profiles.autofill_quick_login, login_id, target_field, val)
        return {"ok": True, "field": field, "filled": True, "detail": res, "code": (val if target_field == "code" else "")}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None


@router.get("/admin/accounts/{aid}/browser/preflight")
def preflight_account_browser(aid: str, _=Depends(core.auth)):
    """打开独立浏览器前的防关联安全体检（同 IP 并发、跨区代理、冷却状态）。"""
    try:
        return core.profiles.preflight_open_browser(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@router.post("/admin/accounts/{aid}/cooldown/clear")
def clear_account_cooldown(aid: str, _=Depends(core.auth)):
    if not core.store.clear_cooldown(aid):
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "message": "已解除风控冷却"}


@router.get("/admin/antiban/config")
def get_antiban_config(_=Depends(core.auth)):
    return core.store.get_antiban_config()


@router.post("/admin/antiban/config")
def save_antiban_config(payload: dict = Body(default={}), _=Depends(core.auth)):
    cfg = core.store.set_antiban_config(payload or {})
    return {"ok": True, "config": cfg}


@router.get("/admin/antiban/audit")
def run_antiban_audit(_=Depends(core.auth)):
    """全账号库防封健康体检：扫描同 IP 关联、跨区代理、未分层主力号、养号期与熔断状态。"""
    accounts = core.store.list_accounts()
    open_map = core.profiles.list_open_browsers()
    logged = [a for a in accounts if not a.get("pending") and a.get("enabled", True)]
    findings: list[dict] = []

    # 1. 同代理共享风险（已登录账号）
    proxy_groups: dict[str, list[dict]] = {}
    direct_logged: list[dict] = []
    for a in logged:
        srv = ((a.get("proxy") or {}).get("server") or "").strip().lower()
        if srv:
            proxy_groups.setdefault(srv, []).append(a)
        else:
            direct_logged.append(a)

    for srv, grp in proxy_groups.items():
        if len(grp) > 1:
            findings.append({
                "id": "shared_proxy_" + hashlib.sha1(srv.encode()).hexdigest()[:6],
                "severity": "high",
                "category": "同代理共享关联",
                "title": f"{len(grp)} 个已登录账号共用同一代理节点",
                "detail": f"代理 {srv} 被多个已登录账号共享，高并发或同时在线易触发连坐风控；建议 1 对 1 拆分独立节点。",
                "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in grp],
            })

    if len(direct_logged) >= 2:
        findings.append({
            "id": "direct_multi",
            "severity": "high",
            "category": "本机同 IP 多号风险",
            "title": f"{len(direct_logged)} 个已登录账号均走本机直连（无独立代理）",
            "detail": "多个账号共享本机同一公网 IP；建议利用 Clash/Mihomo 本地多端口分流 +「批量 1对1 绑代理」拆开出口 IP，且避免同时打开多个直连窗口。",
            "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in direct_logged],
        })

    # 2. 代理出口国家与建议节点不匹配
    mismatch = [a for a in accounts if (a.get("isolation") or {}).get("region_mismatch")]
    if mismatch:
        findings.append({
            "id": "region_mismatch",
            "severity": "high",
            "category": "跨区登录风控",
            "title": f"{len(mismatch)} 个账号代理出口地区与建议节点不一致",
            "detail": "例如日本节点账号挂了美国出口 IP，极易触发自拍验证或封禁，建议立即更换同地区代理。",
            "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in mismatch],
        })

    # 3. 收藏/主力号仍暴露在 API 自动轮转池中
    starred_in_api = [a for a in logged if a.get("starred") and a.get("allow_api", True)]
    if starred_in_api:
        findings.append({
            "id": "starred_api",
            "severity": "medium",
            "category": "主力号分层保护",
            "title": f"{len(starred_in_api)} 个★收藏主力号尚未开启「仅手工自用」",
            "detail": "建议将重要/主力号设为「仅手工自用」，避免 API 自动化高频任务误调主力号。",
            "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in starred_in_api],
        })

    # 4. 熔断冷却或异常账号
    cooled = [a for a in logged if a.get("cooldown_active")]
    if cooled:
        findings.append({
            "id": "cooldown_list",
            "severity": "medium",
            "category": "自动熔断冷却中",
            "title": f"{len(cooled)} 个账号正处于风控保护冷却期",
            "detail": "系统已自动将其暂停移出 API 调度，待冷却结束或排查网络后再恢复。",
            "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in cooled],
        })

    # 5. 新号 24~48h 养号期提示
    warmup = [a for a in logged if a.get("warmup_active")]
    if warmup:
        findings.append({
            "id": "warmup_list",
            "severity": "low",
            "category": "新号养号观察",
            "title": f"{len(warmup)} 个账号处于登录 24~48 小时养号期",
            "detail": "新号前 24~48 小时最高危：请固定同一节点 IP、先做轻度正常对话，切勿立刻开启「自动批准的 Skill / 电商自动下单」或高频拉满 API；API 轮转已默认优先避开养号期新号。",
            "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in warmup],
        })

    # 6. 单代理绑定过多账号的分批登录提醒（含待登录号）
    all_proxy_groups: dict[str, list[dict]] = {}
    for a in accounts:
        srv = ((a.get("proxy") or {}).get("server") or "").strip().lower()
        if srv:
            all_proxy_groups.setdefault(srv, []).append(a)
    for srv, grp in all_proxy_groups.items():
        if len(grp) >= 8:
            logged_in_grp = sum(1 for x in grp if not x.get("pending"))
            pending_in_grp = len(grp) - logged_in_grp
            findings.append({
                "id": "proxy_pool_cap_" + hashlib.sha1(srv.encode()).hexdigest()[:6],
                "severity": "medium" if logged_in_grp > 5 else "low",
                "category": "单节点容量与分批登录提醒",
                "title": f"节点 {srv} 共绑定 {len(grp)} 个账号（已登 {logged_in_grp} / 待登 {pending_in_grp}）",
                "detail": "同一机房/代理 IP 切勿短时间集中批量登录十几个或几十个账号（极易触发 Meta 自拍验证与连坐封号）；建议每节点每天新登 ≤ 3~5 个、同时活跃 ≤ 3~5 个，其余保持「待登录」冷备最安全。",
                "accounts": [{"id": x["id"], "label": x.get("email") or x.get("label")} for x in grp],
            })

    # 计算综合防封健康分
    high_cnt = sum(1 for f in findings if f["severity"] == "high")
    med_cnt = sum(1 for f in findings if f["severity"] == "medium")
    score = max(30, 100 - high_cnt * 20 - med_cnt * 10)
    return {
        "score": score,
        "risk_count": high_cnt + med_cnt,
        "high_count": high_cnt,
        "medium_count": med_cnt,
        "logged_count": len(logged),
        "open_browser_count": len(open_map),
        "antiban": core.store.get_antiban_config(),
        "findings": findings,
    }


@router.post("/admin/accounts/{aid}/browser/open")
def open_account_browser(aid: str, _=Depends(core.auth)):
    try:
        return core.profiles.open_account_browser(aid)
    except core.GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except FileNotFoundError as exc:
        raise HTTPException(500, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"打开独立浏览器失败: {exc}") from None


@router.post("/admin/accounts/{aid}/browser/sync")
def sync_account_browser(aid: str, _=Depends(core.auth)):
    try:
        return core.profiles.sync_account_browser_cookies(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None


@router.post("/admin/accounts/{aid}/browser/close")
def close_account_browser(aid: str, _=Depends(core.auth)):
    if not core.store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    return core.profiles.close_account_browser(aid)


@router.post("/admin/browsers/close-all")
def close_all_open_browsers(_=Depends(core.auth)):
    """优雅关闭全部已打开的账号独立浏览器窗口。"""
    return core.profiles.close_all_open_browsers()


@router.post("/admin/browsers/open-best")
def open_best_account_browser(_=Depends(core.auth)):
    """自动挑选本周余量最高、健康、未打开且不冲突当前 IP 的最佳账号并直接拉起独立浏览器。"""
    if not core.has_gui_environment():
        raise HTTPException(400, "当前为云端无桌面节点，无法弹出本地桌面窗口；请在本机 Mac 客户端点击一键开最优号。")
    best = core.profiles.pick_best_account_for_browser()
    if not best:
        raise HTTPException(404, "暂无可新开的已登录健康账号（可能均已打开窗口、处于冷却或待登录）")
    try:
        res = core.profiles.open_account_browser(best["id"])
        q = best.get("quota") or {}
        rem = f" · 本周剩 {q.get('weekly_remaining_pct')}%" if (q.get("found") and q.get("weekly_remaining_pct") is not None) else ""
        res["message"] = f"已智能选中最佳号 {best.get('email') or best.get('label')}{rem} 并打开独立浏览器"
        return res
    except core.GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"打开最佳号失败: {exc}") from None


# ------------------------- 云端/后台无头全自动登录 & 批量操作 & 告警巡检 -------------------------
_POST_GEN_QUOTA_LOCK = threading.Lock()
_POST_GEN_QUOTA_INFLIGHT: set[str] = set()
_POST_GEN_QUOTA_LAST: dict[str, float] = {}


def _schedule_post_gen_quota_refresh(aid: str, kind: str = "video"):
    """低风控完单「搭便车」纯 HTTP 额度同步：
    1. 仅在真实消耗额度的图片/视频生成完成后触发（不做无关定时盲轮询）；
    2. 按账号加去重锁 + 冷却间隔（视频 90s / 图片 180s），并发抽卡最多只发 1 次；
    3. 模拟人类生成完成后 4~8 秒自然查看延迟，只走纯 HTTP + 该号原代理/Cookie，不拉起浏览器、失败静默跳过。
    """
    if not aid:
        return
    cooldown = 90.0 if kind == "video" else 180.0
    now = time.monotonic()
    with _POST_GEN_QUOTA_LOCK:
        if aid in _POST_GEN_QUOTA_INFLIGHT:
            return
        if now - _POST_GEN_QUOTA_LAST.get(aid, 0.0) < cooldown:
            return
        _POST_GEN_QUOTA_INFLIGHT.add(aid)

    def _run():
        import random
        try:
            time.sleep(random.uniform(3.8, 8.2))
            if aid in core._browser_mutex_excluded_ids() or aid in core.ACCOUNT_POOL.busy_snapshot():
                return
            updated = _maybe_piggyback_quota(aid, min_interval_sec=int(cooldown), http_only=True)
            if updated:
                with _POST_GEN_QUOTA_LOCK:
                    _POST_GEN_QUOTA_LAST[aid] = time.monotonic()
                    if len(_POST_GEN_QUOTA_LAST) > 512:
                        cutoff = time.monotonic() - 3600.0
                        for k in [x for x, ts in _POST_GEN_QUOTA_LAST.items() if ts < cutoff]:
                            _POST_GEN_QUOTA_LAST.pop(k, None)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _POST_GEN_QUOTA_LOCK:
                _POST_GEN_QUOTA_INFLIGHT.discard(aid)

    threading.Thread(target=_run, daemon=True, name=f"quota-piggy-{aid[:8]}").start()


def _maybe_piggyback_quota(aid: str, min_interval_sec: int = 300, http_only: bool = False) -> bool:
    """低风控「搭便车」近实时额度刷新：优先走纯 HTTP Server Action（~200ms），
    严格复用该账号专属指纹 UA 与独立代理，写回前走原子合并并校验账号未登出。"""
    try:
        acc = core.store.get_account(aid)
        if not acc or not acc.get("cookies"):
            return False
        q_old = acc.get("quota") or {}
        last_chk = int(q_old.get("checked_at") or 0)
        if last_chk and (time.time() - last_chk) < min_interval_sec:
            return False
        fp = acc.get("fingerprint") if isinstance(acc.get("fingerprint"), dict) else {}
        acc_ua = str(fp.get("user_agent") or "").strip() or None
        q_new = None
        try:
            q_new = fetch_muse_quota_http(
                acc.get("cookies") or {},
                proxy=core._account_proxy(acc),
                user_agent=acc_ua,
            )
        except core.MuseProtocolAuthError:
            return False
        except Exception:  # noqa: BLE001
            q_new = None
        if not (isinstance(q_new, dict) and q_new.get("found")) and not http_only:
            q_new = core.engine.quota_on_current_page()
        if isinstance(q_new, dict) and q_new.get("found"):
            src = str(q_new.get("source") or "http_action")
            updated, _ = core.store.merge_quota(aid, q_new, source=src, require_cookies=True)
            if updated:
                core._schedule_auto_sync()
            return updated
    except Exception:  # noqa: BLE001
        pass
    return False


def _refresh_quota_after_login(aid: str):
    """自动登录成功后顺手查一次初始额度：先纯 HTTP（不占 GEN_LOCK），未命中再按统一锁序降级 CDP。"""
    try:
        q = None
        with core._account_operation(aid) as acc:
            cookies = acc.get("cookies") or {}
            if not cookies:
                return
            try:
                q = fetch_muse_quota_http(cookies, proxy=core._account_proxy(acc))
            except core.MuseProtocolAuthError:
                return
            except Exception:  # noqa: BLE001
                q = None
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                core.store.update_account(aid, quota=q)
                core._schedule_auto_sync()
                return
        # 必须先释放 _account_operation 再按统一锁序 GEN_LOCK -> _account_operation 降级，避免 AB-BA 死锁
        with core.GEN_LOCK, core._account_operation(aid) as acc:
            cookies = acc.get("cookies") or {}
            if not cookies:
                return
            core.engine.start()
            q = core.engine.quota(cookies, acc.get("cookies_exp"), account_id=aid, prefer_http=False)
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                core.store.update_account(aid, quota=q)
                core._schedule_auto_sync()
    except Exception as exc:  # noqa: BLE001
        core.log.warning("自动登录后读取初始额度失败 (%s): %s", aid, exc)


@router.post("/admin/accounts/batch/auto-login")
def start_batch_auto_login(payload: dict = Body(default={}), _=Depends(core.auth)):
    ids = payload.get("account_ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids:
        # 若未指定，则自动选择全部待登录且带凭据的账号
        ids = [
            a["id"] for a in core.store.accounts
            if not a.get("cookies") and a.get("email") and (a.get("password") or a.get("verify_url"))
        ]
    try:
        return core.profiles.start_batch_auto_login(ids, post_login_cb=_refresh_quota_after_login)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/admin/accounts/{aid}/auto-login")
def start_account_auto_login(aid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """使用账号已存凭据在无头隔离浏览器中自动登录（支持 mode=auto|password|otp 智能分流与人工补码协同）。"""
    mode = str((payload or {}).get("mode") or "auto").strip().lower()
    try:
        return core.profiles.start_auto_login(aid, post_login_cb=_refresh_quota_after_login, mode=mode)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"启动自动登录失败: {exc}") from None


@router.post("/admin/auto-login/{job_id}/code")
def submit_auto_login_code(job_id: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """为正在等待验证码的自动登录任务提交人工收到的 6 位验证码。"""
    code = str((payload or {}).get("code") or "").strip()
    try:
        return core.profiles.submit_auto_login_code(job_id, code)
    except KeyError:
        raise HTTPException(404, "自动登录任务不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/admin/auto-login/{job_id}")
def get_auto_login_status(job_id: str, _=Depends(core.auth)):
    job = core.profiles.get_auto_login(job_id)
    if not job:
        raise HTTPException(404, "自动登录任务不存在")
    return job


@router.get("/admin/auto-logins")
def list_auto_logins(_=Depends(core.auth)):
    return {"jobs": core.profiles.list_auto_logins()}


_BATCH_QUOTA_LOCK = threading.Lock()
_BATCH_QUOTA_STATE: dict[str, Any] = {"running": False, "total": 0, "done": 0, "ok": 0, "failed": 0, "message": ""}


def _run_batch_quota_worker(account_ids: list[str], interval_sec: float = 8.0, notify_summary: bool = False):
    with _BATCH_QUOTA_LOCK:
        if _BATCH_QUOTA_STATE["running"]:
            return False
        _BATCH_QUOTA_STATE.update(running=True, total=len(account_ids), done=0, ok=0, failed=0, message="正在逐个低频巡检额度…")

    def _job():
        ok_cnt = 0
        fail_cnt = 0
        expired_labels: list[str] = []
        try:
            for idx, aid in enumerate(account_ids):
                acc = core.store.get_account(aid)
                if not acc or not acc.get("cookies"):
                    continue
                lbl = acc.get("email") or acc.get("label") or aid
                with _BATCH_QUOTA_LOCK:
                    _BATCH_QUOTA_STATE["message"] = f"[{idx + 1}/{len(account_ids)}] 正在检测 {lbl}…"
                if aid in core.profiles.list_open_browsers():
                    with _BATCH_QUOTA_LOCK:
                        _BATCH_QUOTA_STATE.update(done=idx + 1, message=f"[{idx + 1}/{len(account_ids)}] 跳过正在使用独立窗口的 {lbl}")
                    continue
                try:
                    q = None
                    with core._account_operation(aid) as locked_acc:
                        refreshed = core._renew_and_persist(aid, wake_vm=False, force=True)
                        ck = (refreshed or locked_acc).get("cookies") or {}
                        try:
                            q = fetch_muse_quota_http(ck, proxy=core._account_proxy(locked_acc))
                        except core.MuseProtocolAuthError as exc:
                            raise MuseAuthError(str(exc)) from exc
                        except Exception:  # noqa: BLE001
                            q = None
                        if isinstance(q, dict) and q.get("found"):
                            q["checked_at"] = int(time.time())
                            core.store.update_account(aid, quota=q, ok=True)
                    if not (isinstance(q, dict) and q.get("found")):
                        # 严格遵循全局锁序 GEN_LOCK -> _account_operation 防止死锁
                        with core.GEN_LOCK, core._account_operation(aid) as locked_acc:
                            ck = locked_acc.get("cookies") or {}
                            ce = locked_acc.get("cookies_exp") or {}
                            core.engine.start()
                            q = core.engine.quota(ck, ce, account_id=aid, prefer_http=False)
                            if isinstance(q, dict) and q.get("found"):
                                q["checked_at"] = int(time.time())
                                core.store.update_account(aid, quota=q, ok=True)
                    ok_cnt += 1
                except MuseAuthError as exc:
                    core.store.mark(aid, False, str(exc))
                    fail_cnt += 1
                    expired_labels.append(lbl)
                except Exception as exc:  # noqa: BLE001
                    core.log.warning("批量查额度异常 (%s): %s", aid, exc)
                    fail_cnt += 1
                with _BATCH_QUOTA_LOCK:
                    _BATCH_QUOTA_STATE.update(done=idx + 1, ok=ok_cnt, failed=fail_cnt)
                if idx + 1 < len(account_ids):
                    time.sleep(max(4.0, float(interval_sec)) + random.uniform(0.5, 2.5))
            core._schedule_auto_sync()
            summary = f"巡检完成：共 {len(account_ids)} 号，正常 {ok_cnt} 号，异常/失效 {fail_cnt} 号"
            if expired_labels:
                summary += f"（失效：{', '.join(expired_labels[:5])}）"
            with _BATCH_QUOTA_LOCK:
                _BATCH_QUOTA_STATE["message"] = summary
            core.store.set_alerts_config({"last_patrol_date": time.strftime("%Y-%m-%d"), "last_patrol_summary": summary})
            if notify_summary or expired_labels:
                core._send_alert("Muse Hub 巡检日报", summary, dedup_key="patrol_report", cooldown_sec=600.0)
            core._check_low_pool_alert()
        finally:
            with _BATCH_QUOTA_LOCK:
                _BATCH_QUOTA_STATE["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return True


@router.post("/admin/accounts/batch/action")
def batch_accounts_multi_action(payload: dict = Body(default={}), _=Depends(core.auth)):
    """多选批量操作：仅手工/允许API、启用/禁用、设色标、加/清标签、解除冷却、删除、批量查额度、批量自动登录。"""
    ids = payload.get("account_ids") if isinstance(payload, dict) else []
    action = str((payload or {}).get("action") or "").strip()
    value = (payload or {}).get("value")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "请先勾选至少一个账号")

    if action == "auto_login":
        try:
            job = core.profiles.start_batch_auto_login(ids, post_login_cb=_refresh_quota_after_login)
            return {"ok": True, "action": action, "job": job, "message": f"已启动 {job['total']} 个账号的后台顺序自动登录"}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    if action == "check_quota":
        logged_ids = [aid for aid in ids if (core.store.get_account(aid) or {}).get("cookies")]
        if not logged_ids:
            raise HTTPException(400, "勾选的账号中暂无已登录账号，无法查询额度")
        started = _run_batch_quota_worker(logged_ids, interval_sec=8.0, notify_summary=False)
        if not started:
            raise HTTPException(409, "已有批量查额度/巡检任务正在运行中，请稍候")
        return {"ok": True, "action": action, "total": len(logged_ids), "message": f"已启动 {len(logged_ids)} 个账号的低频后台查额度"}

    affected = 0
    for aid in ids:
        if action == "delete":
            core.profiles.close_account_browser(aid)
            if core.store.delete_account(aid):
                affected += 1
            continue
        if action == "logout":
            with core.ACCOUNT_POOL.cond:
                if aid in core.ACCOUNT_POOL.busy_accounts:
                    continue
                _PROXY_TEST_RECEIPTS.pop(aid, None)
                core.engine._last_http_renew.pop(aid, None)
            if not (core.store.get_account(aid) or {}).get("cookies"):
                continue
            core.profiles.clear_profile_session(aid)
            if core.store.logout_account(aid):
                affected += 1
            continue
        acc = core.store.get_account(aid)
        if not acc:
            continue
        if action == "set_allow_api":
            core.store.update_account(aid, allow_api=bool(value))
            affected += 1
        elif action == "set_enabled":
            core.store.update_account(aid, enabled=bool(value))
            affected += 1
        elif action == "set_color":
            core.store.update_account(aid, color=str(value or ""))
            affected += 1
        elif action == "add_tag":
            tag = str(value or "").strip()
            if tag:
                cur = list(acc.get("tags") or [])
                cur.append(tag)
                core.store.update_account(aid, tags=cur)
                affected += 1
        elif action == "clear_tags":
            core.store.update_account(aid, tags=[])
            affected += 1
        elif action == "clear_cooldown":
            if core.store.clear_cooldown(aid):
                affected += 1
        else:
            raise HTTPException(400, f"不支持的批量操作类型: {action}")
    if affected:
        core._schedule_auto_sync()
    return {"ok": True, "action": action, "affected": affected, "message": f"批量操作完成，共处理 {affected} 个账号"}


@router.post("/admin/accounts/batch/export")
def batch_accounts_export(payload: dict = Body(default={}), _=Depends(core.auth)):
    """导出勾选账号为标准卡密文本（每行 email----password----totp/verify_url）。"""
    ids = set((payload or {}).get("account_ids") or [])
    fmt = str((payload or {}).get("format") or "text").lower()
    picked = [a for a in core.store.accounts if (not ids or a["id"] in ids)]
    if fmt == "json":
        return {"count": len(picked), "accounts": picked}
    lines: list[str] = []
    for a in picked:
        parts = [a.get("email") or a.get("label") or a["id"]]
        if a.get("password"):
            parts.append(f"密码：{a['password']}")
        if a.get("totp_secret"):
            parts.append(f"2FA密钥：{a['totp_secret']}")
        if a.get("verify_url"):
            parts.append(a["verify_url"])
        if a.get("remark"):
            parts.append(f"备注：{a['remark']}")
        lines.append("----".join(parts))
    return {"count": len(lines), "text": "\n".join(lines)}


@router.get("/admin/alerts/config")
def get_alerts_config(_=Depends(core.auth)):
    cfg = core.store.get_alerts_config()
    with _BATCH_QUOTA_LOCK:
        patrol_state = dict(_BATCH_QUOTA_STATE)
    return {**cfg, "patrol_state": patrol_state}


@router.patch("/admin/alerts/config")
def patch_alerts_config(payload: dict = Body(default={}), _=Depends(core.auth)):
    return core.store.set_alerts_config(payload if isinstance(payload, dict) else {})


@router.post("/admin/alerts/test")
async def test_alert_push(_=Depends(core.auth)):
    res = await asyncio.to_thread(
        core._send_alert_sync,
        "Muse Hub 告警通道测试",
        f"推送测试成功！当前节点：{_public_base() or '本地节点'}，账号总数：{len(core.store.accounts)}。",
        True,
    )
    if not res.get("sent"):
        raise HTTPException(400, res.get("reason") or f"测试推送未成功：{res.get('channels')}")
    return {"ok": True, **res}


@router.post("/admin/patrol/run")
def run_patrol_now(_=Depends(core.auth)):
    logged_ids = [a["id"] for a in core.store.accounts if a.get("enabled", True) and a.get("cookies")]
    if not logged_ids:
        raise HTTPException(400, "暂无已登录的启用账号可供巡检")
    cfg = core.store.get_alerts_config()
    started = _run_batch_quota_worker(logged_ids, interval_sec=float(cfg.get("patrol_interval_sec") or 25), notify_summary=True)
    if not started:
        raise HTTPException(409, "已有巡检或批量查额度任务在运行中")
    return {"ok": True, "total": len(logged_ids), "message": f"已启动错峰巡检（共 {len(logged_ids)} 个已登录账号），完成后将推送日报"}


@router.get("/favicon.ico", include_in_schema=False)
def favicon():
    icon_path = os.path.join(core.BASE_DIR, "web", "icon.svg")
    if os.path.isfile(icon_path):
        return FileResponse(icon_path, media_type="image/svg+xml")
    return core.Response(status_code=204)


# ------------------------- 管理：专用 API 子 Key / 加密备份 / 每日快照 -------------------------
@router.get("/admin/subkeys")
def list_api_subkeys(_=Depends(core.auth)):
    return {"subkeys": core.store.list_subkeys()}


@router.post("/admin/subkeys")
def create_api_subkey(payload: dict = Body(default={}), _=Depends(core.auth)):
    name = str(payload.get("name") or "").strip()
    created = core.store.create_subkey(name=name)
    return {
        **created,
        "message": "已签发专用 API 子 Key（仅限调用 /v1/*，无法访问管理后台；请立即复制保存）",
    }


@router.delete("/admin/subkeys/{kid}")
def delete_api_subkey(kid: str, _=Depends(core.auth)):
    if not core.store.delete_subkey(kid):
        raise HTTPException(404, "子 Key 不存在")
    return {"deleted": True, "id": kid}


@router.post("/admin/backup/encrypted")
def export_encrypted_backup(payload: dict = Body(default={}), _=Depends(core.auth)):
    """使用口令导出认证加密的 .musevault 备份文件（含全部账号凭据、指纹与代理）。"""
    passphrase = str(payload.get("passphrase") or "")
    try:
        snap = core.store.export_sync_snapshot()
        vault = encrypt_vault(snap, passphrase)
        return {
            "ok": True,
            "filename": f"muse-hub-vault-{time.strftime('%Y%m%d-%H%M')}.musevault",
            "account_count": len(snap.get("accounts") or []),
            "vault": vault,
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.post("/admin/backup/encrypted/restore")
def restore_encrypted_backup(payload: dict = Body(default={}), _=Depends(core.auth)):
    """使用口令解密 .musevault 备份并双向合并还原到账号库。"""
    passphrase = str(payload.get("passphrase") or "")
    vault = payload.get("vault")
    if isinstance(vault, str):
        try:
            vault = json.loads(vault)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, "备份文件内容不是有效 JSON") from exc
    try:
        decrypted = decrypt_vault(vault, passphrase)
        accs = decrypted.get("accounts") if isinstance(decrypted, dict) else None
        if not isinstance(accs, list):
            raise ValueError("解密后的备份缺少 accounts 数据")
        res = core.store.merge_sync_snapshot(accs, decrypted.get("deleted") or {})
        core._schedule_auto_sync()
        return {"ok": True, **res, "message": f"加密备份已还原：新增 {res['added']}，更新 {res['updated']}，共 {res['total']} 个账号"}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/admin/snapshots")
def list_local_snapshots(_=Depends(core.auth)):
    return {"snapshots": core.store.list_snapshots()}


@router.post("/admin/snapshots")
def create_local_snapshot(_=Depends(core.auth)):
    snap = core.store.create_manual_snapshot()
    return {"ok": True, "snapshot": snap, "message": f"已保存快照 {snap['name']}（{snap['count']} 个账号）"}


@router.post("/admin/snapshots/{name}/restore")
def restore_local_snapshot(name: str, _=Depends(core.auth)):
    try:
        res = core.store.restore_snapshot(name)
        core._schedule_auto_sync()
        return {"ok": True, **res, "message": f"已从快照 {name} 还原合并：新增 {res['added']}，更新 {res['updated']}"}
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/admin/accounts/{aid}/environment")
def get_account_environment(aid: str, _=Depends(core.auth)):
    """查看账号独立防关联浏览器环境的详细指纹、缓存体积、代理与隔离状态。"""
    try:
        return core.profiles.get_environment_info(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@router.post("/admin/accounts/{aid}/fingerprint/regenerate")
def regenerate_account_fingerprint(aid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """重新为账号生成全新独立浏览器指纹（可同步按地区调整时区与语言）。"""
    region_hint = payload.get("region_hint")
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
    try:
        fp = core.store.regenerate_fingerprint(aid, region_hint=region_hint, overrides=overrides)
        core._schedule_auto_sync()
        return {"ok": True, "account_id": aid, "fingerprint": fp,
                "message": f"已更换新独立指纹 {fp.get('fp_id')}（重启该账号窗口后生效）"}
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@router.post("/admin/accounts/{aid}/environment/reset")
def reset_account_environment(aid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """关闭窗口并彻底清空该账号本地独立 Chrome 缓存目录，可选更换指纹或清空会话。"""
    regenerate_fp = bool(payload.get("regenerate_fp", True))
    clear_cookies = bool(payload.get("clear_cookies", False))
    try:
        return core.profiles.reset_account_environment(
            aid, regenerate_fp=regenerate_fp, clear_cookies=clear_cookies
        )
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


# ------------------------- 管理：额度与邀请余额 -------------------------
@router.post("/admin/accounts/{aid}/invite")
async def query_invite(aid: str, _=Depends(core.auth)):
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with core.GEN_LOCK, core._account_operation(aid) as locked_acc:
            core.engine.start()
            r = core.engine.invite_balance(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=aid)
            if r.get("found"):
                r["checked_at"] = int(time.time())
                core.store.update_account(aid, invite=r)
            return r

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"found": False, "reason": str(exc)[:200]}, status_code=200)


@router.post("/admin/invite/refresh-all")
async def refresh_all_invite(_=Depends(core.auth)):
    targets = [a for a in core.store.accounts if a.get("enabled", True) and a.get("cookies")]
    if not targets:
        return {"results": [], "ok_count": 0, "fail_count": 0, "message": "没有可刷新的账号"}
    results = []
    for acc in targets:
        aid = acc["id"]

        def _probe(account_id=aid):
            with core.GEN_LOCK, core._account_operation(account_id) as locked_acc:
                core.engine.start()
                r = core.engine.invite_balance(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=account_id)
                if r.get("found"):
                    r["checked_at"] = int(time.time())
                    core.store.update_account(account_id, invite=r)
                return r

        try:
            r = await asyncio.to_thread(_probe)
            results.append({"id": aid, "label": acc.get("label"), "ok": bool(r.get("found")),
                            "invite": r, "error": r.get("reason") if not r.get("found") else None})
        except Exception as exc:  # noqa: BLE001
            results.append({"id": aid, "label": acc.get("label"), "ok": False, "error": str(exc)[:200]})
        await asyncio.sleep(0)
    ok = sum(1 for r in results if r["ok"])
    return {"results": results, "ok_count": ok, "fail_count": len(results) - ok,
            "message": f"邀请余额刷新完成：成功 {ok} 个，失败 {len(results) - ok} 个"}


@router.post("/admin/accounts/{aid}/quota-passive")
def admin_account_quota_passive(aid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """零请求被动额度上报：接收桌面工作台在隔离世界（WKContentWorld.defaultClient）被动读取的界面额度。
    统一规范字段契约（weekly_reset / extra_left / extra_remaining），原子合并并防护陈旧 DOM 倒退覆盖。
    """
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    p = payload if isinstance(payload, dict) else {}
    patch: dict[str, Any] = {}

    if p.get("weekly_used_pct") is not None:
        try:
            val = float(p["weekly_used_pct"])
            if core.math.isfinite(val):
                pct = round(max(0.0, min(100.0, val)), 1)
                pct = int(pct) if pct == int(pct) else pct
                patch["weekly_used_pct"] = pct
                patch["weekly_remaining_pct"] = round(max(0.0, 100.0 - pct), 1)
                if patch["weekly_remaining_pct"] == int(patch["weekly_remaining_pct"]):
                    patch["weekly_remaining_pct"] = int(patch["weekly_remaining_pct"])
        except (TypeError, ValueError, OverflowError):
            pass

    if p.get("extra_used_pct") is not None:
        try:
            eval_f = float(p["extra_used_pct"])
            if core.math.isfinite(eval_f):
                epct = round(max(0.0, min(100.0, eval_f)), 1)
                patch["extra_used_pct"] = int(epct) if epct == int(epct) else epct
        except (TypeError, ValueError, OverflowError):
            pass

    plan_v = str(p.get("plan") or "").strip()[:48]
    if plan_v:
        patch["plan"] = plan_v

    reset_v = str(p.get("weekly_reset") or p.get("weekly_reset_text") or "").strip()[:80]
    if reset_v:
        patch["weekly_reset"] = reset_v
        patch["weekly_reset_text"] = reset_v

    extra_v = str(p.get("extra_remaining") or p.get("extra_left") or p.get("extra_remaining_text") or "").strip()[:80]
    if extra_v:
        patch["extra_left"] = extra_v
        patch["extra_remaining"] = extra_v
        patch["extra_left_text"] = extra_v

    if not patch:
        return {"ok": True, "updated": False, "quota": dict(acc.get("quota") or {})}

    updated, merged = core.store.merge_quota(
        aid, patch, source="passive_dom", protect_fresh_sec=120, require_cookies=False,
    )
    if updated:
        core._schedule_auto_sync()
    return {"ok": True, "updated": updated, "quota": merged or {}}


@router.post("/admin/quota/refresh-all")
async def refresh_all_quota(_=Depends(core.auth)):
    open_ids = set(core.profiles.list_open_browsers().keys())
    targets = [a for a in core.store.accounts if a.get("enabled", True) and a.get("cookies") and a["id"] not in open_ids]
    if not targets:
        return {"results": [], "ok_count": 0, "fail_count": 0, "message": "没有可刷新的账号（已自动跳过正在开独立窗口的账号）"}
    results = []
    for idx, acc in enumerate(targets):
        aid = acc["id"]

        def _probe(account_id=aid):
            with core.GEN_LOCK, core._account_operation(account_id) as locked_acc:
                core.engine.start()
                q = core.engine.quota(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=account_id)
                if not q.get("found"):
                    raise MuseGenerationError("额度面板未读到有效数据")
                q["checked_at"] = int(time.time())
                core.store.update_account(account_id, quota=q)
                core.store.mark(account_id, True, "额度已刷新")
                return q

        try:
            q = await asyncio.to_thread(_probe)
            results.append({"id": aid, "label": acc.get("label"), "ok": True, "quota": q})
        except MuseAuthError as exc:
            msg = str(exc)[:200]
            core.store.mark(aid, False, msg)
            results.append({"id": aid, "label": acc.get("label"), "ok": False, "error": msg})
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:200]
            results.append({"id": aid, "label": acc.get("label"), "ok": False, "error": msg})
        if idx + 1 < len(targets):
            # 低风控随机错峰间隔（3.5~6.5 秒），避免多号瞬间高频并发触发异常
            await asyncio.sleep(random.uniform(3.5, 6.5))
    ok_count = sum(1 for r in results if r["ok"])
    if ok_count:
        core._schedule_auto_sync()
    return {"results": results, "ok_count": ok_count, "fail_count": len(results) - ok_count,
            "message": f"低风控错峰刷新完成：成功 {ok_count} 个，失败 {len(results) - ok_count} 个"}


@router.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(core.auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"免费版","weekly_reset":"12月9日",
             "weekly_used_pct":0,"weekly_remaining_pct":100,
             "extra_left":"剩余 10 亿个词元","extra_used_pct":0,"extra_expires":"never"}
    """
    acc = core.store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号尚未登录（无 Cookie），请先点击「去登录」")

    def _probe():
        # 第一步：不占 GEN_LOCK，纯 HTTP Next.js Server Action 查额度（~200ms）
        q = None
        with core._account_operation(aid) as locked_acc:
            try:
                q = fetch_muse_quota_http(locked_acc["cookies"], proxy=core._account_proxy(locked_acc))
            except core.MuseProtocolAuthError as exc:
                raise MuseAuthError(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                core.log.debug("单号纯 HTTP 查额度回退 CDP (%s): %s", aid, type(exc).__name__)
                q = None
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                core.store.update_account(aid, quota=q)
                core._schedule_auto_sync()
                return q
        # 第二步：HTTP 未命中，先退出账号租约再按统一锁序 GEN_LOCK -> _account_operation 降级 CDP（杜绝 AB-BA 死锁）
        with core.GEN_LOCK, core._account_operation(aid) as locked_acc:
            core.engine.start()
            q = core.engine.quota(locked_acc["cookies"], locked_acc.get("cookies_exp"),
                             account_id=aid, prefer_http=False)
            if not q.get("found"):
                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
            q["checked_at"] = int(time.time())
            core.store.update_account(aid, quota=q)
            core._schedule_auto_sync()
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        core.log.warning("查询额度鉴权失效 %s: %s", aid, exc)
        core.store.mark(aid, False, str(exc)[:200])
        raise HTTPException(502, f"该账号会话已失效：{exc}") from exc
    except MuseGenerationError as exc:
        core.log.warning("查询额度失败 %s: %s", aid, exc)
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        core.log.warning("查询额度异常 %s: %s", aid, exc)
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@router.post("/admin/quota")
async def query_any_quota(_=Depends(core.auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = core.store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (core.CFG.public_base or "").rstrip("/")


@router.get("/admin/apikey")
def get_apikey(_=Depends(core.auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": core.CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@router.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(core.auth)):
    """生成新的 API Key，写入 .env 并立即生效（不用重启）。"""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = core.CFG.api_key
    core.CFG.api_key = new_key
    _persist_env("MUSE2API_KEY", new_key)
    return {"ok": True, "api_key": new_key, "previous": old,
            "message": "已生成新 Key 并立即生效；旧 Key 已失效，请更新下游项目"}


_ENV_FILE_LOCK = threading.Lock()


def _persist_env(key: str, value: str):
    """把配置安全写回 .env（拒绝换行注入、持锁防并发覆盖、原子替换）。"""
    clean_key = str(key or "").strip()
    clean_val = str(value or "")
    if not re.match(r"^[A-Z0-9_]{1,64}$", clean_key):
        raise ValueError("无效环境变量名")
    if "\r" in clean_val or "\n" in clean_val or "\x00" in clean_val:
        raise ValueError("环境变量值不能包含换行或控制字符")
    path = os.path.join(core.CFG.base_dir, ".env")
    with _ENV_FILE_LOCK:
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        found = False
        for i, ln in enumerate(lines):
            if ln.strip().startswith(clean_key + "="):
                lines[i] = f"{clean_key}={clean_val}"
                found = True
        if not found:
            lines.append(f"{clean_key}={clean_val}")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".env-", suffix=".tmp", dir=os.path.dirname(path) or ".")
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("\n".join(lines).strip() + "\n")
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


# ------------------------- 管理：Cookie 获取 -------------------------
@router.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(core.BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@router.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(core.BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for root, dirs, names in os.walk(src):
            dirs.sort()
            for name in sorted(names):
                p = os.path.join(root, name)
                relative_path = os.path.relpath(p, src).replace(os.sep, "/")
                z.write(p, f"muse2api-extension/{relative_path}")
    buf.seek(0)
    return core.Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@router.get("/admin/extension/files")
def extension_files(_=Depends(core.auth)):
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(core.BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}

__all__ = [
    "router",
    "_BACKUP_EXTRA_KEYS",
    "_BATCH_QUOTA_LOCK",
    "_BATCH_QUOTA_STATE",
    "_ENV_FILE_LOCK",
    "_POST_GEN_QUOTA_INFLIGHT",
    "_POST_GEN_QUOTA_LAST",
    "_POST_GEN_QUOTA_LOCK",
    "_PROXY_TEST_RECEIPTS",
    "_PROXY_TEST_RECEIPT_TTL",
    "_detect_format",
    "_extract_otp_codes",
    "_import_entries",
    "_logout_single_account",
    "_mask_secret",
    "_maybe_piggyback_quota",
    "_persist_env",
    "_proxy_dict_from_url",
    "_proxy_test_identity",
    "_public_base",
    "_refresh_quota_after_login",
    "_run_batch_quota_worker",
    "_schedule_post_gen_quota_refresh",
    "activate_account",
    "add_account",
    "admin_account_quota_passive",
    "admin_status",
    "autofill_quick_login",
    "batch_accounts_action",
    "batch_accounts_export",
    "batch_accounts_multi_action",
    "cancel_quick_login",
    "clear_account_cooldown",
    "close_account_browser",
    "close_all_open_browsers",
    "cookie_helper",
    "create_api_subkey",
    "create_local_snapshot",
    "del_account",
    "delete_api_subkey",
    "export_accounts",
    "export_clean_cards",
    "export_encrypted_backup",
    "extension_files",
    "extension_zip",
    "favicon",
    "fetch_account_otp",
    "get_account_credentials",
    "get_account_environment",
    "get_account_totp",
    "get_active_account",
    "get_alerts_config",
    "get_all_accounts_totp",
    "get_antiban_config",
    "get_apikey",
    "get_auto_login_status",
    "get_front_proxy_config",
    "get_quick_login",
    "import_account_cards",
    "import_accounts",
    "import_files",
    "import_legacy_accounts",
    "import_preview",
    "list_accounts",
    "list_api_subkeys",
    "list_auto_logins",
    "list_local_snapshots",
    "list_open_browsers",
    "logout_account_endpoint",
    "open_account_browser",
    "open_best_account_browser",
    "patch_account",
    "patch_alerts_config",
    "preflight_account_browser",
    "preview_account_cards",
    "query_any_quota",
    "query_invite",
    "query_quota",
    "refresh_all_invite",
    "refresh_all_quota",
    "regenerate_account_fingerprint",
    "relogin",
    "relogin_account",
    "reset_account_environment",
    "restore_encrypted_backup",
    "restore_local_snapshot",
    "rotate_apikey",
    "run_antiban_audit",
    "run_patrol_now",
    "save_antiban_config",
    "session_check_account",
    "set_active_account",
    "start_account_auto_login",
    "start_batch_auto_login",
    "start_quick_login",
    "submit_auto_login_code",
    "sync_account_browser",
    "test_account",
    "test_account_proxy",
    "test_alert_push",
    "test_front_proxy_config",
    "test_standalone_proxy",
    "update_cookies",
    "update_front_proxy_config",
]
