#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT_DIR="$(pwd)"
APP_NAME="Muse Hub"
APP_DIR="${ROOT_DIR}/dist/${APP_NAME}.app"
CONTENTS="${APP_DIR}/Contents"
MACOS_DIR="${CONTENTS}/MacOS"
RES_DIR="${CONTENTS}/Resources"

rm -rf "${APP_DIR}"
mkdir -p "${MACOS_DIR}" "${RES_DIR}"

echo "正在生成高清 macOS 应用图标 (AppIcon.icns)..."
TMP_ICON_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_ICON_DIR}"' EXIT
ICON_GEN_BIN="${TMP_ICON_DIR}/generate_icon"
ICONSET_DIR="${TMP_ICON_DIR}/AppIcon.iconset"

/usr/bin/swiftc -O -framework AppKit -framework CoreGraphics \
  "${ROOT_DIR}/desktop/generate_icon.swift" -o "${ICON_GEN_BIN}"
"${ICON_GEN_BIN}" "${ICONSET_DIR}"
/usr/bin/iconutil -c icns "${ICONSET_DIR}" -o "${RES_DIR}/AppIcon.icns"
cp "${ICONSET_DIR}/icon_512x512@2x.png" "${ROOT_DIR}/desktop/AppIcon-1024.png"

echo "正在编译 ${APP_NAME}.app ..."
/usr/bin/swiftc \
  -O \
  -framework AppKit \
  -framework WebKit \
  -framework CoreImage \
  -framework Network \
  -framework CryptoKit \
  "${ROOT_DIR}/desktop/MuseWorkspaceController.swift" \
  "${ROOT_DIR}/desktop/MuseHubApp.swift" \
  -o "${MACOS_DIR}/MuseHub"

cp "${ROOT_DIR}/web/icon.svg" "${RES_DIR}/icon.svg"

APP_VER=$(python3 -c 'import json; print(json.load(open("version.json")).get("version","2.4.0"))' 2>/dev/null || echo "2.4.0")
APP_BUILD=$(echo "${APP_VER}" | awk -F. '{printf "%d%02d%02d", $1+0, $2+0, $3+0}')

cat > "${CONTENTS}/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleDevelopmentRegion</key>
  <string>zh_CN</string>
  <key>CFBundleExecutable</key>
  <string>MuseHub</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundleIdentifier</key>
  <string>local.musehub.desktop</string>
  <key>CFBundleInfoDictionaryVersion</key>
  <string>6.0</string>
  <key>CFBundleName</key>
  <string>Muse Hub</string>
  <key>CFBundleDisplayName</key>
  <string>Muse Hub</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleShortVersionString</key>
  <string>${APP_VER}</string>
  <key>CFBundleVersion</key>
  <string>${APP_BUILD}</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>MuseHubRoot</key>
  <string>${ROOT_DIR}</string>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsArbitraryLoads</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

if command -v codesign >/dev/null 2>&1; then
  codesign --force --deep --sign - "${APP_DIR}" >/dev/null 2>&1 || true
fi

# 同步安装到 /Applications/Muse Hub.app，便于 Spotlight 搜索与程序坞常驻
INSTALL_DIR="/Applications/${APP_NAME}.app"
echo "正在安装到 ${INSTALL_DIR} ..."
rm -rf "${INSTALL_DIR}"
ditto "${APP_DIR}" "${INSTALL_DIR}"
touch "${INSTALL_DIR}"

LSREG="/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
if [ -x "${LSREG}" ]; then
  "${LSREG}" -f "${INSTALL_DIR}" >/dev/null 2>&1 || true
fi

echo "完成: ${APP_DIR} & ${INSTALL_DIR}"
