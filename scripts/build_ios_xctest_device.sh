#!/usr/bin/env bash
# Build and sign UitaXCTestRunner for a physical iOS device (arm64 iphoneos) and package
# installable `.ipa` archives for both UitaRunnerHost and UitaRunnerUITests-Runner.
#
# Usage:
#   bash scripts/build_ios_xctest_device.sh <output_dir> <team_id> <sign_identity> \
#        <host_bundle_id> <host_profile> <runner_bundle_id> <runner_profile>
set -euo pipefail

root_dir="$(cd "$(dirname "$0")/.." && pwd)"
out_dir="${1:?output_dir}"
team_id="${2:?team_id}"
sign_id="${3:?sign_identity}"
host_bid="${4:?host_bundle_id}"
host_profile="${5:?host_profile_path}"
runner_bid="${6:?runner_bundle_id}"
runner_profile="${7:?runner_profile_path}"

mkdir -p "$out_dir"
derived="$out_dir/derived"

# Install provisioning profiles where Xcode can resolve them by UUID
profiles_dir="$HOME/Library/MobileDevice/Provisioning Profiles"
mkdir -p "$profiles_dir"

install_profile() {
  local prof="$1"
  local tmp_plist="$out_dir/$(basename "$prof").plist"
  security cms -D -i "$prof" > "$tmp_plist"
  local uuid
  uuid=$(/usr/libexec/PlistBuddy -c 'Print :UUID' "$tmp_plist")
  cp "$prof" "$profiles_dir/$uuid.mobileprovision"
  echo "$uuid"
}

host_uuid="$(install_profile "$host_profile")"
runner_uuid="$(install_profile "$runner_profile")"

# Update project bundle IDs in a temporary copy so the git working tree stays clean
work_proj="$out_dir/ios_xctest_work"
rm -rf "$work_proj"
cp -R "$root_dir/ios_xctest" "$work_proj"
python3 - "$work_proj/UitaXCTestRunner.xcodeproj/project.pbxproj" "$host_bid" "$runner_bid" "$team_id" "$host_uuid" "$runner_uuid" "$sign_id" <<'PY'
import sys
from pathlib import Path
pbx_path, host_bid, runner_bid, team_id, host_uuid, runner_uuid, sign_id = sys.argv[1:8]
txt = Path(pbx_path).read_text(encoding="utf-8")
txt = txt.replace("dev.uitest.UitaRunnerHost", host_bid)
txt = txt.replace("dev.uitest.UitaRunnerUITests", runner_bid)
# Ensure manual signing with explicit team & identity for CI
txt = txt.replace("CODE_SIGN_STYLE = Automatic;", "CODE_SIGN_STYLE = Manual;")
Path(pbx_path).write_text(txt, encoding="utf-8")
PY

xcodebuild build-for-testing \
  -project "$work_proj/UitaXCTestRunner.xcodeproj" \
  -scheme UitaRunnerUITests \
  -configuration Release \
  -destination 'generic/platform=iOS' \
  -derivedDataPath "$derived" \
  DEVELOPMENT_TEAM="$team_id" \
  CODE_SIGN_STYLE=Manual \
  CODE_SIGN_IDENTITY="$sign_id" \
  PROVISIONING_PROFILE_SPECIFIER="" \
  CODE_SIGNING_ALLOWED=YES \
  CODE_SIGNING_REQUIRED=YES

products="$derived/Build/Products/Release-iphoneos"
host_app="$products/UitaRunnerHost.app"
runner_app="$products/UitaRunnerUITests-Runner.app"

package_ipa() {
  local app_path="$1"
  local profile_path="$2"
  local ipa_out="$3"
  local stage="$out_dir/stage_$(basename "$ipa_out" .ipa)"
  rm -rf "$stage"
  mkdir -p "$stage/Payload"
  cp -R "$app_path" "$stage/Payload/"
  local staged_app="$stage/Payload/$(basename "$app_path")"
  cp "$profile_path" "$staged_app/embedded.mobileprovision"
  local p_plist="$stage/prof.plist"
  local ent="$stage/ent.plist"
  security cms -D -i "$profile_path" > "$p_plist"
  /usr/libexec/PlistBuddy -x -c 'Print :Entitlements' "$p_plist" > "$ent"
  # Re-sign nested PlugIns/Frameworks first if present
  if [[ -d "$staged_app/PlugIns" ]]; then
    find "$staged_app/PlugIns" -maxdepth 1 -name '*.xctest' -exec codesign --force --sign "$sign_id" --timestamp=none {} \;
  fi
  if [[ -d "$staged_app/Frameworks" ]]; then
    find "$staged_app/Frameworks" -maxdepth 1 \( -name '*.framework' -o -name '*.dylib' \) -exec codesign --force --sign "$sign_id" --timestamp=none {} \;
  fi
  codesign --force --sign "$sign_id" --entitlements "$ent" --timestamp=none "$staged_app"
  codesign --verify --verbose=2 "$staged_app"
  rm -f "$ipa_out"
  (cd "$stage" && zip -qr "$ipa_out" Payload)
}

package_ipa "$host_app" "$host_profile" "$out_dir/UitaRunnerHost.ipa"
package_ipa "$runner_app" "$runner_profile" "$out_dir/UitaRunnerUITests-Runner.ipa"
echo "HOST_IPA=$out_dir/UitaRunnerHost.ipa"
echo "RUNNER_IPA=$out_dir/UitaRunnerUITests-Runner.ipa"
