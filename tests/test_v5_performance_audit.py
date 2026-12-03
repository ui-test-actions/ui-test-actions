import gc
import gzip
import hashlib
import json
import tracemalloc
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from agent import ClientError, _decompress_bounded
from benchmarks.bench_v5_core import fixture
from interaction_trace import BYTE_LIMIT, INPUT_LIMIT, InteractionTrace
from snapshot_engine import SnapshotHistory, build_compact_snapshot, diff_snapshots


class PerformanceContracts(unittest.TestCase):
    def test_snapshot_and_diff_match_v454(self):
        raw = fixture(500)
        compact = build_compact_snapshot(raw, generation=1)
        entry = SnapshotHistory().record(raw, compact)
        changed = dict(raw, snapshot_id="after", nodes=list(raw["nodes"]))
        changed["nodes"][-1] = dict(changed["nodes"][-1], enabled=False)
        diff = diff_snapshots(entry, changed, curr_generation=2)
        # Full public output and internal ref tables, recorded at 9a01365.
        digest = hashlib.sha256(json.dumps([compact, diff], sort_keys=True).encode()).hexdigest()
        self.assertEqual(digest, "b662e226f27a572de3854c103380d87d0974cb02986e05e7d473e5aa2b37be64")

    def test_depth_filter_and_display_use_distinct_ancestors(self):
        raw = fixture(30)
        raw["nodes"][2]["visible"] = False
        with patch("snapshot_engine._compute_depths", side_effect=AssertionError):
            lines = build_compact_snapshot(raw)["text"].splitlines()[1:]
        self.assertEqual([len(s) - len(s.lstrip()) for s in lines], [min(i, 8) for i in range(29)])
        cropped = build_compact_snapshot(raw, max_depth=3)
        self.assertEqual([n["id"] for n in cropped["nodes"]], ["0", "1", "3"])
        raw["nodes"][0]["parent_id"] = "1"
        cyclic = build_compact_snapshot(raw)
        self.assertTrue(cyclic["text"].splitlines()[1].startswith(" @e1"))

    def test_gzip_member_boundaries_and_limit(self):
        for size in (0, 100, 65535, 65536, 65537, 131072):
            with self.subTest(size=size):
                data = b"x" * size
                encoded = gzip.compress(data[:42]) + gzip.compress(data[42:])
                self.assertEqual(_decompress_bounded(encoded, size), data)
                if size:
                    with self.assertRaises(ClientError):
                        _decompress_bounded(encoded, size - 1)

    def test_small_response_memory_independent_of_download_ceiling(self):
        encoded = gzip.compress(b"x" * 1000)
        tracemalloc.start()
        try:
            for _ in range(500):
                self.assertEqual(len(_decompress_bounded(encoded, 40 << 20)), 1000)
            gc.collect()
            steady, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1 << 20)
        self.assertLess(steady, 64 << 10)

    def test_trace_saturation_preserves_redacted_event_and_transport_bounds(self):
        trace = InteractionTrace(SimpleNamespace(id="bench", target="linux"))
        trace.start()
        for i in range(10000):
            trace.command("text.insert", {"text": str(i)})
            trace.transport("sample")
        result = trace.stop()
        self.assertTrue(result["truncated"])
        self.assertLessEqual(trace.size, BYTE_LIMIT)
        self.assertEqual(len(result["events"]), INPUT_LIMIT)
        self.assertEqual(len(result["transport_events"]), 64)
        self.assertEqual(result["events"][-1]["action"]["params"], {"text": {"input": f"text_{INPUT_LIMIT}"}})
        self.assertEqual(len(result["inputs"]), INPUT_LIMIT)
