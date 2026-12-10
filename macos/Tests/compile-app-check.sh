#!/bin/bash
# Compile a native fixture against the same desktop sources as the App.
set -euo pipefail
cd "$(dirname "$0")/.."
fixture=$1
binary=$2
shift 2
build_dir=$(mktemp -d)
trap 'rm -rf "$build_dir"' EXIT
sed '/^@main$/d' Sources/HarnessApp/HarnessApp.swift > "$build_dir/HarnessApp.swift"
cat > "$build_dir/Bundle.swift" <<SWIFT
import Foundation
extension Bundle {
    static var module: Bundle {
        Bundle(path: "$PWD/.build/release/HarnessApp_HarnessApp.bundle") ?? .main
    }
}
SWIFT
sources=()
for source in Sources/HarnessApp/*.swift; do
    if [[ "$source" != Sources/HarnessApp/HarnessApp.swift ]]; then sources+=("$source"); fi
done
swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" "$@" "${sources[@]}" \
    "$build_dir/HarnessApp.swift" "$build_dir/Bundle.swift" "$fixture" -o "$binary"
