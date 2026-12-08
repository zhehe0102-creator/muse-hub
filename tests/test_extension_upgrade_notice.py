from pathlib import Path
import json


def test_extension_upgrade_assets_integrity():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "extension/manifest.json").read_text(encoding="utf-8"))
    assert manifest.get("version") == "1.0.3"
    html = (root / "admin.html").read_text(encoding="utf-8")
    assert 'id="extensionUpgradeNotice"' in html and '"extension-upgrade-notice":' in html
    assert 'href="/admin/extension"' in html
    assert "releases/download/" not in html.split('id="extensionUpgradeNotice"', 1)[1].split("</div>", 1)[0]
    assert 'id="extensionVersion"' in (root / "extension/popup.html").read_text(encoding="utf-8")
    assert "@version      1.1.2" in (root / "tools/muse2api_cookie_importer.user.js").read_text(encoding="utf-8")
