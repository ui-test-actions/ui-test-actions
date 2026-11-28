"""Regression tests for all v4.1.1 reported GitHub issues (#4, #5, #6, #7, #8, #9)."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest import mock

from contract import CommandError
import coordinate
from desktop_driver import MacAccessibility, WINDOWS_TREE
from ios_axe import source_tree as ios_source_tree
from mobile_driver import parse_daemon_tree
from semantics import build_index, match_node
from snapshot_engine import build_compact_snapshot


class _FakeMacElement:
    def __init__(self, attrs, *, bounds=None):
        self.attrs = dict(attrs)
        self._bounds = bounds


class _FakeMacAX(MacAccessibility):
    """In-memory MacAccessibility test harness exercising the real tree() and window_action() logic."""

    def __init__(self, root_app, frontmost_pid=42, running_apps=None):
        self.known_windows = {}
        self.cf = None
        self.objc = SimpleNamespace(autorelease_pool=nullcontext)
        self._front_pid = frontmost_pid
        self._front_name = "TestApp"
        self._running_apps = running_apps or {}
        self._apps_by_pid = {frontmost_pid: root_app}
        self.ax_raise_calls = []
        self.ax_set_calls = []

        outer = self

        class _WS:
            def frontmostApplication(self_ws):
                if outer._front_pid is None:
                    return None
                return SimpleNamespace(
                    processIdentifier=lambda: outer._front_pid,
                    localizedName=lambda: outer._front_name,
                )

        class _RunningApp:
            @staticmethod
            def runningApplicationWithProcessIdentifier_(pid):
                return outer._running_apps.get(pid)

        self.appkit = SimpleNamespace(
            NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: _WS()),
            NSRunningApplication=_RunningApp,
            NSApplicationActivateIgnoringOtherApps=1 << 1,
            NSApplicationActivateAllWindows=1 << 0,
        )
        self.ax = SimpleNamespace(
            AXUIElementPerformAction=self._perform_action,
            AXUIElementSetAttributeValue=self._set_attr,
        )

    def app(self, pid):
        return self._apps_by_pid.get(pid) or _FakeMacElement({"AXRole": "AXApplication"})

    def value(self, element, name):
        return element.attrs.get(name) if isinstance(element, _FakeMacElement) else None

    def bounds(self, element):
        return element._bounds if isinstance(element, _FakeMacElement) else None

    def _perform_action(self, element, action):
        self.ax_raise_calls.append((element, action))
        return 0

    def _set_attr(self, element, name, value):
        self.ax_set_calls.append((element, name, value))
        if isinstance(element, _FakeMacElement):
            element.attrs[name] = value
        return 0


class TestIssue4MacOSAncestry(unittest.TestCase):
    """Issue #4: macOS AX snapshots must emit parent_id so within and has_child match."""

    def test_macos_tree_emits_parent_id_and_supports_within_and_has_child(self):
        button = _FakeMacElement(
            {"AXRole": "AXButton", "AXTitle": "Original action", "AXEnabled": True},
            bounds={"x": 20, "y": 40, "width": 120, "height": 32},
        )
        group = _FakeMacElement(
            {"AXRole": "AXGroup", "AXTitle": "Original group", "AXEnabled": True, "AXChildren": [button]},
            bounds={"x": 10, "y": 30, "width": 200, "height": 100},
        )
        window = _FakeMacElement(
            {"AXRole": "AXWindow", "AXTitle": "Main", "AXEnabled": True, "AXChildren": [group]},
            bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        )
        app = _FakeMacElement({"AXRole": "AXApplication", "AXFocusedWindow": window})
        ax = _FakeMacAX(app, frontmost_pid=101)

        snap = ax.tree()
        nodes = snap["nodes"]
        self.assertEqual(len(nodes), 3)
        self.assertIsNone(nodes[0]["parent_id"])
        self.assertEqual(nodes[1]["parent_id"], nodes[0]["id"])
        self.assertEqual(nodes[2]["parent_id"], nodes[1]["id"])

        by_id, children_by_id = build_index(nodes)
        direct = [n for n in nodes if match_node(n, {"role": "button", "label": "Original action"}, by_id, children_by_id)]
        within = [
            n for n in nodes
            if match_node(
                n,
                {"role": "button", "label": "Original action", "within": {"role": "group", "label": "Original group"}},
                by_id, children_by_id,
            )
        ]
        has_child = [
            n for n in nodes
            if match_node(
                n,
                {"role": "group", "label": "Original group", "has_child": {"role": "button", "label": "Original action"}},
                by_id, children_by_id,
            )
        ]
        self.assertEqual(len(direct), 1)
        self.assertEqual(len(within), 1)
        self.assertEqual(len(has_child), 1)
        self.assertEqual(within[0]["id"], direct[0]["id"])
        self.assertEqual(has_child[0]["id"], nodes[1]["id"])

    def test_windows_uia_script_emits_parent_id(self):
        self.assertIn("parent_id = $parentId", WINDOWS_TREE)
        self.assertIn("$queue.Enqueue(@($child, $nodeId))", WINDOWS_TREE)


class TestIssue5CompactMissingScope(unittest.TestCase):
    """Issue #5: A missing compact snapshot scope_selector must return an empty scoped tree."""

    def setUp(self):
        self.snapshot = {
            "snapshot_id": "snap-1234",
            "nodes": [
                {"id": "1", "parent_id": None, "role": "window", "label": "App", "visible": True,
                 "enabled": True, "bounds": {"x": 0, "y": 0, "width": 400, "height": 800}, "properties": {}},
                {"id": "2", "parent_id": "1", "role": "group", "label": "Existing group", "visible": True,
                 "enabled": True, "bounds": {"x": 10, "y": 10, "width": 380, "height": 200}, "properties": {}},
                {"id": "3", "parent_id": "2", "role": "button", "label": "Submit", "visible": True,
                 "enabled": True, "bounds": {"x": 20, "y": 20, "width": 100, "height": 44},
                 "properties": {"clickable": True}},
            ],
        }

    def test_missing_scope_returns_empty_tree_with_scope_matched_false(self):
        scoped = build_compact_snapshot(
            self.snapshot, mode="compact",
            scope_selector={"label": "Missing fixture group"},
        )
        self.assertEqual(scoped["nodes"], [])
        self.assertEqual(scoped["node_count"], 0)
        self.assertFalse(scoped["scope_matched"])

    def test_matching_scope_returns_only_subtree_and_omitted_scope_returns_full_tree(self):
        unscoped = build_compact_snapshot(self.snapshot, mode="compact")
        self.assertGreater(unscoped["node_count"], 0)
        self.assertNotIn("scope_matched", unscoped)

        matched = build_compact_snapshot(
            self.snapshot, mode="compact",
            scope_selector={"label": "Existing group"},
        )
        self.assertTrue(matched["scope_matched"])
        labels = [n.get("label") for n in matched["nodes"]]
        self.assertIn("Submit", labels)


class TestIssue6HiddenAncestorTraversal(unittest.TestCase):
    """Issue #6: Hidden/zero-bounds ancestors must never prune visible Compose AlertDialog descendants."""

    def test_daemon_java_traverses_children_even_when_ancestor_invisible(self):
        java_src = (
            Path(__file__).resolve().parent.parent / "mobile_a11y" / "DaemonInstrumentation.java"
        ).read_text(encoding="utf-8")
        # Must NOT have the old early-return pruning bug
        self.assertNotIn("if (!includeHidden && !visible) {\n            return;\n        }", java_src)
        self.assertIn("boolean emit = includeHidden || visible;", java_src)
        self.assertIn("getRootInActiveWindow()", java_src)

    def test_parse_daemon_tree_preserves_visible_dialog_descendants_and_reparents(self):
        payload = {
            "windows": [
                {"id": "android:win:2", "title": "AlertDialog", "owner_app": "dev.kira.app.uitest",
                 "type": "application", "z_order": 2, "active": True, "focused": True, "modal": False,
                 "bounds": {"x": 100, "y": 400, "width": 880, "height": 500}},
            ],
            "nodes": [
                {"id": "1", "parent_id": None, "window_id": "android:win:2", "class": "androidx.compose.ui.window.DialogLayout",
                 "package": "dev.kira.app.uitest", "visible": False, "enabled": True,
                 "bounds": {"x": 0, "y": 0, "width": 0, "height": 0}},
                {"id": "2", "parent_id": "1", "window_id": "android:win:2", "class": "android.widget.TextView",
                 "package": "dev.kira.app.uitest", "text": "Delete chat?", "visible": True, "enabled": True,
                 "bounds": {"x": 180, "y": 480, "width": 400, "height": 60}},
                {"id": "3", "parent_id": "1", "window_id": "android:win:2", "class": "android.widget.Button",
                 "package": "dev.kira.app.uitest", "text": "Delete", "visible": True, "enabled": True, "clickable": True,
                 "bounds": {"x": 600, "y": 780, "width": 200, "height": 96}},
            ],
        }
        parsed = parse_daemon_tree(payload, include_hidden=False)
        labels = [n["label"] for n in parsed["nodes"]]
        self.assertEqual(labels, ["Delete chat?", "Delete"])
        # Re-parented cleanly to None (skipping unemitted hidden wrapper "1")
        self.assertIsNone(parsed["nodes"][0]["parent_id"])
        self.assertIsNone(parsed["nodes"][1]["parent_id"])

    def test_ios_source_tree_does_not_prune_visible_children_of_hidden_wrapper(self):
        roots = [{
            "role": "AXApplication",
            "frame": {"x": 0, "y": 0, "width": 400, "height": 800},
            "children": [{
                "role": "AXGroup",
                "hidden": True,
                "frame": {"x": 0, "y": 0, "width": 0, "height": 0},
                "children": [{
                    "role": "AXButton",
                    "AXLabel": "Delete",
                    "frame": {"x": 100, "y": 400, "width": 120, "height": 44},
                }],
            }],
        }]
        tree = ios_source_tree(roots, (400, 800), include_hidden=False)
        labels = [n["label"] for n in tree["nodes"]]
        self.assertIn("Delete", labels)


class TestIssue7MacOSChildRelations(unittest.TestCase):
    """Issue #7: macOS AX tree must follow AXVisibleChildren & AXContents (and deduplicate)."""

    def test_macos_tree_follows_visible_children_and_contents_without_duplicates(self):
        target_btn = _FakeMacElement(
            {"AXRole": "AXButton", "AXTitle": "Administer this computer's Master service", "AXEnabled": True},
            bounds={"x": 40, "y": 120, "width": 320, "height": 36},
        )
        scroll_area = _FakeMacElement(
            {
                "AXRole": "AXScrollArea",
                "AXChildren": [],
                "AXContents": [target_btn],
                "AXVisibleChildren": [target_btn],  # duplicate across relations must be deduplicated
            },
            bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        )
        window = _FakeMacElement(
            {"AXRole": "AXWindow", "AXTitle": "Master", "AXChildren": [scroll_area]},
            bounds={"x": 0, "y": 0, "width": 800, "height": 600},
        )
        app = _FakeMacElement({"AXRole": "AXApplication", "AXFocusedWindow": window})
        ax = _FakeMacAX(app, frontmost_pid=202)

        snap = ax.tree(limit=300)
        labels = [n["name"] for n in snap["nodes"] if n["name"]]
        self.assertEqual(labels.count("Administer this computer's Master service"), 1)
        by_id, children_by_id = build_index(snap["nodes"])
        matches = [
            n for n in snap["nodes"]
            if match_node(n, {"label": "Administer this computer's Master service", "visible": True}, by_id, children_by_id)
        ]
        self.assertEqual(len(matches), 1)


class TestIssue8MultiDevicePortableCapture(unittest.TestCase):
    """Issue #8: Multi-device element_label (and element_text field=label) must match across Android & iOS."""

    def test_element_label_matches_android_text_and_ios_name(self):
        android_ui = SimpleNamespace(call=lambda cmd, params: {
            "matched": 1,
            "nodes": [{"role": "text", "label": "1 of 2 matches completed", "name": "", "text": "1 of 2 matches completed", "value": None}],
        })
        ios_ui = SimpleNamespace(call=lambda cmd, params: {
            "matched": 1,
            "nodes": [{"role": "text", "label": "1 of 2 matches completed", "name": "1 of 2 matches completed", "text": "", "value": None}],
        })

        spec = {"kind": "element_label", "selector": {"label": "1 of 2 matches completed"}}
        cmd, params, field = coordinate.prepare_capture(spec, {})
        self.assertEqual(cmd, "element.find")
        self.assertEqual(field, "label")
        self.assertEqual(
            coordinate.capture_value(android_ui, cmd, params, field),
            coordinate.capture_value(ios_ui, cmd, params, field),
        )
        self.assertEqual(coordinate.capture_value(ios_ui, cmd, params, field), "1 of 2 matches completed")

        # Existing raw element_text remains backward compatible (returns node["text"])
        raw_cmd, raw_params, raw_field = coordinate.prepare_capture(
            {"kind": "element_text", "selector": {"label": "1 of 2 matches completed"}}, {}
        )
        self.assertEqual(raw_field, "text")
        self.assertEqual(coordinate.capture_value(android_ui, raw_cmd, raw_params, raw_field), "1 of 2 matches completed")
        self.assertEqual(coordinate.capture_value(ios_ui, raw_cmd, raw_params, raw_field), "")

        # Explicit field="label" on element_text also works
        lbl_cmd, lbl_params, lbl_field = coordinate.prepare_capture(
            {"kind": "element_text", "selector": {"label": "1 of 2 matches completed"}, "field": "label"}, {}
        )
        self.assertEqual(coordinate.capture_value(ios_ui, lbl_cmd, lbl_params, lbl_field), "1 of 2 matches completed")


class TestIssue9MacOSFocusVerification(unittest.TestCase):
    """Issue #9: macOS windows.focus must verify foreground activation and fail closed on mismatch."""

    def test_focus_fails_closed_when_another_process_stays_frontmost(self):
        target_win = _FakeMacElement({"AXRole": "AXWindow", "AXTitle": "Mobile Release Kit"})
        target_app = SimpleNamespace(
            activateWithOptions_=lambda opts: False,
            unhide=lambda: None,
            bundleURL=lambda: None,
        )
        ax = _FakeMacAX(
            _FakeMacElement({"AXRole": "AXApplication"}),
            frontmost_pid=999,  # another process stays frontmost
            running_apps={555: target_app},
        )
        ax._front_name = "OtherApp"
        ax.known_windows["mac:555:1"] = (555, target_win)

        with mock.patch("desktop_driver.subprocess.run", side_effect=OSError("no osascript")):
            with self.assertRaises(CommandError) as ctx:
                ax.window_action("windows.focus", {"id": "mac:555:1"})
        self.assertEqual(ctx.exception.code, "window_focus_failed")
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.details["requested_pid"], 555)
        self.assertEqual(ctx.exception.details["frontmost_pid"], 999)
        self.assertFalse(ctx.exception.details["verified"])

    def test_focus_succeeds_and_returns_verified_payload_when_activation_takes_effect(self):
        target_win = _FakeMacElement({"AXRole": "AXWindow", "AXTitle": "Mobile Release Kit"})
        ax = _FakeMacAX(_FakeMacElement({"AXRole": "AXApplication"}), frontmost_pid=999)

        def _activate(opts):
            ax._front_pid = 555
            ax._front_name = "Mobile Release Kit"
            return True

        ax._running_apps[555] = SimpleNamespace(activateWithOptions_=_activate, unhide=lambda: None)
        ax.known_windows["mac:555:1"] = (555, target_win)

        res = ax.window_action("windows.focus", {"id": "mac:555:1"})
        self.assertTrue(res["focused"])
        self.assertTrue(res["verified"])
        self.assertEqual(res["process_id"], 555)
        self.assertEqual(res["frontmost_pid"], 555)
        self.assertEqual(res["method"], "cocoa_ax")


if __name__ == "__main__":
    unittest.main()
