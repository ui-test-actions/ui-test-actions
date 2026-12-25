"""Windows desktop control backend (Win32, UIA/MSAA PowerShell & C# walker, JAB helpers).

Extracted from `desktop_driver.py` for modularity. All public symbols and helpers are
re-exported by `desktop_driver.py` for 100% backwards compatibility, and patchable
symbols on `desktop_driver` are resolved dynamically at call time.
"""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


MAX_CLIPBOARD_BYTES = 1024 * 1024
WINDOWS_KEYS = {"meta": "winleft", "menu": "apps", "printscreen": "printscreen"}
JAB_CLICK_ACTIONS = ("click", "press", "toggle", "activate")
JAB_CLICKABLE_ROLES = ("button", "checkbox", "radio", "radiobutton", "switch", "tab", "menuitem", "link")


def _dd():
    return sys.modules.get("desktop_driver")


def _resolve(name, current, orig=None):
    mod = _dd()
    if mod is not None and hasattr(mod, name):
        val = getattr(mod, name)
        if orig is None or val is not orig:
            return val
    return current


def _box(x, y, width, height):
    return {"x": int(x), "y": int(y), "width": int(width), "height": int(height)}


def _os_command(*args, timeout=12, input_data=None, env=None, read=True):
    subproc = _resolve("subprocess", subprocess, _ORIG_SUBPROCESS)
    try:
        return subproc.run(
            args, input=input_data, check=True, timeout=timeout, env=env,
            stdout=subproc.PIPE if read else subproc.DEVNULL, stderr=subproc.DEVNULL,
        ).stdout
    except subproc.CalledProcessError as error:
        raise RuntimeError(f"{Path(args[0]).name} failed with status {error.returncode}") from None
    except subproc.TimeoutExpired:
        raise subproc.TimeoutExpired(Path(args[0]).name, timeout) from None


def _windows_jab_mod():
    mod = _dd()
    if mod is not None and hasattr(mod, "windows_jab"):
        return getattr(mod, "windows_jab")
    import windows_jab
    return windows_jab


class WindowsDesktop:
    def __init__(self):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        wt = wintypes
        self.user = ct.WinDLL("user32", use_last_error=True)
        self.memory = ct.WinDLL("kernel32", use_last_error=True)
        self.enum_callback = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        signatures = (
            (self.user, "OpenClipboard", wt.BOOL, wt.HWND),
            (self.user, "CloseClipboard", wt.BOOL),
            (self.user, "EmptyClipboard", wt.BOOL),
            (self.user, "GetClipboardData", wt.HANDLE, wt.UINT),
            (self.user, "SetClipboardData", wt.HANDLE, wt.UINT, wt.HANDLE),
            (self.user, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT),
            (self.user, "CreateWindowExW", wt.HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
             ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID),
            (self.user, "DestroyWindow", wt.BOOL, wt.HWND),
            (self.user, "EnumWindows", wt.BOOL, self.enum_callback, wt.LPARAM),
            (self.user, "IsWindowVisible", wt.BOOL, wt.HWND),
            (self.user, "GetWindowTextLengthW", ct.c_int, wt.HWND),
            (self.user, "GetWindowTextW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int),
            (self.user, "GetClassNameW", ct.c_int, wt.HWND, wt.LPWSTR, ct.c_int),
            (self.user, "GetWindowRect", wt.BOOL, wt.HWND, ct.POINTER(wt.RECT)),
            (self.user, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ct.POINTER(wt.DWORD)),
            (self.user, "ShowWindow", wt.BOOL, wt.HWND, ct.c_int),
            (self.user, "SetForegroundWindow", wt.BOOL, wt.HWND),
            (self.user, "GetForegroundWindow", wt.HWND),
            (self.user, "MoveWindow", wt.BOOL, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.BOOL),
            (self.user, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM),
            (self.user, "GetWindow", wt.HWND, wt.HWND, wt.UINT),
            (self.user, "GetAncestor", wt.HWND, wt.HWND, wt.UINT),
            (self.user, "IsWindowEnabled", wt.BOOL, wt.HWND),
            (self.memory, "OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD),
            (self.memory, "QueryFullProcessImageNameW", wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR,
             ct.POINTER(wt.DWORD)),
            (self.memory, "CloseHandle", wt.BOOL, wt.HANDLE),
            (self.user, "mouse_event", None, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ct.c_size_t),
            (self.memory, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR),
            (self.memory, "GlobalAlloc", wt.HGLOBAL, wt.UINT, ct.c_size_t),
            (self.memory, "GlobalFree", wt.HGLOBAL, wt.HGLOBAL),
            (self.memory, "GlobalLock", wt.LPVOID, wt.HGLOBAL),
            (self.memory, "GlobalUnlock", wt.BOOL, wt.HGLOBAL),
            (self.memory, "GlobalSize", ct.c_size_t, wt.HGLOBAL),
        )
        for library, name, returns, *types in signatures:
            function = getattr(library, name)
            function.restype = returns
            function.argtypes = types

    @contextmanager
    def clipboard(self):
        time_mod = _resolve("time", time, _ORIG_TIME)
        owner = self.user.CreateWindowExW(
            0, "Static", "", 0, 0, 0, 0, 0, None, None, self.memory.GetModuleHandleW(None), None,
        )
        if not owner:
            raise OSError("Could not create the Windows clipboard owner")
        try:
            deadline = time_mod.monotonic() + 0.5
            while not self.user.OpenClipboard(owner):
                if time_mod.monotonic() >= deadline:
                    raise OSError("The Windows clipboard is busy")
                time_mod.sleep(0.025)
            try:
                yield
            finally:
                self.user.CloseClipboard()
        finally:
            self.user.DestroyWindow(owner)

    @contextmanager
    def global_buffer(self, handle):
        pointer = self.memory.GlobalLock(handle)
        if not pointer:
            raise OSError("Could not lock clipboard memory")
        try:
            yield pointer
        finally:
            self.memory.GlobalUnlock(handle)

    def clipboard_read(self):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        max_bytes = _resolve("MAX_CLIPBOARD_BYTES", MAX_CLIPBOARD_BYTES, _ORIG_MAX_CLIPBOARD_BYTES)
        cf_unicode_text = 13
        with self.clipboard():
            if not self.user.IsClipboardFormatAvailable(cf_unicode_text):
                return ""
            handle = self.user.GetClipboardData(cf_unicode_text)
            if not handle:
                raise OSError("Could not read the Windows clipboard")
            size = self.memory.GlobalSize(handle)
            if size > 2 * max_bytes + 1024:
                raise RuntimeError("Clipboard text exceeds the session size limit")
            with self.global_buffer(handle) as pointer:
                data = ct.string_at(pointer, size - size % 2)
        end = next((i for i, unit in enumerate(memoryview(data).cast("H")) if not unit), None)
        if end is None:
            raise OSError("Windows clipboard text is missing its terminator")
        return data[:2 * end].decode("utf-16-le").replace("\r\n", "\n")

    def clipboard_write(self, text):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        cf_unicode_text = 13
        moveable = 0x0002
        native = text.replace("\r\n", "\n").replace("\n", "\r\n")
        data = (native + "\x00").encode("utf-16-le")
        handle = self.memory.GlobalAlloc(moveable, len(data))
        if not handle:
            raise OSError("Could not allocate clipboard memory")
        try:
            with self.global_buffer(handle) as pointer:
                ct.memmove(pointer, data, len(data))
            with self.clipboard():
                if not self.user.EmptyClipboard() or not self.user.SetClipboardData(cf_unicode_text, handle):
                    raise OSError("Could not update the Windows clipboard")
                handle = None
        finally:
            if handle:
                self.memory.GlobalFree(handle)

    def scroll(self, dx, dy):
        for flags, delta in ((0x0800, -dy), (0x1000, dx)):
            if delta:
                self.user.mouse_event(flags, 0, 0, (delta * 120) & 0xffffffff, 0)

    def foreground_window_info(self):
        """Return (hwnd, pid, class_name) for the current foreground Windows HWND."""
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        try:
            hwnd = self.user.GetForegroundWindow()
            if not hwnd:
                return 0, 0, ""
            pid = wintypes.DWORD(0)
            self.user.GetWindowThreadProcessId(hwnd, ct.byref(pid))
            cls_buf = ct.create_unicode_buffer(256)
            length = self.user.GetClassNameW(hwnd, cls_buf, len(cls_buf))
            return int(hwnd), int(pid.value), cls_buf.value[:length] if length > 0 else ""
        except Exception:
            return 0, 0, ""

    def windows(self):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        result = []

        @self.enum_callback
        def collect(window, _):
            if not self.user.IsWindowVisible(window):
                return True
            length = self.user.GetWindowTextLengthW(window)
            if not length:
                return True
            title = ct.create_unicode_buffer(min(length, 2048) + 1)
            self.user.GetWindowTextW(window, title, len(title))
            rect = wintypes.RECT()
            if not self.user.GetWindowRect(window, ct.byref(rect)):
                return True
            pid = wintypes.DWORD()
            self.user.GetWindowThreadProcessId(window, ct.byref(pid))
            # A modal dialog disables the window that owns it (MessageBox, a Save prompt).
            owner = self.user.GetWindow(window, 4)  # GW_OWNER
            modal = bool(owner) and not self.user.IsWindowEnabled(owner)
            entry = {
                "id": f"0x{window:x}", "title": title.value, "process_id": pid.value,
                "bounds": _box(rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top),
                "modal": modal,
            }
            if modal:
                entry["owner_id"] = f"0x{owner:x}"
            result.append(entry)
            return len(result) < 100

        self.user.EnumWindows(collect, 0)
        blocked = {w["owner_id"] for w in result if w.get("owner_id")}
        for w in result:
            if w["id"] in blocked:
                w["blocked"] = True
        return result

    def foreground(self):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        hwnd = self.user.GetForegroundWindow()
        if not hwnd:
            return None, None
        root = self.user.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
        pid = wintypes.DWORD(0)
        self.user.GetWindowThreadProcessId(root, ct.byref(pid))
        return f"0x{root:x}", (int(pid.value) or None)

    def process_name(self, pid):
        ct = _resolve("ctypes", ctypes, _ORIG_CTYPES)
        handle = self.memory.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buffer = ct.create_unicode_buffer(size.value)
            if not self.memory.QueryFullProcessImageNameW(handle, 0, buffer, ct.byref(size)):
                return ""
            name = buffer.value.replace("/", "\\").rsplit("\\", 1)[-1]
            return name[:-4] if name.lower().endswith(".exe") else name
        finally:
            self.memory.CloseHandle(handle)

    def window_action(self, command, params):
        time_mod = _resolve("time", time, _ORIG_TIME)
        window_id = params["id"]
        if not re.fullmatch(r"0x[0-9a-fA-F]{1,16}", window_id):
            raise ValueError("Invalid Windows window ID")
        handle = int(window_id, 16)
        if not any(int(window["id"], 16) == handle for window in self.windows()):
            raise LookupError("Window is no longer available")
        if command == "windows.focus":
            self.user.ShowWindow(handle, 9)  # SW_RESTORE
            result = self.user.SetForegroundWindow(handle)
            if not result:
                raise OSError("Windows refused the window operation")
            verified = False
            deadline = time_mod.monotonic() + 0.5
            while time_mod.monotonic() < deadline:
                if self.user.GetForegroundWindow() == handle:
                    verified = True
                    break
                time_mod.sleep(0.04)
            return {"focused": True, "verified": verified, "window_id": window_id}
        elif command == "windows.close":
            result = self.user.PostMessageW(handle, 0x0010, 0, 0)  # WM_CLOSE
        else:
            result = self.user.MoveWindow(handle, params["x"], params["y"], params["width"], params["height"], True)
        if not result:
            raise OSError("Windows refused the window operation")
        return {}


WINDOWS_TREE_CORE = r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$elementType = [System.Windows.Automation.AutomationElement]
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$desktop = $elementType::RootElement
# The managed UIA client has no proxies for classic Win32 controls: a Button, Edit or Static is a bare "pane" with
# no state, and menus and list rows are missing (Windows report D3, D5, D9, D10). MSAA (oleacc) describes them.
$msaaSrc = @'
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Accessibility;
public static class UitaMsaa {
    [DllImport("oleacc.dll")] static extern int AccessibleObjectFromWindow(IntPtr hwnd, uint id, ref Guid iid, [MarshalAs(UnmanagedType.Interface)] out IAccessible acc);
    [DllImport("oleacc.dll")] static extern int AccessibleChildren(IAccessible parent, int start, int count, [Out] object[] children, out int obtained);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    static Guid iid = new Guid("618736E0-3C3D-11CF-810C-00AA00389B71");
    public class Item { public int Role; public int State; public string Name = ""; public string Value = ""; public int X; public int Y; public int W; public int H; public int ChildId; }
    static IAccessible FromWindow(long hwnd, uint objid) {
        IAccessible acc;
        try { return AccessibleObjectFromWindow(new IntPtr(hwnd), objid, ref iid, out acc) == 0 ? acc : null; } catch { return null; }
    }
    static Item Describe(IAccessible acc, object child) {
        var item = new Item();
        try { object role = acc.get_accRole(child); if (role is int) item.Role = (int)role; } catch {}
        try { object state = acc.get_accState(child); if (state is int) item.State = (int)state; } catch {}
        try { item.Name = acc.get_accName(child) ?? ""; } catch {}
        try { item.Value = acc.get_accValue(child) ?? ""; } catch {}
        try { int x, y, w, h; acc.accLocation(out x, out y, out w, out h, child); item.X = x; item.Y = y; item.W = w; item.H = h; } catch {}
        return item;
    }
    public static Item Self(long hwnd) {
        var acc = FromWindow(hwnd, 0xFFFFFFFC);
        return acc == null ? null : Describe(acc, 0);
    }
    // Rows, tabs and menu items are simple MSAA children of their control, not windows that UIA walks.
    public static List<Item> Children(long hwnd, bool menuBar, bool objects, int limit) {
        var result = new List<Item>();
        var acc = FromWindow(hwnd, menuBar ? 0xFFFFFFFD : 0xFFFFFFFC);
        if (acc == null) return result;
        int count = 0;
        try { count = Math.Min(acc.accChildCount, limit); } catch { return result; }
        if (count <= 0) return result;
        var children = new object[count];
        int got;
        try { if (AccessibleChildren(acc, 0, count, children, out got) != 0) return result; } catch { return result; }
        for (int i = 0; i < got && result.Count < limit; i++) {
            if (children[i] is int) {
                var item = Describe(acc, children[i]);
                item.ChildId = (int)children[i];
                result.Add(item);
            } else if (objects && children[i] is IAccessible) {
                // A menu entry that opens a submenu is a child object, not a simple child id.
                var item = Describe((IAccessible)children[i], 0);
                item.ChildId = i + 1;
                result.Add(item);
            }
        }
        return result;
    }
    public static long Foreground() {
        var hwnd = GetForegroundWindow();
        if (hwnd == IntPtr.Zero) return 0;
        var root = GetAncestor(hwnd, 2);
        return (root == IntPtr.Zero ? hwnd : root).ToInt64();
    }
}
'@
$uiaUsings = "using System.Text;`nusing System.Windows;`nusing System.Windows.Automation;`n"
$uiaWalkerSrc = @'
public static class UitaTreeWalker {
    static readonly CacheRequest RootCache = BuildCache(TreeScope.Element | TreeScope.Children);
    static readonly CacheRequest ChildCache = BuildCache(TreeScope.Children);
    static readonly Dictionary<int, string> MsaaRoles = new Dictionary<int, string> {
        {2,"menubar"},{9,"window"},{11,"menu"},{12,"menuitem"},{18,"dialog"},{20,"group"},{22,"toolbar"},{23,"statusbar"},
        {24,"table"},{25,"columnheader"},{28,"row"},{29,"cell"},{30,"link"},{33,"list"},{34,"listitem"},{35,"tree"},
        {36,"treeitem"},{37,"tabitem"},{41,"text"},{42,"edit"},{43,"button"},{44,"checkbox"},{45,"radiobutton"},
        {46,"combobox"},{48,"progressbar"},{51,"slider"},{52,"spinner"},{56,"splitbutton"},{57,"button"},{60,"tab"},{62,"button"}
    };
    static readonly HashSet<string> MsaaContainers = new HashSet<string> { "list","tree","tab","toolbar","statusbar","menu","table" };
    struct Entry { public AutomationElement El; public string ParentId; public bool HasChildren; }
    static CacheRequest BuildCache(TreeScope scope) {
        var cr = new CacheRequest();
        cr.TreeFilter = Automation.ControlViewCondition;
        cr.TreeScope = scope;
        cr.AutomationElementMode = AutomationElementMode.Full;
        cr.Add(AutomationElement.ControlTypeProperty);
        cr.Add(AutomationElement.BoundingRectangleProperty);
        cr.Add(AutomationElement.NameProperty);
        cr.Add(AutomationElement.NativeWindowHandleProperty);
        cr.Add(AutomationElement.IsPasswordProperty);
        cr.Add(AutomationElement.ProcessIdProperty);
        cr.Add(AutomationElement.IsEnabledProperty);
        cr.Add(AutomationElement.IsOffscreenProperty);
        cr.Add(AutomationElement.HasKeyboardFocusProperty);
        cr.Add(AutomationElement.IsKeyboardFocusableProperty);
        cr.Add(AutomationElement.FrameworkIdProperty);
        cr.Add(AutomationElement.RuntimeIdProperty);
        cr.Add(AutomationElement.IsValuePatternAvailableProperty);
        cr.Add(AutomationElement.IsTextPatternAvailableProperty);
        cr.Add(AutomationElement.IsInvokePatternAvailableProperty);
        cr.Add(AutomationElement.IsTogglePatternAvailableProperty);
        cr.Add(AutomationElement.IsSelectionItemPatternAvailableProperty);
        cr.Add(AutomationElement.IsExpandCollapsePatternAvailableProperty);
        cr.Add(AutomationElement.IsWindowPatternAvailableProperty);
        cr.Add(ValuePattern.Pattern);
        cr.Add(ValuePattern.ValueProperty);
        cr.Add(ValuePattern.IsReadOnlyProperty);
        cr.Add(TogglePattern.Pattern);
        cr.Add(TogglePattern.ToggleStateProperty);
        cr.Add(SelectionItemPattern.Pattern);
        cr.Add(SelectionItemPattern.IsSelectedProperty);
        cr.Add(ExpandCollapsePattern.Pattern);
        cr.Add(ExpandCollapsePattern.ExpandCollapseStateProperty);
        cr.Add(WindowPattern.Pattern);
        cr.Add(WindowPattern.IsModalProperty);
        return cr;
    }
    static bool BoolProp(AutomationElement el, AutomationProperty prop) {
        try { object v = el.GetCachedPropertyValue(prop, true); return v is bool && (bool)v; } catch { return false; }
    }
    static void AppendStr(StringBuilder sb, string s) {
        sb.Append('"');
        if (s != null) {
            for (int i = 0; i < s.Length; i++) {
                char c = s[i];
                if (c == '"') sb.Append("\\\"");
                else if (c == '\\') sb.Append("\\\\");
                else if (c == '\b') sb.Append("\\b");
                else if (c == '\f') sb.Append("\\f");
                else if (c == '\n') sb.Append("\\n");
                else if (c == '\r') sb.Append("\\r");
                else if (c == '\t') sb.Append("\\t");
                else if (c < 0x20) { sb.Append("\\u"); sb.Append(((int)c).ToString("x4")); }
                else sb.Append(c);
            }
        }
        sb.Append('"');
    }
    static void AppendProp(StringBuilder sb, ref bool firstProp, string k, bool v) {
        if (!firstProp) sb.Append(',');
        firstProp = false;
        sb.Append('"').Append(k).Append("\":").Append(v ? "true" : "false");
    }
    static void AppendMsaaProps(StringBuilder sb, int state, string role, ref bool enabled) {
        bool firstProp = true;
        var psb = new StringBuilder();
        if (role == "checkbox" || role == "radiobutton") {
            AppendProp(psb, ref firstProp, "checkable", true);
            AppendProp(psb, ref firstProp, "checked", (state & 0x10) != 0);
        }
        if ((state & 0x2) != 0) AppendProp(psb, ref firstProp, "selected", true);
        if ((state & 0x4) != 0) AppendProp(psb, ref firstProp, "focused", true);
        if ((state & 0x200) != 0) AppendProp(psb, ref firstProp, "expanded", true);
        else if ((state & 0x400) != 0) AppendProp(psb, ref firstProp, "expanded", false);
        if (role == "edit" && (state & 0x40) == 0) AppendProp(psb, ref firstProp, "editable", true);
        if ((state & 0x1) != 0) enabled = false;
        if (!firstProp) sb.Append(",\"properties\":{").Append(psb.ToString()).Append('}');
    }
    static void AppendNodeJson(List<string> nodes, string id, string parentId, string role, string name, string text,
        bool enabled, bool visible, bool hasBounds, int bx, int by, int bw, int bh, string source, string propsJson) {
        var sb = new StringBuilder(256);
        sb.Append("{\"id\":"); AppendStr(sb, id);
        sb.Append(",\"parent_id\":"); if (parentId == null) sb.Append("null"); else AppendStr(sb, parentId);
        sb.Append(",\"role\":"); AppendStr(sb, role);
        sb.Append(",\"name\":"); AppendStr(sb, name);
        sb.Append(",\"text\":"); AppendStr(sb, text);
        sb.Append(",\"enabled\":").Append(enabled ? "true" : "false");
        sb.Append(",\"visible\":").Append(visible ? "true" : "false");
        sb.Append(",\"bounds\":");
        if (hasBounds) sb.Append("{\"x\":").Append(bx).Append(",\"y\":").Append(by).Append(",\"width\":").Append(bw).Append(",\"height\":").Append(bh).Append('}');
        else sb.Append("null");
        if (source != null) { sb.Append(",\"source\":"); AppendStr(sb, source); }
        if (propsJson != null && propsJson.Length > 0) sb.Append(propsJson);
        sb.Append('}');
        nodes.Add(sb.ToString());
    }
    static void AddMsaaItems(List<string> nodes, long hwnd, bool menuBar, string parentId, int room, bool objects) {
        if (room <= 0) return;
        var items = UitaMsaa.Children(hwnd, menuBar, menuBar || objects, Math.Min(room, 400));
        for (int i = 0; i < items.Count; i++) {
            var it = items[i];
            string role;
            if (!MsaaRoles.TryGetValue(it.Role, out role)) role = "pane";
            bool hb = it.W > 0 && it.H > 0;
            bool enabled = true;
            var psb = new StringBuilder();
            AppendMsaaProps(psb, it.State, role, ref enabled);
            bool visible = ((it.State & 0x8000) == 0) && hb;
            AppendNodeJson(nodes, parentId + ".m" + it.ChildId, parentId, role, it.Name ?? "", it.Value ?? "",
                enabled, visible, hb, it.X, it.Y, it.W, it.H, "msaa", psb.ToString());
        }
    }
    public static string CollectJson(int limit, bool useMsaa) {
        var nodes = new List<string>(Math.Min(limit, 512));
        var queue = new Queue<Entry>();
        bool truncated = false;
        var desktop = AutomationElement.RootElement;
        var walker = TreeWalker.ControlViewWalker;
        AutomationElement root = null;
        if (useMsaa) {
            try { long fg = UitaMsaa.Foreground(); if (fg != 0) root = AutomationElement.FromHandle(new IntPtr(fg)); } catch { root = null; }
        }
        if (root == null) { try { root = AutomationElement.FocusedElement; } catch { root = null; } }
        while (root != null) {
            AutomationElement parent = null;
            try { parent = walker.GetParent(root); } catch { parent = null; }
            if (parent == null || Automation.Compare(parent, desktop)) break;
            root = parent;
        }
        var roots = new List<AutomationElement>();
        if (root != null) roots.Add(root);
        if (root != null && useMsaa) {
            try {
                int rootPid = root.Current.ProcessId;
                var cond = new PropertyCondition(AutomationElement.ClassNameProperty, "#32768");
                var menus = desktop.FindAll(TreeScope.Children, cond);
                for (int i = 0; i < menus.Count; i++) {
                    try {
                        var m = menus[i];
                        if (m.Current.ProcessId == rootPid && !m.Current.IsOffscreen) roots.Add(m);
                    } catch {}
                }
            } catch {}
        }
        for (int i = 0; i < roots.Count; i++) {
            try {
                var cr = roots[i].GetUpdatedCache(RootCache);
                queue.Enqueue(new Entry { El = cr, ParentId = null, HasChildren = true });
            } catch {}
        }
        bool first = true;
        try {
            while (queue.Count > 0 && nodes.Count < limit) {
                var entry = queue.Dequeue();
                var el = entry.El;
                bool hasChildren = entry.HasChildren;
                try {
                    var cached = el.Cached;
                    var ct = cached.ControlType;
                    string prog = (ct != null && ct.ProgrammaticName != null) ? ct.ProgrammaticName : "pane";
                    int dot = prog.LastIndexOf('.');
                    string role = (dot >= 0 ? prog.Substring(dot + 1) : prog).ToLowerInvariant();
                    Rect rect = cached.BoundingRectangle;
                    bool hasBounds = !rect.IsEmpty && !double.IsNaN(rect.X) && !double.IsNaN(rect.Y) &&
                        !double.IsInfinity(rect.X) && !double.IsInfinity(rect.Y) && rect.Width > 0 && rect.Height > 0;
                    int bx = hasBounds ? (int)rect.X : 0, by = hasBounds ? (int)rect.Y : 0;
                    int bw = hasBounds ? (int)rect.Width : 0, bh = hasBounds ? (int)rect.Height : 0;
                    string name = cached.Name ?? "";
                    string value = "";
                    long hwnd = cached.NativeWindowHandle;
                    UitaMsaa.Item item = null;
                    bool editable = false;
                    if (useMsaa && hwnd != 0 && role == "pane") {
                        item = UitaMsaa.Self(hwnd);
                        string mRole;
                        if (item != null && MsaaRoles.TryGetValue(item.Role, out mRole)) {
                            role = mRole;
                            if (role == "edit") {
                                name = item.Name ?? "";
                                if ((item.State & 0x20000000) == 0) value = item.Value ?? "";
                            }
                        } else { item = null; }
                    }
                    bool isPassword = cached.IsPassword || (item != null && (item.State & 0x20000000) != 0);
                    if (isPassword) {
                        name = ""; value = "";
                    } else if (item == null) {
                        try {
                            object pat;
                            if (BoolProp(el, AutomationElement.IsValuePatternAvailableProperty) && el.TryGetCachedPattern(ValuePattern.Pattern, out pat)) {
                                var vp = (ValuePattern)pat;
                                value = vp.Cached.Value ?? "";
                                editable = !vp.Cached.IsReadOnly && (role == "edit" || role == "document" || role == "combobox");
                            } else if (BoolProp(el, AutomationElement.IsTextPatternAvailableProperty) && el.TryGetCurrentPattern(TextPattern.Pattern, out pat)) {
                                value = ((TextPattern)pat).DocumentRange.GetText(2048) ?? "";
                            }
                        } catch {}
                    }
                    if (value.Length > 2048) value = value.Substring(0, 2048);
                    if (name.Length > 512) name = name.Substring(0, 512);
                    int[] rid = el.GetCachedPropertyValue(AutomationElement.RuntimeIdProperty, true) as int[];
                    if (rid == null) { try { rid = el.GetRuntimeId(); } catch { rid = new int[0]; } }
                    string identity = (rid != null && rid.Length > 0) ? string.Join(".", rid) : "";
                    string nodeId = "win:" + cached.ProcessId + ":" + identity;
                    bool enabled = cached.IsEnabled;
                    bool visible = !cached.IsOffscreen;
                    var psb = new StringBuilder();
                    if (isPassword) {
                        psb.Append(",\"properties\":{\"password\":true}");
                    } else if (item != null) {
                        AppendMsaaProps(psb, item.State, role, ref enabled);
                    } else {
                        bool firstProp = true;
                        var inner = new StringBuilder();
                        if (cached.HasKeyboardFocus) AppendProp(inner, ref firstProp, "focused", true);
                        if (editable) AppendProp(inner, ref firstProp, "editable", true);
                        var childEl = el;
                        if (role == "pane" && name.Length > 0) {
                            try {
                                bool invokable = BoolProp(el, AutomationElement.IsInvokePatternAvailableProperty);
                                if (!invokable && cached.IsKeyboardFocusable && hasBounds && bh <= 48) {
                                    if (!hasChildren) {
                                        try { childEl = el.GetUpdatedCache(ChildCache); hasChildren = true; } catch {}
                                    }
                                    try { invokable = (childEl.CachedChildren == null || childEl.CachedChildren.Count == 0); } catch {}
                                }
                                if (invokable) { role = "button"; AppendProp(inner, ref firstProp, "clickable", true); }
                            } catch {}
                        }
                        try {
                            object pat;
                            if (BoolProp(el, AutomationElement.IsTogglePatternAvailableProperty) && el.TryGetCachedPattern(TogglePattern.Pattern, out pat)) {
                                var ts = ((TogglePattern)pat).Cached.ToggleState;
                                AppendProp(inner, ref firstProp, "checkable", true);
                                if (ts == ToggleState.On) AppendProp(inner, ref firstProp, "checked", true);
                                else if (ts == ToggleState.Off) AppendProp(inner, ref firstProp, "checked", false);
                            }
                            if (BoolProp(el, AutomationElement.IsSelectionItemPatternAvailableProperty) && el.TryGetCachedPattern(SelectionItemPattern.Pattern, out pat)) {
                                AppendProp(inner, ref firstProp, "selected", ((SelectionItemPattern)pat).Cached.IsSelected);
                            }
                            if (BoolProp(el, AutomationElement.IsExpandCollapsePatternAvailableProperty) && el.TryGetCachedPattern(ExpandCollapsePattern.Pattern, out pat)) {
                                var es = ((ExpandCollapsePattern)pat).Cached.ExpandCollapseState;
                                if (es == ExpandCollapseState.Expanded) AppendProp(inner, ref firstProp, "expanded", true);
                                else if (es == ExpandCollapseState.Collapsed) AppendProp(inner, ref firstProp, "expanded", false);
                            }
                            if (role == "window" && BoolProp(el, AutomationElement.IsWindowPatternAvailableProperty) && el.TryGetCachedPattern(WindowPattern.Pattern, out pat)) {
                                if (((WindowPattern)pat).Cached.IsModal) AppendProp(inner, ref firstProp, "modal", true);
                            }
                        } catch {}
                        if (hasChildren) el = childEl;
                        if (!firstProp) psb.Append(",\"properties\":{").Append(inner.ToString()).Append('}');
                    }
                    AppendNodeJson(nodes, nodeId, entry.ParentId, role, name, value, enabled, visible, hasBounds, bx, by, bw, bh, null, psb.ToString());
                    if (useMsaa && hwnd != 0 && !isPassword) {
                        if (first && cached.FrameworkId == "Win32") {
                            int before = nodes.Count;
                            string barId = nodeId + ".menubar";
                            AppendNodeJson(nodes, barId, nodeId, "menubar", "", "", true, true, false, 0, 0, 0, 0, "msaa", null);
                            AddMsaaItems(nodes, hwnd, true, barId, limit - nodes.Count, false);
                            if (nodes.Count == before + 1) nodes.RemoveAt(before);
                        }
                        if (item != null && MsaaContainers.Contains(role)) {
                            AddMsaaItems(nodes, hwnd, false, nodeId, limit - nodes.Count, role == "menu");
                        }
                    }
                    first = false;
                    if (!isPassword && nodes.Count + queue.Count < limit) {
                        if (!hasChildren) {
                            try { el = el.GetUpdatedCache(ChildCache); hasChildren = true; } catch { hasChildren = false; }
                        }
                        if (hasChildren) {
                            try {
                                var children = el.CachedChildren;
                                int cCount = children != null ? children.Count : 0;
                                for (int ci = 0; ci < cCount; ci++) {
                                    if (nodes.Count + queue.Count >= limit) { truncated = true; break; }
                                    queue.Enqueue(new Entry { El = children[ci], ParentId = nodeId, HasChildren = false });
                                }
                            } catch {}
                        }
                    } else if (!isPassword && !truncated && nodes.Count + queue.Count >= limit) {
                        if (!hasChildren) {
                            try { if (walker.GetFirstChild(el) != null) truncated = true; } catch {}
                        } else {
                            try { if (el.CachedChildren != null && el.CachedChildren.Count > 0) truncated = true; } catch {}
                        }
                    }
                } catch (ElementNotAvailableException) {}
            }
        } catch { truncated = true; }
        if (nodes.Count > limit) { nodes.RemoveRange(limit, nodes.Count - limit); truncated = true; }
        bool isTrunc = truncated || queue.Count > 0;
        var outSb = new StringBuilder(nodes.Count * 160 + 48);
        outSb.Append("{\"nodes\":[");
        for (int i = 0; i < nodes.Count; i++) {
            if (i > 0) outSb.Append(',');
            outSb.Append(nodes[i]);
        }
        outSb.Append("],\"truncated\":").Append(isTrunc ? "true" : "false").Append('}');
        return outSb.ToString();
    }
}
'@
$msaa = $false
$uiaFast = $false
try {
    Add-Type -AssemblyName WindowsBase
    Add-Type -ReferencedAssemblies UIAutomationClient, UIAutomationTypes, WindowsBase, Accessibility -TypeDefinition ($uiaUsings + $msaaSrc + "`n" + $uiaWalkerSrc)
    $msaa = $true
    $uiaFast = $true
} catch {
    try {
        Add-Type -ReferencedAssemblies Accessibility -TypeDefinition $msaaSrc
        $msaa = $true
    } catch {}
}
$msaaRoles = @{
    2 = 'menubar'; 9 = 'window'; 11 = 'menu'; 12 = 'menuitem'; 18 = 'dialog'; 20 = 'group'; 22 = 'toolbar'; 23 = 'statusbar'
    24 = 'table'; 25 = 'columnheader'; 28 = 'row'; 29 = 'cell'; 30 = 'link'; 33 = 'list'; 34 = 'listitem'; 35 = 'tree'
    36 = 'treeitem'; 37 = 'tabitem'; 41 = 'text'; 42 = 'edit'; 43 = 'button'; 44 = 'checkbox'; 45 = 'radiobutton'
    46 = 'combobox'; 48 = 'progressbar'; 51 = 'slider'; 52 = 'spinner'; 56 = 'splitbutton'; 57 = 'button'; 60 = 'tab'
    62 = 'button'
}
$msaaContainers = @('list', 'tree', 'tab', 'toolbar', 'statusbar', 'menu', 'table')
function Get-MsaaState($node, [int]$state, [string]$role) {
    $props = @{}
    if ($node.properties) { $props = $node.properties }
    if ($role -eq 'checkbox' -or $role -eq 'radiobutton') {
        $props.checkable = $true
        $props.checked = [bool]($state -band 0x10)
    }
    if ($state -band 0x2) { $props.selected = $true }
    if ($state -band 0x4) { $props.focused = $true }
    if ($state -band 0x200) { $props.expanded = $true } elseif ($state -band 0x400) { $props.expanded = $false }
    if ($role -eq 'edit' -and -not ($state -band 0x40)) { $props.editable = $true }
    if ($props.Count -gt 0) { $node.properties = $props }
    if ($state -band 0x1) { $node.enabled = $false }
}
function Add-MsaaItems($nodes, [long]$hwnd, [bool]$menuBar, [string]$parentId, [int]$room, [bool]$objects = $false) {
    if ($room -le 0) { return }
    foreach ($item in [UitaMsaa]::Children($hwnd, $menuBar, ($menuBar -or $objects), [Math]::Min($room, 400))) {
        $role = $msaaRoles[$item.Role]
        if (-not $role) { $role = 'pane' }
        $bounds = $null
        if ($item.W -gt 0 -and $item.H -gt 0) { $bounds = @{x = $item.X; y = $item.Y; width = $item.W; height = $item.H} }
        $child = @{
            id = "$parentId.m$($item.ChildId)"; parent_id = $parentId; role = $role; name = [string]$item.Name
            text = [string]$item.Value; enabled = $true; visible = -not ($item.State -band 0x8000) -and $bounds -ne $null
            bounds = $bounds; source = 'msaa'
        }
        Get-MsaaState $child $item.State $role
        $nodes.Add($child)
    }
}
function Get-UitaTree([int]$limit) {
    $nodes = [System.Collections.Generic.List[object]]::new()
    $queue = [System.Collections.Queue]::new()
    $truncated = $false
    $root = $null
    # Start from the foreground window. Climbing from the focused element reached the desktop while a menu was open.
    if ($msaa) {
        try {
            $fg = [UitaMsaa]::Foreground()
            if ($fg -ne 0) { $root = $elementType::FromHandle([IntPtr]$fg) }
        } catch { $root = $null }
    }
    if (-not $root) { $root = $elementType::FocusedElement }
    while ($root) {
        $parent = $walker.GetParent($root)
        if (-not $parent -or [System.Windows.Automation.Automation]::Compare($parent, $desktop)) { break }
        $root = $parent
    }
    $roots = @()
    if ($root) { $roots += $root }
    if ($root -and $msaa) {
        # An open popup menu is a top-level #32768 window of its own.
        try {
            $rootPid = $root.Current.ProcessId
            $cond = [System.Windows.Automation.PropertyCondition]::new($elementType::ClassNameProperty, '#32768')
            foreach ($menu in $desktop.FindAll([System.Windows.Automation.TreeScope]::Children, $cond)) {
                if ($menu.Current.ProcessId -eq $rootPid -and -not $menu.Current.IsOffscreen) { $roots += $menu }
            }
        } catch {}
    }
    foreach ($r in $roots) { $queue.Enqueue(@($r, $null)) }
    $first = $true
    try {
    while ($queue.Count -gt 0 -and $nodes.Count -lt $limit) {
        $pair = $queue.Dequeue()
        $element = $pair[0]
        $parentId = $pair[1]
        try {
            $current = $element.Current
            $role = $current.ControlType.ProgrammaticName.Split('.')[-1].ToLowerInvariant()
            $rect = $current.BoundingRectangle
            $bounds = $null
            if (-not $rect.IsEmpty -and $rect.Width -gt 0 -and $rect.Height -gt 0) {
                $bounds = @{x = [int]$rect.X; y = [int]$rect.Y; width = [int]$rect.Width; height = [int]$rect.Height}
            }
            $name = [string]$current.Name
            $value = ''
            $hwnd = [long]$current.NativeWindowHandle
            $item = $null
            $editable = $false
            if ($msaa -and $hwnd -ne 0 -and $role -eq 'pane') {
                $item = [UitaMsaa]::Self($hwnd)
                if ($item -and $msaaRoles[$item.Role]) {
                    $role = $msaaRoles[$item.Role]
                    if ($role -eq 'edit') {
                        # MSAA names an edit box by its label; its content is the value. UIA gave the content as the name.
                        $name = [string]$item.Name
                        if (-not ($item.State -band 0x20000000)) { $value = [string]$item.Value }
                    }
                } else { $item = $null }
            }
            $isPassword = $current.IsPassword -or ($item -and ($item.State -band 0x20000000))
            if ($isPassword) {
                $name = ''
                $value = ''
            } elseif (-not $item) {
                try {
                    $pattern = $null
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$pattern)) {
                        $value = [string]$pattern.Current.Value
                        $editable = -not $pattern.Current.IsReadOnly -and ($role -eq 'edit' -or $role -eq 'document' -or $role -eq 'combobox')
                    } elseif ($element.TryGetCurrentPattern([System.Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) {
                        $value = [string]$pattern.DocumentRange.GetText(2048)
                    }
                } catch {}
            }
            if ($value.Length -gt 2048) { $value = $value.Substring(0, 2048) }
            if ($name.Length -gt 512) { $name = $name.Substring(0, 512) }
            $identity = $element.GetRuntimeId() -join '.'
            $nodeId = "win:$($current.ProcessId):$identity"
            $node = @{
                id = $nodeId; parent_id = $parentId; role = $role; name = $name; text = $value
                enabled = $current.IsEnabled; visible = -not $current.IsOffscreen; bounds = $bounds
            }
            if ($current.IsPassword) { $node.properties = @{ password = $true } }
            elseif ($isPassword) { $node.properties = @{ password = $true } }
            if ($item -and -not $isPassword) {
                Get-MsaaState $node $item.State $role
            } elseif (-not $isPassword) {
                $props = @{}
                if ($current.HasKeyboardFocus) { $props.focused = $true }
                if ($editable) { $props.editable = $true }
                if ($role -eq 'pane' -and $name) {
                    # A named pane that can be invoked is a button. Task dialog buttons (Notepad's save prompt) expose
                    # no pattern to the managed client, so a small, focusable, named leaf pane counts as one as well.
                    try {
                        $pattern = $null
                        $invokable = $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$pattern)
                        if (-not $invokable -and $current.IsKeyboardFocusable -and $bounds -and $bounds.height -le 48 -and -not $walker.GetFirstChild($element)) {
                            $invokable = $true
                        }
                        if ($invokable) {
                            $node.role = 'button'
                            $props.clickable = $true
                        }
                    } catch {}
                }
                try {
                    $pattern = $null
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$pattern)) {
                        $toggle = [string]$pattern.Current.ToggleState
                        $props.checkable = $true
                        if ($toggle -eq 'On') { $props.checked = $true } elseif ($toggle -eq 'Off') { $props.checked = $false }
                    }
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$pattern)) {
                        $props.selected = [bool]$pattern.Current.IsSelected
                    }
                    if ($element.TryGetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern, [ref]$pattern)) {
                        $state = [string]$pattern.Current.ExpandCollapseState
                        if ($state -eq 'Expanded') { $props.expanded = $true } elseif ($state -eq 'Collapsed') { $props.expanded = $false }
                    }
                    if ($role -eq 'window' -and $element.TryGetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern, [ref]$pattern)) {
                        if ($pattern.Current.IsModal) { $props.modal = $true }
                    }
                } catch {}
                if ($props.Count -gt 0) { $node.properties = $props }
            }
            $nodes.Add($node)
            if ($msaa -and $hwnd -ne 0 -and -not $isPassword) {
                if ($first -and $current.FrameworkId -eq 'Win32') {
                    $bar = @{ id = "$nodeId.menubar"; parent_id = $nodeId; role = 'menubar'; name = ''; text = ''; enabled = $true; visible = $true; bounds = $null; source = 'msaa' }
                    $before = $nodes.Count
                    $nodes.Add($bar)
                    Add-MsaaItems $nodes $hwnd $true $bar.id ($limit - $nodes.Count)
                    if ($nodes.Count -eq $before + 1) { $nodes.RemoveAt($before) }
                }
                if ($item -and $msaaContainers -contains $role) {
                    Add-MsaaItems $nodes $hwnd $false $nodeId ($limit - $nodes.Count) ($role -eq 'menu')
                }
            }
            $first = $false
            if (-not $isPassword) {
                $child = $walker.GetFirstChild($element)
                while ($child -and $nodes.Count + $queue.Count -lt $limit) {
                    $queue.Enqueue(@($child, $nodeId))
                    $child = $walker.GetNextSibling($child)
                }
                if ($child) { $truncated = $true }
            }
        } catch [System.Windows.Automation.ElementNotAvailableException] {}
    }
    } catch { $truncated = $true }
    if ($nodes.Count -gt $limit) { $nodes.RemoveRange($limit, $nodes.Count - $limit); $truncated = $true }
    return @{nodes = @($nodes.ToArray()); truncated = [bool]($truncated -or $queue.Count -gt 0)}
}
function Get-UitaTreeJson([int]$limit) {
    if ($uiaFast) {
        try { return [UitaTreeWalker]::CollectJson($limit, $msaa) } catch {}
    }
    return (ConvertTo-Json -InputObject (Get-UitaTree $limit) -Depth 5 -Compress)
}
"""

WINDOWS_TREE = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
""" + WINDOWS_TREE_CORE + r"""
$lim = 300
if ($args.Count -ge 1 -and $args[0] -match '^\d+$') {
    $lim = [Math]::Max(1, [Math]::Min([int]$args[0], 2500))
}
Get-UitaTreeJson $lim
"""

WINDOWS_TREE_SERVER = r"""
$ErrorActionPreference = 'Stop'
[Console]::InputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
""" + WINDOWS_TREE_CORE + r"""
[Console]::Out.WriteLine('READY')
[Console]::Out.Flush()
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $trimmed = $line.Trim()
    if ($trimmed -eq 'QUIT') { break }
    $limit = 300
    if ($trimmed -match '^SNAPSHOT\s+(\d+)$') {
        $limit = [Math]::Max(1, [Math]::Min([int]$Matches[1], 2500))
    }
    try {
        $out = Get-UitaTreeJson $limit
    } catch {
        $out = '{"nodes":[],"truncated":false}'
    }
    [Console]::Out.WriteLine($out)
    [Console]::Out.Flush()
}
"""


def try_windows_jab_click(driver, node, snapshot=None, *, force=False):
    """Invoke a native Windows Java Access Bridge action on clickable JAB nodes."""
    if not isinstance(node, dict):
        return None
    node_id = str(node.get("id") or "")
    if not node_id.startswith("jab:"):
        return None
    click_actions = getattr(driver, "_JAB_CLICK_ACTIONS", JAB_CLICK_ACTIONS)
    clickable_roles = getattr(driver, "_JAB_CLICKABLE_ROLES", JAB_CLICKABLE_ROLES)
    actions = node.get("actions") or ()
    role = str(node.get("role") or "").strip().lower()
    props = node.get("properties") if isinstance(node.get("properties"), dict) else {}
    if not force and (role == "textbox" or bool(props.get("editable")) or bool(props.get("password"))):
        return None
    action_name = None
    if actions:
        by_low = {str(a).strip().lower(): str(a).strip() for a in actions if a and str(a).strip()}
        for preferred in click_actions:
            if preferred in by_low:
                action_name = by_low[preferred]
                break
        if action_name is None:
            if force and (role in clickable_roles or bool(props.get("clickable"))):
                action_name = "click"
            else:
                return None
    else:
        if role in clickable_roles or bool(props.get("clickable")) or force:
            action_name = "click"
        else:
            return None
    try:
        parse_jab_node_target = _windows_jab_mod().parse_jab_node_target
    except Exception:
        return None
    target = parse_jab_node_target(node, snapshot)
    if target is None:
        return None
    hwnd, child_path = target
    jab = driver._get_jab()
    if jab is None or not getattr(jab, "available", False):
        return None
    perform = getattr(jab, "perform_action", None)
    if not callable(perform):
        return None
    try:
        ok = bool(perform(hwnd, child_path, action_name))
    except Exception:
        return None
    if not ok:
        return None
    return {
        "ok": True,
        "method": "jab_action",
        "action": action_name,
        "node_id": node_id,
    }


def collect_windows_tree(driver, limit):
    """Collect a Windows accessibility tree via JAB (for JVM windows) or UIA/MSAA PowerShell worker."""
    time_mod = _resolve("time", time, _ORIG_TIME)
    os_cmd = _resolve("os_command", _os_command)
    win_tree_server = _resolve("WINDOWS_TREE_SERVER", WINDOWS_TREE_SERVER, _ORIG_WINDOWS_TREE_SERVER)
    win_tree = _resolve("WINDOWS_TREE", WINDOWS_TREE, _ORIG_WINDOWS_TREE)

    fg_hwnd, fg_pid, fg_class = driver.win.foreground_window_info()
    jab_data = None
    is_jvm_fg = False
    if fg_hwnd and fg_class:
        try:
            is_jvm_fg = _windows_jab_mod().is_jvm_window_class(fg_class)
        except Exception:
            is_jvm_fg = False
    jab = driver._get_jab() if is_jvm_fg else getattr(driver, "jab", None)
    if is_jvm_fg and jab is not None and getattr(jab, "available", False):
        try:
            jab_data = jab.snapshot_hwnd(fg_hwnd, pid=fg_pid, limit=limit)
        except Exception:
            jab_data = None
    if jab_data and jab_data.get("nodes"):
        t1 = time_mod.monotonic()
        return jab_data, t1, "windows_jab"

    win_script = getattr(driver, "_win_script_path", None)
    if not win_script or not Path(win_script).is_file():
        fd, win_script = tempfile.mkstemp(prefix="uita-win-tree-", suffix=".ps1")
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
                fh.write(win_tree_server)
        except Exception:
            try:
                Path(win_script).unlink(missing_ok=True)
            except OSError:
                pass
            raise
        driver._win_script_path = win_script
    data = driver._query_line_worker(
        "_win_worker",
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", win_script],
        limit,
        timeout=12.0,
    )
    if data is not None:
        t1 = time_mod.monotonic()
        engine = "windows_uia_worker"
    else:
        fd, oneshot_script = tempfile.mkstemp(prefix="uita-win-once-", suffix=".ps1")
        try:
            with os.fdopen(fd, "w", encoding="utf-8-sig") as fh:
                fh.write(win_tree)
            encoded = os_cmd(
                "powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", oneshot_script, str(limit), timeout=14,
            )
        finally:
            try:
                Path(oneshot_script).unlink(missing_ok=True)
            except OSError:
                pass
        t1 = time_mod.monotonic()
        data = json.loads(encoded.decode("utf-8-sig"))
        engine = "windows_uia"
    if is_jvm_fg and isinstance(data, dict) and len(data.get("nodes") or ()) <= 3:
        data["jab_hint"] = (
            "Foreground window is a JVM window (" + fg_class + ") exposing only a shallow UIA frame. "
            "Bundle jdk.accessibility and enable Java Access Bridge (`jabswitch -enable`) for full semantics."
        )
    return data, t1, engine


_ORIG_CTYPES = ctypes
_ORIG_SUBPROCESS = subprocess
_ORIG_TIME = time
_ORIG_MAX_CLIPBOARD_BYTES = MAX_CLIPBOARD_BYTES
_ORIG_WINDOWS_TREE = WINDOWS_TREE
_ORIG_WINDOWS_TREE_SERVER = WINDOWS_TREE_SERVER
