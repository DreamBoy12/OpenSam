#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
bash Tests/compile-app-check.sh Tests/AsyncReceptionChecks.swift "$CHECK_DIR/async-checks"
"$CHECK_DIR/async-checks"
if [[ "${1:-}" == "--visual" ]]; then
  bash Tests/compile-app-check.sh Tests/AgentWorkVisualChecks.swift "$CHECK_DIR/state-previews"
  "$CHECK_DIR/state-previews" "${2:-/tmp/sam-p6-state-previews}"
fi
