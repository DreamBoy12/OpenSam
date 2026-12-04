#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
swiftc -parse-as-library Sources/HarnessApp/DesktopProtocol.swift Sources/HarnessApp/HistorySync.swift Sources/HarnessApp/Models.swift Tests/ChatTurnChecks.swift -o "$CHECK_DIR/turn-checks"
"$CHECK_DIR/turn-checks"

if [[ "${1:-}" == "--layout" ]]; then
  sed '/^@main$/d' Sources/HarnessApp/HarnessApp.swift > "$CHECK_DIR/HarnessApp.swift"
  cat > "$CHECK_DIR/Bundle.swift" <<'SWIFT'
import Foundation
extension Bundle { static var module: Bundle { .main } }
SWIFT
  SOURCES=()
  for SOURCE in Sources/HarnessApp/*.swift; do
    if [[ "$SOURCE" != "Sources/HarnessApp/HarnessApp.swift" ]]; then SOURCES+=("$SOURCE"); fi
  done
  swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" "${SOURCES[@]}" \
    "$CHECK_DIR/HarnessApp.swift" "$CHECK_DIR/Bundle.swift" \
    Tests/HistoryLayoutChecks.swift -o "$CHECK_DIR/history-layout"
  python3 -c 'import subprocess, sys; subprocess.run([sys.argv[1]], timeout=20, check=True)' "$CHECK_DIR/history-layout"
fi
