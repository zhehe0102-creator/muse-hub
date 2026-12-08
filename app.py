"""muse2api — 把 Muse(muse.ai) 网页免费账号的对话/生图/生视频额度反代成 API。

OpenAI 兼容:
  POST /v1/chat/completions          （文本 / 代码对话，支持 stream，可接 Codex）
  POST /v1/images/generations
  POST /v1/videos  +  GET /v1/videos/{task_id}
  GET  /v1/models
  GET  /v1/media/{name}

管理（前端账号池管理页面在 GET /）:
  GET    /admin/status
  GET    /admin/accounts
  POST   /admin/accounts            （单条 / 批量文本 / 批量数组）
  PATCH  /admin/accounts/{id}       （改标签、启用/禁用）
  DELETE /admin/accounts/{id}
  POST   /admin/accounts/{id}/test  （真实打开 muse.ai 验证会话是否有效）
  POST   /admin/accounts/{id}/relogin
  GET    /admin/tasks               （任务记录）
  DELETE /admin/tasks/{id}  |  POST /admin/tasks/clear
  GET    /admin/media  |  POST /admin/media/delete  |  DELETE /admin/media/{name}
  GET    /admin/extension           （浏览器扩展 zip，用来取 cookie）
  GET    /admin/cookie-helper       （命令行取 cookie 脚本，进阶）
"""
from __future__ import annotations

from typing import Any

import asyncio
import copy
from contextlib import contextmanager
import base64
import collections
import binascii
import io
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import random
import re
import shutil
import queue
import tempfile
import threading
import time
import urllib.parse
import uuid
import zipfile

from fastapi import Body, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from pydantic import ValidationError, model_validator, BaseModel, Field, SecretStr, field_validator
from starlette.background import BackgroundTask

from browser_profiles import BrowserProfileManager, GuiUnavailableError, has_gui_environment
from card_parser import extract_otp_codes, generate_totp, normalize_totp_secret, parse_account_cards
from config import CFG
from engine import (ESSENTIAL_COOKIES, MAX_REFERENCE_IMAGE_BYTES,
                    MAX_REFERENCE_IMAGES, MAX_REFERENCE_TOTAL_BYTES,
                    REFERENCE_MIME_EXT, MuseAuthError, MuseEngine, MuseGenerationError,
                    MuseModelRefusalError, RefImageSafetyError, _sniff_mime, reference_kind)
from engine import MuseProxyError, MuseServiceBusyError, MuseSessionUnavailable
from store import Store, account_expiry, min_expiry
from generation_timing import QueuePolicy, QueueSettings, TaskTiming
from muse_protocol import (
    NATIVE_PROTOCOL_AVAILABLE,
    MuseNativeFallback,
    MuseProtocolAuthError,
    chat_stream_native,
    extract_meta_cookies_from_text,
    fetch_meta_email_http,
    fetch_muse_quota_http,
)
from proxy import expand_proxy_template, normalize_server, request_proxy_context, split_proxy_url
from thumbnails import (VIDEO_FORMATS, ThumbnailUnavailable, clear_thumbnail,
                        source_version, video_thumbnail)
from vault_crypto import decrypt_vault, encrypt_vault
from media_continuity import (
    concat_video_clips,
    extract_video_frame,
    extract_video_keyframes,
    load_local_media_as_data_url,
    probe_video_duration,
    resolve_safe_media_path,
    safe_media_filename,
    strip_media_metadata_bytes,
)
from thread_store import ThreadStore, build_natural_chat_prompt
from canvas_store import CanvasStore
from llm_providers import (
    BUILTIN_MUSE_PROVIDER_ID,
    LLMProviderStore,
    call_external_llm,
    fetch_provider_models,
    stream_external_llm,
    test_provider_connection,
)
from prompt_studio_store import PromptStudioStore, normalize_studio_params
from prompt_director import (
    DIRECTOR_MODES,
    build_compaction_messages,
    build_director_system_prompt,
    build_muse_conflict_resolver_messages,
    build_optimize_messages,
    extract_prompt_cards,
    parse_optimize_response,
)

import sys
log = logging.getLogger("muse2api")

# Muse media-backend outages ("视频服务过载（503）") are retried; see _run_generation_locked.
BUSY_RETRIES = max(0, int(os.environ.get("MUSE2API_BUSY_RETRIES", "3")))
BUSY_RETRY_DELAY = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_DELAY", "20")))
BUSY_RETRY_MIN_REMAINING = max(0.0, float(os.environ.get("MUSE2API_BUSY_RETRY_MIN_REMAINING", "180")))
# While muse.ai is overloaded a failed video turn costs 6-7 minutes before it says so.
# For a while after any overload reply, video tasks run on two accounts at once and the
# first finished video wins; the other attempt is cancelled.
VIDEO_HEDGE = os.environ.get("MUSE2API_VIDEO_HEDGE", "1") != "0"
VIDEO_HEDGE_WINDOW = max(0.0, float(os.environ.get("MUSE2API_VIDEO_HEDGE_WINDOW", "1200")))
VIDEO_HEDGE_LEASE_TIMEOUT = max(0.1, float(os.environ.get("MUSE2API_VIDEO_HEDGE_LEASE_TIMEOUT", "5")))
_OVERLOAD_LOCK = threading.Lock()
_last_overload = 0.0


def _note_overload():
    global _last_overload
    with _OVERLOAD_LOCK:
        _last_overload = time.monotonic()


def _overload_recent() -> bool:
    with _OVERLOAD_LOCK:
        return _last_overload > 0 and time.monotonic() - _last_overload <= VIDEO_HEDGE_WINDOW


def _seed_overload_from_tasks(tasks, now: float | None = None):
    """After a restart, remember an outage that recent tasks already ran into."""
    global _last_overload
    now = time.time() if now is None else now
    newest = 0.0
    for task in tasks:
        text = f"{task.get('error') or ''} {task.get('last_error') or ''}"
        if "媒体服务暂时不可用" not in text:
            continue
        try:
            newest = max(newest, float(task.get("updated_at") or 0))
        except (TypeError, ValueError):
            continue
    age = now - newest
    if newest and 0 <= age <= VIDEO_HEDGE_WINDOW:
        with _OVERLOAD_LOCK:
            _last_overload = max(_last_overload, time.monotonic() - age)
        return True
    return False


class MuseCancelledError(MuseGenerationError):
    """The parallel attempt was stopped because the other one already delivered."""
log.setLevel(logging.INFO)
if not log.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    log.addHandler(_h)

CFG.ensure_dirs()
_APP_VER = "2.4.0"
try:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "version.json"), encoding="utf-8") as _vf:
        _APP_VER = str((json.load(_vf) or {}).get("version") or _APP_VER)
except Exception:  # noqa: BLE001
    pass
app = FastAPI(title="Muse Hub", version=_APP_VER)

# Cookie 助手脚本从 muse.ai 页面发起导入请求，需要放行该来源；
# 浏览器扩展从 chrome-extension:// 发起，也一并放行。
#
# 这里直接放行所有来源：本服务用 Bearer Key 鉴权、不依赖 Cookie，
# 放行来源不会带来越权风险；反之如果把来源限死，浏览器端的智能体
# （Open WebUI / LobeChat / 各种 Web 客户端）会被 CORS 拦住用不了。
_origins = [o.strip() for o in (CFG.cors_origins or "").split(",") if o.strip()]
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402

app.add_middleware(CORSMiddleware,
                   allow_origins=_origins if _origins else ["*"],
                   allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   allow_headers=["*"],
                   expose_headers=["X-Muse2api-Usage", "Content-Disposition", "X-Request-Id", "ETag"],
                   max_age=600)

# 开启 GZip 响应压缩（仅压缩 >= 1KB 的非流式文本/JSON，排除 SSE 事件流以保证零缓冲首字延迟）
try:
    import inspect as _inspect
    from starlette.middleware.gzip import GZipMiddleware as _GZipMiddleware
    _gzip_params = _inspect.signature(_GZipMiddleware.__init__).parameters
    if "exclude_content_types" in _gzip_params:
        app.add_middleware(
            _GZipMiddleware,
            minimum_size=1024,
            compresslevel=6,
            exclude_content_types=("text/event-stream",),
        )
    else:
        class _SSEAwareGZipMiddleware:
            def __init__(self, asgi_app, minimum_size: int = 1024, compresslevel: int = 6):
                self._app = asgi_app
                self._gzip = _GZipMiddleware(asgi_app, minimum_size=minimum_size, compresslevel=compresslevel)

            async def __call__(self, scope, receive, send):
                if scope.get("type") == "http":
                    path = scope.get("path") or ""
                    if path.startswith(("/v1/chat/completions", "/v1/responses", "/admin/prompt-studio/")):
                        await self._app(scope, receive, send)
                        return
                await self._gzip(scope, receive, send)

        app.add_middleware(_SSEAwareGZipMiddleware, minimum_size=1024, compresslevel=6)
except Exception:  # noqa: BLE001
    pass

def _resolve_effective_proxy(account: dict | None, raw_proxy: dict | None = None) -> dict | None:
    """展开账号代理中的 {account} 动态会话模板，并在启用时挂接全局前置中转代理链。"""
    acc = account or {}
    base = raw_proxy if raw_proxy is not None else acc.get("proxy")
    if not base or not base.get("server"):
        return None
    return expand_proxy_template(
        base,
        account_id=str(acc.get("id") or ""),
        email=str(acc.get("email") or ""),
        front_proxy=store.get_front_proxy(),
    )


store = Store(CFG)
threads = ThreadStore(os.path.join(CFG.data_dir, "threads.json"))
canvases = CanvasStore(os.path.join(CFG.data_dir, "canvases.json"))
llm_providers = LLMProviderStore(os.path.join(CFG.data_dir, "llm_providers.json"))
prompt_studio = PromptStudioStore(os.path.join(CFG.data_dir, "prompt_studio.json"))
engine = MuseEngine(CFG)
engine.proxy_resolver = lambda aid: _resolve_effective_proxy(store.get_account(aid))
engine.fingerprint_resolver = lambda aid: store.ensure_account_fingerprint(aid)
profiles = BrowserProfileManager(CFG, store)
profiles.on_account_changed = lambda: _schedule_auto_sync()


# ------------------------- API 调用统计与最近调用流水 -------------------------
_API_TELEMETRY_LOCK = threading.Lock()
_API_TELEMETRY = {
    "total": 0,
    "ok": 0,
    "error": 0,
    "total_elapsed_ms": 0.0,
    "recent": collections.deque(maxlen=40),
}


def _account_label_for(aid: str | None) -> str:
    if not aid:
        return "—"
    acc = store.get_account(aid)
    if not acc:
        return aid
    return (acc.get("email") or acc.get("label") or aid).strip()


def _record_api_call(endpoint: str, model: str, ok: bool, elapsed_sec: float,
                     account_id: str | None = None, prompt_preview: str = "",
                     error: str = ""):
    ms = max(0.0, round(elapsed_sec * 1000.0, 1))
    entry = {
        "ts": int(time.time()),
        "endpoint": endpoint,
        "model": model or "",
        "ok": bool(ok),
        "elapsed_ms": ms,
        "account_id": account_id or "",
        "account_label": _account_label_for(account_id),
        "prompt": (prompt_preview or "").strip().replace("\n", " ")[:100],
        "error": (error or "").strip()[:160],
    }
    with _API_TELEMETRY_LOCK:
        _API_TELEMETRY["total"] += 1
        if ok:
            _API_TELEMETRY["ok"] += 1
        else:
            _API_TELEMETRY["error"] += 1
        _API_TELEMETRY["total_elapsed_ms"] += ms
        _API_TELEMETRY["recent"].appendleft(entry)


def _api_telemetry_snapshot() -> dict:
    with _API_TELEMETRY_LOCK:
        total = _API_TELEMETRY["total"]
        ok = _API_TELEMETRY["ok"]
        err = _API_TELEMETRY["error"]
        avg_ms = round(_API_TELEMETRY["total_elapsed_ms"] / total, 1) if total else 0.0
        recent = list(_API_TELEMETRY["recent"])
    return {
        "total": total,
        "ok": ok,
        "error": err,
        "success_rate": round((ok / total) * 100.0, 1) if total else 100.0,
        "avg_ms": avg_ms,
        "recent": recent,
    }


_LAST_API_DISPATCH: dict[str, float] = {}
_LAST_API_DISPATCH_LOCK = threading.Lock()


def _browser_mutex_excluded_ids() -> set[str]:
    """当开启窗口互斥保护时，正在打开独立 Chrome 窗口或桌面多号工作台的账号不参与自动 API 调度。"""
    if not store.get_antiban_config().get("browser_mutex", True):
        return set()
    excluded: set[str] = set()
    try:
        excluded |= set(profiles.list_open_browsers().keys())
    except Exception:  # noqa: BLE001
        pass
    try:
        from desktop_workspace import active_webview_account_ids
        excluded |= active_webview_account_ids()
    except Exception:  # noqa: BLE001
        pass
    return excluded


def _apply_human_pace(aid: str | None):
    """对同一账号连续 API 请求施加随机拟人冷却间隔，避免机器式高频连发。"""
    if not aid:
        return
    ab = store.get_antiban_config()
    dmin = max(0.0, float(ab.get("human_delay_min") or 0.0))
    dmax = max(dmin, float(ab.get("human_delay_max") or dmin))
    if dmax <= 0:
        return
    wait_sec = 0.0
    now = time.monotonic()
    with _LAST_API_DISPATCH_LOCK:
        prev = _LAST_API_DISPATCH.get(aid, 0.0)
        target_gap = random.uniform(dmin, dmax)
        if prev and (now - prev) < target_gap:
            wait_sec = target_gap - (now - prev)
        _LAST_API_DISPATCH[aid] = now + wait_sec
    if wait_sec > 0:
        time.sleep(min(wait_sec, 60.0))


class ConcurrencyLock:
    """多账号并发调度锁。
    由 CFG.max_concurrency 限制最大并发槽位；
    同时提供与标准 Lock 兼容的 acquire / release / locked 接口，
    确保向下兼容历史单锁断言与管理端操作。"""
    def __init__(self, limit: int = 2):
        self.limit = max(1, limit)
        self._sem = threading.Semaphore(self.limit)
        self._count_lock = threading.Lock()
        self._active_count = 0

    def acquire(self, blocking: bool = True, timeout: float | None = -1) -> bool:
        if timeout is None:
            timeout = -1
        if timeout < 0:
            ok = self._sem.acquire(blocking=blocking)
        else:
            ok = self._sem.acquire(blocking=blocking, timeout=timeout)
        if ok:
            with self._count_lock:
                self._active_count += 1
        return ok

    def release(self):
        with self._count_lock:
            if self._active_count > 0:
                self._active_count -= 1
        self._sem.release()

    def locked(self) -> bool:
        with self._count_lock:
            return self._active_count > 0

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()


class AccountPoolManager:
    """账号并发冲突管理器：确保同一账号不会同时被两个并发任务操作，多账号则并行执行。"""
    def __init__(self, store_instance):
        self.store = store_instance
        self.busy_accounts: set[str] = set()
        self.cond = threading.Condition()

    def busy_snapshot(self) -> set[str]:
        with self.cond:
            return set(self.busy_accounts)

    def acquire(self, account_id: str | None = None, preferred_id: str | None = None,
                rotate: bool = True, force_rotate: bool = False,
                timeout: float | None = 60.0, record_use: bool = True,
                enforce_api_policy: bool = False) -> dict:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self.cond:
            while True:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise MuseGenerationError("等待空闲账号超时，当前所有账号均处于繁忙中")

                if account_id:
                    acc = self.store.get_account(account_id)
                    if not acc or not acc.get("enabled", True):
                        raise MuseAuthError(f"指定账号 {account_id} 不存在或已禁用")
                    if enforce_api_policy:
                        now_ts = int(time.time())
                        if not acc.get("cookies"):
                            raise MuseAuthError(f"指定账号 {account_id} 尚未登录（无有效 Cookie）")
                        if account_id in _browser_mutex_excluded_ids():
                            raise MuseGenerationError(f"指定账号 {account_id} 正在独立浏览器窗口中使用，已触发窗口互斥保护")
                        if acc.get("allow_api", True) is False:
                            raise MuseAuthError(f"指定账号 {account_id} 已设为仅手工自用，禁止 API 调度")
                        if int(acc.get("cooldown_until") or 0) > now_ts:
                            raise MuseGenerationError(f"指定账号 {account_id} 正处于风控冷却期")
                        ab = self.store.get_antiban_config()
                        max_hr = int(ab.get("max_calls_per_hour") or 0)
                        if max_hr > 0 and self.store.hourly_call_count(account_id) >= max_hr:
                            raise MuseGenerationError(f"指定账号 {account_id} 已达单小时调用上限")
                    if account_id not in self.busy_accounts:
                        self.busy_accounts.add(account_id)
                        if record_use:
                            try:
                                self.store.record_account_use(account_id)
                            except Exception:  # noqa: BLE001
                                pass
                        return acc
                else:
                    excluded = set(self.busy_accounts) | _browser_mutex_excluded_ids()
                    active_fn = getattr(self.store, "active_account_id", None)
                    locked_id = active_fn() if callable(active_fn) else None
                    if preferred_id and not force_rotate and preferred_id not in excluded:
                        pref = preferred_id
                        effective_rotate = False
                    elif not preferred_id and not force_rotate and locked_id and locked_id not in excluded:
                        pref = locked_id
                        effective_rotate = False
                    else:
                        pref = preferred_id if preferred_id not in excluded else None
                        effective_rotate = rotate
                    acc = self.store.pick_account(
                        preferred_id=pref,
                        rotate=effective_rotate,
                        force_rotate=force_rotate,
                        exclude_ids=excluded,
                        record_use=record_use,
                        for_api=True,
                    )
                    if acc:
                        self.busy_accounts.add(acc["id"])
                        return acc

                now_ts = int(time.time())
                live = [
                    a for a in self.store.accounts
                    if a.get("enabled", True) and a.get("cookies")
                    and a.get("allow_api", True) is not False
                    and int(a.get("cooldown_until") or 0) <= now_ts
                ]
                if not live:
                    raise MuseAuthError("没有可用于 API 的账号（可能均设为「仅手工自用」、正处于风控冷却或尚未登录）")

                self.cond.wait(timeout=0.5 if remaining is None else min(remaining, 0.5))

    def release(self, account_id: str | None):
        if not account_id:
            return
        with self.cond:
            self.busy_accounts.discard(account_id)
            self.cond.notify_all()


GEN_LOCK = ConcurrencyLock(limit=CFG.max_concurrency)
ACCOUNT_POOL = AccountPoolManager(store)
IMAGE_TASK_LOCK = threading.Lock()
QUEUE_POLICY = QueuePolicy(os.path.join(CFG.data_dir, "generation-queue.json"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _bind_account_proxy(account: dict):
    """Pin the selected account's resolved route (template + optional front chain) for the whole operation."""
    if hasattr(engine, "_ensure_local"):
        engine._ensure_local().proxy_snapshot = copy.deepcopy(_resolve_effective_proxy(account)) or None


def _clear_account_proxy():
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            del local.proxy_snapshot


def _account_proxy(account: dict):
    if hasattr(engine, "_ensure_local"):
        local = engine._ensure_local()
        if hasattr(local, "proxy_snapshot"):
            return local.proxy_snapshot
    return _resolve_effective_proxy(account)


@contextmanager
def _account_operation(aid: str):
    """Maintenance and settings share the same account lease as generation."""
    with ACCOUNT_POOL.cond:
        account = store.get_account(aid)
        if not account:
            raise HTTPException(404, "账号不存在")
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "账号正在执行任务或检测，请稍后再试")
        ACCOUNT_POOL.busy_accounts.add(aid)
        account = copy.deepcopy(account)
    try:
        _bind_account_proxy(account)
        yield account
    finally:
        try:
            engine.close_current_page()
        finally:
            _clear_account_proxy()
            ACCOUNT_POOL.release(aid)


# ------------------------- OpenAI 风格的错误响应 -------------------------
# 各类智能体基本都按 OpenAI 的 {"error": {"message": ...}} 取错误信息；
# FastAPI 默认返回的是 {"detail": ...}，客户端会读不到原因、只显示"未知错误"。
# 所以 /v1/* 统一转成 OpenAI 格式，管理接口保持原样（前端依赖 detail）。
def _err_type(status: int) -> str:
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status >= 500:
        return "server_error"
    return "invalid_request_error"


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if request.url.path.startswith("/v1/"):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"message": str(exc.detail),
                               "type": _err_type(exc.status_code),
                               "param": None, "code": exc.status_code}},
            headers=getattr(exc, "headers", None))
    return JSONResponse(status_code=exc.status_code,
                        content={"detail": exc.detail},
                        headers=getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exc(request: Request, exc: RequestValidationError):
    # Never echo user-supplied proxy credentials in validation errors.
    errors = [{k: v for k, v in error.items() if k not in ("input", "ctx")}
              for error in exc.errors()]
    if request.url.path.startswith("/v1/"):
        return JSONResponse(status_code=422, content={"error": {
            "message": "请求参数校验失败：" + str(errors)[:400],
            "type": "invalid_request_error", "param": None, "code": 422}})
    return JSONResponse(status_code=422, content={"detail": errors})

MODELS = [
    {"id": "muse-spark", "object": "model", "owned_by": "muse",
     "description": "Muse Spark —— 文本 / 代码对话（网页免费额度，支持流式）"},
    {"id": "muse-image", "object": "model", "owned_by": "muse",
     "description": "Muse Image —— 文生图 / 图像编辑（网页免费额度）"},
    {"id": "muse-video", "object": "model", "owned_by": "muse",
     "description": "Muse Video —— 文生视频 / 图生视频（网页免费额度）"},
]

# 下游（Codex / Cline / 各种客户端）习惯按 OpenAI、Anthropic 的名字传模型，
# 这里统一映射到 muse 的真实能力上。
#
# 说明：muse.ai 网页是自动路由的 agent，对外**没有可枚举的模型清单**，
# 能稳定调用的就是三条真实能力 —— Muse Spark（语言/代码）、
# Muse Image（生图）、Muse Video（生视频）。别名只是让下游不用改配置。
MODEL_ALIASES = {
    # ---- 文本 / 代码 → muse-spark ----
    "muse-text": "muse-spark", "muse-chat": "muse-spark", "muse-llm": "muse-spark",
    "koda": "muse-spark",
    "gpt-3.5-turbo": "muse-spark", "gpt-4": "muse-spark", "gpt-4-turbo": "muse-spark",
    "gpt-4o": "muse-spark", "gpt-4o-mini": "muse-spark", "gpt-4.1": "muse-spark",
    "gpt-4.1-mini": "muse-spark", "gpt-5": "muse-spark", "gpt-5-codex": "muse-spark",
    "o1": "muse-spark", "o1-mini": "muse-spark", "o3": "muse-spark",
    "o3-mini": "muse-spark", "o4-mini": "muse-spark",
    "codex": "muse-spark", "codex-mini-latest": "muse-spark",
    "claude-3-5-sonnet": "muse-spark", "claude-3-5-sonnet-latest": "muse-spark",
    "claude-3-7-sonnet": "muse-spark", "claude-sonnet-4": "muse-spark",
    "claude-opus-4": "muse-spark", "claude-3-opus": "muse-spark",
    "claude-3-haiku": "muse-spark",
    "deepseek-chat": "muse-spark", "deepseek-coder": "muse-spark",
    "deepseek-reasoner": "muse-spark", "qwen-coder": "muse-spark",
    "gemini-2.5-pro": "muse-spark", "gemini-2.5-flash": "muse-spark",
    # ---- 生图 → muse-image ----
    "muse-img": "muse-image", "dall-e": "muse-image", "dall-e-3": "muse-image",
    "gpt-image-1": "muse-image", "flux": "muse-image", "midjourney": "muse-image",
    # ---- 生视频 → muse-video ----
    "muse-vid": "muse-video", "muse-videos": "muse-video",
    "sora": "muse-video", "sora-2": "muse-video", "veo": "muse-video",
    "veo-3": "muse-video", "kling": "muse-video", "runway": "muse-video",
}


def resolve_model(name: str | None, default: str = "muse-image") -> str:
    n = (name or "").strip().lower()
    return MODEL_ALIASES.get(n, n or default)


# ------------------------- 鉴权与公网防爆破限流 -------------------------
_AUTH_FAIL_LOCK = threading.Lock()
_AUTH_FAILS: dict[str, list[float]] = {}
_AUTH_BLOCKED_UNTIL: dict[str, float] = {}
_AUTH_FAIL_LIMIT = 8
_AUTH_FAIL_WINDOW = 900.0
_AUTH_BLOCK_SECONDS = 900.0


def _is_trusted_proxy_peer(peer_ip: str) -> bool:
    if _is_loopback_ip(peer_ip):
        return True
    raw = (os.environ.get("MUSE2API_TRUSTED_PROXIES") or "").strip()
    if not raw or not peer_ip:
        return False
    try:
        ip_obj = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    for token in raw.split(","):
        t = token.strip()
        if not t:
            continue
        try:
            if "/" in t:
                if ip_obj in ipaddress.ip_network(t, strict=False):
                    return True
            elif ip_obj == ipaddress.ip_address(t):
                return True
        except ValueError:
            continue
    return False


def _client_ip(request: Request | None) -> str:
    if request is None:
        return "local"
    peer_ip = (request.client.host if request.client else "") or "local"
    # 仅当直连对端属于本机反代或 MUSE2API_TRUSTED_PROXIES 白名单时，才采信转发头；
    # 取 X-Forwarded-For 最右侧非受信任跳以防伪造最左侧头，且凡携带转发头一律不给回环白名单免检。
    if _is_trusted_proxy_peer(peer_ip):
        xff_raw = (request.headers.get("x-forwarded-for") or "").strip()
        xri = (request.headers.get("x-real-ip") or "").strip()
        resolved = ""
        if xff_raw:
            hops = [h.strip() for h in xff_raw.split(",") if h.strip()]
            for hop in reversed(hops):
                if not _is_trusted_proxy_peer(hop):
                    resolved = hop
                    break
            if not resolved and hops:
                resolved = hops[0]
        elif xri:
            resolved = xri
        if resolved:
            if _is_loopback_ip(resolved):
                return f"forwarded:{resolved}"
            return resolved
    return peer_ip


def _is_loopback_ip(ip: str) -> bool:
    return ip in ("127.0.0.1", "::1", "localhost", "testclient", "local")


def _check_auth_rate_limit(ip: str):
    if _is_loopback_ip(ip):
        return
    now = time.monotonic()
    with _AUTH_FAIL_LOCK:
        until = _AUTH_BLOCKED_UNTIL.get(ip, 0.0)
        if until > now:
            mins = max(1, int((until - now + 59) // 60))
            raise HTTPException(429, f"认证失败次数过多，该 IP 已触发安全保护，请约 {mins} 分钟后再试")


def _prune_auth_maps_locked(now: float):
    """清理过期的鉴权失败与封禁条目，并限制最大表容量防止公网扫描打爆内存。"""
    cutoff = now - _AUTH_FAIL_WINDOW
    for k in list(_AUTH_BLOCKED_UNTIL.keys()):
        if _AUTH_BLOCKED_UNTIL.get(k, 0.0) <= now:
            _AUTH_BLOCKED_UNTIL.pop(k, None)
    for k in list(_AUTH_FAILS.keys()):
        fresh = [t for t in (_AUTH_FAILS.get(k) or []) if t >= cutoff]
        if fresh:
            _AUTH_FAILS[k] = fresh
        else:
            _AUTH_FAILS.pop(k, None)
    if len(_AUTH_FAILS) > 4096:
        for k in list(_AUTH_FAILS.keys())[:len(_AUTH_FAILS) - 2048]:
            _AUTH_FAILS.pop(k, None)
    if len(_AUTH_BLOCKED_UNTIL) > 4096:
        for k in list(_AUTH_BLOCKED_UNTIL.keys())[:len(_AUTH_BLOCKED_UNTIL) - 2048]:
            _AUTH_BLOCKED_UNTIL.pop(k, None)


def _record_auth_failure(ip: str):
    if _is_loopback_ip(ip):
        return
    now = time.monotonic()
    cutoff = now - _AUTH_FAIL_WINDOW
    with _AUTH_FAIL_LOCK:
        if len(_AUTH_FAILS) > 1024 or len(_AUTH_BLOCKED_UNTIL) > 1024:
            _prune_auth_maps_locked(now)
        hist = [t for t in (_AUTH_FAILS.get(ip) or []) if t >= cutoff]
        hist.append(now)
        _AUTH_FAILS[ip] = hist
        if len(hist) >= _AUTH_FAIL_LIMIT:
            _AUTH_BLOCKED_UNTIL[ip] = now + _AUTH_BLOCK_SECONDS
            _AUTH_FAILS.pop(ip, None)
            log.warning("【安全防爆破】来源 IP %s 连续鉴权失败 %d 次，已封锁 %d 秒", ip, _AUTH_FAIL_LIMIT, int(_AUTH_BLOCK_SECONDS))


def _clear_auth_failure(ip: str):
    if _is_loopback_ip(ip):
        return
    with _AUTH_FAIL_LOCK:
        _AUTH_FAILS.pop(ip, None)
        _AUTH_BLOCKED_UNTIL.pop(ip, None)


def auth(request: Request, authorization: str | None = Header(default=None)):
    """管理后台最高权限鉴权：仅允许主管理密钥（恒定时间比对 + 防爆破限流，拒绝纯 API 子 Key 访问 /admin/*）。"""
    ip = _client_ip(request)
    if not CFG.api_key:
        if _is_loopback_ip(ip):
            return True
        raise HTTPException(503, "服务未配置 MUSE2API_KEY，已拒绝非本机访问")
    _check_auth_rate_limit(ip)
    if not authorization or not authorization.lower().startswith("bearer "):
        _record_auth_failure(ip)
        raise HTTPException(401, "缺少 Authorization: Bearer <key>")
    parts = authorization.split(None, 1)
    token = parts[1].strip() if len(parts) > 1 else ""
    if not token or not hmac.compare_digest(token.encode("utf-8"), CFG.api_key.encode("utf-8")):
        _record_auth_failure(ip)
        raise HTTPException(401, "管理员密钥无效（纯 API 子 Key 仅允许调用 /v1/* 接口）")
    _clear_auth_failure(ip)
    return True


def api_auth(request: Request, authorization: str | None = Header(default=None)):
    """OpenAI 兼容接口 (/v1/*) 鉴权：同时放行主管理密钥与已签发的专用 API 子 Key（恒定时间比对 + 防爆破限流）。"""
    ip = _client_ip(request)
    if not CFG.api_key:
        if _is_loopback_ip(ip):
            request.state.is_subkey = False
            return True
        raise HTTPException(503, "服务未配置 MUSE2API_KEY，已拒绝非本机访问")
    _check_auth_rate_limit(ip)
    if not authorization or not authorization.lower().startswith("bearer "):
        _record_auth_failure(ip)
        raise HTTPException(401, "缺少 Authorization: Bearer <key>")
    parts = authorization.split(None, 1)
    token = parts[1].strip() if len(parts) > 1 else ""
    if not token:
        _record_auth_failure(ip)
        raise HTTPException(401, "API key 无效")
    if hmac.compare_digest(token.encode("utf-8"), CFG.api_key.encode("utf-8")):
        _clear_auth_failure(ip)
        request.state.is_subkey = False
        return True
    if store.verify_subkey(token):
        _clear_auth_failure(ip)
        request.state.is_subkey = True
        return True
    _record_auth_failure(ip)
    raise HTTPException(401, "API key 无效或已被吊销")


# ------------------------- 手机告警推送（Bark / Telegram / Webhook） -------------------------
_ALERT_DEDUP_LOCK = threading.Lock()
_ALERT_LAST_SENT: dict[str, float] = {}


def _assert_public_http_url(raw_url: str, *, label: str = "目标地址") -> str:
    """校验 HTTP/HTTPS 外联地址并阻断本机/私网/云元数据 IP，防止回显或盲打 SSRF。"""
    import socket as _sock
    url = str(raw_url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"{label}必须是有效的 http:// 或 https:// 地址")
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "ip6-localhost") or host.endswith((".local", ".internal", ".localhost")):
        raise ValueError(f"{label}不允许访问本机或内网主机")
    try:
        infos = _sock.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=_sock.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"{label}域名解析失败: {exc}") from None
    if not infos:
        raise ValueError(f"{label}无法解析有效公网地址")
    for _, _, _, _, sockaddr in infos:
        ip_str = sockaddr[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified):
            raise ValueError(f"{label}解析到非公网地址 ({ip_str})，已出于安全拦截")
    return url


def _safe_public_request(method: str, url: str, *, label: str = "外联地址", max_redirects: int = 3, **kwargs):
    """逐跳校验重定向目标均为公网 IP 的安全 HTTP 请求。"""
    import requests
    cur_url = _assert_public_http_url(url, label=label)
    req_kwargs = dict(kwargs)
    req_kwargs["allow_redirects"] = False
    for _ in range(max_redirects + 1):
        resp = requests.request(method, cur_url, **req_kwargs)
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            next_url = urllib.parse.urljoin(cur_url, resp.headers["Location"])
            cur_url = _assert_public_http_url(next_url, label=label)
            if resp.status_code == 303:
                method = "GET"
                req_kwargs.pop("json", None)
                req_kwargs.pop("data", None)
            continue
        return resp
    raise ValueError(f"{label}重定向次数过多")


def _send_alert_sync(title: str, body: str, force: bool = False) -> dict:
    """按配置向 Bark / Telegram / Webhook 发送通知，返回各通道投递结果（内置 SSRF 与 Token 校验）。"""
    import requests
    from urllib.parse import quote

    cfg = store.get_alerts_config()
    if not force and not cfg.get("enabled"):
        return {"sent": False, "reason": "告警总开关未开启"}

    results: dict[str, str] = {}
    bark = (cfg.get("bark_url") or "").strip().rstrip("/")
    tg_token = (cfg.get("telegram_bot_token") or "").strip()
    tg_chat = (cfg.get("telegram_chat_id") or "").strip()
    webhook = (cfg.get("webhook_url") or "").strip()

    if bark and bark.startswith(("http://", "https://")):
        try:
            r = _safe_public_request(
                "POST", bark, label="Bark 推送地址",
                json={"title": title[:80], "body": body[:600], "group": "MuseHub"},
                timeout=8,
            )
            if r.status_code >= 400:
                r = _safe_public_request(
                    "GET", f"{bark}/{quote(title[:60])}/{quote(body[:300])}",
                    label="Bark 推送地址", timeout=8,
                )
            results["bark"] = "ok" if r.status_code < 400 else f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            results["bark"] = f"失败: {str(exc)[:80]}"

    if tg_token and tg_chat:
        if not re.match(r"^\d+:[A-Za-z0-9_-]{20,}$", tg_token):
            results["telegram"] = "失败: Bot Token 格式无效"
        else:
            try:
                r = requests.post(
                    f"https://api.telegram.org/bot{tg_token}/sendMessage",
                    json={"chat_id": tg_chat, "text": f"【{title}】\n{body}"[:3500]},
                    timeout=10, allow_redirects=False,
                )
                results["telegram"] = "ok" if r.status_code < 400 else f"HTTP {r.status_code}"
            except Exception as exc:  # noqa: BLE001
                results["telegram"] = f"失败: {str(exc)[:80]}"

    if webhook and webhook.startswith(("http://", "https://")):
        try:
            payload = {
                "msg_type": "text",
                "msgtype": "text",
                "title": title,
                "text": {"content": f"【{title}】\n{body}"},
                "content": {"text": f"【{title}】\n{body}"},
                "body": body,
                "source": "muse-hub",
            }
            r = _safe_public_request("POST", webhook, label="Webhook 地址", json=payload, timeout=10)
            results["webhook"] = "ok" if r.status_code < 400 else f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            results["webhook"] = f"失败: {str(exc)[:80]}"

    if not results:
        return {"sent": False, "reason": "未填写任何推送通道（Bark / Telegram / Webhook）", "channels": {}}
    return {"sent": any(v == "ok" for v in results.values()), "channels": results}


def _send_alert(title: str, body: str, dedup_key: str = "", cooldown_sec: float = 1800.0):
    """非阻塞推送告警，内置同类去重窗口防止刷屏。"""
    if dedup_key:
        now = time.monotonic()
        with _ALERT_DEDUP_LOCK:
            last = _ALERT_LAST_SENT.get(dedup_key, 0.0)
            if last and (now - last) < cooldown_sec:
                return
            _ALERT_LAST_SENT[dedup_key] = now
    threading.Thread(target=_send_alert_sync, args=(title, body, False), daemon=True).start()


def _check_low_pool_alert():
    try:
        cfg = store.get_alerts_config()
        if not cfg.get("enabled"):
            return
        min_h = int(cfg.get("min_healthy_accounts") or 0)
        if min_h <= 0:
            return
        st = store.stats()
        healthy = int(st.get("healthy") or 0)
        if healthy < min_h:
            _send_alert(
                "Muse Hub 可用账号不足告警",
                f"当前健康可用账号仅剩 {healthy} 个（低于阈值 {min_h} 个），总计 {st.get('total', 0)} 个、待登录 {st.get('pending', 0)} 个、异常 {st.get('error', 0)} 个。请及时自动登录补号。",
                dedup_key="low_healthy_pool",
                cooldown_sec=3600.0,
            )
    except Exception:  # noqa: BLE001
        pass


# ------------------------- 会话亲和（Sticky Session 粘滞路由） -------------------------
_STICKY_LOCK = threading.Lock()
_STICKY_SESSIONS: dict[str, tuple[str, float]] = {}


def _get_sticky_account(session_key: str) -> str | None:
    if not session_key:
        return None
    ttl = int(store.get_antiban_config().get("sticky_session_ttl") or 0)
    if ttl <= 0:
        return None
    now = time.monotonic()
    with _STICKY_LOCK:
        item = _STICKY_SESSIONS.get(session_key)
        if not item:
            return None
        aid, ts = item
        if now - ts > ttl:
            _STICKY_SESSIONS.pop(session_key, None)
            return None
        return aid


def _set_sticky_account(session_key: str, aid: str | None):
    if not session_key or not aid:
        return
    ttl = int(store.get_antiban_config().get("sticky_session_ttl") or 0)
    if ttl <= 0:
        return
    now = time.monotonic()
    with _STICKY_LOCK:
        _STICKY_SESSIONS[session_key] = (aid, now)
        if len(_STICKY_SESSIONS) > 256:
            expired = [k for k, (_, ts) in _STICKY_SESSIONS.items() if now - ts > ttl]
            for k in expired:
                _STICKY_SESSIONS.pop(k, None)


def _derive_chat_session_key(request: Request | None, req: "ChatRequest") -> str:
    if request is not None:
        hdr = (request.headers.get("x-session-id") or request.headers.get("x-conversation-id") or "").strip()
        if hdr:
            return "hdr:" + hdr[:64]
    user_field = getattr(req, "user", None)
    if isinstance(user_field, str) and user_field.strip():
        return "usr:" + user_field.strip()[:64]
    # 使用鉴权前缀 + 首条 system/user 消息指纹区分不同并发会话
    auth_hdr = (request.headers.get("authorization") or "") if request is not None else ""
    first_seed = ""
    for m in (req.messages or [])[:2]:
        txt = _content_text(m.content).strip()
        if txt:
            first_seed += txt[:120] + "|"
    raw = f"{auth_hdr[-12:]}|{first_seed}"
    return "ctx:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if first_seed else ""


def _notify_macos(title: str, message: str):
    """非阻塞发送 macOS 原生桌面通知（受防封配置 macos_notifications 控制）。"""
    import subprocess
    import sys

    if sys.platform != "darwin":
        return
    try:
        if not store.get_antiban_config().get("macos_notifications", True):
            return
    except Exception:  # noqa: BLE001
        return
    safe_title = str(title or "Muse Hub").replace("\\", "\\\\").replace('"', '\\"')[:60]
    safe_msg = str(message or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")[:160]
    script = f'display notification "{safe_msg}" with title "{safe_title}"'

    def _run():
        try:
            subprocess.run(["osascript", "-e", script], capture_output=True, timeout=3, check=False)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_run, daemon=True).start()


# ------------------------- 请求模型 -------------------------

def _persist_session_cookies(acc_id: str, cookies: dict, cookies_exp: dict | None) -> None:
    """Merge cookies rotated by muse.ai into storage without confirming the session."""
    acc = store.get_account(acc_id)
    if not acc or not cookies:
        return
    merged = {**(acc.get("cookies") or {}), **{k: v for k, v in cookies.items() if v}}
    exps = {**(acc.get("cookies_exp") or {}),
            **{k: v for k, v in (cookies_exp or {}).items() if v}}
    if merged == (acc.get("cookies") or {}) and exps == (acc.get("cookies_exp") or {}):
        return
    # synced_at / last_keepalive mean "session confirmed"; rotation alone does not.
    store.update_account(acc_id, cookies=merged, cookies_exp=exps)


engine.cookie_sink = _persist_session_cookies


def _renew_and_persist(acc_id: str, wake_vm: bool = True, force: bool = False) -> dict | None:
    """调用 /api/session 续签账号 cookie 并写回 store，返回最新账号 dict。
    近期（10分钟内）已续签且状态正常的账号直接复用，避免每次请求阻塞 2~3 秒 HTTP 往返。"""
    acc = store.get_account(acc_id)
    if not acc or not acc.get("cookies"):
        return acc
    now = time.time()
    last_sync = max(
        int(acc.get("synced_at") or 0),
        int(acc.get("last_keepalive") or 0),
        int(engine._last_http_renew.get(acc_id, 0)),
    )
    if not force and acc.get("ok") is True and (now - last_sync) < 600:
        engine._last_http_renew[acc_id] = last_sync
        return acc
    try:
        res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=wake_vm,
                                        **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
        engine._last_http_renew[acc_id] = now
        if res.get("cookies"):
            res_ok = True if res.get("ok") else None
            store.update_account(acc_id, cookies=res["cookies"],
                                 cookies_exp=res.get("cookies_exp"),
                                 ok=True if res.get("ok") else acc.get("ok"),
                                 synced_at=int(now))
            store.touch_keepalive(
                acc_id,
                res_ok,
                f"会话正常 (VM: {res.get('vm_state') or 'RUNNING'})"
                if res_ok
                else f"会话未确认 (状态: {res.get('status') or 'unknown'})",
            )
    except MuseAuthError as exc:
        store.mark(acc_id, False, str(exc))
        raise
    except MuseProxyError:
        raise
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(acc_id, exc.cookies, exc.cookies_exp)
        # The page load right after must not renew again with the pre-rotation cookie.
        engine._last_http_renew[acc_id] = now
        log.warning("HTTP 预续签账号 %s 未分配工作区%s: %s", acc_id,
                    "（已保存轮换后的 cookie）" if exc.rotated else "", exc)
    except Exception as exc:
        log.warning("HTTP 预续签账号 %s 异常: %s", acc_id, exc)
    return store.get_account(acc_id)


def safe_chat_stream(cookies: dict, prompt: str, expires: dict | None,
                     timeout: int, account_id: str | None,
                     used_account_ref: list[str] | None = None,
                     reference_images: list[str] | None = None,
                     stop_event: threading.Event | None = None):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = stop_event if stop_event is not None else threading.Event()

    def _put_safe(item) -> bool:
        """向消费队列投递消息；若客户端已断连（stop_event 置位），立刻放弃并退出，绝不永久阻塞泄漏租约。"""
        while not stop_event.is_set():
            try:
                q.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _note_used(aid: str | None):
        if used_account_ref is not None and aid:
            if used_account_ref:
                used_account_ref[0] = aid
            else:
                used_account_ref.append(aid)

    def worker():
        cur_id = account_id
        _note_used(cur_id)
        cur_cookies = cookies
        cur_exp = expires
        last_exc = None
        leased_id = None
        slot_acquired = False
        try:
            slot_acquired = GEN_LOCK.acquire(timeout=timeout)
            if not slot_acquired:
                _put_safe(("error", MuseGenerationError("等待对话并发槽位超时")))
                return
            for attempt in range(2):
                if stop_event.is_set():
                    return
                if attempt > 0:
                    if leased_id:
                        ACCOUNT_POOL.release(leased_id)
                        leased_id = None
                    try:
                        alt = ACCOUNT_POOL.acquire(rotate=True, force_rotate=True, timeout=timeout)
                    except Exception:
                        break
                    if not alt or alt["id"] == cur_id:
                        if alt:
                            leased_id = alt["id"]
                        break
                    cur_id = alt["id"]
                    _note_used(cur_id)
                    leased_id = cur_id
                    cur_cookies = alt["cookies"]
                    cur_exp = alt.get("cookies_exp")
                    # 跨号重试前施加自然随机抖动，防止同出口短时间连发触发关联风控
                    time.sleep(random.uniform(1.8, 3.6))
                    _apply_human_pace(cur_id)
                    log.info("【对话自动切号】切换到备用账号 %s (%s) 重试...", alt.get("label"), cur_id)
                elif cur_id:
                    try:
                        ACCOUNT_POOL.acquire(account_id=cur_id, timeout=timeout, enforce_api_policy=True)
                        leased_id = cur_id
                        store.record_account_use(cur_id)
                    except Exception as acq_exc:
                        last_exc = acq_exc
                        log.warning("【对话首号获取失败】账号 %s 不可用，尝试自动切号重试: %s", cur_id, acq_exc)
                        continue

                yielded = False
                try:
                    if cur_id:
                        _bind_account_proxy(store.get_account(cur_id) or {})
                        refreshed = _renew_and_persist(cur_id, wake_vm=True, force=(attempt > 0))
                        if refreshed:
                            cur_cookies = refreshed["cookies"]
                            cur_exp = refreshed.get("cookies_exp")
                    if stop_event.is_set():
                        return

                    # 优先走 Muse 原生 Noise_XX + Protobuf 直连通道（0 浏览器启动，低延迟低内存）；
                    # 若本轮携带图片/视频附件，或遇 CVM / 握手异常 / 首字前断开，则无缝走 CDP 多模态通道。
                    used_native = False
                    ab_cfg = store.get_antiban_config()
                    if not reference_images and NATIVE_PROTOCOL_AVAILABLE and ab_cfg.get("native_protocol_chat", True):
                        eff_proxy = _account_proxy(store.get_account(cur_id) or {}) if cur_id else None
                        try:
                            for chunk in chat_stream_native(
                                cur_cookies, prompt, proxy=eff_proxy,
                                timeout=timeout, stop_event=stop_event,
                            ):
                                used_native = True
                                yielded = True
                                if not _put_safe(("data", chunk)):
                                    return
                                if stop_event.is_set():
                                    return
                            if used_native or stop_event.is_set():
                                if cur_id and used_native:
                                    store.mark(cur_id, True, "")
                                    _maybe_piggyback_quota(cur_id, http_only=True)
                                return
                        except MuseProtocolAuthError as exc:
                            raise MuseAuthError(str(exc)) from exc
                        except MuseNativeFallback as fb:
                            if yielded:
                                return
                            log.info("【原生协议降级】账号 %s 切回 CDP 浏览器通道: %s", cur_id, fb)

                    engine.start()
                    for chunk in engine.chat_stream(
                        cur_cookies, prompt, cur_exp, timeout,
                        account_id=cur_id, stop_event=stop_event,
                        reference_images=reference_images,
                    ):
                        yielded = True
                        if not _put_safe(("data", chunk)):
                            return
                        if stop_event.is_set():
                            return
                    if cur_id:
                        store.mark(cur_id, True, "")
                        _sync_cookies(cur_id)
                        _maybe_piggyback_quota(cur_id)
                    return
                except MuseAuthError as exc:
                    last_exc = exc
                    if cur_id:
                        store.mark(cur_id, False, str(exc))
                    engine.close_current_page()
                    if yielded:
                        break
                except Exception as exc:
                    last_exc = exc
                    try:
                        engine.reset_thread()
                    except Exception:
                        pass
                    try:
                        engine.close_current_page()
                        _clear_account_proxy()
                    except Exception:
                        pass
                    if yielded:
                        break
            if last_exc is not None:
                _put_safe(("error", last_exc))
        except Exception as exc:
            _put_safe(("error", exc))
        finally:
            if leased_id:
                try:
                    ACCOUNT_POOL.release(leased_id)
                except Exception as exc:
                    log.warning("释放账号槽位失败: %s", type(exc).__name__)
            try:
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话页面清理失败: %s", type(exc).__name__)
            try:
                _clear_account_proxy()
            except Exception as exc:
                log.warning("代理上下文清理失败: %s", type(exc).__name__)
            if slot_acquired:
                try:
                    GEN_LOCK.release()
                except Exception:
                    pass
            _put_safe(("done", None))

    threading.Thread(target=worker, daemon=True).start()

    try:
        while True:
            kind, val = q.get()
            if kind == "data":
                yield val
            elif kind == "error":
                raise val
            else:
                break
    finally:
        stop_event.set()



# ------------------------- 请求模型与提示词构造（已拆分为独立模块并重新导出） -------------------------
from schemas import (  # noqa: E402
    AccountPatch,
    AccountProxy,
    AccountRequest,
    CardEntryInput,
    CardImportRequest,
    CardPreviewRequest,
    ChatMessage,
    ChatRequest,
    ImageRequest,
    ProxyTestRequest,
    QuickLoginRequest,
    ResponsesRequest,
    VideoRequest,
)
from prompt_builders import (  # noqa: E402
    _KIND_LABELS,
    _KIND_TOKENS,
    _REFERENCE_TOKEN,
    _as_tool_calls,
    _content_text,
    _describe_kinds,
    _describe_params,
    _extra_media,
    _image_references,
    _image_value,
    _reference_kinds,
    _reference_legend,
    _reference_list,
    _video_references,
    build_chat_prompt,
    build_image_prompt,
    build_tools_prompt,
    build_video_prompt,
    parse_tool_calls,
)

def media_url(name: str) -> str:
    """媒体地址。

    配了 public_base 就返回**绝对 URL** —— OpenAI 兼容客户端（以及各类智能体
    平台）拿到 data[].url 后一般会直接渲染或下载，相对路径会被解析到客户端
    自己的域名上，导致 404。public_base 为空时退回相对路径。
    """
    base = _public_base()
    return f"{base}/v1/media/{name}" if base else f"/v1/media/{name}"


# ------------------------- cookie 解析 -------------------------
def parse_cookie_text(text: str) -> dict[str, str]:
    """把 `a=1; b=2` / JSON / Set-Cookie 行解析成 dict。"""
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        import json
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                return {str(k): str(v) for k, v in obj.items()}
        except Exception:  # noqa: BLE001
            pass
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        if k:
            out[k] = v.strip()
    return out


def parse_batch(text: str) -> list[tuple[str, dict]]:
    """批量导入：每行 `标签 | cookie串`，标签可省略。"""
    out: list[tuple[str, dict]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        label = ""
        body = line
        if "|" in line:
            head, tail = line.split("|", 1)
            if "=" not in head:          # `|` 出现在 cookie 里时不算分隔符
                label, body = head.strip(), tail.strip()
        cookies = parse_cookie_text(body)
        if cookies:
            out.append((label, cookies))
    return out


def _cookie_pairs_from_obj(obj) -> tuple[dict, dict]:
    if not isinstance(obj, dict):
        return {}, {}
    name = (obj.get("name") or obj.get("Name") or obj.get("key") or obj.get("Key")
            or obj.get("cookie_name") or "")
    value = obj.get("value")
    if value is None:
        value = obj.get("Value")
    if value is None:
        value = obj.get("val")
    if not name or value is None:
        return {}, {}
    name, value = str(name).strip(), str(value)
    exp = 0
    for key in ("expirationDate", "expires", "expiry", "Expires", "expire_at",
                "expires_at", "expireAt", "expiration_date"):
        raw = obj.get(key)
        if raw is None or raw == "":
            continue
        try:
            if isinstance(raw, str) and not raw.replace(".", "").isdigit():
                from datetime import datetime, timezone
                txt = raw.replace("Z", "+00:00")
                dt = datetime.fromisoformat(txt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                exp = int(dt.timestamp())
            else:
                exp = int(float(raw))
            if exp > 0:
                break
        except Exception:  # noqa: BLE001
            exp = 0
    return {name: value}, ({name: exp} if exp > 0 else {})


def parse_any_format(text: str) -> tuple[dict[str, str], dict[str, int]]:
    """把任意常见 cookie 导出格式转成 ({name: value}, {name: expires})。"""
    raw = (text or "").strip()
    if not raw:
        return {}, {}

    if raw[:1] in "[{":
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            data = None
        if data is not None:
            items = None
            if isinstance(data, list):
                items = data
            elif isinstance(data, dict):
                for key in ("cookies", "Cookies", "data", "items"):
                    if isinstance(data.get(key), list):
                        items = data[key]
                        break
                if items is None:
                    pairs = {str(k): str(v) for k, v in data.items()
                             if not isinstance(v, (dict, list))}
                    if pairs:
                        return pairs, {}
            if items is not None:
                cookies: dict[str, str] = {}
                exps: dict[str, int] = {}
                for it in items:
                    if isinstance(it, dict):
                        dom = str(it.get("domain") or "").lower().lstrip(".")
                        if dom and (dom == "meta.com" or dom.endswith(".meta.com")
                                    or dom == "facebook.com" or dom.endswith(".facebook.com")):
                            continue
                    c, e = _cookie_pairs_from_obj(it)
                    cookies.update(c)
                    exps.update(e)
                if cookies:
                    return cookies, exps

    if "\t" in raw:
        cookies, exps = {}, {}
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7:
                dom = parts[0].lower().lstrip(".")
                if dom and (dom == "meta.com" or dom.endswith(".meta.com")
                            or dom == "facebook.com" or dom.endswith(".facebook.com")):
                    continue
                name, value = parts[5].strip(), parts[6].strip()
                if name:
                    cookies[name] = value
                    try:
                        exp = int(float(parts[4]))
                        if exp > 0:
                            exps[name] = exp
                    except Exception:  # noqa: BLE001
                        pass
        if cookies:
            return cookies, exps

    if "curl " in raw or "cookie:" in raw.lower():
        m = re.search(r"(?:-H|--header)\s+['\"]Cookie:\s*([^'\"]+)", raw, re.I)
        if not m:
            m = re.search(r"(?:-b|--cookie)\s+['\"]([^'\"]+)", raw, re.I)
        if m:
            raw = m.group(1)

    cookies, exps = {}, {}
    for part in re.split(r"[;\n]+", raw):
        part = part.strip()
        if not part:
            continue
        part = re.sub(r"^set-cookie:\s*", "", part, flags=re.I)
        if part.lower().startswith("cookie:"):
            part = part.split(":", 1)[1].strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k or k.lower() in ("path", "domain", "expires", "max-age",
                                  "secure", "httponly", "samesite"):
            continue
        cookies[k] = v
    return cookies, exps


def _essential_missing(cookies: dict) -> list[str]:
    return [n for n in ESSENTIAL_COOKIES if not cookies.get(n)]


def _parse_backup_accounts(raw_text: str) -> list[dict] | None:
    """识别本系统导出的备份 JSON（{"accounts":[...]} 或 [{cookies:{...}}, ...]）。"""
    t = (raw_text or "").strip()
    if not t or t[:1] not in "[{":
        return None
    try:
        data = json.loads(t)
    except Exception:  # noqa: BLE001
        return None
    items = None
    if isinstance(data, dict) and isinstance(data.get("accounts"), list):
        items = data["accounts"]
    elif isinstance(data, list) and data and isinstance(data[0], dict) and (
        "cookies" in data[0] or "email" in data[0] or "verify_url" in data[0]
    ):
        items = data
    if not items:
        return None
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        has_cookies = isinstance(it.get("cookies"), dict) and bool(it["cookies"])
        has_cred = any(it.get(k) for k in ("email", "verify_url", "password", "totp_secret"))
        if has_cookies or has_cred:
            out.append(it)
    return out or None


def _discover_legacy_sources() -> list[dict]:
    extra = [p.strip() for p in os.environ.get("MUSE2API_LEGACY_SOURCES", "").split(os.pathsep) if p.strip()]
    candidates = [
        *extra,
        os.path.expanduser("~/muse-manager/muse2api/data/accounts.json"),
    ]
    found = []
    for p in candidates:
        if not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as f:
                raw = json.load(f)
            items = raw if isinstance(raw, list) else (raw.get("accounts") if isinstance(raw, dict) else [])
            if isinstance(items, list):
                valid = [x for x in items if isinstance(x, dict) and x.get("cookies")]
                found.append({"path": p, "count": len(valid),
                              "labels": [x.get("label") or x.get("id") for x in valid[:10]]})
        except Exception:  # noqa: BLE001
            pass
    return found


# ------------------------- 核心生成 -------------------------
def _sync_cookies(acc_id: str) -> dict:
    """生成完从浏览器读回 cookie 并写回账号池。

    实测结论：**核心 cookie 的 expires 不会被使用行为续期**（hatch_vml 固定
    约 2 天就到期），这里同步回来的主要是那些每次访问都会重新下发的非核心
    cookie（_fbp / wd / dpr 等）以及可能新增的条目，避免账号信息比实际更旧。

    注意：这个函数**绝不能把生成结果搞失败** —— 生成已经成功了，
    同步只是锦上添花，出任何问题都只记一条日志。
    """
    try:
        live = engine.read_cookies()
        if not live:
            return {"synced": 0}
        acc = store.get_account(acc_id)
        if not acc:
            return {"synced": 0}
        cur = dict(acc.get("cookies") or {})
        new_vals = {k: v["value"] for k, v in live.items() if v.get("value")}
        # 有效期要「合并」而不是「覆盖」：会话 cookie 读回的 expires 是 -1，
        # 若整体覆盖会把原有有效期记录清空（实测踩过这个坑）。
        exps = dict(acc.get("cookies_exp") or {})
        exps.update({k: v["expires"] for k, v in live.items()
                     if _pos(v.get("expires"))})
        changed = sum(1 for k, v in new_vals.items() if cur.get(k) != v)
        store.update_account(acc_id, cookies={**cur, **new_vals},
                             cookies_exp=exps, synced_at=int(time.time()))
        updated = store.get_account(acc_id) or {}
        return {"synced": len(new_vals), "changed": changed,
                "expires_at": updated.get("expires_at")}
    except Exception as exc:  # noqa: BLE001
        log.warning("cookie 同步失败（不影响本次生成）: %s", exc)
        return {"synced": 0, "error": str(exc)[:200]}


def _pos(v) -> bool:
    try:
        return int(v) > 0
    except (TypeError, ValueError):
        return False


def _generation_callback(callback, *args):
    if callback:
        try:
            callback(*args)
        except Exception as exc:
            log.warning("Task metadata callback failed: %s", type(exc).__name__)


def _idle_distinct_proxy_count() -> int:
    """统计空闲且代理出口互不相同的可用账号数（防止视频过载并行竞速在同代理 IP 撞车）。"""
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    browser_excluded = _browser_mutex_excluded_ids()
    keys: set[str] = set()
    for a in store.accounts:
        aid = a.get("id")
        if not a.get("enabled", True) or not a.get("cookies") or not a.get("allow_api", True):
            continue
        if aid in busy or aid in browser_excluded:
            continue
        p = a.get("proxy") or {}
        srv = (p.get("server") or "").strip().lower()
        uname = (p.get("username") or "").strip()
        if srv and any(tok in uname for tok in ("{account}", "{account_id}", "{email_user}")):
            keys.add(f"tpl:{aid}")
        elif srv:
            keys.add(f"px:{srv}")
        else:
            keys.add("direct")
    return len(keys)


def _apply_cross_account_jitter(prev_aid: str | None, next_aid: str | None):
    """当同一创作链/会话被迫从旧账号切换至新账号时，施加自然随机缓冲间隔（防短时间跨号连发关联）。"""
    if prev_aid and next_aid and prev_aid != next_aid:
        time.sleep(random.uniform(2.0, 4.2))


def _run_generation(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    preferred_account_id: str | None = None,
                    on_acquired=None, on_account=None, on_queue=None, on_error=None,
                    continue_thread_url: str | None = None,
                    click_choice: str | None = None,
                    enforce_api_policy: bool = True) -> tuple[dict, str | None]:
    if not any(a.get("enabled", True) and a.get("cookies") for a in store.accounts):
        raise MuseGenerationError("没有可用的生成账号，请检查账号池")
    queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]
    t0 = time.monotonic()
    acquired = GEN_LOCK.acquire(timeout=queue_timeout or None)
    queued = time.monotonic() - t0
    _generation_callback(on_queue, queued)
    if not acquired:
        raise MuseGenerationError("排队时限已到，尚未开始生成；请稍后重试或调整独立排队时限")
    # 防封加固：并行竞速仅在存在 >=2 个不同代理出口 IP 的空闲账号时触发，严禁同代理 IP 并行双开
    if (kind == "video" and not account_id and not preferred_account_id and not continue_thread_url
            and VIDEO_HEDGE and _overload_recent()
            and _idle_distinct_proxy_count() >= 2 and GEN_LOCK.acquire(blocking=False)):
        # Both slots now belong to the two parallel attempts, which release them.
        return _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image,
                                      reference_images, on_acquired, on_account, on_queue,
                                      on_error, queued, queue_timeout)
    try:
        return _run_generation_locked(prompt, kind, timeout, account_id,
                                      on_progress, reference_image, reference_images,
                                      preferred_account_id=preferred_account_id,
                                      on_acquired=on_acquired, on_account=on_account,
                                      on_queue=on_queue, on_error=on_error,
                                      queued=queued, queue_timeout=queue_timeout,
                                      continue_thread_url=continue_thread_url,
                                      click_choice=click_choice,
                                      enforce_api_policy=enforce_api_policy)
    finally:
        GEN_LOCK.release()


def _idle_account_count() -> int:
    with ACCOUNT_POOL.cond:
        busy = set(ACCOUNT_POOL.busy_accounts)
    return sum(1 for a in store.accounts
               if a.get("enabled", True) and a.get("cookies") and a.get("id") not in busy)


def _hedge_error(errors: list[BaseException]) -> BaseException:
    """Report the failure that tells the caller the most."""
    real = [e for e in errors if not isinstance(e, MuseCancelledError)] or errors
    for kind in (MuseModelRefusalError, MuseServiceBusyError):
        for exc in real:
            if isinstance(exc, kind):
                return exc
    return real[0]


def _run_generation_hedged(prompt, kind, timeout, on_progress, reference_image, reference_images,
                           on_acquired, on_account, on_queue, on_error, queued, queue_timeout):
    """Run one video on two accounts at once; the first delivered video wins.

    The caller already holds two GEN_LOCK slots; each branch releases one.
    """
    results: "queue.Queue[tuple[int, bool, Any]]" = queue.Queue()
    stops = [threading.Event(), threading.Event()]
    once = threading.Lock()
    acquired_sent = [False]
    best_progress = [0]

    def acquired_once():
        with once:
            if acquired_sent[0]:
                return
            acquired_sent[0] = True
        _generation_callback(on_acquired)

    def progress_max(value):
        with once:
            if value <= best_progress[0]:
                return
            best_progress[0] = value
        _generation_callback(on_progress, value)

    def branch(index: int):
        try:
            res = _run_generation_locked(
                prompt, kind, timeout, None, progress_max, reference_image, reference_images,
                on_acquired=acquired_once, on_account=on_account,
                on_queue=on_queue if index == 0 else None,
                on_error=on_error, queued=queued if index == 0 else 0.0,
                queue_timeout=queue_timeout if index == 0 else VIDEO_HEDGE_LEASE_TIMEOUT,
                stop_event=stops[index])
            results.put((index, True, res))
        except BaseException as exc:  # noqa: BLE001 - reported to the waiting caller
            results.put((index, False, exc))
        finally:
            GEN_LOCK.release()

    log.warning("【并行生成】muse.ai 近 %.0f 分钟内出现过载，本次视频同时在 2 个账号上生成，先出片者为准",
                VIDEO_HEDGE_WINDOW / 60)
    for index in range(2):
        threading.Thread(target=branch, args=(index,), daemon=True,
                         name=f"muse-hedge-{index}").start()
    errors: list[BaseException] = []
    for _ in range(2):
        index, ok, value = results.get()
        if ok:
            stops[1 - index].set()
            log.info("【并行生成】第 %d 路先出片（账号 %s），已取消另一路", index + 1, value[1])
            return value
        errors.append(value)
    raise _hedge_error(errors)


def _run_generation_locked(prompt: str, kind: str, timeout: int,
                    account_id: str | None = None, on_progress=None,
                    reference_image: str | None = None,
                    reference_images: list[str] | None = None,
                    preferred_account_id: str | None = None,
                    deadline=None, on_acquired=None, on_account=None,
                    on_queue=None, on_error=None, queued=0.0, queue_timeout=None,
                    stop_event: threading.Event | None = None,
                    continue_thread_url: str | None = None,
                    click_choice: str | None = None,
                    enforce_api_policy: bool = True) -> tuple[dict, str | None]:
    def cancelled() -> bool:
        return stop_event is not None and stop_event.is_set()

    if queue_timeout is None:
        queue_timeout = QUEUE_POLICY.settings()["queue_timeout"]

    def lease(**kwargs):
        nonlocal queued, deadline
        remaining = max(0.001, queue_timeout - queued) if queue_timeout else None
        t0 = time.monotonic()
        try:
            return ACCOUNT_POOL.acquire(timeout=remaining, **kwargs)
        finally:
            waited = time.monotonic() - t0
            queued += waited
            # Retry account waits also use the queue budget, never the generation budget.
            if deadline is not None:
                deadline += waited
            _generation_callback(on_queue, queued)

    cur_acc = lease(
        account_id=account_id,
        preferred_id=preferred_account_id,
        rotate=True,
        enforce_api_policy=enforce_api_policy,
    )
    if preferred_account_id and cur_acc and cur_acc.get("id") != preferred_account_id:
        _apply_cross_account_jitter(preferred_account_id, cur_acc.get("id"))
    if deadline is None:
        deadline = time.monotonic() + max(1, timeout)
    last_exc = None
    try:
        if on_acquired:
            on_acquired()
        # Two attempts for ordinary failures; a temporary Muse media outage
        # (MuseServiceBusyError) earns up to BUSY_RETRIES extra attempts after a pause.
        attempt_limit, busy_used, attempt, first_busy = 2, 0, -1, None
        while True:
            attempt += 1
            busy = isinstance(last_exc, MuseServiceBusyError)
            if busy:
                first_busy = first_busy or last_exc
            if busy and busy_used < BUSY_RETRIES:
                busy_used += 1
                attempt_limit += 1
            if attempt >= attempt_limit:
                break
            if cancelled():
                raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
            # Preserve the original failure, including a refusal at the deadline boundary.
            if isinstance(last_exc, MuseModelRefusalError) or time.monotonic() >= deadline:
                if last_exc is not None:
                    break
                raise MuseGenerationError("生成时限已到（不含排队时间），已停止等待")
            if busy:
                # Each Muse turn already retries internally for minutes; only start
                # another one when it can still finish inside the generation budget.
                if deadline - time.monotonic() < BUSY_RETRY_DELAY + BUSY_RETRY_MIN_REMAINING:
                    break
                log.warning("Muse 媒体服务暂时不可用，%.0f 秒后第 %d 次重试", BUSY_RETRY_DELAY, attempt + 1)
                if stop_event is not None:
                    if stop_event.wait(BUSY_RETRY_DELAY):
                        raise MuseCancelledError("另一路并行生成已先出片，本路已取消")
                else:
                    time.sleep(BUSY_RETRY_DELAY)
            if attempt > 0:
                old_id = cur_acc["id"] if cur_acc else None
                if account_id:
                    # 明确硬指定账号时严禁静默切到其他账号；仅在服务暂时繁忙(busy)时在原账号重试
                    if not busy:
                        break
                else:
                    if old_id:
                        ACCOUNT_POOL.release(old_id)
                    cur_acc = None
                    try:
                        alt = lease(rotate=True, force_rotate=True, enforce_api_policy=enforce_api_policy)
                    except (MuseAuthError, MuseGenerationError):
                        raise last_exc
                    cur_acc = alt
                    # An outage is not tied to the account, so the same one may retry it.
                    if not alt or (old_id and alt["id"] == old_id and not busy):
                        break
            _generation_callback(on_account, cur_acc["id"], attempt + 1)
            try:
                _apply_human_pace(cur_acc["id"])
                _bind_account_proxy(cur_acc)
                refreshed = _renew_and_persist(cur_acc["id"], wake_vm=True, force=(attempt > 0))
                if refreshed:
                    cur_acc = refreshed
                engine.start()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise MuseGenerationError("生成准备超时（不含排队时间），尚未发送本次提示词")
                refs = list(reference_images or [])
                engine_kwargs = {}
                if len(refs) == 1 and not reference_image:
                    reference_image = refs[0]
                elif len(refs) > 1:
                    engine_kwargs["reference_images"] = refs
                if stop_event is not None:
                    engine_kwargs["stop_event"] = stop_event
                thread_owner = account_id or preferred_account_id
                same_thread_owner = bool(thread_owner and cur_acc["id"] == thread_owner)
                if continue_thread_url and same_thread_owner:
                    engine_kwargs["continue_thread_url"] = continue_thread_url
                if click_choice and same_thread_owner:
                    engine_kwargs["click_choice"] = click_choice
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                store.record_api_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                _schedule_post_gen_quota_refresh(cur_acc["id"], kind=kind)
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    # Stopped on purpose: not an account fault and never retried.
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
                elif isinstance(exc, MuseModelRefusalError):
                    # Muse 停在生成前反问或请求确认属于提示词交互，不是账号风控故障，不扣账号健康分
                    pass
                else:
                    if store.record_api_failure(
                        cur_acc["id"], str(exc),
                        force_cooldown=isinstance(exc, MuseAuthError),
                    ):
                        _notify_macos("Muse Hub 风控熔断保护", f"账号 {_account_label_for(cur_acc['id'])} 已自动进入冷却隔离")
                last_exc = _record_generation_failure(cur_acc, exc)
            if on_error:
                on_error(str(last_exc))
        # A retry that only ran out of time says less than the outage that caused it.
        if first_busy is not None and not isinstance(last_exc, (MuseServiceBusyError, MuseModelRefusalError,
                                                                 MuseAuthError)):
            raise first_busy
        raise last_exc
    finally:
        if cur_acc:
            try:
                ACCOUNT_POOL.release(cur_acc.get("id"))
            except Exception as exc:  # noqa: BLE001
                log.warning("生成释放账号池失败: %s", type(exc).__name__)
        try:
            engine.close_current_page()
        except Exception as exc:  # noqa: BLE001
            log.warning("生成关闭页面失败: %s", type(exc).__name__)
        try:
            _clear_account_proxy()
        except Exception as exc:  # noqa: BLE001
            log.warning("生成清理代理上下文失败: %s", type(exc).__name__)


def _refusal_task_fields(exc: Exception) -> dict[str, Any]:
    """当 Muse 停在生成前反问或抛出 A/B/C 选项时，保留全文、选项、线程 URL 与账号 ID 供交互续接。"""
    if isinstance(exc, MuseModelRefusalError):
        return {
            "needs_input": True,
            "muse_reply": exc.full_text or str(exc),
            "muse_choices": list(exc.choices or []),
            "muse_thread_url": exc.thread_url or "",
            "muse_account_id": exc.account_id or "",
        }
    return {"needs_input": False}


def _record_generation_failure(cur_acc: dict, exc: Exception) -> Exception:
    """Book one failed attempt against its account and return the error to keep."""
    if isinstance(exc, MuseAuthError):
        store.mark(cur_acc["id"], False, str(exc))
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseProxyError):
        store.touch_keepalive(cur_acc["id"], None, f"代理异常: {str(exc)[:160]}")
        engine.close_current_page()
        return exc
    if isinstance(exc, MuseGenerationError):
        store.mark(cur_acc["id"], True, f"任务异常: {str(exc)[:200]}")
        try:
            engine.reset_thread()
        except Exception:
            pass
        return exc
    engine.close_current_page()
    return MuseGenerationError(f"生成失败: {exc}")



# ------------------------- 仓库追踪清单与更新缓存 -------------------------
TRACKED_REPO_PATHS = [
    "app.py", "schemas.py", "prompt_builders.py", "routers",
    "engine.py", "store.py", "browser_profiles.py", "browser_fingerprint.py",
    "card_parser.py", "vault_crypto.py", "cdp.py", "config.py", "proxy.py",
    "muse_protocol.py", "desktop_workspace.py",
    "media_continuity.py", "thread_store.py", "canvas_store.py",
    "llm_providers.py", "prompt_director.py", "prompt_studio_store.py",
    "generation_timing.py", "thumbnails.py", "README.md", "ARCHITECTURE.md", "pytest.ini", "version.json",
    "requirements.txt", "Dockerfile", "docker-compose.yml", ".dockerignore", ".env.example",
    ".gitignore", "LICENSE", "start.sh", "deploy-all.sh",
    "web", "cloud", "desktop", "extension", "deploy", "tools",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


# ------------------------- 挂载业务路由模块（routers/） -------------------------
# 所有路由按业务域拆分为独立 APIRouter，通过 mount_all_routers 统一挂载并保持 app.* 兼容导出
from routers import mount_all_routers  # noqa: E402

mount_all_routers(sys.modules[__name__])

@app.on_event("startup")
async def _startup():
    for task in store.tasks_snapshot():
        if task.get("kind") in ("image", "video") and task.get("status") in ("queued", "processing"):
            store.update_task(task["id"], status="failed", error="服务重启中断了任务，请重新提交")
    if _seed_overload_from_tasks(store.list_tasks(200)):
        log.warning("【并行生成】最近的任务遇到过 muse.ai 过载，视频将先按并行模式生成")
    env_path = os.path.join(CFG.base_dir, ".env")
    try:
        if os.path.isfile(env_path) and (os.stat(env_path).st_mode & 0o077):
            os.chmod(env_path, 0o600)
            log.warning("🔒 检测到 .env 权限过宽，已自动收紧为 0600")
    except OSError:
        pass
    if not CFG.api_key:
        import secrets
        new_key = "m2a_" + secrets.token_hex(24)
        CFG.api_key = new_key
        _persist_env("MUSE2API_KEY", new_key)
        log.info("🔑 未检测到 MUSE2API_KEY，已自动生成并写入 .env（掩码: %s…%s）", new_key[:8], new_key[-4:])
    asyncio.create_task(_keepalive_loop())
    asyncio.create_task(_daily_patrol_loop())
    asyncio.create_task(_periodic_sync_loop())


from desktop_workspace import close_all_webview_relays, register_workspace_routes

register_workspace_routes(
    app,
    cfg=CFG,
    store=store,
    auth=auth,
    static_dir=STATIC_DIR,
    resolve_effective_proxy=_resolve_effective_proxy,
    schedule_auto_sync=_schedule_auto_sync,
    profiles=profiles,
)


@app.on_event("shutdown")
def _shutdown():
    store.flush_pending_settings()
    close_all_webview_relays()
    profiles.close_all()
    engine.stop()
