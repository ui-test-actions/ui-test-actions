#!/usr/bin/env bash
# Build and codesign `LiveUIFixture.ipa` for a physical iOS device (arm64-apple-ios17.0).
# Works identically with BOTH Free Apple Personal Team (7-day) and Paid Apple Developer (1-year) profiles.
#
# Usage:
#   bash fixtures/ios/build-device-ipa.sh <output_dir> <bundle_id_or_auto> <signing_identity> <mobileprovision_path> [short_version] [build_version] [ipa_filename]
set -euo pipefail

src="$(cd "$(dirname "$0")" && pwd)"
out_dir="${1:?provide an output directory}"
bundle_id="${2:?provide a provisioned CFBundleIdentifier or 'auto'}"
sign_id="${3:?provide a codesign identity SHA-1 or name (e.g. Apple Development: ...)}"
profile="${4:?provide path to .mobileprovision file}"
short_ver="${5:-1.0}"
build_ver="${6:-1}"
ipa_name="${7:-LiveUIFixture.ipa}"

mkdir -p "$out_dir/Payload"
app="$out_dir/Payload/LiveUIFixture.app"
rm -rf "$app"
mkdir -p "$app"

# Extract entitlements and resolve bundle ID directly from the provisioning profile
# so signing matches Apple's exact constraints for both Free (explicit) and Paid (wildcard/explicit) profiles.
profile_plist="$out_dir/profile.plist"
entitlements="$out_dir/entitlements.plist"
security cms -D -i "$profile" > "$profile_plist"

if [[ "$bundle_id" == "auto" ]]; then
  bundle_id="$(python3 - "$profile_plist" <<'PY'
import plistlib, sys
doc = plistlib.loads(open(sys.argv[1], "rb").read())
ent = doc.get("Entitlements") or {}
app_id = str(ent.get("application-identifier") or "")
team = (doc.get("TeamIdentifier") or [""])[0]
prefix = f"{team}." if team else ""
stripped = app_id[len(prefix):] if prefix and app_id.startswith(prefix) else app_id.split(".", 1)[-1]
if not stripped or "*" in stripped:
    base = stripped.replace("*", "").rstrip(".")
    print(f"{base}.uita.fixture" if base else "dev.uitest.fixture")
else:
    print(stripped)
PY
)"
fi

# Materialize concrete entitlements (expands wildcard `<TeamID>.*` application-identifier -> `<TeamID>.<bundle_id>`)
python3 - "$src/../.." "$profile_plist" "$bundle_id" "$entitlements" <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from scripts.setup_ios_signing_creds import materialize_entitlements_for_bundle
out_bytes = materialize_entitlements_for_bundle(Path(sys.argv[2]).read_bytes(), sys.argv[3])
Path(sys.argv[4]).write_bytes(out_bytes)
PY

cp "$src/Info.plist" "$app/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $bundle_id" "$app/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $short_ver" "$app/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleVersion $build_ver" "$app/Info.plist"
cp "$profile" "$app/embedded.mobileprovision"

sdk_path="$(xcrun --sdk iphoneos --show-sdk-path)"
xcrun --sdk iphoneos swiftc -parse-as-library \
  -target "arm64-apple-ios17.0" \
  -sdk "$sdk_path" \
  "$src/Fixture.swift" \
  -o "$app/LiveUIFixture"

codesign --force --sign "$sign_id" --entitlements "$entitlements" --timestamp=none "$app"
codesign --verify --deep --strict --verbose=2 "$app" >&2

ipa_path="$(cd "$out_dir" && pwd)/$ipa_name"
rm -f "$ipa_path"
(cd "$out_dir" && zip -qr "$ipa_path" Payload)
echo "$ipa_path"
