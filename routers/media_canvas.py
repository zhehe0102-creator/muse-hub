"""Muse Hub 媒体库、任务管理、无限创意画布与创作链路由。"""
from __future__ import annotations

from typing import Any
import asyncio
import os
import tempfile
import time
import uuid
import zipfile

from fastapi import APIRouter, Body, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from engine import _sniff_mime
from media_continuity import concat_video_clips, extract_video_frame, extract_video_keyframes, probe_video_duration, resolve_safe_media_path, safe_media_filename, strip_media_metadata_bytes
from schemas import ImageRequest, VideoRequest
from thumbnails import source_version
from routers._core import core

router = APIRouter()


# ------------------------- 管理：API 概览 / 任务 / 媒体 -------------------------
@router.get("/admin/api-overview")
def admin_api_overview(request: Request, _=Depends(core.auth)):
    """返回 API 网关实时调用指标、模型列表、接入地址与任务队列概览。"""
    tasks = core.store.tasks_snapshot()
    active_cnt = sum(1 for t in tasks if t.get("status") in ("queued", "processing"))
    queued_cnt = sum(1 for t in tasks if t.get("status") == "queued")
    completed_cnt = sum(1 for t in tasks if t.get("status") == "completed")
    failed_cnt = sum(1 for t in tasks if t.get("status") in ("failed", "interrupted"))
    base = core._public_base() or str(request.base_url).rstrip("/")
    return {
        "base_url": base + "/v1",
        "models": core.MODELS,
        "active_account_id": core.store.active_account_id(),
        "max_concurrency": core.CFG.max_concurrency,
        "antiban": core.store.get_antiban_config(),
        "telemetry": core._api_telemetry_snapshot(),
        "queue": {
            "active": active_cnt,
            "queued": queued_cnt,
            "completed": completed_cnt,
            "failed": failed_cnt,
            "total": len(tasks),
        },
    }


@router.get("/admin/tasks")
def admin_tasks(limit: int = 100, _=Depends(core.auth)):
    from urllib.parse import quote
    raw_tasks = core.store.list_tasks(max(1, min(limit, 300)))
    all_vals = core.store.tasks_snapshot()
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
        item["account_label"] = core._account_label_for(item.get("account"))
        res = item.get("result") or {}
        fname = res.get("filename") if isinstance(res, dict) else None
        if fname:
            fpath = os.path.join(core.CFG.media_dir, fname)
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


@router.post("/admin/tasks/{tid}/retry")
async def retry_task(tid: str, request: Request, _=Depends(core.auth)):
    """按原提示词、类型与安全上下文一键重新排队执行该任务。"""
    t = core.store.get_task(tid)
    if not t:
        raise HTTPException(404, "任务不存在")
    prompt = (t.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(400, "原任务提示词为空，无法重试")
    kind = t.get("kind") or "image"
    if kind == "video":
        ref_names = t.get("ref_media_names") if isinstance(t.get("ref_media_names"), list) else None
        return await core.create_video(
            VideoRequest(
                prompt=prompt,
                duration=t.get("duration") or None,
                aspect_ratio=t.get("aspect_ratio") or None,
                size=t.get("size") or None,
                thread_id=t.get("thread_id") or None,
                parent_task_id=t.get("parent_task_id") or None,
                muse_thread_url=t.get("muse_thread_url") or None,
                account_id=t.get("account") or None,
                edit_mode=t.get("edit_mode") or "auto",
                auto_concat=bool(t.get("auto_concat", False)),
                images=ref_names,
            ),
            request=request,
        )
    req = ImageRequest(
        prompt=prompt,
        size=t.get("size"),
        aspect_ratio=t.get("aspect_ratio") or None,
        thread_id=t.get("thread_id") or None,
        parent_task_id=t.get("parent_task_id") or None,
        muse_thread_url=t.get("muse_thread_url") or None,
        account_id=t.get("account") or None,
        response_format=t.get("response_format") or "url",
    )
    full_prompt = core.build_image_prompt(req, [])
    return core._queue_image(req, full_prompt, [])


@router.delete("/admin/tasks/{tid}")
def del_task(tid: str, _=Depends(core.auth)):
    if not core.store.delete_task(tid):
        raise HTTPException(404, "任务不存在")
    return {"deleted": True}


@router.post("/admin/tasks/clear")
def clear_tasks(payload: dict = Body(default={}), _=Depends(core.auth)):
    scope = str(payload.get("scope") or "finished").strip().lower()
    if scope not in ("finished", "failed", "all"):
        scope = "finished"
    return {"removed": core.store.clear_tasks(int(payload.get("keep") or 0), scope=scope), "scope": scope}


@router.get("/admin/media")
def admin_media(_=Depends(core.auth)):
    from urllib.parse import quote
    d = core.CFG.media_dir
    # 通过任务表反查每个媒体文件对应的提示词与生成账号
    meta_by_file: dict[str, dict] = {}
    for t in core.store.tasks_snapshot():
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
            is_video = ext in core.VIDEO_FORMATS
            total_bytes += stat.st_size
            if is_video:
                video_count += 1
            else:
                image_count += 1
            tmeta = meta_by_file.get(name) or {}
            item = {
                "name": name,
                "url": core.media_url(name),
                "bytes": stat.st_size,
                "mtime": int(stat.st_mtime),
                "kind": "video" if is_video else "image",
                "prompt": tmeta.get("prompt") or "",
                "task_id": tmeta.get("id") or "",
                "account": tmeta.get("account") or "",
                "account_label": core._account_label_for(tmeta.get("account")) if tmeta.get("account") else "",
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


@router.post("/admin/media/download-zip")
def download_media_zip(payload: dict = Body(default={}), _=Depends(core.auth)):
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
                p, _ = resolve_safe_media_path(f"media://{fn}", core.CFG.media_dir)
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


@router.post("/admin/media/delete")
def delete_media(payload: dict = Body(default={}), _=Depends(core.auth)):
    names = payload.get("names", [])
    if isinstance(names, str):
        names = [names]
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    d = core.CFG.media_dir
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
                core._clear_media_thumbnail(name)
                removed += 1
            except OSError as e:
                errors.append(f"{name}: {str(e)}")
    return {"removed": removed, "errors": errors}


@router.post("/admin/media/{name}/extract-frame")
async def admin_extract_video_frame(name: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """离线抽取视频首帧/中帧/尾帧或指定秒数帧为纯净无元数据 PNG（零上游请求）。"""
    position = str((payload or {}).get("position") or "last").strip().lower()
    try:
        info = await asyncio.to_thread(extract_video_frame, core.CFG.media_dir, core.CFG.data_dir, name, position)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc
    return {
        "ok": True,
        "filename": info["filename"],
        "url": core.media_url(info["filename"]),
        "media_ref": f"media://{info['filename']}",
        "size": info["size"],
        "position": info["position"],
        "source_video": info["source_video"],
    }


@router.post("/admin/media/{name}/extract-keyframes")
async def admin_extract_video_keyframes(name: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """离线等距抽取参考视频 N 张关键帧 PNG，供 AI 导演一键拉片反推分镜。"""
    try:
        count = max(2, min(8, int((payload or {}).get("count") or 4)))
    except (TypeError, ValueError):
        count = 4
    try:
        info = await asyncio.to_thread(extract_video_keyframes, core.CFG.media_dir, core.CFG.data_dir, name, count)
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc
    frames_out = [
        {
            "filename": f["filename"],
            "url": core.media_url(f["filename"]),
            "media_ref": f"media://{f['filename']}",
            "sec": f["sec"],
            "size": f["size"],
        }
        for f in info["frames"]
    ]
    return {
        "ok": True,
        "frames": frames_out,
        "duration_sec": info["duration_sec"],
        "source_video": info["source_video"],
    }


@router.post("/admin/media/probe")
async def admin_probe_media(payload: dict = Body(default={}), _=Depends(core.auth)):
    """批量快速探测本地视频真实时长（秒），用于可视化合片时间轴展示精确总时长。"""
    names = (payload or {}).get("names") or []
    if not isinstance(names, list):
        raise HTTPException(400, "names 必须是文件名数组")
    real_root = os.path.realpath(core.CFG.media_dir)

    def _probe_all() -> dict[str, float]:
        res_map: dict[str, float] = {}
        for raw in names[:100]:
            fn = safe_media_filename(raw)
            if not fn:
                continue
            full = os.path.realpath(os.path.join(real_root, fn))
            if full.startswith(real_root + os.sep) and os.path.isfile(full):
                res_map[fn] = probe_video_duration(full)
        return res_map

    durations = await asyncio.to_thread(_probe_all)
    return {"ok": True, "durations": durations}


@router.post("/admin/media/concat")
async def admin_concat_videos(payload: dict = Body(default={}), _=Depends(core.auth)):
    """离线无缝拼接多段视频为完整成片（支持最多 50 段、去接缝停顿、混入 BGM 与淡入淡出）。"""
    names = (payload or {}).get("names") or (payload or {}).get("filenames") or []
    if not isinstance(names, list) or len(names) < 2:
        raise HTTPException(400, "请至少提供 2 段视频文件名")
    if len(names) > 50:
        raise HTTPException(400, "单次最多拼接 50 段视频")
    try:
        trim_seam_sec = float((payload or {}).get("trim_seam_sec") or 0.0)
    except (TypeError, ValueError):
        trim_seam_sec = 0.0
    try:
        bgm_volume = float((payload or {}).get("bgm_volume") if (payload or {}).get("bgm_volume") is not None else 0.35)
    except (TypeError, ValueError):
        bgm_volume = 0.35
    try:
        fade_sec = float((payload or {}).get("fade_sec") or 0.0)
    except (TypeError, ValueError):
        fade_sec = 0.0
    bgm_filename = str((payload or {}).get("bgm_filename") or "").strip()
    raw_trims = (payload or {}).get("clip_trims")
    clip_trims = raw_trims if isinstance(raw_trims, list) else None
    try:
        info = await asyncio.to_thread(
            concat_video_clips,
            core.CFG.media_dir,
            core.CFG.data_dir,
            names,
            trim_seam_sec=trim_seam_sec,
            bgm_filename=bgm_filename,
            bgm_volume=bgm_volume,
            fade_sec=fade_sec,
            clip_trims=clip_trims,
        )
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from exc
    return {
        "ok": True,
        "filename": info["filename"],
        "url": core.media_url(info["filename"]),
        "media_ref": f"media://{info['filename']}",
        "size": info["size"],
        "clips": info["clips"],
        "clip_count": info.get("clip_count", len(info["clips"])),
        "duration_sec": info.get("duration_sec", 0.0),
    }


@router.post("/admin/media/upload")
async def admin_upload_media(file: UploadFile = File(...), _=Depends(core.auth)):
    """上传本地图片、视频或背景音乐到媒体库（校验真实魔数 + 后台线程剥离元数据 + 原子落盘）。"""
    allowed_mimes = {
        "image/png", "image/jpeg", "image/webp", "image/gif",
        "video/mp4", "video/webm", "video/quicktime",
        "audio/mpeg", "audio/mp4", "audio/wav", "audio/aac", "audio/ogg", "audio/flac",
    }
    content = await file.read(core.MAX_REFERENCE_IMAGE_BYTES + 1)
    if not content:
        raise HTTPException(400, "上传文件为空")
    if len(content) > core.MAX_REFERENCE_IMAGE_BYTES:
        raise HTTPException(400, f"单个文件不能超过 {core.MAX_REFERENCE_IMAGE_BYTES // (1024 * 1024)} MiB")

    sniffed = _sniff_mime(content)
    if sniffed not in allowed_mimes:
        raise HTTPException(400, f"文件内容校验未通过，仅支持真实图片、视频或音频（检测到：{sniffed or '未知格式'}）")

    def _clean_and_save() -> tuple[str, str, int]:
        os.makedirs(core.CFG.media_dir, exist_ok=True)
        if sniffed.startswith("audio/"):
            audio_ext_map = {
                "audio/mpeg": ".mp3", "audio/mp4": ".m4a", "audio/wav": ".wav",
                "audio/aac": ".aac", "audio/ogg": ".ogg", "audio/flac": ".flac",
            }
            final_ext = audio_ext_map.get(sniffed, ".mp3")
            fname = f"bgm_{int(time.time())}_{uuid.uuid4().hex[:6]}{final_ext}"
            out_path = os.path.join(core.CFG.media_dir, fname)
            out_fd, tmp_out = tempfile.mkstemp(prefix=".bgm-out-", suffix=final_ext, dir=core.CFG.media_dir)
            os.close(out_fd)
            try:
                with open(tmp_out, "wb") as f:
                    f.write(content)
                os.replace(tmp_out, out_path)
            finally:
                if os.path.exists(tmp_out):
                    try:
                        os.remove(tmp_out)
                    except OSError:
                        pass
            return fname, "audio", len(content)

        kind_val = "video" if sniffed.startswith("video/") else "image"
        raw_ext = core.REFERENCE_MIME_EXT.get(sniffed, ".mp4" if kind_val == "video" else ".png")
        tmp_fd, tmp_in = tempfile.mkstemp(prefix=".up-in-", suffix=raw_ext, dir=core.CFG.media_dir)
        os.close(tmp_fd)
        try:
            with open(tmp_in, "wb") as f:
                f.write(content)
            cleaned_bytes, final_mime = strip_media_metadata_bytes(tmp_in, core.CFG.data_dir, force_reencode_image=True)
            final_ext = core.REFERENCE_MIME_EXT.get(final_mime, raw_ext)
            fname = f"upload_{int(time.time())}_{uuid.uuid4().hex[:6]}{final_ext}"
            out_path = os.path.join(core.CFG.media_dir, fname)
            out_fd, tmp_out = tempfile.mkstemp(prefix=".up-out-", suffix=final_ext, dir=core.CFG.media_dir)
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
        "url": core.media_url(fname),
        "media_ref": f"media://{fname}",
        "kind": kind,
        "size": final_size,
    }


@router.get("/admin/accounts/health-summary")
def admin_accounts_health_summary(_=Depends(core.auth)):
    """汇总账号池健康度、代理出口 IP 去重与异常告警，用于 API 网关健康看板与画布选号。"""
    accs = core.store.list_accounts()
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


@router.get("/admin/canvases")
def admin_list_canvases(_=Depends(core.auth)):
    return {"canvases": core.canvases.list_canvases()}


@router.post("/admin/canvases")
def admin_create_canvas(payload: dict = Body(default={}), _=Depends(core.auth)):
    title = str((payload or {}).get("title") or "").strip() or "新创意画布"
    return core.canvases.create(title)


@router.get("/admin/canvases/{cid}")
def admin_get_canvas(cid: str, _=Depends(core.auth)):
    board = core.canvases.get(cid)
    if not board:
        raise HTTPException(404, "画布不存在")
    return board


@router.put("/admin/canvases/{cid}")
def admin_save_canvas(cid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    try:
        return core.canvases.save(cid, payload or {})
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/admin/canvases/{cid}")
def admin_delete_canvas(cid: str, _=Depends(core.auth)):
    if not core.canvases.delete(cid):
        raise HTTPException(404, "画布不存在")
    return {"ok": True, "deleted": cid}

@router.get("/admin/threads")
def admin_list_threads(kind: str | None = None, limit: int = 50, _=Depends(core.auth)):
    return {"threads": core.threads.list_threads(limit=max(1, min(200, limit)), kind=kind)}


@router.get("/admin/threads/{tid}")
def admin_get_thread(tid: str, _=Depends(core.auth)):
    th = core.threads.get(tid)
    if not th:
        raise HTTPException(404, "创作会话不存在")
    return th


@router.delete("/admin/threads/{tid}")
def admin_delete_thread(tid: str, _=Depends(core.auth)):
    if not core.threads.delete(tid):
        raise HTTPException(404, "创作会话不存在")
    return {"ok": True, "deleted": tid}


@router.delete("/admin/media/{name}")
def delete_single_media(name: str, _=Depends(core.auth)):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = os.path.join(core.CFG.media_dir, name)
    if not os.path.isfile(p):
        raise HTTPException(404, "文件不存在")
    try:
        os.remove(p)
        core._clear_media_thumbnail(name)
        return {"status": "ok", "deleted": name}
    except OSError as e:
        raise HTTPException(500, f"删除失败: {e}")

__all__ = [
    "router",
    "admin_accounts_health_summary",
    "admin_api_overview",
    "admin_concat_videos",
    "admin_create_canvas",
    "admin_delete_canvas",
    "admin_delete_thread",
    "admin_extract_video_frame",
    "admin_extract_video_keyframes",
    "admin_get_canvas",
    "admin_get_thread",
    "admin_list_canvases",
    "admin_list_threads",
    "admin_media",
    "admin_probe_media",
    "admin_save_canvas",
    "admin_tasks",
    "admin_upload_media",
    "clear_tasks",
    "del_task",
    "delete_media",
    "delete_single_media",
    "download_media_zip",
    "retry_task",
]
