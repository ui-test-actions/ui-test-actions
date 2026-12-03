#!/usr/bin/env bash
# Build and codesign `LiveUIFixture.ipa` for a physical iOS device (arm64-apple-ios17.0).
# Usage:
#   bash fixtures/ios/build-device-ipa.sh <output_dir> <bundle_id> <signing_identity> <mobileprovision_path>
set -euo pipefail

src="$(cd "$(dirname "$0")" && pwd)"
out_dir="${1:?provide an output directory}"
bundle_id="${2:?provide a provisioned CFBundleIdentifier (e.g. com.yourteam.uita-fixture)}"
sign_id="${3:?provide a codesign identity SHA-1 or name (e.g. Apple Development: ...)}"
profile="${4:?provide path to .mobileprovision file}"

mkdir -p "$out_dir/Payload"
app="$out_dir/Payload/LiveUIFixture.app"
rm -rf "$app"
mkdir -p "$app"

cp "$src/Info.plist" "$app/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier $bundle_id" "$app/Info.plist"
cp "$profile" "$app/embedded.mobileprovision"

# Extract entitlements directly from the provisioning profile so signing matches Apple's exact constraints.
profile_plist="$out_dir/profile.plist"
entitlements="$out_dir/entitlements.plist"
security cms -D -i "$profile" > "$profile_plist"
/usr/libexec/PlistBuddy -x -c 'Print :Entitlements' "$profile_plist" > "$entitlements"

sdk_path="$(xcrun --sdk iphoneos --show-sdk-path)"
xcrun --sdk iphoneos swiftc -parse-as-library \
  -target "arm64-apple-ios17.0" \
  -sdk "$sdk_path" \
  "$src/Fixture.swift" \
  -o "$app/LiveUIFixture"

codesign --force --sign "$sign_id" --entitlements "$entitlements" --timestamp=none "$app"
codesign --verify --verbose=2 "$app"

ipa_path="$(cd "$out_dir" && pwd)/LiveUIFixture.ipa"
rm -f "$ipa_path"
(cd "$out_dir" && zip -qr "$ipa_path" Payload)
echo "$ipa_path"
