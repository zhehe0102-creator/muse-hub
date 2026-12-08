"""Muse Hub AI 导演提示词工坊、外部多模型 API 中心与 Muse 交互式任务续接路由。"""
from __future__ import annotations

from typing import Any
import asyncio
import json
import os
import queue
import re
import threading
import time

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import StreamingResponse

from engine import MuseAuthError
from generation_timing import TaskTiming
from llm_providers import BUILTIN_MUSE_PROVIDER_ID, fetch_provider_models, stream_external_llm, test_provider_connection
from media_continuity import concat_video_clips, load_local_media_as_data_url, safe_media_filename
from prompt_director import DIRECTOR_MODES, build_compaction_messages, build_director_system_prompt, build_optimize_messages, extract_prompt_cards, parse_optimize_response
from prompt_studio_store import normalize_studio_params
from routers._core import core

router = APIRouter()


def _front_proxy_url() -> str | None:
    """将全局前置中转代理组装为 requests 可用的代理 URL（若已启用）。"""
    fp = core.store.get_front_proxy()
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
        full = os.path.join(core.CFG.media_dir, fn)
        if os.path.isfile(full):
            out.append(full)
    return out


def _pick_muse_chat_account():
    browser_excluded = core._browser_mutex_excluded_ids()
    excluded = browser_excluded | core.ACCOUNT_POOL.busy_snapshot()
    locked_id = core.store.active_account_id()
    acc = core.store.pick_account(
        preferred_id=(locked_id if locked_id and locked_id not in excluded else None),
        rotate=not bool(locked_id and locked_id not in excluded),
        exclude_ids=excluded,
        record_use=False,
        for_api=True,
    )
    if not acc:
        acc = core.store.pick_account(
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
    core._apply_human_pace(acc["id"])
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
            refs.append(load_local_media_as_data_url(p, core.CFG.data_dir))
        except Exception as exc:  # noqa: BLE001
            core.log.warning("内置导演读取参考图失败 (%s): %s", os.path.basename(p), exc)
    used_ref = [acc["id"]]
    try:
        out = "".join(core.safe_chat_stream(
            acc["cookies"], full_prompt, acc.get("cookies_exp"),
            timeout, account_id=acc["id"], used_account_ref=used_ref,
            reference_images=refs or None,
        ))
    except Exception as exc:  # noqa: BLE001
        final_aid = used_ref[0] if used_ref else acc["id"]
        core.store.record_api_failure(final_aid, str(exc), force_cooldown=isinstance(exc, MuseAuthError))
        raise
    final_aid = used_ref[0] if used_ref else acc["id"]
    core.store.record_api_success(final_aid)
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
    prov, use_model = core.llm_providers.resolve_selection(provider_id, model, purpose=purpose)
    if prov is not None:
        content, reasoning = core.call_external_llm(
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


@router.post("/admin/canvas/parse-script")
async def admin_canvas_parse_script(payload: dict = Body(default={}), _=Depends(core.auth)):
    """使用 AI 大模型智能解析任意格式长脚本：自动分离「全局统一设定/通用尾巴」与「真正要拍的独立视频镜头」。"""
    p = payload or {}
    raw_script = str(p.get("script") or "").strip()
    if not raw_script:
        raise HTTPException(400, "请先粘贴分镜脚本或长篇提示词")
    if len(raw_script) > 30000:
        raw_script = raw_script[:30000]
    default_ratio = str(p.get("aspect_ratio") or "16:9").strip() or "16:9"
    try:
        default_dur = max(5, min(10, int(float(p.get("gen_duration") or 10))))
    except (TypeError, ValueError):
        default_dur = 10
    provider_id = str(p.get("provider_id") or "").strip() or None
    model = str(p.get("model") or "").strip() or None
    existing_tail = str(p.get("existing_tail") or "").strip()[:1200]
    last_shot_summary = str(p.get("last_shot_summary") or "").strip()[:600]
    continue_mode = bool(p.get("continue_mode"))

    sys_prompt = (
        "你是顶级影视制片统筹与 AI 视频分镜解析专家。\n"
        "用户会提交以下任意一种输入：\n"
        "A. 简短的场景/故事创意（例如“拍一个30秒的新疆旅拍”或“雨夜武侠对决：先屋檐滴雨、再拔刀交锋、最后收刀离开”）；\n"
        "B. 带【1. 画幅与机位硬锁】【2. 胶片颗粒与调色引擎】【角色设定】【旁白表】等全局技术设定的专业长脚本。\n\n"
        "你的核心任务是**精准区分“全局技术设定”与“真正要拍摄的视频镜头”**，绝不能把【1. 画幅硬锁】【2. 调色引擎】【3. 连续性总控】【4. 光源锁】【6. 同期音轨】【7. 物理规则 1/2/3/4/5】【8. 违禁黑名单 Avoid】这类全局设定误拆成视频镜头！\n\n"
        "严格遵守以下规则：\n"
        "1. 将所有全局通用设定（画幅、摄影机/镜头焦段、胶片颗粒、光化学调色、固定角色不可变身份块、双光源动机、物理连续性硬规则、违禁黑名单 Avoid）精炼合并到 `global_tail` 字段（约 200~700 字高密度可执行通用后缀）。若用户输入简短场景，请主动为其设计电影级统一画风、光影与固定角色外貌特征写入 `global_tail`。\n"
        "2. 将真正需要生成视频的画面段落拆解为 `shots` 数组（最多 50 镜）：\n"
        "   - 若原脚本已明确给出具体镜数或分镜段（例如“【5. 逐秒四镜完整电影分镜脚本】”里的镜头 1~4，或第1镜~第28镜），**必须严格按原脚本的实际镜头数逐一提取（原脚本 4 镜就只输出 4 镜，绝不多拆也不把【6】音轨或【7】规则列表拆成多余镜头）**，并将【6. 音轨/对白】中对应时间段的拟音与台词融入对应镜头的 `prompt` 中；\n"
        "   - 若用户输入简短场景要求或未显式分镜的连续剧情（如 20秒/30秒/60秒故事），请按每镜 8~10 秒自动拆成 2~6 个**首尾动作与机位严密顺延**的连贯镜头，并在每镜开头自然承接上一镜结尾状态，确保可在同一对话内连续拍摄；\n"
        "   - 每镜 `prompt` 必须是可直接送给 Muse 生成视频的完整纯净画面词（不含“【1. 全局设定】”标题或无关说明），并明确单一清晰主运镜、人物外貌、环境光线、对应拟音/对白与物理细节；\n"
        "   - 若脚本对某镜指定了最终剪辑目标时长（如 0.0–5.0秒 → 5、5.0–10.0秒 → 5、10.0–15.5秒 → 5.5、2.5s / 3.5秒），填入 `trim_sec`（数字，0 表示不裁剪保留全长）；`duration` 为送给 Muse 的单镜生成秒数（只能是 5、8 或 10）。\n"
        "3. 严格仅输出如下 JSON 对象（不要输出任何额外解释或代码块以外的文字）：\n"
        "{\n"
        '  "aspect_ratio": "16:9",\n'
        '  "gen_duration": 10,\n'
        '  "global_tail": "浓缩提炼后的全局通用画风/胶片/角色身份/防变形尾巴",\n'
        '  "shots": [\n'
        '    {"title": "第1镜 · 简短标题", "prompt": "该镜头的完整可执行画面、动作、运镜与音画提示词", "trim_sec": 0, "duration": 10}\n'
        "  ]\n"
        "}"
    )
    cont_ctx = ""
    if continue_mode:
        cont_ctx = "\n【顺延续拍上下文（请严格保持人物外貌、服装、光影与色调前后一致，并自然承接上一镜结尾动作）】\n"
        if existing_tail:
            cont_ctx += f"- 已有全局画风与角色锁：{existing_tail}\n"
        if last_shot_summary:
            cont_ctx += f"- 上一镜结尾画面：{last_shot_summary}\n"
    user_msg = (
        f"默认目标画幅：{default_ratio}，默认单镜生成时长：{default_dur} 秒。{cont_ctx}\n\n"
        f"【用户提交的场景 / 完整脚本】\n{raw_script}"
    )
    try:
        raw_out, _reason, used_prov, used_model = await asyncio.to_thread(
            lambda: _run_prompt_llm_sync(
                [{"role": "user", "content": user_msg}],
                sys_prompt,
                provider_id=provider_id,
                model=model,
                purpose="chat",
                temperature=0.25,
                max_tokens=16384,
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"AI 智能拆镜失败: {_safe_llm_err(exc)}") from exc

    obj = None
    raw_txt = (raw_out or "").strip()
    decoder = json.JSONDecoder()
    # 优先尝试 markdown ```json 代码块，再逐个 '{' 做 raw_decode 防止前后说明文本中带花括号导致解析失败
    candidates: list[str] = []
    for fm in re.finditer(r"```(?:json)?\s*([\s\S]*?)```", raw_txt, re.I):
        candidates.append(fm.group(1).strip())
    candidates.append(raw_txt)
    for cand in candidates:
        idx = 0
        while True:
            pos = cand.find("{", idx)
            if pos < 0:
                break
            try:
                parsed, _ = decoder.raw_decode(cand, pos)
                if isinstance(parsed, dict) and isinstance(parsed.get("shots"), list):
                    obj = parsed
                    break
            except Exception:  # noqa: BLE001
                pass
            idx = pos + 1
        if obj is not None:
            break
    if obj is None:
        raise HTTPException(502, "AI 未返回有效 JSON 分镜结构，请重试或切换模型")

    raw_shots = obj.get("shots") if isinstance(obj, dict) else None
    if not isinstance(raw_shots, list) or not raw_shots:
        raise HTTPException(502, "AI 未能从脚本中识别出可拍摄的视频镜头，请补充具体画面描写后重试")

    shots_out = []
    for idx, item in enumerate(raw_shots[:50], start=1):
        if not isinstance(item, dict):
            continue
        pr = str(item.get("prompt") or "").strip()
        if not pr:
            continue
        title = str(item.get("title") or f"第{idx}镜").strip()[:40]
        try:
            ts = round(max(0.0, min(60.0, float(item.get("trim_sec") or 0))), 1)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            dv = int(float(item.get("duration") or default_dur))
            dv = 10 if dv >= 9 else (8 if dv >= 7 else 5)
        except (TypeError, ValueError):
            dv = default_dur
        shots_out.append({
            "order": len(shots_out) + 1,
            "title": title,
            "prompt": pr,
            "trim_sec": ts,
            "duration": dv,
        })
    if not shots_out:
        raise HTTPException(502, "解析出的有效镜头为空，请检查脚本内容")

    ar = str(obj.get("aspect_ratio") or default_ratio).strip()
    if ar not in ("16:9", "9:16", "1:1", "4:3", "3:4"):
        ar = default_ratio
    return {
        "ok": True,
        "aspect_ratio": ar,
        "gen_duration": default_dur,
        "global_tail": str(obj.get("global_tail") or "").strip(),
        "shots": shots_out,
        "provider": used_prov,
        "model": used_model,
    }


@router.post("/admin/canvas/enhance-prompt")
async def admin_canvas_enhance_prompt(payload: dict = Body(default={}), _=Depends(core.auth)):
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

    enh_params = normalize_studio_params(payload.get("params") if isinstance(payload, dict) else {})
    sys_p, msgs = build_optimize_messages(
        draft=raw,
        kind=kind,
        aspect_ratio=aspect_ratio,
        duration=dur_n,
        has_ref=has_ref,
        edit_mode=edit_mode,
        prompt_detail=str(enh_params.get("prompt_detail") or "standard"),
        target_chars=int(enh_params.get("target_chars") or 0),
        output_lang=str(enh_params.get("output_lang") or "zh"),
        prompt_style=str(enh_params.get("prompt_style") or "auto"),
        prompt_enhancers=list(enh_params.get("prompt_enhancers") or []),
    )
    try:
        content, _reasoning, used_prov, used_model = await asyncio.to_thread(
            lambda: _run_prompt_llm_sync(
                msgs, sys_p, provider_id=provider_id, model=model, purpose="enhance",
                temperature=float(enh_params.get("temperature") if enh_params.get("temperature") is not None else 0.6),
                max_tokens=int(enh_params.get("max_tokens") or 8192),
                reasoning_effort=str(enh_params.get("reasoning_effort") or "auto"),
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

@router.get("/admin/llm/providers")
def admin_llm_list_providers(_=Depends(core.auth)):
    return core.llm_providers.list_public()


@router.post("/admin/llm/providers")
def admin_llm_create_provider(payload: dict = Body(default={}), _=Depends(core.auth)):
    try:
        item = core.llm_providers.create(payload or {})
        return {"ok": True, "provider": item, "defaults": core.llm_providers.get_defaults()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.put("/admin/llm/providers/{pid}")
def admin_llm_update_provider(pid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    try:
        item = core.llm_providers.update(pid, payload or {})
        return {"ok": True, "provider": item}
    except KeyError:
        raise HTTPException(404, "API 渠道不存在") from None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.delete("/admin/llm/providers/{pid}")
def admin_llm_delete_provider(pid: str, _=Depends(core.auth)):
    try:
        if not core.llm_providers.delete(pid):
            raise HTTPException(404, "API 渠道不存在")
        return {"ok": True, "deleted": pid, "defaults": core.llm_providers.get_defaults()}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.put("/admin/llm/defaults")
def admin_llm_set_defaults(payload: dict = Body(default={}), _=Depends(core.auth)):
    try:
        defs = core.llm_providers.set_defaults(payload or {})
        return {"ok": True, "defaults": defs}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


def _safe_llm_err(exc: Exception) -> str:
    """脱敏上游外部大模型异常信息，防止 URL 查询密钥或代理凭据回显。"""
    msg = str(exc or type(exc).__name__)
    msg = re.sub(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", r"\1***", msg, flags=re.I)
    msg = re.sub(r"(https?|socks5h?)://[^:@\s]+:[^@\s]+@", r"\1://***:***@", msg, flags=re.I)
    return msg[:360]


@router.post("/admin/llm/probe-models")
async def admin_llm_probe_models(payload: dict = Body(default={}), _=Depends(core.auth)):
    """无需先保存即可直接按表单里的 Base URL + Key 拉取远程可用模型列表。"""
    p = payload or {}
    pid = str(p.get("provider_id") or "").strip()
    existing = core.llm_providers.get_raw(pid) if pid else None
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
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"拉取模型失败: {_safe_llm_err(exc)}") from exc
    return {"ok": True, "models": models, "count": len(models)}


@router.post("/admin/llm/providers/{pid}/fetch-models")
async def admin_llm_fetch_models(pid: str, _=Depends(core.auth)):
    prov = core.llm_providers.get_raw(pid)
    if not prov:
        raise HTTPException(404, "API 渠道不存在")
    try:
        models = await asyncio.to_thread(fetch_provider_models, prov, _front_proxy_url())
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"拉取模型列表失败: {_safe_llm_err(exc)}") from exc
    return {"ok": True, "models": models, "count": len(models)}


@router.post("/admin/llm/providers/{pid}/test")
async def admin_llm_test_provider(pid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    prov = core.llm_providers.get_raw(pid)
    if not prov:
        raise HTTPException(404, "API 渠道不存在")
    test_model = str((payload or {}).get("model") or "").strip()
    try:
        res = await asyncio.to_thread(test_provider_connection, prov, test_model, _front_proxy_url())
        return res
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"连通性测试失败: {_safe_llm_err(exc)}") from exc


# =====================================================================
# AI 导演提示词工坊（持久化多轮对话 + 自动续接 + 5 维自动优化 + 长期记忆）
# =====================================================================

@router.get("/admin/prompt-studio/meta")
def admin_prompt_studio_meta(_=Depends(core.auth)):
    data = core.llm_providers.list_public()
    return {
        "modes": DIRECTOR_MODES,
        "providers": data["providers"],
        "defaults": data["defaults"],
        "presets": data["presets"],
        "default_params": core.prompt_studio.get_default_params(),
    }


@router.put("/admin/prompt-studio/default-params")
def admin_prompt_studio_set_default_params(payload: dict = Body(default={}), _=Depends(core.auth)):
    p = (payload or {}).get("params") if isinstance((payload or {}).get("params"), dict) else (payload or {})
    saved = core.prompt_studio.set_default_params(p)
    return {"ok": True, "params": saved}


@router.get("/admin/prompt-studio/sessions")
def admin_prompt_studio_list(canvas_id: str = "", q: str = "", _=Depends(core.auth)):
    return core.prompt_studio.list_sessions(canvas_id=canvas_id, query=q)


@router.post("/admin/prompt-studio/sessions")
def admin_prompt_studio_create(payload: dict = Body(default={}), _=Depends(core.auth)):
    defs = core.llm_providers.get_defaults()
    p = payload or {}
    session = core.prompt_studio.create(
        title=str(p.get("title") or ""),
        mode=str(p.get("mode") or "video"),
        canvas_id=str(p.get("canvas_id") or ""),
        provider_id=str(p.get("provider_id") or defs.get("chat_provider_id") or BUILTIN_MUSE_PROVIDER_ID),
        model=str(p.get("model") or defs.get("chat_model") or "muse-spark"),
        style_bible=str(p.get("style_bible") or ""),
    )
    return {"ok": True, "session": session}


@router.get("/admin/prompt-studio/resume")
def admin_prompt_studio_resume(canvas_id: str = "", _=Depends(core.auth)):
    defs = core.llm_providers.get_defaults()
    session = core.prompt_studio.resume(
        canvas_id=canvas_id,
        default_provider_id=str(defs.get("chat_provider_id") or BUILTIN_MUSE_PROVIDER_ID),
        default_model=str(defs.get("chat_model") or "muse-spark"),
    )
    return {"ok": True, "session": session}


@router.get("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_get(sid: str, _=Depends(core.auth)):
    s = core.prompt_studio.get(sid, touch_active=True)
    if not s:
        raise HTTPException(404, "对话会话不存在")
    return {"ok": True, "session": s}


@router.put("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_update(sid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    try:
        s = core.prompt_studio.update(sid, payload or {})
        return {"ok": True, "session": s}
    except KeyError:
        raise HTTPException(404, "对话会话不存在") from None


@router.delete("/admin/prompt-studio/sessions/{sid}")
def admin_prompt_studio_delete(sid: str, _=Depends(core.auth)):
    if not core.prompt_studio.delete(sid):
        raise HTTPException(404, "对话会话不存在")
    return {"ok": True, "deleted": sid}


@router.post("/admin/prompt-studio/sessions/{sid}/truncate")
def admin_prompt_studio_truncate(sid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    mid = str((payload or {}).get("message_id") or "").strip()
    if not mid:
        raise HTTPException(400, "缺少 message_id")
    try:
        s = core.prompt_studio.truncate_from(sid, mid)
        return {"ok": True, "session": s}
    except KeyError:
        raise HTTPException(404, "对话会话不存在") from None


def _compact_session_memory_sync(sid: str, provider_id: str | None = None, model: str | None = None,
                                 keep_recent: int = 8) -> dict[str, Any]:
    s = core.prompt_studio.get(sid)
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
    return core.prompt_studio.set_compaction(sid, mem_txt, target_end, style_bible=bible_txt or None)


@router.post("/admin/prompt-studio/sessions/{sid}/compact")
async def admin_prompt_studio_compact(sid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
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


@router.post("/admin/prompt-studio/optimize")
async def admin_prompt_studio_optimize(payload: dict = Body(default={}), _=Depends(core.auth)):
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
    opt_params = normalize_studio_params({
        **(p.get("params") if isinstance(p.get("params"), dict) else {}),
        "temperature": p.get("temperature") if p.get("temperature") is not None else 0.55,
        "max_tokens": p.get("max_tokens") or (p.get("params") or {}).get("max_tokens") or 8192,
        "reasoning_effort": p.get("reasoning_effort") or (p.get("params") or {}).get("reasoning_effort") or "auto",
    })
    sys_p, msgs = build_optimize_messages(
        draft=draft,
        kind=kind,
        aspect_ratio=aspect_ratio,
        duration=dur_n,
        has_ref=bool(p.get("has_ref")),
        edit_mode=str(p.get("edit_mode") or ""),
        goal=str(p.get("goal") or ""),
        prompt_detail=str(opt_params.get("prompt_detail") or "standard"),
        target_chars=int(opt_params.get("target_chars") or 0),
        output_lang=str(opt_params.get("output_lang") or "zh"),
        prompt_style=str(opt_params.get("prompt_style") or "auto"),
        prompt_enhancers=list(opt_params.get("prompt_enhancers") or []),
    )
    try:
        content, reasoning, used_prov, used_model = await asyncio.to_thread(
            lambda: _run_prompt_llm_sync(
                msgs, sys_p,
                provider_id=str(p.get("provider_id") or "").strip() or None,
                model=str(p.get("model") or "").strip() or None,
                purpose="enhance",
                temperature=float(opt_params["temperature"]),
                max_tokens=int(opt_params["max_tokens"]),
                reasoning_effort=str(opt_params["reasoning_effort"]),
            )
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"自动优化失败: {_safe_llm_err(exc)}") from exc
    result = parse_optimize_response(content, draft)
    result["provider"] = used_prov
    result["model"] = used_model
    result["reasoning"] = reasoning
    return {"ok": True, **result}


@router.post("/admin/prompt-studio/sessions/{sid}/chat")
async def admin_prompt_studio_chat(sid: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """流式多轮导演提示词对话（SSE），自动持久化历史与超长上下文滚动记忆。"""
    s = core.prompt_studio.get(sid)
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
        core.prompt_studio.update(sid, {"params": req_params})
    canvas_ctx = p.get("canvas_context") if isinstance(p.get("canvas_context"), dict) else {}
    raw_images = p.get("images") if isinstance(p.get("images"), list) else []
    safe_img_names = [fn for fn in (safe_media_filename(str(x or "")) for x in raw_images[:4]) if fn]
    img_paths = _resolve_studio_image_paths(safe_img_names)

    # 先落盘用户消息，确保断网/刷新都不丢
    prov, use_model = core.llm_providers.resolve_selection(provider_id, model, purpose="chat")
    used_pid = prov["id"] if prov else BUILTIN_MUSE_PROVIDER_ID
    used_pname = str(prov.get("name") or prov["id"]) if prov else "Muse 内置账号池"
    user_msg = core.prompt_studio.append_message(
        sid, "user", user_text,
        images=safe_img_names,
        provider_id=used_pid,
        model=use_model,
        mode=mode,
    )
    # 重新读取完整会话，按用户配置的上下文轮数拼装滚动记忆 + 最近窗口消息
    s_latest = core.prompt_studio.get(sid) or s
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
        target_chars=int(req_params.get("target_chars") or 0),
        variant_count=int(req_params.get("variant_count") or 1),
        prompt_style=str(req_params.get("prompt_style") or "auto"),
        prompt_enhancers=list(req_params.get("prompt_enhancers") or []),
    )
    def_kind = str(canvas_ctx.get("kind") or ("image" if mode == "image" else "video"))
    def_ratio = str(canvas_ctx.get("aspect_ratio") or "")
    try:
        def_dur = int(float(canvas_ctx.get("duration") or 5))
    except Exception:  # noqa: BLE001
        def_dur = 5

    q: queue.Queue[dict[str, Any] | None] = queue.Queue()
    stop_ev = threading.Event()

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
                    stop_event=stop_ev,
                ):
                    if stop_ev.is_set():
                        return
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
                core._apply_human_pace(acc["id"])
                flat_parts = [f"[系统设定]\n{sys_prompt}"]
                for m in llm_msgs[-12:]:
                    flat_parts.append(f"{'用户' if m['role'] == 'user' else '助手'}：{m['content']}")
                refs = []
                for pth in img_paths[:3]:
                    try:
                        refs.append(load_local_media_as_data_url(pth, core.CFG.data_dir))
                    except Exception as exc:  # noqa: BLE001
                        core.log.warning("内置导演读取参考图失败 (%s): %s", os.path.basename(pth), exc)
                used_ref = [acc["id"]]
                try:
                    for ch in core.safe_chat_stream(
                        acc["cookies"], "\n\n".join(flat_parts), acc.get("cookies_exp"),
                        90, account_id=acc["id"], used_account_ref=used_ref,
                        reference_images=refs or None,
                        stop_event=stop_ev,
                    ):
                        if stop_ev.is_set():
                            return
                        if ch:
                            content_acc.append(ch)
                            q.put({"event": "delta", "data": {"text": ch}})
                    core.store.record_api_success(used_ref[0] if used_ref else acc["id"])
                except Exception as exc:  # noqa: BLE001
                    core.store.record_api_failure(
                        used_ref[0] if used_ref else acc["id"],
                        str(exc),
                        force_cooldown=isinstance(exc, MuseAuthError),
                    )
                    raise

            full_content = "".join(content_acc).strip()
            full_reasoning = "".join(reason_acc).strip()
            if stop_ev.is_set() and not full_content:
                return
            latency_ms = int((time.monotonic() - t_start) * 1000)
            cards = extract_prompt_cards(
                full_content,
                default_kind=def_kind,
                default_ratio=def_ratio,
                default_duration=def_dur,
            )
            assistant_msg = core.prompt_studio.append_message(
                sid, "assistant", full_content,
                reasoning=full_reasoning,
                prompt_cards=cards,
                provider_id=used_pid,
                model=use_model,
                mode=mode,
                latency_ms=latency_ms,
                reasoning_effort=str(req_params.get("reasoning_effort") or "auto"),
            )
            # 当未压缩消息超过 22 条时，后台静默自动提炼长期滚动记忆（单会话防重入锁）
            cur_s = core.prompt_studio.get(sid) or {}
            uncompacted = len(cur_s.get("messages") or []) - int(cur_s.get("compacted_until") or 0)
            if uncompacted >= 22:
                _trigger_bg_compact(sid, used_pid, use_model, keep_recent=10)
            q.put({"event": "done", "data": {
                "message": assistant_msg,
                "prompt_cards": cards,
                "session_title": cur_s.get("title") or "",
            }})
        except Exception as exc:  # noqa: BLE001
            if not stop_ev.is_set():
                q.put({"event": "error", "data": {"error": _safe_llm_err(exc)}})
        finally:
            q.put(None)

    threading.Thread(target=_worker, daemon=True).start()

    async def _gen():
        try:
            while True:
                item = await asyncio.to_thread(q.get)
                if item is None:
                    break
                yield _sse_line(item["event"], item["data"])
        finally:
            stop_ev.set()

    return StreamingResponse(_gen(), media_type="text/event-stream", headers=core._SSE_HEADERS)


_COMPACT_LOCK = threading.Lock()
_COMPACT_INFLIGHT: set[str] = set()


def _trigger_bg_compact(sid: str, provider_id: str, model: str, keep_recent: int = 10):
    with _COMPACT_LOCK:
        if sid in _COMPACT_INFLIGHT:
            return
        _COMPACT_INFLIGHT.add(sid)

    def _run():
        try:
            _compact_session_memory_sync(sid, provider_id, model, keep_recent=keep_recent)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _COMPACT_LOCK:
                _COMPACT_INFLIGHT.discard(sid)

    threading.Thread(target=_run, daemon=True, name=f"ps-compact-{sid[:8]}").start()


# =====================================================================
# Muse 生成遇反问/选项时的「原线程点击续接 / AI 自动决策纠错」接口
# =====================================================================
_TASK_REPLY_LOCK = threading.Lock()
_TASK_REPLY_INFLIGHT: set[str] = set()


@router.post("/admin/tasks/{task_id}/reply")
async def admin_task_reply_continue(task_id: str, payload: dict = Body(default={}), _=Depends(core.auth)):
    """当 Muse 生成任务停在反问或给出 A/B/C 选项时，直接在原线程点击选项、发送自定义回复，或由 AI 自动决策续接。"""
    task = core.store.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    if task.get("status") in ("queued", "processing"):
        raise HTTPException(409, "该任务正在处理中，请勿重复提交续接")
    with _TASK_REPLY_LOCK:
        if task_id in _TASK_REPLY_INFLIGHT:
            raise HTTPException(409, "该任务已提交续接，请稍候")
        _TASK_REPLY_INFLIGHT.add(task_id)
    try:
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
            sys_p, msgs = core.build_muse_conflict_resolver_messages(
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
                if muse_choices:
                    choice = muse_choices[0]
                reply = choice or "请直接采用单段最优可执行方案立即开始生成，不要再停下反问确认。"
                reason = "已自动选择推荐方案并下发立即生成指令"

        send_text = reply or choice
        if not send_text:
            raise HTTPException(400, "请选择一个选项或输入后续回复内容")

        use_thread_url = ""
        use_account_id = orig_account_id
        if thread_url and orig_account_id:
            acc_obj = core.store.get_account(orig_account_id)
            if acc_obj and acc_obj.get("enabled", True) and acc_obj.get("cookies"):
                use_thread_url = thread_url
            else:
                use_account_id = None

        fallback_refs = None
        if use_thread_url:
            effective_prompt = send_text
        else:
            effective_prompt = (
                f"{task.get('prompt') or ''}\n\n"
                f"【冲突处理与最终决策（请严格照此立即直接生成，切勿再次反问）】：{send_text}"
            )
            saved_refs = [f"media://{fn}" for fn in (task.get("ref_media_names") or []) if safe_media_filename(str(fn))]
            if saved_refs:
                try:
                    fallback_refs = await asyncio.to_thread(core._prepare_reference_images, saved_refs)
                except Exception:  # noqa: BLE001
                    fallback_refs = None

        core.store.update_task(
            task_id,
            status="processing",
            progress=15,
            error="",
            needs_input=False,
            last_reply=send_text,
            auto_resolve_reason=reason,
        )
    except Exception:
        with _TASK_REPLY_LOCK:
            _TASK_REPLY_INFLIGHT.discard(task_id)
        raise

    def _worker():
        timing = TaskTiming(core.store, task_id)

        def _on_acquired():
            timing.acquired()
            core.store.update_task(task_id, progress=20)

        try:
            timeout = core.CFG.video_timeout if kind == "video" else core.CFG.image_timeout
            res, acc_id = core._run_generation(
                effective_prompt,
                kind,
                timeout,
                account_id=use_account_id,
                preferred_account_id=use_account_id,
                reference_images=fallback_refs,
                on_progress=lambda pr: core.store.update_task(task_id, progress=pr),
                on_acquired=_on_acquired,
                on_account=timing.account,
                on_queue=timing.queued,
                on_error=timing.error,
                continue_thread_url=use_thread_url or None,
                click_choice=(choice if use_thread_url else None),
                enforce_api_policy=(not bool(use_thread_url)),
            )
            fin = timing.finish()
            u = core.media_url(res["filename"])
            merged_filename = ""
            merged_url = ""
            merged_duration = 0.0
            if kind == "video" and task.get("auto_concat") and task.get("parent_video"):
                try:
                    mres = concat_video_clips(
                        core.CFG.media_dir, core.CFG.data_dir,
                        [str(task["parent_video"]), res["filename"]],
                        trim_seam_sec=0.12,
                    )
                    merged_filename = mres["filename"]
                    merged_url = core.media_url(merged_filename)
                    merged_duration = float(mres.get("duration_sec") or 0.0)
                except Exception as mexc:  # noqa: BLE001
                    core.log.warning("续接完成后自动拼接视频失败（保留单段结果）: %s", mexc)

            th_id = str(task.get("thread_id") or "")
            ver_num = task.get("version") or 1
            if th_id:
                try:
                    ver = core.threads.append_media_version(
                        th_id, task_id=task_id, kind=kind,
                        filename=res["filename"], url=u,
                        prompt=str(task.get("prompt") or ""),
                        edit_mode=str(task.get("edit_mode") or "create"),
                        aspect_ratio=str(task.get("aspect_ratio") or ""),
                        duration=task.get("duration"),
                        account_id=acc_id or "",
                        merged_filename=merged_filename,
                        merged_url=merged_url,
                    )
                    ver_num = ver.get("version", ver_num)
                except Exception:  # noqa: BLE001
                    pass
            muse_th_url = str(res.get("muse_thread_url") or use_thread_url or "")
            result_obj = {
                "url": u,
                "filename": res["filename"],
                "size": res["size"],
                "bytes": res["size"],
                "kind": res["kind"],
                "thread_id": th_id,
                "version": ver_num,
                "merged_filename": merged_filename,
                "merged_url": merged_url,
                "muse_thread_url": muse_th_url,
            }
            if merged_duration > 0:
                result_obj["merged_duration"] = merged_duration
            upd = dict(
                status="completed",
                progress=100,
                account=acc_id,
                needs_input=False,
                muse_thread_url=muse_th_url,
                url=u,
                result=result_obj,
                **fin,
            )
            if kind == "video":
                upd["video"] = {"url": u}
                if merged_url:
                    upd["merged_url"] = merged_url
            core.store.update_task(task_id, **upd)
            core._notify_macos("Muse Hub 续接生成完成", f"任务已完成：{send_text[:40]}")
        except Exception as exc:  # noqa: BLE001
            fin = timing.finish()
            extra_refusal = core._refusal_task_fields(exc)
            core.store.update_task(task_id, status="failed", error=str(exc), **extra_refusal, **fin)
            core._notify_macos("Muse Hub 续接生成失败", str(exc)[:80])
        finally:
            with _TASK_REPLY_LOCK:
                _TASK_REPLY_INFLIGHT.discard(task_id)

    threading.Thread(target=_worker, daemon=True).start()
    return {
        "ok": True,
        "task_id": task_id,
        "selected_choice": choice,
        "resolved_reply": send_text,
        "reason": reason,
        "in_same_thread": bool(use_thread_url),
    }

__all__ = [
    "router",
    "_COMPACT_INFLIGHT",
    "_COMPACT_LOCK",
    "_TASK_REPLY_INFLIGHT",
    "_TASK_REPLY_LOCK",
    "_call_muse_pool_prompt_sync",
    "_compact_session_memory_sync",
    "_front_proxy_url",
    "_pick_muse_chat_account",
    "_resolve_studio_image_paths",
    "_run_prompt_llm_sync",
    "_safe_llm_err",
    "_trigger_bg_compact",
    "admin_canvas_enhance_prompt",
    "admin_canvas_parse_script",
    "admin_llm_create_provider",
    "admin_llm_delete_provider",
    "admin_llm_fetch_models",
    "admin_llm_list_providers",
    "admin_llm_probe_models",
    "admin_llm_set_defaults",
    "admin_llm_test_provider",
    "admin_llm_update_provider",
    "admin_prompt_studio_chat",
    "admin_prompt_studio_compact",
    "admin_prompt_studio_create",
    "admin_prompt_studio_delete",
    "admin_prompt_studio_get",
    "admin_prompt_studio_list",
    "admin_prompt_studio_meta",
    "admin_prompt_studio_optimize",
    "admin_prompt_studio_resume",
    "admin_prompt_studio_truncate",
    "admin_prompt_studio_update",
    "admin_task_reply_continue",
]
