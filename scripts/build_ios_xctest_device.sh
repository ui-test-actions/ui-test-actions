#!/usr/bin/env bash
# Build and sign UitaRunnerUITests-Runner.ipa for a physical iOS device (arm64 iphoneos).
# Works identically with BOTH Free Apple Personal Team (uses only 1 runner slot; no Host IPA needed at runtime!)
# and Paid Apple Developer accounts.
#
# Usage (2-app Free/Paid mode — recommended):
#   bash scripts/build_ios_xctest_device.sh <output_dir> <sign_identity> <runner_bundle_id_or_auto> <runner_profile>
#
# Legacy 7-arg mode (also builds UitaRunnerHost.ipa if host_profile is non-empty):
#   bash scripts/build_ios_xctest_device.sh <output_dir> <team_id> <sign_identity> \
#        <host_bundle_id> <host_profile> <runner_bundle_id> <runner_profile>
set -euo pipefail

root_dir="$(cd "$(dirname "$0")/.." && pwd)"

if [[ $# -eq 4 ]]; then
  out_dir="$1"
  sign_id="$2"
  runner_bid="$3"
  runner_profile="$4"
  host_bid=""
  host_profile=""
elif [[ $# -ge 7 ]]; then
  out_dir="$1"
  # $2 (team_id) is derived automatically from the provisioning profile
  sign_id="$3"
  host_bid="$4"
  host_profile="$5"
  runner_bid="$6"
  runner_profile="$7"
else
  echo "Usage: $0 <output_dir> <sign_identity> <runner_bundle_id_or_auto> <runner_profile>" >&2
  exit 2
fi

mkdir -p "$out_dir"
derived="$out_dir/derived"

# Extract exact provisioning profile metadata (works for both Free Personal Team and Paid accounts)
runner_plist="$out_dir/runner_profile.plist"
security cms -D -i "$runner_profile" > "$runner_plist"

if [[ "$runner_bid" == "auto" || -z "$runner_bid" ]]; then
  runner_bid="$(python3 - "$runner_plist" <<'PY'
import plistlib, sys
doc = plistlib.loads(open(sys.argv[1], "rb").read())
ent = doc.get("Entitlements") or {}
app_id = str(ent.get("application-identifier") or "")
team = (doc.get("TeamIdentifier") or [""])[0]
prefix = f"{team}." if team else ""
stripped = app_id[len(prefix):] if prefix and app_id.startswith(prefix) else app_id.split(".", 1)[-1]
if not stripped or "*" in stripped:
    base = stripped.replace("*", "").rstrip(".")
    print(f"{base}.uita.runner.xctrunner" if base else "dev.uitest.UitaRunnerUITests.xctrunner")
else:
    print(stripped)
PY
)"
fi

# Inner .xctest bundle ID strips trailing .xctrunner when present
xctest_inner_bid="${runner_bid%.xctrunner}"
if [[ "$xctest_inner_bid" == "$runner_bid" ]]; then
  xctest_inner_bid="${runner_bid}.tests"
fi

# Build unsigned first with xcodebuild build-for-testing (avoids Xcode manual-profile specifier bugs
# and does NOT require a provisioning profile for UitaRunnerHost on Free Apple accounts!).
work_proj="$out_dir/ios_xctest_work"
rm -rf "$work_proj"
cp -R "$root_dir/ios_xctest" "$work_proj"

xcodebuild build-for-testing \
  -project "$work_proj/UitaXCTestRunner.xcodeproj" \
  -scheme UitaRunnerUITests \
  -configuration Release \
  -destination 'generic/platform=iOS' \
  -derivedDataPath "$derived" \
  CODE_SIGNING_ALLOWED=NO \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGN_IDENTITY="" \
  AD_HOC_CODE_SIGNING_ALLOWED=YES >&2

products="$derived/Build/Products/Release-iphoneos"
host_app="$products/UitaRunnerHost.app"
runner_app="$products/UitaRunnerUITests-Runner.app"

if [[ ! -d "$runner_app" ]]; then
  echo "ERROR: Expected built runner app at $runner_app" >&2
  exit 1
fi

package_ipa() {
  local app_path="$1"
  local profile_path="$2"
  local ipa_out="$3"
  local outer_bid="$4"
  local inner_bid="${5:-}"

  local stage="$out_dir/stage_$(basename "$ipa_out" .ipa)"
  rm -rf "$stage"
  mkdir -p "$stage/Payload"
  cp -R "$app_path" "$stage/Payload/"
  local staged_app="$stage/Payload/$(basename "$app_path")"

  # Update outer CFBundleIdentifier to match the exact provisioning profile
  if [[ -n "$outer_bid" && -f "$staged_app/Info.plist" ]]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $outer_bid" "$staged_app/Info.plist"
  fi
  if [[ -n "$inner_bid" && -f "$staged_app/PlugIns/UitaRunnerUITests.xctest/Info.plist" ]]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $inner_bid" "$staged_app/PlugIns/UitaRunnerUITests.xctest/Info.plist"
  fi

  cp "$profile_path" "$staged_app/embedded.mobileprovision"
  local p_plist="$stage/prof.plist"
  local ent="$stage/ent.plist"
  security cms -D -i "$profile_path" > "$p_plist"
  # Materialize concrete entitlements (expands wildcard `<TeamID>.*` application-identifier -> `<TeamID>.<outer_bid>`)
  python3 - "$root_dir" "$p_plist" "$outer_bid" "$ent" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from scripts.setup_ios_signing_creds import materialize_entitlements_for_bundle
out_bytes = materialize_entitlements_for_bundle(Path(sys.argv[2]).read_bytes(), sys.argv[3])
Path(sys.argv[4]).write_bytes(out_bytes)
PY

  # Re-sign inside-out: dylibs -> frameworks -> xctest plugin -> outer runner .app
  find "$staged_app" -name '*.dylib' -type f -print0 | while IFS= read -r -d '' dylib; do
    codesign --force --sign "$sign_id" --timestamp=none "$dylib"
  done
  find "$staged_app" -name '*.framework' -type d -print0 | while IFS= read -r -d '' fw; do
    codesign --force --sign "$sign_id" --timestamp=none "$fw"
  done
  if [[ -d "$staged_app/PlugIns" ]]; then
    find "$staged_app/PlugIns" -maxdepth 1 -name '*.xctest' -print0 | while IFS= read -r -d '' xct; do
      codesign --force --sign "$sign_id" --timestamp=none "$xct"
    done
  fi

  codesign --force --sign "$sign_id" --entitlements "$ent" --timestamp=none "$staged_app"
  codesign --verify --deep --strict --verbose=2 "$staged_app" >&2

  rm -f "$ipa_out"
  (cd "$stage" && zip -qr "$ipa_out" Payload)
}

package_ipa "$runner_app" "$runner_profile" "$out_dir/UitaRunnerUITests-Runner.ipa" "$runner_bid" "$xctest_inner_bid"
echo "RUNNER_BUNDLE_ID=$runner_bid"
echo "RUNNER_IPA=$out_dir/UitaRunnerUITests-Runner.ipa"

if [[ -n "$host_profile" && -f "$host_profile" && -d "$host_app" ]]; then
  package_ipa "$host_app" "$host_profile" "$out_dir/UitaRunnerHost.ipa" "$host_bid" ""
  echo "HOST_IPA=$out_dir/UitaRunnerHost.ipa"
fi
