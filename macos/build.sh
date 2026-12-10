#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
APP_NAME="${HARNESS_APP_NAME:-SAM}"
BUNDLE_ID="${HARNESS_BUNDLE_ID:-local.coding-harness.desktop}"
EXECUTABLE="${HARNESS_EXECUTABLE:-HarnessApp}"
ICON_NAME="${HARNESS_ICON_NAME:-Harness}"
ICON_SOURCE="${HARNESS_ICON_SOURCE:-$PWD/Assets/HarnessIcon.png}"
APP="${HARNESS_APP_OUTPUT:-$PWD/dist/$APP_NAME.app}"
ROOT="$(cd .. && pwd)"
WORKSPACE="${HARNESS_APP_WORKSPACE:-$ROOT}"
DEFAULT_PYTHON="$ROOT/.venv/bin/python"
PYTHON="${HARNESS_APP_PYTHON:-$DEFAULT_PYTHON}"
if [[ "$APP" != /* ]]; then
    echo "HARNESS_APP_OUTPUT 必须是绝对路径。" >&2
    exit 1
fi
if [[ "$WORKSPACE" != /* || ! -f "$WORKSPACE/im_bridge/desktop_server.py" ]]; then
    echo "HARNESS_APP_WORKSPACE 必须指向含有 im_bridge 的本机工作区绝对路径。" >&2
    exit 1
fi
if [[ "$PYTHON" != /* || ! -x "$PYTHON" ]]; then
    echo "HARNESS_APP_PYTHON 必须指向可执行的绝对路径；可使用独立运行环境的 launcher。" >&2
    exit 1
fi
if [[ ! -f "$ICON_SOURCE" ]]; then
    echo "HARNESS_ICON_SOURCE 指向的图标源文件不存在：$ICON_SOURCE" >&2
    exit 1
fi
APP_VERSION="${HARNESS_APP_VERSION:-0.1.0}"
APP_BUILD="${HARNESS_APP_BUILD:-1}"
while IFS= read -r running_command; do
    if [[ "$running_command" == "$APP/Contents/MacOS/$EXECUTABLE" ]]; then
        echo "目标 App 正在运行；请先正常退出，或用 HARNESS_APP_OUTPUT 构建到其他目录。" >&2
        exit 1
    fi
done < <(ps -ww -axo comm=)
swift build -c release
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cp ".build/release/$EXECUTABLE" "$APP/Contents/MacOS/$EXECUTABLE"
cp -R .build/release/HarnessApp_HarnessApp.bundle "$APP/Contents/Resources/"
bash build-icon.sh "$APP/Contents/Resources/$ICON_NAME.icns" "$ICON_SOURCE"
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleExecutable</key><string>$EXECUTABLE</string>
<key>CFBundleIdentifier</key><string>$BUNDLE_ID</string>
<key>CFBundleName</key><string>$APP_NAME</string>
<key>CFBundleDisplayName</key><string>$APP_NAME</string>
<key>CFBundleIconFile</key><string>$ICON_NAME</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSDesktopFolderUsageDescription</key><string>读取你选择的 Bridge 项目、运行环境和本地配置，用于启动服务与查看聊天记录。</string>
<key>NSDocumentsFolderUsageDescription</key><string>读取你选择的 Bridge 项目、运行环境和本地配置。</string>
</dict></plist>
PLIST
HARNESS_PLIST="$APP/Contents/Info.plist" HARNESS_WORKSPACE="$WORKSPACE" HARNESS_PYTHON="$PYTHON" HARNESS_VERSION="$APP_VERSION" HARNESS_BUILD="$APP_BUILD" /usr/bin/python3 - <<'PY'
import os, plistlib
path = os.environ["HARNESS_PLIST"]
with open(path, "rb") as stream:
    info = plistlib.load(stream)
info.update(HarnessWorkspace=os.environ["HARNESS_WORKSPACE"], HarnessPython=os.environ["HARNESS_PYTHON"],
            CFBundleShortVersionString=os.environ["HARNESS_VERSION"], CFBundleVersion=os.environ["HARNESS_BUILD"])
if config := os.environ.get("HARNESS_APP_CONFIG"):
    info["HarnessConfig"] = config
with open(path, "wb") as stream:
    plistlib.dump(info, stream)
PY
helper="$APP/Contents/Helpers/OpenSam TRAE Bridge.app"
mkdir -p "$helper/Contents/MacOS"
/usr/bin/python3 - "$helper/Contents/Info.plist" <<'PY'
from pathlib import Path
import plistlib,sys
Path(sys.argv[1]).write_bytes(plistlib.dumps(dict(CFBundleIdentifier="local.opensam.trae-bridge",CFBundleName="OpenSam TRAE Bridge",CFBundleExecutable="OpenSamTRAEBridge",CFBundlePackageType="APPL",CFBundleVersion="1",LSUIElement=True)))
PY
swiftc -O "$ROOT/macos/TraeBridge/main.swift" "$ROOT/macos/TraeBridge/ProjectApproval.swift" -o "$helper/Contents/MacOS/OpenSamTRAEBridge"
codesign --force --sign "-" "$helper"

codesign --force --sign - "$APP"
echo "$APP"
