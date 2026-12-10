#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
bash Tests/compile-app-check.sh Tests/UIPolishChecks.swift "$CHECK_DIR/ui-polish-checks"
"$CHECK_DIR/ui-polish-checks" "$@"
