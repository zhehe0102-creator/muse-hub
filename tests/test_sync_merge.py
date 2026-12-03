"""Unit tests for cross-region / multi-device two-way account sync merge."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config
from store import Store


def test_two_way_sync_merge():
    with tempfile.TemporaryDirectory() as d1, tempfile.TemporaryDirectory() as d2:
        s1 = Store(Config(base_dir=d1))
        s2 = Store(Config(base_dir=d2))

        # Node 1 adds a pending account; Node 2 adds another pending account
        a1 = s1.add_account(cookies={}, email="one@example.com", verify_url="https://mail.test/1")
        a2 = s2.add_account(cookies={}, email="two@example.com", password="P2", totp_secret="JBSWY3DPEHPK3PXP")

        # Node 1 -> Node 2 merge, then Node 2 -> Node 1 merge
        snap1 = s1.export_sync_snapshot()
        res2 = s2.merge_sync_snapshot(snap1["accounts"], snap1["deleted"])
        assert res2["added"] == 1 and res2["total"] == 2

        snap2 = s2.export_sync_snapshot()
        res1 = s1.merge_sync_snapshot(snap2["accounts"], snap2["deleted"])
        assert res1["added"] == 1 and res1["total"] == 2

        # Node 1 logs in and gets cookies for two@example.com; Node 2 updates remark on one@example.com
        now = int(time.time()) + 5
        s1.update_account(a2["id"], cookies={"hatch_sess": "fresh-sess"}, synced_at=now)
        s2.update_account(a1["id"], remark="updated-from-node2")
        s2.accounts[0]["updated_at"] = now + 1

        # Re-sync both ways
        snap1b = s1.export_sync_snapshot()
        s2.merge_sync_snapshot(snap1b["accounts"], snap1b["deleted"])
        snap2b = s2.export_sync_snapshot()
        s1.merge_sync_snapshot(snap2b["accounts"], snap2b["deleted"])

        assert s2.get_account_by_email("two@example.com")["cookies"]["hatch_sess"] == "fresh-sess"
        assert s1.get_account_by_email("one@example.com")["remark"] == "updated-from-node2"

        # Deleting on Node 1 propagates via tombstone without resurrecting
        s1.delete_account(a1["id"])
        snap1c = s1.export_sync_snapshot()
        res2c = s2.merge_sync_snapshot(snap1c["accounts"], snap1c["deleted"])
        assert res2c["deleted"] == 1 and res2c["total"] == 1


if __name__ == "__main__":
    test_two_way_sync_merge()
    print("PASS: two-way sync merge")
