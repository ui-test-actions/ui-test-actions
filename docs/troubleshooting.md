# Troubleshooting & Diagnostics

Common operational issues, structured HTTP error codes, and exact recovery steps for `ui-test-actions v4.2.0`.

---

## 1. Structured HTTP Error Codes

All `/v2/*` endpoints return machine-readable JSON errors (`{"ok": false, "error": {"code": "...", "message": "...", "details": {...}, "retryable": bool}}`). Clients (`LiveUI`, `UiTestClient`, `agent.py`) expose `status`, `code`, `details`, `retryable`, and `retry_after_ms` directly.

| HTTP | Code | Meaning | Recommended Action |
|---:|---|---|---|
| `400` | `invalid_arguments` | Request schema or parameter validation failed (`details.field`). | Check `GET /v2/capabilities` for exact command schemas on the active target. |
| `401` | `unauthorized` | Bearer token missing or SHA-256 mismatch. | Verify `--token-file` contains the exact 64-hex token whose SHA-256 was passed to `token-sha256`. |
| `404` | `element_not_found` | Selector matched zero nodes (or `element.wait` timed out with no match). | Capture a fresh `tree.snapshot(format="compact")` or `scope="all"` (for system sheets/dialogs) and verify element labels/visibility. |
| `409` | `ambiguous_selector` | Single-target command matched >1 element (`details.matched`). | Narrow the selector with `within`, `role`, `resource_id`, `accessibility_id`, or `index`, or target a concrete `@eN` ref. |
| `409` | `stale_snapshot` | Snapshot ID referenced by `id`/`ref` is older than the current UI state. | Re-capture `tree.snapshot` or pass a semantic `selector` directly so the server resolves fresh state. |
| `409` | `request_conflict` | `request_id` was already used with a different command or payload. | Generate a new unique `request_id` for distinct actions; reuse a `request_id` only for exact idempotent retries. |
| `409` | `device_in_use` | Another agent or CI job holds an active `device-isolation` lease. | Wait with `wait_ms` on `device.reserve`, inspect `device.reservations`, or wait for the holder to release/expire. |
| `410` | `session_ended` | The session expired, was closed, or the runner stopped. | Dispatch a new workflow run with a fresh token. |
| `422` | `element_not_actionable` | Element is `disabled`, `offscreen`, or `behind_modal` (`details.reason`). | Dismiss the occluding modal (`alert.dismiss`), scroll the element into view (`element.scroll_into_view`), or wait for enabled state. |
| `422` | `assertion_failed` | `element.assert` or `ui.expect` postcondition was not met. | Inspect `details` and capture a screenshot to compare expected vs. actual state. |
| `423` | `human_takeover_active` | A human operator paused automated mutations via `takeover.start`. | Poll `takeover.status` (read-only) until the operator calls `takeover.release`. |
| `503` | `driver_not_ready` / `app_not_ready` | Underlying driver or app is temporarily busy (`retryable: true`). | Respect `retry_after_ms` and retry; verify the app process is running via `app.status`. |
| `504` | `driver_timeout` | Native driver operation exceeded its timeout. | Check runner load, emulator/simulator responsiveness, and `GET /v1/health`. |

---

## 2. Session Startup & Lifecycle Issues

### Session exited before `Hold UI session open` started (Issue #12)
- **Symptom:** Artifact uploaded successfully, then the job failed with `The GitHub hold step stopped renewing its lease.`
- **Status in `v4.2.0`:** Fixed. `HoldLease.DEFAULT_STARTUP_GRACE` was raised from `75s` to `360s`, and the hold step runs with `if: always() && steps.start.outcome == 'success'`.
- **Override:** If your self-hosted runner experiences even slower artifact uploads, set `UI_TEST_HOLD_STARTUP_GRACE` (`15..900` seconds) in the workflow step environment.

### iOS startup failed during initial screenshot after preflight (Issue #13)
- **Symptom:** `xcrun simctl io ... screenshot` timed out during `session.capture()` right after booting a cold `macos-26` Simulator.
- **Status in `v4.2.0`:** Fixed. `_initial_capture()` retries transient framebuffer stalls up to 4 times with exponential backoff within `startup-timeout-seconds`, and `AxeSimulator.capture()` uses a 45s timeout (`UI_TEST_IOS_CAPTURE_TIMEOUT`) with PNG signature validation and transient retry.
- **Tip:** Ensure `startup-timeout-seconds` is at least `300–420` on cold `macos-26` Simulator jobs and boot the Simulator with `xcrun simctl bootstatus "$UDID" -b` before invoking the action.

### iOS `app.background` reported `foreground` after returning to Home (Issue #14)
- **Symptom:** Simulator returned to SpringBoard Home Screen, yet `app.background` returned `backgrounded: false, state: foreground`.
- **Status in `v4.2.0`:** Fixed. `app.background` / `app.suspend` now polls up to `6.0s`, cross-checks stale persistent `axe_serve` handles against one-shot `axe describe-ui` (resetting `_serve_proc` on mismatch), and explicitly reports `transition_pending: true, verified: false` if the Home transition cannot be confirmed settled.

### Click with `return_diff: true` returned `HTTP 404 target_not_found` after navigating (Issue #16)
- **Symptom:** A click navigated to the destination screen, yet returned `HTTP 404 (target_not_found)` when an unlabeled node was added in `v4.2.0`.
- **Status in `v4.2.1`:** Fixed. `diff_snapshots()` handles sparse/omitted `label` fields safely, `automation.py` no longer misclassifies internal `KeyError`/`IndexError` as `404 target_not_found`, and post-action `settle`/`return_diff`/`return_snapshot` errors after an already-applied mutation preserve `HTTP 200` + `mutation_applied: true` + `post_action_errors`.

### macOS `windows.focus` reported `window_focus_failed` for an app already in front (Issue #17)
- **Symptom:** On macOS 26 in a background HTTP server thread, `NSWorkspace.sharedWorkspace().frontmostApplication()` remained cached on an earlier process without an `NSRunLoop`, causing both `tree.snapshot` and `windows.focus` to see a stale PID.
- **Status in `v4.2.1`:** Fixed. `MacAccessibility` queries live Mach IPC (`AXUIElementCreateSystemWide` → `AXFocusedApplication` and `CGWindowListCopyWindowInfo` top normal window) first, merges live window PIDs into `windows.list`, and includes all multi-probe readings (`ax_focused_pid`, `cg_top_window_pid`, `nsworkspace_pid`, `frontmost_source`, `conflicting_probes`) in both focus success and `HTTP 409 window_focus_failed` diagnostics.

---

## 3. Client & Transport Diagnostics

### `action_outcome_unknown` on a network drop or client timeout
Never blindly re-send a mutating command with a new `request_id`. Query the session-scoped ledger first:

```bash
python3 agent.py live-ui/connection.json --token-file "$TOKEN_FILE" action-status <request_id>
```

Or in Python: `ui.recover_action(request_id)`.

### Cloudflare Quick Tunnel startup failures
- Quick Tunnels rely on Cloudflare's free ephemeral ingress and have no SLA.
- Inspect workflow logs for connector startup errors or DNS propagation checks.
- For production CI or persistent labs, use `transport: cloudflare-named` (with optional Cloudflare Access) or `transport: private` (WireGuard/Tailscale). See [`docs/transports.md`](transports.md).
- Only enable `transport-fallback: local` when a same-runner background observer is prepared to consume loopback HTTP.

### Token file rejected (`The private token file must contain one 64-digit hexadecimal token`)
Ensure the token was generated with `openssl rand -hex 32` (32 bytes = 64 lowercase hex characters) and that `token-sha256` was hashed **without a trailing newline**:

```bash
printf '%s' "$TOKEN" | openssl dgst -sha256 | awk '{print $NF}'
```

---

## 4. Platform-Specific Tips

- **Android — `a11y_daemon` fallback:** If an OEM physical device blocks test APK installation (`INSTALL_FAILED_USER_RESTRICTED`), enable **Install via USB** / **USB Debugging (Security Settings)** in Developer Options, or `ui-test-actions` will fall back automatically to `uiautomator dump`.
- **Android — Compose dialogs / system sheets:** Use `scope="all"` on `tree.snapshot` (or `ui.windows()`) to inspect cross-window Material 3 `AlertDialog`, `DocumentsUI`, and permission prompts.
- **iOS — Cross-process `UIDocumentPickerViewController` / Share Sheet:** Supply `ios-xctest-run` (or `ios-xctest-url`) alongside `ios-axe-path` so `ui-test-actions` escalates out-of-process XPC sheets automatically to `UitaXCTestRunner`.
- **iOS — Local Network permission dialog for Python (Issue #30):** On hosted `macos-15` runners, macOS can present `Allow "Python" to find devices on local networks?` (`UserNotificationCenter`). `alert.present` now populates `title`, `message`, and `owner_app` from macOS `statictext` children, and `dismiss-host-network-prompt: '1'` (enabled by default in `action.yml`; set `'0'` to opt out) automatically denies this specific runner-owned Python prompt during macOS/iOS session startup.
- **macOS — "hosted-compute-agent would like to control this computer using accessibility features" (Issue #126):** On GitHub-hosted `macos-26` runners, every process in the job is attributed to the runner agent `/opt/hca/hosted-compute-agent`. The image grants it Accessibility, so AX reads and input normally raise no prompt. If tccd fails to match that grant, a request made under the agent shows an **Accessibility Access** alert (owned by `universalAccessAuthWarn`) over the app under test, and nothing on the runner answers it.
  - `ui-test-actions` never makes a prompting TCC request. It checks trust silently at startup, and the session log prints a `macOS privacy preflight` line with Accessibility, event-posting and screen-capture access and the responsible process.
  - With `dismiss-accessibility-prompt: auto` (the default; on in GitHub Actions), the session closes the alert by ending `universalAccessAuthWarn` at startup, before each command step and before each screenshot. It never presses **Deny**: that would store a denial for the agent and break Accessibility for the rest of the job. Ending the process stores no decision.
  - Each closed alert is logged and listed under `system_alerts` in `performance.observations`, which `diagnose.py` saves as `timing.json`. Set `'0'` to leave the alert on screen, or `'1'` to close it outside GitHub Actions too.
- **Windows — Java / Compose Multiplatform Desktop semantics via Java Access Bridge (Issue #31):** Compose Multiplatform Desktop and Swing/AWT windows (`SunAwtFrame`, `SunAwtDialog`) expose only a bare frame to Windows UI Automation. `ui-test-actions` automatically switches to the built-in **Java Access Bridge (JAB)** provider (`windows_jab.py`, `engine: "windows_jab"`) when a JVM window is active and `WindowsAccessBridge-64.dll` is present. To enable full semantic trees for JVM/Compose apps on Windows:
  1. Include the **`jdk.accessibility`** module in custom `jlink` / Compose desktop runtimes.
  2. Enable Java Access Bridge on the Windows runner before launching the app:
     ```powershell
     & "$env:JAVA_HOME\bin\jabswitch.exe" -enable
     ```
  3. Optionally override the DLL path with `UI_TEST_WINDOWS_JAB_DLL` if the JDK is not on `PATH` / `JAVA_HOME`.
- **Physical Devices — Multiple connected devices:** Omitting `device` when more than one device is online intentionally fails closed with the candidate list. Pass the explicit ADB serial or iOS UDID and enable `device-isolation: '1'` on shared hosts. See [`docs/physical-devices.md`](physical-devices.md).
- **Replay Divergence:** Follow [`docs/failure-investigation.md`](failure-investigation.md) to capture full state evidence and reproduce the failing prefix deterministically.
