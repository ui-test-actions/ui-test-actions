"""Regression tests for the defects found by driving Wikipedia on the iOS Simulator (AXe backend)."""

from pathlib import Path
import sys
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from automation import Automation  # noqa: E402
from ios_axe import source_tree  # noqa: E402

VIEWPORT = (402, 874)
FULL = {"x": 0, "y": 0, "width": 402, "height": 874}


def ax(role, label=None, frame=None, children=(), role_description=None):
    item = {"role": role, "type": role.removeprefix("AX"), "frame": frame or FULL, "children": list(children),
            "pid": 4327}
    if label is not None:
        item["AXLabel"] = label
    if role_description:
        item["role_description"] = role_description
    return item


def group(*children, frame=None, role_description=None):
    return ax("AXGroup", "", frame, children, role_description)


def button(label, x, y):
    return ax("AXButton", label, {"x": x, "y": y, "width": 28, "height": 24})


def article(*extra_window_children):
    """Wikipedia's article: a full-screen article layer with its bottom toolbar inside a deeper full-screen overlay."""
    content = group(
        group(button("Search", 16, 62), frame={"x": 0, "y": 62, "width": 402, "height": 54}),
        group(ax("AXStaticText", "Ada Lovelace", {"x": 16, "y": 340, "width": 200, "height": 30})),
        group(button("Table of contents", 36, 806), button("Save for later", 186, 811)),
    )
    window = group(group(group(content)), *extra_window_children)
    return [ax("AXApplication", "Wikipedia", FULL, [window, group(group())])]


def language_sheet():
    nav = group(button("Cancel", 20, 66), ax("AXHeading", "Change language", {"x": 132, "y": 74, "width": 139, "height": 21}),
                frame={"x": 0, "y": 62, "width": 402, "height": 114}, role_description="Nav bar")
    rows = group(*(ax("AXStaticText", f"Language {index}", {"x": 38, "y": 280 + 80 * index, "width": 90, "height": 16})
                   for index in range(8)))
    return group(group(nav, rows))


def nodes_named(tree, name):
    return [node for node in tree["nodes"] if node.get("name") == name]


class PageSheetLayerTest(unittest.TestCase):
    """iOS D4/D5: a UIKit page sheet is a later full-screen sibling of the presenting view. Clicks went through it
    (Save for later switched the article to Spanish) and alert.present answered present: false."""

    def test_a_presented_layer_is_modal_and_hides_the_presenting_view(self):
        tree = source_tree(article(language_sheet()), VIEWPORT)
        self.assertTrue(nodes_named(tree, "Save for later")[0]["occluded"])
        self.assertTrue(nodes_named(tree, "Search")[0]["occluded"])
        self.assertFalse(nodes_named(tree, "Cancel")[0].get("occluded"))
        modal = [node for node in tree["nodes"] if node["properties"].get("modal")]
        self.assertEqual([node["id"] for node in modal], ["0.0.1"])

    def test_ordinary_screens_and_deep_overlays_are_not_presentations(self):
        tree = source_tree(article(), VIEWPORT)
        self.assertFalse(any(node.get("occluded") for node in tree["nodes"]))
        self.assertFalse(any(node["properties"].get("modal") for node in tree["nodes"]))

    def test_an_empty_or_keyboard_layer_is_not_a_presentation(self):
        keyboard = group(ax("AXKeyboard", "", {"x": 0, "y": 540, "width": 402, "height": 334},
                            [button("q", 4, 560)]))
        for layer in (group(group()), keyboard):
            tree = source_tree(article(layer), VIEWPORT)
            self.assertFalse(nodes_named(tree, "Save for later")[0].get("occluded"))

    def _automation(self, roots):
        nodes = source_tree(roots, VIEWPORT)["nodes"]
        driver = Mock()
        driver.capabilities.return_value = ["tree.snapshot", "pointer.click", "alert.present"]
        driver.execute.side_effect = lambda command, params: {"nodes": [dict(n) for n in nodes]} \
            if command == "tree.snapshot" else {}
        session = Mock(target="ios", id="sess-ios", size=VIEWPORT, deadline=time.monotonic() + 300, startup={})
        return Automation(session, driver), driver

    def _run(self, auto, command, params):
        with patch("automation.time.sleep"):
            return auto.execute({"command": command, "params": params})

    def test_alert_present_reports_the_sheet(self):
        auto, _ = self._automation(article(language_sheet()))
        _status, body, *_ = self._run(auto, "alert.present", {})
        result = body["result"]
        self.assertTrue(result["present"])
        self.assertEqual((result["type"], result["title"]), ("sheet", "Change language"))
        self.assertIn("Cancel", [b["label"] for b in result["buttons"]])
        self.assertTrue(result["has_cancel"])

    def test_a_click_on_a_control_under_the_sheet_is_refused(self):
        auto, driver = self._automation(article(language_sheet()))
        status, body, *_ = self._run(auto, "element.click", {"selector": {"name": "Save for later"}})
        self.assertEqual((status, body["error"]["code"], body["error"]["details"]["reason"]),
                         (422, "element_not_actionable", "behind_modal"))
        self.assertNotIn("pointer.click", [call.args[0] for call in driver.execute.call_args_list])

    def test_a_long_sheet_message_is_bounded(self):
        rows = group(*(ax("AXStaticText", f"Language row {index} " + "x" * 40,
                          {"x": 38, "y": 180 + index, "width": 90, "height": 1}) for index in range(200)))
        sheet = group(group(group(button("Cancel", 20, 66),
                                  ax("AXHeading", "Change language", {"x": 132, "y": 74, "width": 139, "height": 21})),
                            rows))
        auto, _ = self._automation(article(sheet))
        _status, body, *_ = self._run(auto, "alert.present", {})
        self.assertLessEqual(len(body["result"]["message"]), Automation.ALERT_MESSAGE_LIMIT)


class ToggleChangedTest(unittest.TestCase):
    """iOS D2: a readable switch that did not move answered changed: null next to before: false, after: false."""

    def test_an_unmoved_readable_switch_reports_changed_false(self):
        state = {"checked": False}
        screen = lambda: [  # noqa: E731
            {"id": "w", "parent_id": None, "role": "application", "name": "Wikipedia", "visible": True, "enabled": True,
             "bounds": FULL, "properties": {}},
            {"id": "s", "parent_id": "w", "role": "switch", "name": "", "label": "0", "visible": True, "enabled": True,
             "bounds": {"x": 330, "y": 200, "width": 51, "height": 31},
             "properties": {"checkable": True, "checked": state["checked"], "clickable": True}},
        ]
        driver = Mock()
        driver.capabilities.return_value = ["tree.snapshot", "pointer.click"]
        driver.execute.side_effect = lambda command, params: {"nodes": screen()} if command == "tree.snapshot" else {}
        session = Mock(target="ios", id="sess-ios", size=VIEWPORT, deadline=time.monotonic() + 300, startup={})
        auto = Automation(session, driver)
        with patch("automation.time.sleep"):
            _status, body, *_ = auto.execute({"command": "element.toggle", "params": {"selector": {"role": "switch"}}})
            self.assertEqual((body["result"]["before"], body["result"]["after"], body["result"]["changed"]),
                             (False, False, False))
            status, body, *_ = auto.execute({"command": "element.toggle",
                                             "params": {"selector": {"role": "switch"}, "target_state": True}})
        self.assertEqual((status, body["error"]["code"]), (409, "state_mismatch"))


class RecoveredReadFailureTest(unittest.TestCase):
    """iOS D9: a read whose response was lost and whose ledger entry failed came back as {"ok": false} without a
    result, so SDK helpers that read ["result"] raised KeyError instead of ClientError."""

    def _client(self, entry):
        from agent import Client, ClientError

        client = object.__new__(Client)
        client.timeout, client.default_retries, client.busy_wait = 5, 0, 0.1
        lost = ClientError("lost", 502, {"ok": False, "error": {"code": "action_outcome_unknown"}})
        client.fetch = Mock(side_effect=lost)
        client.action_status = Mock(return_value=entry)
        return client

    def test_a_failed_recovered_read_raises_client_error(self):
        from agent import ClientError

        client = self._client({"state": "failed", "ok": False, "http_status": 504, "error": {
            "code": "driver_timeout", "message": "AXe describe-ui timed out after 10.0s", "retryable": True}})
        with self.assertRaises(ClientError) as raised:
            client.action_result("/v2/action", {"request_id": "r1", "command": "keyboard.visible", "params": {}})
        error = raised.exception
        self.assertEqual((error.status, error.code, error.retryable), (504, "driver_timeout", True))
        self.assertEqual(str(error), "HTTP 504 (driver_timeout)")
        self.assertTrue(error.payload["recovered"])

    def test_a_successful_recovered_read_still_returns_its_result(self):
        client = self._client({"state": "succeeded", "ok": True, "http_status": 200, "result": {"visible": False}})
        outcome = client.action_result("/v2/action", {"request_id": "r2", "command": "keyboard.visible", "params": {}})
        self.assertEqual((outcome["ok"], outcome["recovered"], outcome["result"]), (True, True, {"visible": False}))
        self.assertNotIn("http_status", outcome)


class X86SimTransportTest(unittest.TestCase):
    """The x86sim track's session died after an 8-minute guest boot with "The x86Sim backend requires local loopback
    or authenticated private HTTPS", because the default transport (auto) is a public Quick Tunnel."""

    def test_a_public_tunnel_is_refused_up_front_with_the_inputs_that_work(self):
        import session

        for env in ({}, {"UI_TEST_TRANSPORT": "auto"}, {"UI_TEST_TRANSPORT": "cloudflare-quick"},
                    {"UI_TEST_TRANSPORT": "auto", "UI_TEST_TUNNEL_HOSTNAME": "ui.example.com"},
                    {"UI_TEST_TRANSPORT": "cloudflare-named"}):
            with self.subTest(env=env), self.assertRaises(ValueError) as raised:
                session.selected_x86sim("ios", "Linux", {"UI_TEST_IOS_BACKEND": "x86sim", **env})
            self.assertIn("transport: local or transport: private", str(raised.exception))
            self.assertIn("(got cloudflare-", str(raised.exception))

    def test_local_and_private_are_accepted(self):
        import session

        for transport in ("local", "private", " Local "):
            env = {"UI_TEST_IOS_BACKEND": "x86sim", "UI_TEST_TRANSPORT": transport}
            self.assertEqual(session.selected_x86sim("ios", "Linux", env), "x86sim")
        # Another backend never reads the transport here.
        self.assertIsNone(session.selected_x86sim("ios", "Linux", {"UI_TEST_TRANSPORT": "cloudflare-quick"}))

    def test_the_ci_template_selects_a_transport_x86sim_accepts(self):
        template = (Path(__file__).resolve().parent.parent / "skills" / "ui-test-actions-ci-sessions" / "templates"
                    / "ios-x86sim-linux.yml").read_text(encoding="utf-8")
        self.assertIn("ios-backend: x86sim", template)
        self.assertRegex(template, r"\n\s+transport: (local|private)\n")


if __name__ == "__main__":
    unittest.main()
