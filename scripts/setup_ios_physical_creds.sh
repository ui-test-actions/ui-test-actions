#!/usr/bin/env bash
# Thin wrapper delegating to `scripts/setup_ios_physical_creds.py` (pymobiledevice3 11.69+ API).
set -euo pipefail
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
exec python3 "$ROOT_DIR/scripts/setup_ios_physical_creds.py" "$@"
