# Platform and input reference

The authoritative list is [`action.yml`](../../../action.yml). This page groups the inputs by task.

## Every session

| Input | Default | Meaning |
| --- | --- | --- |
| `target` | (required) | `linux`, `windows`, `macos`, `android` or `ios` |
| `token-sha256` | (required) | SHA-256 of the client's session token |
| `duration-minutes` | `15` | How long to hold the session after readiness (1–180). Clients can extend it |
| `launch` / `ready` | empty | Trusted Bash that starts the app and returns, and a check that exits 0 when the app is usable |
| `startup-timeout-seconds` | `180` | Budget for `launch` + `ready`. Raise it to 600 for `x86sim` |
| `app-ids`, `app-installs`, `deeplink-schemes` | empty | Allowlists for app lifecycle commands and deep links |
| `live-view`, `live-max-viewers`, `live-cpu-percent` | `true`, `4`, `10` | Live View |
| `transport`, `transport-fallback` | `auto`, `none` | See the transports section of the skill |
| `device-isolation`, `agent-id` | `0`, empty | Per-device file-lock leases on shared or self-hosted runners |
| `file-exchange` | `0` | Bounded private file exchange (`files.*`) on desktop |
| `diagnostic-logs` | `{}` | JSONL files and the event names a client may read |

## Desktop

| Input | Meaning |
| --- | --- |
| `display-size` | Linux Xvfb size, `WIDTHxHEIGHT` (default `1280x800`) |
| `desktop-apps` | JSON map of approved desktop app ids to fixed argv arrays (and `cwd`) for `app.*` commands |
| `dismiss-host-network-prompt` | macOS: deny the runner's "find devices on local networks" prompt (default `1`) |
| `dismiss-accessibility-prompt` | macOS: close the runner agent's "would like to control this computer using accessibility features" alert without answering it, at startup, before each command step and before screenshots. `auto` (default) closes it only in GitHub Actions; `1` or `0` |

## Android

| Input | Meaning |
| --- | --- |
| `device` | ADB serial (`emulator-5554`), or empty for the only device |
| `android-ime` | Temporary Unicode input method (default `1`) |
| `app-environment` | Runtime permissions per app id |
| `remote-android-endpoint` | A physical phone's private ADB endpoint (`host:port`) |
| `webdriver-url`, `webdriver-capabilities` | Optional runner-local Appium |

## iOS

| Input | Meaning |
| --- | --- |
| `device` | Simulator UDID (CoreSimulator) or x86sim device name |
| `ios-backend` | `auto`, `native`, `hybrid`, `xctest`, or `x86sim` (Linux; needs `transport: local` or `private`) |
| `ios-x86sim-path` | x86sim binary when it is not on `PATH` |
| `ios-axe-path`, `ios-xctest-url`, `ios-xctest-run` | Optional AXe and XCTest runners on the Simulator |
| `remote-ios-host`, `ios-device-transport`, `ios-target-app`, `ios-pairing-bundle-env` | Remote physical iPhone (Tailscale) |
| `ios-runner-ipa`, `ios-runner-host-ipa`, `ios-xctest-port`, `ios-xctest-in-tunnel`, `ios-reuse-runner`, `ios-wan-tuning`, `ios-remote-pairing-port` | Physical iPhone hybrid mode and tunnel tuning |

## Group (`ui-test-actions/ui-test-actions/group@v5`)

| Input | Meaning |
| --- | --- |
| `devices` | JSON array of 2–6 seats: `name`, `target`, `device`, and optionally `token_sha256`, `ios_backend`, `app_ids` |
| `transport` | `local` (default) or `private` |
| `run-command` | Bash run with `UI_TEST_SESSIONS_MANIFEST` while all seats are held |
| `manifest-path` | Where to write the `0600` manifest for `SessionGroup.open()` and `ui.py --sessions` |

Seat names, `(target, device)` pairs and token digests must be unique. When one seat fails to start, every seat is stopped.

## Further reading
- [`docs/quickstart.md`](../../../docs/quickstart.md): tokens, dispatch, first commands
- [`docs/transports.md`](../../../docs/transports.md): tunnels and private networks
- [`docs/live-view.md`](../../../docs/live-view.md): Live View and Human Takeover
- [`docs/multi-device.md`](../../../docs/multi-device.md): groups and coordinated scenarios
- [`docs/remote-physical-devices.md`](../../../docs/remote-physical-devices.md): Tailscale, pairing and physical iPhones
- [`docs/capabilities-matrix.md`](../../../docs/capabilities-matrix.md): commands per backend
