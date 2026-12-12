# Command cheat sheet

Parameters come from `contract.py`. **Bold** parameters are required. Each command accepts only the parameters listed: anything else answers `400 invalid_arguments` and names the rejected field. Each backend advertises its own subset in `capabilities`, so always check there before sending a command.

**Element targets** (`selector`, `ref`, `id` + `snapshot_id`, `index`) are accepted by every `element.*` command and by `text.*`. **Post-action fields** (`settle`: `off`/`fast`/`normal`/`strict`/`target`, `settle_quiet_ms`, `settle_timeout_ms`, `return_diff`, `return_snapshot`: `none`/`compact`/`summary`/`full`) are accepted by every mutating command.

## Observe

| Command | Parameters | Notes |
| --- | --- | --- |
| `tree.snapshot` | `format` (`full`/`compact`/`summary`), `interactive_only`, `visible_only`, `max_depth`, `scope_selector`, `window_id`, `scope`, `include_hidden`, `limit`, `properties`, `max_text_len`, `ref_all`, `force_refresh`, `wait_idle_ms` | `compact` mints `@eN` refs. On desktop, `window_id` takes a `ui.windows` id |
| `tree.diff` | `from_generation` or `from_snapshot_id`, `format`, `force_refresh`, `window_id`, `scope` | Changes since a snapshot. Cheaper than a new snapshot |
| `element.find` | **`selector`**, `window_id`, `scope`, `include_hidden` | → `{"matched", "snapshot_id", "nodes", "satisfied", "mismatches"}` |
| `element.wait` | `state`, `expected`, `timeout_ms` (≤ 30000), `interval_ms` | States: `present`, `absent`, `visible`, `hidden`, `enabled`, `disabled`, `actionable`, `focused`, `checked`, `unchecked`, `selected`, `unselected` |
| `element.assert` | `state`, `expected` | `expected`: `text`, `label`, `value`, `numeric_value`, `min_value`, `max_value`, `checked`, `selected`, `focused`, `enabled`, `visible`, `actionable`, … Values are strings; numbers go in `numeric_value` |
| `ui.settle` | `mode`, `quiet_ms`, `timeout_ms`, `target_selector`, `return_format` | Waits until the UI is quiet |
| `screenshot.capture` | `wait_stable_ms`, `bind_snapshot`, `region`, `timeout_ms`, `threshold` | Then `GET /v2/screenshot/latest`, or use SDK `screenshot()` |
| `ui.windows`, `ui.active_window`, `ui.active_application`, `ui.target` | `ui.target`: `window_id`, `owner_app`, `scope` | |
| `device.info`, `keyboard.visible`, `clipboard.get`, `performance.observations` | | |

## Act on elements

| Command | Parameters | Notes |
| --- | --- | --- |
| `element.click` | `button`, `count`, `hold_ms`, `interval_ms` | Refuses disabled, hidden, offscreen or modal-covered targets (422 with `reason`) |
| `element.toggle` | `target_state` | |
| `element.adjust` | `value`, `percent`, `direction` (`increment`/`decrement`), `steps` | A desktop spin box takes `value` as the number to show, typed and read back (`409 value_mismatch`). A slider takes a fraction (0–1) or a percent |
| `element.set_value` | **`value`**, `replace` | |
| `element.focus` | | |
| `element.scroll` | **`direction`**, `distance`, `duration_ms` | Scrolls inside the element's container |
| `element.scroll_into_view` | **`selector`**, `container_selector`, `direction`, `max_scrolls`, `step_distance` | |
| `element.scroll_to_start` / `_to_end` | `direction`, `max_scrolls` | |
| `element.drag` | `target_selector` / `target_ref` / `target_id`, or `dx`/`dy`, or `end_x`/`end_y`; `duration_ms`, `steps`, `hold_ms` | |
| `element.perform_action` | **`action`**, `args` | Semantic actions (`click`, `long_click`, `toggle`, `focus`, `increment`, `set_value`, `clear`, `scroll_forward`, `dismiss`) |

## Text and keys

| Command | Parameters | Notes |
| --- | --- | --- |
| `text.insert` | **`text`**, `replace`, `method`, `verify_focus`, `verify_text` | Answers `text_verification` where the backend can read the field back |
| `text.replace` | **`text`**, `method`, `verify_focus`, `verify_text` | |
| `text.clear` | `verify_text` | Desktop: `verified` / `unverified` / `409 text_mismatch` (`not_cleared`) |
| `keyboard.press` | **`keys`** (1–5 names held together) | Android: `devicehome`, `back`, `appswitch`; `home`/`end` are caret keys |
| `keyboard.dismiss` | | |
| `clipboard.set` | **`text`** | `x86sim`: the guest pasteboard, at most 16 KiB |

## Pointer (screenshot pixels from the top-left)

| Command | Parameters |
| --- | --- |
| `pointer.click` | **`x`**, **`y`**, `button`, `count`, `hold_ms`, `interval_ms` |
| `pointer.double_tap` | **`x`**, **`y`**, `interval_ms`, `hold_ms` |
| `pointer.long_press` | **`x`**, **`y`**, `duration_ms` |
| `pointer.swipe` | **`x`**, **`y`**, **`end_x`**, **`end_y`**, `duration_ms` (50–5000), `steps` |
| `pointer.drag` | **`x`**, **`y`**, **`end_x`**, **`end_y`**, `button`, `duration_ms`, `steps`, `hold_ms`, `end_hold_ms`, `points` |
| `pointer.scroll` | **`x`**, **`y`**, `dx`, `dy` (−30…30; positive is right/down) |
| `pointer.pinch` | **`x`**, **`y`**, **`end_x`**, **`end_y`**, `duration_ms` (visible iOS Simulator) |
| `pointer.move` | **`x`**, **`y`**, `duration_ms` |
| `pointer.gesture` | **`tracks`** |

## Dialogs, windows, device

| Command | Parameters | Notes |
| --- | --- | --- |
| `alert.present` | | `{present, type, title, message, buttons[{label, kind?}], has_cancel, outside_tap_point, …}` |
| `alert.accept` / `alert.deny` | `label`, `timeout_ms` | Android `AlertDialog`: the positive or negative button when no label matches |
| `alert.dismiss` | `timeout_ms` | Cancel/Close, then the negative button, then an outside tap |
| `windows.list`, `windows.focus` | `id` | Desktop. `ui.windows` rows carry `owner_app`, `active` (the foreground window only), `modal` and `blocked` |
| `windows.close` | **`id`** | Desktop. Answers `closed: true`, or `closed: false` with `reason: still_open` (and `blocked: true` while a prompt or sheet holds it) |
| `windows.move_resize` | **`id`**, **`x`**, **`y`**, **`width`**, **`height`** | Linux answers the `bounds` the window ended at |
| `device.orientation` | **`orientation`**, `wait_settled_ms` | Re-read the size afterwards |
| `device.rotate` | **`direction`**, `wait_settled_ms` | |
| `device.configure` | `appearance`, `font_scale`, `orientation` | |
| `device.biometric` | **`action`** (`enroll`, `unenroll`, `match`, `reject`, `non_match`), `biometry` | Simulator and `x86sim` only; physical iOS answers 422 |

## Apps (only `app-ids` the workflow allowlisted)

`app.launch` / `app.restart` / `app.foreground` / `app.resume` (**`id`**, `wait_ready`, `timeout_ms`) · `app.wait_ready` (**`id`**, `timeout_ms`, `require_tree`, `stable_ms`) · `app.status` · `app.background` · `app.suspend` · `app.terminate` · `app.kill` (`preserve_state`) · `app.close` · `app.install` · `app.uninstall` · `app.reset` · `app.metrics` · `app.permission.set` (**`id`**, **`permission`**, **`state`**) · `app.locale.set` (**`id`**, **`locale`**) · `app.deeplink` (**`url`**, approved schemes only)

## Session, takeover, evidence

`takeover.start` (`reason`, `ttl_ms`, `drain_timeout_ms`) · `takeover.status` · `takeover.release` (`hold_id`) · `recording.start` (`duration_seconds`) / `recording.stop` · `trace.start` (`capture_text`) / `trace.stop` · `files.stage` / `files.read` / `files.list` (with `file-exchange: '1'`) · `network.profile.set` / `get` / `reset` · `visual.sample` / `visual.wait` · `diagnostics.sources` / `diagnostics.events`

## Error codes to branch on

| Status | Code | What to do |
| --- | --- | --- |
| 400 | `invalid_arguments` | Fix the field named in `details` |
| 404 | `element_not_found` | Wait or re-snapshot, retry once. With `reason: window_not_found`, read ids from `ui.windows` |
| 409 | `ambiguous_selector` | Narrow it with `index`, `within`, or a more specific key |
| 409 | `stale_snapshot` | Re-snapshot and use the new ref |
| 409 | `text_mismatch` / `value_mismatch` | The field did not take the input. Inspect `details`, do not retry blind |
| 409 | `state_mismatch` | `element.toggle` with `target_state` ended in the other state |
| 422 | `element_not_actionable` with `reason: state_unreadable` | `target_state` was given but the control's state cannot be read. Nothing was clicked: check a screenshot and use a plain `element.click` |
| 422 | `element_not_actionable` / `element_not_visible` | Scroll it into view, close the covering modal, or wait for it to be enabled |
| 422 | `assertion_failed` | A real failure. Report it |
| 423 | `human_takeover_active` | Pause and poll `takeover.status` |
| 429 | `session_busy` | Retry with the same `request_id` |
| 502 | `action_outcome_unknown` | `action_status(request_id)` or read the state back first |
| 503 | `driver_not_ready` / `app_not_ready` | Retryable. Wait |
