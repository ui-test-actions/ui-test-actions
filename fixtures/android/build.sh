#!/usr/bin/env bash
set -euo pipefail
src=$(cd "$(dirname "$0")" && pwd)
output="${1:?provide an output directory}"
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:?ANDROID_HOME or ANDROID_SDK_ROOT must point to the SDK}}"
tools="$sdk/build-tools/35.0.0"
if [[ ! -d "$tools" ]]; then
  tools=$(ls -1d "$sdk"/build-tools/* | sort -V | tail -n 1)
fi
platform="$sdk/platforms/android-35/android.jar"
if [[ ! -f "$platform" ]]; then
  platform=$(ls -1 "$sdk"/platforms/android-*/android.jar | sort -V | tail -n 1)
fi
version_code="${VERSION_CODE:-1}"
version_name="${VERSION_NAME:-1.0}"
apk_name="${APK_NAME:-fixture.apk}"
keystore="${KEYSTORE_PATH:-$output/fixture.jks}"

mkdir -p "$output/classes" "$output/dex"
manifest="$output/AndroidManifest.xml"
python3 - "$src/AndroidManifest.xml" "$manifest" "$version_code" "$version_name" <<'PY'
import sys, xml.etree.ElementTree as ET
src_path, dst_path, vcode, vname = sys.argv[1:5]
ET.register_namespace("android", "http://schemas.android.com/apk/res/android")
tree = ET.parse(src_path)
root = tree.getroot()
ns = "{http://schemas.android.com/apk/res/android}"
root.set(f"{ns}versionCode", str(vcode))
root.set(f"{ns}versionName", str(vname))
tree.write(dst_path, encoding="utf-8", xml_declaration=True)
PY

javac --release 8 -encoding UTF-8 -classpath "$platform" -d "$output/classes" "$src/MainActivity.java"
"$tools/d8" --lib "$platform" --min-api 26 --output "$output/dex" "$output/classes/dev/uitest/fixture/"*.class
"$tools/aapt" package -f -M "$manifest" -I "$platform" -F "$output/$apk_name"
apk=$(cd "$output" && pwd)/"$apk_name"
(cd "$output/dex" && "$tools/aapt" add "$apk" classes.dex)
if [[ ! -f "$keystore" ]]; then
  keytool -genkeypair -noprompt -keystore "$keystore" -storepass android -keypass android \
    -alias fixture -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Test fixture"
fi
"$tools/apksigner" sign --ks "$keystore" --ks-pass pass:android "$apk"
