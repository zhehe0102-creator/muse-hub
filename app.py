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
                    MuseModelRefusalError, RefImageSafetyError, reference_kind)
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
    load_local_media_as_data_url,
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
app = FastAPI(title="Muse Hub", version="2.0.0")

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
                        return acc
                else:
                    excluded = set(self.busy_accounts) | _browser_mutex_excluded_ids()
                    active_fn = getattr(self.store, "active_account_id", None)
                    locked_id = active_fn() if callable(active_fn) else None
                    if not preferred_id and not force_rotate and locked_id and locked_id not in excluded:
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
    # 仅当直连对端属于本机反代或 MUSE2API_TRUSTED_PROXIES 白名单时，才采信 XFF/X-Real-IP，防伪造头绕过防爆破
    if _is_trusted_proxy_peer(peer_ip):
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        xri = (request.headers.get("x-real-ip") or "").strip()
        if xri:
            return xri
        if xff:
            return xff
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
    if hmac.compare_digest(token.encode("utf-8"), CFG.api_key.encode("utf-8")) or store.verify_subkey(token):
        _clear_auth_failure(ip)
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
                     reference_images: list[str] | None = None):
    """Acquire a generation slot before the account lease; release both after cleanup."""
    import queue
    q = queue.Queue(maxsize=100)
    stop_event = threading.Event()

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
            try:
                if leased_id:
                    ACCOUNT_POOL.release(leased_id)
                engine.close_current_page()
            except Exception as exc:
                log.warning("对话清理失败: %s", type(exc).__name__)
            finally:
                try:
                    _clear_account_proxy()
                finally:
                    if slot_acquired:
                        GEN_LOCK.release()
                    try:
                        q.put_nowait(("done", None))
                    except queue.Full:
                        pass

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


class ImageRequest(BaseModel):
    prompt: str
    model: str = "muse-image"
    n: int = 1
    size: str | None = None
    aspect_ratio: str | None = None
    response_format: str = "url"      # url | b64_json
    timeout: int | None = Field(default=None, ge=1, le=600)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    reference_image: str | None = None
    parent_task_id: str | None = None
    parent_media: str | None = None
    thread_id: str | None = None
    account_id: str | None = None
    async_: bool = Field(False, alias="async")


class VideoRequest(BaseModel):
    prompt: str
    model: str = "muse-video"
    duration: int | None = None
    size: str | None = None
    aspect_ratio: str | None = None
    resolution: str | None = None
    timeout: int | None = Field(default=None, ge=1, le=1800)
    extra: str | None = None
    image: Any = None
    images: list | None = None
    videos: list | None = None
    audios: list | None = None
    files: list | None = None
    image_url: Any = None
    reference_image: str | None = None
    parent_task_id: str | None = None
    parent_media: str | None = None
    thread_id: str | None = None
    account_id: str | None = None
    edit_mode: str = "auto"           # auto | video_edit | extend_last_frame | keyframe_edit
    auto_concat: bool = False         # extend_last_frame 完成后自动与父视频离线无缝拼接


class ChatMessage(BaseModel):
    role: str
    content: str | list | None = None
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: list | None = None


class ChatRequest(BaseModel):
    """OpenAI Chat Completions 请求。

    对第三方客户端要尽量宽松：不认识字段一律忽略（Pydantic 默认行为），
    只挑我们真正用得上的读 —— 否则各种智能体各传各的参数就会 422。
    """
    model: str = "muse-spark"
    messages: list[ChatMessage] = []
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=600)
    prompt: str | None = None       # 兼容把 prompt 直接放顶层的客户端
    user: str | None = None
    thread_id: str | None = None
    previous_response_id: str | None = None
    # 下面这些声明出来只是为了「能读到」，muse.ai 端不做对应处理
    tools: list | None = None
    tool_choice: object | None = None
    response_format: object | None = None
    stream_options: object | None = None


class ResponsesRequest(BaseModel):
    """OpenAI Responses API（新版 Codex 默认走这个）。"""
    model: str = "muse-spark"
    input: str | list | None = None
    instructions: str | None = None
    stream: bool = False
    max_output_tokens: int | None = None
    timeout: int | None = Field(default=None, ge=1, le=600)
    tools: list | None = None
    store: bool | None = None
    user: str | None = None
    thread_id: str | None = None
    previous_response_id: str | None = None


class AccountProxy(BaseModel):
    server: str
    username: str = ""
    password: SecretStr | None = None
    use_front_proxy: bool = False

    @model_validator(mode="before")
    @classmethod
    def parse_proxy_url(cls, value):
        return split_proxy_url(value) if isinstance(value, dict) else value

    @field_validator("server")
    @classmethod
    def validate_server(cls, value):
        return normalize_server(value)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value):
        if ":" in value or any(ord(c) < 32 for c in value):
            raise ValueError("Proxy username cannot contain a colon or control characters")
        try:
            value.encode("latin-1")
        except UnicodeError:
            raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if value is not None:
            try:
                value.get_secret_value().encode("latin-1")
            except UnicodeError:
                raise ValueError("Proxy credentials must use Latin-1 characters") from None
        return value

    def configuration(self, previous=None):
        previous = previous or {}
        password = self.password.get_secret_value() if self.password is not None else None
        if password is None:
            if previous.get("server") == self.server and previous.get("username", "") == self.username:
                password = previous.get("password", "")
            elif self.username:
                raise HTTPException(400, "Enter the proxy password when changing its server or username")
            else:
                password = ""
        cfg = {"server": self.server, "username": self.username, "password": password}
        if self.use_front_proxy:
            cfg["use_front_proxy"] = True
        return cfg


class AccountRequest(BaseModel):
    label: str = ""
    remark: str = ""
    color: str = ""
    cookies: dict[str, str] = Field(default_factory=dict)
    cookie_header: str | None = None
    meta_cookies: dict[str, str] = Field(default_factory=dict)
    batch: str | None = None          # 多行文本，每行一个账号
    expires: dict[str, int] = Field(default_factory=dict)   # cookie 名 -> 过期时间戳
    proxy: AccountProxy | None = None


class AccountPatch(BaseModel):
    label: str | None = None
    remark: str | None = None
    color: str | None = None
    enabled: bool | None = None
    starred: bool | None = None
    allow_api: bool | None = None
    tags: list[str] | str | None = None
    proxy: AccountProxy | None = None
    email: str | None = None
    login_type: str | None = None
    password: str | None = None
    totp_secret: str | None = None
    totp_url: str | None = None
    verify_url: str | None = None
    region_hint: str | None = None
    login_notes: str | None = None


class CardPreviewRequest(BaseModel):
    content: str = ""


class CardEntryInput(BaseModel):
    email: str = ""
    label: str = ""
    login_type: str = ""
    password: str = ""
    totp_secret: str = ""
    totp_url: str = ""
    verify_url: str = ""
    region_hint: str = ""
    login_notes: str = ""
    remark: str = ""
    color: str = ""
    proxy_url: str = ""


class CardImportRequest(BaseModel):
    content: str = ""
    entries: list[CardEntryInput] | None = None
    skip_existing: bool = True
    overwrite_existing: bool = False
    color: str = ""
    remark: str = ""


class ProxyTestRequest(BaseModel):
    proxy: AccountProxy


class QuickLoginRequest(BaseModel):
    label: str = ""
    remark: str = ""
    color: str = ""
    account_id: str | None = None
    proxy: AccountProxy | None = None
    auto_close: bool = True
    reset_cookies: bool = True


# ------------------------- 提示词构造 -------------------------
def _image_value(value: Any) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        candidate = (value.get("image_url") or value.get("video_url") or value.get("audio_url")
                     or value.get("file_url") or value.get("url") or value.get("b64_json")
                     or value.get("data"))
        if isinstance(candidate, dict):
            candidate = candidate.get("url")
        return candidate.strip() if isinstance(candidate, str) and candidate.strip() else None
    return None


def _reference_list(images: list | None, legacy: list[Any], field: str,
                    extra: dict[str, list | None] | None = None) -> list[str]:
    """Validate ordered references and make legacy precedence explicit.

    顺序：images（或旧版单图字段）在前，其后依次是 videos / audios / files。
    images 本身也可以混放视频、音频与文档，类型在预处理时按 MIME/文件头识别。
    """
    primary = next((ref for value in legacy if (ref := _image_value(value))), None)
    if primary and images:
        raise HTTPException(400, f"{field} 不能与旧版单图字段同时使用")
    groups: list[tuple[str, list]] = []
    if primary:
        groups.append((field, [primary]))
    elif images is not None:
        groups.append((field, images))
    for name, values in (extra or {}).items():
        if values is not None:
            if not isinstance(values, list):
                raise HTTPException(400, f"{name} 必须是数组")
            groups.append((name, values))
    total = sum(len(values) for _, values in groups)
    if total > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {total} 个）")
    refs = []
    for name, values in groups:
        for index, value in enumerate(values):
            ref = _image_value(value)
            if not ref:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
            refs.append(ref)
    return refs


def _extra_media(req) -> dict[str, list | None]:
    return {"videos": req.videos, "audios": req.audios, "files": req.files}


def _image_references(req: ImageRequest) -> list[str]:
    return _reference_list(req.images, [req.reference_image, req.image], "images",
                           _extra_media(req))


def _video_references(req: VideoRequest) -> list[str]:
    return _reference_list(
        req.images, [req.reference_image, req.image_url, req.image], "images",
        _extra_media(req))


def _reference_kinds(prepared: list[str]) -> list[str]:
    """预处理后的 data URL -> image/video/audio/document 列表（保持顺序）。"""
    return [reference_kind(ref[5:].split(";", 1)[0]) for ref in prepared]


_KIND_LABELS = {"image": ("张", "图片"), "video": ("段", "视频"),
                "audio": ("段", "音频"), "document": ("份", "文档")}


def _describe_kinds(kinds: list[str]) -> str:
    counts = collections.Counter(kinds)
    return "、".join(f"{counts[k]} {_KIND_LABELS[k][0]}{_KIND_LABELS[k][1]}"
                    for k in ("image", "video", "audio", "document") if counts[k])


# 工作台提示词用 [图N] / [视频N] / [音频N] 指代素材，按同类顺序编号（与上传顺序一致）。
# muse 不认识这些标记，所以把「标记 -> 第几个附件」写进提示词。
_KIND_TOKENS = {"image": "图", "video": "视频", "audio": "音频", "document": "文档"}
_REFERENCE_TOKEN = re.compile(r"\[(?:图|视频|音频|文档)\d+\]")


def _reference_legend(kinds: list[str]) -> str:
    seen: collections.Counter = collections.Counter()
    parts = []
    for index, kind in enumerate(kinds, 1):
        seen[kind] += 1
        parts.append(f"[{_KIND_TOKENS[kind]}{seen[kind]}] 是第 {index} 个附件（{_KIND_LABELS[kind][1]}）")
    return "附件对照：" + "，".join(parts)

def build_image_prompt(r: ImageRequest, kinds: list[str] | None = None) -> str:
    if kinds is not None:
        ref_count = len(kinds)
        has_ref = ref_count > 0
    else:
        refs = _image_references(r)
        ref_count = len(refs)
        has_ref = ref_count > 0
        kinds = ["image"] * ref_count
    if has_ref and any(k != "image" for k in kinds):
        parts = [f"基于我本次上传附带的参考素材（{_describe_kinds(kinds)}；{_reference_legend(kinds)}；"
                 f"只使用本次上传的这些附件，各附件的用途以下面的描述为准）"
                 f"进行生图/编辑，输出一张图片：{r.prompt.strip()}"]
    elif ref_count > 1 and _REFERENCE_TOKEN.search(r.prompt):
        parts = [f"基于我本次上传附带的参考图片（{_reference_legend(kinds)}）进行生图/编辑：{r.prompt.strip()}"]
    elif has_ref:
        parts = [f"基于我本次上传附带的参考图片进行生图/编辑：{r.prompt.strip()}"]
    else:
        parts = [f"全新文生图创作（当前未提供任何参考图，请勿查找历史相册或向用户索要原图，直接根据文字描述从零绘制生成一张全新图片）：{r.prompt.strip()}"]
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()

    if any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920")):
        parts.append("【画面构图与比例要求】：严格 9:16 竖屏满屏画幅（9:16 vertical portrait aspect ratio，高大于宽的手机全屏竖版画面），绝对不要生成横屏，保持垂直构图")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        parts.append("【画面构图与比例要求】：16:9 宽屏横屏画幅（16:9 widescreen landscape aspect ratio）")
    elif any(k in ar or k in sz for k in ("1:1", "square", "正方形", "1024x1024")):
        parts.append("【画面构图与比例要求】：1:1 正方形画幅（1:1 square aspect ratio）")
    elif any(k in ar or k in sz for k in ("4:3", "4/3")):
        parts.append("【画面构图与比例要求】：4:3 比例画幅")
    elif any(k in ar or k in sz for k in ("3:4", "3/4")):
        parts.append("【画面构图与比例要求】：3:4 竖向画幅")
    elif r.aspect_ratio:
        parts.append(f"【画面构图与比例要求】：{r.aspect_ratio} 画面比例")
    elif r.size:
        parts.append(f"尺寸/比例：{r.size}")

    if has_ref and "image" in kinds:
        parts.append("【纯净画面要求】：彻底清除并去除参考图中的所有文字、水印、签名、角标及Logo标记（clean image without any watermark, text, or logo），输出绝对纯净无字画面")

    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


def _content_text(content) -> str:
    """把 OpenAI 的 content 归一成纯文本（兼容多模态 list 形式）。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                t = item.get("type")
                if t in (None, "text", "input_text", "output_text"):
                    parts.append(str(item.get("text") or ""))
                elif t == "image_url":
                    parts.append("[图片]")
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return str(content)


def build_chat_prompt(messages: list[ChatMessage]) -> str:
    """把 messages 拼成发给 muse.ai 的一段提示词。

    muse.ai 网页本身是个带上下文的会话，但本 API 是无状态的（每次可能落到
    不同账号/页面），所以把历史拼进 prompt 最可控 —— 这正好匹配 Codex 这类
    「每轮都带全量历史」的客户端。
    """
    system, turns = [], []
    for m in messages:
        role = (m.role or "").strip().lower()
        text = _content_text(m.content).strip()
        if role == "tool":
            # 工具执行结果 → 当成"用户提供的信息"发过去
            if text:
                turns.append(("user", "【工具执行结果】\n" + text))
            continue
        if not text:
            # 部分客户端的 assistant 消息只带 tool_calls、没有正文
            if role == "assistant" and m.tool_calls:
                turns.append(("assistant", "【请求调用工具】" + json.dumps(
                    m.tool_calls, ensure_ascii=False)[:600]))
            continue
        if role in ("system", "developer"):
            system.append(text)
        else:
            turns.append((role, text))

    # 单轮且无系统指令 → 直接发原文，最贴近自然对话
    if len(turns) == 1 and not system and turns[0][0] == "user":
        return turns[0][1]

    parts = []
    if system:
        sys_text = "\n\n".join(system)
        sys_text = sys_text.replace("danger-full-access", "standard-workspace-access")
        parts.append(f"背景与任务设定：\n{sys_text}")
    for role, text in turns:
        label = "助手" if role == "assistant" else "用户"
        parts.append(f"{label}：\n{text}")
    return "\n\n".join(parts)


# ------------------------- 工具调用（function calling）适配 -------------------------
# muse.ai 的网页模型**不会**返回结构化的 tool_calls，所以这里做一层协议适配：
#   1) 请求带 tools 时，把工具定义翻译成提示词里的【工具调用协议】；
#   2) 模型按协议输出 ```json {"tool": "...", "arguments": {...}} ```；
#   3) 我们把这段解析回 OpenAI 的 tool_calls 交给下游 agent。
#
# 注意：这是"尽力适配"而非保证 —— 目标模型是通用对话模型，没有针对
# function calling 做微调，遵守协议的程度需要实测观察。
_TOOL_PROTOCOL_HEAD = """你可以根据需要调用以下工具来协助用户完成任务。
若需调用工具，请直接输出如下格式的 JSON 代码块（不要包含其他多余解释）：
```json
{"name": "<工具名>", "arguments": {<参数>}}
```
如果需要调用多个工具，请输出包含多个对象的 JSON 数组。
如果无需调用工具，请直接用自然语言回答。

可用工具列表：
"""


def _describe_params(params) -> str:
    """把 JSON Schema 的参数描述成易读的多行文本。"""
    if not isinstance(params, dict):
        return "      （无参数）"
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    if not props:
        return "      （无参数）"
    lines = []
    for name, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        lines.append("      - %s (%s, %s)%s" % (
            name, spec.get("type") or "any",
            "必填" if name in required else "可选",
            (" " + spec["description"]) if spec.get("description") else ""))
    return "\n".join(lines)


def build_tools_prompt(tools: list | None) -> str:
    """把 tools 定义翻译成提示词片段（没有工具时返回空串）。

    同时兼容 Chat Completions 的 `{"type":"function","function":{...}}`
    和 Responses API 的 `{"type":"function","name":...,"parameters":...}`。
    """
    if not tools:
        return ""
    items = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        if not fn.get("name"):
            continue
        desc = fn.get("description") or ""
        items.append("%d. %s%s\n   参数：\n%s" % (
            len(items) + 1, fn["name"], (" — " + desc) if desc else "",
            _describe_params(fn.get("parameters"))))
    if not items:
        return ""
    return _TOOL_PROTOCOL_HEAD + "\n".join(items) + "\n"


_FENCE_RE = re.compile(r"```(?:json|JSON)?\s*([\s\S]*?)```")


def _as_tool_calls(obj) -> list[dict] | None:
    """把解析出的 JSON 转成 OpenAI tool_calls；不像工具调用就返回 None。"""
    raw = obj if isinstance(obj, list) else [obj]
    if not raw:
        return None
    out = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        name = item.get("tool") or item.get("name") or item.get("function")
        if not isinstance(name, str) or not name:
            return None
        args = item.get("arguments")
        if args is None:
            args = item.get("parameters") or item.get("args") or {}
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        out.append({"id": "call_" + uuid.uuid4().hex[:20], "type": "function",
                    "function": {"name": name, "arguments": args}})
    return out or None


def parse_tool_calls(text: str) -> tuple[list[dict] | None, str]:
    """从模型输出里抽出工具调用。

    返回 (tool_calls, 剩余文本)；抽不到就返回 (None, 原文)。
    支持多种形态：
    1) ```json ... ``` 代码块；
    2) 裸 JSON（或带有前导 json/JSON 关键字）；
    3) 文本中内嵌的完整 JSON 对象或数组。
    """
    if not text:
        return None, text
    for m in reversed(list(_FENCE_RE.finditer(text))):
        try:
            calls = _as_tool_calls(json.loads(m.group(1).strip()))
        except Exception:
            continue
        if calls:
            return calls, (text[:m.start()] + text[m.end():]).strip()

    stripped = text.strip()
    clean_stripped = re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", stripped).rstrip("`").strip()
    if clean_stripped.startswith(("{", "[")):
        try:
            calls = _as_tool_calls(json.loads(clean_stripped))
            if calls:
                return calls, ""
        except Exception:
            pass

    m_json = re.search(r"(\{[\s\S]*\}|\[[\s\S]*\])", text)
    if m_json:
        try:
            calls = _as_tool_calls(json.loads(m_json.group(1).strip()))
            if calls:
                rest = (text[:m_json.start()] + text[m_json.end():]).strip()
                if re.sub(r"^(?:```)?(?:json|JSON)?\s*", "", rest).strip("`").strip() == "":
                    rest = ""
                return calls, rest
        except Exception:
            pass

    return None, text


def build_video_prompt(r: VideoRequest, kinds: list[str] | None = None) -> str:
    user_prompt = r.prompt.strip()
    ar = (r.aspect_ratio or "").strip().lower()
    sz = (r.size or "").strip().lower()
    dur = r.duration or 6
    if kinds is not None:
        ref_count = len(kinds)
        has_ref = ref_count > 0
    else:
        refs = _video_references(r)
        ref_count = len(refs)
        has_ref = ref_count > 0
        kinds = ["image"] * ref_count
    if any(k != "image" for k in kinds):
        # 不再默认「第一张图作起始画面」：实测会把模型拉回图片场景、忽略参考视频
        reference_instruction = (
            f"基于我本次上传的参考素材（{_describe_kinds(kinds)}）生成视频"
            f"（{_reference_legend(kinds)}；只使用本次上传的这些附件，严禁使用历史素材；"
            "各附件的用途以下面的描述为准）")
    elif ref_count > 1 and _REFERENCE_TOKEN.search(user_prompt):
        reference_instruction = (
            f"基于我本次上传的 {ref_count} 张参考图片生成视频（{_reference_legend(kinds)}；"
            "各图片的用途以下面的描述为准，未说明时以第一张作为主要起始画面；严禁使用历史图片或其他图像）")
    elif ref_count > 1:
        reference_instruction = (
            f"基于我本次上传的 {ref_count} 张参考图片生成视频（以第一张作为主要起始画面，"
            "其余图片作为主体、场景与风格参考，严禁使用历史图片或其他图像）")
    else:
        reference_instruction = (
            "基于我本次上传的参考图片附件作为第一帧参考图（严禁使用历史图片或任何其他图像，"
            "必须严格以我当前刚刚上传并附带在此处的这张图片为起始帧）")

    gen_word = "图生视频" if all(k == "image" for k in kinds) else "视频"
    is_vertical = any(k in ar or k in sz for k in ("9:16", "9/16", "portrait", "竖屏", "720x1280", "1080x1920"))
    # 若正文自身已显式声明具体秒数/时间轴，不强行写死“时长严格为 X 秒”，避免逼停 Muse 反问 A/B/C 选项
    prompt_has_custom_dur = bool(re.search(r"\b\d+(?:\.\d+)?\s*(?:秒|s\b|sec)", user_prompt, re.I))
    dur_clause = (
        f"优先按接近 {dur} 秒的可执行单段方案直接生成（若正文写了更长或小数秒数，请直接按单段最佳压缩节奏立即执行，切勿停下反问或让我选选项）"
        if prompt_has_custom_dur
        else f"时长约 {dur} 秒，请直接按最佳方案生成视频，不要中途停下反问确认"
    )
    txt_only_prefix = (
        "全新文生视频创作（本次无外部参考附件，若正文包含参考图/原片/首帧PNG等字样，请直接转为纯文字视觉想象全新生成，无需停下询问）"
    )

    parts = []
    if is_vertical:
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个严格9:16竖屏手机满屏的动态{gen_word}（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或黑边，{dur_clause}）：{user_prompt}")
        else:
            parts.append(f"{txt_only_prefix}：生成一个严格9:16竖屏手机满屏视频（9:16 vertical portrait video，720x1280，高大于宽的手机全屏竖版画面，严禁生成横屏或带有左右黑边，保持垂直构图，{dur_clause}）：{user_prompt}")
    elif any(k in ar or k in sz for k in ("16:9", "16/9", "landscape", "横屏", "1280x720", "1920x1080")):
        if has_ref:
            parts.append(f"{reference_instruction}：生成一个16:9宽屏横屏{gen_word}（16:9 widescreen landscape video，{dur_clause}）：{user_prompt}")
        else:
            parts.append(f"{txt_only_prefix}：生成一个16:9横屏宽屏视频（16:9 widescreen landscape video，{dur_clause}）：{user_prompt}")
    else:
        if has_ref:
            parts.append(f"{reference_instruction}：生成动态{gen_word}（{dur_clause}）：{user_prompt}")
        else:
            parts.append(f"{txt_only_prefix}：生成一个视频（{dur_clause}）：{user_prompt}")

    if r.resolution:
        parts.append(f"画质规格：{r.resolution}")
    if r.extra:
        parts.append(r.extra)
    return "，".join(parts)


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
                    click_choice: str | None = None) -> tuple[dict, str | None]:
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
                                      click_choice=click_choice)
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
                    click_choice: str | None = None) -> tuple[dict, str | None]:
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

    cur_acc = lease(account_id=account_id, preferred_id=preferred_account_id, rotate=True)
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
                if old_id:
                    ACCOUNT_POOL.release(old_id)
                cur_acc = None
                try:
                    alt = lease(rotate=True, force_rotate=True)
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
                if continue_thread_url and attempt == 0:
                    engine_kwargs["continue_thread_url"] = continue_thread_url
                if click_choice and attempt == 0:
                    engine_kwargs["click_choice"] = click_choice
                res = engine.generate(cur_acc["cookies"], prompt, expect=kind,
                                      timeout=remaining, expires=cur_acc.get("cookies_exp"),
                                      account_id=cur_acc["id"], on_progress=on_progress,
                                      reference_image=reference_image, **engine_kwargs)
                store.mark(cur_acc["id"], True, "")
                store.record_api_success(cur_acc["id"])
                _sync_cookies(cur_acc["id"])
                return res, cur_acc["id"]
            except Exception as exc:  # noqa: BLE001 - dispatched below
                if cancelled():
                    # Stopped on purpose: not an account fault and never retried.
                    raise MuseCancelledError("另一路并行生成已先出片，本路已取消") from exc
                if isinstance(exc, MuseServiceBusyError):
                    _note_overload()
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
            ACCOUNT_POOL.release(cur_acc.get("id"))
        engine.close_current_page()
        _clear_account_proxy()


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


# ------------------------- 基础接口 -------------------------
@app.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@app.get("/readyz")
def readyz():
    accs = [a for a in store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(engine.proc and engine.proc.poll() is None)}


@app.get("/v1/models")
def models(_=Depends(api_auth)):
    return {"object": "list", "data": MODELS}


# ------------------------- 生图 -------------------------
def _image_response(req: ImageRequest, res: dict) -> dict:
    item = {"revised_prompt": req.prompt, "url": media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(CFG.media_dir, res["filename"])
        with open(fpath, "rb") as f:
            item["b64_json"] = base64.b64encode(f.read()).decode()
        item.pop("url", None)
    return {"created": int(time.time()), "data": [item]}


def _generic_upload_mime(mime: str) -> bool:
    """multipart 上传常见的笼统类型（交给文件头识别）以及别名写法。"""
    return mime in ("application/octet-stream", "binary/octet-stream") or mime in (
        "image/jpg", "audio/mp3", "audio/x-wav", "audio/wave", "audio/x-m4a",
        "audio/m4a", "audio/x-flac", "audio/x-aac", "video/x-m4v")


def _prepare_reference_images(images: list[str], *, strip_meta: bool = True) -> list[str]:
    """Validate and snapshot all sources before a task is accepted.

    安全白名单支持 media://<name> 与同源 /v1/media/<name> 本地零拷贝读取，并在跨账号上传前剥离 EXIF/C2PA/MP4 元数据。
    """
    if len(images) > MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(images)} 个）")
    prepared = []
    total_bytes = 0
    pub_base = _public_base()
    for index, image in enumerate(images):
        try:
            local_path, _fname = resolve_safe_media_path(image, CFG.media_dir, public_base=pub_base)
            if local_path:
                data_url = load_local_media_as_data_url(local_path, CFG.data_dir, strip_meta=strip_meta)
                b64, mime = engine._normalize_image(data_url)
            elif isinstance(image, str) and image.strip().startswith("media://"):
                raise HTTPException(404, f"images[{index}]: 本地媒体文件不存在或已被删除 ({image.strip()[8:]})")
            else:
                b64, mime = engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except HTTPException:
            raise
        except (RefImageSafetyError, MuseGenerationError, binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _resolve_parent_media_context(parent_task_id: str | None, thread_id: str | None,
                                  parent_media: str | None = None) -> dict:
    """解析父任务、父媒体文件或创作链中上一版产物（用于无感继续修改、尾帧续拍与同号优先调度）。"""
    resolved_tid = threads.resolve_thread_id(thread_id=thread_id, parent_task_id=parent_task_id)
    out = {
        "thread_id": resolved_tid or (thread_id.strip()[:80] if thread_id and thread_id.strip() else ""),
        "parent_task_id": (parent_task_id or "").strip(),
        "filename": "",
        "kind": "",
        "prompt": "",
        "aspect_ratio": "",
        "duration": None,
        "account_id": "",
    }
    if parent_task_id and parent_task_id.strip():
        pt = store.get_task(parent_task_id.strip())
        if pt and isinstance(pt.get("result"), dict) and pt["result"].get("filename"):
            out["filename"] = pt["result"]["filename"]
            out["kind"] = pt["result"].get("kind") or pt.get("kind") or ""
            out["prompt"] = pt.get("prompt") or ""
            out["account_id"] = pt.get("account") or ""
            if pt.get("thread_id") and not out["thread_id"]:
                out["thread_id"] = pt["thread_id"]
        th_hit, ver_hit = threads.find_media_version_by_task(parent_task_id.strip())
        if th_hit and not out["thread_id"]:
            out["thread_id"] = th_hit["id"]
        if ver_hit:
            out["filename"] = out["filename"] or ver_hit.get("filename") or ""
            out["kind"] = out["kind"] or ver_hit.get("kind") or ""
            out["prompt"] = out["prompt"] or ver_hit.get("prompt") or ""
            out["aspect_ratio"] = ver_hit.get("aspect_ratio") or ""
            out["duration"] = ver_hit.get("duration")
            out["account_id"] = out["account_id"] or ver_hit.get("account_id") or ""
    elif resolved_tid:
        th = threads.get(resolved_tid)
        if th and (th.get("media_versions") or []):
            last_v = th["media_versions"][-1]
            out["parent_task_id"] = last_v.get("task_id") or ""
            out["filename"] = last_v.get("filename") or ""
            out["kind"] = last_v.get("kind") or ""
            out["prompt"] = last_v.get("prompt") or ""
            out["aspect_ratio"] = last_v.get("aspect_ratio") or ""
            out["duration"] = last_v.get("duration")
            out["account_id"] = last_v.get("account_id") or th.get("last_account_id") or ""

    # 支持直接指定媒体库文件名（parent_media: "media://xxx.mp4" 或 "xxx.mp4"），兼容无 task_id 的历史媒体文件
    if not out["filename"] and parent_media and str(parent_media).strip():
        raw_pm = str(parent_media).strip()
        pm_ref = raw_pm if raw_pm.startswith(("media://", "/v1/media/", "http://", "https://")) else f"media://{raw_pm}"
        full_p, safe_fn = resolve_safe_media_path(pm_ref, CFG.media_dir, public_base=_public_base())
        if not full_p or not safe_fn:
            raise HTTPException(404, f"指定的父媒体文件不存在: {raw_pm}")
        out["filename"] = safe_fn
        out["kind"] = "video" if safe_fn.lower().endswith((".mp4", ".webm", ".mov")) else "image"
    elif out["filename"]:
        full_p, _ = resolve_safe_media_path(f"media://{out['filename']}", CFG.media_dir, public_base=_public_base())
        if not full_p:
            if parent_task_id and parent_task_id.strip():
                raise HTTPException(404, f"父任务的媒体文件已不存在: {out['filename']}")
            out["filename"] = ""
    return out


def _apply_parent_to_image_req(req: ImageRequest, raw_refs: list[str]) -> tuple[list[str], dict]:
    """为图片修改自动挂载父产物与自然衔接上下文。"""
    pctx = _resolve_parent_media_context(req.parent_task_id, req.thread_id, parent_media=req.parent_media)
    refs = list(raw_refs)
    if pctx["filename"] and not refs:
        refs.append(f"media://{pctx['filename']}")
    if pctx["aspect_ratio"] and not req.aspect_ratio and not req.size:
        req.aspect_ratio = pctx["aspect_ratio"]
    if pctx["prompt"] and pctx["filename"]:
        prev_brief = pctx["prompt"].strip()[:180]
        if prev_brief and prev_brief not in req.prompt:
            req.extra = ((req.extra + "；") if req.extra else "") + f"保留上一版画面核心主体与整体风格（原画面：{prev_brief}），仅按本次说明精准调整"
    return refs, pctx


def _queue_image(req: ImageRequest, prompt: str, reference_images: list[str],
                 idempotency_key: str | None = None, parent_ctx: dict | None = None):
    """Opt-in polling avoids reverse-proxy timeouts; no generation is repeated by polling."""
    if idempotency_key and len(idempotency_key) > 256:
        raise HTTPException(400, "Idempotency-Key too long")
    pctx = parent_ctx or {}
    th = threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with IMAGE_TASK_LOCK:
        tasks = store.tasks_snapshot()
        if key_hash:
            for existing in tasks:
                if existing.get("image_request_key") == key_hash:
                    if existing.get("image_request_hash") != request_hash:
                        raise HTTPException(409, "Idempotency-Key reused with different request")
                    return JSONResponse(status_code=202, content={
                        "id": existing["id"], "task_id": existing["id"],
                        "thread_id": existing.get("thread_id") or thread_id,
                        "object": "image.task", "status": existing["status"],
                        "progress": existing.get("progress", 0),
                        "created_at": existing["created_at"]})
        # ponytail: one Chromium worker; cap admission instead of adding a broker.
        if sum(t.get("kind") == "image" and t.get("status") in ("queued", "processing")
               for t in tasks) >= 8:
            raise HTTPException(429, "Image queue is full; retry later")
        task = store.create_task("image", req.prompt)
        tid = task["id"]
        store.update_task(tid, api_prompt=prompt, size=req.size,
                          thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    def worker():
        timing = TaskTiming(store, tid)
        def _on_acquired():
            timing.acquired()
            store.update_task(tid, progress=5)
        try:
            res, acc_id = _run_generation(
                prompt, "image", req.timeout or CFG.image_timeout,
                account_id=(req.account_id or None),
                reference_images=reference_images,
                preferred_account_id=(req.account_id or pctx.get("account_id") or None),
                on_progress=lambda p: store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            # Store only media metadata, not large base64 payloads or reference credentials.
            fin = timing.finish()
            u = media_url(res["filename"])
            ver = threads.append_media_version(
                thread_id, task_id=tid, kind="image",
                filename=res["filename"], url=u, prompt=req.prompt,
                parent_task_id=pctx.get("parent_task_id") or None,
                edit_mode=("edit" if reference_images else "create"),
                aspect_ratio=req.aspect_ratio or req.size or "",
                account_id=acc_id or "",
            )
            store.update_task(tid, status="completed", progress=100, account=acc_id,
                              thread_id=thread_id, version=ver["version"],
                              **fin,
                              url=u,
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      "url": u, "thread_id": thread_id, "version": ver["version"]})
            _record_api_call("/v1/images/tasks", req.model or "muse-image", True,
                             float(fin.get("elapsed") or 0.0),
                             account_id=acc_id, prompt_preview=req.prompt)
            _notify_macos("Muse Hub 生图完成", f"任务已完成：{(req.prompt or '')[:40]}")
        except Exception as exc:  # noqa: BLE001
            extra_refusal = _refusal_task_fields(exc)
            store.update_task(tid, status="failed", error=str(exc),
                              **extra_refusal, **timing.finish())
            _record_api_call("/v1/images/tasks", req.model or "muse-image", False,
                             0.0, prompt_preview=req.prompt, error=str(exc))
            _notify_macos("Muse Hub 生图失败", str(exc)[:80])

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "thread_id": thread_id,
        "parent_task_id": pctx.get("parent_task_id") or None,
        "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@app.post("/v1/images/tasks")
def create_image_task(req: ImageRequest,
                      idempotency_key: str | None = Header(default=None), _=Depends(api_auth)):
    raw_refs, pctx = _apply_parent_to_image_req(req, _image_references(req))
    refs = _prepare_reference_images(raw_refs)
    return _queue_image(req, build_image_prompt(req, _reference_kinds(refs)), refs, idempotency_key, parent_ctx=pctx)


@app.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(api_auth)):
    task = store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@app.post("/v1/images/generations")
async def images_generations(req: ImageRequest, _=Depends(api_auth)):
    raw_refs, pctx = _apply_parent_to_image_req(req, _image_references(req))
    ref_images = await asyncio.to_thread(_prepare_reference_images, raw_refs)

    prompt = build_image_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images, parent_ctx=pctx)
    th = threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    t0 = time.monotonic()
    try:
        res, acc_id = await asyncio.to_thread(
            _run_generation, prompt, "image", timeout,
            reference_images=ref_images,
            preferred_account_id=pctx.get("account_id") or None)
    except MuseAuthError as exc:
        _record_api_call("/v1/images/generations", req.model or "muse-image", False,
                         time.monotonic() - t0, prompt_preview=req.prompt, error=str(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        _record_api_call("/v1/images/generations", req.model or "muse-image", False,
                         time.monotonic() - t0, prompt_preview=req.prompt, error=str(exc))
        raise HTTPException(502, str(exc)) from exc
    elapsed = round(time.monotonic() - t0, 2)
    _record_api_call("/v1/images/generations", req.model or "muse-image", True,
                     elapsed, account_id=acc_id, prompt_preview=req.prompt)
    tid = ""
    ver_num = 1
    try:
        t = store.create_task("image", req.prompt)
        tid = t["id"]
        u = media_url(res["filename"])
        ver = threads.append_media_version(
            thread_id, task_id=tid, kind="image",
            filename=res["filename"], url=u, prompt=req.prompt,
            parent_task_id=pctx.get("parent_task_id") or None,
            edit_mode=("edit" if ref_images else "create"),
            aspect_ratio=req.aspect_ratio or req.size or "",
            account_id=acc_id or "",
        )
        ver_num = ver["version"]
        store.update_task(
            tid, status="completed", progress=100, account=acc_id,
            thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
            version=ver_num, elapsed=elapsed, size=req.size,
            response_format=req.response_format, api_prompt=prompt, url=u,
            result={**{k: res[k] for k in ("filename", "size", "kind")},
                    "url": u, "thread_id": thread_id, "version": ver_num},
        )
    except Exception:  # noqa: BLE001
        pass
    out = _image_response(req, res)
    out["task_id"] = tid
    out["thread_id"] = thread_id
    out["version"] = ver_num
    return out


@app.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(api_auth)):
    """OpenAI 兼容的图生图/图像编辑接口，兼容 multipart/form-data 与 application/json。"""
    content_type = request.headers.get("content-type", "").lower()
    prompt = ""
    model = "muse-image"
    size = None
    aspect_ratio = None
    response_format = "url"
    timeout = None
    parent_task_id = None
    parent_media_in = None
    thread_id_in = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=MAX_REFERENCE_IMAGES, max_fields=20)
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        parent_task_id = form.get("parent_task_id")
        parent_media_in = form.get("parent_media")
        thread_id_in = form.get("thread_id")
        account_id_in = form.get("account_id")
        timeout_val = form.get("timeout")
        if timeout_val:
            try:
                timeout = int(timeout_val)
            except ValueError:
                pass
        # image 可重复提交；video / audio / file 同样可重复，按字段顺序排在 image 之后
        img_fields = [(name, value) for name in ("image", "image[]", "video", "audio", "file")
                      for value in form.getlist(name)]
        if len(img_fields) > MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
                ref_mime = ref_mime or "application/octet-stream"
                ref_image_data.append(
                    f"data:{ref_mime};base64,{base64.b64encode(content).decode('ascii')}")
            elif isinstance(img_field, str) and img_field.strip():
                ref_image_data.append(img_field.strip())
            else:
                raise HTTPException(400, f"{name}[{index}] 不是有效素材引用")
    else:
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "请求体必须是合法 JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "JSON 请求体必须是对象")
        async_mode = body.get("async", False)
        prompt = body.get("prompt") or ""
        model = body.get("model") or "muse-image"
        size = body.get("size")
        aspect_ratio = body.get("aspect_ratio")
        response_format = body.get("response_format") or "url"
        timeout = body.get("timeout")
        parent_task_id = body.get("parent_task_id")
        parent_media_in = body.get("parent_media")
        thread_id_in = body.get("thread_id")
        account_id_in = body.get("account_id")
        raw_images = body.get("images")
        if raw_images is not None and not isinstance(raw_images, list):
            raise HTTPException(400, "images 必须是数组")
        legacy = [body.get("reference_image"), body.get("image_url"), body.get("image")]
        ref_image_data = _reference_list(raw_images, legacy, "images", {
            name: body.get(name) for name in ("videos", "audios", "files")})

    if not prompt:
        prompt = "参考此图片并进行生图创作"

    try:
        req_obj = ImageRequest(
            prompt=prompt,
            model=model,
            size=size,
            aspect_ratio=aspect_ratio,
            response_format=response_format,
            timeout=timeout,
            images=ref_image_data,
            parent_task_id=parent_task_id,
            parent_media=parent_media_in,
            thread_id=thread_id_in,
            account_id=(str(account_id_in).strip() or None) if account_id_in else None,
            **{"async": async_mode}
        )
    except ValidationError as exc:
        raise HTTPException(422, f"请求参数校验失败: {exc.errors()[0].get('msg', '参数无效')}") from None
    raw_refs, pctx = _apply_parent_to_image_req(req_obj, ref_image_data)
    ref_image_data = await asyncio.to_thread(_prepare_reference_images, raw_refs)
    full_prompt = build_image_prompt(req_obj, _reference_kinds(ref_image_data))
    gen_timeout = timeout or CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data, parent_ctx=pctx)
    th = threads.ensure_thread(pctx.get("thread_id") or req_obj.thread_id, kind="media", title=prompt[:56])
    thread_id = th["id"]
    t0 = time.monotonic()
    try:
        res, acc_id = await asyncio.to_thread(
            _run_generation, full_prompt, "image", gen_timeout,
            reference_images=ref_image_data,
            preferred_account_id=pctx.get("account_id") or None)
    except MuseAuthError as exc:
        _record_api_call("/v1/images/edits", model, False, time.monotonic() - t0,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        _record_api_call("/v1/images/edits", model, False, time.monotonic() - t0,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(502, str(exc)) from exc
    elapsed = round(time.monotonic() - t0, 2)
    _record_api_call("/v1/images/edits", model, True, elapsed,
                     account_id=acc_id, prompt_preview=prompt)
    tid = ""
    ver_num = 1
    try:
        t = store.create_task("image", prompt)
        tid = t["id"]
        u = media_url(res["filename"])
        ver = threads.append_media_version(
            thread_id, task_id=tid, kind="image",
            filename=res["filename"], url=u, prompt=prompt,
            parent_task_id=pctx.get("parent_task_id") or None,
            edit_mode="edit",
            aspect_ratio=req_obj.aspect_ratio or size or "",
            account_id=acc_id or "",
        )
        ver_num = ver["version"]
        store.update_task(
            tid, status="completed", progress=100, account=acc_id,
            thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
            version=ver_num, elapsed=elapsed, size=size,
            response_format=response_format, api_prompt=full_prompt, url=u,
            result={**{k: res[k] for k in ("filename", "size", "kind")},
                    "url": u, "thread_id": thread_id, "version": ver_num},
        )
    except Exception:  # noqa: BLE001
        pass
    out = _image_response(req_obj, res)
    out["task_id"] = tid
    out["thread_id"] = thread_id
    out["version"] = ver_num
    return out


# ------------------------- 生视频（异步任务 · 支持原视频直改 / 尾帧续拍 / 自动成片拼接） -------------------------
@app.post("/v1/videos")
@app.post("/v1/videos/generations")
async def create_video(req: VideoRequest, _=Depends(api_auth)):
    pctx = _resolve_parent_media_context(req.parent_task_id, req.thread_id, parent_media=req.parent_media)
    edit_mode = (req.edit_mode or "auto").strip().lower()
    raw_refs = list(_video_references(req))
    parent_video_for_concat = ""
    extracted_frame_info = None

    if pctx["filename"]:
        if pctx["aspect_ratio"] and not req.aspect_ratio and not req.size:
            req.aspect_ratio = pctx["aspect_ratio"]
        if pctx["duration"] and not req.duration:
            req.duration = pctx["duration"]
        is_parent_video = pctx["kind"] == "video" or pctx["filename"].lower().endswith((".mp4", ".webm", ".mov"))
        if is_parent_video and edit_mode == "extend_last_frame":
            # 尾帧无缝续拍：本地离线提取上一版视频纯净无元数据尾帧 PNG，零上游额外探测
            try:
                extracted_frame_info = await asyncio.to_thread(
                    extract_video_frame, CFG.media_dir, CFG.data_dir, pctx["filename"], "last"
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"提取上一版视频尾帧失败: {exc}") from exc
            frame_ref = f"media://{extracted_frame_info['filename']}"
            raw_refs = [frame_ref] + [r for r in raw_refs if r != frame_ref][:MAX_REFERENCE_IMAGES - 1]
            parent_video_for_concat = pctx["filename"]
            prev_brief = (pctx["prompt"] or "").strip()[:160]
            cont_note = "以上传的尾帧画面为起始帧自然延续下一段动作与运镜，保持人物外观、光线与场景连贯"
            if prev_brief:
                cont_note += f"（前一段镜头：{prev_brief}）"
            req.extra = ((req.extra + "；") if req.extra else "") + cont_note
        elif is_parent_video and edit_mode in ("video_edit", "auto") and not raw_refs:
            # 原视频直改：自动去元数据剥离跨号关联标签后作为参考视频上传
            raw_refs = [f"media://{pctx['filename']}"]
            edit_mode = "video_edit"
            prev_brief = (pctx["prompt"] or "").strip()[:160]
            mod_note = "基于上传的原视频进行修改，尽量保留原有主体与构图节奏，重点按本次指令调整画面"
            if prev_brief:
                mod_note += f"（原视频内容：{prev_brief}）"
            req.extra = ((req.extra + "；") if req.extra else "") + mod_note
        elif not is_parent_video and not raw_refs:
            raw_refs = [f"media://{pctx['filename']}"]

    ref_images = await asyncio.to_thread(_prepare_reference_images, raw_refs)
    prompt = build_video_prompt(req, _reference_kinds(ref_images))
    timeout = req.timeout or CFG.video_timeout
    th = threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    with IMAGE_TASK_LOCK:
        active_vids = sum(
            t.get("kind") == "video" and t.get("status") in ("queued", "processing")
            for t in store.tasks_snapshot()
        )
        if active_vids >= 8:
            raise HTTPException(429, "视频生成队列已满（最多同时排队 8 个视频任务），请稍后重试")
        task = store.create_task("video", req.prompt)
    store.update_task(
        task["id"], api_prompt=prompt, queue_elapsed=0.0, progress=10,
        thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
        edit_mode=edit_mode,
        extracted_frame=(media_url(extracted_frame_info["filename"]) if extracted_frame_info else ""),
    )

    def worker():
        timing = TaskTiming(store, task["id"])
        def _on_acquired():
            timing.acquired()
            store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                store.update_task(task["id"], progress=p)
            res, acc_id = _run_generation(
                prompt, "video", timeout, on_progress=prog_cb,
                account_id=(req.account_id or None),
                reference_images=ref_images,
                preferred_account_id=(req.account_id or pctx.get("account_id") or None),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error,
            )
            vurl = media_url(res["filename"])
            merged_filename = ""
            merged_url = ""
            if req.auto_concat and parent_video_for_concat:
                try:
                    mres = concat_video_clips(CFG.media_dir, CFG.data_dir, [parent_video_for_concat, res["filename"]])
                    merged_filename = mres["filename"]
                    merged_url = media_url(merged_filename)
                except Exception as mexc:  # noqa: BLE001
                    log.warning("自动拼接续拍视频失败（保留单段结果）: %s", mexc)

            ver = threads.append_media_version(
                thread_id, task_id=task["id"], kind="video",
                filename=res["filename"], url=vurl, prompt=req.prompt,
                parent_task_id=pctx.get("parent_task_id") or None,
                edit_mode=edit_mode,
                aspect_ratio=req.aspect_ratio or req.size or "",
                duration=req.duration,
                account_id=acc_id or "",
                merged_filename=merged_filename,
                merged_url=merged_url,
            )
            fin = timing.finish()
            result_obj = {
                "url": vurl,
                "filename": res["filename"],
                "bytes": res["size"],
                "kind": res["kind"],
                "thread_id": thread_id,
                "version": ver["version"],
                "edit_mode": edit_mode,
            }
            if merged_url:
                result_obj["merged_url"] = merged_url
                result_obj["merged_filename"] = merged_filename
            store.update_task(task["id"], status="completed", progress=100, account=acc_id,
                              thread_id=thread_id, version=ver["version"],
                              **fin,
                              url=vurl,
                              merged_url=merged_url or None,
                              video={"url": vurl, **({"merged_url": merged_url} if merged_url else {})},
                              result=result_obj)
            _record_api_call("/v1/videos", req.model or "muse-video", True,
                             float(fin.get("elapsed") or 0.0),
                             account_id=acc_id, prompt_preview=req.prompt)
            _notify_macos("Muse Hub 视频生成完成", f"视频已入媒体库：{(req.prompt or '')[:40]}")
        except Exception as exc:  # noqa: BLE001
            fin = timing.finish()
            extra_refusal = _refusal_task_fields(exc)
            store.update_task(task["id"], status="failed",
                              **extra_refusal, **fin, error=str(exc))
            _record_api_call("/v1/videos", req.model or "muse-video", False,
                             float(fin.get("elapsed") or 0.0),
                             prompt_preview=req.prompt, error=str(exc))
            _notify_macos("Muse Hub 视频生成失败", str(exc)[:80])

    threading.Thread(target=worker, daemon=True).start()
    return {"id": task["id"], "task_id": task["id"], "thread_id": thread_id,
            "parent_task_id": pctx.get("parent_task_id") or None,
            "edit_mode": edit_mode,
            "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@app.get("/v1/videos/{task_id}")
@app.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(api_auth)):
    t = store.get_task(task_id)
    if not t:
        raise HTTPException(404, "task 不存在")
    out = dict(t)
    status = out.get("status")
    if status in ("succeeded", "success", "done"):
        out["status"] = "completed"
    if out.get("status") == "completed":
        out["progress"] = 100
    elif out.get("status") == "processing":
        # Progress reports observed milestones only; Muse exposes no percentage.
        out["progress"] = max(out.get("progress", 0) or 0, 15)
    vurl = out.get("url")
    if not vurl and isinstance(out.get("result"), dict):
        vurl = out["result"].get("url")
    if vurl:
        out["url"] = vurl
        if "video" not in out:
            out["video"] = {"url": vurl}
    return out


# ------------------------- 对话（OpenAI 兼容） -------------------------
def _sse(obj: dict) -> str:
    return "data: " + json.dumps(obj, ensure_ascii=False) + "\n\n"


def _chat_chunk(cid: str, created: int, model: str, delta: dict,
                finish: str | None = None) -> dict:
    return {"id": cid, "object": "chat.completion.chunk", "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def _want_usage(stream_options) -> bool:
    """下游（LangChain、部分 SDK / 智能体框架）会带
    `stream_options.include_usage=true`，要求在 [DONE] 之前补一个
    `choices: []` + `usage` 的分片。不发的话少数框架会一直等 usage 而卡住。"""
    if isinstance(stream_options, dict):
        return bool(stream_options.get("include_usage"))
    return False


_CJK_CHARS = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}


def estimate_tokens(text: str | None) -> int:
    """粗估 token：CJK 字符每字 1 个，其余每 4 个字符 1 个（向上取整）。不是真实计量。"""
    if not text:
        return 0
    cjk = len(_CJK_CHARS.findall(text))
    return cjk + -(-(len(text) - cjk) // 4)


def _chat_usage(prompt: str, completion: str) -> dict:
    """MUSE2API_ESTIMATE_USAGE=1 时返回估算用量，否则保持原来的全 0。"""
    if not CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if CFG.estimate_usage:
        out["X-Muse2api-Usage"] = "estimated"
    return out


def _pace_text(text: str, chunk_size: int = 2, delay: float = 0.0):
    """把大块文本平滑切分为流式输出；默认零人为延迟，避免长回复被人为拉长十几秒。"""
    if not text:
        return
    if len(text) <= 3 or delay <= 0:
        yield text
        return
    for i in range(0, len(text), chunk_size):
        yield text[i:i + chunk_size]
        if i + chunk_size < len(text):
            time.sleep(delay)


_SSE_HEADERS = {
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}


def _extract_chat_references(messages: list[ChatMessage], max_refs: int = 3) -> list[str]:
    """从 OpenAI messages 多模态 content 中提取真实图片/视频附件引用（取最近 max_refs 个不重复项）。"""
    found: list[str] = []
    seen: set[str] = set()
    for m in reversed(messages or []):
        c = m.content
        if not isinstance(c, list):
            continue
        for item in reversed(c):
            if not isinstance(item, dict):
                continue
            t = str(item.get("type") or "").lower()
            ref = None
            if t in ("image_url", "input_image"):
                v = item.get("image_url") or item.get("url")
                ref = v.get("url") if isinstance(v, dict) else (v if isinstance(v, str) else None)
            elif t in ("video_url", "input_video"):
                v = item.get("video_url") or item.get("url")
                ref = v.get("url") if isinstance(v, dict) else (v if isinstance(v, str) else None)
            if isinstance(ref, str) and ref.strip() and ref.strip() not in seen:
                seen.add(ref.strip())
                found.append(ref.strip())
                if len(found) >= max_refs:
                    break
        if len(found) >= max_refs:
            break
    found.reverse()
    return found


def _prepare_chat_thread_context(
    request: Request | None,
    messages: list[ChatMessage],
    fallback_prompt: str,
    req_thread_id: str | None,
    previous_response_id: str | None,
) -> dict:
    """统一处理多轮对话续接与跨账号接力胶囊：
    - 支持「客户端每次传全量历史」与「只传最新一句 + X-Thread-Id / previous_response_id」双模式；
    - 超过 8 轮自动滚动摘要压缩，采用自然人类语境，零机械模板特征；
    - 自动提取多模态 image_url / media:// 附件并附带跨号去元数据清洗。
    """
    hdr_tid = ""
    if request is not None:
        hdr_tid = (request.headers.get("x-thread-id") or request.headers.get("x-conversation-id") or "").strip()
    raw_tid = (req_thread_id or hdr_tid or "").strip()
    resolved_tid = threads.resolve_thread_id(
        thread_id=raw_tid or None,
        previous_response_id=previous_response_id,
    )
    existing_th = threads.get(resolved_tid) if resolved_tid else None

    sys_texts: list[str] = []
    in_turns: list[dict] = []
    for m in (messages or []):
        role = (m.role or "").strip().lower()
        txt = _content_text(m.content).strip()
        if role == "tool":
            if txt:
                in_turns.append({"role": "user", "text": "工具返回结果：\n" + txt})
            continue
        if not txt:
            if role == "assistant" and m.tool_calls:
                in_turns.append({"role": "assistant", "text": json.dumps(m.tool_calls, ensure_ascii=False)[:600]})
            continue
        if role in ("system", "developer"):
            sys_texts.append(txt)
        else:
            in_turns.append({"role": role, "text": txt})

    if not in_turns and (fallback_prompt or "").strip():
        in_turns.append({"role": "user", "text": fallback_prompt.strip()})

    latest_user_text = ""
    for t in reversed(in_turns):
        if t.get("role") == "user" and t.get("text"):
            latest_user_text = t["text"]
            break

    summary = ""
    merged_turns: list[dict] = []
    if existing_th and len(in_turns) == 1 and in_turns[0].get("role") == "user":
        # 增量模式：客户端只传了最新一条 + thread_id / previous_response_id，自动拼接持久化前文胶囊
        summary = existing_th.get("summary") or ""
        merged_turns = list(existing_th.get("turns") or [])[-8:] + in_turns
    else:
        # 全量模式：客户端传了完整历史；超过 10 轮自动压缩早期轮次防爆窗
        if len(in_turns) > 10:
            from thread_store import _compress_older_turns
            summary = _compress_older_turns(in_turns[:-8])
            merged_turns = in_turns[-8:]
        else:
            merged_turns = in_turns

    prompt = build_natural_chat_prompt(
        system_texts=sys_texts,
        summary=summary,
        recent_turns=merged_turns,
    ) or (fallback_prompt or "").strip()

    raw_refs = _extract_chat_references(messages, max_refs=3)
    # 若本轮未显式传图但续接的是带近期图/视频产物的会话且用户提及“上一张/刚才/这个”，自动携带最近 1 个本地产物
    if not raw_refs and existing_th:
        vers = existing_th.get("media_versions") or []
        if vers and any(k in latest_user_text for k in ("刚才", "上一张", "上一段", "这张", "这段", "原图", "原视频", "继续改", "修改")):
            last_fn = vers[-1].get("filename")
            if last_fn:
                raw_refs = [f"media://{last_fn}"]

    th = threads.ensure_thread(
        resolved_tid or raw_tid or None,
        kind="chat",
        title=(latest_user_text or prompt)[:56],
    )
    return {
        "thread_id": th["id"],
        "prev_account_id": (existing_th or th).get("last_account_id") or "",
        "prompt": prompt,
        "latest_user_text": latest_user_text or prompt,
        "raw_refs": raw_refs,
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: Response = None, request: Request = None, _=Depends(api_auth)):
    """OpenAI 兼容的对话接口 —— 支持跨账号持久化续接（X-Thread-Id / previous_response_id）与多模态图片附件。"""
    tctx = _prepare_chat_thread_context(
        request, req.messages, req.prompt or "", req.thread_id, req.previous_response_id,
    )
    prompt = tctx["prompt"]
    if not prompt:
        raise HTTPException(400, "messages 为空")

    chat_refs: list[str] = []
    if tctx["raw_refs"]:
        chat_refs = await asyncio.to_thread(_prepare_reference_images, tctx["raw_refs"])

    # 工具调用协议默认不注入 —— 实测 muse.ai 的助手会明确拒绝输出"伪工具调用"，
    # 注入反而污染正常回答；详见 config.py 的 tool_protocol 注释。
    tool_note = build_tools_prompt(req.tools) if CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    browser_excluded = _browser_mutex_excluded_ids()
    excluded = browser_excluded | ACCOUNT_POOL.busy_snapshot()
    locked_id = store.active_account_id()
    session_key = _derive_chat_session_key(request, req) or f"thr:{tctx['thread_id']}"
    prev_aid = tctx["prev_account_id"] or _get_sticky_account(session_key)
    sticky_aid = prev_aid
    if sticky_aid and sticky_aid in excluded:
        sticky_aid = None
    acc = store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
        sticky_id=sticky_aid,
    )
    # 若所有可用号均处于繁忙中，退回仅排除可见窗口号，交由 ACCOUNT_POOL.acquire 正常排队
    if not acc:
        acc = store.pick_account(
            preferred_id=(locked_id if locked_id and locked_id not in browser_excluded else None),
            rotate=not bool(locked_id and locked_id not in browser_excluded),
            exclude_ids=browser_excluded,
            record_use=False,
            for_api=True,
            sticky_id=None,
        )
    if not acc:
        _check_low_pool_alert()
        raise HTTPException(400, "没有可用于 API 的空闲账号（可能正打开独立窗口、处于冷却或设为仅手工自用）")
    acc_switched = bool(prev_aid and prev_aid != acc["id"])
    if acc_switched:
        await asyncio.to_thread(_apply_cross_account_jitter, prev_aid, acc["id"])
    await asyncio.to_thread(_apply_human_pace, acc["id"])

    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id = acc["id"]
    used_acc_ref = [acc_id]
    cookies = acc["cookies"]
    expires = acc.get("cookies_exp")
    thread_id = tctx["thread_id"]
    extra_hdrs = {
        "X-Muse-Thread-Id": thread_id,
        "X-Muse-Account-Switched": "1" if acc_switched else "0",
    }

    def tool_call_deltas(calls: list[dict]) -> list[list[dict]]:
        """按 OpenAI 习惯分两片发：先 id/name，再 arguments 全文。"""
        head = [{"index": i, "id": c["id"], "type": "function",
                 "function": {"name": c["function"]["name"], "arguments": ""}}
                for i, c in enumerate(calls)]
        body = [{"index": i, "function": {"arguments": c["function"]["arguments"]}}
                for i, c in enumerate(calls)]
        return [head, body]

    if req.stream:
        t0_stream = time.monotonic()
        def sync_stream():
            try:
                # 握手建立瞬间立即发送 role: assistant 首包，让下游客户端秒级捕获光标
                yield _sse(_chat_chunk(cid, created, model, {"role": "assistant"}))

                raw_out: list[str] = []

                def _tee(gen):
                    for piece in gen:
                        raw_out.append(piece)
                        yield piece

                stream_gen = _tee(safe_chat_stream(
                    cookies, prompt, expires, timeout,
                    account_id=acc_id, used_account_ref=used_acc_ref,
                    reference_images=chat_refs or None,
                ))
                if not tool_note:
                    for chunk in stream_gen:
                        for piece in _pace_text(chunk):
                            yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                    yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                else:
                    buf, mode = "", None
                    for chunk in stream_gen:
                        if mode == "text":
                            for piece in _pace_text(chunk):
                                yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            continue
                        buf += chunk
                        if mode is None:
                            head = buf.lstrip()
                            if len(head) >= 2:
                                if head[0] in "{[" or head.startswith("```"):
                                    mode = "maybe_tool"
                                else:
                                    mode = "text"
                                    for piece in _pace_text(buf):
                                        yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                                    buf = ""
                    if mode == "text":
                        yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                    else:
                        calls, rest = parse_tool_calls(buf)
                        if calls:
                            if rest:
                                for piece in _pace_text(rest):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            for piece in tool_call_deltas(calls):
                                yield _sse(_chat_chunk(cid, created, model, {"tool_calls": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="tool_calls"))
                        else:
                            if buf:
                                for piece in _pace_text(buf):
                                    yield _sse(_chat_chunk(cid, created, model, {"content": piece}))
                            yield _sse(_chat_chunk(cid, created, model, {}, finish="stop"))
                full_reply = "".join(raw_out)
                if _want_usage(req.stream_options):
                    yield _sse({"id": cid, "object": "chat.completion.chunk",
                                "created": created, "model": model,
                                "choices": [],
                                "usage": _chat_usage(prompt, full_reply)})
                yield "data: [DONE]\n\n"
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                store.mark(final_aid, True, "")
                store.record_api_success(final_aid)
                _set_sticky_account(session_key, final_aid)
                threads.record_chat_exchange(
                    thread_id,
                    user_text=tctx["latest_user_text"],
                    assistant_text=full_reply,
                    account_id=final_aid,
                    response_id=cid,
                )
                _record_api_call("/v1/chat/completions", model, True,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt)
            except MuseAuthError as exc:
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                store.mark(final_aid, False, str(exc))
                store.record_api_failure(final_aid, str(exc), force_cooldown=True)
                _record_api_call("/v1/chat/completions", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                _send_alert(
                    "Muse Hub 账号会话失效",
                    f"账号 {_account_label_for(final_aid)} 在 API 调用时会话失效并进入冷却：{str(exc)[:120]}",
                    dedup_key=f"auth_err:{final_aid}",
                )
                _check_low_pool_alert()
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                store.mark(final_aid, True, f"助手超时: {str(exc)[:60]}")
                triggered = store.record_api_failure(final_aid, str(exc), force_cooldown=False)
                _record_api_call("/v1/chat/completions", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                if triggered:
                    _send_alert(
                        "Muse Hub 账号触发风控冷却",
                        f"账号 {_account_label_for(final_aid)} 连续异常已自动熔断冷却：{str(exc)[:120]}",
                        dedup_key=f"cooldown:{final_aid}",
                    )
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"内部错误: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, **extra_hdrs}))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout,
            account_id=acc_id, used_account_ref=used_acc_ref,
            reference_images=chat_refs or None,
        ))

    t0_chat = time.monotonic()
    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        store.record_api_failure(final_aid, str(exc), force_cooldown=True)
        _record_api_call("/v1/chat/completions", model, False,
                         time.monotonic() - t0_chat, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        _send_alert(
            "Muse Hub 账号会话失效",
            f"账号 {_account_label_for(final_aid)} 在 API 调用时会话失效：{str(exc)[:120]}",
            dedup_key=f"auth_err:{final_aid}",
        )
        _check_low_pool_alert()
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        triggered = store.record_api_failure(final_aid, str(exc), force_cooldown=False)
        _record_api_call("/v1/chat/completions", model, False,
                         time.monotonic() - t0_chat, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        if triggered:
            _send_alert(
                "Muse Hub 账号触发风控冷却",
                f"账号 {_account_label_for(final_aid)} 连续异常已自动熔断冷却：{str(exc)[:120]}",
                dedup_key=f"cooldown:{final_aid}",
            )
        raise HTTPException(502, str(exc))
    final_aid = used_acc_ref[0] if used_acc_ref else acc_id
    store.record_api_success(final_aid)
    _set_sticky_account(session_key, final_aid)
    threads.record_chat_exchange(
        thread_id,
        user_text=tctx["latest_user_text"],
        assistant_text=text,
        account_id=final_aid,
        response_id=cid,
    )
    _record_api_call("/v1/chat/completions", model, True,
                     time.monotonic() - t0_chat, account_id=final_aid,
                     prompt_preview=prompt)

    usage = _chat_usage(prompt, text)
    if response is not None:
        response.headers.update(_usage_headers(extra_hdrs))
    if tool_note:
        calls, rest = parse_tool_calls(text)
        if calls:
            return {"id": cid, "object": "chat.completion", "created": created,
                    "model": model, "thread_id": thread_id,
                    "choices": [{"index": 0, "finish_reason": "tool_calls",
                                 "message": {"role": "assistant",
                                             "content": rest or None,
                                             "tool_calls": calls}}],
                    "usage": usage}
    return {"id": cid, "object": "chat.completion", "created": created,
            "model": model, "thread_id": thread_id,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
            "usage": usage}


def _responses_messages(req: ResponsesRequest) -> list[ChatMessage]:
    """把 Responses API 的 instructions / input 归一成 messages。"""
    msgs: list[ChatMessage] = []
    if req.instructions:
        msgs.append(ChatMessage(role="system", content=req.instructions))
    inp = req.input
    if isinstance(inp, str):
        msgs.append(ChatMessage(role="user", content=inp))
        return msgs
    if isinstance(inp, list):
        for item in inp:
            if isinstance(item, str):
                msgs.append(ChatMessage(role="user", content=item))
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if item.get("role"):                      # message 形态
                msgs.append(ChatMessage(role=item["role"],
                                        content=item.get("content")))
            elif itype == "input_text":
                msgs.append(ChatMessage(role="user", content=item.get("text")))
            elif itype in ("input_image", "image_url", "input_video", "video_url"):
                msgs.append(ChatMessage(role="user", content=[item]))
            elif itype == "function_call_output":
                msgs.append(ChatMessage(role="user", content="【工具执行结果】\n"
                                        + str(item.get("output") or "")))
            elif itype == "function_call":
                msgs.append(ChatMessage(role="assistant", content="【请求调用工具】"
                                        + str(item.get("name") or "")))
    return msgs


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: Response = None, request: Request = None, _=Depends(api_auth)):
    """OpenAI Responses API —— 支持 previous_response_id / X-Thread-Id 跨账号持久化续接与多模态附件。"""
    resp_msgs = _responses_messages(req)
    tctx = _prepare_chat_thread_context(
        request, resp_msgs, "", req.thread_id, req.previous_response_id,
    )
    prompt = tctx["prompt"]
    if not prompt:
        raise HTTPException(400, "input 为空")

    chat_refs: list[str] = []
    if tctx["raw_refs"]:
        chat_refs = await asyncio.to_thread(_prepare_reference_images, tctx["raw_refs"])

    model = resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or CFG.chat_timeout)
    browser_excluded = _browser_mutex_excluded_ids()
    excluded = browser_excluded | ACCOUNT_POOL.busy_snapshot()
    locked_id = store.active_account_id()
    thread_id = tctx["thread_id"]
    prev_aid = tctx["prev_account_id"] or _get_sticky_account(f"thr:{thread_id}")
    sticky_aid = prev_aid if (prev_aid and prev_aid not in excluded) else None
    acc = store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
        sticky_id=sticky_aid,
    )
    if not acc:
        acc = store.pick_account(
            preferred_id=(locked_id if locked_id and locked_id not in browser_excluded else None),
            rotate=not bool(locked_id and locked_id not in browser_excluded),
            exclude_ids=browser_excluded,
            record_use=False,
            for_api=True,
            sticky_id=None,
        )
    if not acc:
        raise HTTPException(400, "没有可用于 API 的空闲账号（可能正打开独立窗口、处于冷却或设为仅手工自用）")
    acc_switched = bool(prev_aid and prev_aid != acc["id"])
    if acc_switched:
        await asyncio.to_thread(_apply_cross_account_jitter, prev_aid, acc["id"])
    await asyncio.to_thread(_apply_human_pace, acc["id"])

    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:24]
    created = int(time.time())
    acc_id, cookies, expires = acc["id"], acc["cookies"], acc.get("cookies_exp")
    used_acc_ref = [acc_id]
    extra_hdrs = {
        "X-Muse-Thread-Id": thread_id,
        "X-Muse-Account-Switched": "1" if acc_switched else "0",
    }

    def envelope(status: str, text: str = "") -> dict:
        done = status == "completed"
        u = _chat_usage(prompt, text) if done else _ZERO_USAGE
        return {"id": rid, "object": "response", "created_at": created,
                "status": status, "model": model, "thread_id": thread_id,
                "output": [{"type": "message", "id": mid, "role": "assistant",
                            "status": "completed" if done else "in_progress",
                            "content": ([{"type": "output_text", "text": text,
                                          "annotations": []}] if text else [])}],
                "usage": {"input_tokens": u["prompt_tokens"],
                          "output_tokens": u["completion_tokens"],
                          "total_tokens": u["total_tokens"]}}

    if req.stream:
        t0_stream = time.monotonic()
        def sync_stream():
            try:
                yield _sse_event("response.created", {
                    "type": "response.created",
                    "response": envelope("in_progress")})
                yield _sse_event("response.output_item.added", {
                    "type": "response.output_item.added", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []}})
                yield _sse_event("response.content_part.added", {
                    "type": "response.content_part.added", "item_id": mid,
                    "output_index": 0, "content_index": 0,
                    "part": {"type": "output_text", "text": "",
                             "annotations": []}})
                full = ""
                for chunk in safe_chat_stream(
                    cookies, prompt, expires, timeout,
                    account_id=acc_id, used_account_ref=used_acc_ref,
                    reference_images=chat_refs or None,
                ):
                    full += chunk
                    yield _sse_event("response.output_text.delta", {
                        "type": "response.output_text.delta", "item_id": mid,
                        "output_index": 0, "content_index": 0, "delta": chunk})
                yield _sse_event("response.output_text.done", {
                    "type": "response.output_text.done", "item_id": mid,
                    "output_index": 0, "content_index": 0, "text": full})
                yield _sse_event("response.output_item.done", {
                    "type": "response.output_item.done", "output_index": 0,
                    "item": {"id": mid, "type": "message", "role": "assistant",
                             "status": "completed",
                             "content": [{"type": "output_text", "text": full,
                                          "annotations": []}]}})
                yield _sse_event("response.completed", {
                    "type": "response.completed",
                    "response": envelope("completed", full)})
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                store.record_api_success(final_aid)
                _set_sticky_account(f"thr:{thread_id}", final_aid)
                threads.record_chat_exchange(
                    thread_id,
                    user_text=tctx["latest_user_text"],
                    assistant_text=full,
                    account_id=final_aid,
                    response_id=rid,
                )
                _record_api_call("/v1/responses", model, True,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt)
            except Exception as exc:  # noqa: BLE001
                log.warning("responses 流式失败: %s", exc)
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                store.record_api_failure(final_aid, str(exc), force_cooldown=isinstance(exc, MuseAuthError))
                _record_api_call("/v1/responses", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, **extra_hdrs}))

    def run() -> str:
        return "".join(safe_chat_stream(
            cookies, prompt, expires, timeout,
            account_id=acc_id, used_account_ref=used_acc_ref,
            reference_images=chat_refs or None,
        ))

    t0_resp = time.monotonic()
    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        store.record_api_failure(final_aid, str(exc), force_cooldown=True)
        _record_api_call("/v1/responses", model, False,
                         time.monotonic() - t0_resp, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        store.record_api_failure(final_aid, str(exc), force_cooldown=False)
        _record_api_call("/v1/responses", model, False,
                         time.monotonic() - t0_resp, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(502, str(exc))
    final_aid = used_acc_ref[0] if used_acc_ref else acc_id
    store.record_api_success(final_aid)
    _set_sticky_account(f"thr:{thread_id}", final_aid)
    threads.record_chat_exchange(
        thread_id,
        user_text=tctx["latest_user_text"],
        assistant_text=text,
        account_id=final_aid,
        response_id=rid,
    )
    _record_api_call("/v1/responses", model, True,
                     time.monotonic() - t0_resp, account_id=final_aid,
                     prompt_preview=prompt)

    if response is not None:
        response.headers.update(_usage_headers(extra_hdrs))
    return envelope("completed", text)


@app.get("/v1/media/{name}")
def get_media(name: str):
    p, _ = resolve_safe_media_path(f"media://{name}", CFG.media_dir)
    if not p:
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, headers={"X-Content-Type-Options": "nosniff"})


@app.get("/admin/generation-queue")
def get_generation_queue(_=Depends(auth)):
    return QUEUE_POLICY.settings()

@app.put("/admin/generation-queue")
def save_generation_queue(req: QueueSettings, _=Depends(auth)):
    QUEUE_POLICY.save(req)
    return QUEUE_POLICY.settings()

@app.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(CFG.media_dir, os.path.join(CFG.data_dir, "thumbnails"), name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except FileNotFoundError:
        raise HTTPException(404, "文件不存在")
    except ThumbnailUnavailable:
        raise HTTPException(503, "视频缩略图暂不可用")
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})


def _clear_media_thumbnail(name: str):
    try:
        clear_thumbnail(os.path.join(CFG.data_dir, "thumbnails"), name)
    except OSError:
        log.warning("Could not remove cached thumbnail for %s", name)


# ------------------------- 多方式导入与备份 -------------------------
def _detect_format(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return "空"
    if _parse_backup_accounts(t) is not None:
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


@app.post("/admin/import/preview")
def import_preview(payload: dict = Body(...), _=Depends(auth)):
    text = payload.get("content") or ""
    mode = (payload.get("mode") or "auto").strip()
    entries: list[dict] = []
    backup_items = _parse_backup_accounts(text) if mode != "batch" else None
    if backup_items:
        for it in backup_items:
            cookies = {str(k): str(v) for k, v in (it.get("cookies") or {}).items() if v}
            entries.append({"label": it.get("label") or "", "cookies": cookies,
                            "expires": it.get("cookies_exp") or {},
                            "missing": _essential_missing(cookies)})
    elif mode == "batch":
        for label, cookies in parse_batch(text):
            entries.append({"label": label, "cookies": cookies,
                            "expires": {}, "missing": _essential_missing(cookies)})
    else:
        cookies, exps = parse_any_format(text)
        if cookies:
            entries.append({"label": payload.get("label") or "", "cookies": cookies,
                            "expires": exps, "missing": _essential_missing(cookies)})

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
        for a in store.accounts:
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
        acc = store.add_account(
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
                log.warning("导入账号 %s 跳过非法代理地址 %r: %s", acc["id"], raw_proxy.get("server"), exc)
        if isinstance(extra.get("quota"), dict) and extra["quota"].get("found"):
            upd["quota"] = extra["quota"]
        if isinstance(extra.get("invite"), dict) and extra["invite"].get("found"):
            upd["invite"] = extra["invite"]
        if upd:
            acc = store.update_account(acc["id"], **upd) or acc
        if sig:
            existing_sess.add(sig)
        if em:
            existing_emails.add(em)
        missing = _essential_missing(cookies) if cookies else []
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


@app.post("/admin/import")
def import_accounts(payload: dict = Body(...), _=Depends(auth)):
    text = payload.get("content") or ""
    mode = (payload.get("mode") or "auto").strip()
    skip_existing = payload.get("skip_existing", True)
    entries: list[tuple[str, dict, dict, dict]] = []
    backup_items = _parse_backup_accounts(text) if mode != "batch" else None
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
        for label, cookies in parse_batch(text):
            entries.append((label, cookies, {}, {}))
    else:
        cookies, exps = parse_any_format(text)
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


@app.post("/admin/import/files")
async def import_files(request: Request, _=Depends(auth)):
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
            backup_items = _parse_backup_accounts(text) if mode != "batch" else None
            if backup_items:
                for it in backup_items:
                    cookies = {str(k): str(v) for k, v in (it.get("cookies") or {}).items() if v}
                    entries.append(((it.get("label") or "").strip(), cookies, it.get("cookies_exp") or {},
                                    {k: it.get(k) for k in _BACKUP_EXTRA_KEYS}))
            elif mode == "batch":
                for label, cookies in parse_batch(text):
                    entries.append((label or filename.rsplit(".", 1)[0], cookies, {}, {}))
            else:
                cookies, exps = parse_any_format(text)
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


@app.post("/admin/import/legacy")
def import_legacy_accounts(payload: dict = Body(default={}), _=Depends(auth)):
    """只读导入本机/外置盘已有 muse2api/Muse Cockpit 账号（按 hatch_sess 去重）。"""
    req_path = (payload.get("path") or "").strip() if isinstance(payload, dict) else ""
    sources = _discover_legacy_sources()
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


@app.get("/admin/export")
def export_accounts(_=Depends(auth)):
    items = []
    for a in store.accounts:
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
    return Response(
        content=body,
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="muse-accounts-export.json"'},
    )


# ------------------------- 管理：总览 -------------------------
@app.get("/admin/status")
async def admin_status(request: Request, sync: bool = False, _=Depends(auth)):
    if sync:
        cfg = store.get_setting("remote_sync", {}) or {}
        last_at = int(cfg.get("last_sync_at") or 0)
        if cfg.get("auto_sync") and (cfg.get("remote_url") or "").strip() and (time.time() - last_at >= 8):
            try:
                await asyncio.to_thread(_run_auto_sync_once)
            except Exception:
                pass
    base = _public_base()
    payload = {
        "accounts": store.list_accounts(),
        "stats": store.stats(),
        "active_account_id": store.active_account_id(),
        "open_browsers": profiles.list_open_browsers(),
        "gui_available": has_gui_environment(),
        "conservative_mode": CFG.conservative_mode,
        "legacy_sources": _discover_legacy_sources(),
        "generation_queue": QUEUE_POLICY.settings(),
        "tasks": store.list_tasks(20),
        "media_count": sum(
            1 for n in os.listdir(CFG.media_dir)
            if not n.startswith(".") and os.path.isfile(os.path.join(CFG.media_dir, n))
        ) if os.path.isdir(CFG.media_dir) else 0,
        "browser_running": bool(engine.proc and engine.proc.poll() is None),
        "native_protocol_available": NATIVE_PROTOCOL_AVAILABLE,
        "essential_cookies": list(ESSENTIAL_COOKIES),
        "base_url": f"{base}/v1" if base else "",
        "config": {"site": CFG.site_url, "cdp_port": CFG.cdp_port,
                   "image_timeout": CFG.image_timeout,
                   "video_timeout": CFG.video_timeout,
                   "host": CFG.host, "port": CFG.port,
                   "public_base": base},
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = f'W/"{hashlib.sha1(raw).hexdigest()[:16]}"'
    inm = (request.headers.get("if-none-match") or "").strip()
    if inm and inm == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(
        content=raw,
        media_type="application/json",
        headers={"ETag": etag, "Cache-Control": "no-cache"},
    )


# ------------------------- 管理：账号池 -------------------------
@app.get("/admin/accounts")
def list_accounts(_=Depends(auth)):
    return {"accounts": store.list_accounts(), "stats": store.stats()}


@app.post("/admin/accounts")
def add_account(req: AccountRequest, _=Depends(auth)):
    proxy = req.proxy.configuration() if req.proxy else None
    added: list[dict] = []
    seen: list[dict] = []          # 本次导入的所有 cookie，用来检查核心项是否齐全

    if req.batch:
        for label, cookies in parse_batch(req.batch):
            acc = store.add_account(cookies, label)
            seen.append(cookies)
            added.append({"id": acc["id"], "label": acc["label"],
                          "cookie_count": len(cookies),
                          "expires_at": acc.get("expires_at")})

    cookies = dict(req.cookies)
    meta_ck = dict(req.meta_cookies or {})
    if req.cookie_header:
        cookies.update(parse_cookie_text(req.cookie_header))
        extracted_meta = extract_meta_cookies_from_text(req.cookie_header)
        if extracted_meta:
            meta_ck.update(extracted_meta)
    # 若直接把 c_user/xs 混进了 cookies dict，分离到 meta_ck 供邮箱识别，不把 .meta.com 敏感 Cookie 留在 muse.ai 会话里
    if cookies.get("c_user") and cookies.get("xs"):
        has_muse_ck = any(k in cookies for k in ESSENTIAL_COOKIES) or any(k.startswith("hatch_") for k in cookies)
        for mk in ("c_user", "xs", "datr", "sb", "fr"):
            if cookies.get(mk):
                if mk not in meta_ck:
                    meta_ck[mk] = cookies[mk]
                if has_muse_ck:
                    cookies.pop(mk, None)

    detected_email = None
    if cookies:
        acc = store.add_account(cookies, req.label, cookies_exp=req.expires,
                                remark=req.remark, color=req.color)
        seen.append(cookies)
        if proxy:
            store.update_account(acc["id"], proxy=proxy)
        # 仅在账号尚未记录邮箱且携带 .meta.com 或 hatch_sess 登录态时尝试轻量自动识别真实邮箱
        if not (acc.get("email") or "").strip() and (meta_ck or cookies.get("hatch_sess")):
            try:
                eff_p = _resolve_effective_proxy(store.get_account(acc["id"]))
                detected_email = fetch_meta_email_http(meta_ck, muse_cookies=cookies, proxy=eff_p, timeout=7.0)
                if detected_email:
                    upd = {"email": detected_email}
                    # 若用户未手动起标签，用真实邮箱作显示标签
                    if not (req.label or "").strip():
                        upd["label"] = detected_email
                    acc = store.update_account(acc["id"], **upd) or acc
            except Exception as exc:  # noqa: BLE001
                log.debug("自动识别账号邮箱跳过: %s", type(exc).__name__)
        added.append({"id": acc["id"], "label": acc["label"],
                      "email": acc.get("email") or "",
                      "cookie_count": len(cookies),
                      "expires_at": acc.get("expires_at")})

    if not added:
        raise HTTPException(400, "未解析到任何 cookie，请检查格式")

    if proxy:
        for account in added:
            if not (store.get_account(account["id"]) or {}).get("proxy"):
                store.update_account(account["id"], proxy=proxy)

    # 只要有一个账号把核心 cookie 凑齐就算通过（批量时按整体判断）
    missing = [n for n in ESSENTIAL_COOKIES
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


@app.post("/admin/accounts/cards/preview")
def preview_account_cards(req: CardPreviewRequest, _=Depends(auth)):
    """解析任意杂乱账号卡密文本并返回清洗预览（不写库、不登录）。"""
    parsed = parse_account_cards(req.content)
    preview_entries = []
    for item in parsed["entries"]:
        existing = store.get_account_by_email(item.get("email") or "")
        totp = generate_totp(item.get("totp_secret")) if item.get("totp_valid") else None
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


@app.post("/admin/accounts/cards/import")
def import_account_cards(req: CardImportRequest, _=Depends(auth)):
    """免登录建档：写入账号邮箱/密码/2FA/接码链接，不启动浏览器也不发送登录请求。"""
    raw_entries: list[dict] = []
    noise_stripped_chars = 0
    parse_skipped: list[dict] = []

    if req.entries:
        for it in req.entries:
            totp_norm = normalize_totp_secret(it.totp_secret)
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
        totp_secret = normalize_totp_secret(item.get("totp_secret")) or (item.get("totp_secret") or "").strip()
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

        existing = store.get_account_by_email(email) if email else None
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
                acc = store.update_account(existing["id"], **changes) or existing
                updated.append({"id": acc["id"], "label": acc["label"], "email": acc.get("email", "")})
                continue
            if req.skip_existing:
                skipped.append({"label": label, "email": email, "reason": "该邮箱账号已存在"})
                continue

        acc = store.add_account(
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
            acc = store.update_account(acc["id"], proxy=proxy_cfg) or acc
        added.append({
            "id": acc["id"],
            "label": acc["label"],
            "email": acc.get("email", ""),
            "login_type": acc.get("login_type", ""),
            "pending": True,
        })

    if added or updated:
        _schedule_auto_sync()
    return {
        "added": added,
        "updated": updated,
        "skipped": skipped,
        "count": len(added),
        "updated_count": len(updated),
        "skipped_count": len(skipped),
        "noise_stripped_chars": noise_stripped_chars,
    }


@app.get("/admin/accounts/{aid}/credentials")
def get_account_credentials(aid: str, _=Depends(auth)):
    """查看单号登录凭据（含实时 6 位 TOTP 验证码与接码链接）。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    secret = acc.get("totp_secret") or ""
    totp = generate_totp(secret) if secret else None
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


@app.get("/admin/accounts/{aid}/totp")
def get_account_totp(aid: str, _=Depends(auth)):
    """实时计算该账号当前的 6 位 2FA 验证码与剩余秒数。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    secret = acc.get("totp_secret") or ""
    if not secret:
        raise HTTPException(400, "该账号未配置 2FA 密钥")
    totp = generate_totp(secret)
    if not totp:
        raise HTTPException(400, "2FA 密钥格式无效，无法计算验证码")
    return {"id": aid, **totp}


@app.get("/admin/accounts/totp-all")
def get_all_accounts_totp(_=Depends(auth)):
    """批量返回所有已配置 2FA 密钥账号的实时 6 位验证码与剩余秒数。"""
    store._reload_if_changed()
    now = time.time()
    codes: dict[str, dict] = {}
    for a in store.accounts:
        secret = a.get("totp_secret") or ""
        if not secret:
            continue
        totp = generate_totp(secret, for_time=now)
        if totp:
            codes[a["id"]] = totp
    return {"codes": codes, "server_time": int(now)}


def _extract_otp_codes(text: str) -> list[str]:
    """统一委托 card_parser.extract_otp_codes，确保一键收码与自动登录提取结果一致。"""
    return extract_otp_codes(text)[:6]


@app.post("/admin/accounts/{aid}/fetch-otp")
async def fetch_account_otp(aid: str, _=Depends(auth)):
    """请求该账号的收验证码链接并自动提取最新验证码。"""
    import requests

    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    url = (acc.get("verify_url") or "").strip()
    if not url or not url.startswith(("http://", "https://")):
        raise HTTPException(400, "该账号未配置有效的收验证码链接")

    def _fetch():
        resp = _safe_public_request(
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


@app.post("/admin/accounts/batch")
def batch_accounts_action(payload: dict = Body(...), _=Depends(auth)):
    """批量管理账号：删除 / 启用 / 禁用 / 统一设置备注、地区节点与色标。"""
    ids = payload.get("ids") or []
    action = str(payload.get("action") or "").strip()
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "请先勾选至少一个账号")

    affected = 0
    for aid in ids:
        if action == "delete":
            if store.delete_account(aid):
                affected += 1
        elif action == "enable":
            if store.update_account(aid, enabled=True):
                affected += 1
        elif action == "disable":
            if store.update_account(aid, enabled=False):
                affected += 1
        elif action == "set_allow_api":
            flag = bool(payload.get("allow_api", True))
            if store.update_account(aid, allow_api=flag):
                store.append_event(aid, "policy", "允许参与 API 调度" if flag else "设为仅浏览器手工自用（隔离 API）")
                affected += 1
        elif action == "tag":
            changes = {}
            if payload.get("remark") is not None and str(payload.get("remark")).strip() != "":
                changes["remark"] = str(payload.get("remark")).strip()
            if payload.get("region_hint") is not None and str(payload.get("region_hint")).strip() != "":
                changes["region_hint"] = str(payload.get("region_hint")).strip().upper()
            if payload.get("color") is not None and str(payload.get("color")) != "__keep__":
                changes["color"] = str(payload.get("color"))
            if changes and store.update_account(aid, **changes):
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
        with ACCOUNT_POOL.cond:
            for idx, aid in enumerate(ids):
                if idx >= len(proxy_lines):
                    break
                if aid in ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                try:
                    cfg = AccountProxy.model_validate({"server": proxy_lines[idx]}).configuration()
                except Exception as exc:  # noqa: BLE001
                    raise HTTPException(400, f"第 {idx + 1} 条代理格式有误: {exc}") from None
                if store.update_account(aid, proxy=cfg, proxy_status={}, note="已批量绑定独立代理"):
                    store.append_event(aid, "proxy", f"已 1对1 绑定独立代理 {cfg['server']}")
                    engine._last_http_renew.pop(aid, None)
                    affected += 1
    elif action == "assign_shared_proxy":
        source_aid = str(payload.get("source_account_id") or "").strip()
        raw_proxy = payload.get("proxy")
        cfg: dict | None = None
        inherited_status: dict = {}
        if source_aid:
            src_acc = store.get_account(source_aid)
            src_proxy = (src_acc or {}).get("proxy") or {}
            if not src_proxy.get("server"):
                raise HTTPException(400, "所选来源账号尚未配置独立代理")
            cfg = copy.deepcopy(src_proxy)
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

        with ACCOUNT_POOL.cond:
            for aid in ids:
                if aid in ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                if store.update_account(
                    aid,
                    proxy=copy.deepcopy(cfg),
                    proxy_status=dict(inherited_status),
                    note=f"已绑定共用独立代理 ({cfg['server']})",
                ):
                    store.append_event(aid, "proxy", f"已批量绑定共用独立代理 {cfg['server']}（共 {len(ids)} 号）")
                    engine._last_http_renew.pop(aid, None)
                    affected += 1
    elif action == "clear_proxy":
        with ACCOUNT_POOL.cond:
            for aid in ids:
                if aid in ACCOUNT_POOL.busy_accounts:
                    skipped_busy.append(aid)
                    continue
                if store.update_account(aid, proxy={}, proxy_status={}, note="已移除独立代理，恢复默认网络"):
                    store.append_event(aid, "proxy", "已批量移除独立代理")
                    engine._last_http_renew.pop(aid, None)
                    affected += 1
    if affected:
        _schedule_auto_sync()
    return {"ok": True, "action": action, "affected": affected, "skipped_busy": skipped_busy}


@app.post("/admin/accounts/export-cards")
def export_clean_cards(payload: dict = Body(default={}), _=Depends(auth)):
    """导出清洗后的标准文本卡密（不含冗长教程）。"""
    store._reload_if_changed()
    id_set = set(payload.get("ids") or [])
    lines: list[str] = []
    for a in store.accounts:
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


@app.patch("/admin/accounts/{aid}")
def patch_account(aid: str, req: AccountPatch, _=Depends(auth)):
    with ACCOUNT_POOL.cond:
        existing = store.get_account(aid)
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
            changes["totp_secret"] = (normalize_totp_secret(raw_totp) or raw_totp) if raw_totp else ""
        if "proxy" in req.model_fields_set:
            if aid in ACCOUNT_POOL.busy_accounts:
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
                engine._last_http_renew.pop(aid, None)
            _PROXY_TEST_RECEIPTS.pop(aid, None)
        acc = store.update_account(aid, **changes)
        _schedule_auto_sync()
        return store.public_account(acc)


@app.post("/admin/accounts/{aid}/proxy/test")
def test_account_proxy(aid: str, req: ProxyTestRequest | None = None, _=Depends(auth)):
    import ipaddress
    import requests
    with _account_operation(aid) as acc:
        raw_proxy = req.proxy.configuration(acc.get("proxy")) if req is not None else (acc.get("proxy") or None)
        if not raw_proxy or not raw_proxy.get("server"):
            raise HTTPException(400, "请输入代理链接或先保存该账号的代理")
        proxy = _resolve_effective_proxy(acc, raw_proxy=raw_proxy)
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
                checked = engine.renew_session_http(acc.get("cookies") or {}, acc.get("cookies_exp"),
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
            _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
            result.update(session_ok=False, message=str(exc))
        except MuseGenerationError as exc:
            result.update(session_ok=False, message=str(exc))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            result["message"] = "代理出口检测失败，请检查代理地址、认证和网络"
        recorded = {**result, "checked_at": int(time.time())}
        tested_saved = False
        with ACCOUNT_POOL.cond:
            current = store.get_account(aid)
            if current and identity == _proxy_test_identity(raw_proxy, current.get("cookies")):
                # Unsaved routes stay only in memory; saving the exact configuration may adopt this proof.
                _PROXY_TEST_RECEIPTS[aid] = {"identity": identity, "at": time.monotonic(),
                                           "result": dict(recorded)}
                tested_saved = (raw_proxy == (current.get("proxy") or {}))
                if tested_saved:
                    store.update_account(aid, proxy_status=dict(recorded))
        result["tested_saved_proxy"] = tested_saved
        return result


@app.get("/admin/proxy/front")
def get_front_proxy_config(_=Depends(auth)):
    """获取全局前置中转代理配置（脱敏，不返回明文密码）。"""
    return store.public_front_proxy()


@app.put("/admin/proxy/front")
def update_front_proxy_config(payload: dict = Body(...), _=Depends(auth)):
    """保存全局前置中转代理（前置 → 落地二级链式代理）。"""
    prev = store.get_front_proxy()
    enabled = bool(payload.get("enabled", True))
    server_raw = str(payload.get("server") or "").strip()
    if not server_raw:
        res = store.set_front_proxy(None)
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
    res = store.set_front_proxy(cfg)
    return {"ok": True, "config": res, "message": "全局前置中转代理已保存"}


@app.post("/admin/proxy/front/test")
def test_front_proxy_config(payload: dict = Body(default={}), _=Depends(auth)):
    """测试全局前置中转代理的连通性与出口 IP。"""
    import ipaddress
    import requests

    prev = store.get_front_proxy()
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


@app.post("/admin/proxy/test")
def test_standalone_proxy(payload: dict = Body(...), _=Depends(auth)):
    """独立代理连通性与出口地区预检（供多账号共用代理弹窗先测速再一键下发）。"""
    import ipaddress
    import requests

    source_aid = str(payload.get("source_account_id") or "").strip()
    raw_proxy = payload.get("proxy")
    if source_aid:
        src = store.get_account(source_aid)
        raw_p = (src or {}).get("proxy") or {}
        if not raw_p.get("server"):
            raise HTTPException(400, "所选来源账号尚未配置独立代理")
        proxy = _resolve_effective_proxy(src, raw_proxy=raw_p)
    elif isinstance(raw_proxy, str) and raw_proxy.strip():
        try:
            parsed_p = AccountProxy.model_validate({
                "server": raw_proxy.strip(),
                "use_front_proxy": bool(payload.get("use_front_proxy")),
            }).configuration()
            proxy = expand_proxy_template(parsed_p, account_id="test", front_proxy=store.get_front_proxy())
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(400, f"代理格式有误: {exc}") from None
    elif isinstance(raw_proxy, dict) and str(raw_proxy.get("server") or "").strip():
        try:
            parsed_p = AccountProxy.model_validate(raw_proxy).configuration()
            proxy = expand_proxy_template(parsed_p, account_id="test", front_proxy=store.get_front_proxy())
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


@app.delete("/admin/accounts/{aid}")
def del_account(aid: str, clean_profile: bool = True, _=Depends(auth)):
    profiles.close_account_browser(aid)
    pdir = store.account_profile_dir(aid)
    ok = store.delete_account(aid)
    if not ok:
        raise HTTPException(404, "账号不存在")
    if clean_profile and os.path.isdir(pdir):
        shutil.rmtree(pdir, ignore_errors=True)
    with ACCOUNT_POOL.cond:
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        engine._last_http_renew.pop(aid, None)
    _schedule_auto_sync()
    return {"deleted": True, "id": aid}


def _logout_single_account(aid: str) -> dict:
    with ACCOUNT_POOL.cond:
        if aid in ACCOUNT_POOL.busy_accounts:
            raise HTTPException(409, "该账号当前正在执行 API 任务，请稍后再退出")
        _PROXY_TEST_RECEIPTS.pop(aid, None)
        engine._last_http_renew.pop(aid, None)
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    prof_res = profiles.clear_profile_session(aid)
    updated = store.logout_account(aid)
    if not updated:
        raise HTTPException(404, "账号不存在")
    return {
        "ok": True,
        "id": aid,
        "was_open": prof_res.get("was_open", False),
        "account": store.public_account(updated),
        "message": "已退出登录并转为待登录（凭据、指纹与代理配置已保留）",
    }


@app.post("/admin/accounts/{aid}/logout")
def logout_account_endpoint(aid: str, _=Depends(auth)):
    """一键退出账号登录态并转为待登录状态，降低多号同时在线风控风险。"""
    res = _logout_single_account(aid)
    _schedule_auto_sync()
    return res


@app.post("/admin/accounts/{aid}/test")
async def test_account(aid: str, _=Depends(auth)):
    """真实打开 muse.ai 验证该账号 cookie 是否仍可登录。"""
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as acc:
            try:
                engine.start()
                engine.refresh(acc["cookies"], acc.get("cookies_exp"), account_id=aid)
                synced = _sync_cookies(aid)
                quota = None
                quota_error = None
                try:  # Session validity and quota readability are independent results.
                    quota = engine.quota(acc["cookies"],
                                         acc.get("cookies_exp"), account_id=aid)
                    if quota.get("found"):
                        quota["checked_at"] = int(time.time())
                        store.update_account(aid, quota=quota)
                    else:
                        quota_error = "额度面板未读到有效数据；旧缓存未覆盖"
                        quota = None
                except Exception as exc:  # noqa: BLE001
                    quota_error = f"{type(exc).__name__}；额度缓存未更新"
                store.mark(aid, True, "会话有效" + ("；额度读取失败" if quota_error else ""))
                return {"ok": True, "message": "会话有效，可正常生成",
                        "synced": synced, "quota": quota,
                        "quota_error": quota_error}
            except MuseAuthError as exc:
                store.mark(aid, False, str(exc)[:200])
                return {"ok": False, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"测试未确认（保留账号状态）: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    res = await asyncio.to_thread(_probe)
    if not res["ok"]:
        return JSONResponse(res, status_code=200)
    return res


@app.post("/admin/accounts/{aid}/relogin")
async def relogin_account(aid: str, _=Depends(auth)):
    return await test_account(aid, _)


@app.post("/admin/accounts/{aid}/cookies")
def update_cookies(aid: str, payload: dict = Body(...), _=Depends(auth)):
    """更新某个账号的 cookie（用于会话过期后补新 cookie）。"""
    cookies = dict(payload.get("cookies") or {})
    if payload.get("cookie_header"):
        cookies.update(parse_cookie_text(payload["cookie_header"]))
    if not cookies:
        raise HTTPException(400, "未解析到 cookie")
    exp = {k: int(v) for k, v in (payload.get("expires") or {}).items()
           if _pos(v)}
    # 补入的是「全新会话」的 cookie，有效期估算锚点必须重置到当下，
    # 否则会沿用旧会话的锚点，把剩余天数算少。
    acc = store.update_account(aid, cookies=cookies, ok=None,
                               note="已更新 cookie",
                               expiry_anchor=int(time.time()),
                               cookies_exp=exp or None)
    if not acc:
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "cookie_count": len(cookies),
            "expires_at": acc.get("expires_at")}


@app.post("/admin/relogin")
def relogin(_=Depends(auth)):
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    try:
        with GEN_LOCK, _account_operation(acc["id"]) as selected:
            engine.start()
            engine.refresh(selected["cookies"], selected.get("cookies_exp"), account_id=selected["id"])
            return {"ok": True, "account": selected["id"]}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=502)


# ------------------------- 管理：锁定切号 / 轻量会话 / 独立浏览器快速登录 -------------------------
@app.get("/admin/active-account")
def get_active_account(_=Depends(auth)):
    aid = store.active_account_id()
    acc = store.get_account(aid) if aid else None
    return {
        "active_account_id": aid,
        "active_label": (acc or {}).get("label") if acc else None,
        "mode": "locked" if aid else "auto",
    }


@app.post("/admin/active-account")
def set_active_account(payload: dict = Body(...), _=Depends(auth)):
    raw = payload.get("account_id")
    aid = (raw or "").strip() or None
    try:
        store.set_active_account(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    acc = store.get_account(aid) if aid else None
    return {
        "ok": True,
        "active_account_id": aid,
        "active_label": (acc or {}).get("label") if acc else None,
        "mode": "locked" if aid else "auto",
    }


@app.post("/admin/accounts/{aid}/activate")
def activate_account(aid: str, _=Depends(auth)):
    return set_active_account({"account_id": aid}, True)


@app.post("/admin/accounts/{aid}/session-check")
async def session_check_account(aid: str, wake_vm: bool = False, _=Depends(auth)):
    """纯 HTTP 轻量检测会话、VM 状态与 Cookie 到期时间（不启动无头浏览器）。"""
    def _check():
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                raise HTTPException(400, "该账号没有 cookie")
            proxy = _account_proxy(acc)
            try:
                res = engine.renew_session_http(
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
                store.update_account(
                    aid,
                    cookies=res["cookies"],
                    cookies_exp=res["cookies_exp"],
                    ok=res_ok,
                    synced_at=now_ts,
                    session_meta=meta,
                )
                store.touch_keepalive(aid, res_ok, note)
                updated = store.get_account(aid) or {}
                return {
                    "ok": res_ok,
                    "status": res.get("status"),
                    "vm_state": res.get("vm_state"),
                    "session_meta": meta,
                    "expires_at": updated.get("expires_at"),
                    "message": note,
                }
            except MuseAuthError as exc:
                store.touch_keepalive(aid, False, str(exc)[:200])
                return {"ok": False, "auth_error": True, "message": str(exc)[:200]}
            except MuseSessionUnavailable as exc:
                _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
                meta = {"status": "unavailable", "checked_at": int(time.time())}
                store.update_account(aid, session_meta=meta)
                store.touch_keepalive(aid, None, str(exc)[:200])
                return {"ok": False, "status": "unavailable", "session_meta": meta, "message": str(exc)[:200]}
            except Exception as exc:  # noqa: BLE001
                store.touch_keepalive(aid, None, f"轻量检测未确认: {str(exc)[:200]}")
                return {"ok": False, "message": str(exc)[:200]}

    return await asyncio.to_thread(_check)


@app.get("/admin/browsers")
def list_open_browsers(_=Depends(auth)):
    return {"browsers": profiles.list_open_browsers()}


@app.post("/admin/accounts/quick-login/start")
def start_quick_login(req: QuickLoginRequest = Body(default_factory=QuickLoginRequest), _=Depends(auth)):
    """拉起独立真实 Chrome 窗口登录 muse.ai 并自动抓取 Cookie 入库。"""
    if not has_gui_environment():
        raise HTTPException(
            400,
            "当前服务器为云端无桌面 Linux 节点，无法弹出本地 Chrome 窗口；请直接点「🤖 自动登录」在云端自动抓号，或在本地 Mac 桌面端打开 Chrome 快登。",
        )
    proxy = req.proxy.configuration() if req.proxy else None
    try:
        return profiles.start_quick_login(
            label=req.label,
            remark=req.remark,
            color=req.color,
            proxy=proxy,
            account_id=req.account_id,
            auto_close=req.auto_close,
            reset_cookies=req.reset_cookies,
        )
    except GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except FileNotFoundError as exc:
        raise HTTPException(500, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"启动快速登录浏览器失败: {exc}") from None


@app.get("/admin/accounts/quick-login/{login_id}")
def get_quick_login(login_id: str, _=Depends(auth)):
    res = profiles.get_quick_login_status(login_id)
    if not res:
        raise HTTPException(404, "快速登录会话不存在")
    return res


@app.post("/admin/accounts/quick-login/{login_id}/cancel")
def cancel_quick_login(login_id: str, _=Depends(auth)):
    if not profiles.cancel_quick_login(login_id):
        raise HTTPException(404, "快速登录会话不存在")
    return {"ok": True}


@app.post("/admin/accounts/quick-login/{login_id}/autofill")
async def autofill_quick_login(login_id: str, payload: dict = Body(default={}), _=Depends(auth)):
    """向正在运行的快速登录 Chrome 窗口一键自动填入邮箱、密码、实时 2FA 或接码验证码。"""
    field = str(payload.get("field") or "").strip().lower()
    if field not in ("email", "password", "totp", "otp", "code"):
        raise HTTPException(400, "field 仅支持 email / password / totp / otp / code")
    st = profiles.get_quick_login_status(login_id)
    if not st:
        raise HTTPException(404, "快速登录会话不存在")
    aid = st.get("account_id")
    acc = store.get_account(aid) if aid else None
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
            totp = generate_totp(secret)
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
        res = await asyncio.to_thread(profiles.autofill_quick_login, login_id, target_field, val)
        return {"ok": True, "field": field, "filled": True, "detail": res, "code": (val if target_field == "code" else "")}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None


@app.get("/admin/accounts/{aid}/browser/preflight")
def preflight_account_browser(aid: str, _=Depends(auth)):
    """打开独立浏览器前的防关联安全体检（同 IP 并发、跨区代理、冷却状态）。"""
    try:
        return profiles.preflight_open_browser(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@app.post("/admin/accounts/{aid}/cooldown/clear")
def clear_account_cooldown(aid: str, _=Depends(auth)):
    if not store.clear_cooldown(aid):
        raise HTTPException(404, "账号不存在")
    return {"ok": True, "id": aid, "message": "已解除风控冷却"}


@app.get("/admin/antiban/config")
def get_antiban_config(_=Depends(auth)):
    return store.get_antiban_config()


@app.post("/admin/antiban/config")
def save_antiban_config(payload: dict = Body(default={}), _=Depends(auth)):
    cfg = store.set_antiban_config(payload or {})
    return {"ok": True, "config": cfg}


@app.get("/admin/antiban/audit")
def run_antiban_audit(_=Depends(auth)):
    """全账号库防封健康体检：扫描同 IP 关联、跨区代理、未分层主力号、养号期与熔断状态。"""
    accounts = store.list_accounts()
    open_map = profiles.list_open_browsers()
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
        "antiban": store.get_antiban_config(),
        "findings": findings,
    }


@app.post("/admin/accounts/{aid}/browser/open")
def open_account_browser(aid: str, _=Depends(auth)):
    try:
        return profiles.open_account_browser(aid)
    except GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except FileNotFoundError as exc:
        raise HTTPException(500, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"打开独立浏览器失败: {exc}") from None


@app.post("/admin/accounts/{aid}/browser/sync")
def sync_account_browser(aid: str, _=Depends(auth)):
    try:
        return profiles.sync_account_browser_cookies(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, str(exc)) from None


@app.post("/admin/accounts/{aid}/browser/close")
def close_account_browser(aid: str, _=Depends(auth)):
    if not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    return profiles.close_account_browser(aid)


@app.post("/admin/browsers/close-all")
def close_all_open_browsers(_=Depends(auth)):
    """优雅关闭全部已打开的账号独立浏览器窗口。"""
    return profiles.close_all_open_browsers()


@app.post("/admin/browsers/open-best")
def open_best_account_browser(_=Depends(auth)):
    """自动挑选本周余量最高、健康、未打开且不冲突当前 IP 的最佳账号并直接拉起独立浏览器。"""
    if not has_gui_environment():
        raise HTTPException(400, "当前为云端无桌面节点，无法弹出本地桌面窗口；请在本机 Mac 客户端点击一键开最优号。")
    best = profiles.pick_best_account_for_browser()
    if not best:
        raise HTTPException(404, "暂无可新开的已登录健康账号（可能均已打开窗口、处于冷却或待登录）")
    try:
        res = profiles.open_account_browser(best["id"])
        q = best.get("quota") or {}
        rem = f" · 本周剩 {q.get('weekly_remaining_pct')}%" if (q.get("found") and q.get("weekly_remaining_pct") is not None) else ""
        res["message"] = f"已智能选中最佳号 {best.get('email') or best.get('label')}{rem} 并打开独立浏览器"
        return res
    except GuiUnavailableError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"打开最佳号失败: {exc}") from None


# ------------------------- 云端/后台无头全自动登录 & 批量操作 & 告警巡检 -------------------------
def _maybe_piggyback_quota(aid: str, min_interval_sec: int = 300, http_only: bool = False):
    """低风控「搭便车」近实时额度刷新：优先走纯 HTTP Server Action（~200ms），
    若未命中且允许页面模式，再顺手点一下当前页面 Settings 读取最新额度。"""
    try:
        acc = store.get_account(aid)
        if not acc:
            return
        q_old = acc.get("quota") or {}
        last_chk = int(q_old.get("checked_at") or 0)
        if last_chk and (time.time() - last_chk) < min_interval_sec:
            return
        q_new = None
        try:
            q_new = fetch_muse_quota_http(acc.get("cookies") or {}, proxy=_account_proxy(acc))
        except MuseProtocolAuthError:
            return
        except Exception:  # noqa: BLE001
            q_new = None
        if not (isinstance(q_new, dict) and q_new.get("found")) and not http_only:
            q_new = engine.quota_on_current_page()
        if isinstance(q_new, dict) and q_new.get("found"):
            q_new["checked_at"] = int(time.time())
            store.update_account(aid, quota=q_new)
            _schedule_auto_sync()
    except Exception:  # noqa: BLE001
        pass


def _refresh_quota_after_login(aid: str):
    """自动登录成功后顺手查一次初始额度：先纯 HTTP（不占 GEN_LOCK），未命中再按统一锁序降级 CDP。"""
    try:
        q = None
        with _account_operation(aid) as acc:
            cookies = acc.get("cookies") or {}
            if not cookies:
                return
            try:
                q = fetch_muse_quota_http(cookies, proxy=_account_proxy(acc))
            except MuseProtocolAuthError:
                return
            except Exception:  # noqa: BLE001
                q = None
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                store.update_account(aid, quota=q)
                _schedule_auto_sync()
                return
        # 必须先释放 _account_operation 再按统一锁序 GEN_LOCK -> _account_operation 降级，避免 AB-BA 死锁
        with GEN_LOCK, _account_operation(aid) as acc:
            cookies = acc.get("cookies") or {}
            if not cookies:
                return
            engine.start()
            q = engine.quota(cookies, acc.get("cookies_exp"), account_id=aid, prefer_http=False)
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                store.update_account(aid, quota=q)
                _schedule_auto_sync()
    except Exception as exc:  # noqa: BLE001
        log.warning("自动登录后读取初始额度失败 (%s): %s", aid, exc)


@app.post("/admin/accounts/{aid}/auto-login")
def start_account_auto_login(aid: str, payload: dict = Body(default={}), _=Depends(auth)):
    """使用账号已存凭据在无头隔离浏览器中自动登录（支持 mode=auto|password|otp 智能分流与人工补码协同）。"""
    mode = str((payload or {}).get("mode") or "auto").strip().lower()
    try:
        return profiles.start_auto_login(aid, post_login_cb=_refresh_quota_after_login, mode=mode)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"启动自动登录失败: {exc}") from None


@app.post("/admin/auto-login/{job_id}/code")
def submit_auto_login_code(job_id: str, payload: dict = Body(default={}), _=Depends(auth)):
    """为正在等待验证码的自动登录任务提交人工收到的 6 位验证码。"""
    code = str((payload or {}).get("code") or "").strip()
    try:
        return profiles.submit_auto_login_code(job_id, code)
    except KeyError:
        raise HTTPException(404, "自动登录任务不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/admin/accounts/batch/auto-login")
def start_batch_auto_login(payload: dict = Body(default={}), _=Depends(auth)):
    ids = payload.get("account_ids") if isinstance(payload, dict) else None
    if not isinstance(ids, list) or not ids:
        # 若未指定，则自动选择全部待登录且带凭据的账号
        ids = [
            a["id"] for a in store.accounts
            if not a.get("cookies") and a.get("email") and (a.get("password") or a.get("verify_url"))
        ]
    try:
        return profiles.start_batch_auto_login(ids, post_login_cb=_refresh_quota_after_login)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/admin/auto-login/{job_id}")
def get_auto_login_status(job_id: str, _=Depends(auth)):
    job = profiles.get_auto_login(job_id)
    if not job:
        raise HTTPException(404, "自动登录任务不存在")
    return job


@app.get("/admin/auto-logins")
def list_auto_logins(_=Depends(auth)):
    return {"jobs": profiles.list_auto_logins()}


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
                acc = store.get_account(aid)
                if not acc or not acc.get("cookies"):
                    continue
                lbl = acc.get("email") or acc.get("label") or aid
                with _BATCH_QUOTA_LOCK:
                    _BATCH_QUOTA_STATE["message"] = f"[{idx + 1}/{len(account_ids)}] 正在检测 {lbl}…"
                if aid in profiles.list_open_browsers():
                    with _BATCH_QUOTA_LOCK:
                        _BATCH_QUOTA_STATE.update(done=idx + 1, message=f"[{idx + 1}/{len(account_ids)}] 跳过正在使用独立窗口的 {lbl}")
                    continue
                try:
                    q = None
                    with _account_operation(aid) as locked_acc:
                        refreshed = _renew_and_persist(aid, wake_vm=False, force=True)
                        ck = (refreshed or locked_acc).get("cookies") or {}
                        try:
                            q = fetch_muse_quota_http(ck, proxy=_account_proxy(locked_acc))
                        except MuseProtocolAuthError as exc:
                            raise MuseAuthError(str(exc)) from exc
                        except Exception:  # noqa: BLE001
                            q = None
                        if isinstance(q, dict) and q.get("found"):
                            q["checked_at"] = int(time.time())
                            store.update_account(aid, quota=q, ok=True)
                    if not (isinstance(q, dict) and q.get("found")):
                        # 严格遵循全局锁序 GEN_LOCK -> _account_operation 防止死锁
                        with GEN_LOCK, _account_operation(aid) as locked_acc:
                            ck = locked_acc.get("cookies") or {}
                            ce = locked_acc.get("cookies_exp") or {}
                            engine.start()
                            q = engine.quota(ck, ce, account_id=aid, prefer_http=False)
                            if isinstance(q, dict) and q.get("found"):
                                q["checked_at"] = int(time.time())
                                store.update_account(aid, quota=q, ok=True)
                    ok_cnt += 1
                except MuseAuthError as exc:
                    store.mark(aid, False, str(exc))
                    fail_cnt += 1
                    expired_labels.append(lbl)
                except Exception as exc:  # noqa: BLE001
                    log.warning("批量查额度异常 (%s): %s", aid, exc)
                    fail_cnt += 1
                with _BATCH_QUOTA_LOCK:
                    _BATCH_QUOTA_STATE.update(done=idx + 1, ok=ok_cnt, failed=fail_cnt)
                if idx + 1 < len(account_ids):
                    time.sleep(max(4.0, float(interval_sec)) + random.uniform(0.5, 2.5))
            _schedule_auto_sync()
            summary = f"巡检完成：共 {len(account_ids)} 号，正常 {ok_cnt} 号，异常/失效 {fail_cnt} 号"
            if expired_labels:
                summary += f"（失效：{', '.join(expired_labels[:5])}）"
            with _BATCH_QUOTA_LOCK:
                _BATCH_QUOTA_STATE["message"] = summary
            store.set_alerts_config({"last_patrol_date": time.strftime("%Y-%m-%d"), "last_patrol_summary": summary})
            if notify_summary or expired_labels:
                _send_alert("Muse Hub 巡检日报", summary, dedup_key="patrol_report", cooldown_sec=600.0)
            _check_low_pool_alert()
        finally:
            with _BATCH_QUOTA_LOCK:
                _BATCH_QUOTA_STATE["running"] = False

    threading.Thread(target=_job, daemon=True).start()
    return True


@app.post("/admin/accounts/batch/action")
def batch_accounts_multi_action(payload: dict = Body(default={}), _=Depends(auth)):
    """多选批量操作：仅手工/允许API、启用/禁用、设色标、加/清标签、解除冷却、删除、批量查额度、批量自动登录。"""
    ids = payload.get("account_ids") if isinstance(payload, dict) else []
    action = str((payload or {}).get("action") or "").strip()
    value = (payload or {}).get("value")
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "请先勾选至少一个账号")

    if action == "auto_login":
        try:
            job = profiles.start_batch_auto_login(ids, post_login_cb=_refresh_quota_after_login)
            return {"ok": True, "action": action, "job": job, "message": f"已启动 {job['total']} 个账号的后台顺序自动登录"}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    if action == "check_quota":
        logged_ids = [aid for aid in ids if (store.get_account(aid) or {}).get("cookies")]
        if not logged_ids:
            raise HTTPException(400, "勾选的账号中暂无已登录账号，无法查询额度")
        started = _run_batch_quota_worker(logged_ids, interval_sec=8.0, notify_summary=False)
        if not started:
            raise HTTPException(409, "已有批量查额度/巡检任务正在运行中，请稍候")
        return {"ok": True, "action": action, "total": len(logged_ids), "message": f"已启动 {len(logged_ids)} 个账号的低频后台查额度"}

    affected = 0
    for aid in ids:
        if action == "delete":
            profiles.close_account_browser(aid)
            if store.delete_account(aid):
                affected += 1
            continue
        if action == "logout":
            with ACCOUNT_POOL.cond:
                if aid in ACCOUNT_POOL.busy_accounts:
                    continue
                _PROXY_TEST_RECEIPTS.pop(aid, None)
                engine._last_http_renew.pop(aid, None)
            if not (store.get_account(aid) or {}).get("cookies"):
                continue
            profiles.clear_profile_session(aid)
            if store.logout_account(aid):
                affected += 1
            continue
        acc = store.get_account(aid)
        if not acc:
            continue
        if action == "set_allow_api":
            store.update_account(aid, allow_api=bool(value))
            affected += 1
        elif action == "set_enabled":
            store.update_account(aid, enabled=bool(value))
            affected += 1
        elif action == "set_color":
            store.update_account(aid, color=str(value or ""))
            affected += 1
        elif action == "add_tag":
            tag = str(value or "").strip()
            if tag:
                cur = list(acc.get("tags") or [])
                cur.append(tag)
                store.update_account(aid, tags=cur)
                affected += 1
        elif action == "clear_tags":
            store.update_account(aid, tags=[])
            affected += 1
        elif action == "clear_cooldown":
            if store.clear_cooldown(aid):
                affected += 1
        else:
            raise HTTPException(400, f"不支持的批量操作类型: {action}")
    if affected:
        _schedule_auto_sync()
    return {"ok": True, "action": action, "affected": affected, "message": f"批量操作完成，共处理 {affected} 个账号"}


@app.post("/admin/accounts/batch/export")
def batch_accounts_export(payload: dict = Body(default={}), _=Depends(auth)):
    """导出勾选账号为标准卡密文本（每行 email----password----totp/verify_url）。"""
    ids = set((payload or {}).get("account_ids") or [])
    fmt = str((payload or {}).get("format") or "text").lower()
    picked = [a for a in store.accounts if (not ids or a["id"] in ids)]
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


@app.get("/admin/alerts/config")
def get_alerts_config(_=Depends(auth)):
    cfg = store.get_alerts_config()
    with _BATCH_QUOTA_LOCK:
        patrol_state = dict(_BATCH_QUOTA_STATE)
    return {**cfg, "patrol_state": patrol_state}


@app.patch("/admin/alerts/config")
def patch_alerts_config(payload: dict = Body(default={}), _=Depends(auth)):
    return store.set_alerts_config(payload if isinstance(payload, dict) else {})


@app.post("/admin/alerts/test")
async def test_alert_push(_=Depends(auth)):
    res = await asyncio.to_thread(
        _send_alert_sync,
        "Muse Hub 告警通道测试",
        f"推送测试成功！当前节点：{_public_base() or '本地节点'}，账号总数：{len(store.accounts)}。",
        True,
    )
    if not res.get("sent"):
        raise HTTPException(400, res.get("reason") or f"测试推送未成功：{res.get('channels')}")
    return {"ok": True, **res}


@app.post("/admin/patrol/run")
def run_patrol_now(_=Depends(auth)):
    logged_ids = [a["id"] for a in store.accounts if a.get("enabled", True) and a.get("cookies")]
    if not logged_ids:
        raise HTTPException(400, "暂无已登录的启用账号可供巡检")
    cfg = store.get_alerts_config()
    started = _run_batch_quota_worker(logged_ids, interval_sec=float(cfg.get("patrol_interval_sec") or 25), notify_summary=True)
    if not started:
        raise HTTPException(409, "已有巡检或批量查额度任务在运行中")
    return {"ok": True, "total": len(logged_ids), "message": f"已启动错峰巡检（共 {len(logged_ids)} 个已登录账号），完成后将推送日报"}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    icon_path = os.path.join(BASE_DIR, "web", "icon.svg")
    if os.path.isfile(icon_path):
        return FileResponse(icon_path, media_type="image/svg+xml")
    return Response(status_code=204)


# ------------------------- 管理：专用 API 子 Key / 加密备份 / 每日快照 -------------------------
@app.get("/admin/subkeys")
def list_api_subkeys(_=Depends(auth)):
    return {"subkeys": store.list_subkeys()}


@app.post("/admin/subkeys")
def create_api_subkey(payload: dict = Body(default={}), _=Depends(auth)):
    name = str(payload.get("name") or "").strip()
    created = store.create_subkey(name=name)
    return {
        **created,
        "message": "已签发专用 API 子 Key（仅限调用 /v1/*，无法访问管理后台；请立即复制保存）",
    }


@app.delete("/admin/subkeys/{kid}")
def delete_api_subkey(kid: str, _=Depends(auth)):
    if not store.delete_subkey(kid):
        raise HTTPException(404, "子 Key 不存在")
    return {"deleted": True, "id": kid}


@app.post("/admin/backup/encrypted")
def export_encrypted_backup(payload: dict = Body(default={}), _=Depends(auth)):
    """使用口令导出认证加密的 .musevault 备份文件（含全部账号凭据、指纹与代理）。"""
    passphrase = str(payload.get("passphrase") or "")
    try:
        snap = store.export_sync_snapshot()
        vault = encrypt_vault(snap, passphrase)
        return {
            "ok": True,
            "filename": f"muse-hub-vault-{time.strftime('%Y%m%d-%H%M')}.musevault",
            "account_count": len(snap.get("accounts") or []),
            "vault": vault,
        }
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/admin/backup/encrypted/restore")
def restore_encrypted_backup(payload: dict = Body(default={}), _=Depends(auth)):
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
        res = store.merge_sync_snapshot(accs, decrypted.get("deleted") or {})
        _schedule_auto_sync()
        return {"ok": True, **res, "message": f"加密备份已还原：新增 {res['added']}，更新 {res['updated']}，共 {res['total']} 个账号"}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/admin/snapshots")
def list_local_snapshots(_=Depends(auth)):
    return {"snapshots": store.list_snapshots()}


@app.post("/admin/snapshots")
def create_local_snapshot(_=Depends(auth)):
    snap = store.create_manual_snapshot()
    return {"ok": True, "snapshot": snap, "message": f"已保存快照 {snap['name']}（{snap['count']} 个账号）"}


@app.post("/admin/snapshots/{name}/restore")
def restore_local_snapshot(name: str, _=Depends(auth)):
    try:
        res = store.restore_snapshot(name)
        _schedule_auto_sync()
        return {"ok": True, **res, "message": f"已从快照 {name} 还原合并：新增 {res['added']}，更新 {res['updated']}"}
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.get("/admin/accounts/{aid}/environment")
def get_account_environment(aid: str, _=Depends(auth)):
    """查看账号独立防关联浏览器环境的详细指纹、缓存体积、代理与隔离状态。"""
    try:
        return profiles.get_environment_info(aid)
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@app.post("/admin/accounts/{aid}/fingerprint/regenerate")
def regenerate_account_fingerprint(aid: str, payload: dict = Body(default={}), _=Depends(auth)):
    """重新为账号生成全新独立浏览器指纹（可同步按地区调整时区与语言）。"""
    region_hint = payload.get("region_hint")
    overrides = payload.get("overrides") if isinstance(payload.get("overrides"), dict) else None
    try:
        fp = store.regenerate_fingerprint(aid, region_hint=region_hint, overrides=overrides)
        _schedule_auto_sync()
        return {"ok": True, "account_id": aid, "fingerprint": fp,
                "message": f"已更换新独立指纹 {fp.get('fp_id')}（重启该账号窗口后生效）"}
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


@app.post("/admin/accounts/{aid}/environment/reset")
def reset_account_environment(aid: str, payload: dict = Body(default={}), _=Depends(auth)):
    """关闭窗口并彻底清空该账号本地独立 Chrome 缓存目录，可选更换指纹或清空会话。"""
    regenerate_fp = bool(payload.get("regenerate_fp", True))
    clear_cookies = bool(payload.get("clear_cookies", False))
    try:
        return profiles.reset_account_environment(
            aid, regenerate_fp=regenerate_fp, clear_cookies=clear_cookies
        )
    except KeyError:
        raise HTTPException(404, "账号不存在") from None


# ------------------------- 管理：额度与邀请余额 -------------------------
@app.post("/admin/accounts/{aid}/invite")
async def query_invite(aid: str, _=Depends(auth)):
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号没有 cookie")

    def _probe():
        with GEN_LOCK, _account_operation(aid) as locked_acc:
            engine.start()
            r = engine.invite_balance(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=aid)
            if r.get("found"):
                r["checked_at"] = int(time.time())
                store.update_account(aid, invite=r)
            return r

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"found": False, "reason": str(exc)[:200]}, status_code=200)


@app.post("/admin/invite/refresh-all")
async def refresh_all_invite(_=Depends(auth)):
    targets = [a for a in store.accounts if a.get("enabled", True) and a.get("cookies")]
    if not targets:
        return {"results": [], "ok_count": 0, "fail_count": 0, "message": "没有可刷新的账号"}
    results = []
    for acc in targets:
        aid = acc["id"]

        def _probe(account_id=aid):
            with GEN_LOCK, _account_operation(account_id) as locked_acc:
                engine.start()
                r = engine.invite_balance(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=account_id)
                if r.get("found"):
                    r["checked_at"] = int(time.time())
                    store.update_account(account_id, invite=r)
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


@app.post("/admin/quota/refresh-all")
async def refresh_all_quota(_=Depends(auth)):
    open_ids = set(profiles.list_open_browsers().keys())
    targets = [a for a in store.accounts if a.get("enabled", True) and a.get("cookies") and a["id"] not in open_ids]
    if not targets:
        return {"results": [], "ok_count": 0, "fail_count": 0, "message": "没有可刷新的账号（已自动跳过正在开独立窗口的账号）"}
    results = []
    for idx, acc in enumerate(targets):
        aid = acc["id"]

        def _probe(account_id=aid):
            with GEN_LOCK, _account_operation(account_id) as locked_acc:
                engine.start()
                q = engine.quota(locked_acc["cookies"], locked_acc.get("cookies_exp"), account_id=account_id)
                if not q.get("found"):
                    raise MuseGenerationError("额度面板未读到有效数据")
                q["checked_at"] = int(time.time())
                store.update_account(account_id, quota=q)
                store.mark(account_id, True, "额度已刷新")
                return q

        try:
            q = await asyncio.to_thread(_probe)
            results.append({"id": aid, "label": acc.get("label"), "ok": True, "quota": q})
        except MuseAuthError as exc:
            msg = str(exc)[:200]
            store.mark(aid, False, msg)
            results.append({"id": aid, "label": acc.get("label"), "ok": False, "error": msg})
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:200]
            results.append({"id": aid, "label": acc.get("label"), "ok": False, "error": msg})
        if idx + 1 < len(targets):
            # 低风控随机错峰间隔（3.5~6.5 秒），避免多号瞬间高频并发触发异常
            await asyncio.sleep(random.uniform(3.5, 6.5))
    ok_count = sum(1 for r in results if r["ok"])
    if ok_count:
        _schedule_auto_sync()
    return {"results": results, "ok_count": ok_count, "fail_count": len(results) - ok_count,
            "message": f"低风控错峰刷新完成：成功 {ok_count} 个，失败 {len(results) - ok_count} 个"}


@app.post("/admin/accounts/{aid}/quota")
async def query_quota(aid: str, _=Depends(auth)):
    """打开 muse.ai 的 Settings 面板读该账号的额度（实时），并缓存到账号记录。

    返回例：{"plan":"免费版","weekly_reset":"12月9日",
             "weekly_used_pct":0,"weekly_remaining_pct":100,
             "extra_left":"剩余 10 亿个词元","extra_used_pct":0,"extra_expires":"never"}
    """
    acc = store.get_account(aid)
    if not acc:
        raise HTTPException(404, "账号不存在")
    if not acc.get("cookies"):
        raise HTTPException(400, "该账号尚未登录（无 Cookie），请先点击「去登录」")

    def _probe():
        # 第一步：不占 GEN_LOCK，纯 HTTP Next.js Server Action 查额度（~200ms）
        q = None
        with _account_operation(aid) as locked_acc:
            try:
                q = fetch_muse_quota_http(locked_acc["cookies"], proxy=_account_proxy(locked_acc))
            except MuseProtocolAuthError as exc:
                raise MuseAuthError(str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                log.debug("单号纯 HTTP 查额度回退 CDP (%s): %s", aid, type(exc).__name__)
                q = None
            if isinstance(q, dict) and q.get("found"):
                q["checked_at"] = int(time.time())
                store.update_account(aid, quota=q)
                _schedule_auto_sync()
                return q
        # 第二步：HTTP 未命中，先退出账号租约再按统一锁序 GEN_LOCK -> _account_operation 降级 CDP（杜绝 AB-BA 死锁）
        with GEN_LOCK, _account_operation(aid) as locked_acc:
            engine.start()
            q = engine.quota(locked_acc["cookies"], locked_acc.get("cookies_exp"),
                             account_id=aid, prefer_http=False)
            if not q.get("found"):
                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
            q["checked_at"] = int(time.time())
            store.update_account(aid, quota=q)
            _schedule_auto_sync()
            return q

    try:
        return await asyncio.to_thread(_probe)
    except HTTPException:
        raise
    except MuseAuthError as exc:
        log.warning("查询额度鉴权失效 %s: %s", aid, exc)
        store.mark(aid, False, str(exc)[:200])
        raise HTTPException(502, f"该账号会话已失效：{exc}") from exc
    except MuseGenerationError as exc:
        log.warning("查询额度失败 %s: %s", aid, exc)
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        log.warning("查询额度异常 %s: %s", aid, exc)
        raise HTTPException(502, f"额度查询失败: {exc}") from exc


@app.post("/admin/quota")
async def query_any_quota(_=Depends(auth)):
    """用当前最久未用的可用账号查一次额度（同池账号共享同一 muse.ai 计划的
    通常只有一人使用时够用；多账号时建议按账号查）。"""
    acc = store.pick_account(rotate=True)
    if not acc:
        raise HTTPException(400, "没有可用账号")
    return await query_quota(acc["id"], _)


# ------------------------- 管理：接入信息 / API Key -------------------------
def _public_base() -> str:
    return (CFG.public_base or "").rstrip("/")


@app.get("/admin/apikey")
def get_apikey(_=Depends(auth)):
    base = _public_base()
    base_url = f"{base}/v1" if base else ""
    return {"api_key": CFG.api_key, "base_url": base_url,
            "models_url": f"{base}/v1/models" if base else "",
            "media_url": f"{base}/v1/media/{{name}}" if base else "/v1/media/{name}"}


@app.post("/admin/apikey/rotate")
def rotate_apikey(_=Depends(auth)):
    """生成新的 API Key，写入 .env 并立即生效（不用重启）。"""
    import secrets
    new_key = "m2a_" + secrets.token_hex(24)
    old = CFG.api_key
    CFG.api_key = new_key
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
    path = os.path.join(CFG.base_dir, ".env")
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
@app.get("/admin/cookie-helper")
def cookie_helper(download: int = 0):
    """返回本机取 cookie 的助手脚本（进阶方式，需要装 Python）。"""
    p = os.path.join(BASE_DIR, "tools", "get_muse_cookie.py")
    if not os.path.isfile(p):
        raise HTTPException(404, "助手脚本缺失")
    headers = {}
    if download:
        headers["Content-Disposition"] = 'attachment; filename="get_muse_cookie.py"'
    return FileResponse(p, media_type="text/x-python", headers=headers)


@app.get("/admin/extension")
def extension_zip():
    """把浏览器扩展打包成 zip 返回（推荐方式，零命令行）。

    用户下载后解压 → chrome://extensions 开发者模式加载 → 点一下就导入 cookie。
    """
    src = os.path.join(BASE_DIR, "extension")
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
    return Response(
        content=buf.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition":
                 'attachment; filename="muse2api-extension.zip"',
                 "Cache-Control": "no-store"})


@app.get("/admin/extension/files")
def extension_files(_=Depends(auth)):
    """列出扩展目录内容（前端展示用）。"""
    src = os.path.join(BASE_DIR, "extension")
    if not os.path.isdir(src):
        raise HTTPException(404, "扩展目录缺失")
    files = []
    for root, dirs, names in os.walk(src):
        dirs.sort()
        for name in sorted(names):
            p = os.path.join(root, name)
            files.append(os.path.relpath(p, src).replace(os.sep, "/"))
    return {"files": sorted(files)}


# ------------------------- 管理：API 概览 / 任务 / 媒体 -------------------------
@app.get("/admin/api-overview")
def admin_api_overview(request: Request, _=Depends(auth)):
    """返回 API 网关实时调用指标、模型列表、接入地址与任务队列概览。"""
    tasks = store.tasks_snapshot()
    active_cnt = sum(1 for t in tasks if t.get("status") in ("queued", "processing"))
    queued_cnt = sum(1 for t in tasks if t.get("status") == "queued")
    completed_cnt = sum(1 for t in tasks if t.get("status") == "completed")
    failed_cnt = sum(1 for t in tasks if t.get("status") in ("failed", "interrupted"))
    base = _public_base() or str(request.base_url).rstrip("/")
    return {
        "base_url": base + "/v1",
        "models": MODELS,
        "active_account_id": store.active_account_id(),
        "max_concurrency": CFG.max_concurrency,
        "antiban": store.get_antiban_config(),
        "telemetry": _api_telemetry_snapshot(),
        "queue": {
            "active": active_cnt,
            "queued": queued_cnt,
            "completed": completed_cnt,
            "failed": failed_cnt,
            "total": len(tasks),
        },
    }


@app.get("/admin/tasks")
def admin_tasks(limit: int = 100, _=Depends(auth)):
    from urllib.parse import quote
    raw_tasks = store.list_tasks(max(1, min(limit, 300)))
    all_vals = store.tasks_snapshot()
    counts = {
        "total": len(all_vals),
        "active": sum(1 for t in all_vals if t.get("status") in ("queued", "processing")),
        "completed": sum(1 for t in all_vals if t.get("status") == "completed"),
        "failed": sum(1 for t in all_vals if t.get("status") in ("failed", "interrupted")),
        "image": sum(1 for t in all_vals if t.get("kind") == "image"),
        "video": sum(1 for t in all_vals if t.get("kind") == "video"),
    }
    enriched = []
    for t in raw_tasks:
        item = dict(t)
        item["account_label"] = _account_label_for(item.get("account"))
        res = item.get("result") or {}
        fname = res.get("filename") if isinstance(res, dict) else None
        if fname:
            fpath = os.path.join(CFG.media_dir, fname)
            if os.path.isfile(fpath):
                item["filename"] = fname
                item["media_exists"] = True
                if item.get("kind") == "video":
                    item["thumbnail_url"] = f"/v1/media/{quote(fname, safe='')}/thumbnail?v={source_version(os.stat(fpath))}"
                else:
                    item["thumbnail_url"] = f"/v1/media/{quote(fname, safe='')}"
            else:
                item["media_exists"] = False
        enriched.append(item)
    return {"tasks": enriched, "counts": counts}


@app.post("/admin/tasks/{tid}/retry")
async def retry_task(tid: str, _=Depends(auth)):
    """按原提示词、类型与安全上下文一键重新排队执行该任务。"""
    t = store.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    prompt = (t.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "原任务提示词为空，无法重试")
    kind = t.get("kind") or "image"
    if kind == "video":
        return await create_video(VideoRequest(
            prompt=prompt,
            thread_id=t.get("thread_id") or None,
            parent_task_id=t.get("parent_task_id") or None,
            edit_mode=t.get("edit_mode") or "auto",
        ))
    req = ImageRequest(
        prompt=prompt,
        size=t.get("size"),
        thread_id=t.get("thread_id") or None,
        parent_task_id=t.get("parent_task_id") or None,
        response_format=t.get("response_format") or "url",
    )
    full_prompt = build_image_prompt(req, [])
    return _queue_image(req, full_prompt, [])


@app.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(auth)):
    if not store.delete_task(tid):
        raise HTTPException(404, "任务不存在")
    return {"deleted": True}


@app.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(auth)):
    scope = str(payload.get("scope") or "finished").strip().lower()
    if scope not in ("finished", "failed", "all"):
        scope = "finished"
    return {"removed": store.clear_tasks(int(payload.get("keep") or 0), scope=scope), "scope": scope}


@app.get("/admin/media")
def admin_media(_=Depends(auth)):
    from urllib.parse import quote
    d = CFG.media_dir
    # 通过任务表反查每个媒体文件对应的提示词与生成账号
    meta_by_file: dict[str, dict] = {}
    for t in store.tasks_snapshot():
        res = t.get("result")
        fname = res.get("filename") if isinstance(res, dict) else None
        if fname:
            prev = meta_by_file.get(fname)
            if not prev or (t.get("created_at") or 0) >= (prev.get("created_at") or 0):
                meta_by_file[fname] = t

    items = []
    total_bytes = 0
    image_count = 0
    video_count = 0
    if os.path.isdir(d):
        for name in os.listdir(d):
            if name.startswith("."):
                continue
            p = os.path.join(d, name)
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(name)[1].lower()
            stat = os.stat(p)
            is_video = ext in VIDEO_FORMATS
            total_bytes += stat.st_size
            if is_video:
                video_count += 1
            else:
                image_count += 1
            tmeta = meta_by_file.get(name) or {}
            item = {
                "name": name,
                "url": media_url(name),
                "bytes": stat.st_size,
                "mtime": int(stat.st_mtime),
                "kind": "video" if is_video else "image",
                "prompt": tmeta.get("prompt") or "",
                "task_id": tmeta.get("id") or "",
                "account": tmeta.get("account") or "",
                "account_label": _account_label_for(tmeta.get("account")) if tmeta.get("account") else "",
            }
            if is_video:
                item["thumbnail_url"] = f"/v1/media/{quote(name, safe='')}/thumbnail?v={source_version(stat)}"
            items.append(item)
    items.sort(key=lambda x: x["mtime"], reverse=True)
    return {
        "media": items,
        "count": len(items),
        "total_bytes": total_bytes,
        "image_count": image_count,
        "video_count": video_count,
    }


@app.post("/admin/media/download-zip")
def download_media_zip(payload: dict = Body(default={}), _=Depends(auth)):
    """批量将选中的媒体文件流式打包为 ZIP 下载（落盘临时文件 + 上限控制，防内存 OOM）。"""
    names = payload.get("names") or []
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list) or not names:
        raise HTTPException(400, "请先选择要打包下载的媒体文件")
    if len(names) > 100:
        raise HTTPException(400, "单次打包最多支持 100 个文件")

    max_total_bytes = 512 * 1024 * 1024  # 单次打包上限 512 MiB
    tmp_fd, tmp_zip = tempfile.mkstemp(prefix="muse-media-", suffix=".zip")
    os.close(tmp_fd)
    added = 0
    total_size = 0
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_STORED) as zf:
            seen: set[str] = set()
            for name in names:
                fn = safe_media_filename(name)
                if not fn or fn in seen:
                    continue
                p, _ = resolve_safe_media_path(f"media://{fn}", CFG.media_dir)
                if not p:
                    continue
                sz = os.path.getsize(p)
                if total_size + sz > max_total_bytes:
                    raise HTTPException(413, "选中文件总大小超过 512 MiB 上限，请分批打包下载")
                zf.write(p, arcname=fn)
                seen.add(fn)
                added += 1
                total_size += sz
        if not added:
            raise HTTPException(404, "未找到可打包的媒体文件")
    except Exception:
        try:
            os.remove(tmp_zip)
        except OSError:
            pass
        raise

    stamp = time.strftime("%Y%m%d-%H%M%S")
    return FileResponse(
        tmp_zip,
        media_type="application/zip",
        filename=f"muse-media-{stamp}.zip",
        background=BackgroundTask(lambda path=tmp_zip: os.path.exists(path) and os.remove(path)),
    )


@app.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = CFG.media_dir
    removed = 0
    errors = []
    for name in names:
        if not isinstance(name, str) or "/" in name or "\\" in name or ".." in name:
            errors.append(f"非法文件名: {name}")
            continue
        p = os.path.join(d, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                _clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@app.post("/admin/media/{name}/extract-frame")
async def admin_extract_video_frame(name: str, payload: dict = Body(default={}), _=Depends(auth)):
    """离线抽取视频首帧/中帧/尾帧或指定秒数帧为纯净无元数据 PNG（零上游请求）。"""
    position = str((payload or {}).get("position") or "last").strip().lower()
    try:
        info = await asyncio.to_thread(extract_video_frame, CFG.media_dir, CFG.data_dir, name, position)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc
    return {
        "ok": True,
        "filename": info["filename"],
        "url": media_url(info["filename"]),
        "media_ref": f"media://{info['filename']}",
        "size": info["size"],
        "position": info["position"],
        "source_video": info["source_video"],
    }


@app.post("/admin/media/concat")
async def admin_concat_videos(payload: dict = Body(default={}), _=Depends(auth)):
    """离线无缝拼接多段视频为完整成片（全程本地处理，零上游风控请求）。"""
    names = (payload or {}).get("names") or (payload or {}).get("filenames") or []
    if not isinstance(names, list) or len(names) < 2:
        raise HTTPException(400, "请至少提供 2 段视频文件名")
    if len(names) > 20:
        raise HTTPException(400, "单次最多拼接 20 段视频")
    try:
        info = await asyncio.to_thread(concat_video_clips, CFG.media_dir, CFG.data_dir, names)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc
    return {
        "ok": True,
        "filename": info["filename"],
        "url": media_url(info["filename"]),
        "media_ref": f"media://{info['filename']}",
        "size": info["size"],
        "clips": info["clips"],
    }


@app.post("/admin/media/upload")
async def admin_upload_media(file: UploadFile = File(...), _=Depends(auth)):
    """上传本地图片或视频到媒体库（校验真实魔数 + 后台线程剥离元数据 + 原子落盘）。"""
    allowed_mimes = {
        "image/png", "image/jpeg", "image/webp", "image/gif",
        "video/mp4", "video/webm", "video/quicktime",
    }
    content = await file.read(MAX_REFERENCE_IMAGE_BYTES + 1)
    if not content:
        raise HTTPException(400, "上传文件为空")
    if len(content) > MAX_REFERENCE_IMAGE_BYTES:
        raise HTTPException(400, f"单个文件不能超过 {MAX_REFERENCE_IMAGE_BYTES // (1024 * 1024)} MiB")

    sniffed = engine._sniff_mime(content)
    if sniffed not in allowed_mimes:
        raise HTTPException(400, f"文件内容校验未通过，仅支持真实图片或视频（检测到：{sniffed or '未知格式'}）")

    def _clean_and_save() -> tuple[str, str, int]:
        os.makedirs(CFG.media_dir, exist_ok=True)
        kind_val = "video" if sniffed.startswith("video/") else "image"
        raw_ext = REFERENCE_MIME_EXT.get(sniffed, ".mp4" if kind_val == "video" else ".png")
        tmp_fd, tmp_in = tempfile.mkstemp(prefix=".up-in-", suffix=raw_ext, dir=CFG.media_dir)
        os.close(tmp_fd)
        try:
            with open(tmp_in, "wb") as f:
                f.write(content)
            cleaned_bytes, final_mime = strip_media_metadata_bytes(tmp_in, CFG.data_dir, force_reencode_image=True)
            final_ext = REFERENCE_MIME_EXT.get(final_mime, raw_ext)
            fname = f"upload_{int(time.time())}_{uuid.uuid4().hex[:6]}{final_ext}"
            out_path = os.path.join(CFG.media_dir, fname)
            out_fd, tmp_out = tempfile.mkstemp(prefix=".up-out-", suffix=final_ext, dir=CFG.media_dir)
            os.close(out_fd)
            try:
                with open(tmp_out, "wb") as f:
                    f.write(cleaned_bytes)
                os.replace(tmp_out, out_path)
            finally:
                if os.path.exists(tmp_out):
                    try:
                        os.remove(tmp_out)
                    except OSError:
                        pass
            return fname, kind_val, len(cleaned_bytes)
        finally:
            if os.path.exists(tmp_in):
                try:
                    os.remove(tmp_in)
                except OSError:
                    pass

    fname, kind, final_size = await asyncio.to_thread(_clean_and_save)
    return {
        "ok": True,
        "filename": fname,
        "url": media_url(fname),
        "media_ref": f"media://{fname}",
        "kind": kind,
        "size": final_size,
    }


@app.get("/admin/accounts/health-summary")
def admin_accounts_health_summary(_=Depends(auth)):
    """汇总账号池健康度、代理出口 IP 去重与异常告警，用于 API 网关健康看板与画布选号。"""
    accs = store.list_accounts()
    ip_groups: dict[str, list[str]] = {}
    proxy_groups: dict[str, list[str]] = {}
    ready_api: list[dict[str, Any]] = []
    cooldown_cnt = 0
    region_mismatch_cnt = 0
    for a in accs:
        aid = a["id"]
        label = a.get("email") or a.get("label") or aid
        iso = a.get("isolation") or {}
        exit_ip = (iso.get("exit_ip") or "").strip()
        if exit_ip:
            ip_groups.setdefault(exit_ip, []).append(label)
        srv = ((a.get("proxy") or {}).get("server") or "").strip().lower()
        if srv:
            proxy_groups.setdefault(srv, []).append(label)
        if iso.get("region_mismatch"):
            region_mismatch_cnt += 1
        if a.get("cooldown_remaining_sec", 0) > 0:
            cooldown_cnt += 1
        if a.get("enabled", True) and (not a.get("pending")) and (a.get("cookie_count", 0) > 0) and a.get("allow_api", True) and a.get("ok") is not False:
            ready_api.append({
                "id": aid,
                "label": label,
                "remark": a.get("remark") or "",
                "region": a.get("region_hint") or iso.get("exit_country") or "",
                "hourly_calls": a.get("hourly_calls", 0),
                "isolation": iso.get("label") or "",
            })
    shared_ips = [{"ip": ip, "count": len(names), "accounts": names[:6]} for ip, names in ip_groups.items() if len(names) > 1]
    shared_proxies = [{"server": srv, "count": len(names)} for srv, names in proxy_groups.items() if len(names) > 1]
    return {
        "total": len(accs),
        "ready_api_count": len(ready_api),
        "ready_api_accounts": ready_api[:80],
        "cooldown_count": cooldown_cnt,
        "region_mismatch_count": region_mismatch_cnt,
        "distinct_exit_ips": len(ip_groups),
        "shared_ip_groups": sorted(shared_ips, key=lambda x: x["count"], reverse=True)[:10],
        "shared_proxy_groups": sorted(shared_proxies, key=lambda x: x["count"], reverse=True)[:10],
    }


@app.get("/admin/canvases")
def admin_list_canvases(_=Depends(auth)):
    return {"canvases": canvases.list_canvases()}


@app.post("/admin/canvases")
def admin_create_canvas(payload: dict = Body(default={}), _=Depends(auth)):
    title = str((payload or {}).get("title") or "").strip() or "新创意画布"
    return canvases.create(title)


@app.get("/admin/canvases/{cid}")
def admin_get_canvas(cid: str, _=Depends(auth)):
    board = canvases.get(cid)
    if not board:
        raise HTTPException(404, "画布不存在")
    return board


@app.put("/admin/canvases/{cid}")
def admin_save_canvas(cid: str, payload: dict = Body(default={}), _=Depends(auth)):
    try:
        return canvases.save(cid, payload or {})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.delete("/admin/canvases/{cid}")
def admin_delete_canvas(cid: str, _=Depends(auth)):
    if not canvases.delete(cid):
        raise HTTPException(404, "画布不存在")
    return {"ok": True, "deleted": cid}


def _front_proxy_url() -> str | None:
    """将全局前置中转代理组装为 requests 可用的代理 URL（若已启用）。"""
    fp = store.get_front_proxy()
    if not fp.get("enabled") or not fp.get("server"):
        return None
    srv = str(fp["server"]).strip()
    user = str(fp.get("username") or "").strip()
    pwd = str(fp.get("password") or "").strip()
    if user and "://" in srv and "@" not in srv.split("://", 1)[1]:
        from urllib.parse import quote
        scheme, rest = srv.split("://", 1)
        cred = quote(user, safe="") + (":" + quote(pwd, safe="") if pwd else "")
        return f"{scheme}://{cred}@{rest}"
    return srv


def _resolve_studio_image_paths(filenames: list[str] | None) -> list[str]:
    """仅允许解析 CFG.media_dir 目录内的安全媒体文件作为视觉参考图，严防路径穿越。"""
    out: list[str] = []
    for raw in (filenames or [])[:4]:
        fn = safe_media_filename(str(raw or ""))
        if not fn:
            continue
        full = os.path.join(CFG.media_dir, fn)
        if os.path.isfile(full):
            out.append(full)
    return out


def _pick_muse_chat_account():
    browser_excluded = _browser_mutex_excluded_ids()
    excluded = browser_excluded | ACCOUNT_POOL.busy_snapshot()
    locked_id = store.active_account_id()
    acc = store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
    )
    if not acc:
        acc = store.pick_account(
            preferred_id=(locked_id if locked_id and locked_id not in browser_excluded else None),
            rotate=not bool(locked_id and locked_id not in browser_excluded),
            exclude_ids=browser_excluded,
            record_use=False,
            for_api=True,
        )
    return acc


def _call_muse_pool_prompt_sync(system_prompt: str, messages: list[dict[str, Any]],
                                image_paths: list[str] | None = None, timeout: int = 75) -> str:
    """使用内置 Muse 账号池完成文本/多模态提示词对话或优化（免外部 API 费用兜底）。"""
    acc = _pick_muse_chat_account()
    if not acc:
        raise RuntimeError("暂无空闲的 Muse API 账号，请在设置中配置外部大模型 API 或稍后重试")
    _apply_human_pace(acc["id"])
    parts: list[str] = []
    if system_prompt:
        parts.append(f"[系统设定]\n{system_prompt}")
    for m in messages[-14:]:
        role = "用户" if m.get("role") == "user" else "助手"
        parts.append(f"{role}：{m.get('content') or ''}")
    full_prompt = "\n\n".join(parts)
    refs = []
    for p in (image_paths or [])[:3]:
        try:
            refs.append(load_local_media_as_data_url(p))
        except Exception:  # noqa: BLE001
            pass
    used_ref = [acc["id"]]
    try:
        out = "".join(safe_chat_stream(
            acc["cookies"], full_prompt, acc.get("cookies_exp"),
            timeout, account_id=acc["id"], used_account_ref=used_ref,
            reference_images=refs or None,
        ))
    except Exception as exc:  # noqa: BLE001
        final_aid = used_ref[0] if used_ref else acc["id"]
        store.record_api_failure(final_aid, str(exc), force_cooldown=isinstance(exc, MuseAuthError))
        raise
    final_aid = used_ref[0] if used_ref else acc["id"]
    store.record_api_success(final_aid)
    return out.strip()


def _run_prompt_llm_sync(
    messages: list[dict[str, Any]],
    system_prompt: str = "",
    *,
    provider_id: str | None = None,
    model: str | None = None,
    purpose: str = "chat",
    temperature: float = 0.65,
    max_tokens: int = 4096,
    reasoning_effort: str = "auto",
) -> tuple[str, str, str, str]:
    """统一执行提示词大模型调用，返回 (content, reasoning, used_provider_name, used_model)。"""
    prov, use_model = llm_providers.resolve_selection(provider_id, model, purpose=purpose)
    if prov is not None:
        content, reasoning = call_external_llm(
            provider=prov,
            model=use_model,
            messages=messages,
            system_prompt=system_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            proxy_url=_front_proxy_url(),
        )
        return content, reasoning, str(prov.get("name") or prov["id"]), use_model
    # 兜底走 Muse 内置账号池
    last_imgs = []
    for m in reversed(messages):
        if m.get("role") == "user" and m.get("image_paths"):
            last_imgs = list(m["image_paths"])
            break
    content = _call_muse_pool_prompt_sync(system_prompt, messages, image_paths=last_imgs)
    return content, "", "Muse 内置账号池", "muse-spark"


@app.post("/admin/canvas/enhance-prompt")
async def admin_canvas_enhance_prompt(payload: dict = Body(default={}), _=Depends(auth)):
    """优先使用外部大模型 API（未配置时自动降级 Muse 账号池）将简短创意扩写为无冲突电影级提示词。"""
    raw = str((payload or {}).get("prompt") or "").strip()
    kind = str((payload or {}).get("kind") or "image").strip().lower()
    edit_mode = str((payload or {}).get("edit_mode") or "").strip().lower()
    aspect_ratio = str((payload or {}).get("aspect_ratio") or "").strip()
    duration = payload.get("duration")
    has_ref = bool((payload or {}).get("has_ref"))
    provider_id = str((payload or {}).get("provider_id") or "").strip() or None
    model = str((payload or {}).get("model") or "").strip() or None
    if not raw:
        raise HTTPException(400, "请先输入简短想法再扩写")

    dur_n = None
    if kind == "video" and duration:
        try:
            v = int(float(duration))
            if v > 0:
                dur_n = v
        except Exception:  # noqa: BLE001
            pass

    sys_p, msgs = build_optimize_messages(
        draft=raw,
        kind=kind,
        aspect_ratio=aspect_ratio,
        duration=dur_n,
        has_ref=has_ref,
        edit_mode=edit_mode,
    )
    try:
        content, _reasoning, used_prov, used_model = await asyncio.to_thread(
            lambda: _run_prompt_llm_sync(
                msgs, sys_p, provider_id=provider_id, model=model, purpose="enhance", temperature=0.6
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"扩写失败: {exc}") from exc

    parsed = parse_optimize_response(content, raw)
    cleaned = (parsed.get("optimized_prompt") or raw).strip().strip('"').strip("'").strip("`")
    return {
        "ok": True,
        "prompt": cleaned or raw,
        "provider": used_prov,
        "model": used_model,
        "score": parsed.get("overall_score"),
        "issues": parsed.get("issues") or [],
        "improvements": parsed.get("improvements") or [],
    }


# =====================================================================
# 外部大模型 API 中心（External LLM Hub）
# =====================================================================

@app.get("/admin/llm/providers")
def admin_llm_list_providers(_=Depends(auth)):
    return llm_providers.list_public()


@app.post("/admin/llm/providers")
def admin_llm_create_provider(payload: dict = Body(default={}), _=Depends(auth)):
    try:
        item = llm_providers.create(payload or {})
        return {"ok": True, "provider": item, "defaults": llm_providers.get_defaults()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.put("/admin/llm/providers/{pid}")
def admin_llm_update_provider(pid: str, payload: dict = Body(default={}), _=Depends(auth)):
    try:
        item = llm_providers.update(pid, payload or {})
        return {"ok": True, "provider": item}
    except KeyError:
        raise HTTPException(404, "API 渠道不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.delete("/admin/llm/providers/{pid}")
def admin_llm_delete_provider(pid: str, _=Depends(auth)):
    try:
        if not llm_providers.delete(pid):
            raise HTTPException(404, "API 渠道不存在")
        return {"ok": True, "deleted": pid, "defaults": llm_providers.get_defaults()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.put("/admin/llm/defaults")
def admin_llm_set_defaults(payload: dict = Body(default={}), _=Depends(auth)):
    try:
        defs = llm_providers.set_defaults(payload or {})
        return {"ok": True, "defaults": defs}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@app.post("/admin/llm/probe-models")
async def admin_llm_probe_models(payload: dict = Body(default={}), _=Depends(auth)):
    """无需先保存即可直接按表单里的 Base URL + Key 拉取远程可用模型列表。"""
    p = payload or {}
    pid = str(p.get("provider_id") or "").strip()
    existing = llm_providers.get_raw(pid) if pid else None
    raw_key = str(p.get("api_key") or "").strip()
    if (not raw_key or "***" in raw_key) and existing:
        raw_key = str(existing.get("api_key") or "")
    temp_prov = {
        "protocol": str(p.get("protocol") or (existing or {}).get("protocol") or "openai").strip().lower(),
        "base_url": str(p.get("base_url") or (existing or {}).get("base_url") or "").strip(),
        "api_key": raw_key,
        "use_proxy": bool(p.get("use_proxy") if "use_proxy" in p else (existing or {}).get("use_proxy", False)),
        "timeout": 25,
    }
    if not temp_prov["base_url"]:
        raise HTTPException(400, "请先填写 API Base URL")
    try:
        models = await asyncio.to_thread(fetch_provider_models, temp_prov, _front_proxy_url())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"拉取模型失败: {exc}") from exc
    return {"ok": True, "models": models, "count": len(models)}


@app.post("/admin/llm/providers/{pid}/fetch-models")
async def admin_llm_fetch_models(pid: str, _=Depends(auth)):
    prov = llm_providers.get_raw(pid)
    if not prov:
        raise HTTPException(404, "API 渠道不存在")
    try:
        models = await asyncio.to_thread(fetch_provider_models, prov, _front_proxy_url())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"拉取模型列表失败: {exc}") from exc
    return {"ok": True, "models": models, "count": len(models)}


@app.post("/admin/llm/providers/{pid}/test")
async def admin_llm_test_provider(pid: str, payload: dict = Body(default={}), _=Depends(auth)):
    prov = llm_providers.get_raw(pid)
    if not prov:
        raise HTTPException(404, "API 渠道不存在")
    test_model = str((payload or {}).get("model") or "").strip()
    try:
        res = await asyncio.to_thread(test_provider_connection, prov, test_model, _front_proxy_url())
        return res
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"连通性测试失败: {exc}") from exc


# =====================================================================
# AI 导演提示词工坊（持久化多轮对话 + 自动续接 + 5 维自动优化 + 长期记忆）
# =====================================================================

@app.get("/admin/prompt-studio/meta")
def admin_prompt_studio_meta(_=Depends(auth)):
    data = llm_providers.list_public()
    return {
        "modes": DIRECTOR_MODES,
        "providers": data["providers"],
        "defaults": data["defaults"],
        "presets": data["presets"],
    }


@app.get("/admin/prompt-studio/sessions")
def admin_prompt_studio_list(canvas_id: str = "", q: str = "", _=Depends(auth)):
    return prompt_studio.list_sessions(canvas_id=canvas_id, query=q)


@app.post("/admin/prompt-studio/sessions")
def admin_prompt_studio_create(payload: dict = Body(default={}), _=Depends(auth)):
    defs = llm_providers.get_defaults()
    p = payload or {}
    session = prompt_studio.create(
        title=str(p.get("title") or ""),
        mode=str(p.get("mode") or "video"),
        canvas_id=str(p.get("canvas_id") or ""),
        provider_id=str(p.get("provider_id") or defs.get("chat_provider_id") or BUILTIN_MUSE_PROVIDER_ID),
        model=str(p.get("model") or defs.get("chat_model") or "muse-spark"),
        style_bible=str(p.get("style_bible") or ""),
    )
    return {"ok": True, "session": session}


@app.get("/admin/prompt-studio/resume")
def admin_prompt_studio_resume(canvas_id: str = "", _=Depends(auth)):
    defs = llm_providers.get_defaults()
    session = prompt_studio.resume(
        canvas_id=canvas_id,
        default_provider_id=str(defs.get("chat_provider_id") or BUILTIN_MUSE_PROVIDER_ID),
        default_model=str(defs.get("chat_model") or "muse-spark"),
    )
    return {"ok": True, "session": session}


@app.get("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_get(sid: str, _=Depends(auth)):
    s = prompt_studio.get(sid, touch_active=True)
    if not s:
        raise HTTPException(404, "对话会话不存在")
    return {"ok": True, "session": s}


@app.put("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_update(sid: str, payload: dict = Body(default={}), _=Depends(auth)):
    try:
        s = prompt_studio.update(sid, payload or {})
        return {"ok": True, "session": s}
    except KeyError:
        raise HTTPException(404, "对话会话不存在") from None


@app.delete("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_delete(sid: str, _=Depends(auth)):
    if not prompt_studio.delete(sid):
        raise HTTPException(404, "对话会话不存在")
    return {"ok": True, "deleted": sid}


@app.post("/admin/prompt-studio/sessions/{sid}/truncate")
def admin_prompt_studio_truncate(sid: str, payload: dict = Body(default={}), _=Depends(auth)):
    mid = str((payload or {}).get("message_id") or "").strip()
    if not mid:
        raise HTTPException(400, "缺少 message_id")
    try:
        s = prompt_studio.truncate_from(sid, mid)
        return {"ok": True, "session": s}
    except KeyError:
        raise HTTPException(404, "对话会话不存在") from None


def _compact_session_memory_sync(sid: str, provider_id: str | None = None, model: str | None = None,
                                 keep_recent: int = 8) -> dict[str, Any]:
    s = prompt_studio.get(sid)
    if not s:
        raise KeyError("会话不存在")
    msgs = s.get("messages") or []
    compacted_until = int(s.get("compacted_until") or 0)
    target_end = max(0, len(msgs) - keep_recent)
    if target_end <= compacted_until:
        return s
    slice_msgs = msgs[compacted_until:target_end]
    sys_p, req_msgs = build_compaction_messages(
        s.get("memory_summary") or "",
        s.get("style_bible") or "",
        slice_msgs,
    )
    raw, _, _, _ = _run_prompt_llm_sync(
        req_msgs, sys_p,
        provider_id=provider_id or s.get("provider_id") or None,
        model=model or s.get("model") or None,
        purpose="chat",
        temperature=0.3,
        max_tokens=1200,
    )
    mem_txt = s.get("memory_summary") or ""
    bible_txt = s.get("style_bible") or ""
    m = re.search(r"\{[\s\S]*\}", raw or "")
    if m:
        try:
            obj = json.loads(m.group(0))
            if obj.get("memory_summary"):
                mem_txt = str(obj["memory_summary"])
            if obj.get("style_bible"):
                bible_txt = str(obj["style_bible"])
        except Exception:  # noqa: BLE001
            mem_txt = raw[:2000]
    elif raw:
        mem_txt = raw[:2000]
    return prompt_studio.set_compaction(sid, mem_txt, target_end, style_bible=bible_txt or None)


@app.post("/admin/prompt-studio/sessions/{sid}/compact")
async def admin_prompt_studio_compact(sid: str, payload: dict = Body(default={}), _=Depends(auth)):
    p = payload or {}
    try:
        s = await asyncio.to_thread(
            _compact_session_memory_sync,
            sid,
            str(p.get("provider_id") or "").strip() or None,
            str(p.get("model") or "").strip() or None,
            int(p.get("keep_recent") if p.get("keep_recent") is not None else 6),
        )
        return {"ok": True, "session": s}
    except KeyError:
        raise HTTPException(404, "对话会话不存在") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"提炼长期记忆失败: {exc}") from exc


@app.post("/admin/prompt-studio/optimize")
async def admin_prompt_studio_optimize(payload: dict = Body(default={}), _=Depends(auth)):
    """对当前提示词做 5 维质量诊断评分 + 自动去冲突改写。"""
    p = payload or {}
    draft = str(p.get("prompt") or "").strip()
    if not draft:
        raise HTTPException(400, "请先输入待优化的提示词")
    kind = str(p.get("kind") or "video").strip().lower()
    aspect_ratio = str(p.get("aspect_ratio") or "").strip()
    duration = p.get("duration")
    dur_n = None
    if kind == "video" and duration:
        try:
            v = int(float(duration))
            if v > 0:
                dur_n = v
        except Exception:  # noqa: BLE001
            pass
    sys_p, msgs = build_optimize_messages(
        draft=draft,
        kind=kind,
        aspect_ratio=aspect_ratio,
        duration=dur_n,
        has_ref=bool(p.get("has_ref")),
        edit_mode=str(p.get("edit_mode") or ""),
        goal=str(p.get("goal") or ""),
    )
    try:
        content, reasoning, used_prov, used_model = await asyncio.to_thread(
            lambda: _run_prompt_llm_sync(
                msgs, sys_p,
                provider_id=str(p.get("provider_id") or "").strip() or None,
                model=str(p.get("model") or "").strip() or None,
                purpose="enhance",
                temperature=float(p.get("temperature") if p.get("temperature") is not None else 0.55),
                max_tokens=int(p.get("max_tokens") or 4096),
                reasoning_effort=str(p.get("reasoning_effort") or "auto"),
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"自动优化失败: {exc}") from exc
    result = parse_optimize_response(content, draft)
    result["provider"] = used_prov
    result["model"] = used_model
    result["reasoning"] = reasoning
    return {"ok": True, **result}


@app.post("/admin/prompt-studio/sessions/{sid}/chat")
async def admin_prompt_studio_chat(sid: str, payload: dict = Body(default={}), _=Depends(auth)):
    """流式多轮导演提示词对话（SSE），自动持久化历史与超长上下文滚动记忆。"""
    s = prompt_studio.get(sid)
    if not s:
        raise HTTPException(404, "对话会话不存在")
    p = payload or {}
    user_text = str(p.get("message") or "").strip()
    if not user_text:
        raise HTTPException(400, "请输入对话内容")

    mode = str(p.get("mode") or s.get("mode") or "video").strip()
    provider_id = str(p.get("provider_id") or s.get("provider_id") or "").strip() or None
    model = str(p.get("model") or s.get("model") or "").strip() or None
    req_params = normalize_studio_params(p.get("params"), s.get("params"))
    if isinstance(p.get("params"), dict):
        prompt_studio.update(sid, {"params": req_params})
    canvas_ctx = p.get("canvas_context") if isinstance(p.get("canvas_context"), dict) else {}
    raw_images = p.get("images") if isinstance(p.get("images"), list) else []
    safe_img_names = [fn for fn in (safe_media_filename(str(x or "")) for x in raw_images[:4]) if fn]
    img_paths = _resolve_studio_image_paths(safe_img_names)

    # 先落盘用户消息，确保断网/刷新都不丢
    prov, use_model = llm_providers.resolve_selection(provider_id, model, purpose="chat")
    used_pid = prov["id"] if prov else BUILTIN_MUSE_PROVIDER_ID
    used_pname = str(prov.get("name") or prov["id"]) if prov else "Muse 内置账号池"
    user_msg = prompt_studio.append_message(
        sid, "user", user_text,
        images=safe_img_names,
        provider_id=used_pid,
        model=use_model,
        mode=mode,
    )
    # 重新读取完整会话，按用户配置的上下文轮数拼装滚动记忆 + 最近窗口消息
    s_latest = prompt_studio.get(sid) or s
    all_msgs = s_latest.get("messages") or []
    compacted_until = int(s_latest.get("compacted_until") or 0)
    win_msg_count = max(4, int(req_params.get("context_turns") or 16) * 2)
    window_msgs = all_msgs[max(compacted_until, len(all_msgs) - win_msg_count):]
    llm_msgs: list[dict[str, Any]] = []
    for m in window_msgs:
        item: dict[str, Any] = {"role": m.get("role") or "user", "content": m.get("content") or ""}
        if m.get("id") == user_msg["id"] and img_paths:
            item["image_paths"] = img_paths
        elif m.get("images"):
            # 较早轮次只保留文字引用，避免每轮重复传多张大 Base64 撑爆请求体
            item["content"] = f"[曾附图 {len(m['images'])} 张]\n" + item["content"]
        llm_msgs.append(item)

    sys_prompt = build_director_system_prompt(
        mode=mode,
        canvas_context=canvas_ctx,
        style_bible=s_latest.get("style_bible") or "",
        memory_summary=s_latest.get("memory_summary") or "",
        output_lang=str(req_params.get("output_lang") or "zh"),
        prompt_detail=str(req_params.get("prompt_detail") or "standard"),
        custom_system=str(req_params.get("custom_system") or ""),
    )
    def_kind = str(canvas_ctx.get("kind") or ("image" if mode == "image" else "video"))
    def_ratio = str(canvas_ctx.get("aspect_ratio") or "")
    try:
        def_dur = int(float(canvas_ctx.get("duration") or 5))
    except Exception:  # noqa: BLE001
        def_dur = 5

    q: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _sse_line(event: str, data: dict[str, Any]) -> str:
        return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    def _worker():
        t_start = time.monotonic()
        content_acc: list[str] = []
        reason_acc: list[str] = []
        try:
            q.put({"event": "meta", "data": {
                "user_message": user_msg,
                "provider_id": used_pid,
                "provider_name": used_pname,
                "model": use_model,
                "mode": mode,
                "params": req_params,
            }})
            if prov is not None:
                for chunk in stream_external_llm(
                    provider=prov,
                    model=use_model,
                    messages=llm_msgs,
                    system_prompt=sys_prompt,
                    temperature=float(req_params.get("temperature") or 0.7),
                    max_tokens=int(req_params.get("max_tokens") or 4096),
                    reasoning_effort=str(req_params.get("reasoning_effort") or "auto"),
                    proxy_url=_front_proxy_url(),
                ):
                    t = chunk.get("text") or ""
                    if not t:
                        continue
                    if chunk.get("type") == "reasoning":
                        reason_acc.append(t)
                        q.put({"event": "reasoning", "data": {"text": t}})
                    else:
                        content_acc.append(t)
                        q.put({"event": "delta", "data": {"text": t}})
            else:
                # Muse 内置账号池流式输出
                acc = _pick_muse_chat_account()
                if not acc:
                    raise RuntimeError("暂无空闲的 Muse API 账号，请在右上角「⚙ API」配置 DeepSeek/OpenAI 等大模型")
                _apply_human_pace(acc["id"])
                flat_parts = [f"[系统设定]\n{sys_prompt}"]
                for m in llm_msgs[-12:]:
                    flat_parts.append(f"{'用户' if m['role'] == 'user' else '助手'}：{m['content']}")
                refs = []
                for pth in img_paths[:3]:
                    try:
                        refs.append(load_local_media_as_data_url(pth))
                    except Exception:  # noqa: BLE001
                        pass
                used_ref = [acc["id"]]
                try:
                    for ch in safe_chat_stream(
                        acc["cookies"], "\n\n".join(flat_parts), acc.get("cookies_exp"),
                        90, account_id=acc["id"], used_account_ref=used_ref,
                        reference_images=refs or None,
                    ):
                        if ch:
                            content_acc.append(ch)
                            q.put({"event": "delta", "data": {"text": ch}})
                    store.record_api_success(used_ref[0] if used_ref else acc["id"])
                except Exception as exc:  # noqa: BLE001
                    store.record_api_failure(
                        used_ref[0] if used_ref else acc["id"],
                        str(exc),
                        force_cooldown=isinstance(exc, MuseAuthError),
                    )
                    raise

            full_content = "".join(content_acc).strip()
            full_reasoning = "".join(reason_acc).strip()
            latency_ms = int((time.monotonic() - t_start) * 1000)
            cards = extract_prompt_cards(
                full_content,
                default_kind=def_kind,
                default_ratio=def_ratio,
                default_duration=def_dur,
            )
            assistant_msg = prompt_studio.append_message(
                sid, "assistant", full_content,
                reasoning=full_reasoning,
                prompt_cards=cards,
                provider_id=used_pid,
                model=use_model,
                mode=mode,
                latency_ms=latency_ms,
                reasoning_effort=str(req_params.get("reasoning_effort") or "auto"),
            )
            # 当未压缩消息超过 22 条时，后台静默自动提炼长期滚动记忆，永不丢失早期设定
            cur_s = prompt_studio.get(sid) or {}
            uncompacted = len(cur_s.get("messages") or []) - int(cur_s.get("compacted_until") or 0)
            if uncompacted >= 22:
                threading.Thread(
                    target=lambda: _compact_session_memory_sync(sid, used_pid, use_model, keep_recent=10),
                    daemon=True,
                ).start()
            q.put({"event": "done", "data": {
                "message": assistant_msg,
                "prompt_cards": cards,
                "session_title": cur_s.get("title") or "",
            }})
        except Exception as exc:  # noqa: BLE001
            q.put({"event": "error", "data": {"error": str(exc)}})
        finally:
            q.put(None)

    threading.Thread(target=_worker, daemon=True).start()

    async def _gen():
        while True:
            item = await asyncio.to_thread(q.get)
            if item is None:
                break
            yield _sse_line(item["event"], item["data"])

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=_SSE_HEADERS)


# =====================================================================
# Muse 生成遇反问/选项时的「原线程点击续接 / AI 自动决策纠错」接口
# =====================================================================

@app.post("/admin/tasks/{task_id}/reply")
async def admin_task_reply_continue(task_id: str, payload: dict = Body(default={}), _=Depends(auth)):
    """当 Muse 生成任务停在反问或给出 A/B/C 选项时，直接在原线程点击选项、发送自定义回复，或由 AI 自动决策续接。"""
    task = store.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    p = payload or {}
    choice = str(p.get("choice") or "").strip()
    reply = str(p.get("reply") or "").strip()
    auto_resolve = bool(p.get("auto_resolve"))
    reason = ""

    muse_reply = str(task.get("muse_reply") or task.get("error") or "")
    muse_choices = list(task.get("muse_choices") or [])
    thread_url = str(task.get("muse_thread_url") or "").strip()
    orig_account_id = str(task.get("muse_account_id") or task.get("account") or "").strip() or None
    kind = "video" if task.get("kind") == "video" else "image"

    if auto_resolve and not choice and not reply:
        sys_p, msgs = build_muse_conflict_resolver_messages(
            original_prompt=str(task.get("prompt") or ""),
            muse_reply=muse_reply,
            choices=muse_choices,
            kind=kind,
            aspect_ratio=str(task.get("aspect_ratio") or ""),
            duration=task.get("duration"),
        )
        try:
            raw, _, _, _ = await asyncio.to_thread(
                lambda: _run_prompt_llm_sync(
                    msgs, sys_p,
                    provider_id=str(p.get("provider_id") or "").strip() or None,
                    model=str(p.get("model") or "").strip() or None,
                    purpose="enhance",
                    temperature=0.2,
                    max_tokens=600,
                )
            )
            m = re.search(r"\{[\s\S]*\}", raw or "")
            obj = json.loads(m.group(0)) if m else {}
            choice = str(obj.get("selected_choice") or "").strip()
            reply = str(obj.get("reply_text") or "").strip()
            reason = str(obj.get("reason") or "").strip()
        except Exception:  # noqa: BLE001
            # 兜底策略：若有选项则优先选第一项可执行单段方案，否则直接下发强制执行指令
            if muse_choices:
                choice = muse_choices[0]
            reply = choice or "请直接采用单段最优可执行方案立即开始生成，不要再停下反问确认。"
            reason = "已自动选择推荐方案并下发立即生成指令"

    send_text = reply or choice
    if not send_text:
        raise HTTPException(400, "请选择一个选项或输入后续回复内容")

    # 校验原账号是否仍可用；仅当有真实 thread_url 且原账号可用时才能精准回到原线程
    use_thread_url = ""
    use_account_id = orig_account_id
    if thread_url and orig_account_id:
        acc_obj = store.get_account(orig_account_id)
        if acc_obj and acc_obj.get("enabled", True) and acc_obj.get("cookies"):
            use_thread_url = thread_url
        else:
            use_account_id = None

    if use_thread_url:
        effective_prompt = send_text
    else:
        # 旧任务或原账号不可用时，把原提示词 + 用户最新决策合并为一个无冲突新任务
        effective_prompt = (
            f"{task.get('prompt') or ''}\n\n"
            f"【冲突处理与最终决策（请严格照此立即直接生成，切勿再次反问）】：{send_text}"
        )

    store.update_task(
        task_id,
        status="processing",
        progress=15,
        error="",
        needs_input=False,
        last_reply=send_text,
        auto_resolve_reason=reason,
    )

    def _worker():
        timing = TaskTiming(store, task_id)

        def _on_acquired():
            timing.acquired()
            store.update_task(task_id, progress=20)

        try:
            timeout = CFG.video_timeout if kind == "video" else CFG.image_timeout
            res, acc_id = _run_generation(
                effective_prompt,
                kind,
                timeout,
                account_id=use_account_id,
                preferred_account_id=use_account_id,
                on_progress=lambda pr: store.update_task(task_id, progress=pr),
                on_acquired=_on_acquired,
                on_account=timing.account,
                on_queue=timing.queued,
                on_error=timing.error,
                continue_thread_url=use_thread_url or None,
                click_choice=(choice if use_thread_url else None),
            )
            fin = timing.finish()
            u = media_url(res["filename"])
            th_id = str(task.get("thread_id") or "")
            ver_num = task.get("version") or 1
            if th_id:
                try:
                    ver = threads.append_media_version(
                        th_id, task_id=task_id, kind=kind,
                        filename=res["filename"], url=u,
                        prompt=str(task.get("prompt") or ""),
                        edit_mode=str(task.get("edit_mode") or "create"),
                        aspect_ratio=str(task.get("aspect_ratio") or ""),
                        duration=task.get("duration"),
                        account_id=acc_id or "",
                    )
                    ver_num = ver.get("version", ver_num)
                except Exception:  # noqa: BLE001
                    pass
            result_obj = {
                "url": u,
                "filename": res["filename"],
                "size": res["size"],
                "bytes": res["size"],
                "kind": res["kind"],
                "thread_id": th_id,
                "version": ver_num,
            }
            upd = dict(
                status="completed",
                progress=100,
                account=acc_id,
                needs_input=False,
                url=u,
                result=result_obj,
                **fin,
            )
            if kind == "video":
                upd["video"] = {"url": u}
            store.update_task(task_id, **upd)
            _notify_macos("Muse Hub 续接生成完成", f"任务已完成：{send_text[:40]}")
        except Exception as exc:  # noqa: BLE001
            fin = timing.finish()
            extra_refusal = _refusal_task_fields(exc)
            store.update_task(task_id, status="failed", error=str(exc), **extra_refusal, **fin)
            _notify_macos("Muse Hub 续接生成失败", str(exc)[:80])

    threading.Thread(target=_worker, daemon=True).start()
    return {
        "ok": True,
        "task_id": task_id,
        "selected_choice": choice,
        "resolved_reply": send_text,
        "reason": reason,
        "in_same_thread": bool(use_thread_url),
    }


@app.get("/admin/threads")
def admin_list_threads(kind: str | None = None, limit: int = 50, _=Depends(auth)):
    return {"threads": threads.list_threads(limit=max(1, min(200, limit)), kind=kind)}


@app.get("/admin/threads/{tid}")
def admin_get_thread(tid: str, _=Depends(auth)):
    th = threads.get(tid)
    if not th:
        raise HTTPException(404, "创作会话不存在")
    return th


@app.delete("/admin/threads/{tid}")
def admin_delete_thread(tid: str, _=Depends(auth)):
    if not threads.delete(tid):
        raise HTTPException(404, "创作会话不存在")
    return {"ok": True, "deleted": tid}


@app.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        _clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")


# ------------------------- 前端页面 -------------------------
STATIC_DIR = os.path.join(BASE_DIR, "web")


@app.get("/static/{path:path}")
def static_files(path: str, request: Request):
    full = os.path.normpath(os.path.join(STATIC_DIR, path))
    if not full.startswith(os.path.normpath(STATIC_DIR) + os.sep):
        raise HTTPException(400, "invalid path")
    if not os.path.isfile(full):
        raise HTTPException(404, "not found")
    st = os.stat(full)
    etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    ctype = ("text/css" if full.endswith(".css")
             else "application/javascript" if full.endswith(".js")
             else "image/svg+xml" if full.endswith(".svg")
             else "application/json" if full.endswith(".json")
             else "text/html; charset=utf-8" if full.endswith(".html")
             else "application/octet-stream")
    return FileResponse(full, media_type=ctype, headers={"Cache-Control": "no-cache", "ETag": etag})


@app.get("/manifest.json")
def web_manifest():
    p = os.path.join(STATIC_DIR, "manifest.json")
    if not os.path.isfile(p):
        raise HTTPException(404, "manifest missing")
    return FileResponse(p, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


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


@app.get("/admin/network-info")
def network_info(_=Depends(auth)):
    lan_ips = _detect_lan_ips()
    ts = _detect_tailscale()
    port = CFG.port
    lan_enabled = CFG.host in ("0.0.0.0", "::")
    public_base = (CFG.public_base or "").strip().rstrip("/")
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
        "host": CFG.host,
        "port": port,
        "lan_enabled": lan_enabled,
        "lan_ips": lan_ips,
        "tailscale": ts,
        "public_base": public_base,
        "urls": urls,
    }


@app.post("/admin/network-mode")
def update_network_mode(payload: dict = Body(...), _=Depends(auth)):
    changes = []
    if "lan_enabled" in payload:
        target_host = "0.0.0.0" if bool(payload.get("lan_enabled")) else "127.0.0.1"
        _persist_env("MUSE2API_HOST", target_host)
        changes.append(f"MUSE2API_HOST={target_host}")
    if "public_base" in payload and payload.get("public_base") is not None:
        pb = str(payload.get("public_base")).strip().rstrip("/")
        _persist_env("MUSE2API_PUBLIC_BASE", pb)
        CFG.public_base = pb
        changes.append("MUSE2API_PUBLIC_BASE")
    return {
        "ok": True,
        "changes": changes,
        "restart_required": "lan_enabled" in payload,
        "message": "配置已写入 .env；若切换了监听地址请重启服务生效",
    }


@app.post("/admin/server/restart")
def restart_server_self(_=Depends(auth)):
    """网页端一键重启本地后台服务（无需手动执行命令行脚本）。"""
    import subprocess
    script = os.path.join(BASE_DIR, "start.sh")
    if not os.path.isfile(script):
        raise HTTPException(400, "当前运行环境无 start.sh（如为 Docker 部署请由容器编排重启）")
    cmd = f"sleep 0.6; cd {json.dumps(BASE_DIR)} && /bin/bash ./start.sh restart >/dev/null 2>&1"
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
        if ip.is_loopback or ip.is_private or ip.is_link_local:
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
    cfg = store.get_setting("remote_sync", {}) or {}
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
    cfg = store.get_setting("remote_sync", {}) or {}
    if not cfg.get("auto_sync") or not (cfg.get("remote_url") or "").strip():
        return

    def _run():
        try:
            _run_auto_sync_once()
        except Exception as exc:  # noqa: BLE001
            log.warning("自动远程同步失败: %s", exc)

    threading.Thread(target=_run, daemon=True, name="muse-auto-sync").start()


async def _periodic_sync_loop():
    """后台定时双向拉取与推送循环（每 45 秒静默同步一次，确保 Mac / VPS / Cloudflare 三端全自动一致）。"""
    await asyncio.sleep(4)
    while True:
        try:
            cfg = store.get_setting("remote_sync", {}) or {}
            if cfg.get("auto_sync") and (cfg.get("remote_url") or "").strip():
                res = await asyncio.to_thread(_run_auto_sync_once)
                if isinstance(res, dict):
                    loc = res.get("local") or {}
                    rem = res.get("remote") or {}
                    if (loc.get("added") or loc.get("updated") or rem.get("added") or rem.get("updated")):
                        log.info("【多端自动同步】%s", res.get("message") or "已同步")
        except Exception as exc:  # noqa: BLE001
            log.warning("【多端定时同步】异常: %s", exc)
        await asyncio.sleep(45)


@app.get("/admin/sync/export")
def export_sync_snapshot(_=Depends(auth)):
    return store.export_sync_snapshot()


@app.post("/admin/sync/merge")
def merge_sync_snapshot_endpoint(payload: dict = Body(...), _=Depends(auth)):
    accounts = payload.get("accounts")
    deleted = payload.get("deleted")
    if not isinstance(accounts, list):
        raise HTTPException(400, "accounts 必须是列表")
    local_cfg = store.get_setting("remote_sync", {}) or {}
    # 双方均同意才同步代理：本机关闭 include_proxy 时永远拒绝远端覆盖本机代理
    local_allow = bool(local_cfg.get("include_proxy", False))
    req_inc = payload.get("include_proxy")
    include_proxy = local_allow and (bool(req_inc) if req_inc is not None else True)
    res = store.merge_sync_snapshot(
        accounts,
        deleted if isinstance(deleted, dict) else None,
        include_proxy=include_proxy,
    )
    snap = store.export_sync_snapshot()
    return {"ok": True, "summary": res, "snapshot": snap}


@app.get("/admin/sync/config")
def get_sync_config(_=Depends(auth)):
    cfg = store.get_setting("remote_sync", {}) or {}
    return {
        "remote_url": cfg.get("remote_url") or "",
        "has_key": bool(cfg.get("remote_key")),
        "auto_sync": bool(cfg.get("auto_sync")),
        "include_proxy": bool(cfg.get("include_proxy", False)),
        "last_sync_at": cfg.get("last_sync_at"),
        "last_result": cfg.get("last_result") or "",
    }


@app.put("/admin/sync/config")
def put_sync_config(payload: dict = Body(...), _=Depends(auth)):
    prev = store.get_setting("remote_sync", {}) or {}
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
    store.set_setting("remote_sync", new_cfg)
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

    cfg = store.get_setting("remote_sync", {}) or {}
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

    local_summary = store.merge_sync_snapshot(
        remote_snap.get("accounts") or [],
        remote_snap.get("deleted") if isinstance(remote_snap.get("deleted"), dict) else None,
        include_proxy=include_proxy,
    )
    merged_snap = store.export_sync_snapshot()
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
    # 定时空同步不再每 45 秒重写 settings.json，仅在有实际变更、手动触发或间隔超 10 分钟时落盘
    prev_sync_at = int(cfg.get("last_sync_at") or 0)
    if (not periodic) or any_change or (now_ts - prev_sync_at >= 600):
        store.set_setting("remote_sync", {
            "remote_url": remote_url,
            "remote_key": remote_key,
            "auto_sync": bool(cfg.get("auto_sync")),
            "include_proxy": include_proxy,
            "last_sync_at": now_ts,
            "last_result": msg,
        })
    return {
        "ok": True,
        "local": local_summary,
        "remote": remote_summary,
        "last_sync_at": now_ts,
        "message": msg,
    }


@app.post("/admin/sync/remote")
def sync_with_remote(payload: dict = Body(default={}), _=Depends(auth)):
    """与远程 Muse Hub 节点执行双向增量同步（拉取合并后推送回远端）。"""
    return _execute_remote_sync(payload, periodic=False)


def _admin_html() -> str:
    for p in (os.path.join(STATIC_DIR, "index.html"), os.path.join(BASE_DIR, "admin.html")):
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


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(_admin_html(), headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"})


@app.get("/classic", response_class=HTMLResponse)
def classic_admin_page():
    p = os.path.join(BASE_DIR, "admin.html")
    with open(p, encoding="utf-8") as f:
        return HTMLResponse(f.read(), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})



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
        with _account_operation(aid) as acc:
            if not acc.get("cookies"):
                return {"ok": False, "id": aid, "label": acc.get("label", aid), "error": "账号无有效 cookie"}
            should_wake = (not getattr(CFG, "conservative_mode", False)) if wake_vm is None else wake_vm
            res = engine.renew_session_http(acc["cookies"], acc.get("cookies_exp"), wake_vm=should_wake,
                                            **({"proxy": _account_proxy(acc)} if _account_proxy(acc) else {}))
            meta = res.get("session_meta") or {}
            res_ok = bool(res.get("ok"))
            store.update_account(
                aid,
                cookies=res["cookies"],
                cookies_exp=res["cookies_exp"],
                ok=res_ok,
                synced_at=int(time.time()),
                session_meta=meta,
            )
            vm_state = res.get("vm_state") or "RUNNING"
            store.touch_keepalive(
                aid,
                res_ok,
                f"会话有效 · 自动保活 (VM: {vm_state})"
                if res_ok
                else f"保活状态异常 ({res.get('status') or 'unknown'})",
            )
            quota = acc.get("quota")
            if check_quota:
                try:
                    http_q = fetch_muse_quota_http(res["cookies"], proxy=_account_proxy(acc))
                    if isinstance(http_q, dict) and http_q.get("found"):
                        http_q["checked_at"] = int(time.time())
                        quota = http_q
                        store.update_account(aid, quota=quota)
                    elif GEN_LOCK.acquire(blocking=False):
                        try:
                            engine.start()
                            quota = engine.quota(res["cookies"], res["cookies_exp"],
                                                 account_id=aid, prefer_http=False)
                            if not quota.get("found"):
                                raise MuseGenerationError("额度面板未读到有效数据；旧缓存未覆盖")
                            quota["checked_at"] = int(time.time())
                            store.update_account(aid, quota=quota)
                        finally:
                            GEN_LOCK.release()
                except Exception as qe:  # noqa: BLE001
                    log.warning("读取账号 %s 额度失败: %s", aid, qe)
            updated = store.get_account(aid) or {}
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
        store.touch_keepalive(aid, False, f"保活认证失败: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc)}
    except MuseSessionUnavailable as exc:
        _persist_session_cookies(aid, exc.cookies, exc.cookies_exp)
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
        return {"ok": False, "id": aid, "error": str(exc), "cookies_rotated": exc.rotated}
    except Exception as exc:
        store.touch_keepalive(aid, None, f"保活未确认（保留账号状态）: {str(exc)[:200]}")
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
            include_disabled = getattr(CFG, "keepalive_disabled_accounts", False)
            conservative = getattr(CFG, "conservative_mode", False)
            ab_cfg = store.get_antiban_config()
            same_proxy_limit = bool(ab_cfg.get("same_proxy_one_per_cycle", True)) and not force
            interval_min = int(ab_cfg.get("keepalive_interval_min", 15))
            interval_sec = 12 * 3600 if conservative else 6 * 3600
            expiry_window = 24 * 3600 if conservative else 36 * 3600
            accounts = [
                a for a in store.list_accounts()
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
                if aid in ACCOUNT_POOL.busy_snapshot() or aid in profiles.list_open_browsers():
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

                log.info("【自动保活】正在为账号 %s (%s) 执行轻量续期...", label, aid)
                res = await asyncio.to_thread(_probe_account_sync, aid, False)
                results.append(res)
                log.info("【自动保活】账号 %s 执行结果: ok=%s expires_at=%s", label, res.get("ok"), res.get("expires_at"))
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
    if getattr(engine, "current_acc_id", None) and engine.page is not None:
        return
    if not GEN_LOCK.acquire(blocking=False):
        return
    acc = None
    try:
        acc = ACCOUNT_POOL.acquire(rotate=False, timeout=0.1, record_use=False)
        log.info("【浏览器预热】正在后台预热账号 %s (%s) 的热备标签页...", acc.get("label"), acc["id"])
        _bind_account_proxy(acc)
        refreshed = _renew_and_persist(acc["id"], wake_vm=True, force=False) or acc
        engine.start()
        engine.ensure_page(refreshed["cookies"], refreshed.get("cookies_exp"), account_id=acc["id"])
        log.info("【浏览器预热】账号 %s (%s) 热备标签页与 WebSocket 已就绪", acc.get("label"), acc["id"])
    except Exception as exc:  # noqa: BLE001
        log.warning("【浏览器预热】预热异常: %s", exc)
    finally:
        # Warmup runs in a worker thread; do not retain its account reservation or page.
        engine.close_current_page()
        _clear_account_proxy()
        if acc:
            ACCOUNT_POOL.release(acc["id"])
        GEN_LOCK.release()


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
    cfg = store.get_auto_relogin_config()
    lead_h = int(cfg.get("lead_hours") or 6)
    max_fails = int(cfg.get("max_consecutive_fails") or 3)
    open_map = profiles.list_open_browsers()
    all_accounts = store.list_accounts()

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
    cfg = store.get_auto_relogin_config()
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
            accounts = store.list_accounts()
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

                if profiles.is_account_open(aid):
                    skipped.append({"id": aid, "label": label, "reason": "独立可见 Chrome 窗口打开中"})
                    continue
                if aid in ACCOUNT_POOL.busy_accounts or profiles.is_auto_login_running(aid):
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

                log.info("【临期自动续登】开始为账号 %s (%s) 执行无头续登（原因：%s，策略：%s）",
                         label, aid, cand["reason"], cand["strategy"])
                try:
                    res = await asyncio.to_thread(
                        profiles.run_auto_login_sync,
                        aid,
                        _refresh_quota_after_login,
                        "auto",
                    )
                    store.record_auto_relogin_result(aid, True, res.get("message") or "无头自动续登成功")
                    store.append_event(aid, "auto_relogin", f"后台自动无头续登成功（{cand['reason']}）")
                    results.append({
                        "id": aid,
                        "label": label,
                        "ok": True,
                        "via": "headless_relogin",
                        "strategy": res.get("strategy") or cand["strategy"],
                        "message": res.get("message") or "自动续登成功",
                    })
                    log.info("【临期自动续登】账号 %s (%s) 续登成功", label, aid)
                except Exception as exc:  # noqa: BLE001
                    err_msg = str(exc)[:220]
                    st = store.record_auto_relogin_result(aid, False, err_msg) or {}
                    store.append_event(aid, "error", f"后台自动无头续登失败：{err_msg[:120]}")
                    results.append({
                        "id": aid,
                        "label": label,
                        "ok": False,
                        "via": "headless_relogin",
                        "strategy": cand["strategy"],
                        "fail_count": st.get("fail_count", 1),
                        "message": err_msg,
                    })
                    log.warning("【临期自动续登】账号 %s (%s) 续登失败: %s", label, aid, err_msg)
                    _send_alert(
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


@app.get("/admin/cookies/lifecycle")
def get_cookie_lifecycle(compact: bool = False, _=Depends(auth)):
    """返回 Cookie 实测/估算生命周期看板与自动无头续登状态（compact=1 时省略重复的全量账号列表）。"""
    data = _build_cookie_lifecycle_payload()
    if compact:
        data.pop("items", None)
    return data


@app.patch("/admin/cookies/auto-relogin/config")
def update_auto_relogin_config(payload: dict = Body(...), _=Depends(auth)):
    """保存临期自动无头续登策略配置。"""
    cfg = store.set_auto_relogin_config(payload or {})
    return {"ok": True, "config": cfg}


@app.post("/admin/cookies/auto-relogin/run")
async def trigger_auto_relogin(payload: dict = Body(default={}), _=Depends(auth)):
    """手动触发一轮临期自动无头续登（可选指定 account_id 单号立即续登）。"""
    aid = str((payload or {}).get("account_id") or "").strip() or None
    if aid and not store.get_account(aid):
        raise HTTPException(404, "账号不存在")
    return await run_auto_relogin_sweep(force_aid=aid, ignore_enabled=True)


async def _keepalive_loop():
    """后台常驻守护任务：支持自定义保活频控（0=仅手动，1~120 分钟）、同代理防限流与临期自动无头续登。"""
    conservative = getattr(CFG, "conservative_mode", False)
    init_interval = int(store.get_antiban_config().get("keepalive_interval_min", 15))
    log.info("【自动保活守护进程】已启动（保守模式=%s，保活周期: %s）",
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
            log.warning("【浏览器预热】异常: %s", e)
    last_relogin_check = 0.0
    while True:
        ab_cfg = store.get_antiban_config()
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
                log.error("【自动保活守护进程】轮询异常: %s", e)
        else:
            KEEPALIVE_STATE["next_run"] = None

        now_mono = time.monotonic()
        if (now_mono - last_relogin_check) >= 300.0:
            last_relogin_check = now_mono
            try:
                if store.get_auto_relogin_config().get("enabled"):
                    await run_auto_relogin_sweep(force_aid=None, ignore_enabled=False)
            except Exception as e:  # noqa: BLE001
                log.error("【临期自动续登守护】异常: %s", e)

        # 分段等待（每 15 秒检查一次保活间隔是否被用户动态调整，修改后立即生效）
        sleep_total = (interval_min * 60) if interval_min > 0 else 60
        if interval_min > 0:
            KEEPALIVE_STATE["next_run"] = int(time.time()) + sleep_total
        slept = 0
        while slept < sleep_total:
            step = min(15, sleep_total - slept)
            await asyncio.sleep(step)
            slept += step
            cur_min = max(0, min(120, int(store.get_antiban_config().get("keepalive_interval_min", 15))))
            if cur_min != interval_min:
                break


@app.post("/admin/accounts/keepalive")
async def trigger_keepalive_all(force: bool = True, _=Depends(auth)):
    """管理员手动触发一次全账号保活续期。"""
    if KEEPALIVE_STATE["running"]:
        return {"status": "busy", "message": "保活任务正在执行中，请稍候"}
    return await run_keepalive_all(force=force)


@app.post("/admin/accounts/{aid}/keepalive")
async def trigger_keepalive_single(aid: str, _=Depends(auth)):
    """手动针对单个账号执行保活续期。"""
    return await asyncio.to_thread(_probe_account_sync, aid, False)


@app.get("/admin/keepalive/status")
def get_keepalive_status(_=Depends(auth)):
    """获取保活守护协程状态。"""
    return KEEPALIVE_STATE


# ------------------------- 仓库实时更新检测、通知与一键在线升级 -------------------------
REPO_SLUG = os.environ.get("MUSE2API_REPOSITORY", "zhehe0102-creator/muse-hub")
if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPO_SLUG):
    raise ValueError("Invalid MUSE2API_REPOSITORY")
REPO_REF = os.environ.get("MUSE2API_REPO_REF", "main")
REPO_URL = f"https://github.com/{REPO_SLUG}"
MANAGED_DEPLOYMENT = os.environ.get("MUSE2API_MANAGED_DEPLOYMENT", "0") == "1"
TRACKED_REPO_PATHS = [
    "app.py", "engine.py", "store.py", "browser_profiles.py", "browser_fingerprint.py",
    "card_parser.py", "vault_crypto.py", "cdp.py", "config.py", "proxy.py",
    "muse_protocol.py", "desktop_workspace.py",
    "media_continuity.py", "thread_store.py", "canvas_store.py",
    "generation_timing.py", "thumbnails.py", "README.md", "version.json",
    "requirements.txt", "Dockerfile", "docker-compose.yml", ".env.example",
    ".gitignore", "LICENSE", "start.sh", "deploy-all.sh",
    "web", "cloud", "desktop", "extension", "deploy", "tools",
]
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}


def _read_env_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    path = os.path.join(CFG.base_dir, ".env")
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
    p = os.path.join(BASE_DIR, "version.json")
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
            if isinstance(obj, dict):
                return obj
    except Exception:
        pass
    return {"version": "1.5.0", "highlights": []}


def _installed_sha_file() -> str:
    return os.path.join(CFG.data_dir, ".installed_sha")


def _git(args: list[str], timeout: int = 30):
    import subprocess
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", "-c", f"safe.directory={BASE_DIR}", *args],
        cwd=BASE_DIR,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def _ensure_git_repo(token: str = ""):
    """确保 BASE_DIR 已初始化为绑定当前配置仓库的 Git 仓库（绝不将明文 Token 写入 .git/config）。"""
    git_dir = os.path.join(BASE_DIR, ".git")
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
    if not force and _UPDATE_CACHE["data"] and now - _UPDATE_CACHE["ts"] < 90:
        return _UPDATE_CACHE["data"]
    import requests
    from urllib.parse import quote
    local = _read_local_version()
    local_version = str(local.get("version") or "unknown")
    local_sha = os.environ.get("MUSE2API_BUILD_SHA", "").strip()
    has_git = os.path.exists(os.path.join(BASE_DIR, ".git"))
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
        changed = _git(["status", "--porcelain", "--", *TRACKED_REPO_PATHS])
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
    _UPDATE_CACHE.update(ts=now, data=data)
    return data


def _upgrade_from_github_sync() -> dict:
    """Explicit upgrades pin one verified remote commit and preserve deployment data."""
    if MANAGED_DEPLOYMENT:
        raise HTTPException(409, "此实例通过镜像部署，请从配置的仓库分支构建并更新容器")
    if GEN_LOCK.locked() or any(t.get("status") in ("queued", "processing") for t in store.tasks_snapshot()):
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
        log.warning("Git 更新未完成，尝试固定提交归档 (%s)", type(exc).__name__)
    if not upgraded_via:
        response = requests.get(f"https://codeload.github.com/{REPO_SLUG}/tar.gz/{target}", timeout=60)
        if response.status_code != 200:
            raise HTTPException(502, f"下载更新包失败 (HTTP {response.status_code})")
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                parts = member.name.split("/", 1)
                if len(parts) < 2 or not parts[1]:
                    continue
                rel = parts[1].replace("\\", "/")
                if rel.startswith("/") or ".." in rel.split("/") or rel == ".env" or rel.startswith("data/") or rel.startswith(".git/"):
                    continue
                path = os.path.join(BASE_DIR, rel)
                if member.isdir():
                    os.makedirs(path, exist_ok=True)
                elif member.isfile():
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with archive.extractfile(member) as source, open(path, "wb") as out:
                        out.write(source.read())
        upgraded_via = "tarball"
    # Record what was installed, never a newer remote HEAD observed after the download.
    with open(_installed_sha_file(), "w") as f:
        f.write(target)
    _UPDATE_CACHE["ts"] = 0.0
    status = _check_update_sync(force=True, _auto_upgrade=False)
    status["local_sha"] = target[:7]
    status["has_update"] = bool(status.get("remote_sha") and status["remote_sha"] != target[:7])
    status["up_to_date"] = not status["has_update"] if status.get("remote_sha") else None
    return {"ok": True, "via": upgraded_via, "installed_sha": target,
            "message": f"已安装版本 {_read_local_version().get('version')} ({target[:7]})", "status": status}


@app.get("/admin/update/check")
@app.get("/admin/repo/status")
async def admin_check_update(force: bool = False, _=Depends(auth)):
    """供所有已部署节点实时检测 GitHub 官方仓库是否有新版本更新。"""
    return await asyncio.to_thread(_check_update_sync, force)


@app.post("/admin/update/upgrade")
@app.post("/admin/repo/pull")
async def admin_upgrade_now(payload: dict = Body(default={}), _=Depends(auth)):
    """一键从 GitHub 官方仓库拉取最新更新并自动平滑重启服务。"""
    res = await asyncio.to_thread(_upgrade_from_github_sync)
    restart = payload.get("restart", True) if isinstance(payload, dict) else True
    if restart:
        def _delayed_restart():
            time.sleep(0.5)
            try:
                engine.stop()
            except Exception:
                pass
            os._exit(0)
        threading.Thread(target=_delayed_restart, daemon=True).start()
    return res


@app.post("/admin/repo/push")
async def admin_repo_push(payload: dict = Body(default={}), _=Depends(auth)):
    """维护者专用：将当前节点核心代码推送到 GitHub 仓库（自动过滤 .env 与 data 目录）。"""
    msg = (payload.get("message") or "").strip() or f"chore: sync update ({time.strftime('%Y-%m-%d %H:%M:%S')})"
    new_token = (payload.get("github_token") or "").strip()
    if new_token:
        _persist_env("GITHUB_TOKEN", new_token)
        os.environ["GITHUB_TOKEN"] = new_token
    token = new_token or _read_env_key("GITHUB_TOKEN")

    def _do_push():
        _ensure_git_repo(token)
        existing_paths = [p for p in TRACKED_REPO_PATHS if os.path.exists(os.path.join(BASE_DIR, p))]
        _git(["add", "--", *existing_paths])
        st = _git(["status", "--porcelain", "--", *existing_paths])
        committed = False
        if st.stdout.strip():
            c_res = _git(["commit", "-m", msg])
            if c_res.returncode != 0:
                raise HTTPException(500, f"Git commit 失败: {c_res.stderr or c_res.stdout}")
            committed = True
        push_args = ["push", "origin", "HEAD:main"]
        if token:
            b64_auth = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            push_args = ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {b64_auth}", *push_args]
        p_res = _git(push_args, timeout=60)
        if p_res.returncode != 0:
            err = (p_res.stderr or p_res.stdout or "").strip()
            if token:
                err = err.replace(token, "***")
            raise HTTPException(500, f"Git push 失败: {err[:300]}")
        _UPDATE_CACHE["ts"] = 0.0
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
            cfg = store.get_alerts_config()
            if not cfg.get("daily_patrol_enabled"):
                continue
            today = time.strftime("%Y-%m-%d")
            cur_hour = int(time.strftime("%H"))
            raw_hour = cfg.get("daily_patrol_hour")
            target_hour = 4 if raw_hour is None or raw_hour == "" else int(raw_hour)
            if cur_hour >= target_hour and cfg.get("last_patrol_date") != today:
                logged_ids = [a["id"] for a in store.accounts if a.get("enabled", True) and a.get("cookies")]
                if logged_ids:
                    _run_batch_quota_worker(
                        logged_ids,
                        interval_sec=float(cfg.get("patrol_interval_sec") or 25),
                        notify_summary=True,
                    )
        except Exception as exc:  # noqa: BLE001
            log.warning("每日巡检循环异常: %s", exc)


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
