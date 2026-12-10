"""Static checks that the live-view browser surfaces keep tokens local and can be driven without npm packages.

These are standard-library checks only. They complement the headless-Chrome verification, which runs on GitHub
Actions where Chrome is installed.
"""

from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class BrowserAssetTests(unittest.TestCase):
    def read(self, name):
        return (ROOT / name).read_text(encoding="utf-8")

    def test_the_session_page_sends_the_token_only_as_a_bearer_header(self):
        page = self.read("client.html")
        self.assertIn("Authorization: 'Bearer ' + token", page)
        self.assertIn("new URLSearchParams({ viewer, after, edge, fps, wait })", page)
        # The frame request must never add a token or access parameter to its query string.
        self.assertNotIn("token:", page)
        self.assertNotIn("access_token", page)
        self.assertNotIn("?token=", page)

    def test_the_dashboard_takes_the_access_fragment_out_of_the_address(self):
        script = self.read("dashboard_assets/dashboard.js")
        self.assertIn('location.hash.slice(1)', script)
        self.assertIn('get("access")', script)
        self.assertIn("sessionStorage.setItem", script)
        self.assertIn("history.replaceState", script)
        self.assertIn('Authorization: "Bearer " + access', script)
        self.assertNotIn("#access=", script)

    def test_the_player_pauses_and_leaves_while_the_tab_is_hidden(self):
        script = self.read("dashboard_assets/live.js")
        self.assertIn('addEventListener("visibilitychange"', script)
        self.assertIn("if (document.hidden)", script)
        self.assertIn("sendLeave()", script)
        self.assertIn("document.hidden", script)

    def test_the_node_driver_uses_the_built_in_devtools_socket(self):
        driver = self.read("verification/live_view_browser_e2e.mjs")
        self.assertIn("new WebSocket", driver)
        self.assertIn("Target.attachToTarget", driver)
        self.assertIn("Network.requestWillBeSent", driver)
        self.assertIn("Runtime.consoleAPICalled", driver)
        self.assertNotIn("from 'ws'", driver)
        self.assertNotIn("require(", driver)

    def test_the_workflow_pins_actions_and_covers_its_own_scripts(self):
        workflow = self.read(".github/workflows/live-view-webdriver-browser.yml")
        for pin in ("actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
                    "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
                    "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"):
            self.assertIn(pin, workflow)
        self.assertIn("workflow_dispatch:", workflow)
        self.assertIn("permissions:", workflow)
        self.assertIn("contents: read", workflow)
        self.assertIn("fail-fast: false", workflow)
        for path in ("verification/live_view_webdriver.py", "verification/live_view_browser_e2e.py",
                     "verification/live_view_browser_e2e.mjs", ".github/workflows/live-view-webdriver-browser.yml"):
            self.assertIn(path, workflow)
        for runner in ("ubuntu-24.04", "windows-2025", "macos-15"):
            self.assertIn(runner, workflow)


if __name__ == "__main__":
    unittest.main()
