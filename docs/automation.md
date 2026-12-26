# Agent automation API

An existing agent can use the HTTP API directly, the standard-library [Python client](../agent.py), or the browser controller. The agent runs on its current machine. The app, driver, and tunnel connector run in the GitHub job.

Use [agent-led UI exploration](exploration.md) to give the agent a test objective and run its decisions with deterministic, observed assertions. Use [environment controls](environment.md) to exercise app behavior under isolated network faults and mobile locale or permission changes.

Use [failure investigation](failure-investigation.md) to retain private evidence when a replay diverges and reproduce the failing prefix.

Use the [CLI, Python SDK, TypeScript SDK, or local MCP adapter](clients.md) to control one or more named sessions through the same API.

Use the [optional browser inspector](dashboard.md) to monitor sessions, operate the live screen, and review replay history.

Use [record and replay](record-replay.md) to turn actions from a live session or a passing exploration report into a parameterized workflow.

Use [multi-device orchestration](multi-device.md) to synchronize workflows and share test context across live sessions.

Use [performance measurements](performance.md) to collect startup, action timing, and native app process data.

Use [physical Android & iOS device support](physical-devices.md) for USB/wireless device discovery, CoreDevice readiness, multi-device fail-closed selection, and self-hosted runner setup.

Download the current job's `connection.json` and keep the private session token in a file on the agent host. Its URL is an HTTPS origin and its session ID identifies the intended runner. The command-line client checks that ID before making a request and refuses HTTP redirects.

```bash
python3 agent.py connection.json --token-file "$TOKEN_FILE" capabilities
python3 agent.py connection.json --token-file "$TOKEN_FILE" screenshot before.png
python3 agent.py connection.json --token-file "$TOKEN_FILE" action tree.snapshot
```

For a command with parameters, pass a UTF-8 JSON file. These commands focus a field at example coordinates and replace its contents. Set the coordinates from the current screenshot or focus a unique element with `element.click`.

```bash
printf '%s\n' '{"x":320,"y":200}' > click.json
printf '%s\n' '{"text":"مرحبًا بالعالم، ١٢٣؟ 🌍","replace":true}' > text.json
python3 agent.py connection.json --token-file "$TOKEN_FILE" action pointer.click --params-file click.json
python3 agent.py connection.json --token-file "$TOKEN_FILE" action text.insert --params-file text.json
python3 agent.py connection.json --token-file "$TOKEN_FILE" screenshot after.png
```

## Inspect, act, and verify

| Request | Result |
| --- | --- |
| `GET /v1/session` | Session ID, target, seconds remaining, expiry timestamp, and warning flag. |
| `GET /v1/health` | Session health (`healthy`/`expiring`/`ending`), active action ID, and driver readiness. |
| `POST /v1/session/heartbeat` | Record client liveness and receive remaining session time. |
| `POST /v1/session/extend` | Extend the live session by `minutes` (1–60) up to the authorized cap. |
| `POST /v1/session/close` | Gracefully terminate the session early and release the runner. |
| `GET /v1/screenshot` | PNG of the current display or native device viewport. |
| `GET /v2/screenshot/latest` | PNG from the latest `screenshot.capture` call (stable, snapshot-bound). |
| `GET /v2/capabilities` | Active target, harness revision, display dimensions, limits, and JSON parameter schemas for every command the active driver offers. See [capabilities-matrix.md](capabilities-matrix.md). |
| `POST /v2/action` | One command with structured success or error payload and idempotency tracking. |
| `GET /v2/action/{request_id}` | Query the session-scoped action ledger for execution state (`running`/`succeeded`/`failed`/`outcome_unknown`) and recorded result without re-executing side effects. |
| `POST /v2/batch` | Up to 64 ordered commands with per-step `step_id`, `stop_on_error` / `continue_on_error` policy, live ledger progress, and idempotent step replay on resume. |
| `GET /v2/recording` | The latest finished, session-private GIF recording. |
| `GET /v2/live/frame` | The next changed live screen frame, after waiting up to `wait` ms (`tiles=1` and `codec=webp` supported). Capture runs only while a viewer waits. See [live view](live-view.md) for `/v2/live/ws-ticket`, `/v2/live/ws`, `/v2/live/status`, `/v2/live/overlay`, `/v2/live/leave`, and takeover-gated `/v2/live/input`. |

Send the bearer token in the authorization header. Use JSON request bodies encoded as UTF-8. A command request has a name and optional parameters and request ID.

```json
{
  "request_id": "change-note-1",
  "command": "text.insert",
  "params": {
    "text": "مرحبًا بالعالم، ١٢٣؟\nMixed English and العربية 🌍",
    "replace": true
  }
}
```

Focus the editable control before inserting text. Before relying on `replace: true` or `text.clear` on desktop, read the select-all and read-back paragraph below: some controls, such as the X11 Tk Entry, bind the select-all chord differently. On desktop, the driver writes native Unicode clipboard data and uses the host paste shortcut. On Android, a temporary test input method commits Unicode to the focused application and uses the device clipboard. On the visible iOS Simulator, the driver writes that simulator's pasteboard and pastes into the focused control. With the AXe backend, `method: native` types through `axe type` and then reads the editable field back for up to 5 s. When the text is typed into an element with a resource id (a `selector`, `id` or `ref`), the driver first waits up to 2 s for the software keyboard after the focusing tap, so the first keys are not lost. If that field's value is readable after typing, that field is checked, even when the tree could not be read before typing. If it changed to include the text, `text_verification` is `verified`. If it did not change at all, the step fails with `409 text_mismatch` and `reason: unchanged`: the text did not arrive, for example because the tap did not focus the field. If it changed to anything else, the step fails with `reason: different`, so a repeated or dropped keystroke is not hidden. Before either failure, the field is read once more with a one-shot `axe describe-ui`, because the long-lived `axe serve` session can return a stale tree on a loaded simulator. The failure stands only if that fresh read also lacks the text, and `details.fresh_field_value` reports what it read. Without such a target, any editable field that changed to include the text verifies the step. A field that changed to something else fails with `reason: different`. When no readable field changed, the result is `unverified`: a password field, an app that exposes no value, or keys that reached no field at all because nothing had focus. Untargeted text goes wherever focus is, so pass a `selector`, `id` or `ref` for the field: the driver then taps it first and a lost insert fails with `reason: unchanged` instead of answering `unverified`. A field whose value is mask characters only (`•`, `●`, `∙`, `*`, allowing the last character iOS shows for a moment) is a secure field even when the app does not mark it as one, as Compose's secure fields do not. It also answers `unverified`. Pass `verify_text: false` to skip the read-back. On Android, the test input method commits only into a started text editor: until the tapped field starts input, it answers that nothing has focus, and the driver keeps trying for up to 2 s. A commit without a started editor would go to the window's fallback connection, which accepts the text and shows it in no field. When the text is inserted into an element with a resource id, the Android driver reads that field from the accessibility tree for up to 3 s. It answers `text_verification: verified` when the field holds the text and changed (or, for `replace: true`, equals the text), fails with `409 text_mismatch` and `reason: unchanged` or `different` otherwise, and answers `unverified` for a password field or an unreadable tree. The text is never committed twice. The app determines shaping, bidirectional layout, selection semantics, normalization, and what a field accepts. A single-line field may remove line breaks. The existing `/v1/input` text contract remains ASCII for compatibility.

With the AXe backend, `text.clear` on an element with a resource id does not trust the select-all shortcut, which Compose text fields on iOS ignore. It reads the field back and, while it still holds text, sends one backspace and one forward delete per character, in at most three rounds. AXe reports an empty field's placeholder as its value, so when a full round of deletes leaves any text, or deletes no longer change the value, the driver types one probe character: if the field then holds exactly that character, it was empty, and a backspace removes the probe. A cleared field answers `text_verification: verified`. A field that still holds text fails with `409 text_mismatch` and `reason: not_cleared`. A field that cannot be read before clearing is read once more with a one-shot `axe describe-ui`; if it still cannot be read, nothing is deleted blind and the command fails with `409 text_mismatch` and `reason: unreadable`, never `cleared: true`. A field that cannot be read after its deletes is read once more the same way and answers `unverified` only if that read fails too. Clients wait up to 120 s for the `text.clear`, `text.insert` and `text.replace` responses: on a loaded simulator the keyboard wait and the read-backs can outlast the default 38 s, and a lost answer leaves a correct insert `action_outcome_unknown`.

On the Linux `x86Sim` backend, `clipboard.get` and `clipboard.set` read and write the guest pasteboard (`x86sim pbpaste` / `pbcopy`, at most 16 KiB). To type into a secure field, aim `text.insert`, `text.replace` or `text.clear` at the password element, for example with `{"selector": {"properties": {"password": true}}}`. The runner focuses that field and checks that the native first responder is secure before it types, so a secret never lands in a plain field. It never reads the value back or logs it, answers `secure: true` with `text_verification: unverified`, and leaves the pasteboard untouched because nothing is pasted. Typed text is at most 256 printable characters and cannot start with `-`. iOS empties a secure field when editing starts again, so a `text.insert` into a secure field that already holds text may replace it rather than append; send the whole value with `text.replace`. An untargeted `text.replace` still refuses a focused secure field (`422 element_not_actionable`). An untargeted `text.clear` empties the focused plain field and reads it back; UIKit reports an empty field's placeholder as its value, so a value equal to the field's label counts as empty.

On desktop and the visible iOS Simulator, `replace: true` sends the platform select-all shortcut before pasting. Some controls bind that chord differently. The hosted X11 Tk Entry moved the insertion point instead of selecting the string. On Linux, Windows and macOS, `text.clear`, `text.replace` and `text.insert` with `replace: true` therefore read the field back from the accessibility tree: the targeted element, or the focused editable element when no target is given. A field that ends empty (clear) or holding exactly the text (replace; a single-line field may drop line breaks) answers `text_verification: verified`. When the old text is still there, or the new text landed beside it, the driver selects the value by line instead (`home`, `shift+end` for a single line; `ctrl+home`, `ctrl+shift+end` for several lines; `cmd+up`, `cmd+shift+down` on macOS), deletes it, re-inserts the text for a replace, and reads the field once more. A field fixed this way also answers `text_fallback: line_selection`. A field that still holds other text fails with `409 text_mismatch` and `reason: not_cleared` (clear), `unchanged` (the replacement reached no field) or `different`. A password field, a value at the tree's read limit, a field that read empty both before and after, or a toolkit that exposes no value (the Tk Entry has no AT-SPI tree) answers `unverified`, and nothing is pressed blind. Pass `verify_text: false` to skip the read-back, for example for a field that reformats its input. Where the answer is `unverified`, verify the actual result with a semantic assertion or copy-back after first setting the clipboard to a distinct test value.

### Elements, semantics, windows, and assertions

Use `tree.snapshot` for normalized semantic state across Android (ADB & Appium), iOS (AXe & Appium), Linux (AT-SPI), macOS (AX), and Windows (UI Automation). Each node exposes canonical `role` alongside `native_role`, unified `label`, `name`, `text`, `value`, `numeric_value` (when numeric/percentage), `resource_id`, `accessibility_id`, `enabled`, `visible`, `bounds` (clipped), `raw_bounds` (unclipped), `window_id`, `owner_app`, `actions`, `native` platform attributes, and normalized `properties` (`focused`, `selected`, `checked`, `checkable`, `clickable`, `scrollable`, `editable`, `password`, `adjustable`, `expanded`, `modal`). Unknown properties are omitted rather than fabricated as `false`. Password fields are strictly redacted and their children omitted. A node that has no frame on screen, such as a collapsed or hidden element, has `bounds: null`. On Windows, classic Win32 controls (Notepad, Notepad++ and most dialogs) are described through MSAA, because the UI Automation client has no proxies for them: a `Button` window is a `button`, `checkbox` or `radiobutton` with `properties.checked`, an `Edit` window is an `edit` whose `name` is its label and whose `text` is its content, and list rows, tree items, tabs, status bar parts, the menu bar and an open popup menu are listed as `listitem`, `treeitem`, `tabitem`, `text`, `menubar` and `menuitem` nodes with `source: "msaa"`. UI Automation controls (WPF, WinForms, XAML) report `checked`, `selected`, `expanded` and `focused` from their patterns, and a modal window has `properties.modal`. On macOS, the tree holds the active window followed by the app's menu bar (`menubar`, `menubaritem`); an open menu lists its `menuitem` nodes, and a closed one lists none.

Selectors support `id`, `role` (matches canonical or native role), `name`, `name_contains`, `text`, `text_contains`, `label`, `label_contains`, `value`, `value_contains`, `resource_id`, `accessibility_id`, `enabled`, `visible`, `window_id`, `owner_app`, `properties`, `within` (ancestor selector), `has_child` (descendant selector), and optional `index`. Single-target semantic commands (`element.click`, `element.toggle`, `element.adjust`, `element.set_value`, `element.focus`, `element.perform_action`, `element.drag`) reject ambiguous multi-matches with `409 ambiguous_selector`. Matches that form one ancestor-descendant chain, such as a combo box and the edit inside it with the same name, are one control and do not count as ambiguous; the command acts on the interactive one. They refuse disabled, hidden, offscreen, or modal-occluded elements with structured `details`. With the iOS AXe backend, a UIKit page or form sheet (such as a language picker presented over an article) counts as a modal: it is a later full-screen layer of the window that shows named or tappable content, so controls of the screen underneath answer `422 element_not_actionable` with `reason: behind_modal`, and `alert.present` reports the sheet as `type: sheet` with its heading as `title` and its buttons. A keyboard layer or an empty overlay is not a sheet. On macOS, `element.click` and `element.toggle` press a checkbox or radio button from the current tree through `AXPress` rather than clicking the centre of its frame, which in WebKit can span the label. The result has `method: "ax_press"`, `state_changed`, `checked_before`, and `checked`. If the element's role or frame changed since the snapshot, or it refuses `AXPress`, the driver clicks the centre instead. A delivered press is never followed by a second click. macOS checkbox and radio nodes report `properties.checkable` and, when `AXValue` is 0 or 1, `properties.checked`.

`element.find` answers `{"matched": <count>, "snapshot_id": "…", "nodes": [<node>, …], "satisfied": …, "mismatches": […]}`: the count is `matched` and the elements are `nodes` (there is no `matches` or `elements` key). `enabled` and `visible` are top-level selector keys. `properties` holds only the normalized flags listed above, so `{"properties": {"visible": true}}` answers `400 invalid_arguments`:

```json
{"command": "element.find", "params": {"selector": {"role": "button", "visible": true, "enabled": true, "label_contains": "Save"}}}
```

A `window_id` passed to `tree.snapshot`, `element.*`, `ui.target` or a selector is matched against the `window_id` that tree nodes carry. On Android, read it from a node (`android:win:15`, the accessibility window id) or pass the app's `owner_app` package instead. `ui.windows` and `ui.active_window` describe windows from the window manager (`android:win:604a3db`, a window handle) for type, z-order, bounds and modality. That form filters a tree only on the `uiautomator dump` fallback, so do not pass it as a filter. On Linux, Windows and macOS, pass the id that `ui.windows` or `windows.list` reports (`0x00400007` on X11, a window handle such as `0x140074` on Windows, `mac:<pid>:<hash>` on macOS). Element ids such as `mac:1599:0.0.5` name nodes, not windows: `windows.focus` rejects them. On macOS, a window id reads that window even when its app is not frontmost. Desktop accessibility nodes carry no window id of their own, so the snapshot is scoped to the tree root whose bounds overlap that window's frame. An id that names no window answers `404 element_not_found` with `reason: window_not_found` and the current ids. A window that is not in the tree answers `reason: window_not_in_tree`; the desktop tree holds the active window, so focus it with `windows.focus` first.

Use `element.scroll`, `element.scroll_into_view`, `element.scroll_to_start`, and `element.scroll_to_end` to scroll inside the enclosing scrollable container without guessing coordinates. A `ref`, an `id` with its `snapshot_id`, or a `selector` names the container; without one the whole screen scrolls. The Linux `x86Sim` backend interpolates touch gestures itself: scrolls there are swipes (`method: swipe`), and drags are sent without the `steps` hint, which x86Sim refuses. Home-screen, dock and folder icons (x86Sim role `icon`) are interactive and get refs. To target by reference, pass `id` together with the `snapshot_id` of the snapshot it came from, or a `ref` such as `@e4`. An `id` alone answers `400 invalid_arguments` with `details.field: params.id` and `reason: incomplete_reference`. Use `element.assert` and `element.wait` (up to `timeout_ms: 30000`) with `state` (`present`, `absent`, `visible`, `hidden`, `enabled`, `disabled`, `actionable`, `focused`, `checked`, `unchecked`, `selected`, `unselected`) and element-scoped `expected` checks (`text`, `label`, `value`, `numeric_value`, `min_value`, `max_value`, `checked`, `selected`, `focused`, `enabled`, `visible`, `actionable`, `parent_selector`, `child_selector`, `window_id`, `owner_app`). `index` (in the selector or beside it) narrows an assertion or wait to that one match. A `checked`, `unchecked`, `selected` or `unselected` state and every `expected` check must hold for each matching control; when several controls match and one does not, the assertion fails with `mismatches.reason: not_all_matches` and the failing ids, so two checkboxes named `Ligatures` can no longer pass both `checked: true` and `checked: false`. Presence and visibility states still pass when any match satisfies them. `element.adjust` takes `percent` (0–100), `value`, or `direction` with `steps`. On a slider, `value` between 0 and 1 is a fraction and a larger one a percent, and the result reports `changed` when the value could be read before and after. `percent: 100` and `percent: 0` release the drag past the end of the track so the slider reaches its limit. A stepper (macOS `incrementor`, a role containing `stepper`) has arrow buttons and no range: `direction` clicks the upper or lower arrow `steps` times, `value` clicks until the stepper shows that number (at most 200 clicks), and `percent` answers `400 invalid_arguments`. The stepper is read back and answers `method: click_arrows` with `value_verification: verified`, or `409 value_mismatch` when it did not move or moved the wrong way. On a desktop spin box (a role containing `spin`, such as AT-SPI `spin button`), `value` is the number to show: it is typed into the box, and `direction` presses the up or down arrow `steps` times. The box is read back. It answers `value_verification: verified`, or `409 value_mismatch` with `before_value` and `after_value` when it does not show the number or did not move, or `unverified` when it exposes no number. A wait retries a read that times out until its `timeout_ms` ends. When that time ends before any read succeeded, it makes one more read and judges the condition on it, so one slow read on a loaded simulator does not fail a short wait.

On Linux, Windows and macOS, `ui.windows` names each window's application in `owner_app` (the process name, such as `notepad++`, or the app name on macOS), and only the foreground window has `active` and `focused`. `modal` marks a window that disables its owner (a Windows message box or save prompt, a macOS app-modal panel), and `blocked` marks a window that waits for such a window or for a macOS sheet. `ui.active_window` answers `window: null` when the foreground window cannot be read. `windows.close` waits up to 2 s and answers `closed: true`, or `closed: false` with `reason: still_open` (and `blocked: true` when a sheet or dialog holds the window) when the app keeps the window open, for example to ask about unsaved changes. Use `ui.windows`, `ui.target`, `ui.active_window`, `ui.active_application`, `alert.present`, `alert.accept`, `alert.deny`, and `alert.dismiss` to inspect and control native system pickers (Android `DocumentsUI`, Photo Picker, Share Sheet, Permission Controller; iOS `PHPicker`, `UIDocumentPicker`, Share Sheet, SpringBoard alerts), modals, and iPad popovers (including outside-tap dismissal when UIKit omits a Cancel button). On Android, an app's own `AlertDialog` (platform, AppCompat or Material) is drawn in an ordinary application window, so it is recognized by its layout instead: framework button ids `android:id/button1`, `button2` and `button3` together with the dialog's title, message or panel ids in one window. It is reported as `type: "dialog"` with its title, message and buttons, each button carrying `kind: positive`, `negative` or `neutral`. When no button label matches, `alert.accept` presses the positive button and `alert.deny` and `alert.dismiss` press the negative one, so a dialog that says `EXIT`/`OK` or `Later` works in any language. Other app-drawn overlays (bottom sheets, Compose dialogs without these ids, custom popups) are not alerts: drive them with `element.click`. On Linux, Windows and macOS, a window is an alert only when the tree marks it: an `alert`, `dialog` or `sheet` role, `properties.modal` (a Windows message box or save prompt, a macOS app-modal or system dialog), or a macOS system prompt window named `alert`. An ordinary window, such as a Settings window, is never inferred to be a dialog from its size, and an open menu is not an alert: read it with `tree.snapshot`.

Use `screenshot.capture` (`wait_stable_ms`, `bind_snapshot`, `region`, `timeout_ms`) to capture stability-checked screenshots bound to `snapshot_id`, `action_id`, viewport, and `harness_revision`, then fetch the PNG from `GET /v2/screenshot/latest`. The image is always the full screen: `region` is the rectangle that `wait_stable_ms` watches for stability, not a crop. With `include_base64: true` the PNG is in the result's `base64` field. To read a part of the screen, crop the PNG on the client.

Use `device.info`, `device.configure`, `device.rotate`, `device.orientation`, `keyboard.visible`, `keyboard.dismiss`, `text.replace`, `text.clear`, `pointer.double_tap`, `pointer.long_press`, `pointer.swipe`, and full app lifecycle commands (`app.status`, `app.wait_ready`, `app.background`, `app.foreground`, `app.suspend`, `app.resume`, `app.terminate`, `app.kill` with `preserve_state`) where advertised by `GET /v2/capabilities`.

`element.set_value` reads the control back after typing and answers `value_verification`: `verified` when it shows the value, `unverified` for a password field or a control without a readable value, `different` (with the shown `value`) when it shows something else, and `unchanged` with `applied: false` when it still shows its old value, as a Win32 combo box that only opened its list did.

Structured error codes distinguish `invalid_arguments` (400, with rejected field), `element_not_found` (404, including `element.wait` timeouts when no element matched), `ambiguous_selector` (409), `stale_snapshot` (409), `request_conflict` (409), `value_mismatch` (409, a desktop spin box or stepper did not take the requested value), `state_mismatch` (409, `element.toggle` left the control in the other state than `target_state`), `text_mismatch` (409, the field does not hold the requested text after native typing or a desktop clear/replace; `details` carries `requested`, `field_value`, `field`, `method`, and `reason`: `unchanged` or `different`), `session_ended` (410), `element_not_visible` (422), `element_not_actionable` (422, with `reason`: `disabled`/`behind_modal`/`offscreen`, or `state_unreadable` when `element.toggle` has a `target_state` but the control exposes no checked state, so nothing is clicked), `observation_incomplete` (422), `assertion_failed` (422), `driver_not_ready` / `app_not_ready` (503, `retryable: true`), `driver_timeout` (504), and client-side `action_outcome_unknown` / `session_disconnected`. See [capabilities-matrix.md](capabilities-matrix.md) for the exact code-generated driver matrix.

```json
{
  "steps": [
    {"command":"element.wait","params":{"selector":{"name":"Save","visible":true,"enabled":true},"state":"present","timeout_ms":4000}},
    {"command":"keyboard.press","params":{"keys":["ctrl","s"]}},
    {"command":"element.assert","params":{"selector":{"name":"Unsaved changes"},"state":"absent"}}
  ],
  "request_id":"save-note-1"
}
```

Use the correct platform modifier, such as `command` on macOS and the visible iOS Simulator. An absence assertion fails when a truncated tree cannot establish absence. A batch validates every command and argument shape before applying any step. If an action then fails during execution, the batch stops and reports the completed count. Earlier steps remain applied. Capture fresh state before deciding how to recover. The wait timeout covers polling and may be exceeded by an individual native observation already in progress.

### Compact observations, snapshot diffs, automatic UI settling, and device isolation (v4.1+)

- **Token-efficient observations (`tree.snapshot`)**: Pass `format: "compact"` or `format: "summary"` alongside optional `interactive_only`, `visible_only`, `max_depth`, `scope_selector`, `properties`, `max_text_len`, `ref_all`, and `force_refresh`. Compact snapshots fold redundant containers, promote labels onto unlabeled Compose/UIKit buttons, strip invisible BiDi formatting marks while preserving Arabic/Unicode/RTL and grapheme clusters, and mint short stable element references (`@e1`, `@e2`, or generation-pinned `@e1-s1024`) usable directly via `ref` on `element.*` and `text.*` commands. Omitting `format` (or `format: "full"`) preserves the complete diagnostic snapshot schema.
- **Keyed structural snapshot diffs (`tree.diff`)**: Pass optional `from_generation` or `from_snapshot_id` to receive incremental `added`, `removed`, `modified` (with field deltas), `reordered`, `focus_changed`, and `window_changed` entries plus compact text diff output. Stable `@eN` refs carry forward on the same screen; screen/app/viewport swaps or high churn (>65%) automatically recover with `mode: "full_recovery"`.
- **Automatic UI settling (`ui.settle` & post-action options)**: Settle UI automatically via `ui.settle` (`mode`: `off`, `fast`, `normal`, `strict`, `target`) or inline on mutating commands via `settle`, `settle_quiet_ms`, `settle_timeout_ms`, `return_diff: true`, or `return_snapshot: "compact"`. Combines native event-sequence idle signals (from the persistent Android Accessibility daemon) with adaptive tree stability and **volatile-widget quarantine** so continuous animations, clocks, and progress spinners do not block settling.
- **Persistent Android Accessibility daemon & hybrid iOS XCTest runner**: On Android, `android-a11y-daemon: '1'` replaces repeated `uiautomator dump` XML subprocesses with an unrooted persistent `Instrumentation` daemon communicating direct UTF-8 JSON over an authenticated abstract Unix socket, with automatic fallback to `uiautomator dump`. On iOS, `ios-xctest-url` connects `UitaXCTestRunner` for cross-process `AXRemoteElement` sheets (`UIDocumentPickerViewController`, `com.apple.DocumentsApp`) and physical iOS devices.
- **Decentralized device isolation & Human Takeover**: Use `device.reserve`, `device.heartbeat`, `device.release`, `device.transfer`, `device.reservations` and `takeover.start`, `takeover.release`, `takeover.status` (or `POST /v1/takeover/start`, `/v1/takeover/release`, `GET /v1/takeover/status`). Zero central daemon required: short-lived kernel file locks + atomic `state.json` enforce strictly monotonic fencing tokens, automatic dead-PID recovery, and safe Human Takeover pausing (`423 human_takeover_active`) without dropping the agent's lease.

### Visual evidence

Use `visual.sample` for a reference frame or a rectangle of the screen. `visual.wait` compares that reference with the current image and reports average RGB channel difference on a reduced sample. Supply a region that excludes clocks, spinners, or unrelated UI. A stable condition requires remaining below the threshold for at least half a second. Use an app-specific assertion or inspect the resulting image to establish the intended change. A difference score alone only establishes pixel change.

Start recording with `recording.start`, drive the app, and call `recording.stop`. Download `/v2/recording` or use the Python client's recording command. Each recording is limited to 30 seconds at up to two frames per second. Captures can skip frames during a command. The GIF remains in memory and requires the session token. It is available only while the session is live.

### Gestures, apps, and files

Pointer coordinates are pixels measured from the top-left of the latest screenshot. The desktop driver provides pointer motion, click counts, hold, mouse buttons, scrolling, dragging, and native window commands. On Linux, `windows.move_resize` answers the `bounds` the window ended at, because the window manager can offset it by its decorations (Openbox: +1, +20). Android's default ADB driver uses single-touch events, with absolute orientation controls through `device.orientation`. The visible iOS Simulator has `device.rotate` for a relative quarter-turn and `pointer.pinch` for the Simulator's mirrored two-finger gesture. Place the cursor on one side of the simulator's gesture center and move out to spread or in to contract. Capture again after rotating. Use app-specific state to verify a gesture took effect.

`pointer.swipe` takes `x`, `y` (start), `end_x`, `end_y` (end), and optional `duration_ms` (50–5000) and `steps` (1–200), in screenshot pixels. `x1`/`y1`/`x2`/`y2` answer `400 invalid_arguments`. For example, `{"command": "pointer.swipe", "params": {"x": 540, "y": 1800, "end_x": 540, "end_y": 600, "duration_ms": 300}}` scrolls an Android list up by one screen.

`keyboard.press` takes `keys`, a chord of key names held together, for example `["ctrl", "s"]`. Key names are the same on every target, and some mean a text key rather than a device button. On Android:

| Key name | Android key | Meaning |
| --- | --- | --- |
| `home`, `end` | `MOVE_HOME`, `MOVE_END` | Text caret to line start or end, **not** the Home button |
| `devicehome` | `HOME` | The device Home button |
| `back` | `BACK` | The system Back button |
| `appswitch` | `APP_SWITCH` | Recent apps |
| `volumeup`, `volumedown` | `VOLUME_UP`, `VOLUME_DOWN` | Volume buttons |
| `menu` | `MENU` | Menu key |
| `enter`, `tab`, `esc`, `space` | `ENTER`, `TAB`, `ESCAPE`, `SPACE` | Text and focus keys |
| `backspace`, `delete` | `DEL`, `FORWARD_DEL` | Delete before or after the caret |
| `up`, `down`, `left`, `right` (or `arrowup` …) | `DPAD_*` | Focus and caret movement |
| `pageup`, `pagedown`, `insert`, `capslock`, `numlock`, `scrolllock`, `printscreen`, `pause` | matching `KEYCODE_*` | |
| `ctrl`, `shift`, `alt`, `meta` | `*_LEFT` | Modifiers |
| `a`–`z`, `0`–`9`, `f1`–`f12`, `-`, `+` | matching `KEYCODE_*` | |

Raw Android key code names such as `KEYCODE_HOME` or `android_home` answer `400 invalid_arguments`. The aliases `control`, `command`/`cmd`, `option`, `escape`, `return`, `del` and `spacebar` work on every target. Key names are letters, digits, `_`, `+` and `-`, so a punctuation key is named: `comma`, `period`, `slash`, `semicolon`, `apostrophe`, `backtick`, `minus`, `equal`, `leftbracket`, `rightbracket` and `backslash` on Linux, Windows and macOS. `["command", "comma"]` opens macOS Settings; `["command", ","]` answers `400 invalid_arguments` with `reason: invalid_pattern`.

Positive `pointer.scroll` offsets move through content to the right or down. Each backend converts the offsets into its native wheel or touch movement. Use short increments and check the resulting viewport when the item you need is off screen.

Appium provides `pointer.gesture` for synchronized touch tracks when configured. A touch track starts with a point at zero milliseconds. All tracks share the same sequence of segment durations.

On desktop, configure a fixed command for a process the session should own. This enables `app.status`, `app.launch`, `app.close`, and `app.restart` for that ID. Use an executable that stays associated with the app process. Capture current windows separately with `windows.list`; process exit alone does not establish that the app's UI is ready.

```yaml
desktop-apps: '{"test-app":{"argv":["/absolute/path/to/app","--test-mode"]}}'
```

Allowlist mobile app IDs in `app-ids` to use app launch, close, restart, reset, or uninstall where advertised. Use `app-installs` to map approved IDs to test package paths configured by the workflow. Clients request an ID. They do not supply a package path. Deep links are restricted to configured schemes. State-reset and uninstall operations are destructive to the test app's local data.

On desktops, enable `file-exchange: '1'` to stage base64 test files in a private temporary directory and read app-generated files back. The launch script receives `UI_TEST_EXCHANGE_DIR`. `files.list` returns the directory and plain names, `files.stage` creates a new file, and `files.read` returns bytes in base64. Use an ordinary UI action or a native file dialog to work with these files. Upload JSON is limited to 44,000 base64 characters. A download is limited to 128 KiB. The exchange accepts up to 24 entries and rejects traversal and linked files. Mobile device files are outside this desktop exchange.

### Recovery and concurrency

One driver operation controls a given runner at a time. Retry temporary `429 session_busy` responses with the same request ID, or wait for the active action to finish. Independent runner jobs have separate sessions and credentials. The latest 64 identified responses can be replayed in the same session. Reusing an ID with changed arguments returns `409 request_conflict`. When the original response is unavailable, the runner returns `409 replay_unavailable` without applying the action again. The runner retains up to 65,536 accepted request IDs in a session. If that budget is exhausted, new IDs receive `503 request_id_limit`. Start a fresh session to renew the budget. Use an ID with every mutation that may need to be retried.

Operation failures include `unsupported_command`, `invalid_arguments`, `stale_snapshot`, `target_not_found`, `driver_timeout`, `condition_timeout`, and `assertion_failed`. A job expiry invalidates the credential and terminates the connector. Start a new job and get a fresh connection artifact when the session ends. The client cannot carry state or replay IDs between runners.

For delayed UI transitions, wait on a specific semantic or visual condition with a bounded timeout. For virtualized lists, observe current items, scroll in bounded steps, and re-resolve the item after each scroll. For dialogs and app permission prompts, first inspect the frontmost window or device image. Coordinate actions operate inside the current screenshot and cannot infer the intended UI element.

## Optional runner-local Appium

Supply `webdriver-url` and trusted `webdriver-capabilities` to use an Appium server started by the consumer workflow on the same runner. Bind Appium to loopback and install an appropriate driver. The connector routes only to this action's authenticated HTTP API. Appium's API and insecure extensions are outside the remote command contract. Keep insecure Appium server features disabled.

```yaml
webdriver-url: http://127.0.0.1:4723
webdriver-capabilities: >-
  {"platformName":"Android","appium:automationName":"UiAutomator2","appium:appPackage":"dev.example.TestApp"}
```

The action selects the same device for Appium, screenshots, and native helpers. The Appium adapter uses W3C touch input and the page source, then destroys its session at teardown. Startup depends on the Appium version, Xcode, and the test application. The hosted iOS setup uses a pinned prebuilt WebDriverAgent. It has verified semantic targeting, W3C gestures, and Unicode through the native Paste menu. Discover commands with `GET /v2/capabilities`. The default visible-Simulator backend exposes `text.insert` for direct entry. [Hosted iOS Appium setup and evidence](../verification/v2/ios-appium/) · [WebDriver routes](https://appium.io/docs/en/latest/reference/api/webdriver/) · [XCUITest driver](https://appium.github.io/appium-xcuitest-driver/latest/reference/capabilities/)

## Optional iOS Simulator accessibility

The native AXe mode exposes Simulator application elements and a screenshot in the same device coordinate space. It supports unique element targeting, text assertions, Unicode paste, hardware-key chords, and simulated scroll and drag. Use the visible Simulator mode for host dialogs and the Simulator's mirrored pinch gesture. The AXe view captures the simulated device display.

Install the pinned `AXe` executable and its bundled frameworks on the GitHub runner. Select an explicit device UDID, boot that simulator, open its Simulator window, install and launch the application, and wait for `axe describe-ui --udid "$UI_DEVICE"` to show the application. Attach the action by supplying `target: ios`, `device`, and the absolute `ios-axe-path`. Follow the hosted workflow for the tested action SHA, the release checksum, and the readiness approach. The agent still uses the same token, HTTPS connection artifact, and standard-library client. [Hosted workflow](../.github/workflows/ios-ax.yml) · [AXe release](https://github.com/cameroncooke/AXe/releases/tag/v2.1.1)

## Connection options

The [transport guide](transports.md) covers Quick Tunnel, Named Tunnel with Cloudflare Access, private networking, and same-runner access. The UI commands and session credentials work the same way across transports.

## Operational checks

| Signal | Check |
| --- | --- |
| Connection artifact is missing | Inspect the app launch and readiness steps, selected emulator or simulator, then the tunnel registration message. A valid ready command should detect the state the agent needs. |
| The first screenshot is blank | Check for the expected foreground window or activity, and inspect the application's own startup log. In a Linux workflow, confirm its renderer can use the configured X display. |
| HTTP 401 | Check the private token file and the connection artifact for this run. Use a new token per session. |
| HTTP 429 from a command | Wait briefly and retry with the same request ID. Keep one writer per session. |
| HTTP 410 or Cloudflare 530 | Check the job status and remaining time. An expired or cancelled runner needs a fresh job. |
| Expected element is missing | Inspect a current screenshot and the source exposed by the platform. Check focus, popups, the viewport, and whether the relevant native framework exports that element. |
| Visual assertion misses a change | Capture the correct current rectangle. Use a deterministic region and pair the pixel observation with an app-specific check. |

## Development and releases

The composite action starts the loopback listener and publishes connection metadata, then its hold step renews a short lease while the job is alive. The session owns request authentication, expiry, and driver serialization. The automation layer handles schemas, replay, visual evidence, and selectors. The platform adapters translate typed operations into native events. Keep the action bearer and any Cloudflare credentials in their separate trust boundaries.

The gesture adapter uses WebDriver's synchronized action ticks. The agent workflow adopts explicit wait conditions and re-observation before targeting a control. Accessible bounds can still be obscured by a transient dialog, so pair native element assertions with the screenshot where focus or overlapping UI matters. [WebDriver actions](https://www.w3.org/TR/webdriver2/#actions) · [Playwright actionability checks](https://playwright.dev/docs/actionability)

Run the same portable tests as the hosted regression workflow before changing the action pin.

```bash
python3 -m pip install Pillow==12.2.0
python3 -m unittest discover -s tests -v
```

The normal pull-request checks run across Windows, macOS, and Linux. Emulator, simulator, upstream application, and timed-session workflows run on demand. Reuse verified upstream binaries when available and verify their content hashes. The release pin is a full action commit shown in the consumer examples. Publish a new pin when its supported targets have external checks and retained observations. Preserve existing endpoint behavior within its API version and evolve optional operations through capability discovery. [CI workflow](../.github/workflows/tests.yml) · [Hosted evidence](../verification/v2/README.md)
