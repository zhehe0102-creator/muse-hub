"""Unit tests for pending (cookie-less) account storage, credentials, and pool isolation."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

home = tempfile.TemporaryDirectory()
os.environ.update(MUSE2API_HOME=home.name, MUSE2API_PROFILE_ROOT=home.name, MUSE2API_KEY="test-only")

import app  # noqa: E402


def test_pending_accounts_lifecycle():
    raw = (
        "otp.user@example.com----https://mail.example.test/otp/111\n"
        "totp.user@example.com----密码：Secret#123----2FA密钥：JBSWY3DPEHPK3PXP----2FA取码网址：https://2fa.live"
    )
    prev = app.preview_account_cards(app.CardPreviewRequest(content=raw))
    assert prev["count"] == 2
    assert prev["entries"][0]["verify_url"] == "https://mail.example.test/otp/111"
    assert prev["entries"][1]["totp_valid"] is True
    assert len(prev["entries"][1]["totp_code"]) == 6

    imp = app.import_account_cards(app.CardImportRequest(content=raw))
    assert imp["count"] == 2
    assert imp["skipped_count"] == 0

    # Duplicate email import is skipped by default
    imp_dup = app.import_account_cards(app.CardImportRequest(content=raw))
    assert imp_dup["count"] == 0
    assert imp_dup["skipped_count"] == 2

    # Pending accounts have no cookies, no fake 2-day expiry, and are skipped by pick_account
    listed = app.store.list_accounts()
    assert len(listed) == 2
    assert all(a["pending"] is True for a in listed)
    assert all(a["expires_at"] is None for a in listed)
    assert all("password" not in a and "totp_secret" not in a for a in listed)
    assert app.store.pick_account() is None
    assert app.store.stats()["pending"] == 2

    totp_id = next(a["id"] for a in listed if a["email"] == "totp.user@example.com")
    cred = app.get_account_credentials(totp_id)
    assert cred["password"] == "Secret#123"
    assert cred["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert len(cred["totp"]["code"]) == 6

    totp_only = app.get_account_totp(totp_id)
    assert len(totp_only["code"]) == 6

    # Adding cookies transitions account out of pending without losing email/2FA metadata
    app.update_cookies(totp_id, {"cookies": {"hatch_sess": "sess-xyz"}})
    after = app.store.get_account(totp_id)
    assert after["email"] == "totp.user@example.com"
    assert after["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert app.store.pick_account()["id"] == totp_id
    assert app.store.stats()["pending"] == 1


if __name__ == "__main__":
    try:
        test_pending_accounts_lifecycle()
        print("PASS: pending accounts lifecycle")
    finally:
        home.cleanup()
