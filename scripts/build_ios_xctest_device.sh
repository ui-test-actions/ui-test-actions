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
  SWIFT_OPTIMIZATION_LEVEL=-Osize \
  STRIP_INSTALLED_PRODUCT=YES \
  COPY_PHASE_STRIP=YES \
  DEBUG_INFORMATION_FORMAT=dwarf \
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

# Compute canonical deterministic runner identity hash (sources + project + schemes + Xcode/SDK + flags + signing)
xcode_ver="$(xcodebuild -version 2>/dev/null | tr '\n' ' ' || true)"
sdk_ver="$(xcrun --sdk iphoneos --show-sdk-version 2>/dev/null || true)"
strip_swift_testing="${UITA_STRIP_SWIFT_TESTING:-1}"
runner_hash="$(python3 - "$root_dir" "$runner_bid" "$sign_id" "$runner_plist" "$xcode_ver" "$sdk_ver" "$strip_swift_testing" <<'PY'
import hashlib, json, plistlib, sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
runner_bid, sign_id = sys.argv[2], sys.argv[3]
prof = plistlib.loads(Path(sys.argv[4]).read_bytes())
xcode_ver, sdk_ver, strip_testing = sys.argv[5], sys.argv[6], sys.argv[7]
h = hashlib.sha256()
meta = {
    "schema": "uita_runner_identity_v2",
    "protocol_version": 2,
    "runner_bundle_id": runner_bid,
    "sign_id": sign_id,
    "profile_uuid": str(prof.get("UUID") or ""),
    "team_ids": list(prof.get("TeamIdentifier") or []),
    "xcode_version": xcode_ver.strip(),
    "sdk_version": sdk_ver.strip(),
    "strip_swift_testing": strip_testing,
}
h.update(json.dumps(meta, sort_keys=True).encode("utf-8"))
files_to_hash = [
    "ios_xctest/RunnerTests/UitaXCTestRunner.swift",
    "ios_xctest/RunnerTests/Info.plist",
    "ios_xctest/HostApp/AppDelegate.swift",
    "ios_xctest/HostApp/Info.plist",
    "ios_xctest/UitaXCTestRunner.xcodeproj/project.pbxproj",
    "scripts/build_ios_xctest_device.sh",
    "scripts/setup_ios_signing_creds.py",
]
schemes_dir = root / "ios_xctest/UitaXCTestRunner.xcodeproj/xcshareddata/xcschemes"
if schemes_dir.is_dir():
    for sp in sorted(schemes_dir.glob("*.xcscheme")):
        files_to_hash.append(str(sp.relative_to(root)))
for rel in files_to_hash:
    p = root / rel
    if p.is_file():
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(p.read_bytes())
        h.update(b"\x00")
print(h.hexdigest()[:24])
PY
)"
# Apple-compliant CFBundleVersion (major.minor.patch with 2-digit minor/patch; exact identity is in UitaRunnerHash)
runner_build_ver="${UITA_RUNNER_BUILD_VERSION:-2.1.0}"

package_ipa() {
  local app_path="$1"
  local profile_path="$2"
  local ipa_out="$3"
  local outer_bid="$4"
  local inner_bid="${5:-}"
  local stamp_hash="${6:-}"
  local stamp_build_ver="${7:-}"

  local stage="$out_dir/stage_$(basename "$ipa_out" .ipa)"
  rm -rf "$stage"
  mkdir -p "$stage/Payload"
  cp -R "$app_path" "$stage/Payload/"
  local staged_app="$stage/Payload/$(basename "$app_path")"

  # Remove unused Swift Testing.framework ONLY if full Mach-O inspection succeeds with zero errors AND zero references.
  if [[ "${UITA_STRIP_SWIFT_TESTING:-1}" == "1" && -d "$staged_app/Frameworks/Testing.framework" ]]; then
    local testing_referenced=0
    local scan_incomplete=0
    local inspected_count=0
    local bin_list="$stage/macho_files.txt"
    if ! find "$staged_app" -type f -print0 > "$bin_list"; then
      scan_incomplete=1
    else
      while IFS= read -r -d '' cand_file; do
        if [[ "$cand_file" == *"/Testing.framework/"* ]]; then
          continue
        fi
        local fdesc
        if ! fdesc="$(file -b "$cand_file" 2>/dev/null)"; then
          scan_incomplete=1
          break
        fi
        if [[ "$fdesc" == *"Mach-O"* ]]; then
          inspected_count=$((inspected_count + 1))
          local deps
          if ! deps="$(otool -L "$cand_file" 2>/dev/null)"; then
            scan_incomplete=1
            break
          fi
          if grep -q "Testing.framework" <<<"$deps"; then
            testing_referenced=1
            break
          fi
        fi
      done < "$bin_list"
    fi
    rm -f "$bin_list"
    if [[ "$scan_incomplete" -eq 0 && "$inspected_count" -gt 0 && "$testing_referenced" -eq 0 ]]; then
      echo "Stripping unlinked Testing.framework from runner bundle (inspected $inspected_count Mach-O binaries)" >&2
      rm -rf "$staged_app/Frameworks/Testing.framework"
    else
      echo "Keeping Testing.framework (referenced=$testing_referenced, scan_incomplete=$scan_incomplete, inspected=$inspected_count)" >&2
    fi
  fi

  # Update outer CFBundleIdentifier + deterministic runner identity metadata BEFORE signing
  if [[ -n "$outer_bid" && -f "$staged_app/Info.plist" ]]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $outer_bid" "$staged_app/Info.plist"
    if [[ -n "$stamp_hash" ]]; then
      /usr/libexec/PlistBuddy -c "Delete :UitaRunnerHash" "$staged_app/Info.plist" 2>/dev/null || true
      /usr/libexec/PlistBuddy -c "Add :UitaRunnerHash string $stamp_hash" "$staged_app/Info.plist"
      /usr/libexec/PlistBuddy -c "Delete :UitaProtocolVersion" "$staged_app/Info.plist" 2>/dev/null || true
      /usr/libexec/PlistBuddy -c "Add :UitaProtocolVersion integer 2" "$staged_app/Info.plist"
    fi
    if [[ -n "$stamp_build_ver" ]]; then
      /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $stamp_build_ver" "$staged_app/Info.plist" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $stamp_build_ver" "$staged_app/Info.plist"
    fi
  fi
  if [[ -n "$inner_bid" && -f "$staged_app/PlugIns/UitaRunnerUITests.xctest/Info.plist" ]]; then
    local inner_plist="$staged_app/PlugIns/UitaRunnerUITests.xctest/Info.plist"
    /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $inner_bid" "$inner_plist"
    if [[ -n "$stamp_hash" ]]; then
      /usr/libexec/PlistBuddy -c "Delete :UitaRunnerHash" "$inner_plist" 2>/dev/null || true
      /usr/libexec/PlistBuddy -c "Add :UitaRunnerHash string $stamp_hash" "$inner_plist"
    fi
    if [[ -n "$stamp_build_ver" ]]; then
      /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $stamp_build_ver" "$inner_plist" 2>/dev/null \
        || /usr/libexec/PlistBuddy -c "Add :CFBundleVersion string $stamp_build_ver" "$inner_plist"
    fi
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
  (cd "$stage" && zip -9 -qr "$ipa_out" Payload)
}

package_ipa "$runner_app" "$runner_profile" "$out_dir/UitaRunnerUITests-Runner.ipa" "$runner_bid" "$xctest_inner_bid" "$runner_hash" "$runner_build_ver"
runner_size="$(stat -f%z "$out_dir/UitaRunnerUITests-Runner.ipa" 2>/dev/null || stat -c%s "$out_dir/UitaRunnerUITests-Runner.ipa")"
echo "RUNNER_BUNDLE_ID=$runner_bid"
echo "RUNNER_HASH=$runner_hash"
echo "RUNNER_BUILD_VERSION=$runner_build_ver"
echo "RUNNER_SIZE_BYTES=$runner_size"
echo "RUNNER_IPA=$out_dir/UitaRunnerUITests-Runner.ipa"

if [[ -n "$host_profile" && -f "$host_profile" && -d "$host_app" ]]; then
  package_ipa "$host_app" "$host_profile" "$out_dir/UitaRunnerHost.ipa" "$host_bid" "" "" ""
  echo "HOST_IPA=$out_dir/UitaRunnerHost.ipa"
fi
