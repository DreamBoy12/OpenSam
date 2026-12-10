#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
swiftc -parse-as-library Sources/HarnessApp/{Theme,AssistantProfile,WorkspaceGlass}.swift Tests/ThemeChecks.swift -o "$TEST_DIR/theme-checks"
"$TEST_DIR/theme-checks"
