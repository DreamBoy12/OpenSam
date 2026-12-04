#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
swiftc -parse-as-library Sources/HarnessApp/{DesktopProtocol,HistorySync,Models,Theme,WorkspaceGlass,WorkspacePanels,MessageFileCard}.swift Tests/FileCardChecks.swift -o "$dir/check"
"$dir/check" "$dir/sample.txt"
