"""v2.6.0 全栈审计回归测试：覆盖 P0 路由冲突、同线程 URL、优选账号、子 Key 越权、CDP 断连与 XFF 伪造防护。"""
from __future__ import annotations

import inspect
import types
from unittest.mock import MagicMock

import pytest
import websocket
from starlette.requests import Request

import app as muse_app
from cdp import CDP, CDPError
from engine import MuseEngine
from routers import accounts_admin, media_canvas


def _make_request(peer_ip: str = "127.0.0.1", headers: dict[str, str] | None = None) -> Request:
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/images/edits",
        "headers": raw_headers,
        "client": (peer_ip, 12345),
    }
    return Request(scope)


def test_batch_auto_login_route_precedes_dynamic_aid_route():
    paths = [getattr(r, "path", "") for r in accounts_admin.router.routes]
    idx_batch = paths.index("/admin/accounts/batch/auto-login")
    idx_single = paths.index("/admin/accounts/{aid}/auto-login")
    assert idx_batch < idx_single, "静态路由 /batch/auto-login 必须注册在 /{aid}/auto-login 之前"


def test_retry_task_accepts_request_parameter():
    sig = inspect.signature(media_canvas.retry_task)
    assert "request" in sig.parameters


def test_engine_current_thread_url_uses_cdp_js_and_filters_new():
    eng = object.__new__(MuseEngine)
    fake_page = MagicMock()
    eng._local = types.SimpleNamespace(page=fake_page)

    fake_page.js.return_value = "https://muse.ai/thread/abc123"
    assert eng._current_thread_url() == "https://muse.ai/thread/abc123"

    fake_page.js.return_value = "https://muse.ai/thread/new"
    assert eng._current_thread_url() == ""

    fake_page.js.return_value = "https://muse.ai/"
    assert eng._current_thread_url() == ""


def test_cdp_disconnect_raises_immediately_without_spinning():
    cdp = object.__new__(CDP)
    cdp.timeout = 5.0
    cdp._id = 0
    cdp._lock = MagicMock()
    cdp._lock.__enter__ = MagicMock(return_value=None)
    cdp._lock.__exit__ = MagicMock(return_value=None)
    cdp.ws = MagicMock()
    cdp.ws.recv.side_effect = websocket.WebSocketConnectionClosedException("closed")

    with pytest.raises(CDPError):
        cdp.send("Runtime.evaluate", {"expression": "1+1"}, timeout=3.0)
    assert cdp.ws.recv.call_count == 1


def test_client_ip_blocks_forwarded_loopback_bypass():
    req = _make_request(peer_ip="127.0.0.1", headers={"X-Real-IP": "127.0.0.1"})
    ip = muse_app._client_ip(req)
    assert not muse_app._is_loopback_ip(ip)

    req2 = _make_request(peer_ip="127.0.0.1", headers={"X-Forwarded-For": "127.0.0.1, 203.0.113.9"})
    assert muse_app._client_ip(req2) == "203.0.113.9"


def test_account_pool_honors_preferred_id_even_when_rotate_true():
    class DummyStore:
        accounts = [
            {"id": "a1", "enabled": True, "cookies": {"hatch_sess": "1"}, "allow_api": True, "cooldown_until": 0},
            {"id": "a2", "enabled": True, "cookies": {"hatch_sess": "2"}, "allow_api": True, "cooldown_until": 0},
        ]

        def active_account_id(self):
            return None

        def pick_account(self, preferred_id=None, rotate=False, force_rotate=False, exclude_ids=None, record_use=True, for_api=True):
            self.last_call = dict(preferred_id=preferred_id, rotate=rotate, force_rotate=force_rotate)
            if preferred_id and not rotate and not force_rotate:
                return self.accounts[1]
            return self.accounts[0]

    ds = DummyStore()
    pool = muse_app.AccountPool(ds)
    acc = pool.acquire(preferred_id="a2", rotate=True, force_rotate=False, timeout=1.0)
    assert acc["id"] == "a2"
    assert ds.last_call["rotate"] is False
    pool.release("a2")
