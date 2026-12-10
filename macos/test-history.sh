#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
TEST_DIR=$(mktemp -d)
trap 'rm -rf "$TEST_DIR"' EXIT
bash Tests/compile-app-check.sh Tests/HistoryChecks.swift "$TEST_DIR/history-checks"
"$TEST_DIR/history-checks"
bash Tests/compile-app-check.sh Tests/HistoryScaleChecks.swift "$TEST_DIR/history-scale" -D BOUNDED_HISTORY
"$TEST_DIR/history-scale"
