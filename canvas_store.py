"""Muse Hub 无限创意画布项目存储（data/canvases.json，原子写 + 0600 权限）。"""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
import time
from typing import Any

_MAX_CANVASES = 100
_MAX_NODES_PER_CANVAS = 240
_MAX_EDGES_PER_CANVAS = 480
_MAX_CANVAS_BYTES = 1024 * 1024  # 单画布 JSON 最大 1 MiB
_CID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _atomic_write_json(path: str, payload: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".canvases-", suffix=".tmp", dir=os.path.dirname(path))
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


class CanvasStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.RLock()
        self._boards: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
            boards = raw.get("canvases") if isinstance(raw, dict) else None
            if isinstance(boards, dict):
                self._boards = boards
        except Exception:  # noqa: BLE001
            pass

    def _save(self):
        if len(self._boards) > _MAX_CANVASES:
            ordered = sorted(
                self._boards.items(),
                key=lambda kv: int(kv[1].get("updated_at") or 0),
                reverse=True,
            )
            self._boards = dict(ordered[:_MAX_CANVASES])
        _atomic_write_json(self.path, {"canvases": self._boards})

    def ensure_default(self) -> dict[str, Any]:
        with self._lock:
            if not self._boards:
                return self.create("默认创意画布")
            ordered = sorted(
                self._boards.values(),
                key=lambda x: int(x.get("updated_at") or 0),
                reverse=True,
            )
            return json.loads(json.dumps(ordered[0]))

    def list_canvases(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self._boards:
                self.create("默认创意画布")
            items = sorted(
                self._boards.values(),
                key=lambda x: int(x.get("updated_at") or 0),
                reverse=True,
            )
            return [
                {
                    "id": b["id"],
                    "title": b.get("title") or "未命名画布",
                    "node_count": len(b.get("nodes") or []),
                    "edge_count": len(b.get("edges") or []),
                    "created_at": b.get("created_at"),
                    "updated_at": b.get("updated_at"),
                }
                for b in items
            ]

    def get(self, cid: str) -> dict[str, Any] | None:
        with self._lock:
            b = self._boards.get(cid)
            return json.loads(json.dumps(b)) if b else None

    def create(self, title: str = "") -> dict[str, Any]:
        with self._lock:
            now = int(time.time())
            cid = f"cv_{secrets.token_hex(5)}"
            board = {
                "id": cid,
                "title": (title or "未命名画布").strip()[:60],
                "viewport": {"x": 80, "y": 60, "zoom": 1.0},
                "nodes": [],
                "edges": [],
                "created_at": now,
                "updated_at": now,
            }
            self._boards[cid] = board
            self._save()
            return json.loads(json.dumps(board))

    def save(self, cid: str, payload: dict[str, Any]) -> dict[str, Any]:
        clean_cid = str(cid or "").strip()
        if not _CID_RE.match(clean_cid):
            raise ValueError("画布 ID 格式无效")
        if not isinstance(payload, dict):
            raise ValueError("画布数据格式无效")
        with self._lock:
            now = int(time.time())
            b = self._boards.get(clean_cid)
            if b is None:
                b = {
                    "id": clean_cid,
                    "title": "未命名画布",
                    "viewport": {"x": 80, "y": 60, "zoom": 1.0},
                    "nodes": [],
                    "edges": [],
                    "created_at": now,
                    "updated_at": now,
                }
            else:
                b = json.loads(json.dumps(b))
            if isinstance(payload.get("title"), str) and payload["title"].strip():
                b["title"] = payload["title"].strip()[:60]
            vp = payload.get("viewport")
            if isinstance(vp, dict):
                try:
                    vx = float(vp.get("x", 0))
                    vy = float(vp.get("y", 0))
                    vz = float(vp.get("zoom", 1.0))
                    if vx == vx and abs(vx) < 1e7 and vy == vy and abs(vy) < 1e7 and vz == vz:
                        b["viewport"] = {
                            "x": vx,
                            "y": vy,
                            "zoom": max(0.2, min(2.5, vz)),
                        }
                except (TypeError, ValueError):
                    pass
            if isinstance(payload.get("nodes"), list):
                b["nodes"] = [n for n in payload["nodes"][:_MAX_NODES_PER_CANVAS] if isinstance(n, dict)]
            if isinstance(payload.get("edges"), list):
                b["edges"] = [e for e in payload["edges"][:_MAX_EDGES_PER_CANVAS] if isinstance(e, dict)]
            b["updated_at"] = now
            encoded = json.dumps(b, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(encoded) > _MAX_CANVAS_BYTES:
                raise ValueError("单个画布数据超过 1 MB 上限，请清理冗余节点或拆分新画布")
            self._boards[clean_cid] = b
            self._save()
            return json.loads(json.dumps(b))

    def delete(self, cid: str) -> bool:
        with self._lock:
            if cid not in self._boards:
                return False
            self._boards.pop(cid, None)
            self._save()
            return True
