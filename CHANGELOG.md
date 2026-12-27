# Changelog

All notable changes to `ui-test-actions` are documented in this file.

## [v5.9.2] - 2026-12-27

Android scroll reliability fix for `element.scroll_into_view(direction="auto")` reversing upward from bottom overscroll boundaries on Compose `LazyColumn` and Android 12+ stretch-overscroll containers (`#190`).

### Fixed
- **Android daemon swipe checkpoints & velocity zeroing (`mobile_a11y/DaemonInstrumentation.java`, `#190`):**
  - Synchronized the first `ACTION_MOVE`, periodic checkpoint moves (`syncStride = max(2, steps / 4)`), and the final `ACTION_MOVE` in `handleSwipe()`, `handlePath()`, and `handleMulti()` (with synchronous retry if an async intermediate move is rejected), eliminating dropped/coalesced moves under SwiftShader emulator load without reintroducing full-sync latency stalls.
  - Emitted a stationary synchronous `ACTION_MOVE` at `(x2, y2)` after `endHoldMs` before `ACTION_UP` in `DaemonInstrumentation.java` (`handleSwipe`, `handlePath`) and fallback `TouchInjector.java` (`runPath`) so Android `View.VelocityTracker` and Jetpack Compose `VelocityTracker1D` reset fling velocity to `0 px/s` on controlled drags.
- **Controlled Android scroll drags, cache-fresh re-observation & overscroll reversal recovery (`automation_scroll.py`, `#190`):**
  - Passed `end_hold_ms: 80` on Android `_scroll_inside_bounds()` `pointer.drag` dispatches so controlled `element.scroll*` gestures never fling violently into bottom overscroll stretch animations.
  - Enforced `force_refresh=True` on all post-scroll `observe_live_tree()` calls in `scroll_into_view()` and `scroll_to_boundary()`, extended the unchanged-tree settle recheck to mobile touch scrolls, added a `350 ms` overscroll spring-settle pause when `direction="auto"` reverses direction at a boundary, and added one bounded recovery retry if the very first reversed drag is absorbed by lingering overscroll momentum.
- **Live Android API 35 emulator verification (`verification/verify_android_daemon_text_153.py`):**
  - Added an end-to-end live Android API 35 test reproducing unmounted off-screen targets above the viewport (`View.INVISIBLE` when scrolled down, asserted absent from accessibility tree at the bottom) and verifying `element.scroll_into_view(direction="auto")` reverses upward from the bottom overscroll boundary.

## [v5.9.1] - 2026-12-26

Post-closure deep-audit hardening release resolving 5 cross-platform issues across iOS, Android, Desktop/Core, HTTP control plane, SDKs, CI security, and documentation (`#183`–`#187`).

### iOS (`ios_x86sim.py`, `ios_axe.py`, `ios_physical_driver.py`, `ios_xctest.py`, `ios_sim_bridge.py`, `ios_native_ax.py`, `ios_native_driver.py`)
- **Pre-delivery retry, keyboard dismissal, & physical iOS lifecycle hardening (`#183`):**
  - Tightened `ios_x86sim.py` `_classify_tap_error()` (anchored quoted-label stripping & `--after none` guard) and moved `_native_secure_field` inside the retry `try` block in `_no_read_retry()`.
  - Hardened `ios_axe.py` `dismiss_keyboard()` to prefer explicit keyboard/key nodes inside the keyboard frame and never tap app-owned sheet/action buttons behind the keyboard.
  - Fixed `ios_physical_driver.py` `CancelledError` cleanup in `aopen()`, serialized `recover()`/`close()`, and closed leaks in `ios_xctest.py`, `ios_sim_bridge.py`, `ios_native_ax.py`, and `ios_native_driver.py`.

### Android & Remote ADB Relay (`mobile_driver.py`, `android_daemon.py`, `adb_wire.py`, `remote_device.py`, `android_phone_relay/`)
- **Daemon & relay reliability, non-replaying mutations & Kotlin cleanup (`#184`):**
  - Prevented `MobileDriver.shell()` from replaying mutating `am broadcast` / `TouchInjector` commands on `AdbWireInterrupted`, guarded `invalidate_a11y_cache()` on mock/partial drivers, and hardened `adb_wire.py` / `android_daemon.py` lifecycle teardown.
  - Fixed `RemoteAdbRelayClient` / `RemoteAdbRelayBroker` frame ordering (`FRAME_DATA` before `FRAME_CLOSE`), `t_writer` cleanup on `FRAME_OPEN_OK` errors, stale `_peer_connected_evt`, and `stop()` locking.
  - Fixed Kotlin `WebSocketAdbBridge.kt`, `RelayService.kt`, and `MdnsPortDiscovery.kt` coroutine/socket cleanup races.

### Desktop & Core Engine (`automation.py`, `automation_targeting.py`, `automation_alerts.py`, `desktop_driver.py`, `desktop_windows.py`, `desktop_macos.py`, `windows_jab.py`)
- **Targeting, CRLF normalization, JAB hints & desktop worker cleanup (`#185`):**
  - Preserved `label`, `accessibility_id`, and `owner_app` in `automation_targeting.py` fast-path matching, normalized CRLF on `norm_value` in `automation.py`, and forwarded `jab_hint` in `_format_snapshot_output`.
  - Hardened Windows JAB / UIA, macOS AX, and Linux desktop worker cleanup and alert handling.

### Control Plane, SDKs, CLI & Live View (`session_http.py`, `dashboard.py`, `agent.py`, `session.py`, `session_group.py`, `transports.py`, `ui_sdk.py`, `mcp_server.py`, `ui.py`, `live.py`)
- **HTTP framing, non-replaying timeouts & resource hygiene (`#186`):**
  - Enforced a 4,096-byte `Content-Length` cap (`413 request_too_large`) on `POST /v1/takeover/start` and `POST /v1/takeover/release`, and added graceful `SHUT_WR` + bounded unread-body drain on closed POST replies to prevent Windows Winsock `WinError 10053` TCP resets.
  - Fixed HTTP/1.1 keep-alive stream desync in `dashboard.py` by closing connections on pre-body rejections and unread-body POST errors.
  - Prevented `_DirectOpener.request_direct()` in `agent.py` from catching `TimeoutError` via `OSError` and silently replaying timed-out requests; added `wait_ms`, `wait_idle_ms`, and `drain_timeout_ms` scaling to `Client.command_timeout()` and `Client.takeover_start()`.
  - Guarded `GITHUB_STEP_SUMMARY` in `session.py`, isolated per-seat `GITHUB_STEP_SUMMARY` and forced ephemeral `UI_TEST_ORIGIN_PORT` in `session_group.py`, and used `or` fallbacks for empty numeric env vars in `session.py` / `transports.py`.
  - Added `SessionGroup.close()` / context manager (wired into `MCP.close()`, `ui.py`, and `dashboard.py`), added `timeout_ms` to `LiveUI.alert_accept` / `alert_deny` / `alert_dismiss`, and rejected JSON booleans in `live.py` WebSocket `ack` / `edge` / `fps` control frames.

### CI Security, DarwinKit `v1.2.5` Pin & Documentation Parity (`#187`)
- Enabled automated post-merge `main` 4-job Linux + Windows regression CI in `.github/workflows/linux-android-regressions.yml`.
- Pinned `actions/setup-java`, `gradle/actions/setup-gradle`, and `actions/download-artifact` to full commit SHAs in `.github/workflows/build-phone-relay-apk.yml`, scoped `contents: write` strictly to the `publish-release` job, added `remote_device.py` to PR path triggers, and derived the release APK filename from `publish_release_tag`.
- Synced `#173` module and asset path filters across `tests.yml` and `live-view*.yml`, scoped `push:` triggers to `branches: [main]`, and bumped `pymobiledevice3==11.69.1` in `qualify-ios-connectivity.yml`.
- Updated `skills/ui-test-actions-ci-sessions/` from renamed `ios-linux/ios-on-linux` to **`ios-linux/darwinkit`** pinned at **`v1.2.5`** (`d2a54a0b2b9c3f6f09b22bc6617dc8d45e6e9a79`), fixed the invalid selector JSON example in `docs/automation.md`, refreshed `docs/architecture.md` and `docs/live-view.md` (including serialized remote physical iOS live view, WebSocket `/v2/live/ws`, `tiles=1`, and `codec=webp`), and updated stale pins across `examples/`, `SECURITY.md`, and docs.

## [v5.9.0] - 2026-12-25

Major reliability, performance, and architecture release resolving 13 issues across Android, iOS `x86Sim`, Linux/Windows/macOS desktop, Remote ADB Relay, TypeScript SDK, HTTP control plane, and core modularization (`#167`–`#174`, `#176`–`#180`).

### Architecture & Modularization
- **Core monolith decomposition behind backwards-compatible facades (`#173`):**
  - Decomposed `mobile_driver.py` (`3,179 → 1,887` lines) via `android_tree.py` and `android_daemon.py`; `desktop_driver.py` (`3,302 → 1,123` lines) via `desktop_windows.py` and `desktop_macos.py`; `automation.py` (`3,588 → 1,423` lines) via `automation_targeting.py`, `automation_scroll.py`, `automation_alerts.py`, and `automation_visual.py`; and `session.py` (`1,728 → 532` lines) via `session_desktop.py` and `session_http.py`.
  - Reduced facade footprint by **57.9%** (`11,797 → 4,965` lines) while preserving 100% public import/patch parity and bit-for-bit identical golden `semantic_sha256` snapshot determinism (`active_fd_delta = 0`).

### Android (`mobile_driver.py`, `android_daemon.py`, `mobile_a11y/DaemonInstrumentation.java`, `mobile_touch/TouchInjector.java`)
- **Daemon gestures, lazy TouchInjector & `wait_ready`/`resource_id` hardening (`#167`):**
  - Added smooth `pointer.path` gesture dispatch (`TOOL_TYPE_FINGER`) inside `DaemonInstrumentation.java` / `TouchInjector.java`, multi-key modifier chord support, lazy `TouchInjector` startup, and hardened `app.wait_ready` and `resource_id` targeting.
- **Duplicate-`resource_id` IME `adjustPan` disambiguation (`#174`):**
  - Gated upward `adjustPan` bounds-shift tolerance in `DaemonInstrumentation.handleSetText()` on `isImeVisible(ua) && !hasOtherRidNodeAtTarget(...)` across both focus acquisition and post-write verification so stacked sibling inputs sharing a `resource_id` never overwrite an adjacent field.
- **Dead-daemon restart cleanup (`#177`):**
  - Hardened `AndroidAccessibilityDaemon._restart_dead_daemon_locked()` to disconnect, terminate/wait/kill failed `am instrument` subprocesses, clear `self.proc = None`, and remove leaked `adb forward` tunnels whenever a restart times out or exits early.

### iOS `x86Sim` (`ios_x86sim.py`)
- **Faster `text.insert` via `--after none` (`#168`):**
  - Eliminated redundant post-type accessibility snapshot round-trips during `x86sim` `text.insert` by passing `--after none` consistently.
- **Safe `tap` pre-delivery error classification & recovery (`#176`):**
  - Added `_classify_tap_error()` (secret-safe, quoted-label spoof-resistant mapping of `darwinkit v1.2.1` `ax.rs` diagnostics, requiring `--after none` for `tap_snapshot_unavailable`) and bounded `_tap_ref_with_recovery()` (`TAP_PRE_DELIVERY_RETRIES = 2`) in `try_semantic_click()`.
  - Recovers transient `@ref` shifts immediately after `text.replace` by re-snapshotting and uniquely re-resolving `(owner_app, accessibility_id)`, cleanly translating vanished/ambiguous elements to `409 stale_snapshot` and covered/offscreen/disabled/locked/backgrounded targets to `422 element_not_actionable` instead of opaque `HTTP 503 backend_failed`, while staying strictly fail-closed on non-pre-delivery errors.

### Desktop — Linux, Windows & macOS (`desktop_driver.py`, `desktop_macos.py`, `desktop_windows.py`)
- **macOS AX IPC reduction, Windows JAB pumping/semantic clicks & persistent reader (`#169`):**
  - Eliminated N+1 `AXSheet` Mach IPC scans in `MacAccessibility.windows()` and foreground probing, hardened Windows Java Access Bridge (`JAB`) message pumping and semantic `jab_action` clicks (live-verified on `windows-2025` Swing JVM), and optimized persistent worker line reading.
- **Worker teardown, X11 paste FD cleanup & macOS `CFHash==0` collision fix (`#180`):**
  - Hardened `DesktopDriver.close()` to catch `(OSError, ValueError)` on closed `proc.stdin` and guarantee `_reap_worker(proc)` in `finally:`, closed `proc.stdin` in `finally:` of `_linux_x11_paste_once()`, and moved `MacAccessibility._element_seen()` fallback `id()` tracking to sentinel `None` so it never collides with `CFHash(ptr) == 0`.

### Automation, HTTP Control Plane, Relay, TypeScript SDK & CI
- **Alert polling, disabled-button validation & toggle safety (`automation_alerts.py`, `automation_targeting.py`, `#178`):**
  - Honored `timeout_ms` polling in `Automation.handle_alert()`, checked `enabled` on explicit `label` matches (returning `422 element_not_actionable` if only disabled matches exist), and replaced unchecked `node[key]` with `node.get(key)` in `toggle_element()` `native_source` verification.
- **HTTP/1.1 keep-alive & WebSocket auth ordering (`session_http.py`, `#179`):**
  - Prevented HTTP/1.1 keep-alive stream desync by closing connections whenever `POST /v1/input` or `POST /v2/live/ws-ticket` leaves request bytes unread, and enforced authentication checks on `GET /v2/live/ws` before query validation (`401 Unauthorized` before `400 invalid_arguments`).
- **Remote ADB Relay, TypeScript SDK & CI hygiene (`remote_device.py`, `sdk/typescript/index.ts`, `#170`, `#171`, `#172`):**
  - Hardened `RemoteAdbRelayServer` / `RemoteAdbRelayClient` (non-blocking unauthenticated `FRAME_AUTH_DENY` outside `_peer_write_lock`, safe reconnect `_peer_writer` promotion after `FRAME_AUTH_OK`), scaled TypeScript SDK command timeouts for wait/settle/stable params, and enforced zero `ResourceWarning` / `Exception ignored` gates across Linux + Windows CI.

## [v5.8.3] - 2026-12-25

Reliability and diagnostics fix for intermittent `HTTP 503 backend_failed: x86Sim type failed (CalledProcessError)` on Linux iOS `x86Sim` with `darwinkit v1.2.0` (#165).

### Fixed
- **iOS `x86Sim` `type` safe error classification & pre-delivery recovery (`ios_x86sim.py`, #165):**
  - Added `_classify_type_error()` mapping all `darwinkit v1.2.0` (`axact.rs`) and legacy `x86sim type` CLI diagnostics to fixed, secret-safe ASCII `(backend_reason, pre_delivery)` pairs — surfacing `returncode`, `backend_reason`, and `pre_delivery` in `CommandError.details` and human-readable error messages (`rc=…, reason=…`) without ever reflecting raw CLI stderr or typed secrets.
  - Added bounded pre-delivery-only recovery (`TYPE_PRE_DELIVERY_RETRIES = 2`) in `replace_text()`, `secure_entry()`, and `text.insert` (`software` / `software-targeted`): on strictly pre-delivery failures (`target_changed`, `focus_ref_missing`, `focus_incomplete_tree`, `focus_binding_miss`, `missing_target_focus_reply`, `target_ownership_unavailable`, `receiver_bind_failed`, `covered_by_keyboard`, and `foreground_snapshot_unavailable` when `--after none` is passed) re-snapshots and re-resolves the **same verified field identity (`app`, `pid`, `oid`)**, scrolls the field clear of the iOS software keyboard when `x86sim`'s `!covered` guard rejects a keyboard-covered field (`_scroll_field_clear_of_keyboard()`), re-verifies native focus/privacy via `_native_focus()` in `replace_text()`/`secure_entry()` and plain focus via `_focused_plain_text()` in `text.insert`, and retries cleanly.
  - Strictly fail-closed on post-delivery / outcome-unknown / privacy-unconfirmed / unrecognized errors (`protected_delivery_unconfirmed`, `delivery_outcome_unknown`, `key_delivery_failed`, `input_privacy_unconfirmed`, unknown stderr): never retried and marked `retryable: false`.

## [v5.8.2] - 2026-12-25

Reliability fix for stale byte-identical screenshots on Linux iOS `x86Sim` after UI transitions and native UIKit `UIMenu` dismissal (#163).

### Fixed
- **iOS `x86Sim` stale framebuffer flush & UI transition tracking (`automation.py`, `ios_x86sim.py`, #163):**
  - Declared `X86Sim.stale_frame_flush_ms = 2000` alongside `framebuffer_flush_lag_ms = 650` so `Automation.capture_stable_screenshot()` detects when `simfb` (`lazy_hold` / Lavapipe compositing) returns a byte-identical copy of `latest_screenshot` after a UI mutation or accessibility-tree change, and keeps polling within a bounded grace window (`min(stale_frame_flush_ms, timeout_ms * 0.65)`) until the fresh frame lands and stabilizes (for both `wait_stable_ms > 0` and `wait_stable_ms == 0`), while exiting cleanly with `stable: true` on genuine no-op screens and adding zero overhead on non-lagging drivers or already-fresh frames.
  - Treated transitions off a stale prior frame as an explicit frame change in `capture_stable_screenshot()` (re-settling even when localized UI diffs stay below the downscaled `64×64` mean threshold) and skipped redundant Pillow decode/resize when consecutive raw PNGs are byte-identical.
  - Centralized `_mark_ui_transition()` across `dispatch_top_level()`, `click_element()` (`try_semantic_click` fast-paths), `toggle_element()` (`try_semantic_toggle` / `try_semantic_click` fast-paths), `_scoped_text()`, `element.wait`, and live `tree.snapshot` structural fingerprint changes (secret-safe: excludes password values) so client-side wait loops and semantic actions are always visible to framebuffer flush guards.

## [v5.8.1] - 2026-12-25

Reliability fix for intermittent cold-boot Android `HTTP 503 action_outcome_unknown` on the first mutating input against healthy Android API 35 KVM + Lavapipe emulators (#161).

### Fixed
- **Android `AndroidAccessibilityDaemon` pre-flight liveness, cold-boot timeouts & structured diagnostics (`mobile_driver.py`, `mobile_a11y/DaemonInstrumentation.java`, #161):**
  - Added pre-flight liveness checks (`_preflight_mutating_socket_locked()`, `_is_socket_stale()`, `IDLE_PING_S = 5.0` sub-millisecond `ping`, and `_ensure_adb_forward_locked()`) strictly **before** sending non-idempotent `tap`/`swipe`/`key` commands, recovering dead processes, peer-closed TCP sockets, and dropped `adb forward` tunnels cleanly without risking double-taps or false `HTTP 503 action_outcome_unknown`.
  - Warmed up `UiAutomation` / `WindowManager` binder state via a `windows` probe after `ping` during `AndroidAccessibilityDaemon.start()` (with a 15 s cold-boot startup budget).
  - Raised `tap()` (`>= 12 s`), `swipe()` (`>= 12 s`), and `key()` (`>= 10 s`) socket timeouts above Android `InputManagerService`'s synchronous `INJECTION_TIMEOUT_MILLIS` (`5 s × 2` events = `10 s`) so cold-boot Lavapipe UI stalls no longer trigger premature client-side socket timeouts.
  - Replaced opaque `action_outcome_unknown` `from None` errors with structured, secret-free diagnostic `details` (`operation`, `error_type`, `reason`, `timeout_s`, `elapsed_ms`, `daemon_alive`, `daemon_rc`) plus a stderr log line.
  - Wrapped `DaemonInstrumentation.handleClient()` command dispatch in `try / catch (Throwable)` so unexpected runtime exceptions return a clean JSON `{"ok":false,"error":"internal_<Class>"}` reply over the live socket instead of dropping the connection.
  - Fixed `DaemonInstrumentation.collectWindows()` window deduplication when Android assigns window ID `0` (`activeWinId >= 0`, plus `activeRoot.equals(entry.root)` and `UNDEFINED_WINDOW_ID` checks) so the active window is never traversed twice.

## [v5.8.0] - 2026-12-25

Cross-platform architecture, concurrency, reliability, and performance wave across the core snapshot/settling engine, transport/live-view/MCP control plane, Linux/Windows/macOS desktop drivers, Android daemon/ADB/IME/remote-relay stack, and iOS (`x86Sim`, `ios_native_driver`, `ios_xctest`, `ios_physical_driver`, `ios_axe`) — preserving 100% golden snapshot determinism (`semantic_sha256`).

### Core Engine, Snapshots & Settling
- **Isolated internal live-tree probes & fast ref/diff paths (`automation.py`, `snapshot_engine.py`, `semantics.py`):**
  - Added `Automation.observe_live_tree()` (`_record_history=False`) across internal probes (`_settle_ui`, `_resolve_target_node`, `find_element`, `toggle_element`, `adjust_element`, `scroll_into_view`, `scroll_to_boundary`, `capture_stable_screenshot`, etc.) so internal polling never churns `SnapshotHistory` or clears `expired_ref_frame`, while keeping full/compact/summary `tree.snapshot` history and `drag_element` dual-resolution consistent.
  - Added `refs_only=True` on `build_compact_snapshot()` (1.16× faster on 3,000 nodes) and opt-in `include_compact=False` on `diff_snapshots()` (1.20× faster on 3,000 nodes), iterative O(N) memoized Compose label folding, non-negative `counts["unchanged"]`, and cheap-predicate-first ordering in `semantics.match_node()`.
  - Cut `scroll_to_boundary()` from 2× to 1× tree walks per step, cached `_snapshot_index()` on `Automation`, and hardened `Automation._state_lock` (`RLock`) + `SnapshotHistory._lock` around ledger/step-ledger/status concurrency, ledger payload pruning past `CACHE_SIZE=64`, and batch `stop_on_error` `"skipped"` step states.
- **Deterministic settling (`settling.py`):**
  - Fixed `mode="target"` to skip Phase 1 `native_idle` and never fall through to general `"quiet"` before the target stabilizes, added `"has_child"` to `_RELATIONAL_SELECTOR_KEYS`, capped stale `native_idle` `quiet_ms` via `after_action_at`, and removed global `idx` from `_node_identity_key()` so dynamic toasts/banners no longer defeat volatile-widget quarantine.

### Transport, Live View, MCP & Tooling
- **Live View WebSocket & HTTP security/reliability (`live.py`, `session.py`):**
  - Added `decode_frame_header()` (zero payload copy), lazy JPEG delta encoding in `Frame.delta_for()`, direct `ImageChops.difference().getbbox()` comparison, exact `unacked_seqs` deque tracking, separate 5s write / 1s read timeouts, and `SSLSocket.pending() > 0` check before `select()` (fixing `wss://` TLS stalls).
  - Hardened `/v2/live/ws` to authenticate (or peek ticket validity via `has_ws_ticket()`) before disclosing session mismatch (`409`) or expiry (`410`), validate headers and `live.validate()` before consuming single-use tickets, and never write raw HTTP error payloads after `101 Switching Protocols`.
- **Client, MCP, SDK, Workflow & Tunnel (`agent.py`, `mcp_server.py`, `ui_sdk.py`, `diagnose.py`, `workflow.py`, `session_group.py`, `tunnel.py`):**
  - Added 20s `IDLE_TTL_S` eviction to `_KeepAlivePool`, accounted for settle/stable wait params in `Client.command_timeout()`, and honored `timeout_ms` in `Client.batch()`.
  - Upgraded `MCP.serve()` to a bounded, starvation-free per-device sequential drain queue (`ThreadPoolExecutor` across independent devices, strict FIFO per device, drained serialization for global `ui_coordinate` calls) and added `_safe_mcp_client_error()` exposing only allowlisted safe recovery metadata.
  - Added `ref`/`index`/`id`/`snapshot_id` parity to `LiveUI.wait()` and `assert_element()`, cached per-seat `LiveUI` instances, added fast `busy_wait=0` reads and `health`/`windows`/`alert` artifacts in `diagnose.py`, cached PNG display dimensions across `workflow.py` steps, made `session_group._write_private_file()` atomic (`0o600`), and added SHA-256-verified `cloudflared` binary caching in `tunnel.py`.

### Desktop (Linux, Windows, macOS)
- **Standalone Linux AT-SPI2 worker & X11 safety (`desktop_linux_atspi.py`, `desktop_driver.py`, `x11_native.py`):**
  - Extracted standalone `desktop_linux_atspi.py` (~8× smaller worker parse footprint, full backwards-compatible re-exports in `desktop_driver.py`), deduplicated D-Bus RPCs (`getRole` + `Atspi.role_get_name`, skip empty `getText`, single root `getState`), added per-app/per-window exception isolation, preserved same-app `STATE_SHOWING` popups after active windows, fixed empty `clipboard_read()`, and hardened worker pipe cleanup.
  - Installed a strongly-referenced non-fatal `XSetErrorHandler` in `x11_native.py` preventing `_XDefaultError -> exit(1)` on XShm failures and guarded empty library names in `_load_cdll()`.
- **Windows & macOS desktop hardening (`desktop_driver.py`, `win32_capture.py`, `macos_tcc.py`):**
  - Fixed Windows `UitaTreeWalker` `ChildCache` update so `Toggle`/`SelectionItem`/`ExpandCollapse`/`Window` patterns are never clobbered, switched `win32_capture.py` to private `WinDLL` handles, made Windows JAB initialization lazy, and wrapped `macos_tcc.find_alerts()` in `objc.autorelease_pool()` with bounded `AXUIElementSetMessagingTimeout`.

### Android, ADB Wire, Remote Relay & Isolation
- **Android daemon & driver (`mobile_a11y/DaemonInstrumentation.java`, `mobile_driver.py`, `mobile.py`, `adb_wire.py`, `mobile_ime/SessionIme.java`, `mobile_touch/TouchInjector.java`):**
  - Serialized `AndroidAccessibilityDaemon` socket I/O with `_io_lock`, raised frame cap to 32 MiB, eliminated `am instrument` stdout pipe deadlocks, preserved healthy sockets on clean `{"ok":false}` JSON rejections, added bounded 1× dead-daemon recovery for read-only ops, and added fast `windows` RPC, `scope=active` filtering, and multi-key `mods=` chords.
  - Switched `handleSwipe` intermediate `ACTION_MOVE` events to `sync=false`, deduplicated `collectWindows()` in-place (with Compose `AlertDialog` visibility recovery even under `hidden=0`), eliminated 100 KB `.replace()` cache copies and 8-thread `readPool` contention, guarded non-finite `RangeInfo` floats, cached screen dimensions across `pointer.scroll`, and replaced heavy `android_metrics()` in `_android_app_status()` with lightweight PID lookup.
  - Enforced total wall-clock deadlines and required `shell,v2` exit packets (`pkt_id == 3`) in `adb_wire.py`, prevented `Android.pointer()` from replaying timed-out or failed wire taps via CLI while keeping `UI_TEST_ADB_WIRE=0` CLI fallback intact, hardened `SessionIme` clipboard/composing text handling, and set `TOOL_TYPE_FINGER` + 2-point guard in `TouchInjector`.
- **Remote relay & device isolation (`remote_device.py`, `device_isolation.py`):**
  - Accelerated `_xor_mask()` by **15.3×** on 1 MiB payloads (`89.2 ms → 5.85 ms`), fixed RFC 6455 §5.4 control frames inside fragmented messages, added WS Ping keepalives and `Sec-WebSocket-Accept` validation, scrubbed JSON-quoted secrets in `redact_remote_secrets()`, short-circuited own-PID liveness checks, and eliminated redundant `fsync` writes during read-only `DeviceLockStore.inspect()`.

### iOS (`x86Sim`, Physical RSD/XCTest, AXe) & Test Suite
- **Linux `x86Sim` (`ios_x86sim.py`):**
  - Fixed deterministic post-rotation `503` while preserving `capture_size = None` (clicks work immediately via `self.viewport`; pixel-scaled gestures lazily call `capture()`), required both orientation axis and viewport aspect in `_wait_orientation_settled()`, suppressed nested 3× retry amplification inside deadline poll loops, applied `#124` timeout floors in `_move_app()`/`_restart()`, and added `(app, pid, oid)` ref-shift fallback in `replace_text()` and `secure_entry()`.
- **Physical iOS, XCTest & AXe (`ios_native_driver.py`, `ios_xctest.py`, `ios_physical_driver.py`, `ios_axe.py`):**
  - Fixed `RsdLoopbackForwarder._handle_client` `finally:` so `local_writer.close()` always runs synchronously even when cancelled (`close()` `2,003 ms → < 2 ms` with **0 `ResourceWarning`s**), closed `XCTestClient` on `IosXCTestDriver.close()`, replaced `XCTestRunnerProcess` undrained stdout pipe with a temp file, cancelled timed-out futures and self-healed broken `_hid` sessions in `RemotePhysicalIosDriver`, reused `DeviceInfo` during terminate exit polling, and ported `#158` keyboard-scoped case-insensitive `dismiss_keyboard()` + redundant-`observe()` elimination to `ios_axe.py`.
- **Unit suite & CI (`tests/test_v58_improvements.py`, `.github/workflows/linux-android-regressions.yml`):**
  - Replaced real-time busy-spins with virtual clocks and tightened test HTTP server `poll_interval`, cutting full unit suite runtime by ~37% (`~115 s → 72.4 s`, 890 tests, 0 `ResourceWarning`s), and expanded strictly-Linux CI verification across unit suite, Android Java compilation, synthetic `x86Sim`, live Linux Desktop (Swing JAW + GTK3), and live Android API 35 emulator.

## [v5.7.4] - 2026-12-24

Reliability fixes for Android `DaemonInstrumentation` text entry (#153), Linux X11 keyboard chord/clipboard synchronization (#154), Linux persistent AT-SPI2 `--atspi-serve` tree freshness (#155, #156), and Linux `x86sim` iOS keyboard dismissal and focus polling (#158, #159).

### Fixed
- **Android `DaemonInstrumentation.handleSetText()` target verification, focus polling & Compose bounds read-back (`mobile_a11y/DaemonInstrumentation.java`, `mobile_driver.py`, `automation.py`, #153):**
  - Propagated target `_target_bounds` (via opt-in `accepts_text_target_bounds` on `MobileDriver`) alongside `_target_resource_id` across `_scoped_text()` (including `text.clear`) and `set_element_value()`.
  - Extended `handleSetText()` with backwards-compatible `rid=`, `bounds=`, `wait_ms=`, and `verify=` parameters: clears the accessibility cache (`clearAccessibilityCache(ua)`) and calls `refresh()` before reading `FOCUS_INPUT`, polls briefly (`wait_ms=600` ms) for async focus transfer across Jetpack Compose virtual nodes, validates the focused node against the target before mutating, and verifies post-`ACTION_SET_TEXT` read-back (returning `focus_target_mismatch` / `set_text_not_reflected` so `MobileDriver` automatically falls back to `AndroidIme`).
  - Added bounds-based read-back verification in `MobileDriver` when `resource_id` is absent (with masked bullet handling for unmarked secure fields), and preferred `AndroidIme`'s `InputConnection` for sensitive Android password fields when installed.
- **Linux X11 `X11Session.press_keys()` synchronization & `_linux_x11_paste_once()` ownership race (`x11_native.py`, `desktop_driver.py`, #154):**
  - Added `XSync(display, 0)` and configurable inter-event pacing (`UI_TEST_X11_KEY_DELAY_MS`, default `12` ms) between `XTestFakeKeyEvent` presses/releases in `X11Session.press_keys()`, cleared stuck `Shift`/`Control`/`Alt`/`Super` modifiers via `XQueryPointer` (preserving CapsLock/NumLock), and added `UI_TEST_X11_NATIVE_KEYS=0` opt-out.
  - Added `X11Session.selection_owner("CLIPBOARD")` (`XGetSelectionOwner`) so `_linux_x11_paste_once()` waits for `xclip -loops 1` to acquire `CLIPBOARD` ownership before sending `Ctrl+V`.
- **Linux AT-SPI2 persistent `--atspi-serve` stale tree/state freeze (`desktop_driver.py`, #155, #156):**
  - Stopped enabling `Atspi.Cache.ALL` inside the persistent `--atspi-serve` worker (which has no GLib `MainLoop` for D-Bus cache invalidations): persistent mode now defaults to `"default"` (leaving libatspi's default cache mask untouched, avoiding both `Atspi.Cache.ALL` stale-tree freezes and `Atspi.Cache.NONE` D-Bus timeout storms under `libatk-wrapper-java`, and skipping `_atspi_interfaces()` unless `cache_mode == "all"`), while preserving `Atspi.Cache.ALL` bulk caching for one-shot `--atspi` calls.
  - Added `UI_TEST_LINUX_ATSPI_CACHE` (`auto` / `default` / `none` / `all`) and `UI_TEST_LINUX_ATSPI_WORKER=0` controls.
- **Linux `x86sim` `keyboard.dismiss` non-keyboard tap & lowercase `"return"` (`ios_x86sim.py`, #158):**
  - Restricted `_dismiss_keyboard()` strictly to keyboard elements (`_is_keyboard_element`) or explicit input-accessory toolbar buttons directly atop `kb_bounds` (`Done` / `Hide keyboard` / `Dismiss keyboard`), preventing taps on app modal `"Dismiss"` or top-bar `"Search"` buttons, and matched key labels case-insensitively (handling iOS 26's lowercase `"return"`).
- **Linux `x86sim` `text.insert` focus race (`ios_x86sim.py`, #159):**
  - Added bounded polling (`TEXT_FOCUS_WAIT_S=1.5` at 100 ms intervals) in `_focused_plain_text()` when no text field is focused yet after `_scoped_text()`'s tap, while failing immediately (`422`) when a focused field is secure or occluded.

## [v5.7.3] - 2026-12-21

Reliability fixes for remote and USB physical iOS IPA installation over slow WAN/Tailscale links (#151) and pre-install app launch/termination handling on physical iPhones.

### Fixed
- **Remote physical iOS AFC-first IPA staging (`ios_physical_driver.py`, #151):**
  - Refactored `RemotePhysicalIosDriver._async_install_ipa()` to upload the signed `.ipa` to `/PublicStaging/pymobiledevice3` via `AfcService` **first** and close AFC before opening a fresh `InstallationProxyService` and calling `send_package("Install", {}, None, remote_path)`. This prevents iOS/RSD from dropping an idle `installation_proxy` stream during multi-minute WAN/Tailscale AFC uploads (`ConnectionTerminatedError` / `IncompleteReadError`).
  - Added a bounded 1× retry on transient stream drops (`ConnectionTerminatedError`, `IncompleteReadError`, `ConnectionError`) against the **already-staged** remote package (never repeating a multi-minute AFC upload, while failing fast on hard `AppInstallError` signing/verification errors).
  - Moved remote `/PublicStaging` cleanup into a best-effort `finally:` block on a fresh `AfcService` connection so a dropped cleanup stream can never fail a completed install or mask a real installation error.
- **Physical iPhone pre-install app launch & termination (`ios_physical_driver.py`, `mobile_driver.py`, `action.yml`):**
  - Updated `RemotePhysicalIosDriver`'s default `auto_launch=None` (`ios-auto-launch: auto`) to stay **`False`** whenever `target_bundle_id` is also configured in `app_installs`, so `start()` never launches the old build onto the iPhone screen right before `app.install` runs (explicit `auto_launch=True` / `ios-auto-launch: '1'` still forces launch).
  - Hardened `_async_terminate_app()` to always query DVT `ProcessControl.process_identifier_for_bundle_identifier()` and `DeviceInfo.proclist()` (even when a stale `active_pid` is set), kill all discovered PIDs (falling back to `SIGKILL`), and poll until process exit is confirmed.
  - Re-runs pre-install termination immediately after AFC upload finishes and right before `InstallationProxyService` invokes `installd`, preventing installs from stalling if the app was open or reopened during a slow WAN upload.
  - Updated local USB physical iOS `MobileDriver._install()` to terminate any running instance via `ios_physical_terminate()` before invoking `xcrun devicectl device install app`.

## [v5.7.2] - 2026-12-19

Reliability fixes for `launch_app()` readiness timeout handling (#148) and Linux `x86sim` text entry when the iOS soft keyboard covers a focused field (#149).

### Fixed
- **`launch_app()` readiness timeout handling (`session.py`, #148):**
  - Wrapped `subprocess.run(..., timeout=remaining)` in `launch_app()`'s `UI_TEST_READY` polling loop in `try / except subprocess.TimeoutExpired: break` and clamped post-failure sleep to `min(1.0, deadline - time.monotonic())`, raising a clean `RuntimeError(f"Application readiness check timed out after {timeout}s")` instead of leaking an uncaught `subprocess.TimeoutExpired` with a misleading sub-second `remaining` budget (such as slow PowerShell cold-starts on Windows runners).
- **Linux `x86sim` soft-keyboard-covered focused fields (`ios_x86sim.py`, #149):**
  - Added `_covered_only_by_keyboard()` and `_field_blocked()` so focused text/secure fields marked `covered: true` solely due to the active iOS soft keyboard (including QuickType/accessory headroom and iOS 17+ `com.apple.InputUI` / `UIRemoteKeyboardWindow` keyboards) remain writable via `text.insert`, `text.replace`, `text.clear`, `keyboard.press`, and `secure_entry` instead of failing with `HTTP 422 element_not_actionable`.
  - Preserved strict blocking for non-keyboard overlays (alerts, dialogs, popovers, external sheets, remote XPC pickers), unfocused/offscreen/OCR elements, and `_native_secure_field()` security detection so keyboard-covered password fields still reject plain `text.insert`.

## [v5.7.1] - 2026-12-19

Reliability fixes for remote physical iOS app installation and lifecycle control over Tailscale/WAN links (#145, #146).

### Fixed
- **Remote physical iOS `app.install` WAN timeout scaling (#145):**
  - Replaced the hardcoded `180 s` timeout on `RemotePhysicalIosDriver.execute("app.install")` (and hybrid runner installs) with `_install_timeout_s()`, scaling to **`600 s`** minimum (up to `1200 s` for very large IPAs) when `wan_tuning=True` so 40+ MiB IPAs uploaded over Tailscale/DERP do not abort during `installation_proxy` verification/extraction.
  - Added optional `timeout_s` (`30`–`1800`) to `app.install` in `contract.py` and honored `timeout_s` in `agent.Client.command_timeout()`.
- **Remote physical iOS `auto_launch`, pre-install termination & `.debug` process matching (#146):**
  - Added `auto_launch: bool | None = None` to `RemotePhysicalIosDriver` (and `ios-auto-launch` input on `action.yml`): `start()` now only auto-launches when `target_bundle_id` was explicitly requested (or `auto_launch=True`), preventing an old installed build from being brought to the foreground before `app.install`.
  - `execute("app.install")` now terminates any running instance of the target bundle before calling `InstallationProxyService.install_from_local`, avoiding `installd` `0%` stalls when replacing a live foreground app.
  - Replaced naive `bundle_id.rsplit(".", 1)[-1]` process matching in `_async_terminate_app` with `_match_proclist_pids()`, matching in priority order by `bundleIdentifier`, installed `Path` from `InstallationProxyService.lookup()`, `CFBundleExecutable` (extracted in `validate_ipa_archive()`), and non-generic bundle-ID segments (skipping suffixes like `.debug`, `.ios`, `.beta` so `me.parlor.ios.debug` matches `Parlor` and never `debugserver`).

## [v5.7.0] - 2026-12-18

Round 2 systems-level optimization campaign across Android wire transport & daemon, Linux AT-SPI2, Windows & macOS native screen capture, binary WebSocket live view with multi-tile dirty rects & WebP, iOS Simulator/XCTest runner, direct `http.client` pooling, `/v2/batch` snapshot reuse, settling/selector engines, and automated CI performance & IPC invariant gates.

### Added
- **Live View Binary WebSocket Push, Multi-Tile Dirty Rects & Opt-In WebP (`live.py`, `session.py`, `client.html`, `dashboard_assets/live.js`, `dashboard_assets/dashboard.js`):**
  - Pure-stdlib RFC 6455 binary WebSocket endpoint (`GET /v2/live/ws`) authenticated with single-use 15 s tickets minted via Bearer-protected `POST /v2/live/ws-ticket` (keeping raw session tokens out of URLs), using client ACK windowing (`WS_MAX_IN_FLIGHT = 2`) to eliminate frame queue buildup over high-RTT tunnels, with automatic fallback to HTTP long-poll (`/v2/live/frame`).
  - Disjoint multi-tile dirty-rect encoding (`kind: "tiles"`, `tiles=1`) coalescing an 8×8 grid into 2–12 TILE-aligned strips when a single union bounding box would exceed `DELTA_MAX_AREA`, plus opt-in WebP (`codec=webp`, `method=0`) when Pillow's WebP codec is available, and a zero-allocation `previous == small` static-screen fast path.
  - Verified end-to-end in headless Chrome across `ubuntu-24.04`, `windows-2025`, and `macos-15`.
- **Direct Android ADB Wire Protocol (`adb_wire.py`):**
  - Pure-stdlib TCP client speaking the ADB server wire protocol (`127.0.0.1:5037`, honoring `ADB_SERVER_SOCKET` and `ANDROID_ADB_SERVER_PORT`, opt-out via `UI_TEST_ADB_WIRE=0`) for `exec-out` and `shell,v2` — eliminating per-command `adb` CLI subprocess forks (**`0.113 ms`** p50 wire round-trip vs `0.916 ms` minimal subprocess fork, **8.1× faster**) with transparent fallback to the `adb` binary when server bootstrap/auth is needed.
- **Persistent Win32 Native Screen Capture (`win32_capture.py`, `session.py`):**
  - In-process `ctypes` Win32 `BitBlt(SRCCOPY | CAPTUREBLT)` into a reusable top-down 32-bit BGRX `CreateDIBSection` (automatically reallocating on resolution change, opt-out via `UI_TEST_WIN32_NATIVE_CAPTURE=0`, falling back transparently to `PIL.ImageGrab.grab()`).
- **Automated CI Performance & IPC Invariant Gates (`tests/test_performance_gates.py`, `tests/test_round2_systems_optimizations.py`):**
  - Deterministic call-count & import invariants (zero eager `urllib.request` load in `agent.py`, `/v2/batch` read-only tree reuse call count, AT-SPI2 interface query pruning) plus calibrated micro-benchmark regression budgets enforced across Ubuntu, Windows, and macOS CI.

### Performance (All Platforms)
- **Android In-Daemon Text & Screenshots (`mobile_a11y/DaemonInstrumentation.java`, `mobile_driver.py`, `mobile.py`):**
  - Added `set_text` (`ACTION_SET_TEXT`, Base64 UTF-8 payload, no text logged, automatic fallback to `AndroidIme`) and `screenshot` (`UiAutomation.takeScreenshot()` with optional on-device scaling and JPEG/PNG compression, automatic fallback to raw/PNG `screencap`) over the warm `TCP_NODELAY` daemon socket.
  - Real GitHub Actions `ubuntu-24.04` Android emulator benchmark (`v5.6.0` → `v5.7.0`): live frame age p50 **7.16× faster** (`111.7 ms` → `15.6 ms` with 1 viewer + commands; `133.4 ms` → `27.7 ms` with 4 viewers), Android command p50 **1.67× faster** (`149.8 ms` → `89.8 ms`), SessionGroup dashboard relay RTT p50 **1.89× faster** (`702.9 ms` → `371.7 ms`, `5.62` → `6.86 FPS`), and 4-viewer host CPU **-29.6%** (`1.35%` → `0.95%`).
- **Linux AT-SPI2 Bulk D-Bus Cache (`desktop_driver.py`):**
  - Enables `set_cache_mask(Atspi.Cache.ALL)` on the desktop root and prunes unneeded D-Bus `queryAction()` / `queryComponent()` / `queryText()` calls via `get_interfaces()`, checking visibility before `getExtents()`.
- **macOS Desktop Hardware-Scaled Capture (`session.py`):**
  - `Desktop.quartz_frame()` downscales Retina frames in CoreGraphics (`CGBitmapContextCreate` + `CGContextDrawImage`) before copying pixel bytes into Python, with `CGWindowListCreateImage` fallback for macOS 15+/26+. Real `macos-15` CI `measure`: single-viewer frame latency p50 **`18.7 ms` → `15.7 ms`** (`-16.0%`), command p50 **`2.4 ms` → `1.5 ms`** (`-37.5%`).
- **macOS iOS Simulator & On-Device `UitaXCTestRunner.swift` (`mobile_driver.py`, `ios_axe.py`, `ios_xctest/RunnerTests/UitaXCTestRunner.swift`):**
  - Caches the resolved `simctl` binary path (`xcrun --find simctl`, keyed by `DEVELOPER_DIR`, opt-out via `UI_TEST_SIMCTL_DIRECT=0`) to skip `xcrun` shim overhead.
  - Enabled `TCP_NODELAY` on `NWListener`, cached `XCUIApplication` proxies (`appCache`), wrapped `/snapshot` and `/screenshot` in `autoreleasepool`, switched scaled live screenshots to 8-bit standard range (`preferredRange = .standard`), combined snapshot serialization + node counting into a single pass, and avoided redundant ObjC property reads.
- **Direct `http.client`, `/v2/batch` Snapshot Reuse, Settling & Deep Sweep (`agent.py`, `automation.py`, `settling.py`, `semantics.py`, `dashboard.py`, `ios_native_driver.py`, `mcp_server.py`):**
  - Replaced `urllib.request.build_opener` hot path in `agent.py` with `_DirectOpener` over `_KeepAlivePool` (with lazy `NoRedirect` compatibility): **`agent.py` cold import 2.4× faster** (`7.80 ms` → `3.24 ms`, zero `urllib.request` import), loopback HTTP keep-alive **p95 `-38.4%`** (`0.518 ms` → `0.319 ms`).
  - `/v2/batch` reuses the active tree snapshot across consecutive read-only `element.find` / `element.assert` steps (invalidating immediately on any mutating step and re-checking live before failing an assertion): 5 consecutive batch reads **3.13× faster** (`161.76 ms` / 5 walks → `51.68 ms` / 1 walk).
  - Single-pass `settling._tree_map` (**1.63× faster**, `3.324 ms` → `2.043 ms` on 500 nodes) + non-relational `target` selector index skip + tighter `25 ms` native-idle poll; inlined `semantics.match_node` string checks (**1.46× faster**, `0.317 ms` → `0.217 ms`).
  - Enabled HTTP/1.1 keep-alive + `TCP_NODELAY` on `dashboard.py`, `TCP_NODELAY` + 256 KiB pump buffers on `RsdLoopbackForwarder`, and compact JSON on `mcp_server.py`.

### Fixed
- **Round 1 (`v5.6.0`) Re-Audit Hardening (`session.py`, `snapshot_engine.py`, `x11_native.py`):**
  - Closed `backend` handles (X11/Win32 capture sessions) cleanly on shutdown even when `backend is not driver`, and initialized `backend = None` before device-isolation reservation.
  - Added thread-safety locking (`_DIFF_INDEX_CACHE_LOCK`) and `(snapshot_id, len(nodes))` mutation guards to `snapshot_engine._DIFF_INDEX_CACHE`.
  - Cached X11 `keysym -> keycode` lookups per `X11Session` and guarded `AndroidAccessibilityDaemon` against replaying non-idempotent `set_text` on lost replies.

## [v5.6.0] - 2026-12-18

Multi-wave performance optimization campaign across all 5 OS platform drivers, physical iOS live capture, Android artifact caching, snapshot diffing, session-group orchestration, and CLI/SDK cold-start paths—with full defensive fallbacks and byte-identical semantic parity.

### Added
- **Remote Physical iOS Live View (`ios_physical_driver.py`, `ios_native_driver.py`):**
  - Implemented `RemotePhysicalIosDriver.live_capture()` with strict `exclusive: True` session-lock serialization (`min_interval: 0.5 s`, `duty: 0.25`) so live frames never contend with automation over `UserspaceRsdTunnel`.
  - In `hybrid` mode, fetches runner-scaled JPEGs over Keep-Alive (`~30–70 KB`). In `native` mode (or hybrid fallback), reuses a warm CoreDevice `ScreenCaptureService` handle and negotiates JPEG when supported (falling back cleanly to PNG).
- **In-Process Linux X11 Driver (`x11_native.py`):**
  - Added pure-stdlib `ctypes` bindings for `libX11` + `libXtst` (`XTestFakeMotionEvent`, `XTestFakeButtonEvent`, `XTestFakeKeyEvent`, `XQueryPointer`, `_NET_ACTIVE_WINDOW`) and `libXext` MIT-SHM (`XShmGetImage`), with automatic fallback to `xdotool` / `ImageGrab` when `DISPLAY` or X extensions are absent (and shifted punctuation keysyms delegated to `xdotool`).

### Performance (All Platforms)
- **macOS Accessibility (`desktop_driver.py`):** Batches per-node Mach IPC calls via `AXUIElementCopyMultipleAttributeValues` in `MacAccessibility.tree()` and `windows()` (reducing ~14–16 Mach IPC calls/node down to 1, filtering `kAXValueAXErrorType` sentinels, preserving secure-field redaction, and falling back to single-attribute reads on error).
- **Windows UIA (`desktop_driver.py`):** Added compiled C# 5.0 `UitaTreeWalker` inside the persistent worker using `System.Windows.Automation.CacheRequest` (`TreeScope.Element | TreeScope.Children`) and direct C# JSON serialization (preserving Win32/MSAA/`UitaMsaa` and task-dialog parity, invoked via `-ExecutionPolicy Bypass -File` temp scripts cleaned up on `close()` with automatic PowerShell fallback).
- **Physical iOS (`ios_native_driver.py`):** Reuses a warm `ScreenCaptureService` handle serialized under `asyncio.Lock` with transparent reconnect on XPC stream drop, plus pure-stdlib `jpeg_dimensions` / `image_dimensions` header parsing.
- **Android (`mobile.py`, `mobile_driver.py`):**
  - `Android.capture()` on local emulators grabs raw framebuffers via `adb exec-out screencap` and encodes PNG on the host with `compress_level=1` (skipping slow guest-side software zlib compression; falls back cleanly to `screencap -p` on physical devices or unexpected headers).
  - Caches compiled `AndroidAccessibilityDaemon` APK, `AndroidIme` APK, `AndroidTouch` DEX, and a reusable debug RSA keystore on disk keyed by source + Android SDK/build-tools SHA-256, and skips `adb install` for `AndroidAccessibilityDaemon` when the matching APK SHA-256 is already installed on-device.
- **Linux Desktop (`x11_native.py`, `desktop_driver.py`, `session.py`):**
  - Live `Xvfb` benchmarks: pointer move **352× faster** (`2.98 ms` → `0.008 ms`), cursor query **119× faster** (`3.35 ms` → `0.028 ms`), `1280×800` MIT-SHM frame grab **`0.58 ms/frame`**.
  - Real GitHub Actions `ubuntu-24.04` live-view benchmark: **47.7% lower capture CPU time** (`1,815.2 ms` → `949.8 ms` across 376 frames).
- **macOS iOS Simulator (`ios_axe.py`):** Streams `xcrun simctl io <udid> screenshot --type=... -` directly from stdout in `capture()` and `live_capture()` (eliminating temp-directory disk I/O with automatic temp-file fallback), plus tighter orientation-settlement polling.
- **Linux `x86sim` (`ios_x86sim.py`):** Uses `/dev/shm` tmpfs for transient screenshot files on Linux, caches `SIMULATOR_UDID`, and skips redundant `os.environ` copying when `X86SIM_OCR=0` is already set.
- **Snapshot diffing & JSON serialization (`snapshot_engine.py`, `automation.py`, `session.py`, `agent.py`):**
  - Single-pass `_index_for_diff_with_cmp`, C-comparable unchanged-node tuple skip, O(M + K) bucketed positional pairing, bounded LRU diff-index cache, shared cleaned label cache into `build_compact_snapshot`, and O(1) `SnapshotHistory.resolve_ref` — **4.36× faster** steady-state 1,200-node `diff_snapshots` (`75 ms` → `17.2 ms`) with byte-identical v4.5.4 SHA-256 golden parity.
  - Eliminated double `json.dumps()` serialization on `/v2` command responses by reusing the compact UTF-8 bytes computed for `RESPONSE_LIMIT` validation.
- **Cold-start, adaptive waits & session groups (`session.py`, `automation.py`, `session_group.py`, `ui.py`, `ui_sdk.py`, `agent.py`):**
  - `pip_install()` short-circuits via `importlib.metadata` when pinned package versions are already installed, installing only missing packages.
  - Replaced unconditional `150 ms` post-action sleeps in `element.toggle` and `element.adjust` with a `30 ms` fast check + `120 ms` fallback only when the UI has not yet updated.
  - Lazy CLI/SDK imports cut `import ui` cold-start p50 by **2.37×** (`97.5 ms` → `41.2 ms`).
  - `SessionGroupManager` polls all seats concurrently every `50 ms` (failing fast if any seat exits early) and drains/terminates seats concurrently within a single shared `stop_all()` grace window.

## [v5.5.0] - 2026-12-17

iOS on Linux (`ios-backend: x86sim`) input/rotation/scroll/keyboard/`resource_id` parity (#140, #142) and cross-platform performance optimizations across all desktop and mobile drivers.

### Added
- **x86Sim `pointer.scroll`, `device.rotate`, and `device.orientation` (#140):**
  - `pointer.scroll` is now advertised and maps `(dx, dy)` deltas to clamped pixel swipes on `x86sim` (matching macOS `AxeSimulator`).
  - `device.rotate` (`left` / `right`) and `device.orientation` (`portrait`, `portrait_upside_down`, `landscape`, `landscape_left`, `landscape_right`, `current`, `auto`) now dispatch through `x86sim rotate` / `x86sim orientation`, invalidate cached capture geometry, wait for orientation settlement, and sync viewport dimensions.
- **x86Sim `keyboard.press` Escape/navigation keys & `keyboard.visible` / `keyboard.dismiss` (#140, #142):**
  - `keyboard.press` supports case-insensitive `Escape`/`esc` (HID `41`), `Tab` (`43`), `Space` (`44`), arrow keys (`79`–`82`), `Home`/`End`/`PageUp`/`PageDown` (`74`–`78`) globally without requiring text-field focus, plus `Return`/`Enter` (`40`), `Backspace` (`42`), and `Delete` (`76`) on focused non-secure fields.
  - `keyboard.visible` and `keyboard.dismiss` are now advertised and implemented on `x86sim` (matching macOS `AxeSimulator`), unblocking recorded `target: ios` workflows containing `keyboard.dismiss`.

### Fixed
- **x86Sim `resource_id` node field & symmetrical selector matching (#142):** `X86Sim._tree()` now populates `resource_id` alongside `accessibility_id` (redacted to `""` on secure fields, matching `ios_axe.py`), and `semantics.py` matches `resource_id` symmetrically against `(node.get("resource_id"), node.get("accessibility_id"))` in both `match_node` and `evaluate_node_expectation`.
- **x86Sim `pointer.click` with `hold_ms` (#140):** `pointer.click` now honors `hold_ms` advertised in `/capabilities` — dispatching `hold_ms >= 100` to `x86sim long-press` and shorter holds (`< 100 ms`) to normal taps instead of returning `400 invalid_arguments`.
- **x86Sim software-rendered framebuffer capture lag after `element.wait` (#140):** `capture_stable_screenshot` now respects a driver's `framebuffer_flush_lag_ms` (`650 ms` on `x86sim`) when `wait_stable_ms > 0` immediately after a UI mutation or `element.wait` transition, waiting for the newly rendered frame to flush and settle instead of returning the pre-navigation framebuffer. Zero extra delay when the screen has already been idle or when `wait_stable_ms == 0`.

### Performance (All Platforms)
- **Snapshot & selector engine (`snapshot_engine.py`, `semantics.py`, `automation.py`, `desktop_driver.py`):**
  - Added an ASCII fast path in `clean_text` (**2.7× faster** on ASCII labels while keeping full Unicode/BiDi normalization for non-ASCII text), memoized per-node cleaned labels, converted `_compute_depths`, `display_depths`, and `_preorder` to O(N) memoized traversals, and replaced O(N²) `list.pop(0)` BFS queues with `collections.deque.popleft()` — reducing 1,200-node `build_compact_snapshot` latency by **~40%** (`15.07 ms` → `9.04 ms`) with byte-identical output.
- **Screenshot capture & PNG encoding across all drivers:**
  - **Linux `x86sim` (`ios_x86sim.py`):** Skips redundant `x86sim snapshot` subprocesses when capture geometry is unchanged, returns raw PNG bytes zero-copy when dimensions match `viewport`, and uses `compress_level=1` when resizing.
  - **Desktop Linux/Windows/macOS (`session.py`):** Uses in-process `quartz_frame()` first on macOS (avoiding `screencapture` subprocess overhead), `BILINEAR` Retina resize, and `compress_level=1` PNG encoding across all 3 desktop OSes.
  - **macOS iOS Simulator (`ios_axe.py`):** Validates PNG magic with an 8-byte read instead of reading the full file twice, and skips re-encoding when already at logical `viewport`.
  - **iOS XCTest & Physical iOS (`ios_xctest.py`, `ios_physical_driver.py`):** Zero-copy PNG fast path when `png_size(raw) == viewport` in `IosXCTestDriver`, and `BILINEAR` + `compress_level=1` when resizing Retina frames.
  - **Android (`mobile_driver.py`):** Fast-path lookup in `_ANDROID_CLASS_ROLES` inside `parse_daemon_tree` skips per-node `attrs` dict allocation on standard Android widgets.
- **Live View & HTTP transport (`live.py`, `session.py`, `automation.py`):**
  - `FrameEncoder.encode()` downscales (`reduce`) before `RGBA`/`RGBX` → `RGB` conversion (4×–9× fewer pixels converted on Retina/HD screens).
  - `capture_stable_screenshot` uses C-speed bytes equality fast path + `64×64` `BILINEAR` `ImageChops`/`ImageStat` instead of a 27,648-iteration Python loop.
  - HTTP `/v2` gzip responses use `compresslevel=1` for lower CPU overhead across all platforms.

## [v5.4.4] - 2026-12-17

Targeting, waiting, x86Sim text entry, private session-group ports, iOS XCTest window queries, and `v5` doc/example pins.

### Fixed
- **Sliders & scroll boundaries with `ref` / `id`+`snapshot_id` (#134):**
  - `element.set_value` on sliders / adjustable controls now passes the already-resolved `(node, current)` tuple into `adjust_element(..., resolved=...)` (and preserves `ref` and the refreshed `snapshot_id`), fixing the unhandled `KeyError: 'selector'` (HTTP 500) on `ref` targets and deterministic `409 stale_snapshot` on `id`+`snapshot_id` targets.
  - `element.scroll_to_start` and `element.scroll_to_end` (`scroll_to_boundary`) now recognize `ref` targets instead of falling through to the default scroll container.
- **`element.wait` with `id`+`snapshot_id` or pinned `ref` (#135):**
  - `find_element` validates `id`+`snapshot_id` and resolves `ref` once before entering the `element.wait` poll loop, so multi-poll waits no longer abort on poll #2 with `409 stale_snapshot`.
  - Intermediate `element.wait` polls pass `_record_history=False` to `capture_tree`, preventing generation-pinned refs (`@eN-sG`) from being evicted from `SnapshotHistory` after 8 polls.
- **x86Sim text entry (#136):**
  - `element.set_value` with `replace=True` (the default) now routes through `driver.replace_text` when available, and `X86Sim.execute("text.insert", {"replace": True, ...})` delegates to `replace_text`, fixing HTTP 400 `invalid_arguments` on plain text fields.
  - `X86Sim.secure_entry` now falls back to `_native_secure_field(snapshot)` for targeted `text.replace` when a password field is reported as `role: "textfield"` in the accessibility snapshot and detected via `native_secure_focus`.
  - `X86Sim._focused_plain_text` now uses `TEXT_ROLES` (including `"searchfield"`), fixing `text.insert` and `keyboard.press(["return"])` on focused search fields.
- **Private transport ephemeral ports for `SessionGroupManager` (#137):** `prepare_transport` now allows `UI_TEST_ORIGIN_PORT=0` for `transport: private`, so `group@v5` seats using `transport: private` without an explicit `origin_port` bind an ephemeral port cleanly instead of failing at startup.
- **iOS XCTest window & active-application queries (#138):** `IosXCTestDriver` and `RemotePhysicalIosDriver(mode="hybrid")` now implement their advertised `ui.windows`, `ui.active_window`, and `ui.active_application` commands via `XCTestClient.snapshot` instead of failing with `502 driver_error` or `400 unsupported`.
- **Example workflows & core docs updated to `v5` (#133):** Updated `examples/android.yml`, `examples/desktop.yml`, `examples/ios.yml`, `docs/quickstart.md`, `docs/transports.md`, and `docs/physical-devices.md` from `@v4.2.1` / `@v4` to `@v5.4.4` / `@v5`.

## [v5.4.3] - 2026-12-12

iOS on Linux (`ios-backend: x86sim`): the guest pasteboard, secure-field entry, and `app.status` `pid`.

### Added
- **x86Sim pasteboard (#130):** `clipboard.get` and `clipboard.set` read and write the simulator pasteboard through `x86sim pbpaste` / `pbcopy`. The text goes on stdin, never on the command line, and is limited to 16 KiB.
- **x86Sim secure-field entry (#130):** `text.insert`, `text.replace` and `text.clear` aimed at a password element (for example `{"selector": {"properties": {"password": true}}}`, a `ref` or an `id`) type into that secure field with `x86sim type --into`.
  - Before typing, the runner checks that the native first responder is that field and that it is secure, so a secret never lands in a plain field. It checks secure focus again afterwards.
  - The value is never read back, returned or logged. The answer is `secure: true` with `text_verification: unverified`.
  - Nothing is pasted, so the session no longer wipes the pasteboard after a secure entry on this backend.
  - Typed text is 1–256 printable characters and cannot start with `-`.
  - iOS empties a secure field when editing starts again, so a `text.insert` into a secure field that already holds text may replace it. Send the whole value with `text.replace`.
  - An untargeted `text.replace` still refuses a focused secure field (`422 element_not_actionable`, #85).
- **x86Sim `text.clear`:** on a plain field, it is a verified empty replacement. UIKit reports an empty field's placeholder as its value, so a value equal to the field's label counts as empty.

### Fixed
- **x86Sim `app.status` reports `pid` (#131):** it returned only `process_ids`, while `app.wait_ready`, `app.restart` and the other backends report `pid`. It now reports the main process ID while the app runs and `null` when it is stopped, so a before/after `app.restart` comparison works. `process_ids` is sorted.
- **A `text.clear` aimed at a password field is secure entry:** the session now marks it `_sensitive`, as it already did for `text.insert` and `text.replace`. No other backend changes behaviour.

## [v5.4.2] - 2026-12-11

The macOS runner agent's Accessibility Access alert, found on `macos-26` hosted runners.

### Fixed
- **Accessibility Access alert over the app under test (#126):** on GitHub-hosted `macos-26` runners, every process in a job is attributed to the runner agent `/opt/hca/hosted-compute-agent`, which the image grants Accessibility. When tccd fails to match that grant, the system shows "“hosted-compute-agent” would like to control this computer using accessibility features" over the app, and nothing on the runner answers it. Taps then land on the alert and screenshots show it.
  - The session closes that alert by ending Apple's `universalAccessAuthWarn` process: at startup, before each command step and before each screenshot. It never presses **Deny**, which would store a denial for the agent and break Accessibility for the rest of the job. A live `macos-26` run showed that ending the process leaves the stored decision unchanged, and a later request is trusted without a new alert.
  - Only a process that owns the alert window and runs Apple's `universalAccessAuthWarn` from `/System` is ended. Each closed alert is logged and listed under `system_alerts` in `performance.observations`.
  - The new `dismiss-accessibility-prompt` input controls this: `auto` (default) closes the alert only in GitHub Actions; set `1` to close it elsewhere too, or `0` to leave it.
- **Session groups read a partly written `connection.json`:** `start_all` could read a seat's connection file while it was still being written and fail with `JSONDecodeError` (seen on Windows). It now retries until the seat's startup deadline.

### Added
- **Silent macOS privacy preflight:** a macOS or iOS-simulator session reports Accessibility, event-posting and screen-capture access, and the process TCC attributes the session to, under `startup.macos_privacy`, and prints one `macOS privacy preflight` log line. Every check is a silent preflight. A regression test fails if any shipped module calls a prompting TCC request (`AXIsProcessTrustedWithOptions` with the prompt option, or `CGRequest…Access`).

## [v5.4.1] - 2026-12-11

x86Sim app readiness and restart, found by Parlor's iOS-on-Linux UI flows.

### Added
- **x86Sim app readiness and restart (#124):** the `ios-backend: x86sim` session supports `app.wait_ready` and `app.restart`, so `LiveUI.wait_ready` works there as on the other backends instead of answering `422 unsupported_command`.
  - `app.wait_ready` only observes. The app is ready when its process is running, it is in front of an unlocked screen and, with `require_tree`, it shows at least one visible accessibility node (OCR, covered and off-screen nodes do not count). The process must also be unchanged after `stable_ms`. Until `timeout_ms` the backend keeps polling. It then answers a retryable `503 app_not_ready` with the last `state` (`not_running`, `not_foreground`, `locked`, `empty_tree` or `process_changed`), or `503 driver_not_ready` when x86sim never answered. Each x86sim read keeps a minimum timeout (5 s, 10 s for a snapshot), because a read cut to the time left timed out by itself and was reported as a driver failure; a short wait can therefore end up to one read after `timeout_ms`. A missing app answers `409 app_not_installed` at once.
  - `app.restart` terminates the app and checks that its process is gone, then launches it and checks for a new process. Unless `wait_ready` is false it then waits until the app is ready. It reports `previous_pid`, `pid` and both process lists. Running out of `timeout_ms` (default 60 s) answers `504 app_transition_timeout`.
  - `app.launch` accepts `wait_ready: true` instead of answering `400 invalid_arguments`. Without it, launch still returns as soon as x86sim does.
  - `app.reset` remains unsupported on x86Sim.

### Fixed
- **Windows process metrics without PowerShell (#127):** `app.metrics` and the live-view cost benchmark read a Windows process's CPU time, working set and window state from the Win32 API (`GetProcessTimes`, `K32GetProcessMemoryInfo`, `IsHungAppWindow`) instead of starting `powershell.exe`. On the windows-2025 image 20261207 PowerShell took longer than the 8 s limit to start, so every sample failed. The fields are unchanged; `source` is now `windows:GetProcessTimes`.
- **Faster Java Access Bridge lookup:** the Windows JAB provider tries the system copy, `JAVA_HOME` and the folder of `java` first, and only then searches the JDK install folders at a JDK's `bin` depth. Before, it walked the whole of `C:\Program Files\Microsoft` and the hosted tool cache before trying the direct locations, which took over five minutes on a cold CI runner disk.

## [v5.4.0] - 2026-12-10

Fixes from driving real apps (Windows, macOS, Linux desktop, the iOS Simulator and iOS on Linux through x86Sim) with external agents through Live View, plus agent skill packages. Each fix has a regression test in `tests/test_real_app_findings.py`, `tests/test_real_app_findings_desktop.py` or `tests/test_real_app_findings_ios.py`.

### Added
- **Agent skills (`skills/`):** `ui-test-actions-drive-session` (driving a live session: snapshots, refs, verified actions, platform specifics, a session-token script) and `ui-test-actions-ci-sessions` (starting sessions from CI: a decision tree, transports, workflow templates for every target, `fetch-connection.sh`). Linked from `README.md` and `docs/README.md`.
- **Windows Win32 controls through MSAA (#108):** classic controls report their roles and checked, selected, focused and expanded state, edit labels and values, menus, list, tab and status items. UI Automation pattern state is read, and the walk starts at the foreground window and includes open popup menus.
- **macOS app menu bar (#111):** the menu bar is in the tree, open menus are expanded, and `window_id` walks that window's own app.
- **Steppers and spin boxes:** `element.adjust` clicks a macOS stepper's arrows and verifies the value (#104). It types into a desktop spin box or presses its arrows, and reads the box back (#98).
- **iOS (AXe) sheets (#113):** a UIKit page or form sheet is a modal. Controls under it answer `422 behind_modal`, and `alert.present` reports `type: sheet` with its title, a message bounded to 2048 characters, and its buttons.
- **Android app-drawn dialogs (#95):** `AlertDialog`s are alerts (`type: dialog`) with positive and negative buttons.
- **`element.scroll` by `ref` (#120):** a `ref` names the container, like `id` + `snapshot_id` or `selector`.
- **x86Sim icons (#119):** home-screen, dock and folder icons are interactive and get refs.

### Changed
- **Stale refs (#94):** an unpinned ref from an older snapshot answers `409 stale_snapshot` instead of `404 element_not_found`.
- **Assertions (#103):** `element.assert` and `element.wait` honour `index`. A `checked`, `unchecked`, `selected` or `unselected` state and every `expected` check must hold for every distinct matching control; otherwise they fail with `mismatches.reason: not_all_matches`.
- **Toggles (#109, #115):** `element.toggle` with `target_state` refuses an unreadable control (`422 state_unreadable`) instead of flipping it, answers `409 state_mismatch` when it ends in the wrong state, and reports `changed: false` for a readable control that did not move. `element.set_value` reads the value back (`value_verification`) and finds a moved node again.
- **Text (#92):** desktop `text.clear`, `text.replace` and `replace: true` read the field back, fall back to selecting the line, and answer `409 text_mismatch` or `unverified`.
- **Windows (#105, #106):** `ui.windows`, `ui.active_window` and `ui.active_application` report the real `owner_app`, mark only the foreground window `active`, and report `modal` and `blocked` on Windows and macOS. `windows.close` waits and answers `closed: true`, or `closed: false` with `still_open` and `blocked`.
- **Desktop `alert.present` (#110):** only modal or dialog windows are reported; ordinary windows are no longer inferred to be dialogs. Windows message boxes are found.
- **x86Sim transports (#117):** the x86Sim backend accepts only `transport: local` or `private` and refuses any other transport at startup, before the guest boots.
- **x86Sim gestures (#118):** scrolls are swipes (`method: swipe`) and drags are sent without the `steps` hint, so `element.scroll`, `scroll_into_view`, `scroll_to_start`/`scroll_to_end`, `element.drag` and slider `element.adjust` work instead of answering `400`.
- **Python client (#112, #114):** `ClientError` text names the schema field and reason (`HTTP 400 (invalid_arguments: params.keys[1] invalid_pattern)`). A recovered read whose ledger entry failed raises `ClientError` with the ledger's HTTP status instead of returning `ok: false`.

### Fixed
- **Android orientation (#91):** `device.orientation` reports the rotated viewport only after the frame follows the rotation.
- **Selector misses (#93):** a miss is confirmed against a freshly read tree before `404 element_not_found`.
- **Desktop `window_id` (#97):** a `window_id` from `ui.windows` scopes the tree instead of returning an empty success.
- **Linux (#99, #100, #101):** an empty AT-SPI tree is read again before answering; `alert.present` reads a message box's title and message; `windows.move_resize` answers the bounds the window ended at. The active window and Tk application names are reported correctly.
- **Compact snapshots (#107):** text is printed in pre-order, so indentation matches the hierarchy on macOS and Windows.
- **Session dependencies (#121):** a package pip installs into a new user site is importable in the same process, so the first x86Sim session no longer fails to import Pillow.
- **CI (#122):** the Linux live view workflows refresh the runner image's package index and retry when `apt-get install` fails, as the action already does.

### Documentation
- Android key names, `pointer.swipe` parameters, the `element.find` response and `window_id` forms (#96); key names, `screenshot.capture` region and `base64`, reference targeting, null bounds and chain matches (#112); `text.insert` `unverified` also covers keys that reached no field (#116); the x86Sim `local`/`private` transport rule (#117).

---

## [v5.3.0] - 2026-12-10

### Added
- **Live View (`live.py`, `dashboard_assets/live.js`):** Watch any session's screen in real time. `GET /v2/live/frame` serves ACK-paced, latest-frame-wins long-poll frames (`application/vnd.uita.live-frame`) with dirty-rect JPEG deltas, damage detection, and capture pacing bounded by the backend's duty share and the `live-cpu-percent` encoding budget. Capture starts with the first waiting viewer and stops about 1.5 s after the last, releasing frame memory. Adds `/v2/live/status`, `/v2/live/overlay` (element bounds from the cached snapshot), `/v2/live/leave`, and `/v2/live/input`.
- **Backend live capture paths:** Desktop frames without PNG encoding (Quartz `CGDisplayCreateImage` on macOS, Pillow XCB/GDI on Linux/Windows), Android emulator raw framebuffer, `simctl` JPEG for AXe Simulators, runner-scaled JPEG for XCTest, and `x86sim screenshot` without the accessibility pass. Remote physical iOS has no live view: live requests return `422 unsupported_command` and never start a capture.
- **Human Takeover browser input:** `POST /v2/live/input` forwards click, drag, text and key input only from the holder of an active Human Takeover (`423 takeover_required` / `takeover_expired` otherwise), through the session's semantic commands and interaction trace.
- **Browser views:** The session page and the dashboard stream to a canvas with frame-rate, bandwidth and latency readouts, element bounds, and Take over / Release. The dashboard adds a **Watch all** wall for every seat of a registry or session group.
- **Clients:** `Client.live_frame`, `live_leave`, `live_input`, `live_overlay`, `live_status`; `LiveUI.watch()`, `live_frame()`, `live_input()`; `ui.py --sessions … watch`.
- **Action inputs:** `live-view` (default `true`), `live-max-viewers` (default `4`, up to 8), `live-cpu-percent` (default `10`), also forwarded per seat by session groups.
- **Live view benchmark workflow** (`.github/workflows/live-view.yml`) measuring idle and watched CPU, memory, frame rate, latency and command latency on Linux, Windows and macOS runners.
- **MCP `ui_live` and TypeScript `liveStatus` / `liveWatch`:** report a device's live-view state, or return a loopback dashboard link (`#access=…&device=…`) that a person can open to watch, for example during Human Takeover. Frames are never streamed into the model's context; use `ui_screenshot` when the model must see the screen. The dashboard starts only when a watch link is requested.
- **Per-backend live view workflows:**
  - Android emulator plus a two-seat session group and the dashboard relay (`live-view-android.yml`).
  - Appium/WebDriver plus headless-Chrome checks of the session page and dashboard on three OSes (`live-view-webdriver-browser.yml`).
  - iOS Simulator with AXe and XCTest, plus a macOS desktop baseline (`live-view-ios-simulator.yml`).
  - Linux x86Sim against a synthetic CLI (`live-view-x86sim.yml`).
  - A three-OS torture soak with a token-leak scanner (`live-view-torture.yml`).

### Changed
- A command that finds the session lock held by a live frame capture waits for that frame instead of returning `429 session_busy`.
- The session page shows a live view and sends input only during Human Takeover. Its earlier ungated click and type form is removed; use Take over, the API, or the SDK for input.
- The dashboard's live screen uses canvases (`#frame`, `#surface`) instead of periodic screenshot polling.
- The dashboard explains runner errors in its own words. For example, live input without Human Takeover shows "Press Take over before sending input to this device." instead of a generic runner error.
- `dashboard.js` accepts `#access=…&device=…` and opens that device's live view.

### Fixed
- **Appium sessions on Android:** with `webdriver-url`, the Android accessibility daemon took the device's only UiAutomation connection, so UiAutomator2 could not create its session (HTTP 500). The daemon now stays off while Appium drives the session.
- **AXe text replacement:** `text.insert` with `replace: true` and `method: native` appended to the field instead of replacing it, and the read-back still reported `verified`. The field is now cleared first.
- **Startup check:** `ios-xctest-run` without `ios-axe-path` started a session without a screen backend; it is now rejected at startup.
- **Health:** `/v1/health` counted live viewers that had vanished without leaving; they now expire before they are counted.

---

## [v5.2.0] - 2026-12-06

### Added
- **Runner-Free Native iOS 27+ Accessibility (`ios_native_ax.py`):** Bulk accessibility tree extraction over raw DTX `com.apple.accessibility.axAuditDaemon.remoteAXService` with bounded pure-Python `NSKeyedArchiver` decoding, per-PID root handle caching (`996 ms` warm over DERP on physical iPhone 17), numerical logical-point bounding boxes, and strict `AXTraitSecureTextField` redaction with child omission. Zero Xcode, zero Apple signing certificates, and zero `UitaXCTestRunner` required.
- **Public Remote Physical iOS Driver (`ios_physical_driver.py`):** First-class `RemotePhysicalIosDriver` integrated into `session.py`, `action.yml`, `/v2` HTTP API, Python/TypeScript SDKs, `ui.py`, and MCP (`ios-backend: auto | native | hybrid`), supporting Linux, macOS, and Windows runners over Tailscale (officially supported). Includes live battery telemetry (`DiagnosticsService` / Lockdown fallback), allowlisted app lifecycle, ASCII preflight validation, and single-flight tunnel/session recovery (`recover()`).
- **Linux `x86Sim` iOS Simulator Backend (`ios_x86sim.py`, Issue #85):** Explicitly opt-in Linux iOS simulator backend (`ios-backend: x86sim` or `ios-x86sim-path`), preserving macOS CoreSimulator validation for default iOS sessions. Supports allowlisted `app.install`, `app.status`, `app.launch`, `app.terminate`, `app.background`, `app.foreground`, verified `text.replace` with native readback and secure-field pre-dispatch rejection, and native accessibility snapshots.
- **Multi-Device Single-Job Session Groups (`session_group.py`, `group/action.yml`, Issue #86):** Official composite action `uses: ui-test-actions/ui-test-actions/group@v5` to start, separately lease, and hold 2–6 independent device sessions in one GitHub Actions job. Validates distinct seat names, device claims, and bearer tokens up front; publishes a `0o600` runner-private manifest directly consumable by `SessionGroup.open()` and `ui.py --sessions`; supports independent single-seat close and bounded teardown on partial startup failure or cancellation.
- **Centralized Transient Read-Only Retry/Backoff (`agent.py`, `ios_x86sim.py`, Issue #87):** Bounded exponential backoff with fresh `request_id` allocation for strictly read-only observation commands (`tree.snapshot`, `tree.diff`, `element.find`, `element.assert`, `device.info`, `app.status`, etc.) on transient HTTP `503`/`504` responses, while strictly never replaying mutating commands.
- **Remote-XPC System Picker Surfacing on Linux `x86Sim` (`ios_x86sim.py`, Issue #88):** Classifies and surfaces out-of-process Files, Photos, and Contacts system pickers in `tree.snapshot` (`remote: true`, `picker_kind`, `properties.modal: true`) with actionable semantic click support.
- **Simulator-Only Biometric Control (`device.biometric`, Issue #89):** Adds `device.biometric` (`enroll`, `unenroll`, `match`, `reject`/`non_match` for `face` and `touch`) across `contract.py`, `ui_sdk.py` (`LiveUI.biometric()`), Linux `x86Sim`, and macOS iOS Simulator (`simctl spawn notifyutil`), while explicitly omitting and rejecting it on physical Secure Enclave iOS devices (`HTTP 422 unsupported_command`).
- **Physical iOS Endurance & Cross-Platform Wireless Pairing Matrix (`scripts/endurance_physical_ios.py`, `.github/workflows/ios-wireless-pairing-matrix.yml`):** Adds `--bind-ip` multi-NIC mDNS pinning, macOS 15 Local Network Privacy diagnostics, and 3-OS (`macos-15`, `windows-2025`, `ubuntu-24.04`) wireless onboarding CI verification.

### Changed
- **Tailscale Adopted as Official Remote Physical iOS Connectivity:** Tailscale (`tailscale/github-action@v4.4.0` with OIDC or OAuth) is the officially supported and recommended remote connectivity method for physical iOS CI. Experimental/unverified Tailscale-free gateway provisioning work (`scripts/ios_ephemeral_ikev2_gateway.py`) has been put on hold and removed from the repository.
- **WAN/DERP Tunnel Resilience (`ios_native_driver.py`):** Raises `REMOTEPAIRING_CONNECT_TIMEOUT` to `20.0 s` and `FIRST_REPLY_TIMEOUT` to `15.0 s` inside `apply_wan_pytcp_tuning()`, with bounded 3-attempt tunnel open retry and O(1) `DeviceInfo.is_running_pid()` verification in qualification.
- **Documentation Refresh:** Rewrote `README.md` for current capabilities, added `CHANGELOG.md`, regenerated `docs/capabilities-matrix.md` (99 commands across 10 drivers), and aligned `docs/remote-physical-devices.md` and `SECURITY.md` with `v5.2.0`.

### Fixed
- `selected_x86sim()` now accepts `action.yml`'s default `ios-backend: auto` when `ios-x86sim-path` is specified on Linux.
- `SessionGroupManager` now defaults to ephemeral port `0` for both `local` and `private` transports (preventing multi-seat port collisions) and enforces `workflow.NAME`-compatible seat names for seamless `SessionGroup.open()` compatibility.
- `RemoteAXServiceClient` now self-heals on idle unsolicited notification queue overflow and emits `"password": true` alongside `"secure": true` on redacted secure text fields.
- `RemotePhysicalIosDriver.capture()` skips Pillow re-encoding when the captured PNG already matches the logical viewport.
- `generate_ios_ikev2_mobileconfig()` places `OnDemandEnabled` and `OnDemandRules` inside the `IKEv2` dictionary per Apple's `com.apple.vpn.managed` schema.

---

## [v5.1.0] - 2026-12-03

### Added
- Hardware-verified physical iPhone PC-free automation on iOS 27.0.1 over Tailscale DERP.
- WAN/DERP `UserspaceRsdTunnel` PyTCP tuning (`apply_wan_pytcp_tuning()`), cutting cold 5.62 MB IPA installs by 3.45× (`93.2 s` → `27.0 s`).
- Hash-verified `UitaXCTestRunner` reuse (`UitaRunnerHash`), eliminating warm reinstalls (`0.0 ms`).
- Encrypted in-tunnel XCTest forwarding (`RsdLoopbackForwarder`) and HTTP/1.1 Keep-Alive connection pooling (`XCTestClient`).
- Runner-free iOS 27+ CoreDevice capture (`ScreenCaptureService`) and persistent `UniversalHIDServiceService` touch/drag/ASCII typing.
- One-command onboarding wizard (`scripts/ios_setup_wizard.py`) supporting iOS 27+ wireless 6-digit PIN pairing and cross-platform USB pairing, plus single-secret signing bundle consolidation (`UITA_IOS_SIGNING_BUNDLE`).

---

## [v5.0.0] - 2026-12-03

### Added
- Direct PC-free remote physical Android & iOS connectivity stack (`remote_device.py`, `ios_remote.py`, `local_connector.py`, `android_phone_relay/`).
- Strict v1 + v2 monotonic device-isolation fencing, stricter header-cardinality & error-redaction boundaries, and 36% faster snapshot builds (`33.7 ms` p50 for 3,000 nodes) with 99.2% lower peak gzip memory (`329 KiB`).

---

## [v4.2.1] / [v4.2.0] - 2026-11-28

### Added
- Persistent native accessibility workers across Windows (`windows_uia_worker`), Linux (`linux_atspi_worker`), Android (`AndroidAccessibilityDaemon`), macOS (`macos_ax`), and iOS (`axe serve` + `UitaXCTestRunner` escalation).
- Persistent HTTP/1.1 Keep-Alive connection pooling, `TCP_NODELAY`, and `gzip` response compression.
- Compact snapshots, structural `tree.diff`, automatic `ui.settle` with volatile-widget quarantine, resumable `/v2/batch`, Human Takeover (`HTTP 423`), zero-daemon `flock`/`msvcrt` device isolation, and MCP `2025-11-25` server.
