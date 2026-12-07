#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"

rm -rf public
mkdir -p public/static
cp ../web/index.html public/index.html
cp ../web/workspace.html public/workspace.html
cp ../web/manifest.json public/manifest.json
cp ../web/sw.js public/sw.js
cp ../web/icon.svg public/static/icon.svg
cp -R ../web/css public/static/css
cp -R ../web/js public/static/js
echo "已同步 web/ 前端资源至 cloud/public/"
