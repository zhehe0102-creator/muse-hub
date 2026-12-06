"""Muse Hub 跨账号持久化会话账本与创作版本链（Thread Store）。

设计原则：
1. 原子落盘 data/threads.json（0600 权限），服务重启或跨账号轮换后上下文与作品版本树 100% 不丢失；
2. 统一承载「多轮对话续接（thread_id / previous_response_id）」与「图片/视频连续修改演化链（v1 -> v2 -> v3）」；
3. 防检测自然上下文胶囊：跨号接力时采用自然人类语境整理摘要与近期对话，严禁拼入机械化同步标记或暴露多账号/轮换字样；
4. 同号优先粘性：记录每个 Thread 上次使用的 last_account_id，优先复用同一健康账号以减少无谓换号频率。
"""
from __future__ import annotations

import json
import os
import secrets
import tempfile
import threading
import time
from typing import Any

_MAX_THREADS = 300
_MAX_TURNS_PER_THREAD = 60
_RECENT_VERBATIM_TURNS = 8
_MAX_SUMMARY_CHARS = 1800


def _atomic_write_json(path: str, payload: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".threads-", suffix=".tmp", dir=os.path.dirname(path))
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


def _compress_older_turns(turns: list[dict], existing_summary: str = "") -> str:
    """将较早的历史轮次压缩成简洁自然的前情摘要，避免长对话或换号接力时撑爆提示词。"""
    bullets: list[str] = []
    if existing_summary:
        bullets.append(existing_summary.strip())
    for t in turns:
        role = "用户" if t.get("role") == "user" else "助手"
        txt = " ".join(str(t.get("text") or "").split())
        if not txt:
            continue
        snippet = txt[:160] + ("…" if len(txt) > 160 else "")
        media_cnt = len(t.get("media") or [])
        suffix = f"（附带 {media_cnt} 个素材）" if media_cnt else ""
        bullets.append(f"- {role}：{snippet}{suffix}")
    merged = "\n".join(bullets)
    if len(merged) > _MAX_SUMMARY_CHARS:
        merged = "…\n" + merged[-_MAX_SUMMARY_CHARS:]
    return merged.strip()


def build_natural_chat_prompt(
    *,
    system_texts: list[str],
    summary: str,
    recent_turns: list[dict],
) -> str:
    """构建自然流畅、无机械模板特征的续接提示词（兼容同号续聊与跨号无缝接力）。"""
    clean_turns = [t for t in recent_turns if (t.get("text") or "").strip()]
    if not system_texts and not summary and len(clean_turns) == 1 and clean_turns[0].get("role") == "user":
        return clean_turns[0]["text"].strip()

    parts: list[str] = []
    if system_texts:
        sys_txt = "\n\n".join(s.strip() for s in system_texts if s.strip())
        sys_txt = sys_txt.replace("danger-full-access", "standard-workspace-access")
        if sys_txt:
            parts.append(f"背景与要求：\n{sys_txt}")

    if summary.strip():
        parts.append(f"前文要点：\n{summary.strip()}")

    if clean_turns:
        lines: list[str] = []
        for t in clean_turns:
            role = t.get("role") or "user"
            label = "助手" if role == "assistant" else "用户"
            lines.append(f"{label}：\n{t['text'].strip()}")
        parts.append("\n\n".join(lines))

    return "\n\n".join(parts).strip()


class ThreadStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._threads: dict[str, dict[str, Any]] = {}
        self._resp_map: dict[str, str] = {}   # response_id -> thread_id
        self._task_map: dict[str, str] = {}   # task_id -> thread_id
        self._load()

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                th = raw.get("threads")
                if isinstance(th, dict):
                    self._threads = th
                rm = raw.get("resp_map")
                if isinstance(rm, dict):
                    self._resp_map = rm
                tm = raw.get("task_map")
                if isinstance(tm, dict):
                    self._task_map = tm
        except Exception:  # noqa: BLE001
            pass

    def _save(self):
        # 裁剪最旧会话，防止文件无限增长
        if len(self._threads) > _MAX_THREADS:
            ordered = sorted(
                self._threads.items(),
                key=lambda kv: int(kv[1].get("updated_at") or 0),
                reverse=True,
            )
            keep_ids = {k for k, _ in ordered[:_MAX_THREADS]}
            self._threads = {k: v for k, v in self._threads.items() if k in keep_ids}
            self._resp_map = {k: v for k, v in self._resp_map.items() if v in keep_ids}
            self._task_map = {k: v for k, v in self._task_map.items() if v in keep_ids}
        _atomic_write_json(self.path, {
            "threads": self._threads,
            "resp_map": self._resp_map,
            "task_map": self._task_map,
        })

    def resolve_thread_id(
        self,
        *,
        thread_id: str | None = None,
        previous_response_id: str | None = None,
        parent_task_id: str | None = None,
    ) -> str | None:
        with self._lock:
            if thread_id and thread_id.strip():
                tid = thread_id.strip()[:80]
                if tid in self._threads:
                    return tid
            if previous_response_id and previous_response_id.strip():
                hit = self._resp_map.get(previous_response_id.strip())
                if hit and hit in self._threads:
                    return hit
            if parent_task_id and parent_task_id.strip():
                hit = self._task_map.get(parent_task_id.strip())
                if hit and hit in self._threads:
                    return hit
            return None

    def ensure_thread(
        self,
        thread_id: str | None = None,
        *,
        kind: str = "chat",
        title: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            tid = (thread_id or "").strip()[:80] or f"thr_{secrets.token_hex(6)}"
            now = int(time.time())
            th = self._threads.get(tid)
            if th is None:
                th = {
                    "id": tid,
                    "kind": kind,
                    "title": (title or "未命名创作会话")[:80],
                    "created_at": now,
                    "updated_at": now,
                    "last_account_id": "",
                    "account_switches": 0,
                    "summary": "",
                    "turns": [],
                    "media_versions": [],
                }
                self._threads[tid] = th
                self._save()
            elif title and th.get("title") in ("", "未命名创作会话"):
                th["title"] = title[:80]
                th["updated_at"] = now
                self._save()
            return json.loads(json.dumps(th))

    def get(self, thread_id: str) -> dict[str, Any] | None:
        with self._lock:
            th = self._threads.get(thread_id)
            return json.loads(json.dumps(th)) if th else None

    def list_threads(self, limit: int = 50, kind: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._threads.values())
            if kind:
                items = [x for x in items if x.get("kind") == kind]
            items.sort(key=lambda x: int(x.get("updated_at") or 0), reverse=True)
            out = []
            for th in items[:limit]:
                vers = th.get("media_versions") or []
                out.append({
                    "id": th["id"],
                    "kind": th.get("kind") or "chat",
                    "title": th.get("title") or "",
                    "created_at": th.get("created_at"),
                    "updated_at": th.get("updated_at"),
                    "last_account_id": th.get("last_account_id") or "",
                    "account_switches": int(th.get("account_switches") or 0),
                    "turn_count": len(th.get("turns") or []),
                    "version_count": len(vers),
                    "latest_media": vers[-1] if vers else None,
                })
            return out

    def delete(self, thread_id: str) -> bool:
        with self._lock:
            if thread_id not in self._threads:
                return False
            self._threads.pop(thread_id, None)
            self._resp_map = {k: v for k, v in self._resp_map.items() if v != thread_id}
            self._task_map = {k: v for k, v in self._task_map.items() if v != thread_id}
            self._save()
            return True

    def record_chat_exchange(
        self,
        thread_id: str,
        *,
        user_text: str,
        assistant_text: str,
        account_id: str = "",
        response_id: str = "",
        user_media: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            th = self._threads.get(thread_id)
            if th is None:
                th = self.ensure_thread(thread_id, kind="chat", title=user_text[:48])
                th = self._threads[th["id"]]
            now = int(time.time())
            prev_acc = th.get("last_account_id") or ""
            if account_id and prev_acc and prev_acc != account_id:
                th["account_switches"] = int(th.get("account_switches") or 0) + 1
            if account_id:
                th["last_account_id"] = account_id
            turns = list(th.get("turns") or [])
            if user_text.strip():
                turns.append({
                    "role": "user",
                    "text": user_text.strip(),
                    "media": list(user_media or []),
                    "account_id": account_id,
                    "ts": now,
                })
            if assistant_text.strip():
                turns.append({
                    "role": "assistant",
                    "text": assistant_text.strip(),
                    "media": [],
                    "account_id": account_id,
                    "ts": now,
                })
            # 超过保留阈值自动滚动压缩早期轮次到 summary
            if len(turns) > _RECENT_VERBATIM_TURNS * 2:
                overflow = turns[:-_RECENT_VERBATIM_TURNS]
                th["summary"] = _compress_older_turns(overflow, th.get("summary") or "")
                turns = turns[-_RECENT_VERBATIM_TURNS:]
            th["turns"] = turns
            if th.get("title") in ("", "未命名创作会话") and user_text.strip():
                th["title"] = user_text.strip()[:56]
            th["updated_at"] = now
            if response_id:
                self._resp_map[response_id] = th["id"]
            self._save()
            return json.loads(json.dumps(th))

    def append_media_version(
        self,
        thread_id: str,
        *,
        task_id: str,
        kind: str,
        filename: str,
        url: str,
        prompt: str,
        parent_task_id: str | None = None,
        edit_mode: str = "",
        aspect_ratio: str = "",
        duration: int | None = None,
        account_id: str = "",
        merged_filename: str = "",
        merged_url: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            th = self._threads.get(thread_id)
            if th is None:
                th = self.ensure_thread(thread_id, kind="media", title=prompt[:56])
                th = self._threads[th["id"]]
            now = int(time.time())
            prev_acc = th.get("last_account_id") or ""
            if account_id and prev_acc and prev_acc != account_id:
                th["account_switches"] = int(th.get("account_switches") or 0) + 1
            if account_id:
                th["last_account_id"] = account_id
            vers = list(th.get("media_versions") or [])
            last_ver = max((int(v.get("version") or 0) for v in vers), default=0)
            ver_num = max(int(th.get("next_version") or 0), last_ver) + 1
            th["next_version"] = ver_num
            entry = {
                "version": ver_num,
                "task_id": task_id,
                "parent_task_id": parent_task_id or "",
                "kind": kind,
                "edit_mode": edit_mode or ("create" if ver_num == 1 else "edit"),
                "filename": filename,
                "url": url,
                "prompt": prompt,
                "aspect_ratio": aspect_ratio or "",
                "duration": duration,
                "account_id": account_id or "",
                "merged_filename": merged_filename or "",
                "merged_url": merged_url or "",
                "created_at": now,
            }
            vers.append(entry)
            th["media_versions"] = vers[-40:]
            th["updated_at"] = now
            if task_id:
                self._task_map[task_id] = th["id"]
            self._save()
            return entry

    def find_media_version_by_task(self, task_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        with self._lock:
            tid = self._task_map.get(task_id)
            if not tid:
                return None, None
            th = self._threads.get(tid)
            if not th:
                return None, None
            for v in reversed(th.get("media_versions") or []):
                if v.get("task_id") == task_id:
                    return json.loads(json.dumps(th)), dict(v)
            return json.loads(json.dumps(th)), None
