#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
PYTHON="${1:-python3}"
"$PYTHON" -c 'import sys; assert sys.version_info >= (3, 10), "需要 Python 3.10 或更高版本"'
if [ ! -x .venv/bin/python ]; then "$PYTHON" -m venv .venv; fi
.venv/bin/python -m pip install -r im_bridge/requirements.txt
macos/build.sh
