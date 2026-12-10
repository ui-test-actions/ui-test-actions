"""Static checks that the live-view browser surfaces keep tokens local and can be driven without npm packages.

These are standard-library checks only. They complement verification/live_view_browser_e2e.py, which drives
headless Chrome on GitHub Actions.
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


if __name__ == "__main__":
    unittest.main()
