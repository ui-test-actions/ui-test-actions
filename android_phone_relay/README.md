# `uita-phone-relay` — Minimal PC-Free Android Relay Companion

`uita-phone-relay` is an optional, minimal, open-source Kotlin companion app (~300 LOC) that bridges a remote GitHub Actions runner (`remote_device.py relay-serve`) over outbound TLS WebSocket (`wss://`) strictly to your phone's local `127.0.0.1:<wireless-debugging-port>`.

Use this when you do **not** want to install Tailscale/WireGuard on your phone, or when you want automatic Android 11+ `_adb-tls-connect._tcp` port discovery without manually updating dynamic ports.

## Security & Minimal Permissions

- **Permissions requested:** `INTERNET`, `FOREGROUND_SERVICE`, `FOREGROUND_SERVICE_DATA_SYNC`, `POST_NOTIFICATIONS` only.
- **Zero privileged APIs:** No root, no `AccessibilityService`, no `VpnService`, no storage/contacts/location.
- **Explicit consent & kill switch:** Connection starts only when you tap **Approve & Connect**, displays an ongoing notification whenever active, and terminates immediately when you tap **Disconnect & Revoke**.
- **End-to-end authentication:** Outer WebSocket uses TLS (`wss://`) with a short-lived 256-bit session token (+ optional 6-digit approval code); inner ADB traffic uses your dedicated CI-only RSA key (`UITA_ANDROID_ADB_BUNDLE`) and Android's native TLSv1.3 `adbd`.

## Build

```bash
cd android_phone_relay
./gradlew assembleDebug
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

## OEM Power & Debugging Notes

- **Pixel / AOSP:** Enable *Developer options -> Wireless debugging*. Set battery usage for `UITA Phone Relay` to *Unrestricted* if running >15-minute CI jobs.
- **Samsung (One UI):** Enable *Wireless debugging* and exclude `UITA Phone Relay` from *Sleeping apps*.
- **Xiaomi (MIUI / HyperOS):** Enable *USB debugging (Security settings)* and *Install via USB* in Developer Options, plus *Autostart* / *No restrictions* in Battery saver.
- **OnePlus (OxygenOS):** Enable *Disable permission monitoring* if OEM restricts `adb install` or touch injection.
