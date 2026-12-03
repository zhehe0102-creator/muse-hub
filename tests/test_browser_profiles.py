"""Tests for Muse Hub account lock, independent Chrome profiles, quick login, and conservative mode."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class _FakeProc:
    def __init__(self, pid=42424):
        self.pid = pid
        self._rc = None

    def poll(self):
        return self._rc

    def terminate(self):
        self._rc = 0

    def wait(self, timeout=None):
        self._rc = 0
        return 0

    def kill(self):
        self._rc = -9


class _FakeCDP:
    def __init__(self, initial_cookies=None):
        self.cookies = dict(initial_cookies or {})
        self.sent = []
        self.closed = False

    def send(self, method, params=None, timeout=None):
        self.sent.append((method, params or {}))
        if method == "Network.clearBrowserCookies":
            self.cookies.clear()
            return {"result": {}}
        if method == "Network.setCookie":
            p = params or {}
            self.cookies[p["name"]] = p["value"]
            return {"result": {"success": True}}
        if method == "Network.getCookies":
            return {
                "result": {
                    "cookies": [
                        {"name": k, "value": v, "expires": int(time.time()) + 7200}
                        for k, v in self.cookies.items()
                    ]
                }
            }
        return {"result": {}}

    def close(self):
        self.closed = True


class Client:
    def __init__(self, asgi_app, headers):
        self.app = asgi_app
        self.headers = headers

    async def request(self, method, path, json_body=None, headers=None):
        body = json.dumps(json_body).encode() if json_body is not None else b""
        hdr = {**self.headers, **(headers or {}), "content-length": str(len(body))}
        if json_body is not None:
            hdr.setdefault("content-type", "application/json")
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
            "query_string": b"", "root_path": "",
            "headers": [(k.lower().encode(), v.encode()) for k, v in hdr.items()],
            "server": ("127.0.0.1", 18620), "client": ("127.0.0.1", 1),
        }
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.Event().wait()

        async def send(msg):
            messages.append(msg)

        await self.app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return SimpleNamespace(
            status_code=start["status"],
            text=raw.decode("utf-8", errors="replace"),
            json=lambda: json.loads(raw.decode("utf-8")),
        )


def _load_isolated_app(home: str):
    os.environ.update(
        MUSE2API_HOME=home,
        MUSE2API_PROFILE_ROOT=os.path.join(home, "headless"),
        MUSE2API_KEY="test-hub-key",
        MUSE2API_CONSERVATIVE_MODE="1",
        MUSE2API_PORT="18620",
    )
    for mod in ("config", "store", "engine", "cdp", "browser_profiles"):
        sys.modules.pop(mod, None)
    spec = importlib.util.spec_from_file_location("muse_hub_test_app", ROOT / "app.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class MuseHubTests(unittest.TestCase):
    def test_active_lock_and_metadata_redaction(self):
        with tempfile.TemporaryDirectory() as home:
            m = _load_isolated_app(home)
            a1 = m.store.add_account({"hatch_sess": "s1"}, "Alpha", remark="r1", color="#3b82f6")
            a2 = m.store.add_account({"hatch_sess": "s2"}, "Beta", remark="r2", color="#8b5cf6")
            m.store.update_account(a2["id"], proxy={"server": "socks5://127.0.0.1:7890", "username": "u", "password": "secret"})

            m.store.set_active_account(a2["id"])
            self.assertEqual(m.store.active_account_id(), a2["id"])

            picked = m.ACCOUNT_POOL.acquire(timeout=1.0)
            self.assertEqual(picked["id"], a2["id"])
            m.ACCOUNT_POOL.release(picked["id"])

            # Public accounts never leak cookies or proxy password
            listed = m.store.list_accounts()
            item2 = next(x for x in listed if x["id"] == a2["id"])
            self.assertTrue(item2["active"])
            self.assertEqual(item2["remark"], "r2")
            self.assertNotIn("cookies", item2)
            self.assertNotIn("password", item2["proxy"])
            self.assertTrue(item2["proxy"]["has_password"])

            # Deleting active account falls back to auto rotation
            m.store.delete_account(a2["id"])
            self.assertIsNone(m.store.active_account_id())
            self.assertEqual(m.ACCOUNT_POOL.acquire(timeout=1.0)["id"], a1["id"])
            m.ACCOUNT_POOL.release(a1["id"])

    def test_open_browser_injects_cookies_and_syncs_back(self):
        with tempfile.TemporaryDirectory() as home:
            m = _load_isolated_app(home)
            acc = m.store.add_account(
                {"hatch_sess": "sess_abc", "hatch_vml": "vml_1"},
                "WorkAcc",
                cookies_exp={"hatch_vml": int(time.time()) + 36000},
            )
            fake_proc = _FakeProc(pid=51515)
            fake_cdp = _FakeCDP(initial_cookies={})

            def fake_spawn(profile_dir, start_url, proxy=None, fingerprint=None, log_name="browser.log"):
                os.makedirs(profile_dir, exist_ok=True)
                return fake_proc, 19999, None, None

            with patch.object(m.profiles, "_spawn_visible_chrome", side_effect=fake_spawn), \
                 patch("browser_profiles._connect_page_cdp", return_value=fake_cdp), \
                 patch("browser_profiles._focus_pid", return_value=None):
                res = m.profiles.open_account_browser(acc["id"])
                self.assertTrue(res["ok"])
                self.assertTrue(res["injected_cookies"])
                self.assertEqual(fake_cdp.cookies.get("hatch_sess"), "sess_abc")
                self.assertIn(acc["id"], m.profiles.list_open_browsers())

                # Browser rotates a cookie; sync captures it back
                fake_cdp.cookies["hatch_vml"] = "vml_rotated"
                sync_res = m.profiles.sync_account_browser_cookies(acc["id"])
                self.assertTrue(sync_res["ok"])
                self.assertEqual(m.store.get_account(acc["id"])["cookies"]["hatch_vml"], "vml_rotated")

                close_res = m.profiles.close_account_browser(acc["id"])
                self.assertTrue(close_res["was_open"])
                self.assertEqual(m.profiles.list_open_browsers(), {})

    def test_quick_login_captures_and_verifies(self):
        with tempfile.TemporaryDirectory() as home:
            m = _load_isolated_app(home)
            fake_proc = _FakeProc(pid=61616)
            fake_cdp = _FakeCDP(initial_cookies={"hatch_sess": "new_sess_123", "hatch_vml": "new_vml_456"})

            def fake_spawn(profile_dir, start_url, proxy=None, fingerprint=None, log_name="quick-login.log"):
                os.makedirs(profile_dir, exist_ok=True)
                return fake_proc, 19998, None, None

            def fake_renew(cookies, expires=None, wake_vm=False, proxy=None):
                return {
                    "ok": True,
                    "status": "assigned",
                    "vm_id": "vm-1",
                    "vm_state": "RUNNING",
                    "session_meta": {"status": "assigned", "vm_state": "RUNNING", "plan": "Free plan"},
                    "cookies": cookies,
                    "cookies_exp": expires or {},
                }

            with patch.object(m.profiles, "_spawn_visible_chrome", side_effect=fake_spawn), \
                 patch("browser_profiles._connect_page_cdp", return_value=fake_cdp), \
                 patch("browser_profiles._focus_pid", return_value=None), \
                 patch("browser_profiles.MuseEngine.renew_session_http", side_effect=fake_renew):
                started = m.profiles.start_quick_login(label="QuickOne", remark="mac", color="#10b981", auto_close=True)
                lid = started["login_id"]
                deadline = time.monotonic() + 5
                st = None
                while time.monotonic() < deadline:
                    st = m.profiles.get_quick_login_status(lid)
                    if st and st["status"] in ("succeeded", "error", "cancelled"):
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(st)
                self.assertEqual(st["status"], "succeeded")
                accs = m.store.list_accounts()
                self.assertEqual(len(accs), 1)
                self.assertEqual(accs[0]["label"], "QuickOne")
                self.assertTrue(accs[0]["ok"])
                self.assertEqual(accs[0]["session_meta"]["plan"], "Free plan")

    def test_api_routes_and_conservative_keepalive(self):
        with tempfile.TemporaryDirectory() as home:
            m = _load_isolated_app(home)
            now = int(time.time())
            a = m.store.add_account({"hatch_sess": "hs_test"}, "Acc1")
            m.store.update_account(a["id"], ok=True, last_keepalive=now - 8 * 3600,
                                   expires_at=now + 40 * 3600)

            # Conservative mode skips account checked 8h ago when 40h left (>24h)
            res = asyncio.run(m.run_keepalive_all(force=False))
            self.assertEqual(res["refreshed_count"], 0)
            self.assertEqual(res["skipped_count"], 1)

            # Forced probe in conservative mode calls renew_session_http with wake_vm=False
            seen_wake = []

            def fake_renew(cookies, exp=None, wake_vm=True, proxy=None):
                seen_wake.append(wake_vm)
                return {
                    "ok": True, "status": "assigned", "vm_state": "RUNNING",
                    "session_meta": {"status": "assigned", "vm_state": "RUNNING"},
                    "cookies": cookies, "cookies_exp": exp or {},
                }

            with patch.object(m.engine, "renew_session_http", side_effect=fake_renew):
                probe = m._probe_account_sync(a["id"], check_quota=False)
                self.assertTrue(probe["ok"])
                self.assertEqual(seen_wake, [False])

            async def check_http():
                c = Client(m.app, {"Authorization": "Bearer test-hub-key"})
                r_home = await c.request("GET", "/")
                self.assertEqual(r_home.status_code, 200)
                self.assertIn("Muse Hub", r_home.text)

                r_js = await c.request("GET", "/static/js/core.js")
                self.assertEqual(r_js.status_code, 200)

                r_classic = await c.request("GET", "/classic")
                self.assertEqual(r_classic.status_code, 200)

                r_prev = await c.request("POST", "/admin/import/preview", {"content": "hatch_sess=abc; hatch_vml=def"})
                self.assertEqual(r_prev.status_code, 200)
                self.assertEqual(r_prev.json()["count"], 1)

                r_imp = await c.request("POST", "/admin/import", {"content": "hatch_sess=abc; hatch_vml=def", "label": "Imported"})
                self.assertEqual(r_imp.status_code, 200)
                self.assertEqual(r_imp.json()["count"], 1)

                # Deduplication skips duplicate hatch_sess
                r_dup = await c.request("POST", "/admin/import", {"content": "hatch_sess=abc; hatch_vml=def", "label": "Dup"})
                self.assertEqual(r_dup.status_code, 200)
                self.assertEqual(r_dup.json()["skipped_count"], 1)

                r_act = await c.request("POST", f"/admin/accounts/{a['id']}/activate", {})
                self.assertEqual(r_act.status_code, 200)
                self.assertEqual(r_act.json()["mode"], "locked")

            asyncio.run(check_http())


if __name__ == "__main__":
    unittest.main(verbosity=2)
