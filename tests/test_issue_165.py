"""Regression tests for issue #165: x86sim `type` safe error classification and pre-delivery recovery."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from contract import CommandError  # noqa: E402
from ios_x86sim import X86Sim, _classify_type_error  # noqa: E402

SECRET = "S3cret-reason=miss_leaked_token-99!"


def _make_driver(*, target_text=True, text_command="type", viewport=(402, 874), capture_size=(1206, 2622)):
    drv = object.__new__(X86Sim)
    drv.command = ("/usr/bin/x86sim", "--phone", "ci-phone")
    drv.device = "ci-phone"
    drv.app_ids = frozenset({"me.parlor.ios.debug"})
    drv.install_paths = {}
    drv.secure_field_ids = frozenset()
    drv.long_install = False
    drv.native_secure_focus = False
    drv.native_details = False
    drv.switch_drag = False
    drv.disable_ocr = True
    drv.direct_tap = False
    drv.target_text = target_text
    drv.text_command = text_command
    drv.viewport = viewport
    drv.capture_size = capture_size
    return drv


def _plain_element(*, ref="e5", oid="0xabc", label="Player 3", value="", focused=True, covered=False, frame=None):
    return {
        "ref": ref,
        "app": "me.parlor.ios.debug",
        "pid": 3857,
        "oid": oid,
        "role": "textfield",
        "label": label,
        "value": value,
        "focused": focused,
        "enabled": True,
        "covered": covered,
        "frame": frame or [24, 620, 354, 48],
    }


def _keyboard_elements():
    return [
        {"ref": "e90", "app": "com.apple.InputUI", "pid": 99, "oid": "kb1",
         "role": "key", "label": "q", "layer": "keyboard", "window": "UIRemoteKeyboardWindow",
         "enabled": True, "frame": [0, 560, 402, 314]},
    ]


class Issue165ClassifyTypeErrorTests(unittest.TestCase):
    def test_darwinkit_v120_pre_delivery_errors_map_to_safe_tokens(self):
        cases = (
            ("Error: could not confirm focus on target reason=ref_missing", "focus_ref_missing", True),
            ("Error: could not confirm focus on target reason=not_editor", "target_not_editor", True),
            ("Error: could not confirm focus on target reason=target_changed", "focus_target_changed", True),
            ("Error: could not confirm focus on target reason=no_responder", "no_text_responder", True),
            ("Error: could not confirm focus on target reason=mismatch", "wrong_text_responder", True),
            ("Error: could not confirm focus on target reason=incomplete_tree", "focus_incomplete_tree", True),
            ("Error: could not confirm focus on target reason=timeout", "focus_incomplete_tree", True),
            ("Error: could not confirm focus on target reason=miss_not_unique_common", "focus_binding_miss", True),
            ("Error: could not confirm focus on target reason=other", "focus_unconfirmed", True),
            ("Error: target changed", "target_changed", True),
            ("Error: foreground snapshot unavailable", "foreground_snapshot_unavailable", True),
            ("Error: cannot establish target ownership", "target_ownership_unavailable", True),
            ("Error: missing target focus reply", "missing_target_focus_reply", True),
            ("Error: missing foreground endpoint", "missing_foreground_endpoint", True),
            ("Error: receiver could not bind the focused input", "receiver_bind_failed", True),
            ("Error: cannot confirm input privacy", "input_privacy_unconfirmed", True),
            ("Error: cannot establish foreground input ownership", "foreground_ownership_unavailable", True),
            ("Error: no confirmed foreground editor", "no_text_responder", True),
            ("Error: cannot establish a unique foreground editor", "ambiguous_foreground_editor", True),
            ("Error: another process also reports a focused editor", "wrong_text_responder", True),
            ("Error: input rejected", "input_rejected", True),
            ("Error: @e5 \"Player 3\" is under the keyboard and the content does not scroll it up", "covered_by_keyboard", True),
            # Legacy CLI phrases stay supported
            ("no focused text field", "no_text_responder", True),
            ("the focus moved from @e1 to @e2", "wrong_text_responder", True),
        )
        for stderr, expected_reason, expected_pre in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(_classify_type_error(stderr), (expected_reason, expected_pre))

    def test_post_delivery_and_unknown_errors_are_strictly_non_retryable(self):
        cases = (
            ("Error: protected input delivery unconfirmed", "protected_delivery_unconfirmed"),
            ("Error: input delivery outcome unknown", "delivery_outcome_unknown"),
            ("Error: engine delivery outcome unknown", "delivery_outcome_unknown"),
            ("Error: key delivery failed", "key_delivery_failed"),
            ("Error: key destination changed", "key_delivery_failed"),
            ("Error: requested key operation cannot be bound to this field", "key_operation_unbound"),
            # Fail-closed when both pre-delivery and post-delivery phrases appear
            ("target changed; input delivery outcome unknown", "delivery_outcome_unknown"),
            # Fail-closed on unknown or absent reason= after focus marker, or reason= appearing before marker
            ("Error: could not confirm focus on target reason=future_unknown_tok", "focus_unconfirmed"),
            ("Error: could not confirm focus on target", "focus_unconfirmed"),
            ("reason=ref_missing: could not confirm focus on target", "focus_unconfirmed"),
            # Quoted guest labels must never spoof pre-delivery tokens
            ('Error: @e5 "target changed" unrecognized crash', None),
            ('Error: "could not confirm focus on target reason=ref_missing" crash', None),
            ("unrecognized crash output", None),
        )
        for stderr, expected_reason in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(_classify_type_error(stderr), (expected_reason, False))

    def test_privacy_unconfirmed_is_never_shadowed_by_focus_or_pre_delivery_phrases(self):
        cases = (
            "Error: could not confirm focus on target reason=ref_missing; cannot confirm input privacy",
            "Error: target changed; cannot confirm input privacy",
        )
        for stderr in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(_classify_type_error(stderr), ("input_privacy_unconfirmed", True))

    def test_run_ignores_stdout_when_stderr_present_and_falls_back_only_when_stderr_blank(self):
        drv = _make_driver()
        # Non-empty unrecognized stderr must NOT be overridden by pre-delivery phrase in stdout.
        err = subprocess.CalledProcessError(
            1, ["x86sim"],
            output="target changed",
            stderr="Error: unrecognized crash\n",
        )
        with patch("ios_x86sim.subprocess.run", side_effect=err):
            with self.assertRaises(CommandError) as raised:
                drv._run("type", "--into", "@e5", "--after", "none", "Alice")
        self.assertFalse(raised.exception.retryable)
        self.assertNotIn("backend_reason", raised.exception.details)

        # Completely blank stderr falls back to stdout.
        err_blank = subprocess.CalledProcessError(
            1, ["x86sim"],
            output="Error: target changed\n",
            stderr="   \n",
        )
        with patch("ios_x86sim.subprocess.run", side_effect=err_blank):
            with self.assertRaises(CommandError) as raised2:
                drv._run("type", "--into", "@e5", "--after", "none", "Alice")
        self.assertTrue(raised2.exception.retryable)
        self.assertEqual(raised2.exception.details["backend_reason"], "target_changed")

    def test_foreground_snapshot_unavailable_requires_after_none_to_be_retryable(self):
        drv = _make_driver()
        err = subprocess.CalledProcessError(1, ["x86sim"], stderr="Error: foreground snapshot unavailable\n")
        # With --after none -> strictly pre-delivery, retryable=True
        with patch("ios_x86sim.subprocess.run", side_effect=err):
            with self.assertRaises(CommandError) as with_after_none:
                drv._run("type", "--into", "@e5", "--clear", "--after", "none", "Alice")
        self.assertTrue(with_after_none.exception.retryable)
        self.assertEqual(with_after_none.exception.details["backend_reason"], "foreground_snapshot_unavailable")
        self.assertTrue(with_after_none.exception.details["pre_delivery"])

        # Without --after none (direct/legacy call) -> could be post-delivery snapshot, fail-closed
        with patch("ios_x86sim.subprocess.run", side_effect=err):
            with self.assertRaises(CommandError) as without_after_none:
                drv._run("type", "--into", "@e5", "Alice")
        self.assertFalse(without_after_none.exception.retryable)
        self.assertEqual(without_after_none.exception.details["backend_reason"], "foreground_snapshot_unavailable")
        self.assertFalse(without_after_none.exception.details["pre_delivery"])

    def test_run_surfaces_safe_reason_and_rc_without_leaking_typed_secrets(self):
        drv = _make_driver()
        err = subprocess.CalledProcessError(
            1, ["x86sim"],
            output=SECRET,
            stderr=f"Error: could not confirm focus on target reason=miss_secret_{SECRET}",
        )
        with patch("ios_x86sim.subprocess.run", side_effect=err):
            with self.assertRaises(CommandError) as raised:
                drv._run("type", "--into", "@e5", "--clear", "--after", "none", SECRET)

        exc = raised.exception
        self.assertEqual(exc.status, 503)
        self.assertEqual(exc.code, "backend_failed")
        self.assertTrue(exc.retryable)
        self.assertEqual(exc.details["returncode"], 1)
        self.assertEqual(exc.details["backend_reason"], "focus_binding_miss")
        self.assertTrue(exc.details["pre_delivery"])
        self.assertIn("rc=1", str(exc))
        self.assertIn("reason=focus_binding_miss", str(exc))
        # Strict secret redaction: neither SECRET nor custom miss_* suffix may appear
        combined = f"{exc} {exc.details}"
        self.assertNotIn(SECRET, combined)
        self.assertNotIn("miss_secret", combined)

    def test_run_marks_post_delivery_and_privacy_errors_non_retryable(self):
        drv = _make_driver()
        for stderr, expected_reason in (
            ("Error: protected input delivery unconfirmed", "protected_delivery_unconfirmed"),
            ("Error: cannot confirm input privacy", "input_privacy_unconfirmed"),
            ("Error: unknown failure", None),
        ):
            with self.subTest(stderr=stderr):
                err = subprocess.CalledProcessError(2, ["x86sim"], stderr=stderr)
                with patch("ios_x86sim.subprocess.run", side_effect=err):
                    with self.assertRaises(CommandError) as raised:
                        drv._run("type", "--into", "@e5", "Alice")
                self.assertFalse(raised.exception.retryable)
                self.assertEqual(raised.exception.details["returncode"], 2)
                self.assertEqual(raised.exception.details.get("backend_reason"), expected_reason)


class Issue165PreDeliveryRecoveryTests(unittest.TestCase):
    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_replace_text_recovers_from_keyboard_covered_target_changed_and_ref_shift(self):
        """Repro of #165: Compose multi-field Player Entry field is covered by the keyboard;
        darwinkit v1.2.0 fails attempt 1 with `target changed` (!covered); X86Sim scrolls it
        clear of the keyboard, tracks its shifted @ref by oid, and succeeds on attempt 2."""
        drv = _make_driver()
        state = {"covered": True, "ref": "e5", "value": "", "typed_calls": [], "swipes": 0}

        def fake_snapshot(*, native_details=False, timeout=30, retry=True):
            return {
                "schema": 1,
                "phone": "ci-phone",
                "front": ["me.parlor.ios.debug"],
                "locked": False,
                "screen": [402, 874],
                "elements": [
                    _plain_element(
                        ref=state["ref"],
                        oid="0xplayer3",
                        value=state["value"],
                        focused=True,
                        covered=state["covered"],
                        frame=[24, 620 if state["covered"] else 320, 354, 48],
                    ),
                    *_keyboard_elements(),
                ],
            }

        def fake_native_focus(_snap, field, *, allow_unfocused=False):
            return {
                "focused": True,
                "text_input": True,
                "kind": "textfield",
                "privacy": "plain",
                "oid": field["oid"],
                "expected_oid": field["oid"],
                "input_binding": "b1",
                "value": state["value"],
            }

        def fake_subprocess_run(cmd, **_kw):
            args = cmd[3:]  # strip /usr/bin/x86sim --phone ci-phone
            if args[0] == "swipe":
                state["swipes"] += 1
                state["covered"] = False
                state["ref"] = "e11"  # ref shifts after scroll/recomposition
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if args[0] == "type":
                state["typed_calls"].append(tuple(args))
                if state["covered"]:
                    raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")
                state["value"] = args[-1]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv._snapshot = fake_snapshot
        drv._native_focus = fake_native_focus

        with patch("ios_x86sim.subprocess.run", side_effect=fake_subprocess_run):
            res = drv.replace_text({"text": "Alice"})

        self.assertEqual(res, {"ok": True, "verified": True, "method": "native"})
        self.assertEqual(state["swipes"], 1)
        self.assertEqual(
            state["typed_calls"],
            [
                ("type", "--into", "@e5", "--clear", "--after", "none", "Alice"),
                ("type", "--into", "@e11", "--clear", "--after", "none", "Alice"),
            ],
        )

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_replace_text_never_retries_post_delivery_outcome_unknown(self):
        drv = _make_driver()
        calls = []
        drv._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
            "locked": False, "screen": [402, 874], "elements": [_plain_element()],
        }
        drv._native_focus = lambda _s, f, *, allow_unfocused=False: {
            "focused": True, "text_input": True, "kind": "textfield", "privacy": "plain",
            "oid": f["oid"], "expected_oid": f["oid"], "input_binding": "b1", "value": "",
        }

        def fake_subprocess_run(cmd, **_kw):
            calls.append(tuple(cmd[3:]))
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: input delivery outcome unknown\n")

        with patch("ios_x86sim.subprocess.run", side_effect=fake_subprocess_run):
            with self.assertRaises(CommandError) as raised:
                drv.replace_text({"text": "Alice"})

        self.assertEqual(len(calls), 1)
        self.assertEqual(raised.exception.status, 503)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(raised.exception.details["backend_reason"], "delivery_outcome_unknown")
        self.assertFalse(raised.exception.details["pre_delivery"])

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_retries_pre_delivery_ref_shift_for_same_oid_and_blocks_post_delivery(self):
        drv = _make_driver(target_text=True, text_command="type")
        state = {"attempt": 0, "calls": []}

        def fake_snapshot(*, native_details=False, timeout=30, retry=True):
            ref = "e5" if state["attempt"] == 0 else "e9"
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [_plain_element(ref=ref, oid="0xfield1")],
            }

        def fake_subprocess_run(cmd, **_kw):
            args = tuple(cmd[3:])
            state["calls"].append(args)
            if state["attempt"] == 0:
                state["attempt"] += 1
                raise subprocess.CalledProcessError(
                    1, cmd, stderr="Error: could not confirm focus on target reason=ref_missing\n"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv._snapshot = fake_snapshot
        with patch("ios_x86sim.subprocess.run", side_effect=fake_subprocess_run):
            res = drv.execute("text.insert", {"text": "Bob"})

        self.assertEqual(res, {"ok": True})
        self.assertEqual(
            state["calls"],
            [
                ("type", "--into", "@e5", "--after", "none", "Bob"),
                ("type", "--into", "@e9", "--after", "none", "Bob"),
            ],
        )

        # If a different oid takes focus before retry, text.insert must abort rather than type into the wrong field
        state2 = {"attempt": 0, "calls": []}

        def shifted_oid_snapshot(*, native_details=False, timeout=30, retry=True):
            oid = "0xfield1" if state2["attempt"] == 0 else "0xother_field"
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [_plain_element(ref="e5", oid=oid)],
            }

        def fail_once(cmd, **_kw):
            state2["calls"].append(tuple(cmd[3:]))
            state2["attempt"] += 1
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")

        drv._snapshot = shifted_oid_snapshot
        with patch("ios_x86sim.subprocess.run", side_effect=fail_once):
            with self.assertRaises(CommandError) as raised:
                drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(len(state2["calls"]), 1)
        self.assertEqual(raised.exception.details["backend_reason"], "target_changed")

        # Never retry post-delivery outcome-unknown in text.insert
        calls_blocked = []
        drv._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
            "locked": False, "screen": [402, 874], "elements": [_plain_element()],
        }
        with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, **_kw: (
            calls_blocked.append(tuple(cmd[3:])),
            (_ for _ in ()).throw(subprocess.CalledProcessError(
                1, cmd, stderr="Error: input delivery outcome unknown\n"
            )),
        )):
            with self.assertRaises(CommandError) as raised_blocked:
                drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(len(calls_blocked), 1)
        self.assertEqual(raised_blocked.exception.details["backend_reason"], "delivery_outcome_unknown")
        self.assertFalse(raised_blocked.exception.retryable)

        # Since text.insert now passes --after none (#168), foreground_snapshot_unavailable is
        # strictly pre-delivery and recovers on retry.
        snap_retry = {"calls": []}

        def recover_fg_snap(cmd, **_kw):
            snap_retry["calls"].append(tuple(cmd[3:]))
            if len(snap_retry["calls"]) == 1:
                raise subprocess.CalledProcessError(1, cmd, stderr="Error: foreground snapshot unavailable\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("ios_x86sim.subprocess.run", side_effect=recover_fg_snap):
            self.assertEqual(drv.execute("text.insert", {"text": "Bob"}), {"ok": True})
        self.assertEqual(
            snap_retry["calls"],
            [
                ("type", "--into", "@e5", "--after", "none", "Bob"),
                ("type", "--into", "@e5", "--after", "none", "Bob"),
            ],
        )

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_text_insert_keyboard_scroll_recovery_focus_loss_and_modes(self):
        # 1. Keyboard-covered field with oid scrolls clear and retries cleanly.
        drv = _make_driver(target_text=True, text_command="type")
        state = {"covered": True, "ref": "e5", "swipes": 0, "calls": []}

        def snap_scroll(*, native_details=False, timeout=30, retry=True):
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [
                    _plain_element(
                        ref=state["ref"], oid="0xfield_scroll",
                        focused=True, covered=state["covered"],
                        frame=[24, 620 if state["covered"] else 300, 354, 48],
                    ),
                    *_keyboard_elements(),
                ],
            }

        def run_scroll(cmd, **_kw):
            args = tuple(cmd[3:])
            if args[0] == "swipe":
                state["swipes"] += 1
                state["covered"] = False
                state["ref"] = "e12"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            state["calls"].append(args)
            if state["covered"]:
                raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv._snapshot = snap_scroll
        with patch("ios_x86sim.subprocess.run", side_effect=run_scroll):
            self.assertEqual(drv.execute("text.insert", {"text": "Bob"}), {"ok": True})
        self.assertEqual(state["swipes"], 1)
        self.assertEqual(
            state["calls"],
            [
                ("type", "--into", "@e5", "--after", "none", "Bob"),
                ("type", "--into", "@e12", "--after", "none", "Bob"),
            ],
        )

        # 2. If focus is lost after scroll, preserve original 503 (do not mask with 422).
        lost_state = {"attempt": 0}

        def snap_lost(*, native_details=False, timeout=30, retry=True):
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [_plain_element(ref="e5", oid="0xfield_lost", focused=lost_state["attempt"] == 0)],
            }

        def run_lost(cmd, **_kw):
            lost_state["attempt"] += 1
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")

        drv._snapshot = snap_lost
        with patch("ios_x86sim.subprocess.run", side_effect=run_lost):
            with patch("ios_x86sim.TEXT_FOCUS_WAIT_S", 0.0):
                with self.assertRaises(CommandError) as raised_lost:
                    drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(raised_lost.exception.status, 503)
        self.assertEqual(raised_lost.exception.details["backend_reason"], "target_changed")

        # 3. If a secure field takes focus during retry, fail closed with 422 (never 503 retry).
        sec_state = {"attempt": 0}

        def snap_sec(*, native_details=False, timeout=30, retry=True):
            if sec_state["attempt"] == 0:
                elems = [_plain_element(ref="e5", oid="0xplain1", focused=True)]
            else:
                elems = [{
                    "ref": "e6", "app": "me.parlor.ios.debug", "pid": 3857, "oid": "0xsec9",
                    "role": "securefield", "label": "Password", "focused": True, "enabled": True,
                    "frame": [24, 300, 354, 48],
                }]
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874], "elements": elems,
            }

        def run_sec(cmd, **_kw):
            sec_state["attempt"] += 1
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")

        drv._snapshot = snap_sec
        with patch("ios_x86sim.subprocess.run", side_effect=run_sec):
            with patch("ios_x86sim.TEXT_FOCUS_WAIT_S", 0.0):
                with self.assertRaises(CommandError) as raised_sec:
                    drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(raised_sec.exception.status, 422)

        # 4. When oid is absent, never scroll-and-rebind; require matching label/id/role and empty oid.
        no_oid_state = {"attempt": 0, "swipes": 0, "calls": []}

        def snap_no_oid(*, native_details=False, timeout=30, retry=True):
            label = "Player 3" if no_oid_state["attempt"] == 0 else "Different Field"
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [
                    _plain_element(ref="e5", oid="", label=label, focused=True, covered=True),
                    *_keyboard_elements(),
                ],
            }

        def run_no_oid(cmd, **_kw):
            args = tuple(cmd[3:])
            if args[0] == "swipe":
                no_oid_state["swipes"] += 1
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            no_oid_state["calls"].append(args)
            no_oid_state["attempt"] += 1
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")

        drv._snapshot = snap_no_oid
        with patch("ios_x86sim.subprocess.run", side_effect=run_no_oid):
            with self.assertRaises(CommandError) as raised_no_oid:
                drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(no_oid_state["swipes"], 0)
        self.assertEqual(len(no_oid_state["calls"]), 1)
        self.assertEqual(raised_no_oid.exception.status, 503)

        # 5. `software` mode (target_text=False, text_command="type") retries pre-delivery cleanly;
        # `hardware` mode (text_command="text") never retries.
        sw_drv = _make_driver(target_text=False, text_command="type")
        sw_state = {"calls": []}
        sw_drv._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
            "locked": False, "screen": [402, 874], "elements": [_plain_element(ref="e5", oid="0xsw1")],
        }

        def run_sw(cmd, **_kw):
            sw_state["calls"].append(tuple(cmd[3:]))
            if len(sw_state["calls"]) == 1:
                raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with patch("ios_x86sim.subprocess.run", side_effect=run_sw):
            self.assertEqual(sw_drv.execute("text.insert", {"text": "Bob"}), {"ok": True})
        self.assertEqual(
            sw_state["calls"],
            [("type", "--after", "none", "Bob"), ("type", "--after", "none", "Bob")],
        )

        hw_drv = _make_driver(target_text=False, text_command="text")
        hw_calls = []
        hw_drv._snapshot = sw_drv._snapshot
        with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, **_kw: (
            hw_calls.append(tuple(cmd[3:])),
            (_ for _ in ()).throw(subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")),
        )):
            with self.assertRaises(CommandError):
                hw_drv.execute("text.insert", {"text": "Bob"})
        self.assertEqual(hw_calls, [("text", "Bob")])

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_replace_text_retap_transient_snapshot_native_focus_and_attempt_cap(self):
        # 1. Field loses focus during recovery -> re-taps, absorbs transient snapshot 503 in
        # focus_deadline poll and transient _native_focus 503, then succeeds cleanly.
        drv = _make_driver()
        state = {
            "phase": "initial",
            "poll_snaps": 0,
            "nf_calls": 0,
            "value": "",
            "taps": 0,
            "types": 0,
        }

        def snap_retap(*, native_details=False, timeout=30, retry=True):
            if state["phase"] == "polling_focus":
                state["poll_snaps"] += 1
                if state["poll_snaps"] == 1:
                    raise CommandError("backend_failed", "transient snap", 503, retryable=True)
                state["phase"] = "focused_after_tap"
            focused = state["phase"] != "unfocused_on_retry"
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [_plain_element(ref="e5", oid="0xretap", value=state["value"], focused=focused)],
            }

        def nf_retap(_snap, field, *, allow_unfocused=False):
            state["nf_calls"] += 1
            # Fail transiently on the first recovery native_focus check (call #2)
            if state["nf_calls"] == 2:
                raise CommandError("backend_failed", "transient focus probe", 503, retryable=True)
            return {
                "focused": True, "text_input": True, "kind": "textfield", "privacy": "plain",
                "oid": field["oid"], "expected_oid": field["oid"], "input_binding": "b1",
                "value": state["value"],
            }

        def run_retap(cmd, **_kw):
            args = tuple(cmd[3:])
            if args[0] == "tap":
                state["taps"] += 1
                state["phase"] = "polling_focus"
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if args[0] == "type":
                state["types"] += 1
                if state["types"] == 1:
                    state["phase"] = "unfocused_on_retry"
                    raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")
                state["value"] = args[-1]
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv._snapshot = snap_retap
        drv._native_focus = nf_retap
        with patch("ios_x86sim.subprocess.run", side_effect=run_retap):
            res = drv.replace_text({"text": "Alice"})
        self.assertEqual(res, {"ok": True, "verified": True, "method": "native"})
        self.assertEqual(state["taps"], 1)
        self.assertEqual(state["types"], 2)
        self.assertGreaterEqual(state["nf_calls"], 3)

        # 2. Persistent pre-delivery failure exhausts exact 1 + TYPE_PRE_DELIVERY_RETRIES = 3 attempts.
        cap_calls = []
        drv2 = _make_driver()
        drv2._snapshot = lambda *, native_details=False, timeout=30, retry=True: {
            "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
            "locked": False, "screen": [402, 874], "elements": [_plain_element(ref="e5", oid="0xcap")],
        }
        drv2._native_focus = lambda _s, f, *, allow_unfocused=False: {
            "focused": True, "text_input": True, "kind": "textfield", "privacy": "plain",
            "oid": f["oid"], "expected_oid": f["oid"], "input_binding": "b1", "value": "",
        }
        with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, **_kw: (
            cap_calls.append(tuple(cmd[3:])),
            (_ for _ in ()).throw(subprocess.CalledProcessError(
                1, cmd, stderr="Error: missing target focus reply\n"
            )),
        )):
            with self.assertRaises(CommandError) as raised_cap:
                drv2.replace_text({"text": "Alice"})
        self.assertEqual(len(cap_calls), 3)
        self.assertEqual(raised_cap.exception.status, 503)
        self.assertEqual(raised_cap.exception.details["backend_reason"], "missing_target_focus_reply")

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_secure_entry_retries_pre_delivery_only_and_rechecks_secure_focus(self):
        drv = _make_driver()
        state = {"attempt": 0, "privacy": "secure", "calls": []}

        def fake_snapshot(*, native_details=False, timeout=30, retry=True):
            ref = "e3" if state["attempt"] == 0 else "e7"
            return {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [{
                    "ref": ref, "app": "me.parlor.ios.debug", "pid": 3857, "oid": "0xsec1",
                    "role": "securefield", "label": "Password", "focused": True, "enabled": True,
                    "frame": [24, 240, 354, 48],
                }],
            }

        def fake_native_focus(_snap, field, *, allow_unfocused=False):
            return {
                "focused": True, "text_input": True,
                "kind": "securefield" if state["privacy"] == "secure" else "textfield",
                "privacy": state["privacy"],
                "oid": field["oid"], "expected_oid": field["oid"], "input_binding": "s1",
            }

        def fake_subprocess_run(cmd, **_kw):
            args = tuple(cmd[3:])
            state["calls"].append(args)
            if state["attempt"] == 0:
                state["attempt"] += 1
                raise subprocess.CalledProcessError(
                    1, cmd, stderr="Error: could not confirm focus on target reason=incomplete_tree\n"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        drv._snapshot = fake_snapshot
        drv._native_focus = fake_native_focus

        with patch("ios_x86sim.subprocess.run", side_effect=fake_subprocess_run):
            res = drv.secure_entry("TopSecret165!", clear=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["secure"])
        self.assertEqual(len(state["calls"]), 2)
        self.assertEqual(state["calls"][0][2], "@e3")
        self.assertEqual(state["calls"][1][2], "@e7")

        # Secure-to-plain privacy downgrade on retry must fail closed with 422 and zero second type.
        down_state = {"attempt": 0, "calls": []}

        def downgrade_nf(_snap, field, *, allow_unfocused=False):
            if down_state["attempt"] == 0:
                return {"focused": True, "text_input": True, "kind": "securefield", "privacy": "secure",
                        "oid": field["oid"], "expected_oid": field["oid"], "input_binding": "s1"}
            return {"focused": True, "text_input": True, "kind": "textfield", "privacy": "plain",
                    "oid": field["oid"], "expected_oid": field["oid"], "input_binding": "s1"}

        def downgrade_run(cmd, **_kw):
            down_state["calls"].append(tuple(cmd[3:]))
            down_state["attempt"] += 1
            raise subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")

        drv._native_focus = downgrade_nf
        with patch("ios_x86sim.subprocess.run", side_effect=downgrade_run):
            with self.assertRaises(CommandError) as raised_down:
                drv.secure_entry("TopSecret165!", clear=True)
        self.assertEqual(raised_down.exception.status, 422)
        self.assertEqual(len(down_state["calls"]), 1)

        # Locked, backgrounded, or alert-blocked retry snapshot must abort without retrying even
        # when native_secure_focus=True.
        drv.native_secure_focus = True
        for case_name, mutator in (
            ("locked", lambda s: s.update({"locked": True})),
            ("backgrounded", lambda s: s.update({"front": ["com.apple.springboard"]})),
            ("alert_blocked", lambda s: s["elements"].append({
                "ref": "e99", "app": "com.apple.springboard", "pid": 1, "oid": "alert1",
                "role": "alert", "layer": "alert", "label": "Allow", "enabled": True,
                "frame": [40, 200, 320, 200],
            }) or s["elements"][0].update({"covered": True})),
        ):
            with self.subTest(case=case_name):
                sec_case = {"attempt": 0, "calls": []}

                def snap_case(*, native_details=False, timeout=30, retry=True, _m=mutator, _sc=sec_case):
                    snap = {
                        "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                        "locked": False, "screen": [402, 874],
                        "elements": [{
                            "ref": "e3", "app": "me.parlor.ios.debug", "pid": 3857, "oid": "0xsec1",
                            "role": "textfield", "label": "Password", "focused": True, "enabled": True,
                            "frame": [24, 240, 354, 48],
                        }],
                    }
                    if _sc["attempt"] > 0:
                        _m(snap)
                    return snap

                drv._snapshot = snap_case
                drv._native_focus = lambda _s, f, *, allow_unfocused=False: {
                    "focused": True, "text_input": True, "kind": "securefield", "privacy": "secure",
                    "oid": f["oid"], "expected_oid": f["oid"], "input_binding": "s1",
                }
                with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, _sc=sec_case, **_kw: (
                    _sc["calls"].append(tuple(cmd[3:])),
                    _sc.__setitem__("attempt", _sc["attempt"] + 1),
                    (_ for _ in ()).throw(subprocess.CalledProcessError(1, cmd, stderr="Error: target changed\n")),
                )):
                    with self.assertRaises(CommandError) as raised_case:
                        drv.secure_entry("TopSecret165!", clear=True)
                self.assertEqual(len(sec_case["calls"]), 1)
                self.assertEqual(raised_case.exception.status, 503)

        # Never retry protected_delivery_unconfirmed
        drv.native_secure_focus = False
        drv._snapshot = fake_snapshot
        drv._native_focus = fake_native_focus
        calls2 = []
        with patch("ios_x86sim.subprocess.run", side_effect=lambda cmd, **_kw: (
            calls2.append(cmd),
            (_ for _ in ()).throw(subprocess.CalledProcessError(
                1, cmd, stderr="Error: protected input delivery unconfirmed\n"
            )),
        )):
            with self.assertRaises(CommandError) as raised:
                drv.secure_entry("TopSecret165!", clear=True)
        self.assertEqual(len(calls2), 1)
        self.assertEqual(raised.exception.details["backend_reason"], "protected_delivery_unconfirmed")
        self.assertFalse(raised.exception.retryable)

    @patch("ios_x86sim.sleep", lambda _s: None)
    def test_scroll_field_clear_of_keyboard_clears_quicktype_and_rejects_malformed_geometry(self):
        drv = _make_driver(viewport=(402, 874), capture_size=(402, 874))
        swipes = []

        def fake_run(cmd, **_kw):
            swipes.append(tuple(cmd[3:]))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        snap = {
            "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
            "locked": False, "screen": [402, 874],
            "elements": [_plain_element(frame=[24, 620, 354, 48], covered=True), *_keyboard_elements()],
        }
        with patch("ios_x86sim.subprocess.run", side_effect=fake_run):
            ok = drv._scroll_field_clear_of_keyboard(snap, snap["elements"][0])
        self.assertTrue(ok)
        self.assertEqual(len(swipes), 1)
        # swipe cx start_y cx end_y duration; kb_top=560 -> start_y must be <= 560 - 72 = 488
        start_y = int(swipes[0][2])
        end_y = int(swipes[0][4])
        self.assertLessEqual(start_y, 560 - 72)
        self.assertGreaterEqual(start_y - end_y, 32)

        # Malformed frames & tight keyboard geometry return False cleanly with zero swipes.
        swipes.clear()
        bad_cases = (
            [24, float("nan"), 354, 48],
            [24, float("inf"), 354, 48],
            [True, 620, 354, 48],
            [24, "620", 354, 48],
            [24, 620, 0, 48],
            [24, 620, 354, -10],
        )
        with patch("ios_x86sim.subprocess.run", side_effect=fake_run):
            for bad_frame in bad_cases:
                with self.subTest(bad_frame=bad_frame):
                    self.assertFalse(drv._scroll_field_clear_of_keyboard(snap, {"frame": bad_frame}))
            # Keyboard too high (kb_top < 160) -> no safe strip above QuickType bar
            high_kb_snap = {
                "schema": 1, "phone": "ci-phone", "front": ["me.parlor.ios.debug"],
                "locked": False, "screen": [402, 874],
                "elements": [
                    _plain_element(frame=[24, 200, 354, 48], covered=True),
                    {"ref": "e90", "app": "com.apple.InputUI", "pid": 99, "oid": "kb1",
                     "role": "key", "label": "q", "layer": "keyboard", "window": "UIRemoteKeyboardWindow",
                     "enabled": True, "frame": [0, 140, 402, 314]},
                ],
            }
            self.assertFalse(drv._scroll_field_clear_of_keyboard(high_kb_snap, high_kb_snap["elements"][0]))
        self.assertEqual(swipes, [])


if __name__ == "__main__":
    unittest.main()
