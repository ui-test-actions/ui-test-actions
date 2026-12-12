---
name: ui-test-actions-drive-session
description: Drive a live ui-test-actions session (desktop, Android, iOS Simulator, iOS on Linux x86sim, or remote physical iOS) from an agent through MCP, ui.py, the Python SDK (ui_sdk.LiveUI) or the TypeScript SDK. Covers capabilities, compact snapshots and @eN ref freshness, selectors and element.find, settle and diffs, pointer.swipe and keyboard key names, verified text entry and password safety, alerts and dialogs, device.biometric, Live View (ui_live, ui.py watch) and Human Takeover (HTTP 423), and the Structured Defect & Friction Report.
---

# `ui-test-actions-drive-session`: drive a live UI session from an agent

Use this skill whenever an agent controls an app that runs inside a `ui-test-actions` session: it reads the screen, acts, verifies and reports. To start a session on GitHub Actions first, use [`ui-test-actions-ci-sessions`](../ui-test-actions-ci-sessions/SKILL.md).

## 1. Strict rules
- **The session token is a secret.** Pass only the token *file* path (`0600`). Never print, log, echo, upload or put the token in a URL, a command line or a report. The workflow sees only its SHA-256 digest.
- **Read `capabilities` first, and send only the commands it advertises.** Each backend advertises a different set, and every command carries a JSON parameter schema.
- **Never call `close_session`** unless you started the session yourself and are done. Keep it alive with `extend(minutes)` (1–60 at a time, up to the cap) before `seconds_remaining` drops under about 10 minutes.
- **Re-observe after every mutation.** A click, key press or text command expires unpinned refs. Take a fresh `tree.snapshot` or `tree.diff` before you reuse `@eN`.
- **Verify outcomes instead of trusting `ok: true`.** Read the field back, assert the element, or take a screenshot. Check `text_verification` and `value_verification` when they are present.
- **Report issues only in `ui-test-actions/ui-test-actions`.** Never file issues on the repositories of the apps you test.
- **Pace for people.** When someone watches Live View, leave about 1.5–2.5 s between UI actions.

## 2. Pick a client

```text
Is the agent an MCP host (Claude Code, an IDE agent, ...)?
├── yes → mcp_server.py --sessions sessions.json   (tools ui_*; no token reaches the model)
└── no → Is it a script?
         ├── Python     → ui_sdk.LiveUI.open(connection.json, token_file)      (one device)
         │                ui_sdk.SessionGroup.open(manifest)                   (2–6 devices)
         ├── TypeScript → sdk/typescript UiTestClient.open({sessions, server: "mcp_server.py"})
         └── shell      → python3 ui.py --sessions sessions.json <command> <device>
                          python3 agent.py connection.json --token-file TOKEN_FILE <command>
```

Run every client from the **same revision as the action** (`@v5` → check out the matching tag). Templates: [`templates/agent_session.py`](templates/agent_session.py), [`templates/agent_session.ts`](templates/agent_session.ts), [`templates/mcp-config.json`](templates/mcp-config.json).

## 3. The loop: observe → act → settle → verify

1. **Observe.** `tree.snapshot {"format": "compact", "interactive_only": true}` (SDK `inspect(format="compact", interactive_only=True)`, MCP `ui_inspect`). Compact output mints refs: `@e12` (unpinned) or `@e12-s7` (pinned to generation 7).
2. **Act** on a ref or a selector: `element.click {"ref": "@e12"}`, `element.click {"selector": {"role": "button", "label": "Save"}}`.
3. **Settle** inline: add `"settle": "fast"` (or `normal`, `strict`, `target`) and `"return_diff": true` to the mutating command, or call `ui.settle` / `ui_settle`.
4. **Verify** with `element.assert` / `element.wait`, or by reading back the value. Use `screenshot.capture` when the tree cannot show the result.

Ref freshness ([`references/selectors-and-refs.md`](references/selectors-and-refs.md)):

```text
Got a ref from a snapshot?
├── Has the UI changed since then (you or the app mutated it)?
│   ├── no  → use it
│   └── yes → re-snapshot or tree.diff {"from_generation": G}, then use the new ref
├── 409 stale_snapshot (reason ref_from_older_snapshot:… or expired)  → re-snapshot, retry once
├── 404 element_not_found on something you can see  → element.wait {state: "present"} or a
│        selector instead of the ref, retry once (the runner re-checks against a fresh tree first)
└── 409 ambiguous_selector → add index, within, or a more specific key
```

## 4. Cheat sheet
The full list with parameters is in [`references/command-cheatsheet.md`](references/command-cheatsheet.md). The calls that trip agents up most:

| Need | Call |
| --- | --- |
| Find elements | `element.find {"selector": {...}}` → `{"matched": n, "nodes": [...], "snapshot_id": ...}` (not `matches`/`elements`) |
| Visible only | `{"selector": {"role": "button", "visible": true}}`: `visible`/`enabled` are top-level keys, not inside `properties` |
| Swipe | `pointer.swipe {"x": 540, "y": 1800, "end_x": 540, "end_y": 600, "duration_ms": 300}` (not `x1/y1/x2/y2`) |
| Android Home button | `keyboard.press {"keys": ["devicehome"]}`. `home`/`end` move the text caret. Also `back`, `appswitch` |
| Replace text | `text.replace {"selector": {...}, "text": "new"}`, then check `text_verification` |
| Clear a field | `text.clear {"selector": {...}}`: `verified`, `unverified`, or `409 text_mismatch` (`reason: not_cleared`) |
| Spin box / slider | `element.adjust {"selector": {...}, "value": 3}`: a number on a spin box, a fraction or percent on a slider |
| Dialogs | `alert.present` → `alert.accept` / `alert.deny` / `alert.dismiss` (Android app `AlertDialog`s included) |
| Biometrics (simulator only) | `device.biometric {"action": "enroll"}`, then `match` or `reject` |
| Keep alive | `extend(30)` / `ui_extend` |
| Hand the screen to a person | MCP `ui_live {"action": "watch"}`, or `python3 ui.py --sessions sessions.json watch` |

## 5. Text entry and passwords
- Focus comes from the target. Pass a `selector`, `ref` or `id` to `text.insert`/`text.replace`/`text.clear` so the runner focuses that field first.
- Read the `text_verification` result:
  - `verified`: the field holds the text.
  - `unverified`: the field cannot be read back. This happens for password fields, toolkits with no accessibility value (the X11 Tk Entry), and values over the tree's read limit. On iOS it also happens when an untargeted `text.insert` reached no focused field. Target the field with `selector`, `id` or `ref` so a lost insert fails as `unchanged`, and check an `unverified` result another way.
  - `409 text_mismatch`: the field holds something else. `details.reason` is `not_cleared`, `unchanged` or `different`.
- On desktop, `replace: true` and `text.clear` select all with `ctrl+a` (`cmd+a` on macOS). When the field is readable and still holds old text, the runner selects the text by line instead and answers `text_fallback: line_selection`.
- **Passwords:** a password field's value is never returned, compared or logged, and the clipboard is cleared after the paste. Never put a password in a selector, a report or a screenshot name. Pass `verify_text: false` only for a field that reformats its input.
- **iOS on Linux (`x86sim`):** type a password by aiming the text command at the password element (`{"selector": {"properties": {"password": true}}}`). The runner types it into the verified secure field without the clipboard and answers `unverified`. Use `text.replace` with the whole value: iOS empties a secure field when editing starts again, so a second `text.insert` may replace rather than append. An untargeted `text.replace` refuses a focused secure field.

## 6. Platform specifics
- **Modifiers:** use `meta` (`cmd`) on macOS and `ctrl` on Windows and Linux.
- **Android:**
  - `devicehome` is the Home button; `home` is the caret key.
  - App `AlertDialog`s are reported by `alert.present` as `type: "dialog"`, with buttons of `kind` `positive`, `negative` or `neutral`.
  - `window_id` filters take the node's `android:win:N` id or the package name, not the `ui.windows` handle.
- **iOS (AXe):**
  - A page or form sheet is a modal: `alert.present` answers `type: "sheet"`, and controls under it answer `422` `behind_modal`. Close it with its own Cancel or Done button.
- **Desktop:**
  - A `ui.windows` id scopes `tree.snapshot` to that window.
  - The tree holds only the active window, so `windows.focus` another window before you read it.
  - `windows.move_resize` answers the bounds the window actually ended at.
- **After a rotation,** re-read the size (`device.info` or a fresh screenshot) before using coordinates.
- **iOS on Linux (`x86sim`)** and the iOS Simulator support `device.biometric`. A physical iPhone rejects it with `422`.
- **iOS on Linux (`x86sim`):**
  - Use `LiveUI.wait_ready` / `app.wait_ready` instead of polling `app.status` and the tree yourself. It only observes the app, never brings it to the front. A retryable `503 app_not_ready` names what is missing in `details.state` (`not_running`, `not_foreground`, `locked`, `empty_tree`, `process_changed`). Use `app.foreground` with `wait_ready: true` to bring a backgrounded app back.
  - `app.restart` checks that the old process is gone and a new one is ready, and returns `previous_pid` and `pid`. `app.launch` takes `wait_ready: true`. `app.reset` is not available.

## 7. Live View and Human Takeover
- Live View is a watch-only screen for a person. Capture runs only while someone watches.
  - `ui_live {"action": "status"}` reports viewers, capturing and fps.
  - `{"action": "watch"}` returns a loopback link.
  - Never stream frames into the model; use `ui_screenshot` / `screenshot()` when the agent needs to see the screen.
- When a person presses **Take over**, mutating commands return **HTTP 423 `human_takeover_active`** (`details.dispatched: "no"`):
  1. Stop sending input.
  2. Poll `takeover_status` every 5 s for up to 90 s.
  3. Continue after release, or report.

  Read-only commands keep working during a takeover.
- `502 action_outcome_unknown`: the action may have run. Query `action_status(request_id)`, or read the state back, before you retry. `429 session_busy`: wait and retry with the **same** `request_id`.

## 8. Report
End every exploratory run with the Structured Defect & Friction Report in [`templates/defect-report.md`](templates/defect-report.md). Classify each finding as a ui-test-actions bug, missing or misleading documentation, a target-app quirk, or infrastructure. Search the existing issues before filing one.

## 9. Included resources
- Command cheat sheet: [`references/command-cheatsheet.md`](references/command-cheatsheet.md)
- Selectors, refs and freshness: [`references/selectors-and-refs.md`](references/selectors-and-refs.md)
- Pitfalls, Do / Don't: [`references/pitfalls.md`](references/pitfalls.md)
- Python SDK agent template: [`templates/agent_session.py`](templates/agent_session.py)
- TypeScript SDK template: [`templates/agent_session.ts`](templates/agent_session.ts)
- MCP host configuration: [`templates/mcp-config.json`](templates/mcp-config.json)
- Device registry for `ui.py`, MCP and `SessionGroup`: [`templates/sessions.json`](templates/sessions.json)
- Report template: [`templates/defect-report.md`](templates/defect-report.md)
- Token and connection helper: [`scripts/new-session-token.sh`](scripts/new-session-token.sh)
