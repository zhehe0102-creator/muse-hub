"""Muse Hub OpenAI 兼容网关路由（/healthz、/v1/models、生图、生视频、Chat Completions、Responses、媒体访问与队列）。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Header, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from engine import MuseAuthError, MuseGenerationError, RefImageSafetyError
from generation_timing import TaskTiming
from media_continuity import concat_video_clips, extract_video_frame, load_local_media_as_data_url, resolve_safe_media_path, safe_media_filename
from prompt_builders import _content_text, _reference_list, build_tools_prompt, parse_tool_calls
from schemas import ChatMessage, ChatRequest, ImageRequest, ResponsesRequest, VideoRequest
from thread_store import build_natural_chat_prompt
from thumbnails import ThumbnailUnavailable, clear_thumbnail, video_thumbnail
from routers._core import core

router = APIRouter()


# ------------------------- 基础接口 -------------------------
@router.get("/healthz")
def healthz():
    return {"status": "ok", "time": int(time.time())}


@router.get("/readyz")
def readyz():
    accs = [a for a in core.store.list_accounts() if a.get("enabled", True)]
    return {"status": "ready" if accs else "no_account",
            "accounts": len(accs),
            "browser_running": bool(core.engine.proc and core.engine.proc.poll() is None)}


@router.get("/v1/models")
def models(_=Depends(core.api_auth)):
    return {"object": "list", "data": core.MODELS}


# ------------------------- 生图 -------------------------
def _image_response(req: ImageRequest, res: dict) -> dict:
    item = {"revised_prompt": req.prompt, "url": core.media_url(res["filename"]),
            "size": req.size or "auto", "kind": res["kind"], "bytes": res["size"]}
    if req.response_format == "b64_json":
        fpath = res.get("path") or os.path.join(core.CFG.media_dir, res["filename"])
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
    if len(images) > core.MAX_REFERENCE_IMAGES:
        raise HTTPException(400, f"参考素材最多 {core.MAX_REFERENCE_IMAGES} 个（当前 {len(images)} 个）")
    prepared = []
    total_bytes = 0
    pub_base = core._public_base()
    for index, image in enumerate(images):
        try:
            local_path, _fname = resolve_safe_media_path(image, core.CFG.media_dir, public_base=pub_base)
            if local_path:
                data_url = load_local_media_as_data_url(local_path, core.CFG.data_dir, strip_meta=strip_meta)
                b64, mime = core.engine._normalize_image(data_url)
            elif isinstance(image, str) and image.strip().startswith("media://"):
                raise HTTPException(404, f"images[{index}]: 本地媒体文件不存在或已被删除 ({image.strip()[8:]})")
            else:
                b64, mime = core.engine._normalize_image(image)
            data = base64.b64decode(b64, validate=True)
        except HTTPException:
            raise
        except (RefImageSafetyError, MuseGenerationError, core.binascii.Error, ValueError) as exc:
            raise HTTPException(400, f"images[{index}]: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > core.MAX_REFERENCE_TOTAL_BYTES:
            raise HTTPException(
                400, f"参考素材总大小超过 {core.MAX_REFERENCE_TOTAL_BYTES // (1024 * 1024)} MiB 限制")
        prepared.append(f"data:{mime};base64,{b64}")
    return prepared


def _resolve_parent_media_context(parent_task_id: str | None, thread_id: str | None,
                                  parent_media: str | None = None) -> dict:
    """解析父任务、父媒体文件或创作链中上一版产物（用于无感继续修改、尾帧续拍与同号优先调度）。

    优先级铁律：
    1) 当调用方显式指定 parent_media（例如用户在画布选中 20s/30s 完整成片节点继续续拍）时，
       必须严格以该 parent_media 为主媒体文件，绝不可被 thread_id 的历史单段文件覆盖（避免卡死 20s 上限）；
    2) 同时记录该父任务已累计生成的 merged_filename（若磁盘存在），便于单段节点续拍时滚雪球累加长视频。
    """
    resolved_tid = core.threads.resolve_thread_id(thread_id=thread_id, parent_task_id=parent_task_id)
    out = {
        "thread_id": resolved_tid or (thread_id.strip()[:80] if thread_id and thread_id.strip() else ""),
        "parent_task_id": (parent_task_id or "").strip(),
        "filename": "",
        "merged_filename": "",
        "kind": "",
        "prompt": "",
        "aspect_ratio": "",
        "duration": None,
        "account_id": "",
    }
    if parent_task_id and parent_task_id.strip():
        pt = core.store.get_task(parent_task_id.strip())
        if pt and isinstance(pt.get("result"), dict) and pt["result"].get("filename"):
            out["filename"] = pt["result"]["filename"]
            out["merged_filename"] = pt["result"].get("merged_filename") or ""
            out["kind"] = pt["result"].get("kind") or pt.get("kind") or ""
            out["prompt"] = pt.get("prompt") or ""
            out["account_id"] = pt.get("account") or ""
            if pt.get("thread_id") and not out["thread_id"]:
                out["thread_id"] = pt["thread_id"]
        th_hit, ver_hit = core.threads.find_media_version_by_task(parent_task_id.strip())
        if th_hit and not out["thread_id"]:
            out["thread_id"] = th_hit["id"]
        if ver_hit:
            out["filename"] = out["filename"] or ver_hit.get("filename") or ""
            out["merged_filename"] = out["merged_filename"] or ver_hit.get("merged_filename") or ""
            out["kind"] = out["kind"] or ver_hit.get("kind") or ""
            out["prompt"] = out["prompt"] or ver_hit.get("prompt") or ""
            out["aspect_ratio"] = ver_hit.get("aspect_ratio") or ""
            out["duration"] = ver_hit.get("duration")
            out["account_id"] = out["account_id"] or ver_hit.get("account_id") or ""
    elif resolved_tid:
        th = core.threads.get(resolved_tid)
        if th and (th.get("media_versions") or []):
            last_v = th["media_versions"][-1]
            out["parent_task_id"] = last_v.get("task_id") or ""
            out["filename"] = last_v.get("filename") or ""
            out["merged_filename"] = last_v.get("merged_filename") or ""
            out["kind"] = last_v.get("kind") or ""
            out["prompt"] = last_v.get("prompt") or ""
            out["aspect_ratio"] = last_v.get("aspect_ratio") or ""
            out["duration"] = last_v.get("duration")
            out["account_id"] = last_v.get("account_id") or th.get("last_account_id") or ""

    # 显式传入的 parent_media 拥有最高媒体文件优先级（彻底解决从 20s/30s 成片节点继续续拍被截回 10s 单段的 Bug）
    if parent_media and str(parent_media).strip():
        raw_pm = str(parent_media).strip()
        pm_ref = raw_pm if raw_pm.startswith(("media://", "/v1/media/", "http://", "https://")) else f"media://{raw_pm}"
        full_p, safe_fn = resolve_safe_media_path(pm_ref, core.CFG.media_dir, public_base=core._public_base())
        if not full_p or not safe_fn:
            raise HTTPException(404, f"指定的父媒体文件不存在: {raw_pm}")
        out["filename"] = safe_fn
        out["merged_filename"] = safe_fn
        out["kind"] = "video" if safe_fn.lower().endswith((".mp4", ".webm", ".mov")) else "image"
    elif out["filename"]:
        full_p, _ = resolve_safe_media_path(f"media://{out['filename']}", core.CFG.media_dir, public_base=core._public_base())
        if not full_p:
            if parent_task_id and parent_task_id.strip():
                raise HTTPException(404, f"父任务的媒体文件已不存在: {out['filename']}")
            out["filename"] = ""

    # 校验累计成片文件是否真实存在，避免脏引用
    if out["merged_filename"]:
        mp, mfn = resolve_safe_media_path(f"media://{out['merged_filename']}", core.CFG.media_dir, public_base=core._public_base())
        out["merged_filename"] = mfn if (mp and mfn) else ""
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
    th = core.threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key else None
    request_hash = hashlib.sha256(json.dumps(
        {"request": req.model_dump(by_alias=True), "references": reference_images},
        sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    with core.IMAGE_TASK_LOCK:
        tasks = core.store.tasks_snapshot()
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
        task = core.store.create_task("image", req.prompt)
        tid = task["id"]
        core.store.update_task(tid, api_prompt=prompt, size=req.size,
                          thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
                          response_format=req.response_format, progress=0, queue_elapsed=0.0,
                          image_request_key=key_hash, image_request_hash=request_hash)

    def worker():
        timing = TaskTiming(core.store, tid)
        def _on_acquired():
            timing.acquired()
            core.store.update_task(tid, progress=5)
        try:
            use_muse_url = (req.muse_thread_url or "").strip() or None
            # 携带 muse_thread_url 同线程续拍时优先复用原号，若原号额度满/冷却则自动无感换健康号开新线程
            hard_acc = None if use_muse_url else (req.account_id or None)
            pref_acc = req.account_id or pctx.get("account_id") or None
            res, acc_id = core._run_generation(
                prompt, "image", req.timeout or core.CFG.image_timeout,
                account_id=hard_acc,
                reference_images=reference_images,
                preferred_account_id=pref_acc,
                continue_thread_url=use_muse_url,
                on_progress=lambda p: core.store.update_task(tid, progress=p),
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error)
            # Store only media metadata, not large base64 payloads or reference credentials.
            fin = timing.finish()
            u = core.media_url(res["filename"])
            muse_turl = str(res.get("muse_thread_url") or "")
            ver = core.threads.append_media_version(
                thread_id, task_id=tid, kind="image",
                filename=res["filename"], url=u, prompt=req.prompt,
                parent_task_id=pctx.get("parent_task_id") or None,
                edit_mode=("edit" if reference_images else "create"),
                aspect_ratio=req.aspect_ratio or req.size or "",
                account_id=acc_id or "",
            )
            core.store.update_task(tid, status="completed", progress=100, account=acc_id,
                              thread_id=thread_id, version=ver["version"],
                              muse_thread_url=muse_turl, muse_account_id=acc_id or "",
                              **fin,
                              url=u,
                              result={**{k: res[k] for k in ("filename", "size", "kind")},
                                      "url": u, "thread_id": thread_id, "version": ver["version"],
                                      "muse_thread_url": muse_turl, "muse_account_id": acc_id or ""})
            core._record_api_call("/v1/images/tasks", req.model or "muse-image", True,
                             float(fin.get("elapsed") or 0.0),
                             account_id=acc_id, prompt_preview=req.prompt)
            core._notify_macos("Muse Hub 生图完成", f"任务已完成：{(req.prompt or '')[:40]}")
        except Exception as exc:  # noqa: BLE001
            extra_refusal = core._refusal_task_fields(exc)
            core.store.update_task(tid, status="failed", error=str(exc),
                              **extra_refusal, **timing.finish())
            core._record_api_call("/v1/images/tasks", req.model or "muse-image", False,
                             0.0, prompt_preview=req.prompt, error=str(exc))
            core._notify_macos("Muse Hub 生图失败", str(exc)[:80])

    threading.Thread(target=worker, daemon=True).start()
    return JSONResponse(status_code=202, content={
        "id": tid, "task_id": tid, "thread_id": thread_id,
        "parent_task_id": pctx.get("parent_task_id") or None,
        "object": "image.task", "status": "queued",
        "progress": 0, "created_at": task["created_at"]})


@router.post("/v1/images/tasks")
def create_image_task(req: ImageRequest, request: Request,
                      idempotency_key: str | None = Header(default=None), _=Depends(core.api_auth)):
    if getattr(request.state, "is_subkey", False) and req.account_id:
        raise HTTPException(403, "专用 API 子 Key 仅允许自动防封调度，不可指定后台账号")
    raw_refs, pctx = _apply_parent_to_image_req(req, core._image_references(req))
    refs = _prepare_reference_images(raw_refs)
    return _queue_image(req, core.build_image_prompt(req, core._reference_kinds(refs)), refs, idempotency_key, parent_ctx=pctx)


@router.get("/v1/images/tasks/{task_id}")
def get_image_task(task_id: str, _=Depends(core.api_auth)):
    task = core.store.get_task(task_id)
    if not task or task.get("kind") != "image":
        raise HTTPException(404, "image task 不存在")
    out = dict(task)
    if out.get("status") == "completed":
        req = ImageRequest(prompt=out["prompt"], size=out.get("size"),
                           response_format=out.get("response_format") or "url")
        out.update(_image_response(req, out["result"]))
    return out


@router.post("/v1/images/generations")
async def images_generations(req: ImageRequest, request: Request, _=Depends(core.api_auth)):
    if getattr(request.state, "is_subkey", False) and req.account_id:
        raise HTTPException(403, "专用 API 子 Key 仅允许自动防封调度，不可指定后台账号")
    raw_refs, pctx = _apply_parent_to_image_req(req, core._image_references(req))
    ref_images = await asyncio.to_thread(_prepare_reference_images, raw_refs)

    prompt = core.build_image_prompt(req, core._reference_kinds(ref_images))
    timeout = req.timeout or core.CFG.image_timeout
    if req.async_:
        return _queue_image(req, prompt, ref_images, parent_ctx=pctx)
    th = core.threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    t0 = time.monotonic()
    try:
        res, acc_id = await asyncio.to_thread(
            core._run_generation, prompt, "image", timeout,
            reference_images=ref_images,
            account_id=(req.account_id or None),
            preferred_account_id=(req.account_id or pctx.get("account_id") or None),
            continue_thread_url=(req.muse_thread_url or None),
            enforce_api_policy=(not bool(req.account_id)),
        )
    except MuseAuthError as exc:
        core._record_api_call("/v1/images/generations", req.model or "muse-image", False,
                         time.monotonic() - t0, prompt_preview=req.prompt, error=str(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        core._record_api_call("/v1/images/generations", req.model or "muse-image", False,
                         time.monotonic() - t0, prompt_preview=req.prompt, error=str(exc))
        raise HTTPException(502, str(exc)) from exc
    elapsed = round(time.monotonic() - t0, 2)
    core._record_api_call("/v1/images/generations", req.model or "muse-image", True,
                     elapsed, account_id=acc_id, prompt_preview=req.prompt)
    tid = ""
    ver_num = 1
    try:
        t = core.store.create_task("image", req.prompt)
        tid = t["id"]
        u = core.media_url(res["filename"])
        ver = core.threads.append_media_version(
            thread_id, task_id=tid, kind="image",
            filename=res["filename"], url=u, prompt=req.prompt,
            parent_task_id=pctx.get("parent_task_id") or None,
            edit_mode=("edit" if ref_images else "create"),
            aspect_ratio=req.aspect_ratio or req.size or "",
            account_id=acc_id or "",
        )
        ver_num = ver["version"]
        muse_th_url = str(res.get("muse_thread_url") or req.muse_thread_url or "")
        core.store.update_task(
            tid, status="completed", progress=100, account=acc_id,
            thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
            muse_thread_url=muse_th_url,
            version=ver_num, elapsed=elapsed, size=req.size,
            response_format=req.response_format, api_prompt=prompt, url=u,
            result={**{k: res[k] for k in ("filename", "size", "kind")},
                    "url": u, "thread_id": thread_id, "version": ver_num,
                    "muse_thread_url": muse_th_url},
        )
    except Exception:  # noqa: BLE001
        pass
    out = _image_response(req, res)
    out["task_id"] = tid
    out["thread_id"] = thread_id
    out["version"] = ver_num
    out["account_id"] = acc_id
    out["muse_thread_url"] = str(res.get("muse_thread_url") or req.muse_thread_url or "")
    return out


@router.post("/v1/images/edits")
async def images_edits(request: Request, _=Depends(core.api_auth)):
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
    muse_thread_url_in = None
    account_id_in = None
    ref_image_data: list[str] = []
    async_mode = False

    if "multipart/form-data" in content_type:
        form = await request.form(
            max_files=core.MAX_REFERENCE_IMAGES, max_fields=20)
        async_mode = form.get("async", False)
        prompt = form.get("prompt") or ""
        model = form.get("model") or "muse-image"
        size = form.get("size")
        aspect_ratio = form.get("aspect_ratio")
        response_format = form.get("response_format") or "url"
        parent_task_id = form.get("parent_task_id")
        parent_media_in = form.get("parent_media")
        thread_id_in = form.get("thread_id")
        muse_thread_url_in = form.get("muse_thread_url")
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
        if len(img_fields) > core.MAX_REFERENCE_IMAGES:
            raise HTTPException(400, f"参考素材最多 {core.MAX_REFERENCE_IMAGES} 个（当前 {len(img_fields)} 个）")
        total_upload_bytes = 0
        mib = 1024 * 1024
        for index, (name, img_field) in enumerate(img_fields):
            if img_field and hasattr(img_field, "read"):
                ref_mime = (getattr(img_field, "content_type", "") or "").split(";", 1)[0].strip().lower()
                if ref_mime and ref_mime not in core.REFERENCE_MIME_EXT and not _generic_upload_mime(ref_mime):
                    raise HTTPException(400, f"{name}[{index}] 文件类型不受支持（{ref_mime}）")
                content = await img_field.read(core.MAX_REFERENCE_IMAGE_BYTES + 1)
                if len(content) > core.MAX_REFERENCE_IMAGE_BYTES:
                    raise HTTPException(400, f"{name}[{index}] 超过 {core.MAX_REFERENCE_IMAGE_BYTES // mib} MiB 限制")
                total_upload_bytes += len(content)
                if total_upload_bytes > core.MAX_REFERENCE_TOTAL_BYTES:
                    raise HTTPException(400, f"参考素材总大小超过 {core.MAX_REFERENCE_TOTAL_BYTES // mib} MiB 限制")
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
        muse_thread_url_in = body.get("muse_thread_url")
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
            muse_thread_url=(str(muse_thread_url_in).strip() or None) if muse_thread_url_in else None,
            account_id=(str(account_id_in).strip() or None) if account_id_in else None,
            **{"async": async_mode}
        )
    except core.ValidationError as exc:
        raise HTTPException(422, f"请求参数校验失败: {exc.errors()[0].get('msg', '参数无效')}") from None
    if getattr(request.state, "is_subkey", False) and req_obj.account_id:
        raise HTTPException(403, "专用 API 子 Key 仅允许自动防封调度，不可指定后台账号")
    raw_refs, pctx = _apply_parent_to_image_req(req_obj, ref_image_data)
    ref_image_data = await asyncio.to_thread(_prepare_reference_images, raw_refs)
    full_prompt = core.build_image_prompt(req_obj, core._reference_kinds(ref_image_data))
    gen_timeout = timeout or core.CFG.image_timeout
    if req_obj.async_:
        return _queue_image(req_obj, full_prompt, ref_image_data, parent_ctx=pctx)
    th = core.threads.ensure_thread(pctx.get("thread_id") or req_obj.thread_id, kind="media", title=prompt[:56])
    thread_id = th["id"]
    t0 = time.monotonic()
    try:
        res, acc_id = await asyncio.to_thread(
            core._run_generation, full_prompt, "image", gen_timeout,
            reference_images=ref_image_data,
            account_id=(req_obj.account_id or None),
            preferred_account_id=(req_obj.account_id or pctx.get("account_id") or None),
            continue_thread_url=(req_obj.muse_thread_url or None),
            enforce_api_policy=(not bool(req_obj.account_id)),
        )
    except MuseAuthError as exc:
        core._record_api_call("/v1/images/edits", model, False, time.monotonic() - t0,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(401, str(exc)) from exc
    except MuseGenerationError as exc:
        core._record_api_call("/v1/images/edits", model, False, time.monotonic() - t0,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(502, str(exc)) from exc
    elapsed = round(time.monotonic() - t0, 2)
    core._record_api_call("/v1/images/edits", model, True, elapsed,
                     account_id=acc_id, prompt_preview=prompt)
    tid = ""
    ver_num = 1
    try:
        t = core.store.create_task("image", prompt)
        tid = t["id"]
        u = core.media_url(res["filename"])
        ver = core.threads.append_media_version(
            thread_id, task_id=tid, kind="image",
            filename=res["filename"], url=u, prompt=prompt,
            parent_task_id=pctx.get("parent_task_id") or None,
            edit_mode="edit",
            aspect_ratio=req_obj.aspect_ratio or size or "",
            account_id=acc_id or "",
        )
        ver_num = ver["version"]
        muse_th_url = str(res.get("muse_thread_url") or req_obj.muse_thread_url or "")
        core.store.update_task(
            tid, status="completed", progress=100, account=acc_id,
            thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
            muse_thread_url=muse_th_url,
            version=ver_num, elapsed=elapsed, size=size,
            response_format=response_format, api_prompt=full_prompt, url=u,
            result={**{k: res[k] for k in ("filename", "size", "kind")},
                    "url": u, "thread_id": thread_id, "version": ver_num,
                    "muse_thread_url": muse_th_url},
        )
    except Exception:  # noqa: BLE001
        pass
    out = _image_response(req_obj, res)
    out["task_id"] = tid
    out["thread_id"] = thread_id
    out["version"] = ver_num
    out["account_id"] = acc_id
    out["muse_thread_url"] = str(res.get("muse_thread_url") or req_obj.muse_thread_url or "")
    return out


# ------------------------- 生视频（异步任务 · 支持原视频直改 / 尾帧续拍 / 自动成片拼接） -------------------------
@router.post("/v1/videos")
@router.post("/v1/videos/generations")
async def create_video(req: VideoRequest, request: Request, _=Depends(core.api_auth)):
    if getattr(request.state, "is_subkey", False) and req.account_id:
        raise HTTPException(403, "专用 API 子 Key 仅允许自动防封调度，不可指定后台账号")
    # 提前检查队列容量，避免在队列已满时白白提取尾帧并留下孤儿文件
    with core.IMAGE_TASK_LOCK:
        active_vids_pre = sum(
            t.get("kind") == "video" and t.get("status") in ("queued", "processing")
            for t in core.store.tasks_snapshot()
        )
        if active_vids_pre >= 16:
            raise HTTPException(429, "视频生成队列已满（最多同时排队 16 个视频任务），请稍后重试")
    pctx = _resolve_parent_media_context(req.parent_task_id, req.thread_id, parent_media=req.parent_media)
    edit_mode = (req.edit_mode or "auto").strip().lower()
    raw_refs = list(core._video_references(req))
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
                    extract_video_frame, core.CFG.media_dir, core.CFG.data_dir, pctx["filename"], "last"
                )
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(400, f"提取上一版视频尾帧失败: {exc}") from exc
            frame_ref = f"media://{extracted_frame_info['filename']}"
            raw_refs = [frame_ref] + [r for r in raw_refs if r != frame_ref][:core.MAX_REFERENCE_IMAGES - 1]
            # 优先接在累计成片后面，实现 10s → 20s → 30s → 40s → 60s+ 自动无限滚雪球续拍
            parent_video_for_concat = pctx.get("merged_filename") or pctx["filename"]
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

    try:
        ref_images = await asyncio.to_thread(_prepare_reference_images, raw_refs)
    except Exception:
        if extracted_frame_info and extracted_frame_info.get("filename"):
            try:
                os.remove(os.path.join(core.CFG.media_dir, extracted_frame_info["filename"]))
            except OSError:
                pass
        raise
    ref_media_names = [
        r[len("media://"):] for r in raw_refs
        if isinstance(r, str) and r.startswith("media://") and safe_media_filename(r[len("media://"):])
    ][:core.MAX_REFERENCE_IMAGES]
    prompt = core.build_video_prompt(req, core._reference_kinds(ref_images))
    timeout = req.timeout or core.CFG.video_timeout
    th = core.threads.ensure_thread(pctx.get("thread_id") or req.thread_id, kind="media", title=req.prompt[:56])
    thread_id = th["id"]
    with core.IMAGE_TASK_LOCK:
        active_vids = sum(
            t.get("kind") == "video" and t.get("status") in ("queued", "processing")
            for t in core.store.tasks_snapshot()
        )
        if active_vids >= 16:
            if extracted_frame_info and extracted_frame_info.get("filename"):
                try:
                    os.remove(os.path.join(core.CFG.media_dir, extracted_frame_info["filename"]))
                except OSError:
                    pass
            raise HTTPException(429, "视频生成队列已满（最多同时排队 16 个视频任务），请稍后重试")
        task = core.store.create_task("video", req.prompt)
    core.store.update_task(
        task["id"], api_prompt=prompt, queue_elapsed=0.0, progress=10,
        thread_id=thread_id, parent_task_id=pctx.get("parent_task_id") or "",
        edit_mode=edit_mode,
        aspect_ratio=req.aspect_ratio or req.size or "",
        duration=req.duration,
        auto_concat=bool(req.auto_concat),
        parent_video=parent_video_for_concat,
        ref_media_names=ref_media_names,
        extracted_frame=(core.media_url(extracted_frame_info["filename"]) if extracted_frame_info else ""),
    )

    def worker():
        timing = TaskTiming(core.store, task["id"])
        def _on_acquired():
            timing.acquired()
            core.store.update_task(task["id"], progress=15)
        try:
            def prog_cb(p):
                core.store.update_task(task["id"], progress=p)
            use_muse_url = (req.muse_thread_url or "").strip() or None
            # 携带 muse_thread_url 同线程连拍时优先走原号保持同一 Muse 对话上下文；若原号额度满/异常则自动切健康号接力
            hard_acc = None if use_muse_url else (req.account_id or None)
            pref_acc = req.account_id or pctx.get("account_id") or None
            res, acc_id = core._run_generation(
                prompt, "video", timeout, on_progress=prog_cb,
                account_id=hard_acc,
                reference_images=ref_images,
                preferred_account_id=pref_acc,
                continue_thread_url=use_muse_url,
                on_acquired=_on_acquired, on_account=timing.account,
                on_queue=timing.queued, on_error=timing.error,
            )
            vurl = core.media_url(res["filename"])
            muse_turl = str(res.get("muse_thread_url") or "")
            merged_filename = ""
            merged_url = ""
            merged_duration = 0.0
            if req.auto_concat and parent_video_for_concat:
                try:
                    mres = concat_video_clips(
                        core.CFG.media_dir, core.CFG.data_dir,
                        [parent_video_for_concat, res["filename"]],
                        trim_seam_sec=0.12,
                    )
                    merged_filename = mres["filename"]
                    merged_url = core.media_url(merged_filename)
                    merged_duration = float(mres.get("duration_sec") or 0.0)
                except Exception as mexc:  # noqa: BLE001
                    core.log.warning("自动拼接续拍视频失败（保留单段结果）: %s", mexc)

            ver = core.threads.append_media_version(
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
                "muse_thread_url": muse_turl,
                "muse_account_id": acc_id or "",
            }
            if merged_url:
                result_obj["merged_url"] = merged_url
                result_obj["merged_filename"] = merged_filename
                if merged_duration > 0:
                    result_obj["merged_duration"] = merged_duration
            core.store.update_task(task["id"], status="completed", progress=100, account=acc_id,
                              thread_id=thread_id, version=ver["version"],
                              muse_thread_url=muse_turl, muse_account_id=acc_id or "",
                              **fin,
                              url=vurl,
                              merged_url=merged_url or None,
                              video={"url": vurl, **({"merged_url": merged_url} if merged_url else {})},
                              result=result_obj)
            core._record_api_call("/v1/videos", req.model or "muse-video", True,
                             float(fin.get("elapsed") or 0.0),
                             account_id=acc_id, prompt_preview=req.prompt)
            core._notify_macos("Muse Hub 视频生成完成", f"视频已入媒体库：{(req.prompt or '')[:40]}")
        except Exception as exc:  # noqa: BLE001
            fin = timing.finish()
            extra_refusal = core._refusal_task_fields(exc)
            core.store.update_task(task["id"], status="failed",
                              **extra_refusal, **fin, error=str(exc))
            core._record_api_call("/v1/videos", req.model or "muse-video", False,
                             float(fin.get("elapsed") or 0.0),
                             prompt_preview=req.prompt, error=str(exc))
            core._notify_macos("Muse Hub 视频生成失败", str(exc)[:80])

    threading.Thread(target=worker, daemon=True).start()
    return {"id": task["id"], "task_id": task["id"], "thread_id": thread_id,
            "parent_task_id": pctx.get("parent_task_id") or None,
            "edit_mode": edit_mode,
            "object": "video.task", "status": "queued",
            "progress": 10, "created_at": task["created_at"]}


@router.get("/v1/videos/{task_id}")
@router.get("/v1/videos/generations/{task_id}")
def get_video(task_id: str, _=Depends(core.api_auth)):
    t = core.store.get_task(task_id)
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
    if not core.CFG.estimate_usage:
        return dict(_ZERO_USAGE)
    p, c = estimate_tokens(prompt), estimate_tokens(completion)
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _usage_headers(headers: dict | None = None) -> dict:
    out = dict(headers or {})
    if core.CFG.estimate_usage:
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
    resolved_tid = core.threads.resolve_thread_id(
        thread_id=raw_tid or None,
        previous_response_id=previous_response_id,
    )
    existing_th = core.threads.get(resolved_tid) if resolved_tid else None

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

    th = core.threads.ensure_thread(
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


@router.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest, response: core.Response = None, request: Request = None, _=Depends(core.api_auth)):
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
    tool_note = build_tools_prompt(req.tools) if core.CFG.tool_protocol else ""
    if tool_note:
        # 放在末尾：开头是 agent 自己的 system 提示，夹在中间容易被忽略；
        # 紧贴用户消息之前，模型对末尾指令的遵守度明显更高。
        prompt = prompt + "\n\n" + tool_note

    model = core.resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or core.CFG.chat_timeout)
    browser_excluded = core._browser_mutex_excluded_ids()
    excluded = browser_excluded | core.ACCOUNT_POOL.busy_snapshot()
    locked_id = core.store.active_account_id()
    session_key = core._derive_chat_session_key(request, req) or f"thr:{tctx['thread_id']}"
    prev_aid = tctx["prev_account_id"] or core._get_sticky_account(session_key)
    sticky_aid = prev_aid
    if sticky_aid and sticky_aid in excluded:
        sticky_aid = None
    acc = core.store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
        sticky_id=sticky_aid,
    )
    # 若所有可用号均处于繁忙中，退回仅排除可见窗口号，交由 ACCOUNT_POOL.acquire 正常排队
    if not acc:
        acc = core.store.pick_account(
            preferred_id=(locked_id if locked_id and locked_id not in browser_excluded else None),
            rotate=not bool(locked_id and locked_id not in browser_excluded),
            exclude_ids=browser_excluded,
            record_use=False,
            for_api=True,
            sticky_id=None,
        )
    if not acc:
        core._check_low_pool_alert()
        raise HTTPException(400, "没有可用于 API 的空闲账号（可能正打开独立窗口、处于冷却或设为仅手工自用）")
    acc_switched = bool(prev_aid and prev_aid != acc["id"])
    if acc_switched:
        await asyncio.to_thread(core._apply_cross_account_jitter, prev_aid, acc["id"])
    await asyncio.to_thread(core._apply_human_pace, acc["id"])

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

                stream_gen = _tee(core.safe_chat_stream(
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
                core.store.mark(final_aid, True, "")
                core.store.record_api_success(final_aid)
                core._set_sticky_account(session_key, final_aid)
                core.threads.record_chat_exchange(
                    thread_id,
                    user_text=tctx["latest_user_text"],
                    assistant_text=full_reply,
                    account_id=final_aid,
                    response_id=cid,
                )
                core._record_api_call("/v1/chat/completions", model, True,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt)
            except MuseAuthError as exc:
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                core.store.mark(final_aid, False, str(exc))
                core.store.record_api_failure(final_aid, str(exc), force_cooldown=True)
                core._record_api_call("/v1/chat/completions", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                core._send_alert(
                    "Muse Hub 账号会话失效",
                    f"账号 {core._account_label_for(final_aid)} 在 API 调用时会话失效并进入冷却：{str(exc)[:120]}",
                    dedup_key=f"auth_err:{final_aid}",
                )
                core._check_low_pool_alert()
                yield _sse({"error": {"message": str(exc), "type": "auth_error", "code": 401}})
            except MuseGenerationError as exc:
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                core.store.mark(final_aid, True, f"助手超时: {str(exc)[:60]}")
                triggered = core.store.record_api_failure(final_aid, str(exc), force_cooldown=False)
                core._record_api_call("/v1/chat/completions", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                if triggered:
                    core._send_alert(
                        "Muse Hub 账号触发风控冷却",
                        f"账号 {core._account_label_for(final_aid)} 连续异常已自动熔断冷却：{str(exc)[:120]}",
                        dedup_key=f"cooldown:{final_aid}",
                    )
                yield _sse({"error": {"message": str(exc), "type": "server_error", "code": 502}})
            except Exception as exc:
                yield _sse({"error": {"message": f"内部错误: {exc}", "type": "server_error", "code": 500}})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, **extra_hdrs}))

    def run() -> str:
        return "".join(core.safe_chat_stream(
            cookies, prompt, expires, timeout,
            account_id=acc_id, used_account_ref=used_acc_ref,
            reference_images=chat_refs or None,
        ))

    t0_chat = time.monotonic()
    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        core.store.record_api_failure(final_aid, str(exc), force_cooldown=True)
        core._record_api_call("/v1/chat/completions", model, False,
                         time.monotonic() - t0_chat, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        core._send_alert(
            "Muse Hub 账号会话失效",
            f"账号 {core._account_label_for(final_aid)} 在 API 调用时会话失效：{str(exc)[:120]}",
            dedup_key=f"auth_err:{final_aid}",
        )
        core._check_low_pool_alert()
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        triggered = core.store.record_api_failure(final_aid, str(exc), force_cooldown=False)
        core._record_api_call("/v1/chat/completions", model, False,
                         time.monotonic() - t0_chat, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        if triggered:
            core._send_alert(
                "Muse Hub 账号触发风控冷却",
                f"账号 {core._account_label_for(final_aid)} 连续异常已自动熔断冷却：{str(exc)[:120]}",
                dedup_key=f"cooldown:{final_aid}",
            )
        raise HTTPException(502, str(exc))
    final_aid = used_acc_ref[0] if used_acc_ref else acc_id
    core.store.record_api_success(final_aid)
    core._set_sticky_account(session_key, final_aid)
    core.threads.record_chat_exchange(
        thread_id,
        user_text=tctx["latest_user_text"],
        assistant_text=text,
        account_id=final_aid,
        response_id=cid,
    )
    core._record_api_call("/v1/chat/completions", model, True,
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


@router.post("/v1/responses")
async def responses_api(req: ResponsesRequest, response: core.Response = None, request: Request = None, _=Depends(core.api_auth)):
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

    model = core.resolve_model(req.model, default="muse-spark")
    timeout = int(req.timeout or core.CFG.chat_timeout)
    browser_excluded = core._browser_mutex_excluded_ids()
    excluded = browser_excluded | core.ACCOUNT_POOL.busy_snapshot()
    locked_id = core.store.active_account_id()
    thread_id = tctx["thread_id"]
    prev_aid = tctx["prev_account_id"] or core._get_sticky_account(f"thr:{thread_id}")
    sticky_aid = prev_aid if (prev_aid and prev_aid not in excluded) else None
    acc = core.store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
        sticky_id=sticky_aid,
    )
    if not acc:
        acc = core.store.pick_account(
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
        await asyncio.to_thread(core._apply_cross_account_jitter, prev_aid, acc["id"])
    await asyncio.to_thread(core._apply_human_pace, acc["id"])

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
                for chunk in core.safe_chat_stream(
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
                core.store.record_api_success(final_aid)
                core._set_sticky_account(f"thr:{thread_id}", final_aid)
                core.threads.record_chat_exchange(
                    thread_id,
                    user_text=tctx["latest_user_text"],
                    assistant_text=full,
                    account_id=final_aid,
                    response_id=rid,
                )
                core._record_api_call("/v1/responses", model, True,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt)
            except Exception as exc:  # noqa: BLE001
                core.log.warning("responses 流式失败: %s", exc)
                final_aid = used_acc_ref[0] if used_acc_ref else acc_id
                core.store.record_api_failure(final_aid, str(exc), force_cooldown=isinstance(exc, MuseAuthError))
                core._record_api_call("/v1/responses", model, False,
                                 time.monotonic() - t0_stream, account_id=final_aid,
                                 prompt_preview=prompt, error=str(exc))
                yield _sse_event("response.failed", {
                    "type": "response.failed",
                    "response": envelope("failed")})
        return StreamingResponse(sync_stream(), media_type="text/event-stream",
                                 headers=_usage_headers({**_SSE_HEADERS, **extra_hdrs}))

    def run() -> str:
        return "".join(core.safe_chat_stream(
            cookies, prompt, expires, timeout,
            account_id=acc_id, used_account_ref=used_acc_ref,
            reference_images=chat_refs or None,
        ))

    t0_resp = time.monotonic()
    try:
        text = await asyncio.to_thread(run)
    except MuseAuthError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        core.store.record_api_failure(final_aid, str(exc), force_cooldown=True)
        core._record_api_call("/v1/responses", model, False,
                         time.monotonic() - t0_resp, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(401, str(exc))
    except MuseGenerationError as exc:
        final_aid = used_acc_ref[0] if used_acc_ref else acc_id
        core.store.record_api_failure(final_aid, str(exc), force_cooldown=False)
        core._record_api_call("/v1/responses", model, False,
                         time.monotonic() - t0_resp, account_id=final_aid,
                         prompt_preview=prompt, error=str(exc))
        raise HTTPException(502, str(exc))
    final_aid = used_acc_ref[0] if used_acc_ref else acc_id
    core.store.record_api_success(final_aid)
    core._set_sticky_account(f"thr:{thread_id}", final_aid)
    core.threads.record_chat_exchange(
        thread_id,
        user_text=tctx["latest_user_text"],
        assistant_text=text,
        account_id=final_aid,
        response_id=rid,
    )
    core._record_api_call("/v1/responses", model, True,
                     time.monotonic() - t0_resp, account_id=final_aid,
                     prompt_preview=prompt)

    if response is not None:
        response.headers.update(_usage_headers(extra_hdrs))
    return envelope("completed", text)


@router.get("/v1/media/{name}")
def get_media(name: str):
    p, _ = resolve_safe_media_path(f"media://{name}", core.CFG.media_dir)
    if not p:
        raise HTTPException(404, "文件不存在")
    return FileResponse(p, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/admin/generation-queue")
def get_generation_queue(_=Depends(core.auth)):
    return core.QUEUE_POLICY.settings()

@router.put("/admin/generation-queue")
def save_generation_queue(req: core.QueueSettings, _=Depends(core.auth)):
    core.QUEUE_POLICY.save(req)
    return core.QUEUE_POLICY.settings()

@router.get("/v1/media/{name}/thumbnail")
def get_media_thumbnail(name: str):
    try:
        path = video_thumbnail(core.CFG.media_dir, os.path.join(core.CFG.data_dir, "thumbnails"), name)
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
        clear_thumbnail(os.path.join(core.CFG.data_dir, "thumbnails"), name)
    except OSError:
        core.log.warning("Could not remove cached thumbnail for %s", name)

__all__ = [
    "router",
    "_CJK_CHARS",
    "_SSE_HEADERS",
    "_ZERO_USAGE",
    "_apply_parent_to_image_req",
    "_chat_chunk",
    "_chat_usage",
    "_clear_media_thumbnail",
    "_extract_chat_references",
    "_generic_upload_mime",
    "_image_response",
    "_pace_text",
    "_prepare_chat_thread_context",
    "_prepare_reference_images",
    "_queue_image",
    "_resolve_parent_media_context",
    "_responses_messages",
    "_sse",
    "_sse_event",
    "_usage_headers",
    "_want_usage",
    "chat_completions",
    "create_image_task",
    "create_video",
    "estimate_tokens",
    "get_generation_queue",
    "get_image_task",
    "get_media",
    "get_media_thumbnail",
    "get_video",
    "healthz",
    "images_edits",
    "images_generations",
    "models",
    "readyz",
    "responses_api",
    "save_generation_queue",
]
