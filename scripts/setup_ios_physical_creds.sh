#!/usr/bin/env bash
# One-time MacBook setup helper for Direct PC-Free Physical iPhone Qualification.
# Enables Wi-Fi Lockdown, creates dedicated portable `<UDID>.plist` + `remote_<UDID>.plist`
# pairing records via `pymobiledevice3`, uploads `UITA_IOS_PAIRING_BUNDLE` directly into
# GitHub Actions Environment Secrets (`physical-devices`), and securely wipes local copies.
set -euo pipefail

REPO="${1:-ui-test-actions/ui-test-actions}"
GH_ENV="${2:-physical-devices}"
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

for bin in python3 gh; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "ERROR: Required tool '$bin' is missing." >&2
    exit 1
  fi
done

if ! command -v pymobiledevice3 >/dev/null 2>&1; then
  echo "ERROR: 'pymobiledevice3' is not installed. Run: python3 -m pip install --upgrade pymobiledevice3" >&2
  exit 1
fi

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/uita-ci-ios-setup.XXXXXX")"
chmod 700 "$WORK_DIR"
cleanup() {
  for f in "$WORK_DIR"/*.plist; do
    if [[ -f "$f" ]]; then
      dd if=/dev/zero of="$f" bs=1 count="$(wc -c < "$f")" conv=notrunc 2>/dev/null || true
    fi
  done
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

echo "==> 1. Detecting USB-connected physical iPhone..."
UDID=$(pymobiledevice3 usbmux list --no-color | python3 -c "
import json, sys
items = json.load(sys.stdin)
usb = [d for d in items if d.get('ConnectionType') == 'USB'] or items
if not usb:
    sys.exit(1)
print(usb[0]['Identifier'])
")
echo "Detected iPhone UDID: $UDID"

echo "==> 2. Pairing Lockdown over USB (unlock iPhone and tap 'Trust This Computer' if prompted)..."
pymobiledevice3 lockdown pair --udid "$UDID"

echo "==> 3. Enabling Wi-Fi Lockdown connections (EnableWifiConnections=true)..."
pymobiledevice3 lockdown wifi-connections --udid "$UDID" true

LOCKDOWN_PLIST="$WORK_DIR/$UDID.plist"
echo "==> 4. Exporting portable Lockdown pairing record..."
pymobiledevice3 lockdown save-pair-record --udid "$UDID" "$LOCKDOWN_PLIST"
chmod 600 "$LOCKDOWN_PLIST"

echo "==> 5. Creating portable iOS 17+ RemotePairing record (if supported on this iOS version)..."
REMOTE_PLIST=""
if pymobiledevice3 lockdown remotepairing --udid "$UDID" --pair; then
  # Locate the remote pairing record generated under ~/.pymobiledevice3
  CANDIDATE=$(python3 - "$UDID" <<'PY'
from pathlib import Path
import sys
udid = sys.argv[1]
home = Path.home() / ".pymobiledevice3"
matches = sorted(home.glob(f"*{udid}*.plist")) + sorted(home.glob("remote_*.plist"))
for m in matches:
    if m.is_file():
        print(m)
        break
PY
)
  if [[ -n "$CANDIDATE" && -f "$CANDIDATE" ]]; then
    cp "$CANDIDATE" "$WORK_DIR/remote_$UDID.plist"
    chmod 600 "$WORK_DIR/remote_$UDID.plist"
    REMOTE_PLIST="$WORK_DIR/remote_$UDID.plist"
    echo "Captured RemotePairing record: $(basename "$REMOTE_PLIST")"
  fi
else
  echo "WARNING: RemotePairing CLI pairing did not complete; proceeding with Lockdown record only (Stage A + Test 3B still runnable)." >&2
fi

echo "==> 6. Uploading UITA_IOS_PAIRING_BUNDLE directly to GitHub Environment '$GH_ENV' on $REPO..."
gh api --method PUT "repos/$REPO/environments/$GH_ENV" >/dev/null
python3 - "$ROOT_DIR" "$UDID" "$LOCKDOWN_PLIST" "$REMOTE_PLIST" <<'PY' \
  | gh secret set UITA_IOS_PAIRING_BUNDLE --repo "$REPO" --env "$GH_ENV"
import sys
sys.path.insert(0, sys.argv[1])
import ios_remote
udid, ld, rp = sys.argv[2], sys.argv[3], sys.argv[4] or None
print(ios_remote.IosPairingRecordStore.export_bundle(
    udid=udid,
    lockdown_plist_path=ld,
    remote_pairing_plist_path=rp,
))
PY

echo ""
echo "DONE! Portable iOS pairing bundle uploaded securely to '$GH_ENV' (never printed)."
echo "iPhone UDID (register this in Apple Developer Portal if not already registered): $UDID"
echo "Local temporary pairing copies will now be securely zero-wiped."
echo "You may now UNPLUG your iPhone and POWER OFF your MacBook completely."
