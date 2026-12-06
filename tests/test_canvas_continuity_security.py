"""回归测试：画布存储、会话版本树、媒体抽帧安全边界、SSRF 防护与发布清单完整性。"""
import os
import tempfile
import unittest

import app
from canvas_store import CanvasStore
from media_continuity import _normalize_frame_position
from thread_store import ThreadStore


class CanvasContinuitySecurityTests(unittest.TestCase):
    def test_tracked_repo_paths_include_new_core_modules(self):
        for fname in ("canvas_store.py", "thread_store.py", "media_continuity.py"):
            self.assertIn(fname, app.TRACKED_REPO_PATHS, f"缺少发布模块 {fname}")

    def test_canvas_store_cid_validation_and_size_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            cs = CanvasStore(os.path.join(tmp, "canvases.json"))
            b = cs.create("主画布")
            saved = cs.save(b["id"], {"title": "改名画布", "nodes": [{"id": "n1"}, "bad-item"], "edges": [{"id": "e1"}]})
            self.assertEqual(saved["title"], "改名画布")
            self.assertEqual(len(saved["nodes"]), 1)
            with self.assertRaises(ValueError):
                cs.save("../escape", {"title": "x"})
            with self.assertRaises(ValueError):
                cs.save("a" * 50, {"title": "x"})
            with self.assertRaises(ValueError):
                cs.save(b["id"], {"nodes": [{"id": "big", "blob": "x" * (1100 * 1024)}]})

    def test_thread_store_monotonic_version_beyond_40(self):
        with tempfile.TemporaryDirectory() as tmp:
            ts = ThreadStore(os.path.join(tmp, "threads.json"))
            th = ts.ensure_thread(None, kind="media", title="连拍测试")
            tid = th["id"]
            last_ver = 0
            for i in range(45):
                entry = ts.append_media_version(
                    tid, task_id=f"t_{i}", kind="image",
                    filename=f"f_{i}.png", url=f"/v1/media/f_{i}.png", prompt=f"p{i}",
                )
                self.assertGreater(entry["version"], last_ver)
                last_ver = entry["version"]
            self.assertEqual(last_ver, 45)

    def test_extract_frame_position_validation(self):
        self.assertEqual(_normalize_frame_position("first"), ("first", "first"))
        self.assertEqual(_normalize_frame_position("last"), ("last", "last"))
        self.assertEqual(_normalize_frame_position("middle"), ("middle", "middle"))
        self.assertEqual(_normalize_frame_position("3.25"), ("3.25", "t3_25"))
        for bad in ("../etc/passwd", "1;rm -rf /", "-5", "nan", "inf", "999999"):
            with self.assertRaises(ValueError, msg=f"应拦截非法 position={bad!r}"):
                _normalize_frame_position(bad)

    def test_ssrf_guard_blocks_private_and_metadata_hosts(self):
        for bad in (
            "http://127.0.0.1:18620/admin/status",
            "http://localhost/test",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/secret",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ):
            with self.assertRaises(ValueError, msg=f"应阻断 SSRF 目标 {bad}"):
                app._assert_public_http_url(bad)

    def test_persist_env_rejects_newline_injection(self):
        with self.assertRaises(ValueError):
            app._persist_env("MUSE2API_TEST", "ok\nEVIL=1")
        with self.assertRaises(ValueError):
            app._persist_env("bad-key!", "value")


if __name__ == "__main__":
    unittest.main()
