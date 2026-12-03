#!/usr/bin/env bash
# One-time MacBook setup helper for Direct PC-Free Physical Android Qualification.
# Generates a dedicated CI-only ADB RSA keypair, authorizes your physical Android phone
# ONCE using isolated ANDROID_USER_HOME, uploads UITA_ANDROID_ADB_BUNDLE directly to
# GitHub Actions Environment Secrets without printing key material, and wipes local temp keys.
set -euo pipefail

REPO="${1:-ui-test-actions/ui-test-actions}"
GH_ENV="${2:-physical-devices}"
ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

for bin in adb python3 gh; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "ERROR: Required tool '$bin' is missing. Install it first (e.g. brew install android-platform-tools gh)." >&2
    exit 1
  fi
done

WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/uita-ci-android-setup.XXXXXX")"
chmod 700 "$WORK_DIR"
cleanup() {
  # Best-effort zero-overwrite of private key before removing temp dir
  if [[ -f "$WORK_DIR/adbkey" ]]; then
    dd if=/dev/zero of="$WORK_DIR/adbkey" bs=1 count="$(wc -c < "$WORK_DIR/adbkey")" conv=notrunc 2>/dev/null || true
  fi
  rm -rf "$WORK_DIR"
}
trap cleanup EXIT

echo "==> 1. Generating dedicated CI-only ADB RSA keypair (leaving ~/.android/adbkey untouched)..."
ANDROID_USER_HOME="$WORK_DIR" ADB_VENDOR_KEYS="$WORK_DIR/adbkey" \
  python3 "$ROOT_DIR/remote_device.py" setup-android --out-dir "$WORK_DIR" >/dev/null

echo "==> 2. Restarting local ADB daemon isolated to the new CI keypair..."
adb kill-server >/dev/null 2>&1 || true
export ANDROID_USER_HOME="$WORK_DIR"
export ADB_VENDOR_KEYS="$WORK_DIR/adbkey"
adb start-server

echo ""
echo "Choose how your Android phone is connected for this ONE-TIME authorization:"
echo "  [1] USB cable connected right now (simplest — also enables tcpip or Wireless Debugging)"
echo "  [2] Android 11+ Wireless Debugging (pair with IP:PORT + 6-digit code)"
read -r -p "Selection [1/2]: " CHOICE

if [[ "$CHOICE" == "2" ]]; then
  read -r -p "Enter Wireless Debugging PAIRING address (IP:PORT from 'Pair device with pairing code'): " PAIR_ADDR
  read -r -p "Enter 6-digit pairing code: " PAIR_CODE
  adb pair "$PAIR_ADDR" "$PAIR_CODE"
  read -r -p "Enter Wireless Debugging CONNECT address (IP:PORT from main Wireless debugging screen): " CONN_ADDR
  adb connect "$CONN_ADDR"
  SERIAL="$CONN_ADDR"
else
  echo "Unlock your Android phone. When the 'Allow USB debugging?' dialog appears,"
  echo "CHECK 'Always allow from this computer' and tap Allow."
  for _ in $(seq 1 30); do
    STATE=$(adb devices | awk 'NR>1 && $1 != "" {print $1 " " $2; exit}')
    echo "   Current ADB status: ${STATE:-<waiting for device>}"
    if [[ "$STATE" == *" device" ]]; then
      SERIAL="${STATE%% *}"
      break
    fi
    sleep 2
  done
  if [[ -z "${SERIAL:-}" ]]; then
    echo "ERROR: Phone did not reach 'device' state. Check cable & USB debugging." >&2
    exit 1
  fi
  echo "Authorized USB serial: $SERIAL"
  read -r -p "Also run 'adb tcpip 5555' (optional; skip if using Android 11+ Wireless Debugging)? [y/N]: " DO_TCPIP
  if [[ "$DO_TCPIP" =~ ^[Yy]$ ]]; then
    adb -s "$SERIAL" tcpip 5555
    echo "Enabled adb tcpip 5555 (persists until phone reboot)."
  fi
fi

echo "==> 3. Verifying CI keypair authorization against physical hardware..."
QEMU=$(adb -s "$SERIAL" shell getprop ro.kernel.qemu | tr -d '\r')
MODEL=$(adb -s "$SERIAL" shell getprop ro.product.model | tr -d '\r')
ANDROID_VER=$(adb -s "$SERIAL" shell getprop ro.build.version.release | tr -d '\r')
if [[ "$QEMU" == "1" ]]; then
  echo "ERROR: Connected target ($SERIAL) is an emulator, not a physical phone!" >&2
  exit 1
fi
echo "Verified physical phone: $MODEL (Android $ANDROID_VER, serial=$SERIAL)"

echo "==> 4. Checking GitHub Environment '$GH_ENV' on $REPO (read-only; never mutates environments)..."
if ! gh api "repos/$REPO/environments/$GH_ENV" >/dev/null 2>&1; then
  echo "ERROR: GitHub Environment '$GH_ENV' does not exist in '$REPO'. Create and secure it first." >&2
  exit 1
fi
read -r -p "Type 'UPLOAD' to confirm uploading UITA_ANDROID_ADB_BUNDLE to $REPO ($GH_ENV): " CONFIRM
if [[ "$CONFIRM" != "UPLOAD" ]]; then
  echo "Upload cancelled. Zero secrets uploaded." >&2
  exit 1
fi
python3 "$ROOT_DIR/remote_device.py" export-adb-bundle --key-dir "$WORK_DIR" \
  | gh secret set UITA_ANDROID_ADB_BUNDLE --repo "$REPO" --env "$GH_ENV"

adb kill-server >/dev/null 2>&1 || true
echo ""
echo "DONE! Dedicated CI ADB credentials uploaded securely to '$GH_ENV' (never printed)."
echo "Local temporary keypair will now be securely zero-wiped."
echo "You may now UNPLUG your Android phone and POWER OFF your MacBook completely."
