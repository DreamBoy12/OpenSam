#!/bin/bash
# Package the versioned source artwork into all standard macOS icon sizes.
set -euo pipefail
cd "$(dirname "$0")"
OUTPUT="${1:?请传入 ICNS 的绝对输出路径}"
SOURCE="${2:-${HARNESS_ICON_SOURCE:-$PWD/Assets/HarnessIcon.png}}"
if [[ "$OUTPUT" != /* ]]; then
    echo "图标输出必须是绝对路径。" >&2
    exit 1
fi
if [[ "$SOURCE" != /* ]]; then
    echo "图标源文件必须是绝对路径：$SOURCE" >&2
    exit 1
fi
if [[ ! -f "$SOURCE" ]]; then
    echo "图标源文件不存在：$SOURCE" >&2
    exit 1
fi
mkdir -p .build "$(dirname "$OUTPUT")"
ICON_TEMP="$(mktemp -d "$PWD/.build/harness-icon.XXXXXX")"
trap 'rm -rf "$ICON_TEMP"' EXIT
ICONSET="$ICON_TEMP/Harness.iconset"
mkdir -p "$ICONSET"
for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$SOURCE" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
    retina=$((size * 2))
    sips -z "$retina" "$retina" "$SOURCE" --out "$ICONSET/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$OUTPUT"
echo "$OUTPUT"
