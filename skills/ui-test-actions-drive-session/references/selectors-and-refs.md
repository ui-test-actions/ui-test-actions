# Selectors, refs and snapshot freshness

## Selector keys

```json
{"role": "button", "label_contains": "Save", "visible": true, "enabled": true,
 "within": {"role": "dialog"}, "index": 0}
```

| Key | Matches |
| --- | --- |
| `id` | Node id from the current tree |
| `role` | Canonical role (`button`, `textbox`, `checkbox`, …) **or** native role (`push button`, `spin button`, `android.widget.Button`) |
| `name`, `text`, `label`, `value` (+ `_contains`) | Exact or substring text. `label` is the unified name/text/description |
| `resource_id`, `accessibility_id` | Android resource id, iOS accessibility identifier, desktop automation id |
| `window_id`, `owner_app` | Window id or package / process name |
| `enabled`, `visible` | **Top-level** booleans |
| `properties` | Only the normalized flags: `focused`, `selected`, `checked`, `editable`, `checkable`, `clickable`, `scrollable`, `password`, `adjustable`, `expanded`, `modal` |
| `within`, `has_child` | Nested selectors for an ancestor or a descendant (two levels) |
| `index` | Pick the n-th match (0-based) |

`{"properties": {"visible": true}}` answers `400 invalid_arguments`, because `visible` is not a property flag.

## Choosing a target

```text
Will you act on it more than once, or after other mutations?
├── yes → selector (re-resolved on every call)
└── no  → ref from the latest compact snapshot (@eN), cheapest to send
Is the selector ambiguous (409 ambiguous_selector)?
├── add a distinguishing key (label, resource_id), or within: {role: "dialog"}
└── otherwise add index
Does the element have a stable id (resource_id, accessibility_id)?
└── prefer it over labels, which change with locale
```

## Refs

- A compact snapshot assigns `@eN` to each node it lists. `@eN-sG` pins the ref to generation G.
- Refs carry forward across snapshots for nodes whose identity (role, label, window, position in the tree) did not change, while the viewport and foreground app stay the same.
- Every mutating command expires unpinned refs. Take a new snapshot or `tree.diff {"from_generation": G}` before you reuse them.
- The runner keeps the last 8 snapshots:
  - **`409 stale_snapshot`**, `reason: ref_from_older_snapshot:@eN:G`: the ref exists only in an older snapshot. Re-snapshot.
  - **`404 element_not_found`** for a ref: no retained snapshot minted it. Check for a typo, or an expired history.

## A selector that matches nothing

Before it answers `404`, the runner waits briefly and re-reads the tree with `force_refresh`, so a screen that is still changing does not fail the call. When the element should appear later, use `element.wait {"selector": …, "state": "present", "timeout_ms": 5000}` rather than a retry loop.

## Windows

| Platform | `window_id` to pass |
| --- | --- |
| Linux (X11), Windows, macOS | The id from `ui.windows` / `windows.list` (`0x00400007`, an HWND). The runner maps it to the matching accessibility root. The tree holds the active window, so focus another window before you read it (`windows.focus`) |
| Android | The node's `window_id` (`android:win:15`) or the package name. `ui.windows` ids (`android:win:604a3db`) describe the window manager's view and do not filter the tree |

## Reading values

| Control | Where its value is |
| --- | --- |
| Text field | `value` (or `text`). Password fields are redacted |
| Qt combo box (Linux) | `name` / `label` only (`value` is null), so assert with `expected.label` |
| Qt `QFileDialog` "File name" | Not exposed. Verify by the dialog's button state or a screenshot |
| Scintilla editors (Notepad++, Notepad Next) | Not exposed. Use the status bar, or a clipboard round trip: set a sentinel with `clipboard.set`, select all, copy, then `clipboard.get` |
| Slider / spin box | `numeric_value` |
