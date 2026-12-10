#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
CHECK_DIR=$(mktemp -d)
trap 'rm -rf "$CHECK_DIR"' EXIT
swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" \
  Sources/HarnessApp/{DesktopProtocol,HistorySync,Models,Theme,AssistantProfile,WorkspaceGlass}.swift Tests/AsyncReceptionChecks.swift -o "$CHECK_DIR/async-checks"
"$CHECK_DIR/async-checks"
if [[ "${1:-}" == "--visual" ]]; then
  cat > "$CHECK_DIR/Bundle.swift" <<'SWIFT'
import Foundation
extension Bundle { static var module: Bundle { .main } }
SWIFT
  swiftc -parse-as-library -target "$(uname -m)-apple-macosx13.0" "$CHECK_DIR/Bundle.swift" \
    Sources/HarnessApp/DesktopProtocol.swift Sources/HarnessApp/HistorySync.swift Sources/HarnessApp/Models.swift Sources/HarnessApp/{Theme,AssistantProfile,WorkspaceGlass,WorkspacePanels,Emotion}.swift \
    Sources/HarnessApp/AgentIdentity.swift Sources/HarnessApp/AvatarGaze.swift Sources/HarnessApp/EmotionBall.swift Sources/HarnessApp/RecoveryView.swift Sources/HarnessApp/AgentWorkView.swift \
    Tests/AgentWorkVisualChecks.swift -o "$CHECK_DIR/state-previews"
  "$CHECK_DIR/state-previews" "${2:-/tmp/sam-p6-state-previews}"
fi
