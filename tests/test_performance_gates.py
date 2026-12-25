"""Deterministic CI performance and IPC/RPC invariant gates (#8)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent
from automation import Automation
import desktop_driver
import semantics
import settling
import snapshot_engine


def _synthetic_tree(count=500):
    nodes = [
        {
            "id": "root",
            "parent_id": None,
            "role": "window",
            "name": "App",
            "label": "App",
            "text": "",
            "visible": True,
            "enabled": True,
            "bounds": {"x": 0, "y": 0, "width": 1280, "height": 800},
            "properties": {},
            "actions": [],
        }
    ]
    for i in range(1, count):
        role = "button" if i % 4 == 0 else ("textbox" if i % 7 == 0 else "text")
        nodes.append({
            "id": f"n{i}",
            "parent_id": "root",
            "role": role,
            "name": f"Item {i}",
            "label": f"Item {i}",
            "text": f"Value {i}" if role != "button" else "",
            "visible": True,
            "enabled": True,
            "bounds": {"x": (i * 17) % 1100, "y": (i * 23) % 720, "width": 120, "height": 32},
            "properties": {"clickable": role == "button", "editable": role == "textbox"},
            "actions": ["click"] if role == "button" else [],
        })
    return {"snapshot_id": "perf-gate-snap", "nodes": nodes}


class PerformanceInvariantGateTests(unittest.TestCase):
    def test_agent_import_does_not_load_urllib_request(self):
        code = (
            "import sys; import agent; "
            "assert 'urllib.request' not in sys.modules, 'urllib.request loaded eagerly by agent.py'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_batch_read_only_ipc_call_count_invariant(self):
        calls = 0

        class _Driver:
            def capabilities(self):
                return ["tree.snapshot", "pointer.click"]

            def execute(self, command, _params):
                nonlocal calls
                if command == "tree.snapshot":
                    calls += 1
                    return _synthetic_tree(50)
                return {"ok": True}

        class _Sess:
            id = "gate-sess"
            target = "linux"
            size = (1280, 800)
            deadline = time.monotonic() + 300

        eng = Automation(_Sess(), _Driver())
        status, reply = eng.execute(
            {
                "request_id": "gate-batch-1",
                "steps": [
                    {"command": "tree.snapshot", "params": {}},
                    {"command": "element.assert", "params": {"selector": {"label": "Item 4"}, "state": "present"}},
                    {"command": "element.assert", "params": {"selector": {"label": "Item 8"}, "state": "present"}},
                    {"command": "element.find", "params": {"selector": {"role": "button"}}},
                ],
            },
            batch=True,
        )
        self.assertEqual(status, 200, reply)
        self.assertEqual(calls, 1, "4 consecutive read-only batch steps must trigger exactly 1 driver tree walk")

    def test_atspi_interface_pruning_avoids_unneeded_queries(self):
        class _StaticTextNode:
            def __init__(self):
                self.action_queries = 0
                self.text_queries = 0

            def get_interfaces(self):
                return ["Accessible", "Component"]

            def queryAction(self):
                self.action_queries += 1
                raise AssertionError("queryAction should not be called without Action interface")

            def queryText(self):
                self.text_queries += 1
                raise AssertionError("queryText should not be called without Text interface")

        node = _StaticTextNode()
        ifaces = desktop_driver._atspi_interfaces(node)
        self.assertIn("Component", ifaces)
        self.assertNotIn("Action", ifaces)
        self.assertNotIn("Text", ifaces)
        self.assertEqual(node.action_queries, 0)
        self.assertEqual(node.text_queries, 0)

    def test_snapshot_diff_settling_and_selector_latency_budgets(self):
        snap_a = _synthetic_tree(500)
        snap_b = _synthetic_tree(500)
        snap_b["snapshot_id"] = "perf-gate-snap-b"
        snap_b["nodes"][10] = {**snap_b["nodes"][10], "label": "Changed Item 10", "name": "Changed Item 10"}

        # Compact snapshot + diff budget (generous 10x CI runner headroom).
        t0 = time.perf_counter()
        compact_a = snapshot_engine.build_compact_snapshot(snap_a, generation=1, viewport=(1280, 800))
        prev_entry = {
            "generation": 1,
            "snapshot_id": snap_a["snapshot_id"],
            "raw": snap_a,
            "compact": compact_a,
            "viewport": (1280, 800),
            "identity_to_ref": compact_a.get("_identity_to_ref", {}),
            "next_ref_counter": compact_a.get("_next_ref_counter", 1),
        }
        diff = snapshot_engine.diff_snapshots(prev_entry, snap_b, curr_generation=2, curr_viewport=(1280, 800))
        snap_diff_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(diff["modified"]), 1)
        self.assertLess(snap_diff_ms, 500.0, f"500-node compact+diff regressed: {snap_diff_ms:.1f}ms")

        # Settling _tree_map budget.
        t1 = time.perf_counter()
        tmap = settling._tree_map(snap_a, set())
        tmap_ms = (time.perf_counter() - t1) * 1000.0
        self.assertEqual(len(tmap), 500)
        self.assertLess(tmap_ms, 200.0, f"500-node settling._tree_map regressed: {tmap_ms:.1f}ms")

        # Selector match_node budget across 500 nodes.
        sel = {"role": "button", "label_contains": "Item 400"}
        t2 = time.perf_counter()
        matched = [n for n in snap_a["nodes"] if semantics.match_node(n, sel)]
        match_ms = (time.perf_counter() - t2) * 1000.0
        self.assertEqual(len(matched), 1)
        self.assertLess(match_ms, 100.0, f"500-node selector match regressed: {match_ms:.1f}ms")

    def test_direct_http_client_loopback_throughput_budget(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import socket

        payload = b'{"id":"perf-gate","ok":true}'

        class _H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                super().setup()

            def log_message(self, *_a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _H)
        srv.daemon_threads = True
        port = srv.server_port
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        with tempfile.TemporaryDirectory() as tmp:
            tok = Path(tmp) / "tok"
            tok.write_text("b" * 64, encoding="utf-8")
            client = agent.Client(
                {"transport": "local", "url": f"http://127.0.0.1:{port}", "session_id": "perf-gate"},
                tok,
            )
            try:
                client.fetch("/v1/session")  # warm keep-alive socket
                t0 = time.perf_counter()
                for _ in range(25):
                    client.fetch("/v1/session")
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 1000.0, f"25 keep-alive requests regressed: {elapsed_ms:.1f}ms")
            finally:
                client.close()
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
