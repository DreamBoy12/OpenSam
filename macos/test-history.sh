#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
swiftc -parse-as-library Sources/HarnessApp/DesktopProtocol.swift Sources/HarnessApp/HistorySync.swift Sources/HarnessApp/Models.swift Tests/HistoryChecks.swift -o "$TEST_DIR/history-checks"
"$TEST_DIR/history-checks"
swiftc -parse-as-library -D BOUNDED_HISTORY Sources/HarnessApp/DesktopProtocol.swift Sources/HarnessApp/HistorySync.swift Sources/HarnessApp/Models.swift Tests/HistoryScaleChecks.swift -o "$TEST_DIR/history-scale"
"$TEST_DIR/history-scale"
