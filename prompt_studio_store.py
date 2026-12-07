"""Muse Hub AI 导演提示词工坊持久化会话仓库（data/prompt_studio.json）。

特性：
1. 原子写 + 0600 权限，服务重启/客户端关闭对话永久留存。
2. 支持按画布（canvas_id）绑定专属导演会话，同时记录全局最后活跃会话，实现打开即自动续接。
3. 支持超长对话滚动摘要（memory_summary）与创作圣经（style_bible），百轮讨论不丢核心设定。
4. 支持会话置顶、重命名、搜索、单条编辑/截断重发与提示词版本历史留存。
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from typing import Any

_MAX_SESSIONS = 150
_MAX_MESSAGES_PER_SESSION = 300


def _atomic_write_json(path: str, payload: dict[str, Any]):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".prompt-studio-", suffix=".tmp", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


_VALID_ENHANCERS = (
    "anti_conflict",
    "single_cam",
    "optics",
    "physics",
    "de_ai",
    "timeline",
    "lock_subject",
    "muse_stability",
    "audio_anchor",
)

_VALID_PROMPT_STYLES = (
    "auto",
    "film_realistic",
    "commercial",
    "cyberpunk",
    "guofeng",
    "anime",
    "noir",
    "macro_doc",
)

_DEFAULT_PARAMS: dict[str, Any] = {
    "reasoning_effort": "auto",  # auto | off | low | medium | high
    "temperature": 0.7,
    "max_tokens": 8192,
    "context_turns": 16,
    "output_lang": "zh",          # zh | en | bilingual
    "prompt_detail": "standard",  # concise | standard | cinematic | master | epic | custom
    "target_chars": 0,            # 0=按详细度自动 | 40~12000 自定义目标字数
    "variant_count": 1,           # 1~6 每次输出方案/镜头数
    "prompt_style": "auto",       # auto | film_realistic | commercial | cyberpunk | guofeng | anime | noir | macro_doc
    "prompt_enhancers": ["anti_conflict", "muse_stability", "optics", "physics", "de_ai"],
    "custom_system": "",
}


def normalize_studio_params(raw: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    out = dict(_DEFAULT_PARAMS)
    out["prompt_enhancers"] = list(_DEFAULT_PARAMS["prompt_enhancers"])
    if isinstance(base, dict):
        for k in _DEFAULT_PARAMS:
            if k in base:
                out[k] = list(base[k]) if isinstance(base[k], list) else base[k]
    if not isinstance(raw, dict):
        return out
    if "reasoning_effort" in raw:
        eff = str(raw.get("reasoning_effort") or "auto").strip().lower()
        if eff in ("auto", "off", "low", "medium", "high"):
            out["reasoning_effort"] = eff
    if "temperature" in raw and raw["temperature"] is not None:
        try:
            out["temperature"] = round(max(0.0, min(1.5, float(raw["temperature"]))), 2)
        except (TypeError, ValueError):
            pass
    if "max_tokens" in raw and raw["max_tokens"] is not None:
        try:
            out["max_tokens"] = max(512, min(65536, int(raw["max_tokens"])))
        except (TypeError, ValueError):
            pass
    if "context_turns" in raw and raw["context_turns"] is not None:
        try:
            out["context_turns"] = max(2, min(60, int(raw["context_turns"])))
        except (TypeError, ValueError):
            pass
    if "output_lang" in raw:
        lang = str(raw.get("output_lang") or "zh").strip().lower()
        if lang in ("zh", "en", "bilingual"):
            out["output_lang"] = lang
    if "prompt_detail" in raw:
        det = str(raw.get("prompt_detail") or "standard").strip().lower()
        if det in ("concise", "standard", "cinematic", "master", "epic", "custom"):
            out["prompt_detail"] = det
    if "target_chars" in raw and raw["target_chars"] is not None:
        try:
            tc = int(float(raw["target_chars"]))
            out["target_chars"] = 0 if tc <= 0 else max(40, min(12000, tc))
        except (TypeError, ValueError):
            pass
    if "variant_count" in raw and raw["variant_count"] is not None:
        try:
            out["variant_count"] = max(1, min(6, int(raw["variant_count"])))
        except (TypeError, ValueError):
            pass
    if "prompt_style" in raw:
        st = str(raw.get("prompt_style") or "auto").strip().lower()
        if st in _VALID_PROMPT_STYLES:
            out["prompt_style"] = st
    if "prompt_enhancers" in raw and isinstance(raw["prompt_enhancers"], list):
        cleaned: list[str] = []
        for item in raw["prompt_enhancers"]:
            s = str(item or "").strip().lower()
            if s in _VALID_ENHANCERS and s not in cleaned:
                cleaned.append(s)
        out["prompt_enhancers"] = cleaned
    if "custom_system" in raw:
        out["custom_system"] = str(raw.get("custom_system") or "").strip()[:10000]
    return out


class PromptStudioStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._last_active_id: str = ""
        self._canvas_bindings: dict[str, str] = {}
        self._default_params: dict[str, Any] = normalize_studio_params(None)
        self._load()

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                if isinstance(raw.get("sessions"), dict):
                    self._sessions = raw["sessions"]
                self._last_active_id = str(raw.get("last_active_id") or "")
                if isinstance(raw.get("canvas_bindings"), dict):
                    self._canvas_bindings = {
                        str(k): str(v) for k, v in raw["canvas_bindings"].items() if k and v
                    }
                if isinstance(raw.get("default_params"), dict):
                    self._default_params = normalize_studio_params(raw["default_params"])
        except Exception:  # noqa: BLE001
            pass

    def get_default_params(self) -> dict[str, Any]:
        with self._lock:
            return normalize_studio_params(self._default_params)

    def set_default_params(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._default_params = normalize_studio_params(params, self._default_params)
            self._save()
            return dict(self._default_params)

    def _save(self):
        if len(self._sessions) > _MAX_SESSIONS:
            ordered = sorted(
                self._sessions.items(),
                key=lambda kv: (bool(kv[1].get("pinned")), int(kv[1].get("updated_at") or 0)),
                reverse=True,
            )
            self._sessions = dict(ordered[:_MAX_SESSIONS])
        _atomic_write_json(
            self.path,
            {
                "sessions": self._sessions,
                "last_active_id": self._last_active_id,
                "canvas_bindings": self._canvas_bindings,
                "default_params": self._default_params,
                "updated_at": int(time.time()),
            },
        )

    @staticmethod
    def _summary_item(s: dict[str, Any]) -> dict[str, Any]:
        msgs = s.get("messages") or []
        last_preview = ""
        for m in reversed(msgs):
            txt = str(m.get("content") or "").strip()
            if txt:
                last_preview = txt.replace("\n", " ")[:90]
                break
        return {
            "id": s["id"],
            "title": s.get("title") or "新创作会话",
            "mode": s.get("mode") or "video",
            "canvas_id": s.get("canvas_id") or "",
            "provider_id": s.get("provider_id") or "",
            "model": s.get("model") or "",
            "pinned": bool(s.get("pinned")),
            "message_count": len(msgs),
            "has_memory": bool((s.get("memory_summary") or "").strip() or (s.get("style_bible") or "").strip()),
            "last_preview": last_preview,
            "created_at": s.get("created_at"),
            "updated_at": s.get("updated_at"),
        }

    def list_sessions(self, canvas_id: str = "", query: str = "") -> dict[str, Any]:
        with self._lock:
            q = (query or "").strip().lower()
            cid = (canvas_id or "").strip()
            items = list(self._sessions.values())
            if cid:
                # 当前画布关联会话优先排在前面，但不隐藏其他会话，方便跨画布复用
                items.sort(
                    key=lambda s: (
                        s.get("canvas_id") == cid,
                        bool(s.get("pinned")),
                        int(s.get("updated_at") or 0),
                    ),
                    reverse=True,
                )
            else:
                items.sort(
                    key=lambda s: (bool(s.get("pinned")), int(s.get("updated_at") or 0)),
                    reverse=True,
                )
            if q:
                filtered = []
                for s in items:
                    hay = (s.get("title") or "").lower() + "\n" + (s.get("style_bible") or "").lower()
                    if q in hay or any(q in str(m.get("content") or "").lower() for m in (s.get("messages") or [])[-12:]):
                        filtered.append(s)
                items = filtered
            return {
                "sessions": [self._summary_item(s) for s in items],
                "last_active_id": self._last_active_id,
                "canvas_binding": self._canvas_bindings.get(cid, "") if cid else "",
            }

    def create(
        self,
        title: str = "",
        mode: str = "video",
        canvas_id: str = "",
        provider_id: str = "",
        model: str = "",
        style_bible: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            now = int(time.time())
            sid = f"ps_{secrets.token_hex(5)}"
            session = {
                "id": sid,
                "title": (title or "新导演创作对话").strip()[:80],
                "mode": (mode or "video").strip()[:32],
                "canvas_id": (canvas_id or "").strip()[:48],
                "provider_id": (provider_id or "").strip()[:48],
                "model": (model or "").strip()[:160],
                "pinned": False,
                "params": normalize_studio_params(self._default_params),
                "style_bible": (style_bible or "").strip()[:12000],
                "memory_summary": "",
                "compacted_until": 0,
                "messages": [],
                "created_at": now,
                "updated_at": now,
            }
            self._sessions[sid] = session
            self._last_active_id = sid
            if session["canvas_id"]:
                self._canvas_bindings[session["canvas_id"]] = sid
            self._save()
            return json.loads(json.dumps(session))

    def get(self, sid: str, touch_active: bool = False) -> dict[str, Any] | None:
        with self._lock:
            s = self._sessions.get(sid)
            if not s:
                return None
            if touch_active:
                self._last_active_id = sid
                if s.get("canvas_id"):
                    self._canvas_bindings[s["canvas_id"]] = sid
                self._save()
            return json.loads(json.dumps(s))

    def resume(self, canvas_id: str = "", default_provider_id: str = "", default_model: str = "") -> dict[str, Any]:
        """智能自动续接：优先恢复当前画布绑定的历史会话 -> 最近全局活跃会话 -> 自动创建新会话。"""
        with self._lock:
            cid = (canvas_id or "").strip()
            target_id = ""
            if cid and cid in self._canvas_bindings and self._canvas_bindings[cid] in self._sessions:
                target_id = self._canvas_bindings[cid]
            elif cid:
                # 查找绑定过该画布的最近一条会话
                cands = [s for s in self._sessions.values() if s.get("canvas_id") == cid]
                if cands:
                    cands.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
                    target_id = cands[0]["id"]
            if not target_id and self._last_active_id and self._last_active_id in self._sessions:
                target_id = self._last_active_id
            if not target_id and self._sessions:
                ordered = sorted(self._sessions.values(), key=lambda x: int(x.get("updated_at") or 0), reverse=True)
                target_id = ordered[0]["id"]
            if target_id:
                self._last_active_id = target_id
                if cid:
                    self._canvas_bindings[cid] = target_id
                self._save()
                return json.loads(json.dumps(self._sessions[target_id]))
            return self.create(
                title="默认导演提示词对话",
                mode="video",
                canvas_id=cid,
                provider_id=default_provider_id,
                model=default_model,
            )

    def update(self, sid: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(sid)
            if not s:
                raise KeyError("会话不存在")
            if isinstance(payload.get("title"), str) and payload["title"].strip():
                s["title"] = payload["title"].strip()[:80]
            if isinstance(payload.get("mode"), str) and payload["mode"].strip():
                s["mode"] = payload["mode"].strip()[:32]
            if "canvas_id" in payload:
                cid = str(payload.get("canvas_id") or "").strip()[:48]
                s["canvas_id"] = cid
                if cid:
                    self._canvas_bindings[cid] = sid
            if "provider_id" in payload:
                s["provider_id"] = str(payload.get("provider_id") or "").strip()[:48]
            if "model" in payload:
                s["model"] = str(payload.get("model") or "").strip()[:160]
            if "pinned" in payload:
                s["pinned"] = bool(payload["pinned"])
            if "style_bible" in payload:
                s["style_bible"] = str(payload.get("style_bible") or "").strip()[:12000]
            if "memory_summary" in payload:
                s["memory_summary"] = str(payload.get("memory_summary") or "").strip()[:12000]
            if isinstance(payload.get("params"), dict):
                merged_p = normalize_studio_params(payload["params"], s.get("params"))
                s["params"] = merged_p
                # 同步固化为全局默认导演参数，新建会话/切换画布不再回退默认
                self._default_params = dict(merged_p)
            s["updated_at"] = int(time.time())
            self._last_active_id = sid
            self._save()
            return json.loads(json.dumps(s))

    def append_message(
        self,
        sid: str,
        role: str,
        content: str,
        *,
        reasoning: str = "",
        prompt_cards: list[dict[str, Any]] | None = None,
        images: list[str] | None = None,
        provider_id: str = "",
        model: str = "",
        mode: str = "",
        latency_ms: int = 0,
        reasoning_effort: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(sid)
            if not s:
                raise KeyError("会话不存在")
            now = int(time.time())
            msg = {
                "id": f"m_{secrets.token_hex(4)}",
                "role": "assistant" if role == "assistant" else "user",
                "content": str(content or ""),
                "reasoning": str(reasoning or ""),
                "prompt_cards": list(prompt_cards or []),
                "images": list(images or [])[:4],
                "provider_id": provider_id,
                "model": model,
                "mode": mode or s.get("mode") or "video",
                "latency_ms": int(latency_ms or 0),
                "reasoning_effort": str(reasoning_effort or ""),
                "created_at": now,
            }
            msgs = s.setdefault("messages", [])
            # 首次用户提问时，若标题仍为默认名，自动按首句生成语义标题
            if role == "user" and not msgs and (s.get("title") or "").startswith(("新导演", "默认导演", "新创作")):
                clean_title = " ".join(str(content or "").strip().split())[:26]
                if clean_title:
                    s["title"] = clean_title
            msgs.append(msg)
            if len(msgs) > _MAX_MESSAGES_PER_SESSION:
                overflow = len(msgs) - _MAX_MESSAGES_PER_SESSION
                del msgs[:overflow]
                s["compacted_until"] = max(0, int(s.get("compacted_until") or 0) - overflow)
            if provider_id:
                s["provider_id"] = provider_id
            if model:
                s["model"] = model
            if mode:
                s["mode"] = mode
            s["updated_at"] = now
            self._last_active_id = sid
            if s.get("canvas_id"):
                self._canvas_bindings[s["canvas_id"]] = sid
            self._save()
            return json.loads(json.dumps(msg))

    def truncate_from(self, sid: str, message_id: str) -> dict[str, Any]:
        """从指定消息（含该条）开始截断，支持用户修改历史提问或重新生成某轮回复。"""
        with self._lock:
            s = self._sessions.get(sid)
            if not s:
                raise KeyError("会话不存在")
            msgs = s.get("messages") or []
            idx = next((i for i, m in enumerate(msgs) if m.get("id") == message_id), -1)
            if idx >= 0:
                s["messages"] = msgs[:idx]
                s["compacted_until"] = min(int(s.get("compacted_until") or 0), len(s["messages"]))
                s["updated_at"] = int(time.time())
                self._save()
            return json.loads(json.dumps(s))

    def set_compaction(self, sid: str, memory_summary: str, compacted_until: int,
                       style_bible: str | None = None) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(sid)
            if not s:
                raise KeyError("会话不存在")
            s["memory_summary"] = str(memory_summary or "").strip()[:12000]
            s["compacted_until"] = max(0, int(compacted_until))
            if style_bible is not None and style_bible.strip():
                s["style_bible"] = style_bible.strip()[:12000]
            s["updated_at"] = int(time.time())
            self._save()
            return json.loads(json.dumps(s))

    def delete(self, sid: str) -> bool:
        with self._lock:
            if sid not in self._sessions:
                return False
            self._sessions.pop(sid, None)
            if self._last_active_id == sid:
                self._last_active_id = ""
            for k in [k for k, v in self._canvas_bindings.items() if v == sid]:
                self._canvas_bindings.pop(k, None)
            self._save()
            return True
