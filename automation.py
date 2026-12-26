"""Session-local orchestration for agent commands, ledger, scrolling, and assertions."""

from collections import OrderedDict, deque
from datetime import datetime, timezone
import hashlib
import json
import logging
import math
from pathlib import Path
import secrets
import subprocess
import threading
import time

from automation_alerts import (
    AutomationAlertsMixin,
    _ACCEPT_LABELS,
    _ANDROID_DIALOG_BUTTONS,
    _ANDROID_DIALOG_MARKERS,
    _DENY_LABELS,
)
from automation_scroll import AutomationScrollMixin
from automation_targeting import (
    AutomationTargetingMixin,
    _is_editable_node,
    _is_spin_box,
    _is_stepper,
)
from automation_visual import AutomationVisualMixin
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


class Automation(
    AutomationTargetingMixin,
    AutomationScrollMixin,
    AutomationAlertsMixin,
    AutomationVisualMixin,
):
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
            pre_action_snapshot = self.snapshot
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
                        baseline_snapshot=pre_action_snapshot,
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
                   after_action_at=None, baseline_snapshot=None):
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
            baseline_snapshot=baseline_snapshot if baseline_snapshot is not None else self.snapshot,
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
        if raw_snapshot.get("jab_hint"):
            compact["jab_hint"] = raw_snapshot["jab_hint"]
        if "jab" in raw_snapshot:
            compact["jab"] = raw_snapshot["jab"]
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
        if data.get("jab_hint"):
            snapshot["jab_hint"] = data["jab_hint"]
        if "jab" in data:
            snapshot["jab"] = data["jab"]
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
            if data.get("jab_hint"):
                out["jab_hint"] = data["jab_hint"]
            if "jab" in data:
                out["jab"] = data["jab"]
            if perf:
                out["performance"] = perf
            return out
        return {k: v for k, v in snapshot.items() if not k.startswith("_")}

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
        expected = "" if mode == "clear" else str(params.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")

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
        norm_value = value.replace("\r\n", "\n").replace("\r", "\n")
        if mode == "clear" or (expected and expected in norm_value):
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
