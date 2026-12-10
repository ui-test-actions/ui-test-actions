"""MCP `ui_live` and the TypeScript SDK wrapper: live view status and a private watch link, never frames."""

from http.client import HTTPConnection
import json
from pathlib import Path
import unittest
from unittest import mock
from urllib.parse import urlsplit

from mcp_server import MCP, TOOLS

ROOT = Path(__file__).resolve().parents[1]
STATUS = {"enabled": True, "supported": True, "viewers": 1, "max_viewers": 4, "capturing": True, "fps": 7.5,
          "seq": 12, "counters_not_forwarded": 3}


def fake_group(status=STATUS):
    device = mock.Mock()
    device.live_status.return_value = dict(status)
    group = mock.Mock()
    group.device.return_value = device
    group.sessions.return_value = [{"device": "android", "available": True, "target": "android",
                                    "seconds_remaining": 300}]
    return group, device


class LiveMcpTests(unittest.TestCase):
    def test_tool_is_listed_and_status_is_a_small_summary(self):
        self.assertIn("ui_live", TOOLS)
        self.assertEqual(TOOLS["ui_live"][1]["properties"]["action"]["enum"], ["status", "watch"])
        group, device = fake_group()
        mcp = MCP(group)
        self.addCleanup(mcp.close)
        result = mcp.invoke("ui_live", {"device": "android", "action": "status"})
        self.assertFalse(result["isError"])
        self.assertEqual(result["structuredContent"], {"device": "android", "supported": True, "enabled": True,
                                                       "viewers": 1, "max_viewers": 4, "capturing": True, "fps": 7.5})
        # Status starts no dashboard and returns no image content.
        self.assertIsNone(mcp.dashboard)
        self.assertEqual([item["type"] for item in result["content"]], ["text"])
        device.live_frame.assert_not_called()

    def test_watch_starts_one_loopback_dashboard_and_returns_a_private_device_link(self):
        group, device = fake_group()
        mcp = MCP(group)
        self.addCleanup(mcp.close)
        first = mcp.invoke("ui_live", {"device": "android", "action": "watch"})
        self.assertFalse(first["isError"], first)
        value = first["structuredContent"]
        link = urlsplit(value["url"])
        self.assertEqual((link.scheme, link.hostname, link.path, value["opened"]), ("http", "127.0.0.1", "/", False))
        fragment = dict(part.split("=", 1) for part in link.fragment.split("&"))
        self.assertEqual(fragment["device"], "android")
        self.assertEqual(fragment["access"], mcp.dashboard.dashboard.token)
        # The secret travels only in the fragment, never in the path or query.
        self.assertEqual(link.query, "")
        second = mcp.invoke("ui_live", {"device": "android", "action": "watch"})
        self.assertEqual(urlsplit(second["structuredContent"]["url"]).port, link.port)
        device.live_frame.assert_not_called()

        connection = HTTPConnection("127.0.0.1", link.port, timeout=5)
        try:
            connection.request("GET", "/api/devices")
            self.assertEqual(connection.getresponse().status, 401)
        finally:
            connection.close()
        connection = HTTPConnection("127.0.0.1", link.port, timeout=5)
        try:
            connection.request("GET", "/api/devices", headers={"Authorization": "Bearer " + fragment["access"]})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read())["sessions"][0]["device"], "android")
        finally:
            connection.close()
        mcp.close()
        self.assertIsNone(mcp.dashboard)

    def test_watch_can_open_the_browser(self):
        group, _ = fake_group()
        mcp = MCP(group)
        self.addCleanup(mcp.close)
        with mock.patch("webbrowser.open", return_value=True) as opened:
            result = mcp.invoke("ui_live", {"device": "android", "action": "watch", "open_browser": True})
        self.assertTrue(result["structuredContent"]["opened"])
        opened.assert_called_once_with(result["structuredContent"]["url"])

    def test_devices_without_live_view_get_an_error_and_no_dashboard(self):
        for status in ({**STATUS, "enabled": False, "supported": False, "viewers": 0, "capturing": False},
                       {**STATUS, "enabled": False, "viewers": 0, "capturing": False}):
            group, _ = fake_group(status)
            mcp = MCP(group)
            self.addCleanup(mcp.close)
            result = mcp.invoke("ui_live", {"device": "iphone", "action": "watch"})
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"]["code"], "live_unavailable")
            self.assertNotIn("url", result["structuredContent"])
            self.assertIsNone(mcp.dashboard)

    def test_invalid_arguments_are_rejected(self):
        group, _ = fake_group()
        mcp = MCP(group)
        for params in ({"device": "android", "action": "frames"}, {"device": "android"},
                       {"device": "android", "action": "watch", "open_browser": "yes"}):
            result = mcp.invoke("ui_live", params)
            self.assertTrue(result["isError"], params)
        self.assertIsNone(mcp.dashboard)


class TypeScriptLiveWrapperTests(unittest.TestCase):
    def test_wrapper_calls_the_mcp_tool_with_its_schema(self):
        source = (ROOT / "sdk" / "typescript" / "index.ts").read_text(encoding="utf-8")
        self.assertIn('this.tool("ui_live", { device, action: "status" })', source)
        self.assertIn('action: "watch", open_browser: options.openBrowser ?? false', source)
        for field in ("supported", "enabled", "viewers", "max_viewers", "capturing", "fps", "url", "opened"):
            self.assertIn(field + ":", source)


if __name__ == "__main__":
    unittest.main()
