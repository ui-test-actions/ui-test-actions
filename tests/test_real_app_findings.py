"""Regression tests for the defects found by driving real applications (issues #91–#96)."""

from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from automation import Automation  # noqa: E402


def _node(node_id, parent, role, name, y, **extra):
    node = {
        "id": node_id, "parent_id": parent, "role": role, "native_role": "android.widget.Button",
        "name": name, "label": name, "text": name, "visible": True, "enabled": True,
        "bounds": {"x": 20, "y": y, "width": 200, "height": 60},
        "raw_bounds": {"x": 20, "y": y, "width": 200, "height": 60},
        "owner_app": "net.example.app", "window_id": "android:win:1",
        "properties": {"clickable": role == "button", "enabled": True}, "actions": ["click"] if role == "button" else [],
        "native": {},
    }
    node.update(extra)
    return node


def _screen(snapshot_id, *buttons):
    root = _node("root", None, "view", "", 0, bounds={"x": 0, "y": 0, "width": 320, "height": 640},
                 raw_bounds={"x": 0, "y": 0, "width": 320, "height": 640})
    nodes = [root] + [_node(f"b{i}", "root", "button", name, 80 + 80 * i) for i, name in enumerate(buttons)]
    return {"snapshot_id": snapshot_id, "nodes": nodes}


class FakeDriver:
    device = "emulator-5554"

    def __init__(self, screens):
        self.screens = screens  # callable(params) -> snapshot
        self.calls = []

    def capabilities(self):
        return ["tree.snapshot", "pointer.click", "element.click"]

    def execute(self, command, params):
        self.calls.append((command, dict(params)))
        if command == "tree.snapshot":
            return self.screens(params)
        return {"clicked": True}


def _automation(driver):
    session = Mock(target="android", id="sess-findings", size=(320, 640),
                   deadline=time.monotonic() + 300, startup={})
    return Automation(session, driver)


class SelectorMissRecheckTest(unittest.TestCase):
    """Issue #93: a cached or mid-transition tree must not turn a visible element into a 404."""

    def test_a_selector_missing_from_a_cached_tree_is_found_on_a_forced_refresh(self):
        def screens(params):
            if params.get("force_refresh"):
                return _screen("fresh", "Save")
            return _screen("cached")  # the dialog's Save button is not in the cached tree yet

        driver = FakeDriver(screens)
        auto = _automation(driver)
        with patch("automation.time.sleep"):
            status, reply = auto.execute({"command": "element.click", "params": {"selector": {"name": "Save"}}})
        self.assertEqual(status, 200, reply)
        snapshots = [p for c, p in driver.calls if c == "tree.snapshot"]
        self.assertTrue(any(p.get("force_refresh") for p in snapshots))

    def test_a_selector_that_matches_nothing_after_the_recheck_is_still_404(self):
        driver = FakeDriver(lambda params: _screen("same", "Cancel"))
        auto = _automation(driver)
        with patch("automation.time.sleep"):
            status, reply = auto.execute({"command": "element.click", "params": {"selector": {"name": "Save"}}})
        self.assertEqual(status, 404)
        self.assertEqual(reply["error"]["code"], "element_not_found")


class StaleRefStatusTest(unittest.TestCase):
    """Issue #94: a ref minted by an older snapshot is stale (409), not missing (404)."""

    def test_an_unpinned_ref_from_an_older_snapshot_is_409_stale_snapshot(self):
        state = {"screen": _screen("s1", "Flat bars", "Theme")}
        driver = FakeDriver(lambda params: state["screen"])
        auto = _automation(driver)
        status, reply = auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(status, 200)
        ref = next(n["ref"] for n in reply["result"]["nodes"] if n.get("label") == "Flat bars")

        state["screen"] = _screen("s2", "About")  # the screen changed and the next snapshot mints new refs
        status, _ = auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        self.assertEqual(status, 200)

        status, reply = auto.execute({"command": "element.click", "params": {"ref": ref}})
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["error"]["code"], "stale_snapshot")
        self.assertTrue(reply["error"]["details"]["reason"].startswith("ref_from_older_snapshot:"))

    def test_a_ref_that_no_snapshot_minted_is_still_404(self):
        driver = FakeDriver(lambda params: _screen("s1", "Save"))
        auto = _automation(driver)
        auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
        status, reply = auto.execute({"command": "element.click", "params": {"ref": "@e999"}})
        self.assertEqual(status, 404)
        self.assertEqual(reply["error"]["code"], "element_not_found")


if __name__ == "__main__":
    unittest.main()
