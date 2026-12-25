"""macOS privacy (TCC) checks for runner sessions, and the runner agent's Accessibility Access alert (#126).

Every check here is silent. The session never calls a TCC request that can show a prompt: no prompting
trust check, and no request for event-posting or screen-capture access.

On a GitHub-hosted macOS runner every job process is attributed to the runner agent
(`/opt/hca/hosted-compute-agent`), which the image grants Accessibility and screen capture. Detaching the
session with `start_new_session` keeps that attribution. If tccd fails to match that grant, a request made
under the agent shows the system alert "“hosted-compute-agent” would like to control this computer using
accessibility features" over the app under test, and nothing on the runner answers it. The alert belongs to
the `universalAccessAuthWarn` system process. Ending that process closes the alert without an answer: the
stored TCC decision is unchanged and a later request is not denied. Pressing Deny would store a denial
for the agent and break Accessibility for the rest of the job, so the session never presses a button.
"""
import ctypes
from collections import deque
import os
import platform
import signal
import time

ALERT_PROCESS = "universalaccessauthwarn"
ALERT_MIN_SIZE = (120, 80)
ENV = "UI_TEST_DISMISS_ACCESSIBILITY_PROMPT"


def dismissal_enabled(environ=None):
    """`1` always closes the alert, `0` never does. The default `auto` closes it only in GitHub Actions jobs."""
    environ = os.environ if environ is None else environ
    value = str(environ.get(ENV, "auto")).strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    return str(environ.get("GITHUB_ACTIONS", "")).lower() == "true"


def _process_path(pid, libc=None):
    try:
        libc = libc or ctypes.CDLL(None)
        buffer = ctypes.create_string_buffer(4096)
        if libc.proc_pidpath(int(pid), buffer, 4096) <= 0:
            return None
        return buffer.value.decode("utf-8", errors="replace")
    except (AttributeError, OSError, ValueError):
        return None


def responsible_process(pid=None, libc=None):
    """Return the process TCC attributes `pid` to, as {pid, path}, or None where macOS does not say."""
    try:
        libc = libc or ctypes.CDLL(None)
        lookup = libc.responsibility_get_pid_responsible_for_pid
        lookup.restype = ctypes.c_int
        lookup.argtypes = [ctypes.c_int]
        owner = int(lookup(int(os.getpid() if pid is None else pid)))
    except (AttributeError, OSError, ValueError):
        return None
    if owner <= 0:
        return None
    return {"pid": owner, "path": _process_path(owner, libc)}


def preflight(ax=None, quartz=None, libc=None):
    """Silently report Accessibility, event-posting and screen-capture access, and the responsible process."""
    result = {"accessibility": None, "post_event": None, "screen_capture": None, "responsible_process": None}
    try:
        if ax is None:
            from ApplicationServices import AXIsProcessTrusted as ax
        result["accessibility"] = bool(ax())
    except (ImportError, AttributeError, OSError):
        pass
    try:
        if quartz is None:
            import Quartz as quartz
        for key, name in (("post_event", "CGPreflightPostEventAccess"),
                          ("screen_capture", "CGPreflightScreenCaptureAccess")):
            check = getattr(quartz, name, None)
            if check is not None:
                result[key] = bool(check())
    except (ImportError, OSError):
        pass
    result["responsible_process"] = responsible_process(libc=libc)
    return result


def describe(report):
    words = {True: "granted", False: "NOT granted", None: "unknown"}
    owner = (report.get("responsible_process") or {}).get("path") or "unknown"
    return (f"macOS privacy preflight (silent): accessibility {words[report.get('accessibility')]}, "
            f"event posting {words[report.get('post_event')]}, screen capture {words[report.get('screen_capture')]}; "
            f"TCC responsible process {owner}.")


def find_alerts(windows=None):
    """Return the on-screen Accessibility Access alert windows as [{pid, bounds}]. Takes about a millisecond."""
    if windows is None:
        if platform.system() != "Darwin":
            return []
        try:
            from contextlib import nullcontext
            import Quartz
            try:
                import objc
                pool_ctx = objc.autorelease_pool()
            except Exception:
                pool_ctx = nullcontext()
            with pool_ctx:
                raw_windows = Quartz.CGWindowListCopyWindowInfo(
                    Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
                    Quartz.kCGNullWindowID) or ()
                # Copy plain Python fields before leaving the autorelease pool.
                windows = [
                    {
                        "kCGWindowOwnerName": str(w.get("kCGWindowOwnerName") or ""),
                        "kCGWindowOwnerPID": int(w.get("kCGWindowOwnerPID") or 0),
                        "kCGWindowBounds": {
                            k: float((w.get("kCGWindowBounds") or {}).get(k) or 0)
                            for k in ("X", "Y", "Width", "Height")
                        },
                    }
                    for w in raw_windows
                ]
        except Exception:
            return []
    found = []
    for window in windows:
        if str(window.get("kCGWindowOwnerName") or "").lower() != ALERT_PROCESS:
            continue
        bounds = window.get("kCGWindowBounds") or {}
        width, height = float(bounds.get("Width") or 0), float(bounds.get("Height") or 0)
        pid = int(window.get("kCGWindowOwnerPID") or 0)
        if pid > 0 and width >= ALERT_MIN_SIZE[0] and height >= ALERT_MIN_SIZE[1]:
            found.append({"pid": pid, "bounds": {"x": float(bounds.get("X") or 0), "y": float(bounds.get("Y") or 0),
                                                  "width": width, "height": height}})
    return found


REQUEST_MARKER = "would like to control"
TEXT_ATTRIBUTES = ("AXValue", "AXTitle", "AXDescription")


def alert_texts(pid, ax_module=None, limit=120):
    """Texts in the alert's windows, breadth first, when Accessibility allows reading them.

    The walk starts at the application's AXWindows: its menu bar alone holds dozens of items.
    """
    texts = []
    try:
        if ax_module is None:
            import ApplicationServices as ax_module
        app = ax_module.AXUIElementCreateApplication(int(pid))
        set_timeout = getattr(ax_module, "AXUIElementSetMessagingTimeout", None)
        if callable(set_timeout):
            try:
                set_timeout(app, 0.3)
            except Exception:
                pass
        err, windows = ax_module.AXUIElementCopyAttributeValue(app, "AXWindows", None)
        pending = deque(windows if err == 0 and windows else [])
        visited = 0
        while pending and visited < limit:
            element = pending.popleft()
            visited += 1
            for attribute in TEXT_ATTRIBUTES:
                err, value = ax_module.AXUIElementCopyAttributeValue(element, attribute, None)
                if err == 0 and isinstance(value, str) and value.strip():
                    texts.append(str(value))
            err, children = ax_module.AXUIElementCopyAttributeValue(element, "AXChildren", None)
            if err == 0 and children:
                pending.extend(children)
    except Exception:
        pass
    return texts


def alert_requester(pid, ax_module=None):
    """Read the name the alert quotes ("“X” would like to control this computer ..."), when Accessibility allows."""
    for text in alert_texts(pid, ax_module):
        if REQUEST_MARKER in text:
            name = text.split(REQUEST_MARKER, 1)[0].strip().strip("“”\"'„«» ")
            return name or None
    return None


def is_alert_executable(path):
    """True for Apple's alert process, which lives under /System (it is universalAccessAuthWarn on macOS 26)."""
    return bool(path) and path.startswith("/System/") and os.path.basename(path).lower() == ALERT_PROCESS


def dismiss_alerts(*, find=find_alerts, kill=os.kill, sleep=time.sleep, process_path=_process_path,
                   requester=alert_requester, settle_s=1.0):
    """Close the on-screen Accessibility Access alert without answering it. Returns an event dict or None.

    Only a process that owns the alert window and whose executable is Apple's universalAccessAuthWarn is ended.
    """
    alerts = find()
    if not alerts:
        return None
    event = {"kind": "accessibility_access_alert", "requester": None, "closed": False, "pids": [],
             "bounds": alerts[0]["bounds"]}
    for pid in sorted({alert["pid"] for alert in alerts}):
        path = process_path(pid)
        if not is_alert_executable(path):
            event["error"] = f"pid {pid} is not Apple's UniversalAccessAuthWarn ({path or 'unknown path'})"
            continue
        if event["requester"] is None:
            event["requester"] = requester(pid)
        try:
            kill(pid, signal.SIGTERM)
            event["pids"].append(pid)
        except ProcessLookupError:
            event["pids"].append(pid)
        except OSError as exc:
            event["error"] = f"could not end pid {pid}: {exc}"
    if event["pids"]:
        waited = 0.0
        while waited < settle_s:
            sleep(0.1)
            waited += 0.1
            if not find():
                event["closed"] = True
                break
    return event


def log_line(event):
    who = f"“{event['requester']}”" if event.get("requester") else "the runner agent"
    if event.get("closed"):
        return (f"Closed the macOS Accessibility Access alert for {who} without answering it; "
                "no TCC decision was stored (#126).")
    return f"A macOS Accessibility Access alert for {who} is on screen and could not be closed: {event.get('error', 'still visible')}."
