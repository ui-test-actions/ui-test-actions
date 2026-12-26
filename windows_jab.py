"""Windows Java Access Bridge (JAB) semantic accessibility provider for JVM & Compose Desktop apps.

Compose Multiplatform Desktop and Java Swing/AWT applications on Windows expose their
accessibility hierarchy through Java Access Bridge (`WindowsAccessBridge-64.dll`), whereas
UI Automation sees only the top-level `SunAwtFrame` window and a bare client pane.

Requirements for target JVM applications:
- Bundle the `jdk.accessibility` module in custom `jlink` runtimes.
- Enable the bridge on the Windows host via `jabswitch -enable`.
"""

from __future__ import annotations

from collections import deque
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import platform
import queue
import shutil
import threading
import time


MAX_STRING_SIZE = 1024
SHORT_STRING_SIZE = 256
MAX_ACTION_INFO = 256
MAX_ACTIONS_TO_DO = 32

_JVM_WINDOW_CLASS_PREFIXES = (
    "SunAwtFrame",
    "SunAwtDialog",
    "SunAwtWindow",
    "SunAwtCanvas",
    "GlassWndClass",
)

_JAB_ROLE_MAP = {
    "push button": "button",
    "button": "button",
    "toggle button": "checkbox",
    "check box": "checkbox",
    "radio button": "radio",
    "text": "textbox",
    "editbar": "textbox",
    "password text": "textbox",
    "label": "text",
    "frame": "window",
    "internal frame": "window",
    "window": "window",
    "dialog": "dialog",
    "alert": "alert",
    "panel": "group",
    "filler": "group",
    "layered pane": "group",
    "root pane": "group",
    "glass pane": "group",
    "option pane": "dialog",
    "scroll pane": "scrollarea",
    "viewport": "group",
    "list": "list",
    "table": "list",
    "tree": "list",
    "list item": "listitem",
    "table cell": "listitem",
    "page tab": "tab",
    "page tab list": "tablist",
    "slider": "slider",
    "progress bar": "progress",
    "combo box": "combobox",
    "menu": "menu",
    "popup menu": "menu",
    "menu bar": "menubar",
    "menu item": "menuitem",
    "check box menu item": "menuitem",
    "radio button menu item": "menuitem",
    "hyperlink": "link",
    "icon": "image",
    "tool bar": "toolbar",
    "status bar": "status",
    "separator": "separator",
    "split pane": "group",
    "scroll bar": "scrollbar",
    "canvas": "image",
    "heading": "heading",
}


class AccessibleContextInfo(ctypes.Structure):
    """64-bit `WindowsAccessBridge-64.dll` AccessibleContextInfo layout."""

    _fields_ = [
        ("name", ctypes.c_wchar * MAX_STRING_SIZE),
        ("description", ctypes.c_wchar * MAX_STRING_SIZE),
        ("role", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("role_en_US", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("states", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("states_en_US", ctypes.c_wchar * SHORT_STRING_SIZE),
        ("indexInParent", ctypes.c_int32),
        ("childrenCount", ctypes.c_int32),
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
        ("width", ctypes.c_int32),
        ("height", ctypes.c_int32),
        ("accessibleComponent", ctypes.c_int32),
        ("accessibleAction", ctypes.c_int32),
        ("accessibleSelection", ctypes.c_int32),
        ("accessibleText", ctypes.c_int32),
        ("accessibleInterfaces", ctypes.c_int32),
    ]


class AccessibleTextInfo(ctypes.Structure):
    _fields_ = [
        ("charCount", ctypes.c_int32),
        ("caretIndex", ctypes.c_int32),
        ("indexAtPoint", ctypes.c_int32),
    ]


class AccessibleActionInfo(ctypes.Structure):
    _fields_ = [("name", ctypes.c_wchar * SHORT_STRING_SIZE)]


class AccessibleActions(ctypes.Structure):
    _fields_ = [
        ("actionsCount", ctypes.c_int32),
        ("actionInfo", AccessibleActionInfo * MAX_ACTION_INFO),
    ]


class AccessibleActionsToDo(ctypes.Structure):
    _fields_ = [
        ("actionsCount", ctypes.c_int32),
        ("actions", AccessibleActionInfo * MAX_ACTIONS_TO_DO),
    ]


def is_jvm_window_class(class_name: str) -> bool:
    """Return True if a Win32 window class name belongs to a JVM AWT/Swing/Compose/JavaFX window."""
    if not class_name:
        return False
    return any(class_name.startswith(prefix) for prefix in _JVM_WINDOW_CLASS_PREFIXES)


def normalize_jab_role(role_en_us: str, role_local: str = "", states: set[str] | None = None) -> tuple[str, bool]:
    """Map a Java Access Bridge role onto the canonical role name and password flag."""
    raw = (role_en_us or role_local or "").strip().lower()
    is_password = "password" in raw or bool(states and {"password", "protected"} & states)
    if is_password:
        return "textbox", True
    mapped = _JAB_ROLE_MAP.get(raw)
    if mapped:
        if mapped == "checkbox" and states and "toggle" in raw and "checkable" not in states:
            return "button", False
        return mapped, False
    if "button" in raw:
        return "button", False
    if "text" in raw or "edit" in raw:
        return "textbox", False
    if "label" in raw:
        return "text", False
    if "scroll" in raw:
        return "scrollarea", False
    if "tab" in raw:
        return "tab", False
    if "dialog" in raw:
        return "dialog", False
    return (raw.replace(" ", "") or "view"), False


def parse_jab_states(states_en_us: str, states_local: str = "") -> set[str]:
    """Parse JAB comma-separated state strings into lowercase tokens."""
    raw = states_en_us or states_local or ""
    return {tok.strip().lower() for tok in raw.split(",") if tok.strip()}


def build_jab_node(
    *,
    node_id: str,
    parent_id: str | None,
    info: AccessibleContextInfo,
    text_value: str = "",
    actions: list[str] | None = None,
    window_id: str | None = None,
) -> dict:
    """Convert one JAB `AccessibleContextInfo` reading into a canonical ui-test-actions node."""
    states = parse_jab_states(info.states_en_US, info.states)
    role, is_password = normalize_jab_role(info.role_en_US, info.role, states)

    name = "" if is_password else str(info.name or "").strip()[:512]
    desc = "" if is_password else str(info.description or "").strip()[:512]
    text = "" if is_password else str(text_value or "")[:2048]
    label = "" if is_password else (name or text or desc)[:512]

    bounds = None
    if info.width > 0 and info.height > 0 and abs(info.x) < 32768 and abs(info.y) < 32768:
        bounds = {"x": int(info.x), "y": int(info.y), "width": int(info.width), "height": int(info.height)}

    enabled = "enabled" in states if states else True
    visible = (
        bounds is not None
        and ("showing" in states or ("visible" in states and "showing" not in states))
        if states
        else bounds is not None
    )
    if "visible" in states and "showing" not in states:
        # In Swing/AWT/Compose JAB, offscreen or hidden-tab components can have `visible` without `showing`.
        visible = False

    props: dict = {"password": is_password}
    if "focused" in states:
        props["focused"] = True
    if "selected" in states:
        props["selected"] = True
    if "checked" in states:
        props["checkable"] = True
        props["checked"] = True
    elif role in ("checkbox", "radio", "switch") or "checkable" in states:
        props["checkable"] = True
        props["checked"] = False
    if "editable" in states or role == "textbox":
        props["editable"] = "editable" in states or role == "textbox"
    if "expanded" in states:
        props["expanded"] = True
    elif "collapsed" in states:
        props["expanded"] = False
    if role in ("scrollarea", "list"):
        props["scrollable"] = True
    if info.accessibleAction or role in ("button", "checkbox", "radio", "tab", "menuitem", "link"):
        props["clickable"] = True
    if role == "slider":
        props["adjustable"] = True
    if role in ("alert", "dialog"):
        props["modal"] = True

    node = {
        "id": node_id,
        "parent_id": parent_id,
        "role": role,
        "native_role": (info.role_en_US or info.role or "")[:128],
        "name": name or desc,
        "label": label,
        "text": text,
        "enabled": enabled,
        "visible": visible,
        "bounds": bounds,
        "properties": props,
    }
    if window_id:
        node["window_id"] = window_id
    if not is_password and actions:
        node["actions"] = list(actions[:16])
    return node


JAB_DLL = "WindowsAccessBridge-64.dll"
# Install roots of JDKs, with the depths at which a JDK's bin folder sits under them:
#   <root>/jdk-21/bin, <root>/jdk1.8/jre/bin, and the hosted tool cache's <root>/Java_X/21.0.5/x64/bin.
JDK_ROOTS = (
    r"C:\Program Files\Java",
    r"C:\Program Files\Eclipse Adoptium",
    r"C:\Program Files\Microsoft",
    r"C:\hostedtoolcache\windows",
)
JDK_BIN_PATTERNS = ("*/bin/" + JAB_DLL, "*/jre/bin/" + JAB_DLL, "*/*/*/bin/" + JAB_DLL)


def find_jab_dll() -> Path | None:
    """Locate `WindowsAccessBridge-64.dll` on Windows hosts without failing on non-Windows OSes.

    The direct locations are tried first. JDK install roots are then searched only at a JDK's bin depth:
    a recursive search of C:\\Program Files\\Microsoft and the hosted tool cache took over five minutes on a
    cold runner disk.
    """
    override = os.environ.get("UI_TEST_WINDOWS_JAB_DLL", "").strip()
    if override:
        p = Path(override)
        return p if p.is_file() else None

    candidates: list[Path] = []
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    candidates.append(Path(sys_root) / "System32" / JAB_DLL)

    java_home = os.environ.get("JAVA_HOME", "").strip()
    if java_home:
        candidates.append(Path(java_home) / "bin" / JAB_DLL)

    java_exe = shutil.which("java")
    if java_exe:
        candidates.append(Path(java_exe).resolve().parent / JAB_DLL)

    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue

    for root in JDK_ROOTS:
        base = Path(root)
        try:
            if not base.is_dir():
                continue
            found = sorted((dll for pattern in JDK_BIN_PATTERNS for dll in base.glob(pattern)), reverse=True)
        except OSError:
            continue
        for dll in found:
            try:
                if dll.is_file():
                    return dll
            except OSError:
                continue
    return None


def _bind_jab_functions(dll) -> None:
    """Configure exact 64-bit WinDLL ctypes signatures for `WindowsAccessBridge-64.dll`."""
    c_vm = ctypes.c_long
    c_ac = ctypes.c_int64

    dll.Windows_run.restype = None
    dll.Windows_run.argtypes = []

    dll.isJavaWindow.restype = ctypes.c_int32
    dll.isJavaWindow.argtypes = [wintypes.HWND]

    dll.getAccessibleContextFromHWND.restype = ctypes.c_int32
    dll.getAccessibleContextFromHWND.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(c_vm),
        ctypes.POINTER(c_ac),
    ]

    dll.getAccessibleContextInfo.restype = ctypes.c_int32
    dll.getAccessibleContextInfo.argtypes = [c_vm, c_ac, ctypes.POINTER(AccessibleContextInfo)]

    dll.getAccessibleChildFromContext.restype = c_ac
    dll.getAccessibleChildFromContext.argtypes = [c_vm, c_ac, ctypes.c_int32]

    dll.releaseJavaObject.restype = None
    dll.releaseJavaObject.argtypes = [c_vm, c_ac]

    if hasattr(dll, "getAccessibleTextInfo"):
        dll.getAccessibleTextInfo.restype = ctypes.c_int32
        dll.getAccessibleTextInfo.argtypes = [
            c_vm, c_ac, ctypes.POINTER(AccessibleTextInfo), ctypes.c_int32, ctypes.c_int32,
        ]
    if hasattr(dll, "getAccessibleTextRange"):
        dll.getAccessibleTextRange.restype = ctypes.c_int32
        dll.getAccessibleTextRange.argtypes = [
            c_vm, c_ac, ctypes.c_int32, ctypes.c_int32, ctypes.c_wchar_p, ctypes.c_short,
        ]
    if hasattr(dll, "getCurrentAccessibleValueFromContext"):
        dll.getCurrentAccessibleValueFromContext.restype = ctypes.c_int32
        dll.getCurrentAccessibleValueFromContext.argtypes = [
            c_vm, c_ac, ctypes.c_wchar_p, ctypes.c_short,
        ]
    if hasattr(dll, "getAccessibleActions"):
        dll.getAccessibleActions.restype = ctypes.c_int32
        dll.getAccessibleActions.argtypes = [c_vm, c_ac, ctypes.POINTER(AccessibleActions)]
    if hasattr(dll, "doAccessibleActions"):
        dll.doAccessibleActions.restype = ctypes.c_int32
        dll.doAccessibleActions.argtypes = [
            c_vm, c_ac, ctypes.POINTER(AccessibleActionsToDo), ctypes.POINTER(ctypes.c_int32),
        ]


def walk_jab_tree(
    dll,
    hwnd: int,
    *,
    pid: int = 0,
    limit: int = 600,
    max_depth: int = 48,
    timeout_s: float = 6.0,
) -> dict | None:
    """Extract a canonical accessibility tree from a JVM HWND via a loaded JAB DLL interface."""
    if not dll.isJavaWindow(hwnd):
        return None
    vm_id = ctypes.c_long(0)
    root_ac = ctypes.c_int64(0)
    if not dll.getAccessibleContextFromHWND(hwnd, ctypes.byref(vm_id), ctypes.byref(root_ac)):
        return None
    if not root_ac.value:
        return None

    limit = max(1, min(int(limit or 600), 2500))
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    window_id = f"0x{int(hwnd):x}"
    nodes: list[dict] = []
    truncated = False
    # Queue holds (ac_handle, parent_node_id, path_key, depth)
    work = deque([(root_ac.value, None, "0", 0)])
    try:
        while work and len(nodes) < limit and time.monotonic() < deadline:
            ac, parent_id, key, depth = work.popleft()
            try:
                info = AccessibleContextInfo()
                if not dll.getAccessibleContextInfo(vm_id.value, ac, ctypes.byref(info)):
                    continue

                states = parse_jab_states(info.states_en_US, info.states)
                _, is_password = normalize_jab_role(info.role_en_US, info.role, states)

                text_val = ""
                actions_list: list[str] = []
                if not is_password:
                    if info.accessibleText and hasattr(dll, "getAccessibleTextInfo") and hasattr(dll, "getAccessibleTextRange"):
                        tinfo = AccessibleTextInfo()
                        if dll.getAccessibleTextInfo(vm_id.value, ac, ctypes.byref(tinfo), 0, 0) and tinfo.charCount > 0:
                            end_idx = min(int(tinfo.charCount) - 1, 2047)
                            buf = ctypes.create_unicode_buffer(end_idx + 2)
                            if dll.getAccessibleTextRange(vm_id.value, ac, 0, end_idx, buf, len(buf)):
                                text_val = buf.value
                    if not text_val and hasattr(dll, "getCurrentAccessibleValueFromContext"):
                        vbuf = ctypes.create_unicode_buffer(256)
                        if dll.getCurrentAccessibleValueFromContext(vm_id.value, ac, vbuf, len(vbuf)) and vbuf.value:
                            text_val = vbuf.value
                    if info.accessibleAction and hasattr(dll, "getAccessibleActions"):
                        act_struct = AccessibleActions()
                        if dll.getAccessibleActions(vm_id.value, ac, ctypes.byref(act_struct)):
                            n_act = max(0, min(int(act_struct.actionsCount), MAX_ACTION_INFO))
                            for ai in range(n_act):
                                aname = str(act_struct.actionInfo[ai].name or "").strip()
                                if aname:
                                    actions_list.append(aname)

                node_id = f"jab:{pid or vm_id.value}:{key}"
                node = build_jab_node(
                    node_id=node_id,
                    parent_id=parent_id,
                    info=info,
                    text_value=text_val,
                    actions=actions_list,
                    window_id=window_id,
                )
                nodes.append(node)

                if not is_password and depth >= max_depth and info.childrenCount > 0:
                    truncated = True
                if not is_password and depth < max_depth and info.childrenCount > 0:
                    child_count = min(int(info.childrenCount), 512)
                    for idx in range(child_count):
                        if len(nodes) + len(work) >= limit:
                            truncated = True
                            break
                        child_ac = dll.getAccessibleChildFromContext(vm_id.value, ac, idx)
                        if child_ac:
                            work.append((int(child_ac), node_id, f"{key}.{idx}", depth + 1))
                    if info.childrenCount > child_count:
                        truncated = True
            finally:
                try:
                    dll.releaseJavaObject(vm_id.value, ac)
                except Exception:
                    pass
    finally:
        truncated = truncated or bool(work)
        # Release any remaining queued Java objects so JVM memory never leaks.
        while work:
            rem_ac = work.popleft()[0]
            try:
                dll.releaseJavaObject(vm_id.value, rem_ac)
            except Exception:
                pass

    return {
        "nodes": nodes,
        "truncated": truncated,
        "jab": {"vm_id": int(vm_id.value), "hwnd": window_id},
    }


def perform_jab_action(dll, hwnd: int, child_path: list[int], action_name: str) -> bool:
    """Invoke a named JAB `doAccessibleActions` action on a node identified by its child index path."""
    if not hasattr(dll, "doAccessibleActions") or not dll.isJavaWindow(hwnd):
        return False
    vm_id = ctypes.c_long(0)
    ac = ctypes.c_int64(0)
    if not dll.getAccessibleContextFromHWND(hwnd, ctypes.byref(vm_id), ctypes.byref(ac)) or not ac.value:
        return False
    cur = ac.value
    try:
        for idx in child_path:
            nxt = dll.getAccessibleChildFromContext(vm_id.value, cur, int(idx))
            dll.releaseJavaObject(vm_id.value, cur)
            cur = int(nxt or 0)
            if not cur:
                return False
        todo = AccessibleActionsToDo()
        todo.actionsCount = 1
        utf16_units = len(action_name.encode("utf-16-le", "surrogatepass")) // 2
        if not action_name or "\x00" in action_name or utf16_units >= SHORT_STRING_SIZE:
            return False
        todo.actions[0].name = action_name
        failure = ctypes.c_int32(-1)
        ok = dll.doAccessibleActions(vm_id.value, cur, ctypes.byref(todo), ctypes.byref(failure))
        return bool(ok) and failure.value < 0
    finally:
        if cur:
            try:
                dll.releaseJavaObject(vm_id.value, cur)
            except Exception:
                pass


def parse_jab_node_target(node: dict, snapshot: dict | None = None) -> tuple[int, list[int]] | None:
    """Extract (hwnd, child_path) from a canonical JAB tree node and optional snapshot."""
    if not isinstance(node, dict):
        return None
    node_id = str(node.get("id") or "")
    if not node_id.startswith("jab:"):
        return None

    hwnd: int | None = None
    raw_hwnd = node.get("hwnd")
    if raw_hwnd is None:
        raw_hwnd = node.get("window_id")
    if raw_hwnd is None and isinstance(snapshot, dict):
        jab_meta = snapshot.get("jab")
        if isinstance(jab_meta, dict):
            raw_hwnd = jab_meta.get("hwnd")
    if isinstance(raw_hwnd, int) and not isinstance(raw_hwnd, bool) and raw_hwnd > 0:
        hwnd = raw_hwnd
    elif isinstance(raw_hwnd, str):
        raw_s = raw_hwnd.strip()
        try:
            if raw_s.lower().startswith("0x"):
                val = int(raw_s, 16)
            elif raw_s.isdigit():
                val = int(raw_s, 10)
            else:
                val = 0
            if val > 0:
                hwnd = val
        except ValueError:
            hwnd = None
    if hwnd is None:
        return None

    explicit_path = node.get("child_path")
    if isinstance(explicit_path, (list, tuple)):
        if all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in explicit_path):
            return hwnd, list(explicit_path)
        return None

    parts = node_id.split(":")
    if len(parts) != 3 or parts[0] != "jab" or not parts[2]:
        return None
    segs = parts[2].split(".")
    if not segs or segs[0] != "0" or not all(seg.isdigit() for seg in segs):
        return None
    return hwnd, [int(seg) for seg in segs[1:]]


class WindowsJavaAccessBridge:
    """Dedicated Win32 message-pumping thread owning `WindowsAccessBridge-64.dll` IPC."""

    _STARTUP_PUMP_S = 0.15
    _IDLE_POLL_S = 0.25
    _MAX_DRAIN_MESSAGES = 256

    def __init__(self, dll_path: Path | None = None):
        self.dll_path = dll_path if dll_path is not None else (find_jab_dll() if platform.system() == "Windows" else None)
        self.available = False
        self.error: str | None = None
        self._req_q: queue.Queue | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        if platform.system() == "Windows" and self.dll_path is not None:
            self._start_worker()

    def _start_worker(self) -> None:
        ready = threading.Event()
        self._req_q = queue.Queue()

        def _worker():
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                msg = wintypes.MSG()
                # Create message queue before Windows_run() so JAB IPC messages can be dispatched.
                user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
                dll = ctypes.WinDLL(str(self.dll_path))
                _bind_jab_functions(dll)
                dll.Windows_run()

                def _drain_messages() -> int:
                    drained = 0
                    while drained < self._MAX_DRAIN_MESSAGES and user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
                        drained += 1
                    return drained

                # Bounded startup pump so asynchronous JAB Hello handshakes from running JVMs
                # are dispatched before the first snapshot/action request.
                startup_end = time.monotonic() + max(0.0, float(self._STARTUP_PUMP_S))
                while not self._stop.is_set():
                    if _drain_messages() == 0:
                        rem = startup_end - time.monotonic()
                        if rem <= 0:
                            break
                        time.sleep(min(0.005, rem))
                    elif time.monotonic() >= startup_end:
                        break

                if not self._stop.is_set():
                    self.available = True
                ready.set()

                while not self._stop.is_set():
                    try:
                        req = self._req_q.get(timeout=self._IDLE_POLL_S)
                    except queue.Empty:
                        _drain_messages()
                        continue
                    if req is None:
                        break
                    kind, args, reply_q = req
                    try:
                        _drain_messages()
                        if kind == "snapshot":
                            hwnd, pid, limit, max_depth = args
                            res = walk_jab_tree(dll, hwnd, pid=pid, limit=limit, max_depth=max_depth)
                            reply_q.put(("ok", res))
                        elif kind == "action":
                            hwnd, child_path, action_name = args
                            res = perform_jab_action(dll, hwnd, child_path, action_name)
                            reply_q.put(("ok", res))
                        else:
                            reply_q.put(("ok", None))
                    except Exception as exc:
                        reply_q.put(("err", exc))
                    finally:
                        try:
                            _drain_messages()
                        except Exception:
                            pass
            except Exception as exc:
                self.error = str(exc)
                self.available = False
                ready.set()

        self._thread = threading.Thread(target=_worker, name="uita-windows-jab", daemon=True)
        self._thread.start()
        ready.wait(timeout=3.0)

    def snapshot_hwnd(self, hwnd: int, *, pid: int = 0, limit: int = 600, max_depth: int = 48, timeout_s: float = 8.0) -> dict | None:
        if not self.available or self._req_q is None:
            return None
        reply_q: queue.Queue = queue.Queue(maxsize=1)
        self._req_q.put(("snapshot", (int(hwnd), int(pid), int(limit), int(max_depth)), reply_q))
        try:
            kind, payload = reply_q.get(timeout=timeout_s)
        except queue.Empty:
            return None
        if kind == "err":
            raise payload
        return payload

    def perform_action(
        self,
        hwnd: int,
        child_path: list[int] | tuple[int, ...],
        action_name: str = "click",
        timeout: float = 3.0,
    ) -> bool:
        """Invoke a named JAB AccessibleAction on the JAB message-pumping thread."""
        if not self.available or self._req_q is None or not action_name:
            return False
        path = [int(idx) for idx in child_path]
        reply_q: queue.Queue = queue.Queue(maxsize=1)
        self._req_q.put(("action", (int(hwnd), path, str(action_name)), reply_q))
        try:
            kind, payload = reply_q.get(timeout=timeout)
        except queue.Empty:
            return False
        if kind == "err":
            raise payload
        return bool(payload)

    def close(self) -> None:
        self._stop.set()
        if self._req_q is not None:
            try:
                self._req_q.put_nowait(None)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        self.available = False
