#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
TARGET="$(uname -m)-apple-macosx13.0"
swiftc -parse-as-library -target "$TARGET" \
  Sources/HarnessApp/DesktopProtocol.swift Sources/HarnessApp/HistorySync.swift Sources/HarnessApp/Models.swift Sources/HarnessApp/Theme.swift \
  Sources/HarnessApp/{AssistantProfile,WorkspaceGlass,WorkspacePanels,ImageAttachments}.swift Tests/ImageAttachmentChecks.swift \
  -o "$CHECK_DIR/image-checks"
"$CHECK_DIR/image-checks"

if [[ "${1:-}" == "--visual" ]]; then
  # Reuse the actual ChatView without launching the application entry point.
  sed '/^@main$/d' Sources/HarnessApp/HarnessApp.swift > "$CHECK_DIR/HarnessApp.swift"
  cat > "$CHECK_DIR/Bundle.swift" <<'SWIFT'
import Foundation
extension Bundle { static var module: Bundle { .main } }
SWIFT
  SOURCES=()
  for SOURCE in Sources/HarnessApp/*.swift; do
    if [[ "$SOURCE" != "Sources/HarnessApp/HarnessApp.swift" ]]; then SOURCES+=("$SOURCE"); fi
  done
  swiftc -parse-as-library -target "$TARGET" "${SOURCES[@]}" \
    "$CHECK_DIR/HarnessApp.swift" "$CHECK_DIR/Bundle.swift" \
    Tests/ImageAttachmentVisualChecks.swift -o "$CHECK_DIR/image-preview"
  "$CHECK_DIR/image-preview" "${2:-/tmp/sam-image-previews}"
fi
