#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
sed '/^@main$/d' Sources/HarnessApp/HarnessApp.swift > "$CHECK_DIR/HarnessApp.swift"
cat > "$CHECK_DIR/Bundle.swift" <<SWIFT
import Foundation
extension Bundle {
    static var module: Bundle {
        Bundle(path: "$PWD/.build/release/HarnessApp_HarnessApp.bundle") ?? .main
    }
}
SWIFT
SOURCES=()
for SOURCE in Sources/HarnessApp/*.swift; do
  if [[ "$SOURCE" != "Sources/HarnessApp/HarnessApp.swift" ]]; then SOURCES+=("$SOURCE"); fi
done
swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" "${SOURCES[@]}" \
  "$CHECK_DIR/HarnessApp.swift" "$CHECK_DIR/Bundle.swift" \
  Tests/UIPolishChecks.swift -o "$CHECK_DIR/ui-polish-checks"
"$CHECK_DIR/ui-polish-checks" "$@"
