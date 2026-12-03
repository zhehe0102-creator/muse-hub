"""Unit tests for card_parser: multi-format Muse card extraction, noise stripping, and TOTP."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from card_parser import generate_totp, normalize_totp_secret, parse_account_cards


def test_rfc6238_totp_vector():
    # RFC 6238 test secret "12345678901234567890" in Base32 is GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert normalize_totp_secret("gezd gnbv-gy3t qojq gezd gnbv gy3t qojq") == secret
    res = generate_totp(secret, for_time=59, period=30, digits=8)
    assert res["code"] == "94287082"
    res6 = generate_totp(secret, for_time=59, period=30, digits=6)
    assert res6["code"] == "287082"
    assert 1 <= res6["remaining"] <= 30


def test_parse_mixed_cards_and_strip_tutorial_noise():
    sample = "\n".join([
        "alpha.otp@example.com----https://inbox.example.test/view/abc123",
        (
            "beta.2fa@example.com----密码：DemoPass#99!----2FA密钥：JBSWY3DPEHPK3PXP"
            "----2FA取码网址：https://2fa.live----【登录必看保姆级教程：第一步切到日本（JP）节点，"
            "打开 https://muse.ai 点登录，再点 Enter password instead 改为使用密码登录，"
            "若出现自拍人脸验证按提示提交，切勿 Add card 绑卡。】"
        ),
        "邮箱：gamma.multi@example.com\n接码链接：https://mail.example.test/code/xyz789",
        "alpha.otp@example.com----https://inbox.example.test/view/duplicate",
    ])
    parsed = parse_account_cards(sample)
    assert len(parsed["entries"]) == 3
    assert parsed["skipped"] and parsed["skipped"][0]["email"] == "alpha.otp@example.com"
    assert parsed["noise_stripped_chars"] > 40

    a, b, c = parsed["entries"]
    assert a["email"] == "alpha.otp@example.com"
    assert a["login_type"] == "email_otp"
    assert a["verify_url"] == "https://inbox.example.test/view/abc123"
    assert a["password"] == ""

    assert b["email"] == "beta.2fa@example.com"
    assert b["login_type"] == "password_2fa"
    assert b["password"] == "DemoPass#99!"
    assert b["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert b["totp_valid"] is True
    assert b["totp_url"] == "https://2fa.live"
    assert b["verify_url"] == ""  # muse.ai inside tutorial must NOT be misclassified as verify_url
    assert b["region_hint"] == "JP"
    assert "使用密码登录" in b["login_notes"]

    assert c["email"] == "gamma.multi@example.com"
    assert c["login_type"] == "email_otp"
    assert c["verify_url"] == "https://mail.example.test/code/xyz789"


def test_parse_concatenated_nested_tutorial_and_query_url():
    concatenated = (
        "账号：u1@example.com----密码：Pass1!----2FA密钥：JBSWY3DPEHPK3PXP----2FA取码网址：https://2fa.live----"
        "【登录必看保姆级教程：【第一步：日本（JP）节点】打开 https://muse.ai，【第三步】Enter password instead】"
        "账号：u2@example.com----密码：Pass2!----2FA密钥：GEZDGNBVGY3TQOJQ----2FA取码网址：https://2fa.live----"
        "【登录必看保姆级教程：【第一步：日本（JP）节点】遇人脸自拍提交】"
        "u3@example.com----http://mail.example.test/api/controller.php?fun=imap_read&username=u3@example.com&password=Aa123456"
    )
    parsed = parse_account_cards(concatenated)
    assert len(parsed["entries"]) == 3
    u1, u2, u3 = parsed["entries"]
    assert u1["email"] == "u1@example.com" and u1["region_hint"] == "JP"
    assert u2["email"] == "u2@example.com" and u2["password"] == "Pass2!"
    assert u3["email"] == "u3@example.com"
    assert u3["login_type"] == "email_otp"
    assert u3["password"] == ""
    assert u3["region_hint"] == ""
    assert u3["verify_url"] == "http://mail.example.test/api/controller.php?fun=imap_read&username=u3@example.com&password=Aa123456"


if __name__ == "__main__":
    test_rfc6238_totp_vector()
    test_parse_mixed_cards_and_strip_tutorial_noise()
    test_parse_concatenated_nested_tutorial_and_query_url()
    print("PASS: card_parser tests")
