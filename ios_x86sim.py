"""ui-test-actions driver for a local, prebooted Linux x86Sim iOS simulator guest.

Supports explicit selection via `UI_TEST_IOS_BACKEND=x86sim` (or `UI_TEST_IOS_X86SIM=/path/to/x86sim`)
on Linux hosts (`target: ios`), keeping macOS CoreSimulator validation untouched for the default iOS backend.

Capabilities:
- Native accessibility trees (`snapshot` / `ax-inspect`) with remote-XPC system picker surfacing
  (Files / Photos / Contacts) and strict secure-field redaction (#85, #88)
- Bounded idempotent retry/backoff on transient read-only observation failures (`tree.snapshot`,
  `app.status`, `native_focus`) without replaying mutating input actions (#87)
- Verified `text.replace` with native readback and secure-field pre-dispatch rejection (#85)
- Allowlisted app lifecycle (`app.install`, `app.status`, `app.launch`, `app.terminate`,
  `app.background`, `app.foreground`) (#85)
- Simulator-only biometric control (`device.biometric`: enroll, unenroll, match, reject/non_match) (#89)
- Guest pasteboard (`clipboard.get` / `clipboard.set`, through `x86sim pbpaste` / `pbcopy`) (#130)
- Secure-field entry for `text.insert`, `text.replace` and `text.clear` aimed at a password element, plus
  `text.clear` for plain fields (#130). The value is typed into the verified secure first responder, never
  read back or logged, and never passes through the pasteboard.
"""

from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
import json
import math
import os
from pathlib import Path
import plistlib
import re
import shutil
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from contract import CommandError

CAPABILITIES = frozenset((
    "device.info", "device.biometric", "device.rotate", "device.orientation", "tree.snapshot",
    "pointer.click", "pointer.double_tap", "pointer.swipe", "pointer.scroll",
    "pointer.long_press", "pointer.drag", "pointer.pinch",
    "keyboard.press", "keyboard.visible", "keyboard.dismiss",
    "text.insert", "text.replace", "text.clear",
    "clipboard.get", "clipboard.set",
    "app.launch", "app.terminate", "app.status", "app.background", "app.foreground",
    "app.wait_ready", "app.restart",
))
TEXT_ROLES = ("textfield", "textview", "searchfield")
# USB HID Keyboard/Keypad Page (0x07) usage codes accepted by `x86sim key <usage>`.
# Editing/submit keys still require a focused non-secure field; Escape and navigation keys work anywhere (#140).
HID_TEXT_KEYS = {
    "return": "40",
    "enter": "40",
    "backspace": "42",
    "back_space": "42",
    "delete": "76",
    "forwarddelete": "76",
    "forward_delete": "76",
}
HID_GLOBAL_KEYS = {
    "escape": "41",
    "esc": "41",
    "tab": "43",
    "space": "44",
    "home": "74",
    "pageup": "75",
    "page_up": "75",
    "end": "77",
    "pagedown": "78",
    "page_down": "78",
    "right": "79",
    "arrowright": "79",
    "arrow_right": "79",
    "left": "80",
    "arrowleft": "80",
    "arrow_left": "80",
    "down": "81",
    "arrowdown": "81",
    "arrow_down": "81",
    "up": "82",
    "arrowup": "82",
    "arrow_up": "82",
}
_ORIENTATION_TO_X86SIM = {
    "portrait": "portrait",
    "portrait_upside_down": "portraitUpsideDown",
    "landscape": "landscapeLeft",
    "landscape_left": "landscapeLeft",
    "landscape_right": "landscapeRight",
}
_X86SIM_TO_ORIENTATION = {
    "portrait": "portrait",
    "portraitupsidedown": "portrait_upside_down",
    "portrait_upside_down": "portrait_upside_down",
    "landscape": "landscape",
    "landscapeleft": "landscape_left",
    "landscape_left": "landscape_left",
    "landscaperight": "landscape_right",
    "landscape_right": "landscape_right",
}
SPRINGBOARD = "com.apple.springboard"
ANCESTOR_ID = re.compile(r"(?:^|\s)#([A-Za-z0-9_.:-]{1,128})$")

# Apple out-of-process remote-XPC system picker & sheet host bundle IDs (#88).
REMOTE_PICKER_BUNDLES = {
    "com.apple.DocumentManagerUICore.Service": "files",
    "com.apple.DocumentsApp": "files",
    "com.apple.FileProviderUI": "files",
    "com.apple.CloudDocs": "files",
    "com.apple.mobileslideshow.photospicker": "photos",
    "com.apple.PhotosUIPrivate": "photos",
    "com.apple.PhotosUICore": "photos",
    "com.apple.ContactsUI.ContactsViewService": "contacts",
    "com.apple.MobileAddressBook": "contacts",
}
REMOTE_PICKER_PREFIXES = (
    ("com.apple.DocumentManager", "files"),
    ("com.apple.FileProvider", "files"),
    ("com.apple.CloudDocs", "files"),
    ("com.apple.mobileslideshow.photospicker", "photos"),
    ("com.apple.PhotosUI", "photos"),
    ("com.apple.ContactsUI", "contacts"),
)
REMOTE_PICKER_LAYERS = frozenset(("system", "status", "remote", "picker", "sheet", "overlay", "alert"))

MAX_PASTEBOARD_BYTES = 16384
MAX_TYPED_TEXT = 256
SECURE_DENIED = "Secure entry requires a visible, focusable secure field in the active app."

READ_ONLY_RETRY_ATTEMPTS = 3
# Shortest x86sim read timeouts while waiting for an app (#124): app-state takes 0.6-2 s, a snapshot longer.
READ_FLOOR_S = 5
SNAPSHOT_FLOOR_S = 10
READ_ONLY_RETRY_BASE_S = 0.25
# Bounded focus-acquisition wait for x86sim text.insert after a preceding tap (#159).
TEXT_FOCUS_WAIT_S = 1.5
TEXT_FOCUS_POLL_S = 0.1
# Bounded pre-delivery retries for transient x86sim type failures (#165).
TYPE_PRE_DELIVERY_RETRIES = 2
TYPE_RETRY_BASE_S = 0.2

_FOCUS_REASON_RE = re.compile(r"\breason=([a-z0-9_]{1,32})\b")
_QUOTED_GUEST_TEXT_RE = re.compile(r'"(?:\\.|[^"\\])*"')
_TYPE_FOCUS_REASON_MAP = {
    "ref_missing": "focus_ref_missing",
    "not_editor": "target_not_editor",
    "target_changed": "focus_target_changed",
    "no_responder": "no_text_responder",
    "mismatch": "wrong_text_responder",
    "incomplete_tree": "focus_incomplete_tree",
    "other": "focus_unconfirmed",
}
_TYPE_INCOMPLETE_TOKENS = frozenset((
    "timeout", "busy", "no_socket", "partial", "error",
    "suspended", "springboard_busy", "no_front_app",
))
# Checked FIRST (fail-closed): post-delivery / outcome-unknown failures must NEVER be retried.
_TYPE_POST_DELIVERY_PATTERNS = (
    ("protected input delivery unconfirmed", "protected_delivery_unconfirmed"),
    ("input delivery outcome unknown", "delivery_outcome_unknown"),
    ("engine delivery outcome unknown", "delivery_outcome_unknown"),
    ("requested key operation cannot be bound to this field", "key_operation_unbound"),
    ("key delivery failed", "key_delivery_failed"),
    ("key ownership unknown", "key_delivery_failed"),
    ("key destination ", "key_delivery_failed"),
)
# Strictly pre-delivery failures from darwinkit axact.rs (zero characters typed).
_TYPE_PRE_DELIVERY_PATTERNS = (
    ("target changed", "target_changed"),
    ("foreground snapshot unavailable", "foreground_snapshot_unavailable"),
    ("cannot establish target ownership", "target_ownership_unavailable"),
    ("missing target focus reply", "missing_target_focus_reply"),
    ("missing foreground endpoint", "missing_foreground_endpoint"),
    ("receiver could not bind the focused input", "receiver_bind_failed"),
    ("cannot establish foreground input ownership", "foreground_ownership_unavailable"),
    ("no confirmed foreground editor", "no_text_responder"),
    ("cannot establish a unique foreground editor", "ambiguous_foreground_editor"),
    ("another process also reports a focused editor", "wrong_text_responder"),
    ("input rejected", "input_rejected"),
    ("focus changed", "focus_changed"),
    ("input changed", "input_changed"),
    ("keyboard unavailable", "keyboard_unavailable"),
    ("is under the keyboard", "covered_by_keyboard"),
    # Legacy x86sim CLI diagnostics
    ("no focused text field", "no_text_responder"),
    ("no text field took the focus", "no_text_responder"),
    ("the text would land there", "wrong_text_responder"),
    ("the focus moved from", "wrong_text_responder"),
    ("but the focus moved to", "wrong_text_responder"),
)
# Bounded pre-delivery retries for transient x86sim `tap @ref` failures (#176).
TAP_PRE_DELIVERY_RETRIES = 2
TAP_RETRY_BASE_S = 0.15
# Fail-closed post-delivery / transport-uncertain tap patterns (checked FIRST: never retryable).
_TAP_POST_DELIVERY_PATTERNS = (
    ("host/indigohid", "tap_hid_unavailable"),
    ("simhid", "tap_hid_unavailable"),
    ("delivery outcome unknown", "delivery_outcome_unknown"),
    ("touch delivery", "tap_delivery_failed"),
)
# Strictly pre-delivery failures from darwinkit ax.rs::tap_checked / resolve / find (zero touch injected).
_TAP_PRE_DELIVERY_PATTERNS = (
    ("no element @", "tap_ref_missing"),
    ("not on screen now", "tap_ref_missing"),
    ("scrolled into view, then not found", "tap_ref_missing"),
    ("is under the keyboard", "tap_covered_by_keyboard"),
    ("is under another app's window", "tap_covered"),
    ("'s window: bring", "tap_covered"),
    ("is out of view", "tap_out_of_view"),
    ("cannot scroll to @", "tap_out_of_view"),
    ("not found: the content stopped scrolling", "tap_out_of_view"),
    ("incomplete foreground tree", "tap_snapshot_unavailable"),
    ("foreground snapshot unavailable", "tap_snapshot_unavailable"),
    ("no snapshot available", "tap_snapshot_unavailable"),
    ("no element at ", "tap_not_found"),
    ("element not found", "tap_not_found"),
)
_TAP_SCROLL_NOT_FOUND_RE = re.compile(r"not found after [0-9]+ scroll")
_TAP_QUOTED_NOT_FOUND_RE = re.compile(r'(?:^|\n|\berror:\s*)"" not found(?:\s*(?:\n|$))')
_TAP_APP_GONE_RE = re.compile(r'(?:^|\n|\berror:\s*(?:""\s+)?)(?:[a-z0-9_-]+\.[a-z0-9._-]+|@e[0-9]+) is gone(?:\s*(?:\n|$))')


def _classify_tap_error(diagnostic: str) -> tuple[str | None, bool]:
    """Map x86sim `tap` CLI output to a safe constant ASCII (backend_reason, pre_delivery) pair (#176).

    Never reflects raw stderr/stdout substrings, keeping guest labels out of HTTP errors.
    """
    low = (diagnostic or "").lower()
    for needle, reason in _TAP_POST_DELIVERY_PATTERNS:
        if needle in low:
            return reason, False
    unquoted = _QUOTED_GUEST_TEXT_RE.sub('""', low)
    for needle, reason in _TAP_PRE_DELIVERY_PATTERNS:
        if needle in unquoted:
            return reason, True
    if _TAP_APP_GONE_RE.search(unquoted):
        return "tap_app_gone", True
    if _TAP_SCROLL_NOT_FOUND_RE.search(unquoted):
        return "tap_out_of_view", True
    if _TAP_QUOTED_NOT_FOUND_RE.search(unquoted):
        return "tap_not_found", True
    return None, False


def _classify_type_error(diagnostic: str) -> tuple[str | None, bool]:
    """Map x86sim `type` CLI output to a safe constant ASCII (backend_reason, pre_delivery) pair (#165).

    Never reflects raw stderr/stdout substrings, keeping typed secrets and guest text out of HTTP errors.
    """
    low = (diagnostic or "").lower()
    for needle, reason in _TYPE_POST_DELIVERY_PATTERNS:
        if needle in low:
            return reason, False
    # Checked before quoted stripping & pre-delivery focus patterns so privacy uncertainty is never shadowed.
    if "cannot confirm input privacy" in low:
        return "input_privacy_unconfirmed", True
    # Strip double-quoted guest text (e.g. element labels) so guest content cannot spoof pre-delivery tokens.
    unquoted = _QUOTED_GUEST_TEXT_RE.sub('""', low)
    focus_marker = "could not confirm focus on target"
    idx = unquoted.find(focus_marker)
    if idx != -1:
        tail = unquoted[idx + len(focus_marker):]
        match = _FOCUS_REASON_RE.search(tail)
        if match:
            tok = match.group(1)
            if tok in _TYPE_FOCUS_REASON_MAP:
                return _TYPE_FOCUS_REASON_MAP[tok], True
            if tok.startswith("miss_"):
                return "focus_binding_miss", True
            if tok in _TYPE_INCOMPLETE_TOKENS:
                return "focus_incomplete_tree", True
        # Fail closed on absent or unrecognized reason=<tok> from future darwinkit versions.
        return "focus_unconfirmed", False
    for needle, reason in _TYPE_PRE_DELIVERY_PATTERNS:
        if needle in unquoted:
            return reason, True
    return None, False


def _reads_empty(observed, focus):
    """An emptied field. UIKit reports an empty text field's placeholder as its value (a SwiftUI
    TextField("Plain") reads value "Plain", the same as its label), so a value equal to the label counts
    as empty. The native first responder's value, when x86Sim reports one, must agree."""
    placeholder = observed.get("label") or ""
    shown = observed.get("value") or ""
    if shown not in ("", placeholder):
        return False
    native = focus.get("value")
    return native is None or native in ("", placeholder)


def classify_remote_picker(application: str, layer: str = "", is_remote: bool = False) -> str | None:
    """Return picker kind (`files` | `photos` | `contacts` | `system`) if element belongs to a remote XPC picker."""
    app = str(application or "").strip()
    if app in REMOTE_PICKER_BUNDLES:
        return REMOTE_PICKER_BUNDLES[app]
    for prefix, kind in REMOTE_PICKER_PREFIXES:
        if app.startswith(prefix):
            return kind
    if is_remote or str(layer or "").lower() in ("remote", "picker", "sheet"):
        return "system"
    return None


def _native_metadata(element):
    more = element.get("more")
    if not isinstance(more, dict):
        return {}
    traits = more.get("traits_all")
    path = more.get("path")
    metadata = {}
    if isinstance(traits, list):
        metadata["traits"] = [trait[:64] for trait in traits[:64] if isinstance(trait, str)]
    if isinstance(path, list):
        ancestors = []
        for entry in path[:12]:
            if not isinstance(entry, str) or not entry.strip():
                continue
            # SIMAX provides a class, an optional quoted label, and an optional identifier.
            # Preserve structural metadata without copying free-form ancestor labels.
            ancestor = {"class": entry.split(maxsplit=1)[0][:128]}
            identifier = ANCESTOR_ID.search(entry)
            if identifier:
                ancestor["accessibility_id"] = identifier[1]
            ancestors.append(ancestor)
        metadata["ancestor_path"] = ancestors
    return metadata


def _shm_temp_dir():
    """Prefer Linux `/dev/shm` tmpfs for transient screenshot files to avoid disk I/O."""
    if os.name != "nt" and os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK | os.X_OK):
        return "/dev/shm"
    return None


class X86Sim:
    # x86sim interpolates touch gestures itself and refuses a `steps` hint, and its drag holds before it moves
    # (a drag-and-drop gesture). Automation scrolls here with pointer.swipe and sends drags without `steps`.
    controls_gesture_interpolation = True

    def __init__(self, executable, device, app_ids):
        path = shutil.which(executable)
        if path is None:
            raise ValueError("UI_TEST_IOS_X86SIM must identify an executable x86sim CLI.")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", device):
            raise ValueError("UI_TEST_DEVICE must identify a prebooted x86Sim phone.")
        self.command = (path, "--phone", device)
        self.device = device
        self.app_ids = frozenset(item.strip() for item in app_ids.split(",") if item.strip())
        if not self.app_ids or not all(re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", app) for app in self.app_ids):
            raise ValueError("UI_TEST_APP_IDS must contain valid iOS bundle identifiers.")
        try:
            install_paths = json.loads(os.environ.get("UI_TEST_APP_INSTALLS") or "{}")
            if not isinstance(install_paths, dict) or any(
                app not in self.app_ids or not isinstance(p, str) or not p
                for app, p in install_paths.items()
            ):
                raise ValueError
        except ValueError:
            raise ValueError("UI_TEST_APP_INSTALLS must map allowlisted bundle IDs to .app paths.") from None
        self.install_paths = install_paths
        text_mode = os.environ.get("UI_TEST_IOS_X86SIM_TEXT_MODE", "hardware")
        if text_mode not in ("hardware", "software", "software-targeted"):
            raise ValueError("UI_TEST_IOS_X86SIM_TEXT_MODE must be hardware, software, or software-targeted.")
        self.text_command = "text" if text_mode == "hardware" else "type"
        self.target_text = text_mode == "software-targeted"
        secure_ids = os.environ.get("UI_TEST_IOS_SECURE_FIELD_IDS", "")
        self.secure_field_ids = frozenset(item.strip() for item in secure_ids.split(",") if item.strip())
        self.long_install = os.environ.get("UI_TEST_IOS_X86SIM_LONG_INSTALL") == "1"
        self.native_secure_focus = os.environ.get("UI_TEST_IOS_X86SIM_SECURE_FOCUS") == "1"
        self.native_details = os.environ.get("UI_TEST_IOS_X86SIM_NATIVE_DETAILS") == "1"
        self.switch_drag = os.environ.get("UI_TEST_IOS_X86SIM_SWITCH_DRAG") == "1"
        self.disable_ocr = os.environ.get("UI_TEST_IOS_X86SIM_OCR", "0") != "1"
        self.direct_tap = os.environ.get("UI_TEST_IOS_X86SIM_DIRECT_TAP") == "1"
        self.viewport = None
        self.capture_size = None

    def capabilities(self):
        return CAPABILITIES | {"app.install"} if self.install_paths else CAPABILITIES

    # Secure entry types straight into the field, so the session has no pasteboard copy to wipe afterwards.
    secure_text_bypasses_clipboard = True
    # Software-rendered frames (lavapipe) can lag the accessibility tree briefly after navigation (#140).
    framebuffer_flush_lag_ms = 650
    # Ring-buffered frames (simfb lazy_hold + lavapipe) can briefly return the exact byte-identical
    # previous frame after a UI transition or native UIKit UIMenu dismissal (#163).
    stale_frame_flush_ms = 2000

    def _run(self, *args, timeout=30, retryable=False, stdin=None):
        env = None
        if self.disable_ocr and os.environ.get("X86SIM_OCR") != "0":
            env = {**os.environ, "X86SIM_OCR": "0"}
        try:
            result = subprocess.run(
                [*self.command, *args], check=True, capture_output=True, text=True, timeout=timeout, env=env,
                input=stdin,
            )
        except (OSError, UnicodeError, subprocess.SubprocessError) as error:
            # Guest data and sensitive text may occur in CLI output. Keep it out of HTTP errors.
            failure = type(error).__name__
            details = {"operation": args[0], "failure": failure}
            effective_retryable = retryable
            reason = None
            if isinstance(error, subprocess.CalledProcessError):
                details["returncode"] = error.returncode
                if self.long_install and args[0] == "install":
                    diagnostic = f"{error.stderr or ''}\n{error.stdout or ''}"
                    if "no answer in 120 s" in diagnostic:
                        reason = "installd_no_reply"
                        details["backend_reason"] = reason
                    elif "into the device failed" in diagnostic:
                        reason = "device_staging_failed"
                        details["backend_reason"] = reason
                elif args[0] == "type":
                    stderr_text = error.stderr or ""
                    type_diagnostic = stderr_text if stderr_text.strip() else (error.stdout or "")
                    reason, pre_delivery = _classify_type_error(type_diagnostic)
                    has_after_none = any(
                        args[i] == "--after" and i + 1 < len(args) and args[i + 1] == "none"
                        for i in range(1, len(args))
                    )
                    if reason == "foreground_snapshot_unavailable" and not has_after_none:
                        # Without `--after none`, a snapshot failure may happen post-delivery.
                        pre_delivery = False
                    if reason:
                        details["backend_reason"] = reason
                        details["pre_delivery"] = pre_delivery
                        if pre_delivery and reason != "input_privacy_unconfirmed":
                            effective_retryable = True
                elif args[0] == "tap":
                    stderr_text = error.stderr or ""
                    tap_diagnostic = stderr_text if stderr_text.strip() else (error.stdout or "")
                    reason, pre_delivery = _classify_tap_error(tap_diagnostic)
                    has_after_none = any(
                        args[i] == "--after" and i + 1 < len(args) and args[i + 1] == "none"
                        for i in range(1, len(args))
                    )
                    if pre_delivery and not has_after_none:
                        # Without `--after none`, post-tap outcome snapshots can fail after touch delivery.
                        pre_delivery = False
                    if reason:
                        details["backend_reason"] = reason
                        details["pre_delivery"] = pre_delivery
                        if pre_delivery:
                            effective_retryable = True
            suffix = failure
            if "returncode" in details:
                suffix += f", rc={details['returncode']}"
            if reason:
                suffix += f", reason={reason}"
            status = 504 if isinstance(error, subprocess.TimeoutExpired) else 503
            raise CommandError(
                "backend_failed",
                f"x86Sim {args[0]} failed ({suffix}).",
                status,
                details=details,
                retryable=effective_retryable,
            ) from None
        return result.stdout

    @contextmanager
    def _no_read_retry(self):
        prev = getattr(self, "_suppress_read_retries", False)
        self._suppress_read_retries = True
        try:
            yield
        finally:
            self._suppress_read_retries = prev

    def _retry_read_only(self, fn, *, attempts=READ_ONLY_RETRY_ATTEMPTS):
        """Bounded, idempotent retry/backoff strictly for read-only observation probes (#87)."""
        if getattr(self, "_suppress_read_retries", False):
            return fn()
        last_err = None
        for idx in range(max(1, int(attempts))):
            try:
                return fn()
            except CommandError as err:
                last_err = err
                if err.status not in (503, 504) or idx + 1 >= attempts:
                    raise
                sleep(READ_ONLY_RETRY_BASE_S * (idx + 1))
        raise last_err

    def _snapshot(self, *, native_details=False, timeout=30, retry=True):
        def _once():
            command = "ax-inspect" if native_details else "snapshot"
            raw = self._run(command, "--json", timeout=timeout, retryable=True)
            try:
                data = json.loads(raw)
                width, height = data["screen"]
                if (data["schema"] != 1 or data.get("platform", "ios") != "ios"
                        or not isinstance(data["elements"], list)
                        or not all(type(n) in (float, int) and 1 <= n <= 8192 for n in (width, height))):
                    raise ValueError("unsupported x86Sim observation")
            except (ValueError, KeyError, TypeError):
                raise CommandError(
                    "backend_failed",
                    "x86Sim returned an invalid native observation.",
                    503,
                    retryable=True,
                ) from None
            self.viewport = (round(width), round(height))
            return data

        return self._retry_read_only(_once) if retry else _once()

    def capture(self):
        from PIL import Image

        with TemporaryDirectory(prefix="x86sim-capture-", dir=_shm_temp_dir()) as directory:
            path = Path(directory) / "frame.png"
            self._run("screenshot", str(path), retryable=True)
            try:
                raw = path.read_bytes()
                with Image.open(BytesIO(raw), formats=["PNG"]) as image:
                    if self.viewport is None or image.size != self.capture_size:
                        self._snapshot()
                        width, height = self.viewport
                        if abs(image.width / width - image.height / height) > 0.04:
                            raise ValueError("different frame and accessibility geometry")
                        self.capture_size = image.size
                    if image.size == self.viewport:
                        return raw
                    output = BytesIO()
                    image.resize(self.viewport, Image.Resampling.BILINEAR).save(
                        output, "PNG", compress_level=1,
                    )
                    return output.getvalue()
            except CommandError:
                raise
            except (OSError, ValueError):
                raise CommandError(
                    "backend_failed",
                    "x86Sim frame and accessibility viewport are unavailable or misaligned.",
                    503,
                    retryable=True,
                ) from None

    live_policy = {"exclusive": True, "min_interval": 0.2, "duty": 0.25}

    def live_capture(self, _max_edge):
        """Frame for live view, without the accessibility observation that capture() performs."""
        with TemporaryDirectory(prefix="x86sim-live-", dir=_shm_temp_dir()) as directory:
            path = Path(directory) / "frame.png"
            self._run("screenshot", str(path), timeout=15, retryable=True)
            return path.read_bytes()

    def _native_secure_field(self, snapshot):
        front = snapshot.get("front", [])
        if (not self.native_secure_focus or snapshot.get("phone") != self.device
                or snapshot.get("locked") or not front or front[0] not in self.app_ids):
            return None
        fields = [
            item for item in snapshot["elements"]
            if item.get("app") == front[0] and item.get("focused")
            and item.get("role") in TEXT_ROLES
            and item.get("id") not in self.secure_field_ids
            and not self._field_blocked(snapshot, item)
        ]
        if not fields:
            return None
        if len(fields) != 1:
            raise CommandError("backend_failed", "x86Sim could not verify native text focus.", 503, retryable=True)
        field = fields[0]
        focus = self._native_focus(snapshot, field, allow_unfocused=True)
        if focus is None:
            return None
        return field["ref"] if self._is_secure_focus(focus) else None

    def _is_secure_focus(self, focus):
        return (focus["kind"] == "securefield"
                or focus.get("privacy") in ("secure", "unknown")
                or focus.get("id") in self.secure_field_ids)

    def _native_focus(self, snapshot, field, *, allow_unfocused=False):
        def _once():
            stage = "focused-element"
            try:
                pid, oid = field["pid"], field["oid"]
                if snapshot["phone"] != self.device or type(pid) is not int or pid <= 0 or not isinstance(oid, str) or not oid:
                    raise ValueError("invalid focused element")
                stage = "device-profile"
                udid = getattr(self, "_sim_udid_cache", None)
                if not udid:
                    device_id = f"device-a64-{self.device}"
                    config = Path(os.environ["X86SIM_DATA"]) / "var" / device_id / "sim.env"
                    settings = dict(line.split("=", 1) for line in config.read_text().splitlines() if "=" in line)
                    udid = settings["SIMULATOR_UDID"]
                    if not re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", udid):
                        raise ValueError("invalid device UDID")
                    self._sim_udid_cache = udid
                runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
                endpoint = runtime / f"x86sim-ax-{udid}-{pid}.sock"
                stage = "native-endpoint"
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                    connection.settimeout(5)
                    connection.connect(str(endpoint))
                    with connection.makefile("rb") as response:
                        stage = "native-app-identity"
                        connection.sendall(b'{"op":"info"}\n')
                        identity = json.loads(response.readline(65536))
                        if (identity.get("pid") != pid or identity.get("bundle") != field["app"]
                                or identity.get("error")):
                            raise ValueError("SIMAX identity mismatch")
                        stage = "native-focus-identity"
                        connection.sendall((json.dumps({"op": "focus", "expected_oid": oid}) + "\n").encode())
                        focus = json.loads(response.readline(65536))
                if allow_unfocused and not focus.get("error"):
                    if focus.get("focused") is False or (
                        focus.get("text_input") is False
                        and focus.get("kind") == "other"
                        and focus.get("privacy") == "plain"
                    ):
                        return None
                    if focus.get("focused") is True and self._is_secure_focus(focus):
                        return focus
                kind = focus.get("kind")
                bound = (
                    focus.get("expected_oid") == oid
                    and isinstance(focus.get("input_binding"), str)
                    and bool(focus.get("input_binding"))
                )
                inside_match = isinstance(focus.get("inside"), list) and oid in focus["inside"]
                frame_match = False
                ff = focus.get("frame")
                ef = field.get("frame")
                if (isinstance(ff, list) and len(ff) == 4 and isinstance(ef, list) and len(ef) == 4
                        and all(isinstance(v, (int, float)) for v in (*ff, *ef))):
                    cx, cy = ff[0] + ff[2] / 2.0, ff[1] + ff[3] / 2.0
                    frame_match = (ef[0] - 2.0 <= cx <= ef[0] + ef[2] + 2.0
                                   and ef[1] - 2.0 <= cy <= ef[1] + ef[3] + 2.0)
                matched_owner = focus.get("oid") == oid or bound or inside_match or frame_match
                if (focus.get("focused") is not True or focus.get("text_input") is not True
                        or not matched_owner or focus.get("error")
                        or kind not in (*TEXT_ROLES, "keyinput", "securefield")
                        or (focus.get("id") is not None and not isinstance(focus["id"], str))):
                    raise ValueError("native first responder does not match the focused element")
            except (AttributeError, KeyError, OSError, TypeError, ValueError):
                raise CommandError(
                    "backend_failed",
                    "x86Sim could not verify native text focus.",
                    503,
                    details={"operation": "native_focus", "stage": stage},
                    retryable=True,
                ) from None
            return focus

        return self._retry_read_only(_once)

    def _tree(self, params):
        started = monotonic()
        snapshot = self._snapshot(native_details=self.native_details)
        after_snapshot = monotonic()
        cli_and_parse_ms = round((after_snapshot - started) * 1000, 2)
        native_secure_ref = self._native_secure_field(snapshot)
        after_secure = monotonic()
        native_secure_check_ms = round((after_secure - after_snapshot) * 1000, 2)
        nodes = []
        excluded_ocr_nodes = 0
        remote_picker_nodes = 0
        front = snapshot.get("front", [])
        scope = params.get("scope")
        for element in snapshot["elements"]:
            if element.get("ocr"):
                excluded_ocr_nodes += 1
                continue
            role = element["role"]
            application = element.get("app", "")
            layer = str(element.get("layer") or "")
            picker_kind = classify_remote_picker(application, layer, bool(element.get("remote")))
            is_remote_picker = picker_kind is not None
            secure = role == "securefield" or element["ref"] == native_secure_ref or (
                application in self.app_ids and element.get("id") in self.secure_field_ids
            )
            visible = not (element.get("covered") or element.get("offscreen"))
            if not params.get("include_hidden", True) and not visible:
                continue
            if scope == "active" and front:
                in_active = (
                    application == front[0]
                    or layer.lower() in REMOTE_PICKER_LAYERS
                    or is_remote_picker
                )
                if not in_active:
                    continue
            elif scope == "app" and front:
                if application != front[0]:
                    continue
            elif scope == "system":
                if layer.lower() not in REMOTE_PICKER_LAYERS and not is_remote_picker:
                    continue

            ident = "" if secure else element.get("id", "")
            node = {
                "id": element["ref"],
                "role": {"securefield": "textfield"}.get(role, role),
                "label": "Secure field" if secure else element.get("label", ""),
                "value": "" if secure else element.get("value", ""),
                "password": secure,
                "bounds": dict(zip(("x", "y", "width", "height"), (round(v) for v in element["frame"]))),
                "visible": visible,
                "enabled": element.get("enabled", True),
                "focused": element.get("focused", False),
                "selected": element.get("selected", False),
                "owner_app": application,
                "accessibility_id": ident,
                "resource_id": ident,
            }
            properties = {}
            if not secure and role == "switch" and node["value"] in ("0", "1"):
                properties["checked"] = node["value"] == "1"
            if role in (*TEXT_ROLES, "securefield"):
                properties["editable"] = True
            elif role == "adjustable":
                properties["adjustable"] = True
            elif role == "key" or role == "icon" and layer.lower() != "status":
                # Home-screen, dock and folder icons open their app when tapped; status-bar icons do nothing.
                properties["clickable"] = True
            if node["focused"]:
                properties["focused"] = True
            if node["selected"]:
                properties["selected"] = True
            if secure:
                properties["password"] = True
            if is_remote_picker:
                remote_picker_nodes += 1
                node["remote"] = True
                node["picker_kind"] = picker_kind
                properties["modal"] = True
            if properties:
                node["properties"] = properties
            if self.native_details and (application in self.app_ids or is_remote_picker) and not secure:
                metadata = _native_metadata(element)
                if metadata:
                    node["native"] = metadata
            nodes.append(node)
        limit = params.get("limit", 2500)
        node_build_ms = round((monotonic() - after_secure) * 1000, 2)
        ocr_info = snapshot.get("ocr") if isinstance(snapshot.get("ocr"), dict) else {}
        return {
            "nodes": nodes[:limit],
            "truncated": len(nodes) > limit,
            "foreground_app": front[0] if front else "",
            "performance": {
                "engine": "x86sim_ax_inspect" if self.native_details else "x86sim_ax",
                "ocr_disabled": self.disable_ocr,
                "excluded_ocr_nodes": excluded_ocr_nodes,
                "remote_picker_nodes": remote_picker_nodes,
                "x86sim_cli_and_parse_ms": cli_and_parse_ms,
                "x86sim_reported_ms": snapshot.get("ms"),
                "x86sim_ocr_ms": ocr_info.get("ms"),
                "x86sim_ocr_cached": ocr_info.get("cached"),
                "x86sim_busy_count": len(snapshot.get("busy") or []),
                "native_secure_check_ms": native_secure_check_ms,
                "node_build_ms": node_build_ms,
            },
        }

    def _validate_point(self, x, y):
        if self.viewport is None:
            self._snapshot()
        if self.viewport is None:
            raise CommandError("backend_failed", "x86Sim display geometry is unavailable.", 503)
        width, height = self.viewport
        if not (0 <= x < width and 0 <= y < height):
            raise CommandError("invalid_arguments", "The touch lies outside the x86Sim viewport.")

    def _app_status(self, app_id, *, timeout=15, retry=True):
        def _once():
            raw = self._run("app-state", app_id, "--json", timeout=timeout, retryable=True)
            try:
                response = json.loads(raw)
                if response["schema"] != 1 or response["phone"] != self.device:
                    raise ValueError("unsupported x86Sim application state envelope")
                status, = response["apps"]
                installed, running = status["installed"], status["running"]
                pids = [process["pid"] for process in status.get("processes", [])]
                if (status["bundle_id"] != app_id or type(installed) is not bool or type(running) is not bool
                        or any(type(pid) is not int or pid <= 0 for pid in pids) or running != bool(pids)):
                    raise ValueError("unsupported x86Sim application state")
            except (ValueError, KeyError, TypeError):
                raise CommandError(
                    "backend_failed",
                    "x86Sim returned an invalid application state.",
                    503,
                    details={"operation": "app-state", "backend_reason": "invalid_app_state"},
                    retryable=True,
                ) from None
            # pid is the app's main process, as app.wait_ready and app.restart report it and as the other
            # backends' app.status does; None while it is not running (#131).
            return {"id": app_id, "installed": installed, "running": running,
                    "pid": min(pids) if pids else None, "process_ids": sorted(pids)}

        return self._retry_read_only(_once) if retry else _once()

    def _install(self, app_id):
        configured = self.install_paths.get(app_id)
        if configured is None:
            raise CommandError("app_not_allowed", "No install artifact is configured for this app.", 403)
        try:
            artifact = Path(configured).resolve(strict=True)
            if artifact.suffix.lower() != ".app" or not artifact.name.isprintable() or not artifact.is_dir():
                raise ValueError
            with (artifact / "Info.plist").open("rb") as manifest:
                info = plistlib.load(manifest)
            if not isinstance(info, dict) or info.get("CFBundleIdentifier") != app_id:
                raise ValueError
        except (OSError, ValueError, RuntimeError, TypeError, OverflowError,
                plistlib.InvalidFileException):
            raise CommandError("invalid_install_artifact", "The configured .app is invalid or has a different bundle ID.",
                               422) from None
        # The pinned simulator can spend 120 s awaiting installd and 60 s on listapps.
        self._run("install", str(artifact), timeout=145 if self.long_install else 65)
        if not self._app_status(app_id, timeout=70 if self.long_install else 5)["installed"]:
            raise CommandError("backend_failed", "x86Sim did not report the app as installed.", 503)
        return {"ok": True, "id": app_id, "installed": True}

    def _move_app(self, app_id, *, foreground, wait_ready=False, timeout=15):
        deadline = monotonic() + timeout

        def remaining(cap=5, floor=0):
            time_left = deadline - monotonic()
            if time_left <= 0:
                raise CommandError("app_transition_timeout", "x86Sim did not verify the requested app transition.", 504)
            return max(floor, min(cap, time_left))

        before = self._app_status(app_id, timeout=remaining(15, READ_FLOOR_S))
        pids = set(before["process_ids"])
        if not before["installed"] or not pids:
            raise CommandError("app_not_running", "The app must be running to change its foreground state.", 409)
        observed = self._snapshot(timeout=remaining(30, SNAPSHOT_FLOOR_S))
        active = observed["front"]
        if observed.get("phone") != self.device or not active or observed.get("locked"):
            raise CommandError("backend_failed", "x86Sim could not identify the active app.", 503)
        # If another app is in front while this one is still visible (iPad), avoid sending Home to it.
        if not foreground and app_id in active and active[0] != app_id:
            raise CommandError("app_not_foreground", "The app is visible but is not the active app.", 409)
        moved = active[0] != app_id if foreground else app_id in active
        if not moved:
            if foreground:
                ready = not wait_ready or any(
                    node.get("app") == app_id and node.get("pid") in pids
                    and not any(node.get(flag) for flag in ("ocr", "covered", "offscreen"))
                    for node in observed["elements"]
                )
                if active[0] == app_id and ready:
                    return {"ok": True, "id": app_id, "foreground": True, "verified": True,
                            "process_ids": sorted(pids), **({"ready": True} if wait_ready else {})}
            elif app_id not in active:
                return {"ok": True, "id": app_id, "foreground": False, "backgrounded": True,
                        "verified": True, "process_ids": sorted(pids)}
        if moved:
            if foreground:
                self._run("app", app_id, timeout=remaining(15))
            else:
                self._run("home", timeout=remaining(15))
        with self._no_read_retry():
            while True:
                try:
                    observed = self._snapshot(timeout=remaining(30, SNAPSHOT_FLOOR_S))
                    after = self._app_status(app_id, timeout=remaining(15, READ_FLOOR_S))
                except CommandError as error:
                    if not (error.retryable or error.status in (503, 504)) or monotonic() >= deadline:
                        raise
                    sleep(min(0.15, remaining(0.15)))
                    continue
                if not after["installed"] or set(after["process_ids"]) != pids:
                    raise CommandError("app_process_changed", "The running app processes changed during the transition.", 409)
                active = observed["front"]
                if observed.get("phone") == self.device and active and not observed.get("locked"):
                    if foreground:
                        ready = not wait_ready or any(
                            node.get("app") == app_id and node.get("pid") in pids
                            and not any(node.get(flag) for flag in ("ocr", "covered", "offscreen"))
                            for node in observed["elements"]
                        )
                        if active[0] == app_id and ready:
                            return {"ok": True, "id": app_id, "foreground": True, "verified": True,
                                    "process_ids": sorted(pids), **({"ready": True} if wait_ready else {})}
                    elif app_id not in active and (not moved or active[0] == SPRINGBOARD):
                        return {"ok": True, "id": app_id, "foreground": False, "backgrounded": True,
                                "verified": True, "process_ids": sorted(pids)}
                sleep(min(0.15, remaining(0.15)))

    def _wait_ready(self, app_id, *, deadline, require_tree=True, stable_ms=250):
        """Observe readiness without changing app state (#124).

        Ready means a running process, the app in front of an unlocked screen and, with require_tree,
        at least one visible accessibility node owned by that process. The process must still be the same
        after stable_ms. Until the deadline the backend keeps polling, then answers a retryable
        app_not_ready with the last observed state, or driver_not_ready when x86sim never answered.

        Every x86sim read gets at least its floor: app-state alone takes 0.6-2 s on a hosted runner, so a
        read cut to the time left would time out on its own and hide the state the caller asked about.
        A short wait can therefore end up to one read after its deadline.
        """
        started = monotonic()
        last_reason, observed = "not_started", False

        def budget(cap, floor):
            return max(floor, min(cap, deadline - monotonic()))

        with self._no_read_retry():
            while True:
                try:
                    status = self._app_status(app_id, timeout=budget(15, READ_FLOOR_S))
                    pids = set(status["process_ids"])
                    if not status["installed"]:
                        raise CommandError("app_not_installed", "The app is not installed on the x86Sim phone.", 409,
                                           details={"id": app_id})
                    if not pids:
                        last_reason, observed = "not_running", True
                    else:
                        screen = self._snapshot(timeout=budget(30, SNAPSHOT_FLOOR_S))
                        observed = True
                        front = screen.get("front") or []
                        nodes = [
                            node for node in screen["elements"]
                            if node.get("app") == app_id and node.get("pid") in pids
                            and not any(node.get(flag) for flag in ("ocr", "covered", "offscreen"))
                        ]
                        if screen.get("phone") != self.device or not front:
                            last_reason = "no_active_app"
                        elif screen.get("locked"):
                            last_reason = "locked"
                        elif front[0] != app_id:
                            last_reason = "not_foreground"
                        elif require_tree and not nodes:
                            last_reason = "empty_tree"
                        elif stable_ms > 0 and not self._same_process(app_id, pids, stable_ms, deadline, budget):
                            last_reason = "process_changed"
                        else:
                            result = {"ok": True, "id": app_id, "ready": True, "foreground": True,
                                      "pid": min(pids), "process_ids": sorted(pids),
                                      "elapsed_ms": round((monotonic() - started) * 1000, 1)}
                            if require_tree:
                                result["nodes"] = len(nodes)
                            return result
                except CommandError as error:
                    if not (error.retryable or error.status in (503, 504)):
                        raise
                    if not observed:
                        last_reason = error.code
                if monotonic() >= deadline:
                    if not observed:
                        raise CommandError("driver_not_ready", "x86Sim did not answer while waiting for the app.", 503,
                                           details={"id": app_id, "state": last_reason}, retryable=True,
                                           retry_after_ms=500)
                    raise CommandError("app_not_ready", f"Application '{app_id}' did not become ready ({last_reason}).",
                                       503, details={"id": app_id, "state": last_reason}, retryable=True,
                                       retry_after_ms=500)
                sleep(min(0.2, max(0.0, deadline - monotonic())))

    def _same_process(self, app_id, pids, stable_ms, deadline, budget):
        sleep(min(stable_ms / 1000, 0.5, max(0.0, deadline - monotonic())))
        return set(self._app_status(app_id, timeout=budget(15, READ_FLOOR_S))["process_ids"]) == pids

    def _restart(self, app_id, *, wait_ready=True, timeout=60):
        """Terminate, verify the old process is gone, launch, verify a new process, then wait until ready (#124)."""
        deadline = monotonic() + timeout

        def remaining(cap, floor=0):
            time_left = deadline - monotonic()
            if time_left <= 0:
                raise CommandError("app_transition_timeout", "x86Sim did not verify the app restart.", 504,
                                   details={"id": app_id})
            return max(floor, min(cap, time_left))

        before = self._app_status(app_id, timeout=remaining(15, READ_FLOOR_S))
        if not before["installed"]:
            raise CommandError("app_not_installed", "The app is not installed on the x86Sim phone.", 409,
                               details={"id": app_id})
        previous = set(before["process_ids"])
        if previous:
            self._run("terminate", app_id, timeout=remaining(70))
            with self._no_read_retry():
                while True:
                    try:
                        status_now = self._app_status(app_id, timeout=remaining(15, READ_FLOOR_S))
                    except CommandError as error:
                        if not (error.retryable or error.status in (503, 504)) or monotonic() >= deadline:
                            raise
                        sleep(remaining(0.2))
                        continue
                    if not status_now["process_ids"]:
                        break
                    sleep(remaining(0.2))
        self._run("launch", app_id, timeout=remaining(30))
        with self._no_read_retry():
            while True:
                try:
                    current = set(self._app_status(app_id, timeout=remaining(15, READ_FLOOR_S))["process_ids"])
                except CommandError as error:
                    if not (error.retryable or error.status in (503, 504)) or monotonic() >= deadline:
                        raise
                    sleep(remaining(0.2))
                    continue
                if current and not current & previous:
                    break
                sleep(remaining(0.2))
        result = {"ok": True, "id": app_id, "restarted": True,
                  "previous_pid": min(previous) if previous else None,
                  "previous_process_ids": sorted(previous),
                  "pid": min(current), "process_ids": sorted(current)}
        if wait_ready:
            ready = self._wait_ready(app_id, deadline=deadline)
            if set(ready["process_ids"]) != current:
                raise CommandError("app_process_changed", "The app process changed while it was starting.", 409,
                                   details={"id": app_id})
            result.update(ready=True, foreground=True, nodes=ready["nodes"], elapsed_ms=ready["elapsed_ms"])
        return result

    def _biometric(self, params):
        """Simulator-only biometric enrollment, match, and non-match/reject control (#89)."""
        raw_action = str(params["action"]).strip().lower()
        biometry = str(params.get("biometry") or "face").strip().lower()
        if raw_action not in ("enroll", "unenroll", "match", "reject", "non_match"):
            raise CommandError("invalid_arguments", f"Unsupported biometric action: {raw_action!r}.")
        if biometry not in ("face", "touch"):
            raise CommandError("invalid_arguments", f"Unsupported biometry type: {biometry!r}.")
        cli_action = "non-match" if raw_action in ("reject", "non_match") else raw_action
        try:
            self._run("biometric", cli_action, biometry, timeout=20)
        except CommandError:
            if cli_action == "non-match":
                # Compatibility fallback if an x86sim build names the subcommand "reject".
                self._run("biometric", "reject", biometry, timeout=20)
            else:
                raise
        return {
            "ok": True,
            "action": "reject" if raw_action in ("reject", "non_match") else raw_action,
            "biometry": biometry,
            "simulator_only": True,
        }

    @staticmethod
    def _is_keyboard_element(el):
        role = str(el.get("role") or "").lower()
        layer = str(el.get("layer") or "").lower()
        window = str(el.get("window") or "").lower()
        app = str(el.get("app") or "").lower()
        return (
            role in ("keyboard", "key")
            or layer == "keyboard"
            or "keyboard" in window
            or app == "com.apple.inputui"
        )

    @classmethod
    def _detect_keyboard(cls, snapshot):
        """Inspect visible software keyboard / key elements in an x86Sim snapshot (#142)."""
        kb_boxes = []
        elements = snapshot.get("elements") or []
        for el in elements:
            if el.get("ocr") or el.get("covered") or el.get("offscreen"):
                continue
            if cls._is_keyboard_element(el):
                frame = el.get("frame")
                if isinstance(frame, list) and len(frame) == 4 and frame[2] > 0 and frame[3] > 0:
                    kb_boxes.append((round(frame[0]), round(frame[1]),
                                     round(frame[0] + frame[2]), round(frame[1] + frame[3])))
        if not kb_boxes:
            return {"visible": False, "bounds": None}
        x1 = min(b[0] for b in kb_boxes)
        y1 = min(b[1] for b in kb_boxes)
        x2 = max(b[2] for b in kb_boxes)
        y2 = max(b[3] for b in kb_boxes)
        return {"visible": True, "bounds": {"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}}

    def _keyboard_visible(self):
        return self._detect_keyboard(self._snapshot())

    @classmethod
    def _is_keyboard_dismiss_candidate(cls, el, kb_bounds, target_label_lower):
        """Return True iff *el* is a keyboard key/button or keyboard input-accessory dismiss button (#158).

        Never matches arbitrary app/sheet/navigation buttons (such as a modal sheet's 'Dismiss'
        close button or a top-bar 'Search' button).
        """
        if el.get("ocr") or el.get("covered") or el.get("offscreen") or el.get("enabled") is False:
            return False
        role = str(el.get("role") or "").lower()
        if role not in ("button", "key"):
            return False
        el_label = str(el.get("label") or "").strip().lower()
        if el_label != target_label_lower:
            return False
        if cls._is_keyboard_element(el):
            return True
        # Allow input-accessory toolbar buttons directly atop the keyboard only for explicit
        # keyboard-dismiss accessory labels (never bare "dismiss" or "search").
        if role == "button" and target_label_lower in ("done", "hide keyboard", "dismiss keyboard") and kb_bounds:
            layer = str(el.get("layer") or "").lower()
            if layer in ("alert", "overlay", "status", "remote", "picker"):
                return False
            frame = el.get("frame")
            if isinstance(frame, list) and len(frame) == 4 and frame[2] > 0 and frame[3] > 0:
                fy1, fh = frame[1], frame[3]
                fy2 = fy1 + fh
                kb_y = kb_bounds["y"]
                if fh <= 64 and (kb_y - 68) <= fy1 and fy2 <= (kb_y + 8):
                    return True
        return False

    def _dismiss_keyboard(self):
        snapshot = self._snapshot()
        kb = self._detect_keyboard(snapshot)
        if not kb["visible"]:
            return {"dismissed": True, "was_visible": False}
        tried_labels = set()
        for label in ("Done", "Hide keyboard", "Dismiss keyboard", "Dismiss", "Return", "Go", "Search"):
            label_lower = label.lower()
            if label_lower in tried_labels:
                continue
            elements = snapshot.get("elements") or []
            kb_bounds = kb.get("bounds")
            candidate = next(
                (el for el in elements if self._is_keyboard_dismiss_candidate(el, kb_bounds, label_lower)),
                None,
            )
            if candidate is None:
                continue
            tried_labels.add(label_lower)
            ref = candidate.get("ref")
            frame = candidate.get("frame")
            try:
                if isinstance(ref, str) and re.fullmatch(r"e[0-9]+", ref):
                    self._run("tap", f"@{ref}", "--after", "none")
                elif isinstance(frame, list) and len(frame) == 4:
                    cx, cy = round(frame[0] + frame[2] / 2), round(frame[1] + frame[3] / 2)
                    self._run("tap", f"{cx} {cy}", "--after", "none")
                else:
                    continue
            except CommandError:
                pass
            sleep(0.2)
            snapshot = self._snapshot()
            kb = self._detect_keyboard(snapshot)
            if not kb["visible"]:
                return {"dismissed": True, "was_visible": True, "method": f"key:{label}"}
        try:
            self._run("key", HID_GLOBAL_KEYS["escape"])
            sleep(0.2)
        except CommandError:
            pass
        after = self._detect_keyboard(self._snapshot())
        return {"dismissed": not after["visible"], "was_visible": True, "method": "escape"}

    @staticmethod
    def _orientation_axis(name):
        return "landscape" if "landscape" in str(name or "").lower() else "portrait"

    def _current_orientation(self):
        try:
            raw = self._run("orientation", timeout=10, retryable=True).strip()
            key = re.sub(r"[\s-]+", "", raw.lower())
            if key in _X86SIM_TO_ORIENTATION:
                return _X86SIM_TO_ORIENTATION[key]
        except CommandError:
            pass
        if self.viewport is None:
            self._snapshot()
        width, height = self.viewport or (0, 0)
        return "landscape" if width > height else "portrait"

    def _wait_orientation_settled(self, expected_axis, wait_ms=4000):
        deadline = monotonic() + max(0.0, float(wait_ms)) / 1000.0
        with self._no_read_retry():
            while True:
                try:
                    self._snapshot()
                except CommandError:
                    pass
                last = self._current_orientation()
                width, height = self.viewport or (0, 0)
                vp_axis = "landscape" if width > height else "portrait"
                if self._orientation_axis(last) == expected_axis and (width == 0 or height == 0 or vp_axis == expected_axis):
                    return last, True
                if monotonic() >= deadline:
                    return last, False
                sleep(0.15)

    def _rotate(self, direction, wait_settled_ms=4000):
        before = self._current_orientation()
        self._run("rotate", direction, timeout=15)
        self.capture_size = None
        expected_axis = "portrait" if self._orientation_axis(before) == "landscape" else "landscape"
        after, verified = self._wait_orientation_settled(expected_axis, wait_settled_ms)
        return {
            "direction": direction,
            "previous_orientation": before,
            "orientation": after,
            "viewport": list(self.viewport) if self.viewport else None,
            "verified": verified,
            "orientation_locked": not verified and self._orientation_axis(after) == self._orientation_axis(before),
        }

    def _set_orientation(self, orientation, wait_settled_ms=4000):
        if orientation in ("current", "auto"):
            current = self._current_orientation()
            if self.viewport is None:
                self._snapshot()
            return {
                "orientation": current,
                "requested": orientation,
                "viewport": list(self.viewport) if self.viewport else None,
                "verified": True,
            }
        target_cli = _ORIENTATION_TO_X86SIM.get(orientation)
        if not target_cli:
            raise CommandError("invalid_arguments", f"Unsupported orientation: {orientation!r}.")
        before = self._current_orientation()
        expected_axis = self._orientation_axis(orientation)
        self._run("orientation", target_cli, timeout=15)
        self.capture_size = None
        after, verified = self._wait_orientation_settled(expected_axis, wait_settled_ms)
        return {
            "orientation": after,
            "requested": orientation,
            "previous_orientation": before,
            "viewport": list(self.viewport) if self.viewport else None,
            "verified": verified,
            "orientation_locked": not verified and self._orientation_axis(after) == self._orientation_axis(before),
        }

    def _pixels(self, x, y):
        self._validate_point(x, y)
        if self.capture_size is None:
            self.capture()
        width, height = self.viewport
        cap_w, cap_h = self.capture_size or self.viewport
        return str(int(x * cap_w / width)), str(int(y * cap_h / height))

    @classmethod
    def _covered_only_by_keyboard(cls, snapshot, element):
        """Return True when a focused field is marked `covered` solely because the active iOS
        soft keyboard overlaps its frame, with no blocking alert/sheet/modal overlay (#149)."""
        if not element.get("covered") or not element.get("focused"):
            return False
        kb = cls._detect_keyboard(snapshot)
        if not kb["visible"] or not kb["bounds"]:
            return False
        frame = element.get("frame")
        kb_b = kb["bounds"]
        if isinstance(frame, list) and len(frame) == 4 and frame[2] > 0 and frame[3] > 0:
            fx1, fy1 = frame[0], frame[1]
            fx2, fy2 = fx1 + frame[2], fy1 + frame[3]
            kx1 = kb_b["x"]
            # Allow headroom above the top key row for iOS QuickType / input accessory chrome.
            ky1 = max(0, kb_b["y"] - 60)
            kx2 = kb_b["x"] + kb_b["width"]
            ky2 = kb_b["y"] + kb_b["height"]
            if fx2 <= kx1 or fx1 >= kx2 or fy2 <= ky1 or fy1 >= ky2:
                return False
        front = snapshot.get("front") or []
        front_app = front[0] if front else ""
        elem_layer = str(element.get("layer") or "").lower()
        for el in snapshot.get("elements") or ():
            if el is element or el.get("ocr") or el.get("covered") or el.get("offscreen"):
                continue
            role = str(el.get("role") or "").lower()
            layer = str(el.get("layer") or "").lower()
            if cls._is_keyboard_element(el) or layer == "status":
                continue
            if role in ("alert", "dialog", "popover") or layer in ("alert", "overlay", "picker", "remote"):
                return False
            if (role == "sheet" or layer == "sheet") and elem_layer != "sheet":
                return False
            el_app = str(el.get("app") or "")
            if el_app and el_app != front_app and classify_remote_picker(el_app, layer, bool(el.get("remote"))) is not None:
                return False
        return True

    @classmethod
    def _field_blocked(cls, snapshot, element):
        """True when a field cannot receive text input (OCR, offscreen, or non-keyboard occlusion)."""
        if element.get("ocr") or element.get("offscreen"):
            return True
        if element.get("covered") and not cls._covered_only_by_keyboard(snapshot, element):
            return True
        return False

    def _focused_plain_text(self, *, wait_s=0.0):
        """Return the focused, unblocked, non-secure text element, optionally polling briefly
        for UIKit first-responder focus after a preceding tap (#159)."""
        wait_budget = max(0.0, float(wait_s))
        deadline = monotonic() + wait_budget
        max_attempts = max(1, int(wait_budget / TEXT_FOCUS_POLL_S) + 1) if wait_budget > 0 else 1

        def _poll_once():
            for attempt in range(max_attempts):
                try:
                    snapshot = self._snapshot()
                    native_sec = self._native_secure_field(snapshot)
                except CommandError as err:
                    if (wait_budget <= 0 or not (err.retryable or err.status in (503, 504))
                            or attempt + 1 >= max_attempts or monotonic() >= deadline):
                        raise
                    sleep(min(TEXT_FOCUS_POLL_S, max(0.0, deadline - monotonic())))
                    continue
                if native_sec is not None:
                    raise CommandError("element_not_actionable", "Focus a visible non-secure field in an allowed app.", 422)
                front = snapshot.get("front", [])
                saw_focused_text = False
                if front and front[0] in self.app_ids:
                    for element in snapshot["elements"]:
                        if element.get("app") != front[0]:
                            continue
                        role = element.get("role")
                        if element.get("focused") and role in (*TEXT_ROLES, "securefield"):
                            saw_focused_text = True
                        if (role in TEXT_ROLES and element.get("focused")
                                and not self._field_blocked(snapshot, element)
                                and element.get("id") not in self.secure_field_ids):
                            return element
                # Fail immediately if a text/secure field IS focused (but blocked or secure) or wait expired.
                if saw_focused_text or wait_budget <= 0 or attempt + 1 >= max_attempts or monotonic() >= deadline:
                    break
                sleep(min(TEXT_FOCUS_POLL_S, max(0.0, deadline - monotonic())))
            raise CommandError("element_not_actionable", "Focus a visible non-secure field in an allowed app.", 422)

        if wait_budget > 0:
            with self._no_read_retry():
                return _poll_once()
        return _poll_once()

    @staticmethod
    def _check_typed_text(entry, *, allow_empty):
        if not isinstance(entry, str) or len(entry) > MAX_TYPED_TEXT or (not entry and not allow_empty):
            raise CommandError("invalid_arguments", f"x86Sim types 1 to {MAX_TYPED_TEXT} printable characters.")
        if entry and (not entry.isprintable() or entry.startswith("-")):
            raise CommandError("invalid_arguments",
                               "x86Sim types printable text that does not start with '-'.")

    def _secure_fields(self, snapshot):
        """Visible (or focused keyboard-covered) secure text fields of the allowlisted front app."""
        front = snapshot.get("front", [])
        if (snapshot.get("phone") != self.device or not front or front[0] not in self.app_ids
                or snapshot.get("locked")):
            return []
        return [
            field for field in snapshot["elements"]
            if field.get("app") == front[0] and field.get("enabled", True)
            and not self._field_blocked(snapshot, field)
            and (field.get("role") == "securefield"
                 or (field.get("role") in TEXT_ROLES and field.get("id") in self.secure_field_ids))
            and isinstance(field.get("ref"), str) and re.fullmatch(r"e[0-9]+", field["ref"])
        ]

    @staticmethod
    def _is_retryable_type_error(error, *, has_after_snapshot=False):
        """True iff *error* is a strictly pre-delivery x86sim `type` failure safe to retry (#165)."""
        if not isinstance(error, CommandError) or error.code != "backend_failed":
            return False
        details = error.details if isinstance(error.details, dict) else {}
        reason = details.get("backend_reason")
        if has_after_snapshot and reason == "foreground_snapshot_unavailable":
            return False
        return (
            details.get("operation") == "type"
            and details.get("pre_delivery") is True
            and reason != "input_privacy_unconfirmed"
        )

    def _scroll_field_clear_of_keyboard(self, snapshot, field):
        """Scroll content upward in the visible strip above the iOS keyboard when a focused field is
        keyboard-covered and x86sim rejected `type --into` with `!covered` / `target changed` (#165)."""
        if self.viewport is None:
            return False
        kb = self._detect_keyboard(snapshot)
        kb_b = kb.get("bounds") if kb.get("visible") else None
        frame = field.get("frame")
        if not isinstance(kb_b, dict) or not isinstance(frame, list) or len(frame) != 4:
            return False
        kb_y_raw = kb_b.get("y")
        if (isinstance(kb_y_raw, bool) or not isinstance(kb_y_raw, (int, float))
                or not math.isfinite(kb_y_raw)):
            return False
        for coord in frame:
            if isinstance(coord, bool) or not isinstance(coord, (int, float)) or not math.isfinite(coord):
                return False
        if frame[2] <= 0 or frame[3] <= 0:
            return False
        width, height = self.viewport
        kb_top = int(kb_y_raw)
        if width < 40 or height < 160 or kb_top < 160 or kb_top >= height:
            return False
        cx = width // 2
        # Stay above iOS QuickType / input-accessory chrome (60-68 pt above top key row).
        start_y = min(height - 20, kb_top - 72)
        if start_y < 92:
            return False
        needed = max(96, int((frame[1] + frame[3]) - (kb_top - 72)))
        end_y = max(60, start_y - needed)
        if start_y - end_y < 32:
            return False
        try:
            start = self._pixels(cx, start_y)
            end = self._pixels(cx, end_y)
            self._run("swipe", *start, *end, "300", timeout=15)
        except (CommandError, OSError, ValueError):
            return False
        sleep(0.25)
        return True

    def _run_verified_type_with_recovery(
        self,
        *,
        entry,
        clear,
        reference,
        find_field,
        focused_field,
        on_field_updated,
        expect_secure,
        denied_message,
    ):
        """Run `x86sim type --into` with bounded pre-delivery recovery and native privacy re-verification (#165)."""
        attempt = 0
        while True:
            try:
                self._run("type", "--into", reference, *(("--clear",) if clear else ()), "--after", "none", entry,
                          timeout=25)
                return
            except CommandError as err:
                if attempt >= TYPE_PRE_DELIVERY_RETRIES or not self._is_retryable_type_error(err):
                    raise
                reason = (err.details or {}).get("backend_reason")
                recovered = False
                while attempt < TYPE_PRE_DELIVERY_RETRIES:
                    attempt += 1
                    sleep(TYPE_RETRY_BASE_S * attempt)
                    try:
                        snapshot = self._snapshot(timeout=15)
                        refreshed = find_field(snapshot)
                        if refreshed is None:
                            raise err from None
                        if (reason in ("target_changed", "covered_by_keyboard", "focus_target_changed")
                                and refreshed.get("covered")
                                and self._covered_only_by_keyboard(snapshot, refreshed)):
                            if self._scroll_field_clear_of_keyboard(snapshot, refreshed):
                                snapshot = self._snapshot(timeout=15)
                                refreshed = find_field(snapshot)
                                if refreshed is None:
                                    raise err from None
                        field = refreshed
                        reference = on_field_updated(field)
                        if not field.get("focused"):
                            self._run("tap", reference, "--after", "none", timeout=15)
                            focus_deadline = monotonic() + 2.5
                            with self._no_read_retry():
                                while True:
                                    try:
                                        snapshot = self._snapshot(timeout=15)
                                    except CommandError as snap_err:
                                        if not (snap_err.retryable or snap_err.status in (503, 504)):
                                            raise
                                        if monotonic() >= focus_deadline:
                                            raise snap_err
                                        sleep(0.15)
                                        continue
                                    focused = focused_field(snapshot)
                                    if focused is not None:
                                        field = focused
                                        reference = on_field_updated(field)
                                        break
                                    if monotonic() >= focus_deadline:
                                        raise CommandError("element_not_actionable", denied_message, 422) from None
                                    sleep(0.15)
                        focus = self._native_focus(snapshot, field)
                    except CommandError as rec_err:
                        if rec_err is err or rec_err.status == 422:
                            raise
                        is_ro_transient = (
                            rec_err.retryable
                            or (rec_err.status in (503, 504)
                                and (rec_err.details or {}).get("operation") != "tap")
                        )
                        if is_ro_transient and attempt < TYPE_PRE_DELIVERY_RETRIES:
                            continue
                        if is_ro_transient:
                            raise err from None
                        raise
                    if expect_secure != self._is_secure_focus(focus):
                        raise CommandError("element_not_actionable", denied_message, 422) from None
                    recovered = True
                    break
                if not recovered:
                    raise

    def secure_entry(self, entry, *, clear, target=None):
        """Type [entry] into a secure field, clearing it first when [clear] (#130).

        The field is the [target] password node when given, else the focused secure field. The native first
        responder must be that field and must be secure, so a secret never lands in a plain field. Secure
        fields never echo their value, so the text is not read back; the focus is checked again afterwards.
        """
        self._check_typed_text(entry, allow_empty=clear)
        if target is not None:
            snapshot = self._snapshot(timeout=15)
            candidates = self._secure_fields(snapshot)
            candidates = [field for field in candidates if field["ref"] == target.get("id")
                          and field.get("app") == target.get("owner_app")]
            if not candidates:
                native_ref = self._native_secure_field(snapshot)  # A secure field the snapshot shows as a text field.
                if native_ref is not None and native_ref == target.get("id"):
                    candidates = [
                        field for field in snapshot["elements"]
                        if field.get("ref") == native_ref and field.get("app") == target.get("owner_app")
                        and field.get("enabled", True) and not self._field_blocked(snapshot, field)
                        and isinstance(field.get("ref"), str) and re.fullmatch(r"e[0-9]+", field["ref"])
                    ]
        else:
            # Poll briefly for UIKit first-responder focus after a preceding tap (#159 / #183).
            focus_deadline = monotonic() + TEXT_FOCUS_WAIT_S
            max_focus_attempts = max(1, int(TEXT_FOCUS_WAIT_S / TEXT_FOCUS_POLL_S) + 1)
            candidates = []
            snapshot = None
            with self._no_read_retry():
                for attempt in range(max_focus_attempts):
                    try:
                        snapshot = self._snapshot(timeout=15)
                        candidates = self._secure_fields(snapshot)
                        if not any(field.get("focused") for field in candidates):
                            native_ref = self._native_secure_field(snapshot)
                            if native_ref is not None:
                                candidates = [field for field in snapshot["elements"] if field.get("ref") == native_ref]
                    except CommandError as err:
                        if (not (err.retryable or err.status in (503, 504))
                                or attempt + 1 >= max_focus_attempts or monotonic() >= focus_deadline):
                            raise
                        sleep(min(TEXT_FOCUS_POLL_S, max(0.0, focus_deadline - monotonic())))
                        continue
                    candidates = [field for field in candidates if field.get("focused")]
                    if candidates:
                        break
                    front = snapshot.get("front", [])
                    saw_focused_text = bool(front and front[0] in self.app_ids and any(
                        el.get("app") == front[0] and el.get("focused")
                        and el.get("role") in (*TEXT_ROLES, "securefield")
                        for el in snapshot.get("elements") or ()
                    ))
                    if saw_focused_text or attempt + 1 >= max_focus_attempts or monotonic() >= focus_deadline:
                        break
                    sleep(min(TEXT_FOCUS_POLL_S, max(0.0, focus_deadline - monotonic())))
        if len(candidates) != 1:
            raise CommandError("element_not_actionable", SECURE_DENIED, 422)
        field = candidates[0]
        reference = f'@{field["ref"]}'
        identity_keys = ("app", "pid", "oid", "ref")
        identity = tuple(field.get(key) for key in identity_keys)
        oid_val = field.get("oid")
        oid_identity = (
            (field.get("app"), field.get("pid"), oid_val)
            if isinstance(oid_val, str) and oid_val else None
        )

        def focused_again(snapshot):
            front = snapshot.get("front", [])
            if (snapshot.get("phone") != self.device or snapshot.get("locked")
                    or not front or front[0] not in self.app_ids):
                return None
            front_app = front[0]
            eligible = [
                item for item in snapshot["elements"]
                if item.get("focused") and item.get("app") == front_app
                and item.get("enabled", True) and not self._field_blocked(snapshot, item)
                and isinstance(item.get("ref"), str) and re.fullmatch(r"e[0-9]+", item["ref"])
            ]
            matches = [item for item in eligible if tuple(item.get(key) for key in identity_keys) == identity]
            if len(matches) == 1:
                return matches[0]
            if oid_identity is not None:
                oid_matches = [
                    item for item in eligible
                    if (item.get("app"), item.get("pid"), item.get("oid")) == oid_identity
                ]
                if len(oid_matches) == 1:
                    return oid_matches[0]
            return None

        if not field.get("focused"):
            self._run("tap", reference, "--after", "none", timeout=15)
            deadline = monotonic() + 5
            with self._no_read_retry():
                while True:
                    try:
                        snapshot = self._snapshot(timeout=15)
                    except CommandError as err:
                        if not (err.retryable or err.status in (503, 504)) or monotonic() >= deadline:
                            raise
                        sleep(0.15)
                        continue
                    field = focused_again(snapshot)
                    if field is not None:
                        reference = f'@{field["ref"]}'
                        identity = tuple(field.get(key) for key in identity_keys)
                        break
                    if monotonic() >= deadline:
                        raise CommandError("element_not_actionable", SECURE_DENIED, 422)
                    sleep(0.15)

        def find_same_secure(snapshot):
            front = snapshot.get("front", [])
            if (snapshot.get("phone") != self.device or snapshot.get("locked")
                    or not front or front[0] not in self.app_ids):
                return None
            front_app = front[0]
            pool = self._secure_fields(snapshot)
            native_ref = self._native_secure_field(snapshot)
            if native_ref is not None and not any(item.get("ref") == native_ref for item in pool):
                for item in snapshot["elements"]:
                    if (item.get("ref") == native_ref and item.get("app") == front_app
                            and item.get("enabled", True) and not self._field_blocked(snapshot, item)
                            and isinstance(item.get("ref"), str) and re.fullmatch(r"e[0-9]+", item["ref"])):
                        pool = [*pool, item]
                        break
            matches = [item for item in pool if tuple(item.get(key) for key in identity_keys) == identity]
            if len(matches) == 1:
                return matches[0]
            if oid_identity is not None:
                oid_matches = [
                    item for item in pool
                    if (item.get("app"), item.get("pid"), item.get("oid")) == oid_identity
                ]
                if len(oid_matches) == 1:
                    return oid_matches[0]
            return None

        if not self._is_secure_focus(self._native_focus(snapshot, field)):
            # The first responder is a plain field: typing would show the secret on screen.
            raise CommandError("element_not_actionable", SECURE_DENIED, 422)

        def update_secure_field(new_field):
            nonlocal field, reference, identity
            field = new_field
            reference = f'@{field["ref"]}'
            identity = tuple(field.get(key) for key in identity_keys)
            return reference

        self._run_verified_type_with_recovery(
            entry=entry,
            clear=clear,
            reference=reference,
            find_field=find_same_secure,
            focused_field=focused_again,
            on_field_updated=update_secure_field,
            expect_secure=True,
            denied_message=SECURE_DENIED,
        )
        snapshot = self._snapshot(timeout=15)
        observed = focused_again(snapshot)
        focus = self._native_focus(snapshot, observed) if observed is not None else None
        if focus is None or not self._is_secure_focus(focus):
            raise CommandError("element_not_actionable", "The secure field lost focus during entry.", 422)
        return {"ok": True, "method": "native", "secure": True, "verified": False,
                "text_verification": "unverified"}

    def _pasteboard(self, command, params):
        if command == "clipboard.get":
            text = self._run("pbpaste", timeout=15, retryable=True)
            if len(text.encode("utf-8")) > MAX_PASTEBOARD_BYTES:
                raise CommandError("invalid_arguments",
                                   f"The x86Sim pasteboard holds more than {MAX_PASTEBOARD_BYTES} bytes.")
            return {"text": text}
        text = params["text"]
        if "\x00" in text or len(text.encode("utf-8")) > MAX_PASTEBOARD_BYTES:
            raise CommandError("invalid_arguments",
                               f"x86Sim pasteboard text must be at most {MAX_PASTEBOARD_BYTES} bytes without NUL.")
        self._run("pbcopy", timeout=15, stdin=text)
        return {"ok": True}

    def replace_text(self, params, *, target=None):
        entry = params["text"]
        if target is not None and (target.get("password") or target.get("properties", {}).get("password")):
            if params.get("method", "auto") == "clipboard":
                raise CommandError("invalid_arguments", "x86Sim secure entry types the text natively.")
            return self.secure_entry(entry, clear=True, target=target)
        if (params.get("method", "auto") == "clipboard" or len(entry) > 256
                or (entry and (not entry.isprintable() or entry.startswith("-")))):
            raise CommandError("invalid_arguments", "x86Sim replacement requires short printable native text.")
        if target is None and "snapshot_id" in params:
            raise CommandError("invalid_arguments", "Provide an element id with the replacement snapshot_id.")
        denied = "Replacement requires a verified, focused non-secure field in the active app."
        if params.get("_sensitive") or (target and (
            target.get("password") or target.get("properties", {}).get("password")
        )):
            raise CommandError("element_not_actionable", denied, 422)

        def available(snapshot):
            front = snapshot.get("front", [])
            if (snapshot.get("phone") != self.device or not front or front[0] not in self.app_ids
                    or snapshot.get("locked")):
                return []
            return [
                field for field in snapshot["elements"]
                if field.get("app") == front[0] and field.get("enabled", True)
                and not self._field_blocked(snapshot, field)
                and field.get("id") not in self.secure_field_ids and field.get("role") in TEXT_ROLES
                and isinstance(field.get("ref"), str) and re.fullmatch(r"e[0-9]+", field["ref"])
            ]

        if target is not None:
            snapshot = self._snapshot(timeout=15)
            candidates = [field for field in available(snapshot) if field["ref"] == target.get("id")
                          and field["app"] == target.get("owner_app")]
        else:
            # Poll briefly for UIKit first-responder focus after a preceding tap (#159 / #183).
            focus_deadline = monotonic() + TEXT_FOCUS_WAIT_S
            max_focus_attempts = max(1, int(TEXT_FOCUS_WAIT_S / TEXT_FOCUS_POLL_S) + 1)
            candidates = []
            snapshot = None
            with self._no_read_retry():
                for attempt in range(max_focus_attempts):
                    try:
                        snapshot = self._snapshot(timeout=15)
                    except CommandError as err:
                        if (not (err.retryable or err.status in (503, 504))
                                or attempt + 1 >= max_focus_attempts or monotonic() >= focus_deadline):
                            raise
                        sleep(min(TEXT_FOCUS_POLL_S, max(0.0, focus_deadline - monotonic())))
                        continue
                    candidates = [field for field in available(snapshot) if field.get("focused")]
                    if candidates:
                        break
                    front = snapshot.get("front", [])
                    saw_focused_text = bool(front and front[0] in self.app_ids and any(
                        el.get("app") == front[0] and el.get("focused")
                        and el.get("role") in (*TEXT_ROLES, "securefield")
                        for el in snapshot.get("elements") or ()
                    ))
                    if saw_focused_text or attempt + 1 >= max_focus_attempts or monotonic() >= focus_deadline:
                        break
                    sleep(min(TEXT_FOCUS_POLL_S, max(0.0, focus_deadline - monotonic())))
        if len(candidates) != 1:
            raise CommandError("element_not_actionable", denied, 422)

        field = candidates[0]
        reference = f'@{field["ref"]}'
        identity_keys = ("app", "pid", "oid", "ref")
        identity = tuple(field.get(key) for key in identity_keys)
        oid_val = field.get("oid")
        oid_identity = (
            (field.get("app"), field.get("pid"), oid_val)
            if isinstance(oid_val, str) and oid_val else None
        )

        def matching_focus(snapshot):
            avail = available(snapshot)
            matches = [item for item in avail if item.get("focused")
                       and tuple(item.get(key) for key in identity_keys) == identity]
            if len(matches) == 1:
                return matches[0]
            if oid_identity is not None:
                oid_matches = [
                    item for item in avail
                    if item.get("focused")
                    and (item.get("app"), item.get("pid"), item.get("oid")) == oid_identity
                ]
                if len(oid_matches) == 1:
                    return oid_matches[0]
            return None

        if not field.get("focused"):
            self._run("tap", reference, "--after", "none", timeout=15)
            deadline = monotonic() + 5
            with self._no_read_retry():
                while True:
                    try:
                        snapshot = self._snapshot(timeout=15)
                    except CommandError as err:
                        if not (err.retryable or err.status in (503, 504)) or monotonic() >= deadline:
                            raise
                        sleep(0.15)
                        continue
                    field = matching_focus(snapshot)
                    if field is not None:
                        reference = f'@{field["ref"]}'
                        identity = tuple(field.get(key) for key in identity_keys)
                        break
                    if monotonic() >= deadline:
                        raise CommandError("element_not_actionable", denied, 422)
                    sleep(0.15)

        def find_same_plain(snapshot):
            avail = available(snapshot)
            matches = [item for item in avail if tuple(item.get(key) for key in identity_keys) == identity]
            if len(matches) == 1:
                return matches[0]
            if oid_identity is not None:
                oid_matches = [
                    item for item in avail
                    if (item.get("app"), item.get("pid"), item.get("oid")) == oid_identity
                ]
                if len(oid_matches) == 1:
                    return oid_matches[0]
            return None

        if self._is_secure_focus(self._native_focus(snapshot, field)):
            raise CommandError("element_not_actionable", denied, 422)

        def update_plain_field(new_field):
            nonlocal field, reference, identity
            field = new_field
            reference = f'@{field["ref"]}'
            identity = tuple(field.get(key) for key in identity_keys)
            return reference

        self._run_verified_type_with_recovery(
            entry=entry,
            clear=True,
            reference=reference,
            find_field=find_same_plain,
            focused_field=matching_focus,
            on_field_updated=update_plain_field,
            expect_secure=False,
            denied_message=denied,
        )
        deadline = monotonic() + 5
        with self._no_read_retry():
            while True:
                try:
                    snapshot = self._snapshot(timeout=15)
                    observed = matching_focus(snapshot)
                    focus = self._native_focus(snapshot, observed) if observed is not None else None
                except CommandError as err:
                    if not (err.retryable or err.status in (503, 504)) or monotonic() >= deadline:
                        raise
                    sleep(0.12)
                    continue
                if focus is None or self._is_secure_focus(focus):
                    raise CommandError("element_not_actionable", "The verified text target lost focus or changed.", 422)
                keyinput_bound = focus.get("kind") == "keyinput" and "value" not in focus
                if entry == "" and _reads_empty(observed, focus):
                    return {"ok": True, "verified": True, "method": "native"}
                if observed.get("value", "") == entry and (focus.get("value", "") == entry or keyinput_bound):
                    return {"ok": True, "verified": True, "method": "native"}
                if monotonic() >= deadline:
                    raise CommandError("text_mismatch", "The native field value did not match the replacement.", 422)
                sleep(0.12)

    def try_semantic_toggle(self, node, snapshot):
        application = node.get("owner_app")
        identifier = node.get("accessibility_id")
        value = node.get("value")
        if (not self.switch_drag or node.get("role") != "switch" or not identifier or value not in ("0", "1")
                or application not in self.app_ids or snapshot.get("foreground_app") != application
                or not node.get("visible") or not node.get("enabled") or snapshot.get("truncated")):
            return None
        matches = [item["id"] for item in snapshot["nodes"] if item.get("owner_app") == application
                   and item.get("accessibility_id") == identifier and item.get("visible")]
        if matches != [node["id"]]:
            return None
        bounds = node["bounds"]
        width = bounds["width"]
        if width < 20 or bounds["height"] < 12:
            return None
        left = bounds["x"] + width // 5
        right = bounds["x"] + 4 * width // 5
        y = bounds["y"] + bounds["height"] // 2
        start_x, end_x = (left, right) if value == "0" else (right, left)
        self.execute("pointer.drag", {"x": start_x, "y": y, "end_x": end_x, "end_y": y,
                                      "hold_ms": 110, "duration_ms": 450})
        expected = "1" if value == "0" else "0"
        deadline = monotonic() + 12
        with self._no_read_retry():
            while monotonic() < deadline:
                try:
                    current = self._snapshot()
                except CommandError as err:
                    if not (err.retryable or err.status in (503, 504)) or monotonic() >= deadline:
                        raise
                    sleep(0.15)
                    continue
                if current.get("phone") != self.device or current.get("front", [])[:1] != [application]:
                    raise CommandError("element_not_actionable", "The original switch app left the foreground.", 422)
                switches = [item for item in current["elements"] if item.get("app") == application
                            and item.get("id") == identifier and item.get("role") == "switch"
                            and not any(item.get(flag) for flag in ("ocr", "covered", "offscreen"))]
                if len(switches) == 1 and switches[0].get("value") == expected:
                    return {"ok": True, "source": "x86sim-switch-drag"}
                sleep(0.15)
        raise CommandError("element_not_actionable", "The native switch did not reach the requested state.", 422)

    @staticmethod
    def _is_retryable_tap_error(error):
        """True iff *error* is a strictly pre-delivery x86sim `tap` failure safe to recover (#176)."""
        if not isinstance(error, CommandError) or error.code != "backend_failed":
            return False
        details = error.details if isinstance(error.details, dict) else {}
        return details.get("operation") == "tap" and details.get("pre_delivery") is True

    def _tap_ref_with_recovery(
        self,
        reference,
        *,
        owner_app,
        identifier,
        is_remote_picker,
        expected_role=None,
        expected_label=None,
        expected_bounds=None,
    ):
        """Invoke `x86sim tap @ref --after none`, recovering pre-delivery ref shifts/transient
        failures or translating vanished/covered elements to 409/422 instead of opaque 503 (#176).

        Never retries `tap` unless a fresh snapshot succeeded, passed lock/foreground checks,
        and uniquely re-verified the target element.
        """
        cur_ref = reference
        attempt = 0
        while True:
            try:
                self._run("tap", f"@{cur_ref}", "--after", "none")
                return
            except CommandError as err:
                if not self._is_retryable_tap_error(err):
                    raise
                reason = (err.details or {}).get("backend_reason") or "tap_ref_missing"
                if attempt >= TAP_PRE_DELIVERY_RETRIES:
                    if reason in ("tap_ref_missing", "tap_not_found", "tap_app_gone"):
                        raise CommandError(
                            "stale_snapshot",
                            "The target element changed or disappeared before tap delivery.",
                            409,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=True,
                        ) from None
                    if reason in ("tap_covered", "tap_covered_by_keyboard", "tap_out_of_view"):
                        raise CommandError(
                            "element_not_actionable",
                            "The target element is covered or out of view.",
                            422,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=False,
                        ) from None
                    raise
                recovered = False
                while attempt < TAP_PRE_DELIVERY_RETRIES:
                    attempt += 1
                    sleep(TAP_RETRY_BASE_S * attempt)
                    try:
                        snap = self._snapshot(timeout=15, retry=False)
                    except CommandError as snap_err:
                        if snap_err.retryable or snap_err.status in (503, 504):
                            if attempt < TAP_PRE_DELIVERY_RETRIES:
                                continue
                            raise err from None
                        raise
                    if snap.get("phone") != self.device or snap.get("locked"):
                        raise CommandError(
                            "element_not_actionable",
                            "The simulator is locked or unavailable.",
                            422,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=False,
                        ) from None
                    front = snap.get("front") or []
                    if is_remote_picker:
                        if front and front[0] not in self.app_ids and classify_remote_picker(front[0]) is None:
                            raise CommandError(
                                "element_not_actionable",
                                "The target app is no longer in the foreground.",
                                422,
                                details={"reason": reason, "element_id": cur_ref},
                                retryable=False,
                            ) from None
                    elif not front or front[0] != owner_app:
                        raise CommandError(
                            "element_not_actionable",
                            "The target app is no longer in the foreground.",
                            422,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=False,
                        ) from None
                    if is_remote_picker and not identifier:
                        if reason in ("tap_covered", "tap_covered_by_keyboard", "tap_out_of_view"):
                            raise CommandError(
                                "element_not_actionable",
                                "The target element is covered or out of view.",
                                422,
                                details={"reason": reason, "element_id": cur_ref},
                                retryable=False,
                            ) from None
                        if reason != "tap_snapshot_unavailable":
                            raise CommandError(
                                "stale_snapshot",
                                "The target element changed or disappeared before tap delivery.",
                                409,
                                details={"reason": reason, "element_id": cur_ref},
                                retryable=True,
                            ) from None
                        same_ref = [
                            item for item in (snap.get("elements") or ())
                            if item.get("ref") == cur_ref and item.get("app") == owner_app
                            and not item.get("ocr")
                        ]
                        if same_ref and (expected_role is not None or expected_label is not None or expected_bounds is not None):
                            verified = []
                            for item in same_ref:
                                item_role = {"securefield": "textfield"}.get(item.get("role"), item.get("role"))
                                if expected_role is not None and item_role != expected_role:
                                    continue
                                if expected_label is not None and (item.get("label") or "") != expected_label:
                                    continue
                                if isinstance(expected_bounds, dict) and isinstance(item.get("frame"), list) and len(item["frame"]) == 4:
                                    ecx = expected_bounds.get("x", 0) + expected_bounds.get("width", 0) / 2.0
                                    ecy = expected_bounds.get("y", 0) + expected_bounds.get("height", 0) / 2.0
                                    fcx = item["frame"][0] + item["frame"][2] / 2.0
                                    fcy = item["frame"][1] + item["frame"][3] / 2.0
                                    if abs(ecx - fcx) > 24.0 or abs(ecy - fcy) > 24.0:
                                        continue
                                verified.append(item)
                            same_ref = verified
                        if not same_ref:
                            if attempt < TAP_PRE_DELIVERY_RETRIES:
                                continue
                            raise CommandError(
                                "stale_snapshot",
                                "The target element is no longer on screen.",
                                409,
                                details={"reason": reason, "element_id": cur_ref},
                                retryable=True,
                            ) from None
                        actionable = [
                            item for item in same_ref
                            if not item.get("offscreen") and not item.get("covered") and item.get("enabled", True)
                        ]
                        if len(actionable) != 1:
                            raise CommandError(
                                "element_not_actionable",
                                "The target element is covered, offscreen, or disabled.",
                                422,
                                details={"reason": reason, "element_id": cur_ref},
                                retryable=False,
                            ) from None
                        recovered = True
                        break
                    id_matches = [
                        item for item in (snap.get("elements") or ())
                        if item.get("app") == owner_app and item.get("id") == identifier
                        and not item.get("ocr")
                        and isinstance(item.get("ref"), str) and re.fullmatch(r"e[0-9]+", item["ref"])
                    ]
                    if not id_matches:
                        if reason == "tap_snapshot_unavailable" and attempt < TAP_PRE_DELIVERY_RETRIES:
                            continue
                        raise CommandError(
                            "stale_snapshot",
                            "The target element is no longer on screen.",
                            409,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=True,
                        ) from None
                    actionable = [
                        item for item in id_matches
                        if not item.get("offscreen") and not item.get("covered") and item.get("enabled", True)
                    ]
                    if not actionable:
                        raise CommandError(
                            "element_not_actionable",
                            "The target element is covered, offscreen, or disabled.",
                            422,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=False,
                        ) from None
                    if len(actionable) != 1:
                        raise CommandError(
                            "stale_snapshot",
                            "The target element changed and is no longer unique.",
                            409,
                            details={"reason": reason, "element_id": cur_ref},
                            retryable=True,
                        ) from None
                    cur_ref = actionable[0]["ref"]
                    recovered = True
                    break
                if not recovered:
                    raise err from None

    def try_semantic_click(self, node, snapshot, *, force=False):
        application = node.get("owner_app")
        identifier = node.get("accessibility_id")
        reference = node.get("id")
        is_remote_picker = bool(node.get("remote")) or classify_remote_picker(application) is not None
        if snapshot.get("truncated") or not isinstance(reference, str) or not re.fullmatch(r"e[0-9]+", reference):
            return None

        if is_remote_picker:
            # Allow actionable remote-XPC system pickers (Files / Photos / Contacts) hosted over an allowed app (#88).
            fg = snapshot.get("foreground_app") or ""
            if fg and fg not in self.app_ids and classify_remote_picker(fg) is None:
                return None
            if not node.get("visible") or not node.get("enabled", True):
                return None
            started = monotonic()
            if self.direct_tap and self.viewport is not None and self.capture_size is not None:
                bounds = node.get("bounds") or {}
                cx = round(bounds.get("x", 0) + bounds.get("width", 0) / 2)
                cy = round(bounds.get("y", 0) + bounds.get("height", 0) / 2)
                px, py = self._pixels(cx, cy)
                self._run("tap", px, py)
                return {
                    "ok": True,
                    "source": "x86sim-remote-picker-pixel-tap",
                    "picker_kind": node.get("picker_kind") or classify_remote_picker(application),
                    "dispatch_ms": round((monotonic() - started) * 1000, 2),
                }
            self._tap_ref_with_recovery(
                reference,
                owner_app=application,
                identifier=identifier,
                is_remote_picker=True,
                expected_role=node.get("role"),
                expected_label=node.get("label"),
                expected_bounds=node.get("bounds"),
            )
            return {
                "ok": True,
                "source": "x86sim-remote-picker-element",
                "picker_kind": node.get("picker_kind") or classify_remote_picker(application),
                "dispatch_ms": round((monotonic() - started) * 1000, 2),
            }

        if application not in self.app_ids or not identifier:
            return None
        if snapshot.get("foreground_app") != application:
            raise CommandError("element_not_actionable", "The target app is no longer in the foreground.", 422)
        matches = [
            candidate["id"] for candidate in snapshot["nodes"]
            if candidate.get("owner_app") == application and candidate.get("accessibility_id") == identifier
            and candidate.get("visible") and candidate.get("enabled", True)
        ]
        if matches != [reference]:
            return None
        started = monotonic()
        if self.direct_tap and self.viewport is not None and self.capture_size is not None:
            bounds = node.get("bounds") or {}
            cx = round(bounds.get("x", 0) + bounds.get("width", 0) / 2)
            cy = round(bounds.get("y", 0) + bounds.get("height", 0) / 2)
            px, py = self._pixels(cx, cy)
            self._run("tap", px, py)
            return {
                "ok": True,
                "source": "x86sim-direct-pixel-tap",
                "dispatch_ms": round((monotonic() - started) * 1000, 2),
            }
        self._tap_ref_with_recovery(
            reference, owner_app=application, identifier=identifier, is_remote_picker=False
        )
        return {
            "ok": True,
            "source": "x86sim-native-element",
            "dispatch_ms": round((monotonic() - started) * 1000, 2),
        }

    def execute(self, command, params):
        if command == "device.info":
            width, height = self.viewport or (0, 0)
            return {"platform": "ios", "device_id": self.device, "form_factor_hardware": "simulator",
                    "driver": {"name": "ios_x86sim"}, "viewport": {"width": width, "height": height},
                    "capabilities": sorted(self.capabilities())}
        if command == "device.biometric":
            return self._biometric(params)
        if command == "device.rotate":
            return self._rotate(params["direction"], params.get("wait_settled_ms", 4000))
        if command == "device.orientation":
            return self._set_orientation(params["orientation"], params.get("wait_settled_ms", 4000))
        if command == "tree.snapshot":
            return self._tree(params)
        if command in ("pointer.click", "pointer.double_tap"):
            count = 2 if command == "pointer.double_tap" else params.get("count", 1)
            hold_ms = int(params.get("hold_ms", 0) or 0)
            if params.get("button", "left") != "left" or count not in (1, 2) or hold_ms < 0:
                raise CommandError("invalid_arguments", "x86Sim supports left-button single or double taps.")
            x, y = params["x"], params["y"]
            self._validate_point(x, y)
            started = monotonic()
            point = f"{x} {y}"
            if hold_ms >= 100:
                self._run("long-press", point, "--ms", str(hold_ms), "--after", "none")
                if count == 2:
                    sleep(params.get("interval_ms", 60) / 1000)
                    self._run("long-press", point, "--ms", str(hold_ms), "--after", "none")
            elif self.direct_tap:
                px, py = self._pixels(x, y)
                self._run("tap", px, py)
                if count == 2:
                    sleep(params.get("interval_ms", 60) / 1000)
                    self._run("tap", px, py)
            else:
                self._run("tap", point, "--after", "none")
                if count == 2:
                    sleep(params.get("interval_ms", 60) / 1000)
                    try:
                        self._run("tap", point, "--after", "none")
                    except CommandError as err:
                        # Tap #1 already landed: never mark a 2nd-tap failure retryable or pre-delivery.
                        details = dict(err.details or {})
                        if err.retryable or details.get("pre_delivery"):
                            details["pre_delivery"] = False
                            raise CommandError(
                                err.code,
                                str(err),
                                err.status,
                                details=details,
                                retryable=False,
                            ) from None
                        raise
            return {"ok": True, "x": x, "y": y, "dispatch_ms": round((monotonic() - started) * 1000, 2)}
        if command == "pointer.scroll":
            if params.get("button", "left") != "left":
                raise CommandError("invalid_arguments", "x86Sim uses touch input for scrolling.")
            x, y = params["x"], params["y"]
            self._validate_point(x, y)
            width, height = self.viewport
            end_x = min(width - 1, max(0, x - params.get("dx", 0) * 64))
            end_y = min(height - 1, max(0, y - params.get("dy", 0) * 64))
            if end_x != x or end_y != y:
                start = self._pixels(x, y)
                end = self._pixels(end_x, end_y)
                self._run("swipe", *start, *end, str(params.get("duration_ms", 400)))
            return {"ok": True}
        if command == "pointer.swipe":
            if "steps" in params:
                raise CommandError("invalid_arguments", "x86Sim controls the swipe interpolation.")
            start = self._pixels(params["x"], params["y"])
            end = self._pixels(params["end_x"], params["end_y"])
            self._run("swipe", *start, *end, str(params.get("duration_ms", 400)))
            return {"ok": True}
        if command == "pointer.pinch":
            x, y, end_x, end_y = (params[name] for name in ("x", "y", "end_x", "end_y"))
            start_px, _ = self._pixels(x, y)
            end_px, _ = self._pixels(end_x, end_y)
            center_x = self.viewport[0] // 2
            if y != end_y or (x - center_x) * (end_x - center_x) <= 0 or x == end_x:
                raise CommandError("invalid_arguments", "x86Sim pinch requires a horizontal movement on one side of the screen center.")
            center_px, center_y_px = self._pixels(center_x, y)
            start_radius = str(abs(int(start_px) - int(center_px)))
            end_radius = str(abs(int(end_px) - int(center_px)))
            self._run("pinch", center_px, center_y_px, start_radius, end_radius,
                      str(max(100, params.get("duration_ms", 500))))
            return {"ok": True}
        if command == "pointer.drag":
            if (params.get("button", "left") != "left" or params.get("end_hold_ms", 0)
                    or "steps" in params or "points" in params):
                raise CommandError("invalid_arguments", "This x86Sim route supports a straight touch drag.")
            x, y, end_x, end_y = (params[name] for name in ("x", "y", "end_x", "end_y"))
            self._validate_point(x, y)
            self._validate_point(end_x, end_y)
            self._run("drag", f"{x},{y}", f"{end_x},{end_y}",
                      "--hold", str(params.get("hold_ms", 160)),
                      "--ms", str(params.get("duration_ms", 650)), "--after", "none")
            return {"ok": True}
        if command == "pointer.long_press":
            x, y = params["x"], params["y"]
            self._validate_point(x, y)
            self._run("long-press", f"{x} {y}", "--ms", str(params.get("duration_ms", 800)), "--after", "none")
            return {"ok": True}
        if command == "text.replace":
            return self.replace_text(params)
        if command in ("clipboard.get", "clipboard.set"):
            return self._pasteboard(command, params)
        if command == "text.clear":
            if params.get("_sensitive"):
                return self.secure_entry("", clear=True)
            return self.replace_text({"text": ""})
        if command == "text.insert" and params.get("_sensitive"):
            # The session aimed this at a password element and focused it (#130).
            if params.get("method", "auto") == "clipboard":
                raise CommandError("invalid_arguments", "x86Sim secure entry types the text natively.")
            return self.secure_entry(params["text"], clear=bool(params.get("replace")))
        if command == "text.insert" and params.get("replace"):
            return self.replace_text(params)
        if command == "text.insert":
            entry = params["text"]
            if (params.get("_sensitive") or params.get("replace") or params.get("verify_text")
                    or params.get("method", "auto") == "clipboard"
                    or not 1 <= len(entry) <= 256 or not entry.isprintable() or entry.startswith("-")
                    or (not self.target_text and not entry.isascii())):
                raise CommandError("invalid_arguments", "This x86Sim route supports appending non-sensitive printable text.")
            field = self._focused_plain_text(wait_s=TEXT_FOCUS_WAIT_S)
            oid_val = field.get("oid")
            orig_oid_identity = (
                (field.get("app"), field.get("pid"), oid_val)
                if isinstance(oid_val, str) and oid_val else None
            )
            orig_fallback_identity = (
                field.get("app"), field.get("pid"), field.get("ref"),
                field.get("id"), field.get("label"), field.get("role"),
            )
            for attempt in range(TYPE_PRE_DELIVERY_RETRIES + 1):
                if self.target_text:
                    reference = field.get("ref", "")
                    if not isinstance(reference, str) or not re.fullmatch(r"e[0-9]+", reference):
                        raise CommandError("element_not_actionable", "The focused field has no native reference.", 422)
                    cmd_args = ("type", "--into", f"@{reference}", "--after", "none", entry)
                elif self.text_command == "type":
                    cmd_args = ("type", "--after", "none", entry)
                else:
                    cmd_args = (self.text_command, entry)
                try:
                    self._run(*cmd_args)
                    break
                except CommandError as err:
                    if (self.text_command != "type"
                            or attempt >= TYPE_PRE_DELIVERY_RETRIES
                            or not self._is_retryable_type_error(err, has_after_snapshot=False)):
                        raise
                    reason = (err.details or {}).get("backend_reason")
                    sleep(TYPE_RETRY_BASE_S * (attempt + 1))
                    if (orig_oid_identity is not None
                            and reason in ("target_changed", "covered_by_keyboard", "focus_target_changed")):
                        try:
                            snap = self._snapshot(timeout=15)
                        except CommandError as snap_err:
                            if not (snap_err.retryable or snap_err.status in (503, 504)):
                                raise
                            snap = None
                        if (snap is not None and snap.get("phone") == self.device and not snap.get("locked")
                                and (snap.get("front") or [])[:1] == [field.get("app")]
                                and field.get("app") in self.app_ids):
                            matches = [
                                item for item in snap.get("elements") or ()
                                if (item.get("app"), item.get("pid"), item.get("oid")) == orig_oid_identity
                                and item.get("role") in TEXT_ROLES
                                and item.get("enabled", True)
                                and item.get("id") not in self.secure_field_ids
                            ]
                            if (len(matches) == 1 and matches[0].get("covered")
                                    and self._covered_only_by_keyboard(snap, matches[0])):
                                self._scroll_field_clear_of_keyboard(snap, matches[0])
                    try:
                        refreshed = self._focused_plain_text(wait_s=TEXT_FOCUS_WAIT_S)
                    except CommandError as focus_err:
                        if focus_err.status == 422:
                            # Keep fail-closed 422 if focus moved to a secure field; else preserve original 503.
                            try:
                                check_snap = self._snapshot(timeout=15)
                                native_sec = self._native_secure_field(check_snap)
                            except CommandError:
                                raise err from None
                            if native_sec is not None:
                                raise focus_err from None
                            front = check_snap.get("front") or []
                            if front and front[0] in self.app_ids and any(
                                item.get("app") == front[0] and item.get("focused")
                                and (item.get("role") == "securefield" or item.get("id") in self.secure_field_ids)
                                for item in check_snap.get("elements") or ()
                            ):
                                raise focus_err from None
                            raise err from None
                        if focus_err.retryable or focus_err.status in (503, 504):
                            raise err from None
                        raise
                    if orig_oid_identity is not None:
                        same_field = (refreshed.get("app"), refreshed.get("pid"), refreshed.get("oid")) == orig_oid_identity
                    else:
                        same_field = (
                            refreshed.get("oid") in (None, "")
                            and (
                                refreshed.get("app"), refreshed.get("pid"), refreshed.get("ref"),
                                refreshed.get("id"), refreshed.get("label"), refreshed.get("role"),
                            ) == orig_fallback_identity
                        )
                    if not same_field:
                        raise err from None
                    field = refreshed
            return {"ok": True}
        if command == "keyboard.visible":
            return self._keyboard_visible()
        if command == "keyboard.dismiss":
            return self._dismiss_keyboard()
        if command == "keyboard.press":
            keys = params["keys"]
            if len(keys) != 1 or not isinstance(keys[0], str):
                raise CommandError("invalid_arguments", "This x86Sim route supports single named keys.")
            key_name = keys[0].strip().lower()
            if key_name in HID_GLOBAL_KEYS:
                self._run("key", HID_GLOBAL_KEYS[key_name])
                return {"ok": True}
            if key_name in HID_TEXT_KEYS:
                self._focused_plain_text()
                self._run("key", HID_TEXT_KEYS[key_name])
                return {"ok": True}
            raise CommandError(
                "invalid_arguments",
                f"Unsupported x86Sim key {keys[0]!r}; supported keys: return, enter, escape, tab, space, backspace, delete, arrow keys, home, end, page_up, page_down.",
            )
        if command in ("app.launch", "app.terminate", "app.status", "app.install",
                       "app.background", "app.foreground", "app.wait_ready", "app.restart"):
            app_id = params["id"]
            if app_id not in self.app_ids:
                raise CommandError("app_not_allowed", "The app is outside UI_TEST_APP_IDS.", 403)
            if command == "app.status":
                return self._app_status(app_id, timeout=70 if self.long_install else 15)
            if command == "app.install":
                return self._install(app_id)
            if command in ("app.background", "app.foreground"):
                return self._move_app(app_id, foreground=command == "app.foreground",
                                      wait_ready=params.get("wait_ready", False),
                                      timeout=params.get("timeout_ms", 15000) / 1000)
            if command == "app.wait_ready":
                return self._wait_ready(app_id, deadline=monotonic() + params.get("timeout_ms", 15000) / 1000,
                                        require_tree=params.get("require_tree", True),
                                        stable_ms=params.get("stable_ms", 250))
            if command == "app.restart":
                return self._restart(app_id, wait_ready=params.get("wait_ready", True),
                                     timeout=params.get("timeout_ms", 60000) / 1000)
            timeout = 70 if command == "app.terminate" else params.get("timeout_ms", 30000) / 1000
            started = monotonic()
            self._run(command.split(".")[1], app_id, timeout=timeout)
            if command == "app.launch" and params.get("wait_ready"):
                return {"id": app_id, **self._wait_ready(app_id, deadline=started + timeout)}
            return {"ok": True, "id": app_id}
        raise CommandError("unsupported_command", "This command is unavailable on the x86Sim backend.")

    def pointer(self, kind, points, duration):
        x, y = points[0]
        if kind == "click":
            return self.execute("pointer.click", {"x": x, "y": y})
        if kind == "swipe":
            end_x, end_y = points[1]
            return self.execute("pointer.swipe", {
                "x": x, "y": y, "end_x": end_x, "end_y": end_y, "duration_ms": round(duration * 1000),
            })
        raise CommandError("unsupported_command", "Use a supported x86Sim touch operation.")

    def type_text(self, entry):
        return self.execute("text.insert", {"text": entry})
