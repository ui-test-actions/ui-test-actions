"""Comprehensive tests for v4.1 features:
- Token consumption optimization (compact/summary, Arabic/RTL/grapheme-safe, container folding)
- Keyed structural snapshot diffs, stable @eN refs, generation pinning, reconstruction proof
- Automatic UI settling with native idle & volatile-widget quarantine + post-action settle/diff
- Android Accessibility daemon parser & iOS XCTest cross-process sheet escalation
- Physical Android & iOS discovery, CoreDevice readiness, wireless & fail-closed selection
- Decentralized cross-process device isolation, monotonic fencing tokens & Human Takeover
"""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from automation import Automation
from contract import CommandError
from device_isolation import DeviceLockStore, IsolationError, canonical_device_key
from ios_xctest import looks_like_remote_ios_sheet
from mcp_server import MCP
from mobile_driver import parse_daemon_tree
from physical_devices import (
    classify_adb_error,
    ios_physical_launch,
    parse_adb_devices_long,
    parse_devicectl_device_details,
    parse_devicectl_devices_json,
    parse_xctrace_devices,
    select_device_strict,
)
from settling import settle_ui
from snapshot_engine import (
    SnapshotHistory,
    apply_snapshot_diff,
    build_compact_snapshot,
    clean_text,
    diff_snapshots,
    parse_ref,
    truncate_graphemes,
)


def _make_complex_android_snapshot(snapshot_id="snap0001", counter_text="Clicks: 0", switch_on=False):
    """Realistic Jetpack Compose / Material3 Android screen with nested wrappers, Arabic RTL, offscreen items."""
    nodes = [
        {
            "id": "1", "parent_id": None, "role": "view", "native_role": "android.widget.FrameLayout",
            "name": "", "label": "", "text": "", "visible": True, "enabled": True,
            "bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            "raw_bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"clickable": False, "scrollable": False, "enabled": True, "package": "com.example.showcase"},
            "actions": [], "native": {"class": "android.widget.FrameLayout", "package": "com.example.showcase"},
        },
        # Redundant wrapper chain (should be collapsed in compact mode!)
        {
            "id": "2", "parent_id": "1", "role": "view", "native_role": "androidx.compose.ui.platform.ComposeView",
            "name": "", "label": "", "text": "", "visible": True, "enabled": True,
            "bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            "raw_bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"clickable": False, "enabled": True}, "actions": [],
            "native": {"class": "androidx.compose.ui.platform.ComposeView"},
        },
        {
            "id": "3", "parent_id": "2", "role": "scrollarea", "native_role": "android.view.View",
            "name": "", "label": "", "text": "", "visible": True, "enabled": True,
            "bounds": {"x": 0, "y": 120, "width": 1080, "height": 2200},
            "raw_bounds": {"x": 0, "y": 120, "width": 1080, "height": 2200},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"scrollable": True, "enabled": True}, "actions": ["scroll_forward", "scroll_backward"],
            "native": {"class": "android.view.View"},
        },
        # Compose Button with unlabeled parent + inner Text child (label promotion + child absorption!)
        {
            "id": "4", "parent_id": "3", "role": "button", "native_role": "android.view.View",
            "name": "", "label": "", "text": "", "visible": True, "enabled": True,
            "bounds": {"x": 40, "y": 200, "width": 460, "height": 120},
            "raw_bounds": {"x": 40, "y": 200, "width": 460, "height": 120},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "resource_id": "com.example.showcase:id/btn_primary",
            "accessibility_id": "com.example.showcase:id/btn_primary",
            "properties": {"clickable": True, "enabled": True, "focusable": True}, "actions": ["click"],
            "native": {"class": "android.view.View", "resource-id": "com.example.showcase:id/btn_primary"},
        },
        {
            "id": "5", "parent_id": "4", "role": "text", "native_role": "android.widget.TextView",
            "name": "", "label": "Submit Order", "text": "Submit Order", "visible": True, "enabled": True,
            "bounds": {"x": 80, "y": 230, "width": 380, "height": 60},
            "raw_bounds": {"x": 80, "y": 230, "width": 380, "height": 60},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"clickable": False, "enabled": True}, "actions": [],
            "native": {"class": "android.widget.TextView"},
        },
        # Switch with state
        {
            "id": "6", "parent_id": "3", "role": "switch", "native_role": "android.widget.Switch",
            "name": "Dark Mode", "label": "Dark Mode", "text": "Dark Mode", "value": "1" if switch_on else "0",
            "visible": True, "enabled": True,
            "bounds": {"x": 40, "y": 360, "width": 1000, "height": 120},
            "raw_bounds": {"x": 40, "y": 360, "width": 1000, "height": 120},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "accessibility_id": "switch_dark_mode", "resource_id": "switch_dark_mode",
            "properties": {"clickable": True, "checkable": True, "checked": switch_on, "enabled": True},
            "actions": ["click", "toggle"],
        },
        # Arabic / RTL textbox with BiDi marks + diacritics
        {
            "id": "7", "parent_id": "3", "role": "textbox", "native_role": "android.widget.EditText",
            "name": "\u200fحقل البحث\u202c", "label": "\u200fحقل البحث\u202c",
            "text": "\u200fمَرْحَبًا بِكُمْ فِي اخْتِبَارِ الوَاجِهَةِ العَرَبِيَّةِ\u202c",
            "value": "\u200fمَرْحَبًا بِكُمْ فِي اخْتِبَارِ الوَاجِهَةِ العَرَبِيَّةِ\u202c",
            "visible": True, "enabled": True,
            "bounds": {"x": 40, "y": 520, "width": 1000, "height": 120},
            "raw_bounds": {"x": 40, "y": 520, "width": 1000, "height": 120},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"editable": True, "focusable": True, "focused": True, "enabled": True},
            "actions": ["click", "focus", "set_value"],
        },
        # Dynamic counter text
        {
            "id": "8", "parent_id": "3", "role": "text", "native_role": "android.widget.TextView",
            "name": "", "label": counter_text, "text": counter_text, "visible": True, "enabled": True,
            "bounds": {"x": 40, "y": 680, "width": 400, "height": 60},
            "raw_bounds": {"x": 40, "y": 680, "width": 400, "height": 60},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"enabled": True}, "actions": [],
        },
    ]
    # Add 25 redundant wrapper/item rows + 6 offscreen items to simulate a real complex mobile list
    nid = 9
    for idx in range(25):
        w_id = str(nid); nid += 1
        nodes.append({
            "id": w_id, "parent_id": "3", "role": "view", "native_role": "android.widget.LinearLayout",
            "name": "", "label": "", "text": "", "visible": idx < 19, "enabled": True,
            "bounds": {"x": 20, "y": 760 + idx * 90, "width": 1040, "height": 84} if idx < 19 else None,
            "raw_bounds": {"x": 20, "y": 760 + idx * 90, "width": 1040, "height": 84},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"enabled": True, "clickable": False}, "actions": [],
            "native": {"class": "android.widget.LinearLayout", "package": "com.example.showcase"},
        })
        item_id = str(nid); nid += 1
        nodes.append({
            "id": item_id, "parent_id": w_id, "role": "button", "native_role": "android.widget.Button",
            "name": f"Catalog Item {idx + 1}", "label": f"Catalog Item {idx + 1}", "text": f"Catalog Item {idx + 1}",
            "visible": idx < 19, "enabled": True,
            "bounds": {"x": 40, "y": 765 + idx * 90, "width": 1000, "height": 74} if idx < 19 else None,
            "raw_bounds": {"x": 40, "y": 765 + idx * 90, "width": 1000, "height": 74},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "resource_id": f"com.example.showcase:id/item_{idx + 1}",
            "accessibility_id": f"com.example.showcase:id/item_{idx + 1}",
            "properties": {"clickable": True, "enabled": True, "focusable": True,
                           "class": "android.widget.Button", "package": "com.example.showcase"},
            "actions": ["click", "focus"],
            "native": {"class": "android.widget.Button", "package": "com.example.showcase",
                       "resource-id": f"com.example.showcase:id/item_{idx + 1}"},
        })
    return {
        "snapshot_id": snapshot_id,
        "nodes": nodes,
        "truncated": False,
        "focused_element_id": "7",
        "windows": [{
            "id": "android:win:1", "title": "Showcase", "owner_app": "com.example.showcase",
            "type": "application", "bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            "z_order": 1, "active": True, "focused": True, "modal": False, "dismissible": False,
        }],
    }


class TokenOptimizationTests(unittest.TestCase):
    def test_compact_and_summary_reduce_payload_and_preserve_interactivity(self):
        full = _make_complex_android_snapshot()
        compact = build_compact_snapshot(full, mode="compact", generation=101, viewport=(1080, 2400), target="android")
        summary = build_compact_snapshot(full, mode="summary", generation=101, viewport=(1080, 2400), target="android")

        full_json = json.dumps(full, ensure_ascii=False)
        compact_json = json.dumps({k: v for k, v in compact.items() if not k.startswith("_")}, ensure_ascii=False)
        summary_text = summary["text"]

        # Dramatic byte reduction (>65% for compact JSON, >85% for summary text!)
        self.assertLess(len(compact_json), len(full_json) * 0.40)
        self.assertLess(len(summary_text), len(full_json) * 0.18)

        # Compose unlabeled button promoted its inner text child ("Submit Order") and absorbed the redundant child!
        btn = next(n for n in compact["nodes"] if n["id"] == "4")
        self.assertEqual(btn["label"], "Submit Order")
        self.assertIn("ref", btn)
        self.assertNotIn("5", {n["id"] for n in compact["nodes"]})

        # Invisible BiDi control characters stripped while preserving visible Arabic text
        tb = next(n for n in compact["nodes"] if n["id"] == "7")
        self.assertNotIn("\u200f", tb["label"])
        self.assertNotIn("\u202c", tb["label"])
        self.assertIn("حقل البحث", tb["label"])

        # Offscreen items filtered out in visible_only mode with offscreen count hint
        self.assertGreater(sum(compact["offscreen"].values()), 0)
        self.assertLess(compact["node_count"], compact["raw_node_count"])

        # Verify actual LLM token reduction when tiktoken is available
        try:
            import tiktoken
            for enc_name in ("cl100k_base", "o200k_base"):
                enc = tiktoken.get_encoding(enc_name)
                t_full = len(enc.encode(full_json))
                t_compact_text = len(enc.encode(compact["text"]))
                t_summary_text = len(enc.encode(summary_text))
                reduction_compact = 1.0 - (t_compact_text / t_full)
                reduction_summary = 1.0 - (t_summary_text / t_full)
                self.assertGreater(reduction_compact, 0.70, f"{enc_name} compact reduction {reduction_compact:.2%}")
                self.assertGreater(reduction_summary, 0.80, f"{enc_name} summary reduction {reduction_summary:.2%}")
        except ImportError:
            pass

    def test_grapheme_safe_truncation_arabic_and_zwj_emoji(self):
        # Arabic with combining harakat (diacritics) must never leave a dangling combining mark
        arabic = "مَرْحَبًا بِكُمْ"
        trunc = truncate_graphemes(arabic, 4)
        self.assertTrue(trunc.endswith("…"))
        # Family ZWJ emoji is 1 grapheme cluster
        family = "👨‍👩‍👧‍👦HelloWorld"
        trunc_emoji = truncate_graphemes(family, 3)
        self.assertTrue(trunc_emoji.startswith("👨‍👩‍👧‍👦He"))

    def test_filtering_interactive_depth_scope_and_properties(self):
        full = _make_complex_android_snapshot()
        inter = build_compact_snapshot(full, mode="compact", interactive_only=True, generation=102)
        self.assertNotIn("8", {n["id"] for n in inter["nodes"]})  # Static text omitted
        self.assertIn("4", {n["id"] for n in inter["nodes"]})  # Button kept

        shallow = build_compact_snapshot(full, mode="compact", max_depth=1, generation=103)
        self.assertLess(len(shallow["nodes"]), len(full["nodes"]))

        props_only = build_compact_snapshot(full, mode="compact", properties_allowlist=["checked"], generation=104)
        sw = next(n for n in props_only["nodes"] if n["id"] == "6")
        self.assertEqual(set((sw.get("properties") or {}).keys()), {"checked"})


class SnapshotDiffAndRefTests(unittest.TestCase):
    def test_structural_diff_detects_all_changes_and_reconstructs_state(self):
        hist = SnapshotHistory(max_entries=8)
        s1 = _make_complex_android_snapshot("snap1", counter_text="Clicks: 0", switch_on=False)
        c1 = build_compact_snapshot(s1, mode="compact", generation=hist.next_generation(), viewport=(1080, 2400))
        e1 = hist.record(s1, c1, viewport=(1080, 2400))

        # Mutate s2: toggle switch, change counter text, move button bounds, add a toast, remove item 19, change focus
        s2 = copy.deepcopy(s1)
        s2["snapshot_id"] = "snap2"
        s2["focused_element_id"] = "6"
        for n in s2["nodes"]:
            if n["id"] == "6":
                n["properties"]["checked"] = True
                n["value"] = "1"
                n["properties"]["focused"] = True
            if n["id"] == "7":
                n["properties"]["focused"] = False
            if n["id"] == "8":
                n["label"] = "Clicks: 1"
                n["text"] = "Clicks: 1"
            if n["id"] == "4":
                n["bounds"] = {"x": 40, "y": 240, "width": 460, "height": 120}
        # Remove last visible item
        s2["nodes"] = [n for n in s2["nodes"] if n["id"] != "46"]
        # Add a new alert/snackbar text
        s2["nodes"].append({
            "id": "999", "parent_id": "3", "role": "text", "native_role": "android.widget.TextView",
            "name": "", "label": "Saved successfully", "text": "Saved successfully",
            "visible": True, "enabled": True,
            "bounds": {"x": 40, "y": 2100, "width": 900, "height": 80},
            "raw_bounds": {"x": 40, "y": 2100, "width": 900, "height": 80},
            "owner_app": "com.example.showcase", "window_id": "android:win:1",
            "properties": {"enabled": True}, "actions": [],
        })

        diff = diff_snapshots(e1, s2, curr_generation=hist.next_generation(), curr_viewport=(1080, 2400))
        self.assertEqual(diff["mode"], "diff")
        self.assertFalse(diff["unchanged"])
        self.assertTrue(diff["focus_changed"])
        self.assertGreaterEqual(diff["counts"]["added"], 1)
        self.assertGreaterEqual(diff["counts"]["removed"], 1)
        self.assertGreaterEqual(diff["counts"]["modified"], 2)

        # Stable @eN ref carry-forward on unchanged button/switch
        sw_ref_1 = e1["node_id_to_ref"]["6"]
        sw_ref_2 = diff["_compact_internal"]["_node_id_to_ref"]["6"]
        self.assertEqual(sw_ref_1, sw_ref_2)

        # Reconstruction proof: apply_snapshot_diff(s1, diff) reproduces s2 semantic state!
        reconstructed = apply_snapshot_diff(s1, diff)
        self.assertEqual(reconstructed["focused_element_id"], "6")
        sw_rec = next(v for v in reconstructed["nodes_by_key"].values() if v["id"] == "6")
        self.assertTrue(sw_rec["checked"])
        self.assertEqual(sw_rec["value"], "1")
        added_rec = next(v for v in reconstructed["nodes_by_key"].values() if v["label"] == "Saved successfully")
        self.assertEqual(added_rec["id"], "999")

    def test_automatic_full_recovery_on_viewport_app_or_high_churn(self):
        hist = SnapshotHistory(max_entries=3)
        s1 = _make_complex_android_snapshot("snap1")
        c1 = build_compact_snapshot(s1, mode="compact", generation=hist.next_generation(), viewport=(1080, 2400))
        e1 = hist.record(s1, c1, viewport=(1080, 2400))

        # Viewport rotation triggers full_recovery
        d_rot = diff_snapshots(e1, s1, curr_generation=hist.next_generation(), curr_viewport=(2400, 1080))
        self.assertEqual(d_rot["mode"], "full_recovery")
        self.assertEqual(d_rot["recovery_reason"], "viewport_changed")

        # App switch triggers full_recovery
        s_other = copy.deepcopy(s1)
        s_other["windows"][0]["owner_app"] = "com.android.settings"
        d_app = diff_snapshots(e1, s_other, curr_generation=hist.next_generation(), curr_viewport=(1080, 2400))
        self.assertEqual(d_app["mode"], "full_recovery")
        self.assertEqual(d_app["recovery_reason"], "app_changed")

        # Ring buffer evicts oldest generations
        g_first = e1["generation"]
        for i in range(4):
            ci = build_compact_snapshot(s1, mode="compact", generation=hist.next_generation())
            hist.record(s1, ci)
        self.assertIsNone(hist.get(generation=g_first))

    def test_parse_ref(self):
        self.assertEqual(parse_ref("@e12"), ("@e12", None))
        self.assertEqual(parse_ref("@e7-s402"), ("@e7", 402))
        with self.assertRaises(ValueError):
            parse_ref("invalid-ref")


class AutomaticSettlingTests(unittest.TestCase):
    def test_volatile_widget_quarantine_settles_without_timeout(self):
        tick = [0]

        def capture():
            tick[0] += 1
            snap = _make_complex_android_snapshot(f"s{tick[0]}")
            # Add a continuously ticking clock, a spinner, AND a custom oscillating ticker badge
            snap["nodes"].append({
                "id": "500", "parent_id": "3", "role": "progress", "native_role": "ProgressBar",
                "name": "", "label": "Loading", "text": f"{tick[0] * 10}%", "visible": True, "enabled": True,
                "bounds": {"x": 500, "y": 100, "width": 60, "height": 60}, "properties": {},
            })
            snap["nodes"].append({
                "id": "501", "parent_id": "3", "role": "text", "native_role": "TextView",
                "name": "", "label": f"12:34:{tick[0]:02d}", "text": f"12:34:{tick[0]:02d}",
                "visible": True, "enabled": True,
                "bounds": {"x": 900, "y": 10, "width": 120, "height": 30}, "properties": {},
            })
            # Custom non-timer continuously mutating banner (must be auto-quarantined!)
            snap["nodes"].append({
                "id": "502", "parent_id": "3", "role": "text", "native_role": "TextView",
                "accessibility_id": "live_ticker", "name": "",
                "label": f"BTC ${90000 + tick[0]}", "text": f"BTC ${90000 + tick[0]}",
                "visible": True, "enabled": True,
                "bounds": {"x": 40, "y": 140, "width": 300, "height": 40}, "properties": {},
            })
            return snap

        res = settle_ui(capture, mode="fast", quiet_ms=120, timeout_ms=2500, viewport=(1080, 2400))
        self.assertTrue(res["settled"], res)
        self.assertLess(res["waited_ms"], 1500)
        self.assertTrue(any("live_ticker" in k for k in res["ignored_volatile_nodes"]))

    def test_native_event_seq_fast_path(self):
        snap = _make_complex_android_snapshot("sn1")
        res = settle_ui(
            lambda: snap,
            mode="fast",
            quiet_ms=150,
            timeout_ms=1500,
            native_status_fn=lambda: {"ok": True, "event_seq": 42, "quiet_ms": 400},
        )
        self.assertTrue(res["settled"])
        self.assertLess(res["waited_ms"], 400)


class DaemonAndXCTestTests(unittest.TestCase):
    def test_parse_daemon_tree_nodes_windows_range_and_password_redaction(self):
        payload = {
            "ok": True, "cache_hit": False, "event_seq": 17, "extract_ms": 18, "serialize_ms": 3, "total_ms": 21,
            "windows": [{
                "id": "android:win:7", "title": "Showcase", "owner_app": "com.example.app",
                "type": "application", "z_order": 1, "active": True, "focused": True, "modal": False,
                "dismissible": False, "bounds": {"x": 0, "y": 0, "width": 1080, "height": 2400},
            }],
            "nodes": [
                {
                    "id": "1", "parent_id": None, "window_id": "android:win:7",
                    "class": "android.widget.SeekBar", "package": "com.example.app",
                    "resource_id": "com.example.app:id/vol", "text": "", "content_desc": "Volume", "hint": "",
                    "visible": True, "enabled": True, "clickable": False, "long_clickable": False,
                    "scrollable": False, "focusable": True, "focused": False, "checkable": False,
                    "checked": False, "selected": False, "editable": False, "password": False,
                    "bounds": {"x": 40, "y": 400, "width": 1000, "height": 80},
                    "range": {"min": 0.0, "max": 100.0, "current": 65.0},
                },
                {
                    "id": "2", "parent_id": "1", "window_id": "android:win:7",
                    "class": "android.widget.EditText", "package": "com.example.app",
                    "resource_id": "com.example.app:id/pwd", "text": "supersecret", "content_desc": "Secret", "hint": "",
                    "visible": True, "enabled": True, "clickable": True, "long_clickable": False,
                    "scrollable": False, "focusable": True, "focused": True, "checkable": False,
                    "checked": False, "selected": False, "editable": True, "password": True,
                    "bounds": {"x": 40, "y": 520, "width": 1000, "height": 80},
                },
            ],
        }
        parsed = parse_daemon_tree(payload)
        self.assertEqual(parsed["performance"]["engine"], "a11y_daemon")
        self.assertEqual(parsed["performance"]["extract_ms"], 18.0)
        self.assertEqual(parsed["focused_element_id"], "2")
        slider = parsed["nodes"][0]
        self.assertEqual(slider["role"], "slider")
        self.assertEqual(slider["numeric_value"], 65.0)
        pwd = parsed["nodes"][1]
        self.assertEqual(pwd["text"], "")
        self.assertEqual(pwd["name"], "")
        self.assertTrue(pwd["properties"]["password"])

    def test_looks_like_remote_ios_sheet_detects_document_picker(self):
        blind_picker = {
            "nodes": [
                {"id": "0", "role": "tab", "label": "Recents"},
                {"id": "1", "role": "tab", "label": "Browse"},
                {"id": "2", "role": "button", "label": "Cancel"},
            ]
        }
        self.assertTrue(looks_like_remote_ios_sheet(blind_picker))
        normal_app = {
            "nodes": [
                {"id": "0", "role": "button", "label": "Open File Picker"},
                {"id": "1", "role": "text", "label": "Showcase"},
            ]
        }
        self.assertFalse(looks_like_remote_ios_sheet(normal_app))


class PhysicalDeviceTests(unittest.TestCase):
    def test_parse_adb_devices_and_error_classification(self):
        raw = (
            "List of devices attached\n"
            "R5CR123456A            device usb:1-1 product:oriole model:Pixel_6 device:oriole transport_id:2\n"
            "192.168.1.50:5555      device product:panther model:Pixel_7 device:panther transport_id:3\n"
            "emulator-5554          device product:sdk_gphone64_x86_64 model:sdk_gphone64_x86_64 transport_id:1\n"
            "ZX1G223344             unauthorized usb:1-2 transport_id:4\n"
            "AB99887766             offline usb:1-3 transport_id:5\n"
        )
        devs = parse_adb_devices_long(raw)
        self.assertEqual(len(devs), 5)
        by_id = {d["id"]: d for d in devs}
        self.assertEqual(by_id["R5CR123456A"]["transport"], "usb")
        self.assertEqual(by_id["192.168.1.50:5555"]["transport"], "wireless")
        self.assertEqual(by_id["emulator-5554"]["transport"], "emulator")
        self.assertFalse(by_id["ZX1G223344"]["ready"])
        self.assertEqual(by_id["ZX1G223344"]["state"], "unauthorized")
        self.assertFalse(by_id["AB99887766"]["ready"])

        self.assertEqual(classify_adb_error("error: device unauthorized.")["code"], "device_unauthorized")
        self.assertEqual(classify_adb_error("error: device unauthorized.")["dispatched"], "no")
        self.assertEqual(classify_adb_error("adb: error: failed to read copy response: connection reset")["dispatched"], "unknown")
        self.assertEqual(classify_adb_error("INSTALL_FAILED_USER_RESTRICTED")["code"], "oem_install_restricted")

    def test_devicectl_schema_drift_and_ddi_non_blocking_invariant(self):
        # Schema variant A: top-level result.* with ddiServicesAvailable=False (MUST NOT block pre-build!)
        v_a = {
            "info": {"outcome": "success"},
            "result": {
                "identifier": "CD-1",
                "hardwareProperties": {"udid": "00008130-0011223344556677", "marketingName": "iPhone 16 Pro"},
                "deviceProperties": {"osVersionNumber": "18.3", "developerModeStatus": "enabled",
                                     "bootState": "booted", "ddiServicesAvailable": False},
                "connectionProperties": {"tunnelState": "connected", "pairingState": "paired"},
            },
        }
        parsed_a = parse_devicectl_device_details(v_a)
        self.assertTrue(parsed_a["ready_for_build"])
        self.assertIsNone(parsed_a["blocked_reason"])

        # Schema variant B: nested result.device.* with developerModeStatus=disabled (MUST block!)
        v_b = {
            "info": {"outcome": "success"},
            "result": {
                "device": {
                    "identifier": "CD-2",
                    "hardwareProperties": {"udid": "00008130-9988776655443322"},
                    "deviceProperties": {"developerModeStatus": "disabled"},
                    "connectionProperties": {"pairingState": "paired"},
                }
            },
        }
        parsed_b = parse_devicectl_device_details(v_b)
        self.assertFalse(parsed_b["ready_for_build"])
        self.assertEqual(parsed_b["blocked_reason"], "developer_mode_disabled")

    def test_xctrace_parser_and_strict_selection(self):
        xctrace_out = (
            "== Devices ==\n"
            "MacBook Pro (00008112-0011)\n"
            "Kira's iPhone 15 Pro (18.2) (00008130-0011223344556677)\n"
            "== Simulators ==\n"
            "iPhone 17 Pro (26.5) (11111111-2222-3333-4444-555555555555)\n"
        )
        devs = parse_xctrace_devices(xctrace_out)
        self.assertEqual(len(devs), 1)
        self.assertEqual(devs[0]["form_factor_hardware"], "physical")
        self.assertEqual(devs[0]["id"], "00008130-0011223344556677")

        # Multi-device fail-closed selection
        two = [
            {"id": "dev-a", "ready": True, "form_factor_hardware": "physical", "model": "Pixel 8"},
            {"id": "dev-b", "ready": True, "form_factor_hardware": "emulator", "model": "Pixel 6"},
        ]
        with self.assertRaises(ValueError):
            select_device_strict(two, None)
        self.assertEqual(select_device_strict(two, "dev-a")["id"], "dev-a")

    def test_devicectl_launch_flag_ordering(self):
        with patch("physical_devices._run_cmd", return_value=(0, b"", b"")) as mock_run:
            ios_physical_launch("UDID-1", "com.example.app", payload_url="myapp://open", launch_args=["--fast"])
            argv = mock_run.call_args[0]
            self.assertLess(argv.index("--payload-url"), argv.index("com.example.app"))
            self.assertLess(argv.index("com.example.app"), argv.index("--"))


class DeviceIsolationAndTakeoverTests(unittest.TestCase):
    def test_concurrent_contention_monotonic_fencing_transfer_and_crash_recovery(self):
        with tempfile.TemporaryDirectory(prefix="uita-iso-") as td:
            store = DeviceLockStore(td)
            dk = canonical_device_key("android", "emulator-5554")

            # 8 concurrent threads race to reserve the same device -> exactly 1 succeeds!
            results = []
            errors = []

            def try_reserve(i):
                try:
                    results.append(store.reserve(dk, agent_id=f"agent-{i}", ttl_ms=30000, wait_ms=0))
                except IsolationError as err:
                    errors.append(err.code)

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(try_reserve, range(8)))

            self.assertEqual(len(results), 1)
            self.assertEqual(len(errors), 7)
            self.assertTrue(all(c == "device_in_use" for c in errors))

            lease1 = results[0]
            ft1 = lease1["fence_token"]

            # Transfer ownership to agent-next -> old fence token MUST be rejected!
            lease2 = store.transfer(dk, from_lease_id=lease1["lease_id"], to_agent_id="agent-next")
            self.assertGreater(lease2["fence_token"], ft1)
            with self.assertRaises(IsolationError) as ctx:
                with store.guard_mutation(dk, lease_id=lease1["lease_id"], fence_token=ft1):
                    pass
            self.assertEqual(ctx.exception.code, "fence_token_stale")

            # New owner succeeds
            with store.guard_mutation(dk, lease_id=lease2["lease_id"], fence_token=lease2["fence_token"]):
                pass

            # Simulated dead-PID crash recovery
            sp = store._device_dir(dk) / "state.json"
            st = json.loads(sp.read_text(encoding="utf-8"))
            st["lease"]["owner"]["pid"] = 99999999  # non-existent PID
            sp.write_text(json.dumps(st), encoding="utf-8")
            lease3 = store.reserve(dk, agent_id="agent-survivor", ttl_ms=30000)
            self.assertGreater(lease3["fence_token"], lease2["fence_token"])

    def test_automation_end_to_end_ref_settle_diff_and_human_takeover(self):
        with tempfile.TemporaryDirectory(prefix="uita-auto-") as td:
            store = DeviceLockStore(td)
            state = {"clicks": 0, "switch": False}

            class FakeDriver:
                device = "emulator-5554"

                def capabilities(self):
                    return ["tree.snapshot", "pointer.click", "pointer.drag", "text.insert", "device.info"]

                def native_settle_status(self):
                    return {"ok": True, "event_seq": state["clicks"] + 1, "quiet_ms": 500}

                def execute(self, cmd, params):
                    if cmd == "tree.snapshot":
                        return _make_complex_android_snapshot(
                            f"s{state['clicks']}",
                            counter_text=f"Clicks: {state['clicks']}",
                            switch_on=state["switch"],
                        )
                    if cmd == "pointer.click":
                        state["clicks"] += 1
                        return {"clicked": True}
                    return {}

            session = Mock(target="android", id="sess1234", size=(1080, 2400),
                           deadline=time.monotonic() + 300, startup={})
            dk = canonical_device_key("android", "emulator-5554")
            lease = store.reserve(dk, agent_id="agent-alpha", session_id="sess1234", ttl_ms=60000)
            auto = Automation(session, FakeDriver(), isolation_store=store, isolation_lease=lease)

            # 1. Compact snapshot mints @eN refs
            status, reply = auto.execute({"command": "tree.snapshot", "params": {"format": "compact"}})
            self.assertEqual(status, 200)
            snap = reply["result"]
            self.assertEqual(snap["format"], "compact")
            btn = next(n for n in snap["nodes"] if n.get("label") == "Submit Order")
            btn_ref = btn["ref"]

            # 2. Click by @eN ref + automatic settle + incremental diff in ONE call!
            status, reply = auto.execute({
                "command": "element.click",
                "params": {"ref": btn_ref, "settle": "fast", "return_diff": True},
            })
            self.assertEqual(status, 200)
            self.assertTrue(reply["result"]["settle"]["settled"])
            self.assertEqual(reply["result"]["diff"]["mode"], "diff")
            self.assertGreaterEqual(reply["result"]["diff"]["counts"]["modified"], 1)

            # 3. Human Takeover pauses agent mutations (HTTP 423) while keeping read-only inspection working!
            st_tk, tk_reply = auto.execute({"command": "takeover.start", "params": {"reason": "Solve 2FA"}})
            self.assertEqual(st_tk, 200)
            hold_id = tk_reply["result"]["hold_id"]

            # Mutation MUST be blocked with HTTP 423 human_takeover_active!
            st_blk, blk_reply = auto.execute({"command": "pointer.click", "params": {"x": 100, "y": 200}})
            self.assertEqual(st_blk, 423)
            self.assertEqual(blk_reply["error"]["code"], "human_takeover_active")

            # Read-only snapshot MUST still succeed during Human Takeover!
            st_ro, _ = auto.execute({"command": "tree.snapshot", "params": {"format": "summary"}})
            self.assertEqual(st_ro, 200)

            # Release Human Takeover -> agent resumes mutating seamlessly with preserved lease!
            st_rel, rel_reply = auto.execute({"command": "takeover.release", "params": {"hold_id": hold_id}})
            self.assertEqual(st_rel, 200)
            self.assertIsNotNone(rel_reply["result"]["resumed_lease"])

            st_ok, _ = auto.execute({"command": "pointer.click", "params": {"x": 100, "y": 200}})
            self.assertEqual(st_ok, 200)


class McpV41SurfaceTests(unittest.TestCase):
    def test_mcp_exposes_v41_tools(self):
        fake_dev = Mock()
        fake_dev.inspect.return_value = {"ok": True, "result": {"format": "compact", "nodes": []}}
        fake_dev.diff.return_value = {"ok": True, "result": {"mode": "diff", "unchanged": True}}
        fake_dev.settle.return_value = {"ok": True, "result": {"settled": True}}
        fake_dev.devices.return_value = {"ok": True, "result": {"devices": []}}
        fake_dev.takeover_status.return_value = {"ok": True, "result": {"human_takeover": {"active": False}}}
        group = Mock()
        group.device.return_value = fake_dev
        mcp = MCP(group)
        mcp.phase = "ready"
        listed = mcp.request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        names = {t["name"] for t in listed}
        for required in ("ui_inspect", "ui_diff", "ui_settle", "ui_devices", "ui_reserve_device", "ui_release_device", "ui_takeover"):
            self.assertIn(required, names)
        res = mcp.invoke("ui_inspect", {"device": "phone", "format": "compact", "interactive_only": True})
        self.assertFalse(res["isError"])
        fake_dev.inspect.assert_called_once()


if __name__ == "__main__":
    unittest.main()
