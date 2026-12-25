"""Session-local orchestration for agent commands, ledger, scrolling, and assertions."""

import base64
from collections import OrderedDict, deque
import copy
from datetime import datetime, timezone
import hashlib
import io
import json
import logging
import math
from pathlib import Path
import secrets
import subprocess
import threading
import time

from contract import BATCH_REQUEST, COMMANDS, OPERATION_REQUEST, CommandError, validate, validate_operation
from device_isolation import DeviceLockStore, IsolationError, canonical_device_key
from interaction_trace import InteractionTrace
from recording import Recording
from semantics import (
    build_index,
    classify_node_state,
    evaluate_node_expectation,
    is_actionable,
    match_node,
    normalize_desktop_role,
    parse_numeric_value,
    unified_label,
)
from settling import settle_ui
from snapshot_engine import SnapshotHistory, build_compact_snapshot, diff_snapshots, parse_ref


LOG = logging.getLogger(__name__)
RESPONSE_LIMIT = 2 * 1024 * 1024
CACHE_SIZE = 64
LEDGER_SIZE = 512
REQUEST_ID_LIMIT = 65536
TREE_LIMIT = 2500

_POST_ACTION_KEYS = frozenset({"settle", "settle_quiet_ms", "settle_timeout_ms", "return_diff", "return_snapshot"})
_READ_ONLY_COMMANDS = frozenset({
    "tree.snapshot", "tree.diff", "ui.settle", "ui.windows", "ui.active_window", "ui.active_application",
    "windows.list", "element.find", "element.assert", "element.wait", "alert.present",
    "screenshot.capture", "visual.sample", "visual.wait", "clipboard.get", "keyboard.visible",
    "device.info", "device.list", "device.readiness", "device.reservations",
    "device.reserve", "device.heartbeat", "device.release", "device.transfer",
    "takeover.start", "takeover.release", "takeover.status",
    "app.status", "app.metrics", "app.wait_ready", "app.environment.capabilities",
    "performance.observations", "network.profile.get", "diagnostics.sources", "diagnostics.events",
    "files.list", "files.read",
})

_BATCH_TREE_SAFE_COMMANDS = _READ_ONLY_COMMANDS - frozenset({"element.wait", "ui.settle", "tree.diff", "visual.wait"})
_BATCH_TREE_REUSE_CONSUMERS = frozenset({"element.find", "element.assert"})

_ACCEPT_LABELS = ("Allow", "While using the app", "Only this time", "Allow While Using App",
                  "Allow Once", "OK", "Ok", "Confirm", "Continue", "Done", "Accept", "Yes")
_DENY_LABELS = ("Don't allow", "Don’t allow", "Don't Allow", "Don’t Allow", "Deny", "Cancel",
                "Not Now", "Dismiss", "Close", "No")
# Android AlertDialog (platform, AppCompat and Material) lays its buttons out with these framework ids (#95).
_ANDROID_DIALOG_BUTTONS = {"android:id/button1": "positive", "android:id/button2": "negative",
                           "android:id/button3": "neutral"}
_ANDROID_DIALOG_MARKERS = ("/alertTitle", "/parentPanel", "/buttonPanel", "android:id/message")


def _list_or_empty(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _utc_now():
    return datetime.now(timezone.utc).isoformat()


def _harness_revision():
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=2, check=True,
        ).stdout.strip()
        return out if len(out) == 40 else None
    except (OSError, subprocess.SubprocessError):
        return None


HARNESS_REVISION = _harness_revision()


def error_result(error):
    payload = {"code": error.code, "message": str(error)}
    if getattr(error, "details", None):
        payload["details"] = error.details
    if getattr(error, "retryable", None) is not None:
        payload["retryable"] = bool(error.retryable)
    if getattr(error, "retry_after_ms", None) is not None:
        payload["retry_after_ms"] = int(error.retry_after_ms)
    return payload


def _is_spin_box(node):
    roles = (str(node.get("role") or "") + " " + str(node.get("native_role") or "")).lower()
    return "spin" in roles and not _is_stepper(node)


def _is_stepper(node):
    """A pair of arrow buttons with no text field: macOS NSStepper (AXIncrementor), a stepper control."""
    roles = (str(node.get("role") or "") + " " + str(node.get("native_role") or "")).lower()
    return "incrementor" in roles or "stepper" in roles


def _is_editable_node(node):
    return bool((node.get("properties") or {}).get("editable")) or node.get("role") == "textbox"


class Automation:
    # Pause before re-observing a selector that matched nothing, so a screen transition can land (#93).
    SELECTOR_MISS_RECHECK_S = 0.2

    def __init__(self, session, driver, exchange=None, network=None, diagnostics=None,
                 *, isolation_store=None, isolation_lease=None):
        self.session = session
        self.driver = driver
        self.exchange = exchange
        self.network = network
        self.diagnostics = diagnostics
        self.recording = Recording(session)
        self.trace = InteractionTrace(session)
        self.timings = deque(maxlen=256)
        self.snapshot_timings = deque(maxlen=256)
        self._state_lock = threading.RLock()
        self.replies = OrderedDict()
        self.ledger = OrderedDict()
        self.step_ledger = OrderedDict()
        self.request_hashes = {}
        self.baselines = OrderedDict()
        self.snapshot = None
        self._index_cache = None
        self._last_verified_desktop_tree = None
        self.history = SnapshotHistory(max_entries=8)
        self.isolation_store = isolation_store
        self.isolation_lease = isolation_lease
        self.local_takeover = {"active": False, "hold_id": None, "reason": ""}
        self.latest_screenshot = None
        self.latest_screenshot_meta = None
        self.last_action_id = None
        self.active_action_id = None
        self.active_command = None
        self.active_started = None
        self._last_ui_transition_at = 0.0
        self._ui_state_epoch = 0
        self._last_screenshot_epoch = -1
        self._last_tree_fingerprints = OrderedDict()

    def _mark_ui_transition(self, timestamp=None):
        self._last_ui_transition_at = time.monotonic() if timestamp is None else timestamp
        self._ui_state_epoch += 1

    def _driver_flush_budgets(self):
        def _ms(attr):
            val = getattr(self.driver, attr, 0)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                return max(0.0, float(val))
            return 0.0

        flush_lag_ms = _ms("framebuffer_flush_lag_ms")
        stale_flush_ms = max(flush_lag_ms, _ms("stale_frame_flush_ms"))
        return flush_lag_ms, stale_flush_ms

    @staticmethod
    def _tree_fingerprint(nodes, foreground_app=""):
        digest = hashlib.blake2b(digest_size=16)
        digest.update(f"{foreground_app or ''}\0{len(nodes)}\0".encode("utf-8", "replace"))
        for node in nodes:
            if not isinstance(node, dict):
                continue
            props = node.get("properties") or {}
            is_password = bool(node.get("password") or props.get("password"))
            val = "" if is_password else (
                node.get("value") if node.get("value") is not None else (node.get("text") or "")
            )
            part = (
                f"{node.get('role') or ''}\x1f{node.get('label') or node.get('name') or ''}\x1f"
                f"{node.get('accessibility_id') or node.get('resource_id') or ''}\x1f"
                f"{int(bool(node.get('visible', True)))}{int(bool(node.get('enabled', True)))}"
                f"{int(bool(node.get('selected') or props.get('selected')))}"
                f"{int(bool(props.get('checked')))}{int(is_password)}\x1f{str(val)[:64]}\x1e"
            )
            digest.update(part.encode("utf-8", "replace"))
        return digest.digest()

    def _record_tree_fingerprint(self, query_key, nodes, foreground_app=""):
        _, stale_flush_ms = self._driver_flush_budgets()
        if stale_flush_ms <= 0:
            return
        fp = self._tree_fingerprint(nodes, foreground_app)
        prev = self._last_tree_fingerprints.get(query_key)
        self._last_tree_fingerprints[query_key] = fp
        self._last_tree_fingerprints.move_to_end(query_key)
        while len(self._last_tree_fingerprints) > 8:
            self._last_tree_fingerprints.popitem(last=False)
        if prev is not None and prev != fp:
            self._mark_ui_transition()

    def _get_isolation_store(self):
        if self.isolation_store is None:
            self.isolation_store = DeviceLockStore()
        return self.isolation_store

    def _default_device_key(self):
        if self.isolation_lease and self.isolation_lease.get("device_key"):
            return self.isolation_lease["device_key"]
        dev_id = None
        if self.driver is not None:
            if hasattr(self.driver, "mobile") and getattr(self.driver.mobile, "device", None):
                dev_id = self.driver.mobile.device
            elif getattr(self.driver, "device", None):
                dev_id = self.driver.device
            elif getattr(self.driver, "legacy", None) and getattr(self.driver.legacy, "adb", None):
                dev_id = self.driver.legacy.adb[-1]
        return canonical_device_key(self.session.target, dev_id or self.session.id)

    def capabilities(self):
        provided = set(self.driver.capabilities()) if self.driver else set()
        provided.update((
            "visual.sample", "visual.wait", "screenshot.capture",
            "recording.start", "recording.stop", "trace.start", "trace.stop",
            "performance.observations",
            "device.reserve", "device.heartbeat", "device.release", "device.transfer", "device.reservations",
            "takeover.start", "takeover.release", "takeover.status",
        ))
        if self.exchange:
            provided.update(("files.list", "files.stage", "files.read"))
        if self.network:
            provided.update(("network.profile.get", "network.profile.set", "network.profile.reset"))
        if self.diagnostics:
            provided.update(("diagnostics.sources", "diagnostics.events"))
        if "tree.snapshot" in provided:
            provided.update((
                "tree.diff", "ui.settle",
                "element.find", "element.assert", "element.wait",
                "alert.present", "alert.accept", "alert.deny", "alert.dismiss",
            ))
            if "pointer.click" in provided:
                provided.update(("element.click", "element.toggle", "element.focus", "element.perform_action"))
            if "pointer.drag" in provided:
                provided.update(("element.adjust", "element.drag"))
            if "pointer.drag" in provided or "pointer.scroll" in provided:
                provided.update((
                    "element.scroll", "element.scroll_into_view",
                    "element.scroll_to_start", "element.scroll_to_end",
                ))
            if "text.insert" in provided and "pointer.click" in provided:
                provided.add("element.set_value")
        return {name: COMMANDS[name] for name in sorted(provided) if name in COMMANDS}

    def check_live(self):
        if time.monotonic() >= self.session.deadline:
            raise CommandError("session_ended", "The session has ended.", 410,
                               details={"seconds_remaining": 0}, retryable=False)

    def _record_ledger(self, request_id, entry):
        if not request_id:
            return
        with self._state_lock:
            self.ledger[request_id] = entry
            self.ledger.move_to_end(request_id)
            while len(self.ledger) > LEDGER_SIZE:
                self.ledger.popitem(last=False)
            self._prune_old_ledger_payloads_locked()

    def _prune_old_ledger_payloads_locked(self):
        """Retain full result bodies for the newest CACHE_SIZE ledger entries and compact older ones."""
        overflow = len(self.ledger) - CACHE_SIZE
        if overflow <= 0:
            return
        for idx, entry in enumerate(self.ledger.values()):
            if idx >= overflow:
                break
            if entry.get("state") == "running":
                continue
            if "result" in entry:
                entry.pop("result", None)
                entry["result_pruned"] = True
            steps = entry.get("steps")
            if isinstance(steps, list):
                for step in steps:
                    if isinstance(step, dict) and "result" in step:
                        step.pop("result", None)
                        step["result_pruned"] = True

    def busy_details(self):
        """What holds the session lock, for `session_busy` replies and health (#50)."""
        with self._state_lock:
            details = {}
            if self.active_action_id is not None:
                details["active_action_id"] = self.active_action_id
            if self.active_command is not None:
                details["active_command"] = self.active_command
            started = self.active_started
            if started is not None:
                details["running_ms"] = round((time.monotonic() - started) * 1000)
            return details

    def action_status(self, request_id):
        with self._state_lock:
            entry = self.ledger.get(request_id)
            if entry is None:
                entry = self.step_ledger.get(request_id)
            if entry is None:
                return None
            out = {k: v for k, v in entry.items() if k != "_fingerprint"}
            if isinstance(out.get("steps"), list):
                out["steps"] = [dict(s) if isinstance(s, dict) else s for s in out["steps"]]
            return out

    def _fingerprint(self, batch, payload):
        return hashlib.sha256(json.dumps(
            [batch, payload], sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        ).encode()).digest()

    def execute(self, request, batch=False):
        validate(request, BATCH_REQUEST if batch else OPERATION_REQUEST, "request")
        request_id = request.get("request_id")
        fingerprint = None
        if request_id is not None:
            fingerprint = self._fingerprint(batch, request)
            if request_id in self.request_hashes:
                if fingerprint != self.request_hashes[request_id]:
                    raise CommandError("request_conflict", "This request ID was already used for different input.", 409,
                                       details={"request_id": request_id})
                if request_id not in self.replies:
                    raise CommandError("replay_unavailable",
                                       "The original response is unavailable. Inspect the live UI.", 409,
                                       details={"request_id": request_id})
                self.replies.move_to_end(request_id)
                return self.replies[request_id]
            if len(self.request_hashes) >= REQUEST_ID_LIMIT:
                raise CommandError("request_id_limit", "The session's request ID budget is exhausted.", 503)

        capabilities = self.capabilities()
        operations = request["steps"] if batch else [request]
        commands = [validate_operation(item, capabilities) for item in operations]
        step_ids = []
        if batch:
            seen_step_ids = set()
            for idx, item in enumerate(operations):
                sid = item.get("step_id")
                if sid is not None:
                    if sid in seen_step_ids:
                        raise CommandError("invalid_arguments", f"Duplicate step_id '{sid}' in batch.",
                                           details={"field": f"request.steps[{idx}].step_id", "reason": "duplicate"})
                    seen_step_ids.add(sid)
                    step_fp = self._fingerprint(False, {"command": item["command"], "params": item.get("params", {})})
                    if sid in self.step_ledger and self.step_ledger[sid].get("_fingerprint") != step_fp:
                        raise CommandError("request_conflict", f"Step ID '{sid}' was used for a different operation.", 409,
                                           details={"step_id": sid})
                step_ids.append(sid or (f"{request_id}:step-{idx + 1}" if request_id else f"step-{idx + 1}"))

        if request_id is not None:
            # Reserve before dispatch. A driver can change the UI before raising an unexpected error.
            self.request_hashes[request_id] = fingerprint

        policy = request.get("policy", "stop_on_error") if batch else "stop_on_error"
        batch_timeout_s = (request.get("timeout_ms", 30000) / 1000.0) if batch else 30.0
        started_utc = _utc_now()
        exec_started = time.monotonic()

        ledger_entry = {
            "request_id": request_id,
            "batch": batch,
            "command": None if batch else commands[0][0],
            "state": "running",
            "ok": None,
            "http_status": None,
            "started_at": started_utc,
            "finished_at": None,
            "duration_ms": None,
        }
        if batch:
            ledger_entry["policy"] = policy
            ledger_entry["total_steps"] = len(commands)
            ledger_entry["completed"] = 0
            ledger_entry["steps"] = [
                {"step_id": step_ids[i], "index": i, "command": commands[i][0], "state": "pending", "ok": None}
                for i in range(len(commands))
            ]
        with self._state_lock:
            self._record_ledger(request_id, ledger_entry)
            self.active_action_id = request_id
            self.active_command = "batch" if batch else commands[0][0]
            self.active_started = time.monotonic()

        output = []
        batch_deadline = time.monotonic() + batch_timeout_s
        first_error_status = None
        if batch:
            self._batch_tree_cache = {}
            self._batch_current_command = None
        try:
            for idx, (name, params) in enumerate(commands):
                if batch:
                    self._batch_current_command = name
                    if name not in _BATCH_TREE_SAFE_COMMANDS:
                        self._batch_tree_cache.clear()
                sid = step_ids[idx] if batch else request_id
                explicit_sid = operations[idx].get("step_id") if batch else None
                # Idempotent step replay for resumed batches!
                if batch and explicit_sid and explicit_sid in self.step_ledger:
                    prior = self.step_ledger[explicit_sid]
                    if prior.get("state") == "succeeded":
                        step_out = {"step_id": sid, "command": name, "ok": True,
                                    "replayed": True, "result": prior.get("result", {})}
                        output.append(step_out)
                        with self._state_lock:
                            ledger_entry["steps"][idx].update(state="succeeded", ok=True, replayed=True,
                                                              duration_ms=0.0)
                            ledger_entry["completed"] = sum(1 for s in output if s["ok"])
                        continue

                started = time.monotonic()
                count = len(output)
                if batch:
                    with self._state_lock:
                        ledger_entry["steps"][idx]["state"] = "running"
                try:
                    self.check_live()
                    guard = getattr(self.session, "guard_accessibility_alert", None)
                    if guard is not None:
                        guard("command")  # #126: an alert over the app would take this step's input.
                    if batch and time.monotonic() >= batch_deadline:
                        raise CommandError("batch_timeout", "The batch time budget has elapsed.", 408,
                                           details={"completed": sum(1 for s in output if s["ok"]),
                                                    "total": len(commands)}, retryable=True)
                    result = self.dispatch_top_level(name, params, request_id=sid)
                    if name == "app.metrics":
                        result["sample_monotonic_ms"] = round(time.monotonic() * 1000, 3)
                    duration_ms = round((time.monotonic() - started) * 1000, 3)
                    self.trace.command(name, params, result, request_id=sid, duration_ms=duration_ms,
                                       snapshot_id=(result.get("snapshot_id") if isinstance(result, dict) else None))
                    step_out = {"command": name, "ok": True, "result": result}
                    if batch:
                        step_out["step_id"] = sid
                        with self._state_lock:
                            ledger_entry["steps"][idx].update(state="succeeded", ok=True, duration_ms=duration_ms,
                                                              result=result)
                            ledger_entry["completed"] = sum(1 for s in output if s["ok"]) + 1
                            if explicit_sid:
                                step_fp = self._fingerprint(False, {"command": name, "params": params})
                                self.step_ledger[explicit_sid] = {
                                    "step_id": explicit_sid, "request_id": explicit_sid, "command": name,
                                    "state": "succeeded", "ok": True, "result": result,
                                    "duration_ms": duration_ms, "_fingerprint": step_fp,
                                }
                                while len(self.step_ledger) > LEDGER_SIZE:
                                    self.step_ledger.popitem(last=False)
                    output.append(step_out)
                except CommandError as error:
                    status = error.status
                    if first_error_status is None:
                        first_error_status = status
                    err_obj = error_result(error)
                    duration_ms = round((time.monotonic() - started) * 1000, 3)
                    self.trace.command(name, params, error=error.code, request_id=sid, duration_ms=duration_ms)
                    step_out = {"command": name, "ok": False, "error": err_obj}
                    if batch:
                        step_out["step_id"] = sid
                        with self._state_lock:
                            ledger_entry["steps"][idx].update(state="failed", ok=False, duration_ms=duration_ms,
                                                              error=err_obj)
                    output.append(step_out)
                    if policy == "stop_on_error":
                        if batch:
                            with self._state_lock:
                                for rest in range(idx + 1, len(commands)):
                                    ledger_entry["steps"][rest]["state"] = "skipped"
                        break
                except LookupError as error:
                    if isinstance(error, (KeyError, IndexError)):
                        status = 500
                        code = "internal_error"
                        err_obj = {
                            "code": code,
                            "message": "An unexpected internal lookup error occurred while handling the command.",
                        }
                        LOG.exception("Internal %s during command %s", type(error).__name__, name)
                    else:
                        status = 404
                        code = "target_not_found"
                        err_obj = {
                            "code": code,
                            "message": "The requested driver target is no longer available.",
                        }
                    if first_error_status is None:
                        first_error_status = status
                    duration_ms = round((time.monotonic() - started) * 1000, 3)
                    self.trace.command(name, params, error=code, request_id=sid, duration_ms=duration_ms)
                    step_out = {"command": name, "ok": False, "error": err_obj}
                    if batch:
                        step_out["step_id"] = sid
                        with self._state_lock:
                            ledger_entry["steps"][idx].update(state="failed", ok=False, duration_ms=duration_ms,
                                                              error=err_obj)
                    output.append(step_out)
                    if policy == "stop_on_error":
                        if batch:
                            with self._state_lock:
                                for rest in range(idx + 1, len(commands)):
                                    ledger_entry["steps"][rest]["state"] = "skipped"
                        break
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
                    # Distinguish JSON decode failures (subclass of ValueError!) from bad arguments.
                    if isinstance(error, json.JSONDecodeError):
                        code, message, status = "driver_not_ready", "The driver returned an incomplete response.", 503
                        err_obj = {"code": code, "message": message, "retryable": True, "retry_after_ms": 300}
                    elif isinstance(error, ValueError):
                        code, message, status = "invalid_arguments", "The driver rejected these arguments.", 400
                        err_obj = {"code": code, "message": message}
                    elif isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                        code, message, status = "driver_timeout", "The platform command timed out.", 504
                        details = {"command": name, "failed_stage": type(error).__name__}
                        if isinstance(error, subprocess.TimeoutExpired) and getattr(error, "timeout", None) is not None:
                            details["timeout_s"] = error.timeout
                        err_obj = {"code": code, "message": message, "retryable": True, "details": details}
                    else:
                        code, message, status = "driver_error", "The platform command failed.", 502
                        err_obj = {"code": code, "message": message}
                    if first_error_status is None:
                        first_error_status = status
                    LOG.warning("Command %s failed (%s)", name, type(error).__name__)
                    duration_ms = round((time.monotonic() - started) * 1000, 3)
                    self.trace.command(name, params, error=code, request_id=sid, duration_ms=duration_ms)
                    step_out = {"command": name, "ok": False, "error": err_obj}
                    if batch:
                        step_out["step_id"] = sid
                        with self._state_lock:
                            ledger_entry["steps"][idx].update(state="failed", ok=False, duration_ms=duration_ms,
                                                              error=err_obj)
                    output.append(step_out)
                    if policy == "stop_on_error":
                        if batch:
                            with self._state_lock:
                                for rest in range(idx + 1, len(commands)):
                                    ledger_entry["steps"][rest]["state"] = "skipped"
                        break
                finally:
                    if batch and name not in _BATCH_TREE_SAFE_COMMANDS and getattr(self, "_batch_tree_cache", None) is not None:
                        self._batch_tree_cache.clear()
                    if name != "performance.observations" and len(output) > count:
                        self.timings.append({"command": name,
                                             "milliseconds": round((time.monotonic() - started) * 1000, 3),
                                             "ok": output[-1]["ok"]})
            status = 200 if first_error_status is None else first_error_status
        except BaseException:
            with self._state_lock:
                ledger_entry.update(
                    state="outcome_unknown", ok=False, finished_at=_utc_now(),
                    duration_ms=round((time.monotonic() - exec_started) * 1000, 3),
                )
            with self._state_lock:
                self.active_action_id = None
                self.active_command = None
                self.active_started = None
            raise
        finally:
            if batch:
                self._batch_tree_cache = None
                self._batch_current_command = None

        reply = (
            {"request_id": request_id, "ok": status == 200, "policy": policy,
             "steps": output, "completed": sum(1 for step in output if step["ok"]),
             "total": len(commands)}
            if batch else {"request_id": request_id, **output[0]}
        )
        encoded_reply = json.dumps(reply, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        if len(encoded_reply) > RESPONSE_LIMIT:
            status = 413
            reply = {"ok": False, "request_id": request_id, "error": {
                "code": "result_too_large", "message": "The driver returned more observation data than the session allows.",
            }}
            encoded_reply = json.dumps(reply, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self._last_encoded_reply = (reply, encoded_reply)

        total_ms = round((time.monotonic() - exec_started) * 1000, 3)
        with self._state_lock:
            ledger_entry.update(
                state="succeeded" if status == 200 else "failed",
                ok=(status == 200),
                http_status=status,
                finished_at=_utc_now(),
                duration_ms=total_ms,
            )
            if not batch:
                if output[0]["ok"]:
                    ledger_entry["result"] = output[0]["result"]
                else:
                    ledger_entry["error"] = output[0]["error"]
            self._prune_old_ledger_payloads_locked()
            self.active_action_id = None
            self.active_command = None
            self.active_started = None
            if request_id is not None:
                self.last_action_id = request_id
                self.replies[request_id] = (status, reply)
                if len(self.replies) > CACHE_SIZE:
                    self.replies.popitem(last=False)
        return status, reply

    def dispatch_top_level(self, name, params, *, request_id=None):
        """Top-level command entry enforcing device isolation, Human Takeover, and post-action settle/diff."""
        is_mutating = name not in _READ_ONLY_COMMANDS
        post_opts = {k: params[k] for k in _POST_ACTION_KEYS if k in params}
        clean_params = {k: v for k, v in params.items() if k not in _POST_ACTION_KEYS} if post_opts else params

        baseline_entry = None
        if post_opts.get("return_diff") and self.history.latest() is not None:
            baseline_entry = self.history.latest()

        def _format_post_error(phase, err):
            if isinstance(err, CommandError):
                return error_result(err)
            LOG.warning("Post-action %s failed after applied %s (%s)", phase, name, type(err).__name__)
            return {
                "code": "post_action_observation_failed",
                "phase": phase,
                "message": f"The {name} action was applied, but post-action {phase} failed ({type(err).__name__}).",
            }

        def _run_inner():
            res = self.dispatch(name, clean_params)
            did_mutate = is_mutating and not (
                name == "element.toggle" and isinstance(res, dict) and res.get("toggled") is False
            )
            action_finished_at = time.monotonic() if did_mutate else None
            if did_mutate:
                self._mark_ui_transition(action_finished_at)
            if not post_opts or not isinstance(res, dict):
                return res
            out = dict(res)
            post_errors = {}
            settle_mode = post_opts.get("settle")
            settled_snap = None
            if settle_mode and settle_mode != "off" and "tree.snapshot" in self.capabilities():
                try:
                    st = self._settle_ui(
                        mode=settle_mode,
                        quiet_ms=post_opts.get("settle_quiet_ms"),
                        timeout_ms=post_opts.get("settle_timeout_ms"),
                        after_action_at=action_finished_at,
                    )
                    settled_snap = st.pop("snapshot", None)
                    out["settle"] = st
                except Exception as err:
                    if not is_mutating:
                        raise
                    err_info = _format_post_error("settle", err)
                    post_errors["settle"] = err_info
                    out["settle_error"] = err_info
            if post_opts.get("return_diff") and "tree.snapshot" in self.capabilities():
                try:
                    out["diff"] = self._compute_diff(
                        from_entry=baseline_entry,
                        raw_snapshot=settled_snap,
                    )
                except Exception as err:
                    if not is_mutating:
                        raise
                    err_info = _format_post_error("diff", err)
                    post_errors["diff"] = err_info
                    out["diff_error"] = err_info
            ret_snap = post_opts.get("return_snapshot")
            if ret_snap and ret_snap != "none" and "tree.snapshot" in self.capabilities():
                try:
                    if settled_snap is None:
                        settled_snap = self.capture_tree(format=ret_snap)
                        out["snapshot"] = settled_snap
                    elif ret_snap == "full":
                        out["snapshot"] = self._record_full_snapshot_history(settled_snap)
                    else:
                        compact = self._format_snapshot_output(settled_snap, fmt=ret_snap)
                        out["snapshot"] = compact
                except Exception as err:
                    if not is_mutating:
                        raise
                    err_info = _format_post_error("snapshot", err)
                    post_errors["snapshot"] = err_info
                    out["snapshot_error"] = err_info
            if post_errors:
                out["mutation_applied"] = True
                out["post_action_errors"] = post_errors
            return out

        if is_mutating:
            with self._state_lock:
                takeover_snapshot = dict(self.local_takeover)
            if takeover_snapshot.get("active") and not self.isolation_lease:
                raise CommandError(
                    "human_takeover_active",
                    "Mutations are paused while Human Takeover is active.",
                    423,
                    details={"hold_id": takeover_snapshot.get("hold_id"),
                             "reason": takeover_snapshot.get("reason"), "dispatched": "no"},
                )
            isolated_key = getattr(self.session, "isolated_device_key", None)
            if isinstance(isolated_key, str) and isolated_key:
                lease = self.isolation_lease
                if not isinstance(lease, dict) or lease.get("device_key") != isolated_key:
                    raise CommandError(
                        "fence_token_stale",
                        "Refused mutation: session no longer holds the active device lease.",
                        409,
                        details={"device_key": isolated_key, "dispatched": "no"},
                    )
            if self.isolation_lease is not None:
                store = self._get_isolation_store()
                try:
                    with store.guard_mutation(
                        self.isolation_lease["device_key"],
                        lease_id=self.isolation_lease["lease_id"],
                        fence_token=self.isolation_lease["fence_token"],
                        op_id=request_id or "",
                    ):
                        return _run_inner()
                except IsolationError as err:
                    raise CommandError(err.code, str(err), err.status, details=err.details) from None
        return _run_inner()

    def _native_status_fn(self):
        if self.driver is None:
            return None
        if hasattr(self.driver, "native_settle_status"):
            return self.driver.native_settle_status
        if hasattr(self.driver, "mobile") and hasattr(self.driver.mobile, "native_settle_status"):
            return self.driver.mobile.native_settle_status
        return None

    def _settle_ui(self, *, mode="normal", quiet_ms=None, timeout_ms=None, target_selector=None,
                   after_action_at=None):
        def _capture():
            return self.observe_live_tree(force_refresh=True, _settle_poll=True)

        res = settle_ui(
            _capture,
            mode=mode,
            quiet_ms=quiet_ms,
            timeout_ms=timeout_ms,
            target_selector=target_selector,
            viewport=self.session.size if self.session.size != (0, 0) else None,
            native_status_fn=self._native_status_fn(),
            check_live_fn=self.check_live,
            baseline_snapshot=self.snapshot,
            after_action_at=after_action_at,
        )
        return res

    def _compute_diff(self, *, from_generation=None, from_snapshot_id=None, from_entry=None,
                      raw_snapshot=None, fmt="compact", bounds_tolerance=2, full_recovery_ratio=0.65,
                      force_refresh=False, window_id=None, scope=None, include_hidden=True):
        prev_entry = from_entry or self.history.get(generation=from_generation, snapshot_id=from_snapshot_id)
        if raw_snapshot is None:
            base_limit = TREE_LIMIT
            if prev_entry and isinstance(prev_entry.get("raw"), dict):
                prev_lim = prev_entry["raw"].get("_requested_limit")
                if isinstance(prev_lim, int) and 1 <= prev_lim <= TREE_LIMIT:
                    base_limit = prev_lim
            raw_snapshot = self.observe_live_tree(
                limit=base_limit,
                window_id=window_id, scope=scope, include_hidden=include_hidden,
                force_refresh=force_refresh,
            )
        next_gen = self.history.next_generation()
        vp = self.session.size if self.session.size != (0, 0) else None
        result = diff_snapshots(
            prev_entry,
            raw_snapshot,
            curr_generation=next_gen,
            curr_viewport=vp,
            format_mode=fmt,
            bounds_tolerance=bounds_tolerance,
            full_recovery_ratio=full_recovery_ratio,
            target=self.session.target,
            include_compact=False,
        )
        compact_internal = result.pop("_compact_internal", None)
        if result["mode"] == "full_recovery":
            snap_obj = result["snapshot"]
            self.history.record(raw_snapshot, snap_obj, viewport=vp)
            result["snapshot"] = {k: v for k, v in snap_obj.items() if not k.startswith("_")}
        elif compact_internal is not None:
            self.history.record(raw_snapshot, compact_internal, viewport=vp)
        raw_snapshot["generation"] = next_gen
        self.snapshot = raw_snapshot
        return result

    def _record_full_snapshot_history(self, raw_snapshot):
        prev = self.history.latest()
        vp = self.session.size if self.session.size != (0, 0) else None
        gen = raw_snapshot.get("generation") or self.history.next_generation()
        raw_snapshot["generation"] = gen
        prior_map = None
        next_counter = 1
        if prev is not None and prev.get("viewport") == vp:
            prior_map = prev.get("identity_to_ref")
            next_counter = prev.get("next_ref_counter", 1)
        compact = build_compact_snapshot(
            raw_snapshot,
            mode="compact",
            visible_only=False,
            generation=gen,
            prior_ref_map=prior_map,
            next_ref_counter=next_counter,
            viewport=vp,
            target=self.session.target,
            refs_only=True,
        )
        self.history.record(raw_snapshot, compact, viewport=vp)
        self.snapshot = raw_snapshot
        return {k: v for k, v in raw_snapshot.items() if not k.startswith("_")}

    def _format_snapshot_output(self, raw_snapshot, *, fmt="compact", record_history=True, **kwargs):
        prev = self.history.latest()
        vp = self.session.size if self.session.size != (0, 0) else None
        gen = raw_snapshot.get("generation") or self.history.next_generation()
        compact = build_compact_snapshot(
            raw_snapshot,
            mode=fmt,
            generation=gen,
            prior_ref_map=(prev.get("identity_to_ref") if prev else None),
            next_ref_counter=(prev.get("next_ref_counter", 1) if prev else 1),
            viewport=vp,
            target=self.session.target,
            **kwargs,
        )
        if record_history:
            raw_snapshot["generation"] = compact["generation"]
            self.history.record(raw_snapshot, compact, viewport=vp)
            self.snapshot = raw_snapshot
        if raw_snapshot.get("performance"):
            compact["performance"] = raw_snapshot["performance"]
        return {k: v for k, v in compact.items() if not k.startswith("_")}

    def _performance_summary(self):
        snaps = list(self.snapshot_timings)
        summary = {"count": len(snaps)}
        if snaps:
            totals = sorted(s["total_ms"] for s in snaps if isinstance(s.get("total_ms"), (int, float)))
            if totals:
                def _pct(vals, p):
                    idx = min(len(vals) - 1, max(0, int(round((p / 100.0) * (len(vals) - 1)))))
                    return round(vals[idx], 2)
                summary["p50_ms"] = _pct(totals, 50)
                summary["p95_ms"] = _pct(totals, 95)
                summary["p99_ms"] = _pct(totals, 99)
                summary["min_ms"] = round(totals[0], 2)
                summary["max_ms"] = round(totals[-1], 2)
            engines = {}
            for s in snaps:
                eng = s.get("engine") or "unknown"
                engines[eng] = engines.get(eng, 0) + 1
            summary["engines"] = engines
        return {"startup": self.session.startup, "actions": list(self.timings),
                "system_alerts": [dict(item) for item in _list_or_empty(getattr(self.session, "system_alerts", None))],
                "snapshots": {"summary": summary, "recent": snaps[-32:]}}

    def dispatch(self, name, params):
        if name == "tree.snapshot":
            return self.capture_tree(
                limit=params.get("limit", TREE_LIMIT),
                window_id=params.get("window_id"),
                scope=params.get("scope"),
                include_hidden=params.get("include_hidden", True),
                format=params.get("format", "full"),
                interactive_only=params.get("interactive_only", False),
                visible_only=params.get("visible_only", False),
                max_depth=params.get("max_depth"),
                scope_selector=params.get("scope_selector"),
                properties=params.get("properties"),
                max_text_len=params.get("max_text_len", 120),
                ref_all=params.get("ref_all", False),
                force_refresh=params.get("force_refresh", False),
                wait_idle_ms=params.get("wait_idle_ms", 0),
            )
        if name == "tree.diff":
            return self._compute_diff(
                from_generation=params.get("from_generation"),
                from_snapshot_id=params.get("from_snapshot_id"),
                fmt=params.get("format", "compact"),
                bounds_tolerance=params.get("bounds_tolerance", 2),
                full_recovery_ratio=params.get("full_recovery_ratio", 0.65),
                force_refresh=params.get("force_refresh", False),
                window_id=params.get("window_id"),
                scope=params.get("scope"),
                include_hidden=params.get("include_hidden", True),
            )
        if name == "ui.settle":
            baseline = self.history.latest()
            st = self._settle_ui(
                mode=params.get("mode", "normal"),
                quiet_ms=params.get("quiet_ms"),
                timeout_ms=params.get("timeout_ms"),
                target_selector=params.get("target_selector"),
            )
            snap = st.pop("snapshot", None)
            rf = params.get("return_format", "none")
            if rf == "full" and snap is not None:
                st["snapshot"] = self._record_full_snapshot_history(snap)
            elif rf in ("compact", "summary") and snap is not None:
                st["snapshot"] = self._format_snapshot_output(snap, fmt=rf)
            elif rf == "diff" and snap is not None:
                st["diff"] = self._compute_diff(from_entry=baseline, raw_snapshot=snap)
            return st
        if name == "device.reserve":
            store = self._get_isolation_store()
            dk = params.get("device_key") or self._default_device_key()
            try:
                res = store.reserve(
                    dk,
                    agent_id=params.get("agent_id") or f"session-{self.session.id[:8]}",
                    session_id=self.session.id,
                    ttl_ms=params.get("ttl_ms", 60000),
                    wait_ms=params.get("wait_ms", 0),
                )
            except IsolationError as err:
                raise CommandError(err.code, str(err), err.status, details=err.details) from None
            self.isolation_lease = {
                "device_key": res["device_key"], "lease_id": res["lease_id"], "fence_token": res["fence_token"],
            }
            return res
        if name == "device.heartbeat":
            store = self._get_isolation_store()
            dk = params.get("device_key") or self._default_device_key()
            lid = params.get("lease_id") or (self.isolation_lease or {}).get("lease_id")
            ft = params.get("fence_token") or (self.isolation_lease or {}).get("fence_token")
            if not lid or not ft:
                raise CommandError("invalid_arguments", "No active device lease to heartbeat.", 409)
            try:
                return store.heartbeat(dk, lease_id=lid, fence_token=ft)
            except IsolationError as err:
                raise CommandError(err.code, str(err), err.status, details=err.details) from None
        if name == "device.release":
            store = self._get_isolation_store()
            dk = params.get("device_key") or self._default_device_key()
            lid = params.get("lease_id") or (self.isolation_lease or {}).get("lease_id")
            ft = params.get("fence_token") or (self.isolation_lease or {}).get("fence_token")
            if not lid:
                return {"device_key": dk, "released": False, "reason": "not_owned"}
            try:
                res = store.release(dk, lease_id=lid, fence_token=ft)
            except IsolationError as err:
                raise CommandError(err.code, str(err), err.status, details=err.details) from None
            if self.isolation_lease and self.isolation_lease.get("lease_id") == lid:
                self.isolation_lease = None
            return res
        if name == "device.transfer":
            store = self._get_isolation_store()
            dk = params.get("device_key") or self._default_device_key()
            lid = params.get("from_lease_id") or (self.isolation_lease or {}).get("lease_id")
            if not lid:
                raise CommandError("invalid_arguments", "No active lease to transfer.", 409)
            try:
                res = store.transfer(
                    dk, from_lease_id=lid, to_agent_id=params["to_agent_id"],
                    to_session_id=params.get("to_session_id", ""), ttl_ms=params.get("ttl_ms", 60000),
                )
            except IsolationError as err:
                raise CommandError(err.code, str(err), err.status, details=err.details) from None
            if self.isolation_lease and self.isolation_lease.get("lease_id") == lid:
                self.isolation_lease = None
            return res
        if name == "device.reservations":
            return {"reservations": self._get_isolation_store().list_reservations()}
        if name == "takeover.start":
            store = self._get_isolation_store()
            dk = self._default_device_key()
            res = store.human_takeover_start(
                dk,
                reason=params.get("reason", "Human operator takeover"),
                ttl_ms=params.get("ttl_ms", 60000),
                drain_timeout_ms=params.get("drain_timeout_ms", 5000),
            )
            with self._state_lock:
                self.local_takeover = {"active": True, "hold_id": res["hold_id"], "reason": params.get("reason", "")}
            return res
        if name == "takeover.release":
            store = self._get_isolation_store()
            dk = self._default_device_key()
            try:
                res = store.human_takeover_release(dk, hold_id=params.get("hold_id"))
            except IsolationError as err:
                raise CommandError(err.code, str(err), err.status, details=err.details) from None
            with self._state_lock:
                self.local_takeover = {"active": False, "hold_id": None, "reason": ""}
            return res
        if name == "takeover.status":
            store = self._get_isolation_store()
            dk = self._default_device_key()
            st = store.inspect(dk)
            return {
                "device_key": dk,
                "human_takeover": st.get("human_takeover"),
                "lease": st.get("lease"),
                "fence_token": st.get("fence_token"),
            }
        if name == "element.click":
            return self.click_element(params)
        if name == "element.toggle":
            return self.toggle_element(params)
        if name == "element.adjust":
            return self.adjust_element(params)
        if name == "element.set_value":
            return self.set_element_value(params)
        if name == "element.focus":
            return self.focus_element(params)
        if name == "element.perform_action":
            return self.perform_element_action(params)
        if name == "element.scroll":
            return self.scroll_element(params)
        if name == "element.scroll_into_view":
            return self.scroll_into_view(params)
        if name in ("element.scroll_to_start", "element.scroll_to_end"):
            return self.scroll_to_boundary(name, params)
        if name == "element.drag":
            return self.drag_element(params)
        if name.startswith("element."):
            return self.find_element(name, params)
        if name.startswith("alert."):
            return self.handle_alert(name, params)
        if name == "screenshot.capture":
            return self.capture_stable_screenshot(params)
        if name.startswith("visual."):
            return self.visual(name, params)
        if name == "recording.start":
            return self.recording.start(params.get("duration_seconds", 10))
        if name == "recording.stop":
            return self.recording.finish()
        if name == "trace.start":
            return self.trace.start(params.get("capture_text", False))
        if name == "trace.stop":
            return self.trace.stop()
        if name == "performance.observations":
            return self._performance_summary()
        if name.startswith("network.profile."):
            return self.network.execute(name, params)
        if name.startswith("diagnostics."):
            return self.diagnostics.execute(name, params)
        if name.startswith("files."):
            return self.exchange.execute(name, params)
        if name in ("text.insert", "text.replace", "text.clear") and ("selector" in params or "id" in params or "ref" in params):
            return self._scoped_text(name, params)
        if name.startswith("pointer."):
            self.check_coordinates(params)
        text_mode = self._desktop_text_mode(name, params)
        provided_before_field = params.get("_before_field")
        provided_node_id = params.get("_node_id")
        if "_before_field" in params or "_node_id" in params:
            exec_params = {k: v for k, v in params.items() if k not in ("_before_field", "_node_id")}
        else:
            exec_params = params
        before_field = (
            provided_before_field if provided_before_field is not None
            else (self._read_field() if text_mode else None)
        )
        if name not in _READ_ONLY_COMMANDS:
            self.snapshot = None
            self.history.expire_refs()
            self._last_verified_desktop_tree = None
        result = self.driver.execute(name, exec_params)
        if name not in _READ_ONLY_COMMANDS:
            self._mark_ui_transition()
        if text_mode:
            result = self._verify_desktop_text(
                text_mode, exec_params, result, before_field, node_id=provided_node_id,
            )
        if name in ("device.rotate", "device.orientation", "device.configure"):
            self._sync_screen_size(result)
        return result

    def _tag_desktop_window(self, nodes, window_id):
        """Tag the accessibility subtree of the `ui.windows` window [window_id] with that id.

        Desktop accessibility nodes (AT-SPI, UI Automation) carry no window id of their own, so a `window_id`
        from `ui.windows` or `windows.list` matched no node and the snapshot came back empty with `ok: true`.
        The window is matched to the tree root whose bounds overlap its frame most.
        """
        if any(n.get("window_id") == window_id or n.get("owner_app") == window_id for n in nodes):
            return nodes
        try:
            listing = self.driver.execute("windows.list", {})
        except (CommandError, LookupError, OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            return nodes
        windows = listing.get("windows") if isinstance(listing, dict) else listing
        window = next((w for w in windows or [] if str(w.get("id")) == str(window_id)), None)
        if window is None:
            raise CommandError("element_not_found", "No window has that id; read the ids from ui.windows.", 404,
                               details={"window_id": window_id, "reason": "window_not_found",
                                        "windows": [str(w.get("id")) for w in windows or []][:32]})
        frame = window.get("bounds") or {}
        ids = {n.get("id") for n in nodes}
        roots = [n for n in nodes if n.get("parent_id") not in ids]

        def overlap(node):
            b = node.get("bounds") or node.get("raw_bounds") or {}
            if not b or not frame:
                return 0.0
            x0, y0 = max(b["x"], frame["x"]), max(b["y"], frame["y"])
            x1 = min(b["x"] + b["width"], frame["x"] + frame["width"])
            y1 = min(b["y"] + b["height"], frame["y"] + frame["height"])
            inter = max(0, x1 - x0) * max(0, y1 - y0)
            union = b["width"] * b["height"] + frame["width"] * frame["height"] - inter
            return inter / union if union > 0 else 0.0

        scored = sorted(((overlap(n), n) for n in roots), key=lambda pair: pair[0], reverse=True)
        if not scored or scored[0][0] < 0.5:
            raise CommandError(
                "element_not_found",
                "That window is not in the accessibility tree, which holds the active window. "
                "Focus it with windows.focus first.", 404,
                details={"window_id": window_id, "reason": "window_not_in_tree", "title": str(window.get("title", ""))[:256]})
        root_id = scored[0][1].get("id")
        children = {}
        for n in nodes:
            children.setdefault(n.get("parent_id"), []).append(n.get("id"))
        inside, stack = set(), [root_id]
        while stack:
            current = stack.pop()
            if current in inside:
                continue
            inside.add(current)
            stack.extend(children.get(current, ()))
        return [{**n, "window_id": window_id} if n.get("id") in inside else n for n in nodes]

    def _sync_screen_size(self, result=None):
        if isinstance(result, dict):
            vp = result.get("viewport")
            if isinstance(vp, list) and len(vp) == 2 and all(isinstance(v, int) and v > 0 for v in vp):
                self.session.size = (vp[0], vp[1])
                return
        try:
            self.session.capture()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            pass

    def check_coordinates(self, params):
        width, height = self.session.size
        for x, y in (("x", "y"), ("end_x", "end_y")):
            if x in params and not (0 <= params[x] < width and 0 <= params[y] < height):
                raise CommandError("invalid_arguments", "Coordinates must lie within the latest screen size.",
                                   details={"field": f"params.{x}", "screen": [width, height],
                                            "point": [params[x], params[y]]})
        if "points" in params:
            for idx, pt in enumerate(params["points"]):
                if not (0 <= pt["x"] < width and 0 <= pt["y"] < height):
                    raise CommandError("invalid_arguments", "Gesture point must lie within the latest screen size.",
                                       details={"field": f"params.points[{idx}]", "screen": [width, height]})

    def observe_live_tree(self, limit=TREE_LIMIT, *, window_id=None, scope=None, include_hidden=True,
                          max_depth=None, force_refresh=False, wait_idle_ms=0, _settle_poll=False):
        """Internal live-tree observation: updates self.snapshot without churning SnapshotHistory or refs."""
        return self.capture_tree(
            limit=limit,
            window_id=window_id,
            scope=scope,
            include_hidden=include_hidden,
            format="full",
            max_depth=max_depth,
            force_refresh=force_refresh,
            wait_idle_ms=wait_idle_ms,
            _record_history=False,
            _settle_poll=_settle_poll,
        )

    def _snapshot_index(self, snapshot):
        """Return cached (by_id, children_by_id) for snapshot without mutating the snapshot dict."""
        if not isinstance(snapshot, dict):
            return {}, {}
        nodes = snapshot.get("nodes") or ()
        snap_id = snapshot.get("snapshot_id")
        cache = getattr(self, "_index_cache", None)
        if cache is not None and cache[0] == snap_id and cache[1] == id(nodes) and cache[2] == len(nodes):
            return cache[3], cache[4]
        by_id, children_by_id = build_index(nodes)
        self._index_cache = (snap_id, id(nodes), len(nodes), by_id, children_by_id)
        return by_id, children_by_id

    def capture_tree(self, limit=TREE_LIMIT, *, window_id=None, scope=None, include_hidden=True,
                     format="full", interactive_only=False, visible_only=False, max_depth=None,
                     scope_selector=None, properties=None, max_text_len=120, ref_all=False,
                     force_refresh=False, wait_idle_ms=0, _record_history=True, _settle_poll=False):
        driver_params = {"limit": limit}
        if window_id is not None:
            driver_params["window_id"] = window_id
        if scope is not None:
            driver_params["scope"] = scope
        if include_hidden is not True:
            driver_params["include_hidden"] = include_hidden
        if max_depth is not None:
            driver_params["max_depth"] = max_depth
        if force_refresh:
            driver_params["force_refresh"] = True
        if wait_idle_ms:
            driver_params["wait_idle_ms"] = wait_idle_ms
        if _settle_poll:
            driver_params["_settle_poll"] = True
        self._last_capture_batch_cached = False
        batch_cache = getattr(self, "_batch_tree_cache", None)
        batch_cmd = getattr(self, "_batch_current_command", None)
        cache_key = (limit, window_id, scope, include_hidden, max_depth)
        used_batch_cache = False
        t0 = time.monotonic()
        if (
            batch_cache is not None
            and not force_refresh
            and not wait_idle_ms
            and not _settle_poll
            and batch_cmd in _BATCH_TREE_REUSE_CONSUMERS
            and cache_key in batch_cache
        ):
            data = batch_cache[cache_key]
            used_batch_cache = True
            self._last_capture_batch_cached = True
        else:
            data = self.driver.execute("tree.snapshot", driver_params)
            if batch_cache is not None and not _settle_poll and batch_cmd in _BATCH_TREE_SAFE_COMMANDS:
                batch_cache[cache_key] = data
        total_ms = round((time.monotonic() - t0) * 1000, 2)
        if isinstance(data, list):
            data = {"nodes": data}
        if not isinstance(data, dict) or not isinstance(data.get("nodes"), list):
            raise RuntimeError("Invalid observation")
        nodes = data["nodes"][:limit]
        if window_id is not None and getattr(self.session, "target", None) in ("linux", "windows", "macos"):
            nodes = self._tag_desktop_window(nodes, window_id)
        perf = dict(data.get("performance") or {})
        if used_batch_cache:
            perf["cache_hit"] = True
            perf["total_ms"] = total_ms
        else:
            perf.setdefault("total_ms", total_ms)
        self.snapshot_timings.append({
            "total_ms": perf["total_ms"],
            "extract_ms": perf.get("extract_ms"),
            "serialize_ms": perf.get("serialize_ms"),
            "normalize_ms": perf.get("normalize_ms"),
            "transport_ms": perf.get("transport_ms"),
            "cache_hit": perf.get("cache_hit", False),
            "engine": perf.get("engine", self.session.target),
            "nodes": len(nodes),
        })
        snapshot = {
            "snapshot_id": secrets.token_hex(12),
            "nodes": nodes,
            "truncated": bool(data.get("truncated")) or len(data["nodes"]) > limit,
            "_requested_limit": limit,
        }
        if "windows" in data:
            snapshot["windows"] = data["windows"]
        if data.get("foreground_app"):
            snapshot["foreground_app"] = data["foreground_app"]
        if "focused_element_id" in data:
            snapshot["focused_element_id"] = data["focused_element_id"]
        if perf:
            snapshot["performance"] = perf
        self.snapshot = snapshot
        if not used_batch_cache:
            self._record_tree_fingerprint(
                (limit, window_id, scope, include_hidden, max_depth),
                nodes,
                data.get("foreground_app") or "",
            )

        if not _record_history and format == "full":
            return snapshot

        prev = self.history.latest()
        vp = self.session.size if self.session.size != (0, 0) else None
        gen = self.history.next_generation()
        snapshot["generation"] = gen
        # Carry forward stable @eN refs when viewport and foreground app match previous snapshot
        prior_map = None
        next_counter = 1
        if prev is not None and prev.get("viewport") == vp:
            prior_map = prev.get("identity_to_ref")
            next_counter = prev.get("next_ref_counter", 1)
        compact = build_compact_snapshot(
            snapshot,
            mode="compact" if format == "full" else format,
            interactive_only=interactive_only,
            visible_only=visible_only or (format != "full"),
            max_depth=max_depth,
            scope_selector=scope_selector,
            window_id=window_id,
            properties_allowlist=properties,
            max_text_len=max_text_len,
            ref_all=ref_all,
            generation=gen,
            prior_ref_map=prior_map,
            next_ref_counter=next_counter,
            viewport=vp,
            target=self.session.target,
            refs_only=(format == "full"),
        )
        if _record_history:
            self.history.record(snapshot, compact, viewport=vp)
        if format in ("compact", "summary"):
            out = {k: v for k, v in compact.items() if not k.startswith("_")}
            if perf:
                out["performance"] = perf
            return out
        return {k: v for k, v in snapshot.items() if not k.startswith("_")}

    @staticmethod
    def matches(node, selector, nodes_by_id=None, children_by_id=None):
        return match_node(node, selector, nodes_by_id, children_by_id)

    def _select_matches(self, snapshot, selector):
        nodes = snapshot["nodes"]
        by_id, children_by_id = self._snapshot_index(snapshot)
        matched = [node for node in nodes if match_node(node, selector, by_id, children_by_id)]
        return matched, by_id, children_by_id

    def _node_clip_rect(self, node, by_id=None):
        """Return the effective visible clip rect (left, top, right, bottom) for node within screen and enclosing containers."""
        width, height = self.session.size
        has_vp = width > 0 and height > 0
        left, top = (0, 0) if has_vp else (None, None)
        right, bottom = (width, height) if has_vp else (None, None)
        if not by_id or not isinstance(node, dict):
            return (left, top, right, bottom) if has_vp else None
        # Menus, popovers, sheets, dialogs, and windows can legitimately float outside parent windows.
        if node.get("role") in ("window", "sheet", "dialog", "popover", "menu", "menuitem"):
            return (left, top, right, bottom) if has_vp else None
        cur = node.get("parent_id")
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            anc = by_id.get(cur)
            if not anc:
                break
            arole = anc.get("role")
            ab = anc.get("bounds")
            if (
                arole in ("window", "scrollarea", "sheet", "dialog", "popover", "menu")
                and isinstance(ab, dict)
                and ab.get("width", 0) >= 20
                and ab.get("height", 0) >= 20
            ):
                al, at = ab["x"], ab["y"]
                ar, abot = ab["x"] + ab["width"], ab["y"] + ab["height"]
                if left is None:
                    left, top, right, bottom = al, at, ar, abot
                else:
                    left, top = max(left, al), max(top, at)
                    right, bottom = min(right, ar), min(bottom, abot)
                if arole in ("window", "sheet", "dialog", "popover", "menu"):
                    break
            cur = anc.get("parent_id")
        return (left, top, right, bottom) if left is not None else None

    def _is_node_actionable_in_tree(self, node, by_id=None):
        return is_actionable(node, self.session.size, clip_bounds=self._node_clip_rect(node, by_id))

    def _classify_target_state(self, node, snapshot=None, by_id=None):
        if by_id is None and isinstance(snapshot, dict):
            by_id, _ = self._snapshot_index(snapshot)
        clip = self._node_clip_rect(node, by_id)
        return classify_node_state(node, self.session.size, clip_bounds=clip)

    def _is_comfortably_in_view(self, node, by_id=None):
        """Return True when node is actionable and comfortably visible inside its enclosing window/scrollarea."""
        clip = self._node_clip_rect(node, by_id)
        if not is_actionable(node, self.session.size, clip_bounds=clip):
            return False
        if clip is None:
            return True
        b = node.get("bounds")
        if not isinstance(b, dict):
            return False
        cl, ct, cr, cb = clip
        ix1, iy1 = max(b["x"], cl), max(b["y"], ct)
        ix2, iy2 = min(b["x"] + b["width"], cr), min(b["y"] + b["height"], cb)
        if ix2 <= ix1 or iy2 <= iy1:
            return False
        vis_w, vis_h = ix2 - ix1, iy2 - iy1
        raw = node.get("raw_bounds") or b
        rw, rh = max(1, raw.get("width", b["width"])), max(1, raw.get("height", b["height"]))
        clip_w, clip_h = max(1, cr - cl), max(1, cb - ct)
        # Require the visible slice inside the enclosing window/scrollarea to cover a comfortable
        # clickable portion (not barely peeking above the window edge / macOS Dock).
        min_h = min(rh, clip_h, max(12, int(rh * 0.6)))
        min_w = min(rw, clip_w, max(12, int(rw * 0.6)))
        if vis_h < min_h or vis_w < min_w:
            return False
        # If the element fits completely inside the clip rect with room to spare, prefer scrolling
        # it fully inside rather than leaving it straddling the top/bottom clip edge.
        if rh <= clip_h - 16 and (raw["y"] < ct or raw["y"] + rh > cb):
            return False
        return True

    def _raise_for_node_state(self, node, state, current):
        clip = self._node_clip_rect(node, self._snapshot_index(current)[0]) if isinstance(current, dict) else None
        if state == "hidden":
            raise CommandError("element_not_visible", "The target element is hidden.", 422,
                               details={"element_id": node["id"], "reason": "hidden",
                                        "snapshot_id": current["snapshot_id"]})
        if state != "actionable":
            details = {
                "element_id": node["id"],
                "reason": state,
                "enabled": node.get("enabled"),
                "visible": node.get("visible"),
                "occluded": node.get("occluded", False),
                "snapshot_id": current["snapshot_id"],
            }
            if isinstance(node.get("bounds"), dict):
                details["bounds"] = node["bounds"]
            if isinstance(node.get("raw_bounds"), dict):
                details["raw_bounds"] = node["raw_bounds"]
            if clip is not None:
                details["clip_bounds"] = {"x": clip[0], "y": clip[1], "width": max(0, clip[2] - clip[0]),
                                          "height": max(0, clip[3] - clip[1])}
            if node.get("owner_app"):
                details["owner_app"] = node["owner_app"]
            if node.get("window_id"):
                details["window_id"] = node["window_id"]
            raise CommandError("element_not_actionable",
                               f"The element is not actionable ({state}).", 422,
                               details=details)

    def _resolve_target_node(self, params, *, require_actionable=True, _for_action=False):
        if "ref" in params:
            try:
                prev_node, entry = self.history.resolve_ref(params["ref"])
            except ValueError as err:
                raise CommandError("invalid_arguments", str(err), 400,
                                   details={"ref": params["ref"]}) from None
            except KeyError as err:
                reason = err.args[0] if err.args else str(err)
                message = ("The ref came from an older snapshot; capture a fresh snapshot or diff."
                           if reason.startswith("ref_from_older_snapshot:")
                           else "The referenced snapshot generation has expired; refresh snapshot.")
                raise CommandError("stale_snapshot", message, 409,
                                   details={"ref": params["ref"], "reason": reason}) from None
            except LookupError:
                raise CommandError("element_not_found", f"Element reference '{params['ref']}' was not found.", 404,
                                   details={"ref": params["ref"]}) from None
            _, pinned_gen = parse_ref(params["ref"])
            if pinned_gen is None and self.history.expired_ref_frame:
                raise CommandError("stale_snapshot", "Element refs expired after a UI mutation; capture a fresh snapshot or diff.", 409,
                                   details={"ref": params["ref"], "reason": "ref_frame_expired"})
            current = self.observe_live_tree()
            # Reconcile target in live tree by id first, then by exact role+label+accessibility_id+nearby bounds
            live = [n for n in current["nodes"] if n.get("id") == prev_node.get("id")]
            stable_fields = ("role", "name", "text", "resource_id")
            node = None
            if len(live) == 1 and all(live[0].get(k) == prev_node.get(k) for k in stable_fields):
                node = live[0]
            else:
                pb = prev_node.get("bounds") or {}
                candidates = [
                    n for n in current["nodes"]
                    if n.get("role") == prev_node.get("role")
                    and n.get("label") == prev_node.get("label")
                    and (n.get("accessibility_id") or "") == (prev_node.get("accessibility_id") or "")
                ]
                if len(candidates) == 1:
                    node = candidates[0]
                elif candidates and pb:
                    # Pick candidate whose bounds stayed within 12px
                    near = [
                        c for c in candidates
                        if c.get("bounds")
                        and abs(c["bounds"]["x"] - pb.get("x", 0)) <= 12
                        and abs(c["bounds"]["y"] - pb.get("y", 0)) <= 12
                    ]
                    if len(near) == 1:
                        node = near[0]
            if node is None:
                details = {"ref": params["ref"], "snapshot_id": current["snapshot_id"], "reason": "target_missing"}
                obs_root = current["nodes"][0] if current.get("nodes") else {}
                if prev_node.get("owner_app") and obs_root.get("owner_app") and prev_node.get("owner_app") != obs_root.get("owner_app"):
                    details["reason"] = "foreground_changed"
                    details["expected_owner_app"] = prev_node.get("owner_app")
                    details["observed_owner_app"] = obs_root.get("owner_app")
                if prev_node.get("window_id") and obs_root.get("window_id") and prev_node.get("window_id") != obs_root.get("window_id"):
                    details["expected_window_id"] = prev_node.get("window_id")
                    details["observed_window_id"] = obs_root.get("window_id")
                raise CommandError("stale_snapshot", "The referenced element changed or disappeared after inspection.", 409,
                                   details=details)
        elif "id" in params and "snapshot_id" in params:
            snapshot = self.snapshot
            if not snapshot or params["snapshot_id"] != snapshot["snapshot_id"]:
                raise CommandError("stale_snapshot", "Refresh the element snapshot before targeting it.", 409,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"],
                                            "reason": "snapshot_id_mismatch"})
            previous = [node for node in snapshot["nodes"] if node.get("id") == params["id"]]
            if len(previous) != 1:
                raise CommandError("element_not_found", "The element ID is not unique in this snapshot.", 404,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"]})
            prev_node = previous[0]
            current = self.observe_live_tree()
            nodes = [node for node in current["nodes"] if node.get("id") == params["id"]]
            stable_fields = ("role", "name", "text", "resource_id", "bounds")
            if (
                len(nodes) != 1
                or any(nodes[0].get(key) != prev_node.get(key) for key in stable_fields)
            ):
                details = {
                    "snapshot_id": params["snapshot_id"],
                    "live_snapshot_id": current["snapshot_id"],
                    "element_id": params["id"],
                    "reason": "target_changed" if len(nodes) == 1 else "target_missing",
                }
                obs_root = current["nodes"][0] if current.get("nodes") else {}
                if prev_node.get("owner_app") and obs_root.get("owner_app") and prev_node.get("owner_app") != obs_root.get("owner_app"):
                    details["reason"] = "foreground_changed"
                    details["expected_owner_app"] = prev_node.get("owner_app")
                    details["observed_owner_app"] = obs_root.get("owner_app")
                if prev_node.get("window_id") and obs_root.get("window_id") and prev_node.get("window_id") != obs_root.get("window_id"):
                    details["expected_window_id"] = prev_node.get("window_id")
                    details["observed_window_id"] = obs_root.get("window_id")
                raise CommandError("stale_snapshot", "The target changed after inspection.", 409, details=details)
            node = nodes[0]
        else:
            selector = params["selector"]
            current = self.observe_live_tree()
            matched, by_id, _ = self._select_matches(current, selector)
            if not matched:
                # A cached or mid-transition tree can miss an element that is already on screen (#93).
                # Confirm the miss against one forced fresh observation before reporting it.
                time.sleep(self.SELECTOR_MISS_RECHECK_S)
                current = self.observe_live_tree(force_refresh=True)
                matched, by_id, _ = self._select_matches(current, selector)
            if not matched:
                raise CommandError("element_not_found", "No element matched the selector.", 404,
                                   details={"selector": selector, "snapshot_id": current["snapshot_id"],
                                            "reason": "not_found"})
            index = params.get("index", selector.get("index"))
            if index is not None:
                if index >= len(matched):
                    raise CommandError("element_not_found", "Selector index is out of range.", 404,
                                       details={"selector": selector, "matched": len(matched), "index": index})
                node = matched[index]
            elif len(matched) > 1:
                # Collapse matches that belong to a single ancestor-descendant chain (e.g. a button
                # and its inner text/image sharing the same label) while preserving ambiguity errors
                # for genuinely distinct sibling controls.
                matched_ids = {n["id"] for n in matched}
                roots = []
                for candidate in matched:
                    cur_parent = candidate.get("parent_id")
                    has_matched_ancestor = False
                    seen = set()
                    while cur_parent and cur_parent not in seen:
                        seen.add(cur_parent)
                        if cur_parent in matched_ids:
                            has_matched_ancestor = True
                            break
                        parent_node = by_id.get(cur_parent)
                        cur_parent = parent_node.get("parent_id") if parent_node else None
                    if not has_matched_ancestor:
                        roots.append(candidate)
                if len(roots) == 1:
                    interactive_roles = {"button", "switch", "checkbox", "radio", "tab", "menuitem",
                                         "textbox", "slider", "combobox", "link", "chip"}
                    preferred = [
                        n for n in matched
                        if (n.get("role") in interactive_roles or n.get("properties", {}).get("clickable"))
                        and self._is_node_actionable_in_tree(n, by_id)
                    ]
                    node = preferred[0] if preferred else roots[0]
                else:
                    actionable = [n for n in matched if self._is_node_actionable_in_tree(n, by_id)]
                    if len(actionable) == 1:
                        node = actionable[0]
                    elif (require_actionable or _for_action) and not actionable:
                        # All matching nodes are non-actionable (e.g. behind a modal, hidden, or disabled).
                        node = matched[0]
                    else:
                        raise CommandError(
                            "ambiguous_selector",
                            f"Selector matched {len(matched)} elements; narrow the selector or specify index.",
                            409,
                            details={"selector": selector, "matched": len(matched),
                                     "snapshot_id": current["snapshot_id"],
                                     "candidates": [{"id": n["id"], "role": n.get("role"), "label": n.get("label")}
                                                    for n in matched[:8]]},
                        )
            else:
                node = matched[0]

        if require_actionable:
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
        return node, current

    def _clipped_center(self, node, snapshot=None):
        bounds = node.get("bounds")
        if not isinstance(bounds, dict) or bounds.get("width", 0) <= 0 or bounds.get("height", 0) <= 0:
            raise CommandError("element_not_actionable", "The element has no visible bounds.", 422,
                               details={"element_id": node["id"], "reason": "offscreen"})
        snap = snapshot if isinstance(snapshot, dict) else self.snapshot
        by_id = self._snapshot_index(snap)[0] if isinstance(snap, dict) else None
        clip = self._node_clip_rect(node, by_id)
        left, top = bounds["x"], bounds["y"]
        right, bottom = bounds["x"] + bounds["width"], bounds["y"] + bounds["height"]
        if clip is not None:
            cl, ct, cr, cb = clip
            left, top = max(left, cl), max(top, ct)
            right, bottom = min(right, cr), min(bottom, cb)
        else:
            width, height = self.session.size
            if width > 0 and height > 0:
                left, top = max(0, left), max(0, top)
                right, bottom = min(width, right), min(height, bottom)
        if left >= right or top >= bottom:
            raise CommandError("element_not_actionable", "The element is outside the visible window or screen.", 422,
                               details={"element_id": node["id"], "reason": "offscreen"})
        return (left + right) // 2, (top + bottom) // 2, (left, top, right, bottom)

    # States that describe one control's own value. Presence and visibility keep "any match" semantics.
    _STATE_CHECKS_PER_CONTROL = frozenset({"checked", "unchecked", "selected", "unselected"})

    @staticmethod
    def _match_chains(matches, by_id):
        """Group matches into ancestor-descendant chains (a button and its inner label are one chain)."""
        ids = {n["id"] for n in matches}
        chains = {}
        for node in matches:
            root = node["id"]
            cur = node.get("parent_id")
            seen = set()
            while cur and cur not in seen:
                seen.add(cur)
                if cur in ids:
                    root = cur
                parent = by_id.get(cur)
                cur = parent.get("parent_id") if parent else None
            chains.setdefault(root, []).append(node)
        return list(chains.values())

    def _state_satisfied(self, matches, state, expected, by_id, children_by_id):
        if state == "absent":
            return not matches, {}
        if not matches:
            return False, {"reason": "not_found"}
        if state in self._STATE_CHECKS_PER_CONTROL or expected:
            chains = self._match_chains(matches, by_id)
            if len(chains) > 1:
                # Distinct controls (two "Ligatures" checkboxes) must all satisfy the condition. Passing when
                # any one does let an assertion pass for both checked:true and checked:false (macOS report D6).
                results = [self._chain_satisfied(chain, state, expected, by_id, children_by_id) for chain in chains]
                if all(ok for ok, _ in results):
                    return True, {}
                failing = [chain[0]["id"] for chain, (ok, _) in zip(chains, results) if not ok]
                return False, {"reason": "not_all_matches", "matched_controls": len(chains),
                               "failing": failing[:8],
                               "hint": "Several controls match. Add index or narrow the selector.",
                               **next(m for ok, m in results if not ok)}
        return self._chain_satisfied(matches, state, expected, by_id, children_by_id)

    def _chain_satisfied(self, matches, state, expected, by_id, children_by_id):
        last_mismatches = {}
        for node in matches:
            props = node.get("properties", {})
            ok = True
            if state == "visible":
                ok = node.get("visible") is True
            elif state == "hidden":
                ok = node.get("visible") is False
            elif state == "enabled":
                ok = node.get("enabled") is True
            elif state == "disabled":
                ok = node.get("enabled") is False
            elif state == "actionable":
                ok = self._is_node_actionable_in_tree(node, by_id)
            elif state == "focused":
                ok = props.get("focused") is True
            elif state == "checked":
                ok = props.get("checked") is True
            elif state == "unchecked":
                ok = props.get("checked") is False
            elif state == "selected":
                ok = props.get("selected") is True
            elif state == "unselected":
                ok = props.get("selected") is False
            if not ok:
                last_mismatches = {"state": {"expected": state, "observed": self._classify_target_state(node, by_id=by_id)}}
                continue
            if expected:
                exp_ok, mismatches = evaluate_node_expectation(
                    node, expected, by_id, children_by_id, self.session.size
                )
                if not exp_ok:
                    last_mismatches = mismatches
                    continue
            return True, {}
        return False, last_mismatches

    def find_element(self, name, params):
        has_pair = "id" in params and "snapshot_id" in params
        has_short_ref = "ref" in params
        selector = params.get("selector")
        state = params.get("state", "present")
        expected = params.get("expected")

        resolved_id = None
        if has_short_ref:
            try:
                prev_node, _ = self.history.resolve_ref(params["ref"])
            except (KeyError, ValueError) as err:
                raise CommandError("stale_snapshot", "Refresh the snapshot before asserting on this ref.", 409,
                                   details={"ref": params["ref"], "reason": str(err)}) from None
            except LookupError:
                prev_node = None
            _, pinned_gen = parse_ref(params["ref"])
            if pinned_gen is None and self.history.expired_ref_frame:
                raise CommandError("stale_snapshot", "Element refs expired after a UI mutation; capture a fresh snapshot or diff.", 409,
                                   details={"ref": params["ref"], "reason": "ref_frame_expired"})
            resolved_id = prev_node["id"] if prev_node else None
        elif has_pair:
            snapshot = self.snapshot
            if not snapshot or params["snapshot_id"] != snapshot["snapshot_id"]:
                raise CommandError("stale_snapshot", "Refresh the element snapshot before asserting on it.", 409,
                                   details={"snapshot_id": params["snapshot_id"], "element_id": params["id"]})
            resolved_id = params["id"]

        def observe(*, force_refresh=False, record_history=False):
            if has_short_ref or has_pair:
                fresh = self.capture_tree(force_refresh=force_refresh, _record_history=record_history)
                by_id, children_by_id = self._snapshot_index(fresh)
                node = by_id.get(resolved_id) if resolved_id is not None else None
                matches = [node] if node else []
                snapshot_out = fresh
            else:
                snapshot_out = self.capture_tree(
                    window_id=params.get("window_id"),
                    scope=params.get("scope"),
                    include_hidden=params.get("include_hidden", True),
                    force_refresh=force_refresh,
                    _record_history=record_history,
                )
                matches, by_id, children_by_id = self._select_matches(snapshot_out, selector)
                # `index` picks one node, as it does for element.click (macOS report D6).
                index = params.get("index", (selector or {}).get("index"))
                if index is not None:
                    matches = matches[index:index + 1]

            if state == "absent" and not matches and snapshot_out["truncated"]:
                raise CommandError("observation_incomplete", "The tree was truncated and cannot prove absence.", 422,
                                   details={"selector": selector, "snapshot_id": snapshot_out["snapshot_id"]})
            satisfied, mismatches = self._state_satisfied(matches, state, expected, by_id, children_by_id)
            return {
                "matched": len(matches),
                "snapshot_id": snapshot_out["snapshot_id"],
                "nodes": matches,
                "satisfied": satisfied,
                "mismatches": mismatches,
            }

        if name == "element.wait":
            timeout_ms = params.get("timeout_ms", 4000)
            interval = params.get("interval_ms", 200) / 1000.0
            deadline = time.monotonic() + timeout_ms / 1000.0
            started = time.monotonic()
            last_obs = None
            last_transient_error = None
            attempt = 0
            # #66: a single slow read can use up a short wait. When the deadline passes before any read succeeded,
            # one more read is made, so the condition is judged on the screen and not on the read's timeout.
            late_read_used = False
            while True:
                self.check_live()
                try:
                    obs = observe(force_refresh=(attempt > 0), record_history=False)
                    last_transient_error = None
                except CommandError as err:
                    attempt += 1
                    late_read = (err.retryable and last_obs is None and not late_read_used
                                 and time.monotonic() >= deadline)
                    if late_read:
                        late_read_used = True
                        last_transient_error = err
                        time.sleep(interval)
                        continue
                    if err.retryable and time.monotonic() < deadline:
                        last_transient_error = err
                        remaining = deadline - time.monotonic()
                        if remaining > 0:
                            retry_wait = (err.retry_after_ms / 1000.0) if err.retry_after_ms else interval
                            time.sleep(min(remaining, max(interval, min(retry_wait, 1.0))))
                            continue
                    raise
                attempt += 1
                last_obs = obs
                self.check_live()
                if obs["satisfied"]:
                    if attempt > 1 or state == "absent":
                        self._mark_ui_transition()
                    obs.pop("mismatches", None)
                    return obs
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if last_obs is None and last_transient_error is not None:
                        raise last_transient_error
                    elapsed = round((time.monotonic() - started) * 1000, 1)
                    if state != "absent" and last_obs["matched"] == 0:
                        raise CommandError(
                            "element_not_found",
                            "No matching element appeared before timeout.",
                            404,
                            details={"selector": selector, "state": state,
                                     "snapshot_id": last_obs["snapshot_id"], "elapsed_ms": elapsed},
                        )
                    raise CommandError(
                        "condition_timeout",
                        "The element condition was not satisfied before timeout.",
                        408,
                        details={"selector": selector, "state": state, "expected": expected,
                                 "snapshot_id": last_obs["snapshot_id"], "matched": last_obs["matched"],
                                 "mismatches": last_obs.get("mismatches"), "elapsed_ms": elapsed},
                    )
                time.sleep(min(remaining, interval))

        observation = observe()
        if name == "element.assert" and not observation["satisfied"] and getattr(self, "_last_capture_batch_cached", False):
            # Re-verify once against a live tree before failing an assertion served from batch cache.
            observation = observe(force_refresh=True)
        mismatches = observation.pop("mismatches", {})
        if name == "element.assert" and not observation["satisfied"]:
            raise CommandError(
                "assertion_failed",
                "The element condition was not satisfied.",
                422,
                details={"selector": selector, "state": state, "expected": expected,
                         "snapshot_id": observation["snapshot_id"], "matched": observation["matched"],
                         "mismatches": mismatches},
            )
        return observation

    @staticmethod
    def _build_click_target_metadata(node, nodes):
        by_id = {n.get("id"): n for n in nodes if isinstance(n, dict) and n.get("id") is not None}
        in_modal = bool((node.get("properties") or {}).get("modal")) or (node.get("role") in ("alert", "sheet", "dialog", "popover"))
        cur = node.get("parent_id")
        seen = set()
        while cur and cur not in seen and not in_modal:
            seen.add(cur)
            parent = by_id.get(cur)
            if not parent:
                break
            if (parent.get("properties") or {}).get("modal") or parent.get("role") in ("alert", "sheet", "dialog", "popover"):
                in_modal = True
                break
            cur = parent.get("parent_id")
        meta = {
            "role": node.get("role") or "",
            "label": node.get("label") or node.get("name") or "",
            "identifier": node.get("accessibility_id") or node.get("resource_id") or "",
            "owner_app": node.get("owner_app") or "",
            "in_modal": in_modal,
        }
        if isinstance(node.get("bounds"), dict):
            meta["bounds"] = dict(node["bounds"])
        return meta

    def click_element(self, params, *, force_semantic=False):
        try_semantic_fn = getattr(self.driver, "try_semantic_click", None)
        is_simple_click = (
            params.get("button", "left") == "left"
            and params.get("count", 1) == 1
            and not params.get("hold_ms")
        )
        # Resolve target ONCE so snapshot_id validation never re-runs against the refreshed tree
        # and masks a 422 element_not_actionable as a 409 stale_snapshot.
        node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        state = self._classify_target_state(node, current)
        if state != "actionable":
            # If the driver supports semantic Action clicks (e.g. Linux AT-SPI for Java ATK Wrapper /
            # Compose whose reported extents can shift offscreen), allow semantic activation on an
            # enabled, visible, non-occluded node using the already-resolved live node.
            if (
                state != "hidden"
                and callable(try_semantic_fn)
                and is_simple_click
                and node.get("enabled", True)
                and node.get("visible", True)
                and not node.get("occluded")
            ):
                self.check_live()
                sem = try_semantic_fn(node, current, force=force_semantic)
                if isinstance(sem, dict) and sem.get("ok"):
                    self.snapshot = None
                    self.history.expire_refs()
                    self._last_verified_desktop_tree = None
                    self._mark_ui_transition()
                    b = node.get("bounds") or {}
                    tx = int(b.get("x", 0) + b.get("width", 0) // 2) if b else 0
                    ty = int(b.get("y", 0) + b.get("height", 0) // 2) if b else 0
                    self.trace.click(node, current["nodes"], tx, ty)
                    return sem
            self._raise_for_node_state(node, state, current)

        if callable(try_semantic_fn) and is_simple_click:
            self.check_live()
            sem = try_semantic_fn(node, current, force=force_semantic)
            if isinstance(sem, dict) and sem.get("ok"):
                self.snapshot = None
                self.history.expire_refs()
                self._last_verified_desktop_tree = None
                self._mark_ui_transition()
                b = node.get("bounds") or {}
                tx = int(b.get("x", 0) + b.get("width", 0) // 2) if b else 0
                ty = int(b.get("y", 0) + b.get("height", 0) // 2) if b else 0
                self.trace.click(node, current["nodes"], tx, ty)
                return sem

        x, y, _ = self._clipped_center(node, current)
        self.check_live()
        click_params = {"x": x, "y": y}
        for key in ("button", "count", "hold_ms", "interval_ms"):
            if key in params:
                click_params[key] = params[key]
        if getattr(self.driver, "supports_semantic_click_target", False):
            click_params["_target"] = self._build_click_target_metadata(node, current.get("nodes") or ())
        result = self.dispatch("pointer.click", click_params)
        self.trace.click(node, current["nodes"], x, y)
        return result

    def toggle_element(self, params):
        node, current = self._resolve_target_node(params, require_actionable=True)
        props = node.get("properties", {})
        before = props.get("checked")
        if before is None:
            before = props.get("selected")
        want = params.get("target_state")
        if want is not None and before is want:
            return {"toggled": False, "before": before, "after": before, "node": node,
                    "snapshot_id": current["snapshot_id"]}
        if want is not None and before is None:
            # A blind click cannot honour a target state: it turned a checked box off for target_state true
            # (Windows report D4).
            raise CommandError(
                "element_not_actionable",
                "The control does not expose its checked state, so target_state cannot be honoured. "
                "Use element.click and confirm the result with a screenshot.",
                422,
                details={"element_id": node.get("id"), "reason": "state_unreadable", "target_state": want},
            )
        x, y, _ = self._clipped_center(node)
        self.check_live()
        try_toggle_fn = getattr(self.driver, "try_semantic_toggle", None)
        sem = try_toggle_fn(node, current) if callable(try_toggle_fn) else None
        native_source = sem.get("source") if isinstance(sem, dict) and sem.get("ok") else None
        if not native_source:
            try_semantic_fn = getattr(self.driver, "try_semantic_click", None)
            sem = try_semantic_fn(node, current) if callable(try_semantic_fn) else None
        if isinstance(sem, dict) and sem.get("ok"):
            self.snapshot = None
            self.history.expire_refs()
            self._last_verified_desktop_tree = None
            self._mark_ui_transition()
        else:
            self.dispatch("pointer.click", {"x": x, "y": y})
        self.trace.click(node, current["nodes"], x, y)
        if native_source:
            time.sleep(0.03)
            identity = {key: node[key] for key in ("accessibility_id", "owner_app", "role")}
            expected = want if want is not None else not before
            deadline = time.monotonic() + 5
            after_node = None
            poll_s = 0.05
            while True:
                self.check_live()
                after_tree = self.observe_live_tree(scope="active", force_refresh=True)
                matches = [candidate for candidate in after_tree["nodes"]
                           if all(candidate.get(key) == value for key, value in identity.items())
                           and candidate.get("visible") and candidate.get("enabled", True)]
                if after_tree.get("foreground_app") == identity["owner_app"] and len(matches) == 1:
                    after_node = matches[0]
                    if after_node.get("properties", {}).get("checked") is expected:
                        break
                else:
                    after_node = None
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll_s)
                poll_s = min(0.15, poll_s * 1.5)
        else:
            time.sleep(0.03)
            after_tree = self.observe_live_tree()
            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
            if after_node is not None:
                ap = after_node.get("properties", {})
                cur_after = ap.get("checked") if ap.get("checked") is not None else ap.get("selected")
                expected_after = want if want is not None else (not before if before is not None else None)
                if expected_after is not None and cur_after is not expected_after:
                    time.sleep(0.12)
                    after_tree = self.observe_live_tree(force_refresh=True)
                    after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        if not native_source and after_node is None and "selector" in params:
            # Re-find by non-state part of selector
            base_sel = {k: v for k, v in params["selector"].items() if k != "properties"}
            if base_sel:
                matched, _, _ = self._select_matches(after_tree, base_sel)
                if len(matched) == 1:
                    after_node = matched[0]
        after = None
        if after_node:
            ap = after_node.get("properties", {})
            after = ap.get("checked") if ap.get("checked") is not None else ap.get("selected")
        if want is not None and after is not None and after is not want:
            raise CommandError(
                "state_mismatch", "The control did not reach the requested state.", 409,
                details={"element_id": node.get("id"), "target_state": want, "before": before, "after": after},
                retryable=False,
            )
        return {
            "toggled": True,
            "before": before,
            "after": after,
            # A readable control that did not move reports changed: false, not null (iOS report D2).
            "changed": (before != after) if before is not None and after is not None else None,
            "node": after_node,
            "snapshot_id": after_tree["snapshot_id"],
            **({"source": native_source} if native_source else {}),
        }

    def adjust_element(self, params, *, resolved=None):
        if resolved is not None:
            node, current = resolved
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
        else:
            node, current = self._resolve_target_node(params, require_actionable=True)
        before_val = node.get("numeric_value")
        if before_val is None:
            before_val = parse_numeric_value(node.get("value") or node.get("text"))
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")
        if desktop and _is_stepper(node):
            if "percent" in params:
                raise CommandError("invalid_arguments", "A stepper has no range to set as a percent. Use value or direction.",
                                   400, details={"field": "params.percent", "reason": "stepper",
                                                 "element_id": node.get("id")})
            return self._adjust_stepper(node, current, params, before_val)
        if "percent" not in params and _is_spin_box(node) and desktop:
            return self._adjust_spin_box(node, current, params, before_val)

        if "percent" in params:
            target_pct = float(params["percent"])
        elif "value" in params:
            v = float(params["value"])
            target_pct = v * 100.0 if 0.0 <= v <= 1.0 else max(0.0, min(100.0, v))
        else:
            step = 10.0 * params.get("steps", 1)
            cur_pct = (before_val * 100.0 if before_val is not None and 0.0 <= before_val <= 1.0
                       else (before_val if before_val is not None else 50.0))
            target_pct = max(0.0, min(100.0, cur_pct + (step if params["direction"] == "increment" else -step)))

        method = "drag"
        if hasattr(self.driver, "adjust_slider"):
            native = self.driver.adjust_slider(node, target_pct)
            if native:
                method = native.get("method", "native")
                self._mark_ui_transition()

        if method == "drag":
            _, _, (left, top, right, bottom) = self._clipped_center(node)
            width = right - left
            cy = (top + bottom) // 2
            inset = max(4, min(16, width // 14))
            usable = max(1, width - 2 * inset)
            cur_ratio = (before_val if before_val is not None and 0.0 <= before_val <= 1.0 else 0.5)
            start_x = int(round(left + inset + usable * cur_ratio))
            end_x = int(round(left + inset + usable * (target_pct / 100.0)))
            # At the ends, release past the track so the slider clamps to its limit. Releasing on the
            # inset point stopped one pixel short of the maximum (0.9947 for percent 100, macOS report D5).
            if target_pct >= 100.0:
                end_x = right - 1
            elif target_pct <= 0.0:
                end_x = left
            if abs(end_x - start_x) < 2:
                start_x = left + width // 2
            self.check_live()
            self.dispatch("pointer.drag", self._drag_params({
                "x": start_x, "y": cy, "end_x": end_x, "end_y": cy,
                "duration_ms": 600, "steps": 60, "hold_ms": 60,
            }))

        time.sleep(0.03)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        after_val = None
        if after_node:
            after_val = after_node.get("numeric_value")
            if after_val is None:
                after_val = parse_numeric_value(after_node.get("value") or after_node.get("text"))
        if before_val is not None and after_val == before_val:
            time.sleep(0.12)
            after_tree = self.observe_live_tree(force_refresh=True)
            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
            after_val = None
            if after_node:
                after_val = after_node.get("numeric_value")
                if after_val is None:
                    after_val = parse_numeric_value(after_node.get("value") or after_node.get("text"))
        result = {
            "method": method,
            "target_percent": round(target_pct, 2),
            "before_value": before_val,
            "after_value": after_val,
            "node": after_node,
            "snapshot_id": after_tree["snapshot_id"],
        }
        if before_val is not None and after_val is not None:
            result["changed"] = after_val != before_val
        return result

    STEPPER_MAX_CLICKS = 200
    ALERT_MESSAGE_LIMIT = 2048

    def _stepper_value(self, node_id):
        tree = self.observe_live_tree(force_refresh=True)
        node = next((n for n in tree["nodes"] if n.get("id") == node_id), None)
        value = None
        if node:
            value = node.get("numeric_value")
            if value is None:
                value = parse_numeric_value(node.get("value") or node.get("text"))
        return node, value, tree

    def _adjust_stepper(self, node, current, params, before_val):
        """Click the upper or lower arrow of a stepper. A stepper is not a range control: dragging it moved
        the macOS font size from 13 to 9 for `direction: increment` (macOS report D4)."""
        _, _, (left, top, right, bottom) = self._clipped_center(node, current)
        cx = (left + right) // 2
        upper = (cx, top + max(1, (bottom - top) // 4))
        lower = (cx, bottom - max(1, (bottom - top) // 4) - 1)

        def click(point, count):
            for _ in range(count):
                self.check_live()
                self.dispatch("pointer.click", {"x": point[0], "y": point[1]})
                time.sleep(0.05)

        node_id = node["id"]
        if "value" in params:
            wanted = float(params["value"])
            if before_val is None:
                raise CommandError("element_not_actionable", "The stepper exposes no number to step from.", 422,
                                   details={"element_id": node_id, "reason": "value_unreadable"})
            if wanted == before_val:
                return {"method": "click_arrows", "clicks": 0, "before_value": before_val, "after_value": before_val,
                        "node": node, "snapshot_id": current["snapshot_id"], "value_verification": "verified"}
            point = upper if wanted > before_val else lower
            click(point, 1)
            after_node, after_val, tree = self._stepper_value(node_id)
            clicks = 1
            step = abs(after_val - before_val) if after_val is not None else 0
            if step > 0 and after_val != wanted:
                remaining = int(round(abs(wanted - after_val) / step))
                remaining = min(remaining, self.STEPPER_MAX_CLICKS - clicks)
                click(upper if wanted > after_val else lower, remaining)
                clicks += remaining
                after_node, after_val, tree = self._stepper_value(node_id)
            expected = wanted
        else:
            steps = int(params.get("steps", 1))
            click(upper if params["direction"] == "increment" else lower, steps)
            clicks = steps
            after_node, after_val, tree = self._stepper_value(node_id)
            expected = None
        result = {"method": "click_arrows", "clicks": clicks, "before_value": before_val, "after_value": after_val,
                  "node": after_node, "snapshot_id": tree["snapshot_id"]}
        if after_val is None or before_val is None:
            result["value_verification"] = "unverified"
            return result
        moved_wrong_way = expected is None and (
            (params["direction"] == "increment" and after_val < before_val)
            or (params["direction"] == "decrement" and after_val > before_val))
        if (expected is not None and after_val != expected) or after_val == before_val or moved_wrong_way:
            raise CommandError(
                "value_mismatch", "The stepper does not show the requested value.", 409,
                details={"requested": expected, "direction": params.get("direction"), "before_value": before_val,
                         "after_value": after_val, "element_id": node_id, "method": "click_arrows",
                         "clicks": clicks},
                retryable=False,
            )
        result["value_verification"] = "verified"
        return result

    def _adjust_spin_box(self, node, current, params, before_val):
        """Set or step a desktop spin box. `value` is the number to show, not a percent, and the
        box is typed into or stepped with the arrow keys: a pointer drag does nothing to a spin box."""
        if "value" in params:
            number = float(params["value"])
            text = str(int(number)) if number.is_integer() else repr(number)
            node, _current, _sem = self._activate_for_focus({"id": node["id"]}, resolved=(node, current))
            time.sleep(0.1)
            self.dispatch("text.insert", {"text": text, "replace": True, "verify_text": False})
            method, expected = "type", number
        else:
            node, _current, _sem = self._activate_for_focus({"id": node["id"]}, resolved=(node, current))
            key = "up" if params["direction"] == "increment" else "down"
            for _ in range(int(params.get("steps", 1))):
                self.dispatch("keyboard.press", {"keys": [key]})
            method, expected = "keys", None
        time.sleep(0.15)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        after_val = None
        if after_node:
            after_val = after_node.get("numeric_value")
            if after_val is None:
                after_val = parse_numeric_value(after_node.get("value") or after_node.get("text") or after_node.get("name"))
        result = {"method": method, "before_value": before_val, "after_value": after_val,
                  "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if after_val is None:
            result["value_verification"] = "unverified"
            return result
        wanted_change = expected is None or before_val is None or expected != before_val
        if (expected is not None and after_val != expected) or (wanted_change and before_val is not None and after_val == before_val):
            raise CommandError(
                "value_mismatch", "The spin box does not show the requested value.", 409,
                details={"requested": expected, "direction": params.get("direction"), "before_value": before_val,
                         "after_value": after_val, "element_id": node.get("id"), "method": method},
                retryable=False,
            )
        result["value_verification"] = "verified"
        return result

    _PASSWORD_PASTE_SETTLE_MAX_S = 0.45
    _PASSWORD_PASTE_FLOOR_S = 0.25
    _PASSWORD_PASTE_POLL_S = 0.04

    def _activate_for_focus(self, params, *, force_semantic=False, resolved=None):
        """Resolve a target element once and focus/activate it, preferring toolkit-native
        semantic focus/click when coordinates are unreliable (e.g. Linux Java ATK Wrapper #68)."""
        try_focus_fn = getattr(self.driver, "try_semantic_focus", None)
        try_click_fn = getattr(self.driver, "try_semantic_click", None)
        if resolved is not None:
            node, current = resolved
        else:
            node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        state = self._classify_target_state(node, current)

        def _try_semantic():
            for fn in (try_focus_fn, try_click_fn):
                if callable(fn):
                    res = fn(node, current, force=force_semantic)
                    if isinstance(res, dict) and res.get("ok"):
                        self.snapshot = None
                        self.history.expire_refs()
                        self._last_verified_desktop_tree = None
                        self._mark_ui_transition()
                        return res
            return None

        if state != "actionable":
            if (
                state != "hidden"
                and (callable(try_focus_fn) or callable(try_click_fn))
                and node.get("enabled", True)
                and node.get("visible", True)
                and not node.get("occluded")
            ):
                self.check_live()
                sem = _try_semantic()
                if sem is not None:
                    return node, current, sem
            self._raise_for_node_state(node, state, current)

        if callable(try_focus_fn) or callable(try_click_fn):
            self.check_live()
            sem = _try_semantic()
            if sem is not None:
                return node, current, sem

        x, y, _ = self._clipped_center(node, current)
        self.check_live()
        self.dispatch("pointer.click", {"x": x, "y": y})
        return node, current, None

    @staticmethod
    def _observable_node_text_signature(node):
        if not isinstance(node, dict):
            return (0, 0)
        text_val = node.get("text")
        val_val = node.get("value")
        t_len = len(str(text_val)) if text_val not in (None, "") else 0
        v_len = len(str(val_val)) if val_val not in (None, "") else 0
        return (t_len, v_len)

    def _clear_password_clipboard_after_paste(self, node, pasted_text, *, paste_consumed=False):
        """Wait only as long as needed for an async desktop Ctrl+V/Cmd+V paste into a
        password field to be consumed before wiping the session clipboard (#69).
        Fail-closed: always clears the clipboard in finally."""
        if "clipboard.set" not in self.capabilities():
            return
        if getattr(self.driver, "secure_text_bypasses_clipboard", False) is True:
            return  # The driver typed the secret without the pasteboard (x86Sim, #130): nothing to wipe.
        try:
            if pasted_text and not paste_consumed:
                before_sig = self._observable_node_text_signature(node)
                node_id = node.get("id")
                started = time.monotonic()
                has_tree = "tree.snapshot" in self.capabilities()
                while True:
                    elapsed = time.monotonic() - started
                    if elapsed >= self._PASSWORD_PASTE_SETTLE_MAX_S:
                        break
                    time.sleep(min(self._PASSWORD_PASTE_POLL_S, self._PASSWORD_PASTE_SETTLE_MAX_S - elapsed))
                    elapsed = time.monotonic() - started
                    if has_tree and node_id is not None:
                        try:
                            after_tree = self.observe_live_tree()
                            after_node = next((n for n in after_tree["nodes"] if n.get("id") == node_id), None)
                            if after_node is not None:
                                after_sig = self._observable_node_text_signature(after_node)
                                # Exit immediately if the toolkit exposes bullet/value length change.
                                if after_sig != before_sig and (after_sig[0] > 0 or after_sig[1] > 0):
                                    break
                        except (OSError, RuntimeError, CommandError):
                            has_tree = False
                    # When the accessibility tree strictly redacts password text to "", wait up to
                    # the bounded delivery floor so async EDT/AppKit/Win32 paste handlers read it.
                    if elapsed >= self._PASSWORD_PASTE_FLOOR_S:
                        break
        finally:
            try:
                self.driver.execute("clipboard.set", {"text": ""})
            except (OSError, RuntimeError):
                pass

    def focus_element(self, params):
        node, _current, sem = self._activate_for_focus(params)
        time.sleep(0.1)
        after_tree = self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        focused = after_node.get("properties", {}).get("focused") if after_node else None
        result = {"focused": focused, "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if sem is not None:
            result["method"] = sem.get("method")
        return result

    def set_element_value(self, params):
        node, current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
        if node.get("role") == "slider" or node.get("properties", {}).get("adjustable"):
            num = parse_numeric_value(params["value"])
            if num is None:
                raise CommandError("invalid_arguments", "Slider value must be numeric or percentage.")
            adj_params = {k: params[k] for k in ("ref", "id", "snapshot_id", "selector", "index") if k in params}
            if "snapshot_id" in adj_params:
                adj_params["snapshot_id"] = current["snapshot_id"]
            adj_params["value"] = num
            return self.adjust_element(adj_params, resolved=(node, current))
        replace = params.get("replace", True)
        text = str(params["value"])
        is_password = bool(node.get("properties", {}).get("password"))
        verified_replace = getattr(self.driver, "replace_text", None)
        res = None
        self._last_verified_desktop_tree = None
        reused_desktop_tree = None
        if replace and callable(verified_replace):
            state = self._classify_target_state(node, current)
            self._raise_for_node_state(node, state, current)
            self.check_live()
            self.snapshot = None
            self.history.expire_refs()
            try:
                res = verified_replace({"text": text}, target=node)
            finally:
                self._mark_ui_transition()
        else:
            node, _current, _sem = self._activate_for_focus(params, resolved=(node, current))
            time.sleep(0.1)
            insert_params = {"text": text, "replace": replace}
            if node.get("resource_id") and getattr(self.driver, "accepts_text_target", False):
                insert_params["_target_resource_id"] = node["resource_id"]
            if getattr(self.driver, "accepts_text_target_bounds", False) and isinstance(node.get("bounds"), dict):
                insert_params["_target_bounds"] = dict(node["bounds"])
            if is_password:
                insert_params["_sensitive"] = True
            elif (
                self._desktop_text_mode("text.insert", insert_params)
                and _is_editable_node(node)
                and (node.get("properties") or {}).get("focused") is True
            ):
                bv = self._field_value(node)
                if bv is not None and len(bv) < self.TEXT_READBACK_LIMIT:
                    insert_params["_before_field"] = (node["id"], bv)
                    insert_params["_node_id"] = node["id"]
            paste_consumed = False
            try:
                res = self.dispatch("text.insert", insert_params)
                if isinstance(res, dict):
                    paste_consumed = bool(res.pop("_paste_consumed", False))
            finally:
                if is_password:
                    self._clear_password_clipboard_after_paste(node, text, paste_consumed=paste_consumed)
            reused_desktop_tree = self._last_verified_desktop_tree
            self._last_verified_desktop_tree = None
        after_tree = reused_desktop_tree if isinstance(reused_desktop_tree, dict) else self.observe_live_tree()
        after_node = next((n for n in after_tree["nodes"] if n.get("id") == node["id"]), None)
        if after_node is None and "selector" in params:
            # Positional ids can shift after the edit (macOS report D14): find the control again.
            base_sel = {k: v for k, v in params["selector"].items() if k not in ("properties", "text", "value")}
            matched = self._select_matches(after_tree, base_sel)[0] if base_sel else []
            index = params.get("index", base_sel.get("index"))
            if index is not None and index < len(matched):
                after_node = matched[index]
            elif len(matched) == 1:
                after_node = matched[0]
        result = {"applied": True, "node": after_node, "snapshot_id": after_tree["snapshot_id"]}
        if is_password or after_node is None:
            result["value_verification"] = "unverified"
            return result
        if not text and isinstance(res, dict) and res.get("verified") is True:
            result["value_verification"] = "verified"
            return result
        shown = after_node.get("value") if after_node.get("value") is not None else after_node.get("text")
        before_shown = node.get("value") if node.get("value") is not None else node.get("text")
        if not isinstance(shown, str) or (not shown and not text):
            result["value_verification"] = "unverified"
        elif shown.replace("\r\n", "\n") == (text if replace else (before_shown or "") + text) or (
                replace and shown.strip() == text.strip()):
            result["value_verification"] = "verified"
        elif shown == before_shown:
            # Nothing changed: the control did not take the value (a Win32 combo kept "10", Windows report D6).
            result["applied"] = False
            result["value_verification"] = "unchanged"
            result["value"] = shown[:self.TEXT_READBACK_LIMIT]
        else:
            result["value_verification"] = "different"
            result["value"] = shown[:self.TEXT_READBACK_LIMIT]
        return result

    def _scoped_text(self, name, params):
        verified_replace = getattr(self.driver, "replace_text", None)
        if name == "text.replace" and callable(verified_replace):
            if ("id" in params) != ("snapshot_id" in params):
                raise CommandError("invalid_arguments", "Provide both id and snapshot_id for the replacement target.")
            try:
                node, _current = self._resolve_target_node(params, require_actionable=False, _for_action=True)
            except CommandError as err:
                raise CommandError(err.code, "The replacement target could not be resolved.", err.status) from None
            self.check_live()
            self.snapshot = None
            self.history.expire_refs()
            try:
                return verified_replace(params, target=node)
            finally:
                self._mark_ui_transition()
        node, _current, _sem = self._activate_for_focus(params)
        time.sleep(0.18)
        if params.get("verify_focus"):
            tree = self.observe_live_tree()
            refreshed = next((n for n in tree["nodes"] if n.get("id") == node["id"]), None)
            if refreshed is None:
                raise CommandError("element_not_actionable", "Target element disappeared before focus could be verified.", 422,
                                   details={"element_id": node["id"], "reason": "target_missing"})
            if refreshed.get("properties", {}).get("focused") is False:
                raise CommandError("element_not_actionable", "Target element did not accept focus.", 422,
                                   details={"element_id": node["id"], "reason": "not_focused"})
        clean = {k: v for k, v in params.items() if k not in ("selector", "id", "snapshot_id", "ref", "index", "verify_focus")}
        if node.get("resource_id") and getattr(self.driver, "accepts_text_target", False):
            clean["_target_resource_id"] = node["resource_id"]
        if getattr(self.driver, "accepts_text_target_bounds", False) and isinstance(node.get("bounds"), dict):
            clean["_target_bounds"] = dict(node["bounds"])
        is_password = bool(node.get("properties", {}).get("password"))
        pasted_text = str(clean.get("text", "")) if name in ("text.insert", "text.replace") else ""
        if is_password and (pasted_text or name == "text.clear"):
            # A clear aimed at a password field is secure entry too: x86Sim clears it natively (#130).
            clean["_sensitive"] = True
        text_mode = None if is_password else self._desktop_text_mode(name, params)
        before_field = None
        if text_mode and _is_editable_node(node):
            before_value = self._field_value(node)
            before_field = (node["id"], before_value) if before_value is not None else None
        self.snapshot = None
        self.history.expire_refs()
        paste_consumed = False
        try:
            res = self.driver.execute(name, clean)
            if isinstance(res, dict):
                paste_consumed = bool(res.pop("_paste_consumed", False))
        finally:
            self._mark_ui_transition()
            if is_password:
                self._clear_password_clipboard_after_paste(node, pasted_text, paste_consumed=paste_consumed)
        if is_password and self._desktop_text_mode(name, params):
            res = {**(res or {}), "text_verification": "unverified"}
        elif text_mode:
            res = self._verify_desktop_text(text_mode, params, res, before_field, node_id=node.get("id"))
        return res

    # Desktop text read-back (#92). The desktop driver clears and replaces with the platform select-all chord,
    # which some controls bind differently (the X11 Tk Entry moves the caret instead). The field is read back
    # from the accessibility tree so a clear or replace that left old text fails instead of reporting success.
    TEXT_READBACK_LIMIT = 2000
    TEXT_READBACK_TIMEOUT_S = 1.0

    def _desktop_text_mode(self, name, params):
        if getattr(self.session, "target", None) not in ("linux", "windows", "macos"):
            return None
        if params.get("verify_text", True) is False or params.get("_sensitive"):
            return None
        if name == "text.clear":
            return "clear"
        if name == "text.replace" or (name == "text.insert" and params.get("replace")):
            return "replace" if str(params.get("text", "")) else "clear"
        return None

    @staticmethod
    def _field_value(node):
        value = node.get("value")
        if value is None:
            value = node.get("text")
        return value if isinstance(value, str) else None

    def _read_field(self, node_id=None):
        """The target (or focused) editable field as (id, value), or None when it cannot be read back.

        Password fields, values at the tree's read limit and trees without a focused editable answer None.
        """
        self._last_verified_desktop_tree = None
        try:
            tree = self.capture_tree(force_refresh=True, _record_history=False)
        except (CommandError, RuntimeError, OSError, ValueError, subprocess.SubprocessError):
            return None
        self._last_verified_desktop_tree = tree
        nodes = tree.get("nodes") or []
        node = next((n for n in nodes if node_id is not None and n.get("id") == node_id), None)
        if node is None or not _is_editable_node(node):
            editable = [n for n in nodes if _is_editable_node(n)]
            focused_id = tree.get("focused_element_id")
            node = (next((n for n in editable if focused_id is not None and n.get("id") == focused_id), None)
                    or next((n for n in editable if (n.get("properties") or {}).get("focused")), None))
        if node is None or (node.get("properties") or {}).get("password"):
            return None
        value = self._field_value(node)
        if value is None or len(value) >= self.TEXT_READBACK_LIMIT:
            return None
        return node.get("id"), value

    def _await_field(self, node_id, done):
        deadline = time.monotonic() + self.TEXT_READBACK_TIMEOUT_S
        while True:
            field = self._read_field(node_id)
            if field is None or done(field[1]) or time.monotonic() >= deadline:
                return field
            time.sleep(0.15)

    def _clear_by_line_selection(self, value):
        """Select the whole value without the select-all chord, then delete it."""
        mac = getattr(self.session, "target", None) == "macos"
        if mac:
            steps = (["meta", "up"], ["meta", "shift", "down"])
        elif "\n" in value or "\r" in value:
            steps = (["ctrl", "home"], ["ctrl", "shift", "end"])
        else:
            steps = (["home"], ["shift", "end"])
        for keys in (*steps, ["backspace"]):
            self.driver.execute("keyboard.press", {"keys": keys})
        time.sleep(0.1)

    def _verify_desktop_text(self, mode, params, result, before_field, node_id=None):
        result = dict(result or {})
        expected = "" if mode == "clear" else str(params.get("text", ""))

        def matches(value):
            value = value.replace("\r\n", "\n").replace("\r", "\n")
            return value == expected or ("\n" in expected and value == expected.replace("\n", ""))

        node_id = node_id if node_id is not None else (before_field[0] if before_field else None)
        before = before_field[1] if before_field else None
        after = self._await_field(node_id, matches)
        if after is None:
            result["text_verification"] = "unverified"
            return result
        node_id, value = after
        if mode == "clear" and value == "":
            # A field that read empty before may be one whose value the platform does not expose.
            result["text_verification"] = "verified" if before else "unverified"
            return result
        if mode == "replace" and matches(value):
            result["text_verification"] = "verified"
            return result
        if mode == "replace" and value == "" and not before:
            result["text_verification"] = "unverified"
            return result
        # The select-all chord did not select the old text: it is still there (clear), or the new text was
        # inserted next to it (replace). Select it by line instead and retry once.
        if mode == "clear" or (expected and expected in value):
            self._clear_by_line_selection(value)
            if mode == "replace":
                self.driver.execute("text.insert", {"text": expected})
            retry = self._await_field(node_id, matches)
            if retry is not None and (matches(retry[1]) if mode == "replace" else retry[1] == ""):
                result["text_verification"] = "verified"
                result["text_fallback"] = "line_selection"
                return result
            if retry is not None:
                value = retry[1]
        if mode == "clear":
            reason, message = "not_cleared", "The field still holds text after the clear."
        elif before is not None and value == before:
            reason, message = "unchanged", "The field did not change; the replacement text reached no field."
        else:
            reason, message = "different", (
                "The field does not hold the replacement text. Pass verify_text: false for a field that reformats its input.")
        raise CommandError(
            "text_mismatch", message, 409,
            details={"requested": expected[:256], "field_value": value[:256], "field": str(node_id)[:256],
                     "method": "desktop", "reason": reason},
            retryable=False,
        )

    def perform_element_action(self, params):
        action = params["action"]
        args = params.get("args", {})
        target = {k: params[k] for k in ("id", "snapshot_id", "ref", "selector", "index") if k in params}
        if action == "click":
            force_sem = str(args.get("method") or "").lower() in ("action", "atspi", "semantic", "jab")
            return self.click_element(target, force_semantic=force_sem)
        if action == "long_click":
            return self.click_element({**target, "hold_ms": args.get("duration_ms", 800)})
        if action == "toggle":
            return self.toggle_element({**target, **({"target_state": args["target_state"]} if "target_state" in args else {})})
        if action == "focus":
            return self.focus_element(target)
        if action in ("increment", "decrement"):
            return self.adjust_element({**target, "direction": action, "steps": args.get("steps", 1)})
        if action == "set_value":
            return self.set_element_value({**target, "value": str(args.get("value", ""))})
        if action == "clear":
            return self._scoped_text("text.clear", target)
        if action in ("scroll_forward", "scroll_backward"):
            direction = "down" if action == "scroll_forward" else "up"
            return self.scroll_element({**target, "direction": direction})
        if action == "dismiss":
            return self.handle_alert("alert.dismiss", {})
        raise CommandError("unsupported_capability", f"Semantic action '{action}' is not supported.", 422,
                           details={"action": action})

    def _uses_wheel_scroll(self):
        return (
            getattr(self.session, "target", None) in ("macos", "windows", "linux")
            and "pointer.scroll" in self.capabilities()
        )

    def _drag_params(self, params):
        """Leaves out the `steps` hint for a driver that interpolates gestures itself (x86sim refuses it)."""
        if getattr(self.driver, "controls_gesture_interpolation", False) is True:
            return {key: value for key, value in params.items() if key != "steps"}
        return params

    def _scroll_inside_bounds(self, bounds, direction, distance=0.65, duration_ms=400, *, target_point=None):
        width, height = self.session.size
        left = max(0, bounds["x"])
        top = max(0, bounds["y"])
        right = min(width - 1, bounds["x"] + bounds["width"] - 1)
        bottom = min(height - 1, bounds["y"] + bounds["height"] - 1)
        bw, bh = max(1, right - left), max(1, bottom - top)
        cx, cy = (left + right) // 2, (top + bottom) // 2
        pad_x = min(max(8, int(bw * 0.15)), bw // 3)
        pad_y = min(max(8, int(bh * 0.15)), bh // 3)
        if target_point is not None:
            tx, ty = target_point
            if direction in ("down", "up") and left <= tx <= right:
                cx = max(left + pad_x, min(right - pad_x, int(tx)))
            elif direction in ("left", "right") and top <= ty <= bottom:
                cy = max(top + pad_y, min(bottom - pad_y, int(ty)))
        span_x = max(10, int((bw - 2 * pad_x) * distance))
        span_y = max(10, int((bh - 2 * pad_y) * distance))
        if direction == "down":
            start_x, start_y = cx, min(bottom - pad_y, cy + span_y // 2)
            end_x, end_y = cx, max(top + pad_y, cy - span_y // 2)
        elif direction == "up":
            start_x, start_y = cx, max(top + pad_y, cy - span_y // 2)
            end_x, end_y = cx, min(bottom - pad_y, cy + span_y // 2)
        elif direction == "right":
            start_x, start_y = min(right - pad_x, cx + span_x // 2), cy
            end_x, end_y = max(left + pad_x, cx - span_x // 2), cy
        else:  # left
            start_x, start_y = max(left + pad_x, cx - span_x // 2), cy
            end_x, end_y = min(right - pad_x, cx + span_x // 2), cy
        self.check_live()
        if self._uses_wheel_scroll():
            ticks = max(3, min(30, round(distance * 15)))
            scroll_params = {"x": cx, "y": cy}
            if direction == "down":
                scroll_params["dy"] = ticks
            elif direction == "up":
                scroll_params["dy"] = -ticks
            elif direction == "right":
                scroll_params["dx"] = ticks
            else:
                scroll_params["dx"] = -ticks
            self.dispatch("pointer.scroll", scroll_params)
            return {
                "method": "wheel",
                "point": [cx, cy],
                "dx": scroll_params.get("dx", 0),
                "dy": scroll_params.get("dy", 0),
                "start": [start_x, start_y],
                "end": [end_x, end_y],
            }
        if getattr(self.driver, "controls_gesture_interpolation", False) is True:
            # A held drag would pick an item up instead of scrolling the list.
            self.dispatch("pointer.swipe", {
                "x": start_x, "y": start_y, "end_x": end_x, "end_y": end_y, "duration_ms": duration_ms,
            })
            return {"method": "swipe", "start": [start_x, start_y], "end": [end_x, end_y]}
        self.dispatch("pointer.drag", {
            "x": start_x, "y": start_y, "end_x": end_x, "end_y": end_y,
            "duration_ms": duration_ms, "steps": 30,
        })
        return {"method": "drag", "start": [start_x, start_y], "end": [end_x, end_y]}

    def scroll_element(self, params):
        if "id" in params or "selector" in params or "ref" in params:
            node, current = self._resolve_target_node(params, require_actionable=False)
            bounds = self._effective_scroll_bounds(current, node, node)
            if not node.get("bounds"):
                raise CommandError("element_not_actionable", "Scroll container has no visible bounds.", 422)
        else:
            w, h = self.session.size
            bounds = {"x": 0, "y": 0, "width": w, "height": h}
            node = None
        move = self._scroll_inside_bounds(
            bounds, params["direction"],
            distance=params.get("distance", 0.65),
            duration_ms=params.get("duration_ms", 400),
        )
        return {"direction": params["direction"], "container_id": node["id"] if node else None, **move}

    def _pick_scroll_container(self, snapshot, container_selector=None, target_node=None):
        nodes = snapshot["nodes"]
        by_id, children_by_id = build_index(nodes)
        if container_selector:
            matched = [n for n in nodes if match_node(n, container_selector, by_id, children_by_id) and n.get("bounds")]
            if matched:
                return matched[0]
        if target_node:
            cur = target_node.get("parent_id")
            seen = set()
            web_fallback = None
            while cur and cur not in seen:
                seen.add(cur)
                anc = by_id.get(cur)
                if not anc:
                    break
                role = anc.get("role")
                if (anc.get("properties", {}).get("scrollable") or role in ("scrollarea", "list")) and anc.get("bounds"):
                    return anc
                if web_fallback is None and role in ("webarea", "webview") and anc.get("bounds"):
                    web_fallback = anc
                cur = anc.get("parent_id")
            if web_fallback is not None:
                return web_fallback
        # Prefer the largest visible scrollable container (outermost screen scroller, not an inner calendar/card).
        scrollables = [
            n for n in nodes
            if (n.get("properties", {}).get("scrollable") or n.get("role") in ("scrollarea", "list", "webarea", "webview"))
            and n.get("visible") and n.get("bounds") and not n.get("occluded")
        ]
        if scrollables:
            return max(scrollables, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        # If a modal sheet/dialog is active, scroll within it rather than full screen.
        modals = [n for n in nodes if n.get("role") in ("sheet", "dialog", "popover") and n.get("bounds")]
        if modals:
            return max(modals, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        # On desktop, fall back to the active window bounds rather than scrolling empty desktop outside it.
        windows = [n for n in nodes if n.get("role") == "window" and n.get("visible") and n.get("bounds")]
        if windows:
            return max(windows, key=lambda n: n["bounds"]["width"] * n["bounds"]["height"])
        return None

    def _effective_scroll_bounds(self, snapshot, container=None, target_node=None):
        width, height = self.session.size
        screen_rect = {"x": 0, "y": 0, "width": width, "height": height}
        if not container or not container.get("bounds"):
            return screen_rect
        bounds = dict(container["bounds"])
        # Clip scroll containers (such as full-document AXWebArea) to their enclosing window bounds
        # so wheel/drag events always land inside the visible window.
        by_id, _ = build_index(snapshot["nodes"])
        cur = container.get("parent_id")
        seen = set()
        while cur and cur not in seen:
            seen.add(cur)
            anc = by_id.get(cur)
            if not anc:
                break
            if anc.get("role") in ("window", "scrollarea", "sheet", "dialog", "popover") and anc.get("bounds"):
                ab = anc["bounds"]
                x1 = max(bounds["x"], ab["x"])
                y1 = max(bounds["y"], ab["y"])
                x2 = min(bounds["x"] + bounds["width"], ab["x"] + ab["width"])
                y2 = min(bounds["y"] + bounds["height"], ab["y"] + ab["height"])
                if x2 > x1 and y2 > y1:
                    bounds = {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}
            cur = anc.get("parent_id")
        return bounds

    @staticmethod
    def _tree_signature(snapshot):
        return hashlib.sha1(json.dumps(
            [(n.get("role"), n.get("label") or n.get("text") or n.get("name"),
              n.get("bounds"), n.get("raw_bounds"))
             for n in snapshot["nodes"]
             if n.get("visible") or n.get("raw_bounds") or n.get("bounds")],
            ensure_ascii=False,
        ).encode("utf-8")).hexdigest()

    def scroll_into_view(self, params):
        selector = params["selector"]
        container_selector = params.get("container_selector")
        direction = params.get("direction", "auto")
        max_scrolls = params.get("max_scrolls", 12)
        step_distance = params.get("step_distance", 0.65)
        width, height = self.session.size
        scrolls = 0
        reversed_once = False
        cur_dir = "down" if direction == "auto" else direction
        snapshot = None

        while True:
            self.check_live()
            if snapshot is None:
                snapshot = self.observe_live_tree(include_hidden=True)
            matched, by_id, _ = self._select_matches(snapshot, selector)
            actionable = [n for n in matched if self._is_comfortably_in_view(n, by_id)]
            if actionable:
                return {
                    "found": True,
                    "scrolls": scrolls,
                    "node": actionable[0],
                    "nodes": actionable,
                    "snapshot_id": snapshot["snapshot_id"],
                }
            if scrolls >= max_scrolls:
                fallback = [n for n in matched if self._is_node_actionable_in_tree(n, by_id)]
                if fallback:
                    return {
                        "found": True,
                        "scrolls": scrolls,
                        "node": fallback[0],
                        "nodes": fallback,
                        "snapshot_id": snapshot["snapshot_id"],
                    }
                raise CommandError(
                    "element_not_found",
                    "Target element could not be scrolled into view within budget.",
                    404,
                    details={"selector": selector, "scrolls": scrolls, "snapshot_id": snapshot["snapshot_id"],
                             "matched_hidden": len(matched)},
                )
            target_hint = matched[0] if matched else None
            container = self._pick_scroll_container(snapshot, container_selector, target_hint)
            bounds = self._effective_scroll_bounds(snapshot, container, target_hint)
            v_left = max(0, bounds["x"])
            v_top = max(0, bounds["y"])
            v_right = min(width, bounds["x"] + bounds["width"])
            v_bottom = min(height, bounds["y"] + bounds["height"])
            target_point = None
            # If the node exists offscreen or partially clipped with raw_bounds or bounds, infer exact direction and alignment!
            rb = (target_hint.get("raw_bounds") or target_hint.get("bounds")) if target_hint else None
            if isinstance(rb, dict) and rb.get("width", 0) > 0 and rb.get("height", 0) > 0:
                target_point = (rb["x"] + rb["width"] // 2, rb["y"] + rb["height"] // 2)
                if direction == "auto" and not reversed_once:
                    if rb["y"] + rb["height"] <= v_top or (rb["y"] < v_top and rb["y"] + rb["height"] < v_bottom):
                        cur_dir = "up"
                    elif rb["y"] >= v_bottom or (rb["y"] + rb["height"] > v_bottom and rb["y"] > v_top):
                        cur_dir = "down"
                    elif rb["x"] + rb["width"] <= v_left or (rb["x"] < v_left and rb["x"] + rb["width"] < v_right):
                        cur_dir = "left"
                    elif rb["x"] >= v_right or (rb["x"] + rb["width"] > v_right and rb["x"] > v_left):
                        cur_dir = "right"

            sig_before = self._tree_signature(snapshot)
            self._scroll_inside_bounds(
                bounds, cur_dir, distance=step_distance, duration_ms=350, target_point=target_point,
            )
            scrolls += 1
            time.sleep(0.18 if self._uses_wheel_scroll() else 0.15)
            after_snap = self.observe_live_tree(include_hidden=True)
            matched_after, by_id_after, _ = self._select_matches(after_snap, selector)
            actionable_after = [n for n in matched_after if self._is_comfortably_in_view(n, by_id_after)]
            if actionable_after:
                return {"found": True, "scrolls": scrolls, "node": actionable_after[0],
                        "nodes": actionable_after, "snapshot_id": after_snap["snapshot_id"]}
            sig_after = self._tree_signature(after_snap)
            if sig_after == sig_before and self._uses_wheel_scroll():
                time.sleep(0.15)
                after_snap = self.observe_live_tree(include_hidden=True)
                matched_after, by_id_after, _ = self._select_matches(after_snap, selector)
                actionable_after = [n for n in matched_after if self._is_comfortably_in_view(n, by_id_after)]
                if actionable_after:
                    return {"found": True, "scrolls": scrolls, "node": actionable_after[0],
                            "nodes": actionable_after, "snapshot_id": after_snap["snapshot_id"]}
                sig_after = self._tree_signature(after_snap)
            snapshot = after_snap
            if sig_after == sig_before:
                fallback = [n for n in matched_after if self._is_node_actionable_in_tree(n, by_id_after)]
                if fallback:
                    return {"found": True, "scrolls": scrolls, "node": fallback[0],
                            "nodes": fallback, "snapshot_id": after_snap["snapshot_id"]}
                if direction == "auto" and not reversed_once:
                    cur_dir = {"down": "up", "up": "down", "right": "left", "left": "right"}[cur_dir]
                    reversed_once = True
                else:
                    raise CommandError(
                        "element_not_found",
                        "Reached scroll boundary without locating target element.",
                        404,
                        details={"selector": selector, "scrolls": scrolls, "reached_boundary": True,
                                 "snapshot_id": after_snap["snapshot_id"]},
                    )

    def scroll_to_boundary(self, name, params):
        axis = params.get("direction", "vertical")
        scroll_dir = ("up" if name == "element.scroll_to_start" else "down") if axis == "vertical" else (
            "left" if name == "element.scroll_to_start" else "right"
        )
        max_scrolls = params.get("max_scrolls", 15)
        width, height = self.session.size
        if "ref" in params or "id" in params or "selector" in params:
            node, snap = self._resolve_target_node(params, require_actionable=False)
            bounds = self._effective_scroll_bounds(snap, node, node)
        else:
            snap = self.observe_live_tree()
            container = self._pick_scroll_container(snap)
            bounds = self._effective_scroll_bounds(snap, container)
        scrolls = 0
        reached = False
        before_sig = self._tree_signature(snap)
        for _ in range(max_scrolls):
            self.check_live()
            self._scroll_inside_bounds(bounds, scroll_dir, distance=0.75, duration_ms=300)
            scrolls += 1
            time.sleep(0.15 if self._uses_wheel_scroll() else 0.12)
            after_sig = self._tree_signature(self.observe_live_tree())
            if after_sig == before_sig:
                reached = True
                break
            before_sig = after_sig
        return {"direction": scroll_dir, "scrolls": scrolls, "reached_boundary": reached}

    def drag_element(self, params):
        # Validate both refs before live observation so resolving source never invalidates target_ref/id.
        saved_snapshot = self.snapshot
        node, src_snap = self._resolve_target_node(params, require_actionable=True)
        sx, sy, _ = self._clipped_center(node, src_snap)
        width, height = self.session.size
        if "target_selector" in params or "target_id" in params or "target_ref" in params:
            if "target_ref" in params:
                t_params = {"ref": params["target_ref"]}
            elif "target_selector" in params:
                t_params = {"selector": params["target_selector"]}
            else:
                base_snap_id = (
                    params.get("snapshot_id")
                    or (saved_snapshot["snapshot_id"] if isinstance(saved_snapshot, dict) else src_snap["snapshot_id"])
                )
                if isinstance(saved_snapshot, dict) and base_snap_id == saved_snapshot.get("snapshot_id"):
                    self.snapshot = saved_snapshot
                t_params = {"id": params["target_id"], "snapshot_id": base_snap_id}
            target_node, tgt_snap = self._resolve_target_node(t_params, require_actionable=True)
            ex, ey, _ = self._clipped_center(target_node, tgt_snap)
        elif "end_x" in params:
            ex, ey = params["end_x"], params["end_y"]
        else:
            ex = max(0, min(width - 1, sx + params.get("dx", 0)))
            ey = max(0, min(height - 1, sy + params.get("dy", 0)))
        drag_params = {
            "x": sx, "y": sy, "end_x": ex, "end_y": ey,
            "duration_ms": params.get("duration_ms", 500),
            "steps": params.get("steps", 40),
        }
        if "hold_ms" in params:
            drag_params["hold_ms"] = params["hold_ms"]
        return self.dispatch("pointer.drag", self._drag_params(drag_params))

    @staticmethod
    def _rect_contains_point(rect, x, y, *, pad=0):
        if not isinstance(rect, dict):
            return False
        rx, ry = rect.get("x", 0), rect.get("y", 0)
        rw, rh = rect.get("width", 0), rect.get("height", 0)
        if rw <= 0 or rh <= 0:
            return False
        return (rx - pad) <= x <= (rx + rw + pad) and (ry - pad) <= y <= (ry + rh + pad)

    @staticmethod
    def _is_fullscreen_backdrop(rect, w, h):
        if not isinstance(rect, dict) or w <= 0 or h <= 0:
            return False
        return rect.get("width", 0) >= int(w * 0.92) and rect.get("height", 0) >= int(h * 0.92)

    def _compute_safe_outside_tap_point(self, surface_bounds, scope_nodes):
        """Choose an outside-tap coordinate in the dimmed backdrop that avoids all modal content and iOS system chrome."""
        w, h = self.session.size
        if not surface_bounds or w <= 0 or h <= 0:
            return None

        # Collect forbidden rects for all visible non-backdrop modal/content nodes.
        forbidden = []
        if not self._is_fullscreen_backdrop(surface_bounds, w, h):
            forbidden.append(surface_bounds)
        content_roles = {
            "button", "menuitem", "listitem", "cell", "text", "statictext", "heading",
            "textbox", "image", "switch", "checkbox", "radio", "slider", "tab", "link",
            "alert", "dialog", "popover", "sheet", "scrollarea", "list",
        }
        for n in scope_nodes:
            if not n.get("visible", True):
                continue
            b = n.get("bounds")
            if not isinstance(b, dict) or b.get("width", 0) <= 0 or b.get("height", 0) <= 0:
                continue
            if self._is_fullscreen_backdrop(b, w, h):
                continue
            lbl_low = unified_label(n.get("label"), n.get("name"), n.get("text")).strip().lower()
            if lbl_low in ("dismiss popup", "popoverdismissregion"):
                continue
            if n.get("role") in content_roles or n.get("properties", {}).get("clickable"):
                forbidden.append(b)

        def _is_safe(px, py):
            if not (8 <= px <= w - 8 and 8 <= py <= h - 8):
                return False
            return not any(self._rect_contains_point(r, px, py, pad=12) for r in forbidden)

        is_ios = getattr(self.session, "target", None) == "ios"
        safe_top = (68 if h >= 700 else 28) if is_ios else 16
        safe_bottom = h - (36 if is_ios and h >= 700 else 16)

        bx, by = surface_bounds["x"], surface_bounds["y"]
        bw, bh = surface_bounds["width"], surface_bounds["height"]
        candidates = []

        # 1. Above the modal surface: prefer the upper dimmed backdrop (safely below iOS Dynamic Island/status bar,
        #    well above where an expanded UIActivityViewController/sheet places its action rows).
        if by > safe_top + 12:
            preferred_y = min(by - 24, max(safe_top + 16, int(h * 0.11)))
            y_options = [preferred_y, safe_top + 14, max(safe_top + 8, by - 32)]
            x_options = [w // 2, max(24, int(w * 0.15)), min(w - 24, int(w * 0.85))]
            for cy in y_options:
                if safe_top <= cy < by:
                    for cx in x_options:
                        candidates.append((cx, cy))

        # 2. Left of the modal surface (e.g. iPad popovers).
        if bx > 40:
            for cx in (max(16, min(bx - 24, int(w * 0.08))), max(16, bx // 2)):
                for cy in (max(safe_top + 16, h // 2), max(safe_top + 16, int(h * 0.25))):
                    candidates.append((cx, cy))

        # 3. Right of the modal surface.
        if bx + bw < w - 40:
            right_edge = bx + bw
            for cx in (min(w - 16, max(right_edge + 24, int(w * 0.92))), min(w - 16, (right_edge + w) // 2)):
                for cy in (max(safe_top + 16, h // 2), max(safe_top + 16, int(h * 0.25))):
                    candidates.append((cx, cy))

        # 4. Below the modal surface.
        if by + bh < safe_bottom - 24:
            bottom_edge = by + bh
            for cy in (min(safe_bottom - 8, bottom_edge + 28), min(safe_bottom - 8, (bottom_edge + safe_bottom) // 2)):
                candidates.append((w // 2, cy))

        for cx, cy in candidates:
            if _is_safe(cx, cy):
                return {"x": int(cx), "y": int(cy)}
        return None

    def _inspect_alert(self):
        snapshot = self.observe_live_tree(scope="all")
        nodes = snapshot["nodes"]
        windows = snapshot.get("windows", [])
        by_id, children_by_id = self._snapshot_index(snapshot)
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")

        def _role(n):
            # AT-SPI trees keep native role names ("label", "push button"); compare canonical ones. A name that
            # is already canonical stays (UI Automation's static "text" is not the AT-SPI "text" entry).
            role = n.get("role")
            if not desktop or role in ("text", "heading", "button", "menuitem", "alert", "dialog", "sheet", "popover"):
                return role
            return normalize_desktop_role(role)

        desktop_target = getattr(self.session, "target", None) in ("linux", "windows", "macos")

        def _is_modal_node(n):
            return (
                (_role(n) in ("alert", "popover", "sheet", "dialog")
                 or n.get("properties", {}).get("modal") is True
                 # macOS names system prompt windows (UserNotificationCenter) "alert".
                 or (desktop_target and _role(n) == "window"
                     and str(n.get("label") or n.get("name") or "").strip().lower() == "alert"))
                and not n.get("occluded")
            )

        modal_nodes = [n for n in nodes if _is_modal_node(n)]
        modal_win = next((w for w in reversed(windows) if w.get("modal")), None)
        modal_node = None
        if modal_nodes:
            # Prefer the outermost modal node in the top-most modal window so inner sub-containers
            # (like iOS 26 UIActivityViewController's lower section) do not hide header Close buttons
            # or under-report the full modal bounding box.
            target_win_id = modal_nodes[-1].get("window_id")
            same_win = [n for n in modal_nodes if n.get("window_id") == target_win_id]
            same_win_ids = {n["id"] for n in same_win}
            outermost = []
            for cand in same_win:
                cur_p = cand.get("parent_id")
                has_modal_anc = False
                seen_anc = set()
                while cur_p and cur_p not in seen_anc:
                    seen_anc.add(cur_p)
                    if cur_p in same_win_ids:
                        has_modal_anc = True
                        break
                    pnode = by_id.get(cur_p)
                    cur_p = pnode.get("parent_id") if pnode else None
                if not has_modal_anc:
                    outermost.append(cand)
            modal_node = outermost[-1] if outermost else same_win[-1]

        inferred_dialog = False
        w, h = self.session.size
        if not modal_node and not modal_win and getattr(self.session, "target", None) == "android":
            modal_node = self._android_alert_dialog_root(nodes, by_id)
            inferred_dialog = modal_node is not None
        # A floating root means a dialog over a phone screen. On a desktop every window that is not maximized
        # floats, so the Settings window was reported as a dialog (macOS report D10). Desktop modals are marked
        # by role or `properties.modal` instead.
        desktop = getattr(self.session, "target", None) in ("linux", "windows", "macos")
        if not modal_node and not modal_win and nodes and w > 0 and h > 0 and not desktop:
            root_b = nodes[0].get("bounds")
            if (
                root_b and root_b["x"] >= 20 and root_b["y"] >= 40
                and root_b["width"] <= int(w * 0.92) and root_b["height"] <= int(h * 0.85)
                and any(n.get("role") == "button" or n.get("properties", {}).get("clickable") for n in nodes)
            ):
                modal_node = nodes[0]
                inferred_dialog = True
        if not modal_node and not modal_win:
            return {"present": False, "snapshot_id": snapshot["snapshot_id"]}

        # Collect scope_nodes from modal_node descendants plus any visible non-occluded nodes
        # in active remote/modal windows (e.g. UIActivityViewController's remote share host).
        scope_nodes = []
        seen_scope = set()
        if modal_node:
            queue = deque([modal_node])
            while queue:
                cur = queue.popleft()
                if cur["id"] in seen_scope:
                    continue
                seen_scope.add(cur["id"])
                scope_nodes.append(cur)
                queue.extend(children_by_id.get(cur["id"], ()))
            remote_modal_win_ids = {
                win["id"] for win in windows
                if (win.get("is_remote") or win.get("modal")) and str(win.get("id", "")).startswith("ios:win:")
            }
            if remote_modal_win_ids:
                for n in nodes:
                    if n["id"] not in seen_scope and n.get("window_id") in remote_modal_win_ids and not n.get("occluded"):
                        seen_scope.add(n["id"])
                        scope_nodes.append(n)
        else:
            scope_nodes = [n for n in nodes if not n.get("occluded")]

        def _button_label(node):
            lbl = unified_label(node.get("label"), node.get("name"), node.get("text"))
            if lbl:
                return lbl
            # Derive label from descendant text nodes (e.g. Jetpack Compose Material3 Button { Text("Ok") })
            parts = []
            q = deque(children_by_id.get(node["id"], ()))
            visited = set()
            while q:
                c = q.popleft()
                if c["id"] in visited:
                    continue
                visited.add(c["id"])
                cl = unified_label(c.get("label"), c.get("name"), c.get("text"))
                if cl:
                    parts.append(cl)
                q.extend(children_by_id.get(c["id"], ()))
            return " ".join(parts).strip()

        buttons = []
        seen_btn_labels = set()
        for n in scope_nodes:
            if not (_role(n) in ("button", "menuitem") or n.get("properties", {}).get("clickable")):
                continue
            if not n.get("visible"):
                continue
            lbl = _button_label(n)
            if not lbl:
                continue
            key = (lbl, (n.get("bounds") or {}).get("x"), (n.get("bounds") or {}).get("y"))
            if key in seen_btn_labels:
                continue
            seen_btn_labels.add(key)
            button = {
                "id": n["id"], "label": lbl,
                "enabled": n.get("enabled", True), "bounds": n.get("bounds"),
            }
            if n.get("resource_id") in _ANDROID_DIALOG_BUTTONS:
                button["kind"] = _ANDROID_DIALOG_BUTTONS[n["resource_id"]]
            buttons.append(button)
        btn_label_set = {b["label"] for b in buttons}
        texts = []
        seen_texts = set()
        for n in scope_nodes:
            if _role(n) not in ("text", "statictext", "heading") or not n.get("visible"):
                continue
            txt = unified_label(n.get("label"), n.get("name"), n.get("text"))
            if not txt or txt in btn_label_set or txt in seen_texts:
                continue
            seen_texts.add(txt)
            texts.append(txt)
        kind = ("dialog" if inferred_dialog else (_role(modal_node) if modal_node else None)) or (modal_win.get("type") if modal_win else "alert")
        if not desktop and kind == "group":
            # An iOS presented layer (a UIKit page sheet) is a plain group flagged modal (iOS report D5).
            kind = "sheet"
        if desktop and modal_node and not inferred_dialog:
            # A desktop message box names itself ("Save File") and holds its message in a label.
            own = unified_label(modal_node.get("label"), modal_node.get("name"), modal_node.get("text"))
            if (own and own not in texts and own not in btn_label_set
                    and own.strip().lower() not in ("alert", "dialog", "window")):
                texts.insert(0, own)
        has_cancel = any(b["label"].lower() in ("cancel", "dismiss", "close", "dismiss popup") for b in buttons)

        # Compute union bounds across modal_node, modal_win, and all visible non-backdrop modal content
        # so outside_tap_point never lands inside an expanded or sibling sheet/popover region.
        base_bounds = (modal_node.get("bounds") if modal_node else None) or (modal_win.get("bounds") if modal_win else None)
        union_rects = []
        for candidate_rect in (
            modal_node.get("bounds") if modal_node else None,
            modal_win.get("bounds") if modal_win else None,
        ):
            if isinstance(candidate_rect, dict) and candidate_rect.get("width", 0) > 0 and candidate_rect.get("height", 0) > 0:
                if not self._is_fullscreen_backdrop(candidate_rect, w, h):
                    union_rects.append(candidate_rect)
        for n in scope_nodes:
            if not n.get("visible", True):
                continue
            nb = n.get("bounds")
            if not isinstance(nb, dict) or nb.get("width", 0) <= 0 or nb.get("height", 0) <= 0:
                continue
            if self._is_fullscreen_backdrop(nb, w, h):
                continue
            lbl_low = unified_label(n.get("label"), n.get("name"), n.get("text")).strip().lower()
            if lbl_low in ("dismiss popup", "popoverdismissregion"):
                continue
            if n.get("role") in ("button", "menuitem", "listitem", "cell", "text", "statictext", "heading",
                                 "alert", "dialog", "popover", "sheet") or n.get("properties", {}).get("clickable"):
                union_rects.append(nb)
        if union_rects:
            min_x = min(r["x"] for r in union_rects)
            min_y = min(r["y"] for r in union_rects)
            max_x = max(r["x"] + r["width"] for r in union_rects)
            max_y = max(r["y"] + r["height"] for r in union_rects)
            bounds = {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y}
        else:
            bounds = base_bounds

        outside = self._compute_safe_outside_tap_point(bounds, scope_nodes)
        return {
            "present": True,
            "type": kind,
            "title": texts[0] if texts else (modal_win.get("title") if modal_win else ""),
            # A sheet can hold a whole list (467 rows in Wikipedia's language picker): keep the message bounded.
            "message": " ".join(texts[1:])[:self.ALERT_MESSAGE_LIMIT] if len(texts) > 1 else "",
            "buttons": buttons,
            "has_cancel": has_cancel,
            "modal_cancel": "present" if has_cancel else "absent",
            "dismissible_by_outside_tap": kind in ("popover", "sheet") and outside is not None,
            "outside_tap_point": outside,
            "bounds": bounds,
            "window_id": (modal_node.get("window_id") if modal_node else None) or (modal_win.get("id") if modal_win else None),
            "owner_app": (modal_node.get("owner_app") if modal_node else "") or (modal_win.get("owner_app") if modal_win else ""),
            "snapshot_id": snapshot["snapshot_id"],
        }

    @staticmethod
    def _android_alert_dialog_root(nodes, by_id):
        """The root of an app-drawn Android AlertDialog, or None.

        Android draws an app's AlertDialog in an ordinary application window, so neither the window type nor a
        node role marks it modal. Its layout does: framework button ids android:id/button1..3 next to the
        dialog's title, message or panel ids, in one window. Bottom sheets and in-page buttons use app ids.
        """
        buttons = [n for n in nodes if n.get("resource_id") in _ANDROID_DIALOG_BUTTONS
                   and n.get("visible", True) and not n.get("occluded")]
        if not buttons:
            return None
        window_id = buttons[-1].get("window_id")
        if not any(n.get("window_id") == window_id and str(n.get("resource_id") or "").endswith(_ANDROID_DIALOG_MARKERS)
                   for n in nodes):
            return None
        root, seen = buttons[-1], set()
        while root.get("parent_id") and root["parent_id"] not in seen:
            seen.add(root["parent_id"])
            parent = by_id.get(root["parent_id"])
            if parent is None or parent.get("window_id") != window_id:
                break
            root = parent
        return root

    def handle_alert(self, name, params):
        info = self._inspect_alert()
        if name == "alert.present":
            return info
        if not info["present"]:
            raise CommandError("element_not_found", "No active alert, popover, or modal sheet was found.", 404,
                               details={"snapshot_id": info["snapshot_id"]})
        buttons = info.get("buttons", [])
        chosen = None
        explicit = params.get("label")
        if explicit:
            chosen = next((b for b in buttons if b["label"] == explicit or explicit.lower() in b["label"].lower()), None)
        elif name == "alert.accept":
            for cand in _ACCEPT_LABELS:
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
        elif name == "alert.deny":
            for cand in _DENY_LABELS:
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
        if chosen is None and not explicit and name in ("alert.accept", "alert.deny"):
            # An Android AlertDialog names its buttons in the app's words ("EXIT", "Later"); its framework ids
            # still say which one is positive and which negative.
            kind = "positive" if name == "alert.accept" else "negative"
            chosen = next((b for b in buttons if b.get("kind") == kind and b["enabled"]), None)
        elif name == "alert.dismiss":
            for cand in ("Cancel", "Close", "Dismiss", "Done", "Dismiss popup"):
                chosen = next((b for b in buttons if b["label"].lower() == cand.lower() and b["enabled"]), None)
                if chosen:
                    break
            if chosen is None:
                chosen = next((b for b in buttons if b.get("kind") == "negative" and b["enabled"]), None)
            if chosen is None and info.get("outside_tap_point"):
                pt = info["outside_tap_point"]
                self.dispatch("pointer.click", {"x": pt["x"], "y": pt["y"]})
                time.sleep(0.35)
                after = self._inspect_alert()
                out = {"dismissed": not after["present"], "method": "outside_tap", "point": pt}
                if after["present"]:
                    out["remaining_modal"] = {
                        "type": after.get("type"),
                        "title": after.get("title"),
                        "owner_app": after.get("owner_app"),
                    }
                return out

        if chosen and chosen.get("bounds"):
            b = chosen["bounds"]
            click_params = {"x": b["x"] + b["width"] // 2, "y": b["y"] + b["height"] // 2}
            if getattr(self.driver, "supports_semantic_click_target", False):
                click_params["_target"] = {
                    "role": "button",
                    "label": chosen["label"],
                    "identifier": "",
                    "owner_app": info.get("owner_app") or "",
                    "bounds": dict(b),
                    "in_modal": True,
                }
            click_res = self.dispatch("pointer.click", click_params)
            time.sleep(0.25)
            after = self._inspect_alert()
            out = {"handled": True, "dismissed": not after["present"], "button": chosen["label"]}
            if isinstance(click_res, dict):
                for k in ("injected_touch_sequences", "dispatch_method"):
                    if k in click_res:
                        out[k] = click_res[k]
            return out
        raise CommandError("element_not_found", "Could not find a matching actionable alert button.", 404,
                           details={"buttons": [b["label"] for b in buttons], "has_cancel": info["has_cancel"]})

    def capture_stable_screenshot(self, params):
        wait_stable_ms = params.get("wait_stable_ms", 0)
        timeout_ms = params.get("timeout_ms", 4000)
        threshold = params.get("threshold", 2)
        region = params.get("region")
        bind_snapshot = params.get("bind_snapshot", True)
        include_base64 = params.get("include_base64", False)

        started = time.monotonic()
        deadline = started + max(0.1, timeout_ms / 1000.0)
        prior_png = self.latest_screenshot
        ui_changed_since_shot = (
            prior_png is not None
            and self._ui_state_epoch != self._last_screenshot_epoch
        )
        flush_lag_ms, stale_flush_ms = self._driver_flush_budgets()
        stale_wait_ms = (
            min(stale_flush_ms, timeout_ms * 0.65)
            if (stale_flush_ms > 0 and ui_changed_since_shot)
            else 0.0
        )

        png = self.session.capture()
        frames = 1
        stable = wait_stable_ms == 0
        timed_out = False

        if wait_stable_ms == 0 and stale_wait_ms > 0 and png == prior_png:
            stale_deadline = min(deadline, started + stale_wait_ms / 1000.0)
            while True:
                remaining = stale_deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.12, remaining))
                self.check_live()
                png = self.session.capture()
                frames += 1
                if png != prior_png:
                    break
        elif wait_stable_ms > 0:
            from PIL import Image, ImageChops, ImageStat

            def sample_image(raw_png):
                with Image.open(io.BytesIO(raw_png)) as img:
                    if region:
                        x, y = region["x"], region["y"]
                        img = img.crop((x, y, x + region["width"], y + region["height"]))
                    if img.mode not in ("RGB", "RGBA", "RGBX", "L"):
                        img = img.convert("RGB")
                    rgb = img.resize((64, 64), Image.Resampling.BILINEAR)
                    if rgb.mode != "RGB":
                        rgb = rgb.convert("RGB")
                    return rgb, rgb.tobytes()

            min_flush_wait_ms = min(flush_lag_ms, timeout_ms * 0.6) if flush_lag_ms > 0 else 0.0
            prev_img, prev_bytes = sample_image(png)
            prev_png = png
            prev_was_prior = bool(stale_wait_ms > 0 and png == prior_png)
            stable_since = None
            saw_frame_change = False
            while time.monotonic() < deadline:
                remaining = deadline - time.monotonic()
                time.sleep(min(0.12, max(0.0, remaining)))
                self.check_live()
                png = self.session.capture()
                frames += 1
                cur_is_prior = bool(stale_wait_ms > 0 and png == prior_png)
                if png == prev_png:
                    diff = 0.0
                else:
                    cur_img, cur_bytes = sample_image(png)
                    if cur_bytes == prev_bytes:
                        diff = 0.0
                    else:
                        mean_ch = ImageStat.Stat(ImageChops.difference(prev_img, cur_img)).mean
                        diff = sum(mean_ch) / len(mean_ch) if mean_ch else 0.0
                    prev_img, prev_bytes = cur_img, cur_bytes
                    prev_png = png
                now = time.monotonic()
                if prev_was_prior and not cur_is_prior and not saw_frame_change:
                    # Transitioned off a stale byte-identical prior frame; re-settle on the new frame
                    # even when a localized change stays under the downscaled mean threshold (#163).
                    prev_was_prior = False
                    saw_frame_change = True
                    stable_since = None
                    continue
                if not saw_frame_change:
                    prev_was_prior = cur_is_prior
                if diff <= threshold:
                    stable_since = stable_since if stable_since is not None else now
                    if (now - stable_since) * 1000 >= wait_stable_ms:
                        if min_flush_wait_ms > 0 and not saw_frame_change and self._last_ui_transition_at > 0:
                            if (now - self._last_ui_transition_at) * 1000 < min_flush_wait_ms:
                                continue
                        if stale_wait_ms > 0 and not saw_frame_change and cur_is_prior:
                            if (now - started) * 1000 < stale_wait_ms:
                                continue
                        stable = True
                        break
                else:
                    saw_frame_change = True
                    stable_since = None
            if not stable:
                timed_out = True

        epoch_before_bind = self._ui_state_epoch
        snapshot_id = None
        obs_interval_ms = 0.0
        correlation = "uncorrelated"
        if bind_snapshot and "tree.snapshot" in self.capabilities():
            t0 = time.monotonic()
            snap = self.observe_live_tree()
            obs_interval_ms = round((time.monotonic() - t0) * 1000, 2)
            snapshot_id = snap["snapshot_id"]
            correlation = "post_capture_bounded"

        meta = {
            "timestamp_utc": _utc_now(),
            "bytes": len(png),
            "sha256": hashlib.sha256(png).hexdigest(),
            "viewport": list(self.session.size),
            "stable": stable,
            "timed_out": timed_out,
            "frames_sampled": frames,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            "snapshot_id": snapshot_id,
            "action_id": self.last_action_id,
            "observation_interval_ms": obs_interval_ms,
            "correlation": correlation,
            "target": self.session.target,
            "harness_revision": HARNESS_REVISION,
        }
        self.latest_screenshot = png
        self.latest_screenshot_meta = meta
        self._last_screenshot_epoch = self._ui_state_epoch if png != prior_png else epoch_before_bind
        result = dict(meta)
        if include_base64:
            result["base64"] = base64.b64encode(png).decode("ascii")
        return result

    def wait_for(self, observe, timeout_ms):
        deadline = time.monotonic() + timeout_ms / 1000
        while True:
            self.check_live()
            observation = observe()
            self.check_live()
            if observation["satisfied"]:
                return observation
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CommandError("condition_timeout", "The condition was not observed before timeout.", 408)
            time.sleep(min(remaining, 0.2))

    def image(self, region):
        from PIL import Image
        self.check_live()
        with Image.open(io.BytesIO(self.session.capture())) as png:
            image = png.convert("RGB")
        if region:
            x, y = region["x"], region["y"]
            right, bottom = x + region["width"], y + region["height"]
            if right > image.width or bottom > image.height:
                raise CommandError("invalid_arguments", "The region must lie within the screen.")
            image = image.crop((x, y, right, bottom))
        return image.resize((96, 96)).tobytes()

    def visual(self, name, params):
        if name == "visual.sample":
            region = params.get("region")
            image = self.image(region)
            identifier = secrets.token_hex(12)
            self.baselines[identifier] = (region, image, self.session.size)
            if len(self.baselines) > 16:
                self.baselines.popitem(last=False)
            return {"baseline": identifier, "screen": list(self.session.size)}
        if params["baseline"] not in self.baselines:
            raise CommandError("unknown_baseline", "Capture a visual baseline in this session first.", 404)
        region, baseline, size = self.baselines[params["baseline"]]
        threshold = params.get("threshold", 3)
        condition = params.get("condition", "changed")
        stable_since = None

        def observe():
            nonlocal stable_since
            sample = self.image(region)
            if size != self.session.size:
                raise CommandError("display_changed", "Capture a new baseline after the display changed.", 409)
            difference = sum(abs(a - b) for a, b in zip(baseline, sample)) / len(baseline)
            if condition == "changed":
                satisfied = difference >= threshold
            elif difference >= threshold:
                stable_since = None
                satisfied = False
            else:
                stable_since = stable_since if stable_since is not None else time.monotonic()
                satisfied = time.monotonic() - stable_since >= 0.5
            return {"difference": round(difference, 3), "satisfied": satisfied}
        return self.wait_for(observe, params.get("timeout_ms", 4000))
