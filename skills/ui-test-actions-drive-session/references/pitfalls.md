# Pitfalls: Do / Don't

These rules come from DeepSeek agents that drove real apps through ui-test-actions on hosted runners: Notepad++, Notepad Next, CotEditor, Markor, and iOS apps on CoreSimulator and `x86sim`. The issue numbers are the defects those runs found.

| Do | Don't |
| --- | --- |
| Read `capabilities` and send only the advertised commands | Assume every backend has `keyboard.type` or `element.set_text`. Text entry is `text.insert` / `text.replace` / `text.clear` / `element.set_value` |
| Re-snapshot (or `tree.diff`) after every mutation before reusing `@eN` | Reuse a ref after a click. `409 stale_snapshot` with `ref_from_older_snapshot` means the ref is old (#94) |
| On a `404` for a visible element, `element.wait` for it or use a selector, then retry once | Loop the same failing call more than 3 times |
| Use `keyboard.press {"keys": ["devicehome"]}` for Android Home, `back` for Back, `appswitch` for Recents | Send `KEYCODE_HOME` / `android_home` (400), or `home` and expect the launcher: it moves the caret (#96) |
| `pointer.swipe {"x", "y", "end_x", "end_y", "duration_ms"}` | `x1/y1/x2/y2` (400) |
| Read `element.find` as `{"matched": n, "nodes": [...]}` | Look for `matches` / `elements` |
| Put `visible` / `enabled` at the top level of a selector | `{"properties": {"visible": true}}` (400) |
| Check `text_verification`. `unverified` means confirm another way | Trust `ok: true` from a desktop clear or replace on a field nobody read back (#92) |
| Give `text.*` a `selector` / `ref` so the runner focuses the field first | Type into whatever happens to have focus |
| Read the size again after `device.orientation` / `device.rotate` | Use pre-rotation coordinates (#91) |
| Use `alert.present` for system alerts, Android `AlertDialog`s and desktop message boxes (#95, #100) | Conclude "no dialog" from `alert.present` on a Compose dialog or bottom sheet without these ids. Look at the tree |
| On desktop, pass a `ui.windows` id as `window_id`, and focus a background window first | Expect an inactive window in the tree (404 `window_not_in_tree`, #97) |
| `element.adjust {"value": 3}` on a spin box. It types 3 and reads it back (#98) | Send `percent` to a spin box, or treat `after_value == before_value` as success |
| Use `meta` on macOS and `ctrl` on Windows and Linux | Send `ctrl+s` to a macOS app |
| `extend(30)` before `seconds_remaining` drops below 600 | Call `close_session` on a session someone else is watching |
| On `423 human_takeover_active`, pause and poll `takeover_status` every 5 s | Keep sending input. A person is using the screen |
| On `502 action_outcome_unknown`, call `action_status(request_id)` or read the state back | Repeat a non-idempotent action blind |
| On `429 session_busy`, retry with the same `request_id` | Send overlapping commands from several threads |
| Pass the token file path | Print, log or upload the token, or put it in a URL |
| Pace actions 1.5–2.5 s apart when someone watches | Stream Live View frames into the model. Use `screenshot()` |
| Expect Scintilla editors and Qt file dialogs to hide their text, and verify through the status bar, button state or a clipboard sentinel | Report "field empty" from a node that never exposes a value |
| Take the first snapshot after the app is up. On Linux the runner re-reads an empty AT-SPI tree (#99) | Treat one empty tree as proof that nothing is drawn |
| Give `index` to `element.assert` and `element.wait` when two controls share a name. A `checked`/`selected` state or an `expected` check must hold for every match | Read `satisfied: true` with `matched: 2` as proof about one particular control |
| Use `element.adjust` with `direction` or `value` on a stepper (`role: incrementor`). It clicks the arrows and verifies the value | Use `percent` on a stepper (400), or drag a stepper with `pointer.drag` |
| Check `closed` in the `windows.close` answer. With `still_open`, find the prompt with `alert.present` or a screenshot | Assume a window is gone because `windows.close` returned 200 |
| Read `value_verification` after `element.set_value` (`verified`, `different`, `unchanged`, `unverified`) | Treat `applied: true` alone as proof the control shows the value |
| On desktop, name punctuation keys in `keyboard.press`: `comma`, `period`, `slash`, `semicolon`, … | Send `","` or other punctuation as a key in a combination (400 `invalid_pattern`) |
| Open menus with `element.click` on `menubaritem`/`menuitem` nodes (macOS menu bar, Windows MSAA menus), then re-snapshot to see the open menu | Guess menu coordinates with `pointer.click` |
| File issues only in `ui-test-actions/ui-test-actions`, after searching for duplicates | File issues on the apps you tested |
