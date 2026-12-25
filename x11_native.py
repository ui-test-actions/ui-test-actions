"""In-process Linux X11 input (XTest) and framebuffer capture (MIT-SHM) via ctypes.

Eliminates per-event `xdotool` subprocess forks for pointer moves, drags, clicks,
scrolls, cursor/active-window queries, and unshifted key chords, and provides
zero-subprocess `XShmGetImage` screen capture on Xvfb/X11 displays.

Every operation degrades cleanly to the proven `xdotool` / `ImageGrab` fallback
when `DISPLAY` is absent, libraries or extensions are missing, a keysym requires
shift-level translation, or the X visual pixel format is non-standard.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
import time


# X11 / XShm / SysV IPC constants
_ZPIXMAP = 2
_IPC_PRIVATE = 0
_IPC_CREAT = 0o1000
_IPC_RMID = 0
_ANY_PROPERTY_TYPE = 0
_XA_WINDOW = 33
_CURRENT_TIME = 0
_LSB_FIRST = 0
_DEFAULT_KEY_DELAY_MS = 12.0
# Active modifier masks safe to clear before sending a key chord (never CapsLock/NumLock).
_MODIFIER_MASK_KEYSYMS = (
    (0x01, ("Shift_L", "Shift_R")),
    (0x04, ("Control_L", "Control_R")),
    (0x08, ("Alt_L", "Alt_R")),
    (0x40, ("Super_L", "Super_R")),
)


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_void_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
        ("obdata", ctypes.c_void_p),
    ]


class _XShmSegmentInfo(ctypes.Structure):
    _fields_ = [
        ("shmseg", ctypes.c_ulong),
        ("shmid", ctypes.c_int),
        ("shmaddr", ctypes.c_void_p),
        ("readOnly", ctypes.c_int),
    ]


class _XErrorEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("resourceid", ctypes.c_ulong),
        ("serial", ctypes.c_ulong),
        ("error_code", ctypes.c_ubyte),
        ("request_code", ctypes.c_ubyte),
        ("minor_code", ctypes.c_ubyte),
    ]


_X_ERROR_HANDLER_TYPE = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(_XErrorEvent))
_X_ERROR_LOCK = threading.Lock()
_X_ERROR_CODES: dict[int, int] = {}
_X_ERROR_HANDLER_INSTALLED = False


def _x11_error_callback(display_ptr, err_ptr):
    """Non-fatal Xlib error handler preventing _XDefaultError from calling exit(1)."""
    try:
        dpy_key = int(display_ptr or 0)
        code = int(err_ptr.contents.error_code) if err_ptr else -1
        with _X_ERROR_LOCK:
            _X_ERROR_CODES[dpy_key] = code
    except Exception:
        pass
    return 0


# Keep a module-level strong reference so GC can never collect the C callback trampoline.
_X_ERROR_HANDLER = _X_ERROR_HANDLER_TYPE(_x11_error_callback)


def _clear_x11_error(display_ptr) -> None:
    dpy_key = int(display_ptr or 0)
    with _X_ERROR_LOCK:
        _X_ERROR_CODES.pop(dpy_key, None)


def _pop_x11_error(display_ptr) -> int | None:
    dpy_key = int(display_ptr or 0)
    with _X_ERROR_LOCK:
        return _X_ERROR_CODES.pop(dpy_key, None)


def _load_cdll(*names: str):
    for name in names:
        if not name:
            continue
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    return None


class X11Session:
    """Thread-safe persistent X11 connection for XTest input and MIT-SHM screen capture."""

    def __init__(self, x11, xtst, xext, libc, display, root, screen, *, shm_available=False):
        self._x11 = x11
        self._xtst = xtst
        self._xext = xext
        self._libc = libc
        self._display = display
        self._root = root
        self._screen = screen
        self._lock = threading.Lock()
        self._closed = False
        self._shm_available = shm_available
        self._shm_image = None
        self._shm_info = None
        self._shm_size = (0, 0)
        self._shm_byte_size = 0
        self._keysym_cache: dict[str, int | None] = {}
        self._net_active_window = x11.XInternAtom(display, b"_NET_ACTIVE_WINDOW", 0)
        self._atom_cache: dict[str, int] = {
            "CLIPBOARD": int(x11.XInternAtom(display, b"CLIPBOARD", 0) or 0),
        }

    @classmethod
    def open(cls, display_name: str | None = None) -> "X11Session | None":
        if os.name == "nt" or os.environ.get("UI_TEST_X11_NATIVE", "1") == "0":
            return None
        disp = display_name if display_name is not None else os.environ.get("DISPLAY")
        if not disp:
            return None
        x11 = _load_cdll("libX11.so.6", "libX11.so", ctypes.util.find_library("X11") or "")
        xtst = _load_cdll("libXtst.so.6", "libXtst.so", ctypes.util.find_library("Xtst") or "")
        if x11 is None or xtst is None:
            return None
        cls._configure_bindings(x11, xtst)
        # Initialize Xlib multi-thread safety (safe no-op if already initialized).
        try:
            x11.XInitThreads()
        except Exception:
            pass
        # Install non-fatal Xlib error handler once so async BadAccess/BadMatch/BadWindow never calls exit(1).
        global _X_ERROR_HANDLER_INSTALLED
        with _X_ERROR_LOCK:
            if not _X_ERROR_HANDLER_INSTALLED and hasattr(x11, "XSetErrorHandler"):
                try:
                    x11.XSetErrorHandler(_X_ERROR_HANDLER)
                    _X_ERROR_HANDLER_INSTALLED = True
                except Exception:
                    pass
        dpy = x11.XOpenDisplay(disp.encode("utf-8"))
        if not dpy:
            return None
        ev_base = ctypes.c_int()
        err_base = ctypes.c_int()
        major = ctypes.c_int()
        minor = ctypes.c_int()
        if not xtst.XTestQueryExtension(
            dpy, ctypes.byref(ev_base), ctypes.byref(err_base), ctypes.byref(major), ctypes.byref(minor)
        ):
            x11.XCloseDisplay(dpy)
            return None
        screen = x11.XDefaultScreen(dpy)
        root = x11.XRootWindow(dpy, screen)

        xext = _load_cdll("libXext.so.6", "libXext.so", ctypes.util.find_library("Xext") or "")
        libc = _load_cdll("libc.so.6", ctypes.util.find_library("c") or "")
        shm_available = False
        if xext is not None and libc is not None:
            try:
                cls._configure_shm_bindings(xext, libc)
                shm_available = bool(xext.XShmQueryExtension(dpy))
            except Exception:
                shm_available = False
        return cls(x11, xtst, xext, libc, dpy, root, screen, shm_available=shm_available)

    @staticmethod
    def _configure_bindings(x11, xtst):
        x11.XInitThreads.restype = ctypes.c_int
        x11.XInitThreads.argtypes = []
        x11.XOpenDisplay.restype = ctypes.c_void_p
        x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        x11.XCloseDisplay.restype = ctypes.c_int
        x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        x11.XDefaultScreen.restype = ctypes.c_int
        x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        x11.XRootWindow.restype = ctypes.c_ulong
        x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        x11.XFlush.restype = ctypes.c_int
        x11.XFlush.argtypes = [ctypes.c_void_p]
        x11.XSync.restype = ctypes.c_int
        x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        if hasattr(x11, "XSetErrorHandler"):
            x11.XSetErrorHandler.restype = ctypes.c_void_p
            x11.XSetErrorHandler.argtypes = [_X_ERROR_HANDLER_TYPE]
        x11.XFree.restype = ctypes.c_int
        x11.XFree.argtypes = [ctypes.c_void_p]
        x11.XInternAtom.restype = ctypes.c_ulong
        x11.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        if hasattr(x11, "XGetSelectionOwner"):
            x11.XGetSelectionOwner.restype = ctypes.c_ulong
            x11.XGetSelectionOwner.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        x11.XQueryPointer.restype = ctypes.c_int
        x11.XQueryPointer.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_uint),
        ]
        x11.XGetWindowProperty.restype = ctypes.c_int
        x11.XGetWindowProperty.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.c_long, ctypes.c_long, ctypes.c_int, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        x11.XGetWindowAttributes.restype = ctypes.c_int
        x11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XWindowAttributes),
        ]
        x11.XStringToKeysym.restype = ctypes.c_ulong
        x11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        if hasattr(x11, "XkbKeycodeToKeysym"):
            x11.XkbKeycodeToKeysym.restype = ctypes.c_ulong
            x11.XkbKeycodeToKeysym.argtypes = [ctypes.c_void_p, ctypes.c_ubyte, ctypes.c_uint, ctypes.c_uint]

        xtst.XTestQueryExtension.restype = ctypes.c_int
        xtst.XTestQueryExtension.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ]
        xtst.XTestFakeMotionEvent.restype = ctypes.c_int
        xtst.XTestFakeMotionEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
        xtst.XTestFakeButtonEvent.restype = ctypes.c_int
        xtst.XTestFakeButtonEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
        xtst.XTestFakeKeyEvent.restype = ctypes.c_int
        xtst.XTestFakeKeyEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]

    @staticmethod
    def _configure_shm_bindings(xext, libc):
        xext.XShmQueryExtension.restype = ctypes.c_int
        xext.XShmQueryExtension.argtypes = [ctypes.c_void_p]
        xext.XShmCreateImage.restype = ctypes.POINTER(_XImage)
        xext.XShmCreateImage.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
            ctypes.c_void_p, ctypes.POINTER(_XShmSegmentInfo), ctypes.c_uint, ctypes.c_uint,
        ]
        xext.XShmAttach.restype = ctypes.c_int
        xext.XShmAttach.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XShmSegmentInfo)]
        xext.XShmDetach.restype = ctypes.c_int
        xext.XShmDetach.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XShmSegmentInfo)]
        xext.XShmGetImage.restype = ctypes.c_int
        xext.XShmGetImage.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XImage),
            ctypes.c_int, ctypes.c_int, ctypes.c_ulong,
        ]
        libc.shmget.restype = ctypes.c_int
        libc.shmget.argtypes = [ctypes.c_int, ctypes.c_size_t, ctypes.c_int]
        libc.shmat.restype = ctypes.c_void_p
        libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libc.shmdt.restype = ctypes.c_int
        libc.shmdt.argtypes = [ctypes.c_void_p]
        libc.shmctl.restype = ctypes.c_int
        libc.shmctl.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]

    def move(self, x: int, y: int) -> None:
        with self._lock:
            if self._closed:
                raise OSError("X11 session closed")
            self._xtst.XTestFakeMotionEvent(self._display, -1, int(x), int(y), _CURRENT_TIME)
            self._x11.XFlush(self._display)

    def mouse_button(self, button: int, pressed: bool) -> None:
        with self._lock:
            if self._closed:
                raise OSError("X11 session closed")
            self._xtst.XTestFakeButtonEvent(self._display, int(button), 1 if pressed else 0, _CURRENT_TIME)
            self._x11.XFlush(self._display)

    def click(self, button: int, repeat: int = 1) -> None:
        with self._lock:
            if self._closed:
                raise OSError("X11 session closed")
            btn = int(button)
            for _ in range(max(1, int(repeat))):
                self._xtst.XTestFakeButtonEvent(self._display, btn, 1, _CURRENT_TIME)
                self._xtst.XTestFakeButtonEvent(self._display, btn, 0, _CURRENT_TIME)
            self._x11.XFlush(self._display)

    def cursor(self) -> tuple[int, int]:
        with self._lock:
            if self._closed:
                raise OSError("X11 session closed")
            root_ret = ctypes.c_ulong()
            child_ret = ctypes.c_ulong()
            rx = ctypes.c_int()
            ry = ctypes.c_int()
            wx = ctypes.c_int()
            wy = ctypes.c_int()
            mask = ctypes.c_uint()
            ok = self._x11.XQueryPointer(
                self._display, self._root,
                ctypes.byref(root_ret), ctypes.byref(child_ret),
                ctypes.byref(rx), ctypes.byref(ry),
                ctypes.byref(wx), ctypes.byref(wy),
                ctypes.byref(mask),
            )
            if not ok:
                raise OSError("XQueryPointer failed")
            return int(rx.value), int(ry.value)

    def active_window(self) -> str | None:
        with self._lock:
            if self._closed:
                return None
            actual_type = ctypes.c_ulong()
            actual_fmt = ctypes.c_int()
            nitems = ctypes.c_ulong()
            bytes_after = ctypes.c_ulong()
            prop = ctypes.c_void_p()
            status = self._x11.XGetWindowProperty(
                self._display, self._root, self._net_active_window,
                0, 1, 0, _ANY_PROPERTY_TYPE,
                ctypes.byref(actual_type), ctypes.byref(actual_fmt),
                ctypes.byref(nitems), ctypes.byref(bytes_after),
                ctypes.byref(prop),
            )
            if status != 0 or not prop.value:
                return None
            try:
                if nitems.value >= 1 and actual_fmt.value == 32:
                    wid = ctypes.cast(prop, ctypes.POINTER(ctypes.c_ulong)).contents.value
                    return f"0x{wid:08x}" if wid else None
                return None
            finally:
                self._x11.XFree(prop)

    def selection_owner(self, selection: str = "CLIPBOARD") -> int | None:
        """Return the X11 Window ID owning *selection* (0 if unowned), or None if unavailable."""
        if not hasattr(self._x11, "XGetSelectionOwner"):
            return None
        with self._lock:
            if self._closed:
                return None
            atom_cache = self.__dict__.setdefault("_atom_cache", {})
            atom = atom_cache.get(selection)
            if atom is None:
                atom = int(self._x11.XInternAtom(self._display, selection.encode("ascii"), 0) or 0)
                atom_cache[selection] = atom
            if not atom:
                return None
            return int(self._x11.XGetSelectionOwner(self._display, atom) or 0)

    def _resolve_keycode_locked(self, name: str) -> int | None:
        if name in self._keysym_cache:
            return self._keysym_cache[name]
        ks = self._x11.XStringToKeysym(name.encode("ascii"))
        kc = int(self._x11.XKeysymToKeycode(self._display, ks)) if ks else 0
        # Verify level-0 keysym matches so shifted punctuation (e.g. 'plus', 'colon')
        # never types its unshifted sibling; let xdotool handle shifted keysyms.
        if kc:
            level0 = int(self._x11.XkbKeycodeToKeysym(self._display, kc, 0, 0))
            if level0 != int(ks):
                kc = 0
        self._keysym_cache[name] = kc or None
        return self._keysym_cache[name]

    def _clear_stuck_modifiers_locked(self) -> bool:
        """Release any stuck Shift/Control/Alt/Super modifiers (matching xdotool --clearmodifiers)."""
        root = getattr(self, "_root", None)
        if not root:
            return False
        root_ret = ctypes.c_ulong()
        child_ret = ctypes.c_ulong()
        rx = ctypes.c_int()
        ry = ctypes.c_int()
        wx = ctypes.c_int()
        wy = ctypes.c_int()
        mask = ctypes.c_uint()
        ok = self._x11.XQueryPointer(
            self._display, root,
            ctypes.byref(root_ret), ctypes.byref(child_ret),
            ctypes.byref(rx), ctypes.byref(ry),
            ctypes.byref(wx), ctypes.byref(wy),
            ctypes.byref(mask),
        )
        if not ok:
            return False
        active_bits = int(mask.value) & 0x4D  # Shift(0x01) | Control(0x04) | Mod1(0x08) | Mod4(0x40)
        if not active_bits:
            return False
        released = False
        for bit, mod_names in _MODIFIER_MASK_KEYSYMS:
            if not (active_bits & bit):
                continue
            for mod_name in mod_names:
                kc = self._resolve_keycode_locked(mod_name)
                if kc:
                    self._xtst.XTestFakeKeyEvent(self._display, kc, 0, _CURRENT_TIME)
                    released = True
        if released:
            self._x11.XSync(self._display, 0)
        return released

    def press_keys(self, keysym_names: list[str], *, delay_s: float | None = None) -> bool:
        """Press and release an unshifted X11 key chord via XTest with XSync and inter-event settle.

        Returns False if disabled via `UI_TEST_X11_NATIVE_KEYS=0` or if any keysym is unmapped
        or requires a non-zero shift level (so the caller falls back cleanly to `xdotool`).
        """
        if os.environ.get("UI_TEST_X11_NATIVE_KEYS", "1") == "0":
            return False
        if not keysym_names or not hasattr(self._x11, "XkbKeycodeToKeysym"):
            return False
        if delay_s is None:
            raw_ms = os.environ.get("UI_TEST_X11_KEY_DELAY_MS", "").strip()
            if raw_ms:
                try:
                    delay_ms = float(raw_ms)
                except ValueError:
                    delay_ms = _DEFAULT_KEY_DELAY_MS
            else:
                delay_ms = _DEFAULT_KEY_DELAY_MS
            step_delay = max(0.0, min(0.25, delay_ms / 1000.0))
        else:
            step_delay = max(0.0, min(0.25, float(delay_s)))
        with self._lock:
            if self._closed:
                return False
            keycodes: list[int] = []
            for name in keysym_names:
                kc = self._resolve_keycode_locked(name)
                if not kc:
                    return False
                keycodes.append(kc)
            if self._clear_stuck_modifiers_locked() and step_delay > 0:
                time.sleep(step_delay)
            pressed: list[int] = []
            try:
                for kc in keycodes:
                    self._xtst.XTestFakeKeyEvent(self._display, kc, 1, _CURRENT_TIME)
                    self._x11.XSync(self._display, 0)
                    pressed.append(kc)
                    if step_delay > 0:
                        time.sleep(step_delay)
            finally:
                for idx, kc in enumerate(reversed(pressed)):
                    self._xtst.XTestFakeKeyEvent(self._display, kc, 0, _CURRENT_TIME)
                    self._x11.XSync(self._display, 0)
                    if step_delay > 0 and idx + 1 < len(pressed):
                        time.sleep(step_delay)
            return True

    def _release_shm_locked(self) -> None:
        if self._shm_info is not None:
            try:
                if self._xext is not None and self._display:
                    self._xext.XShmDetach(self._display, ctypes.byref(self._shm_info))
            except Exception:
                pass
            if self._shm_info.shmaddr and self._shm_info.shmaddr != ctypes.c_void_p(-1).value:
                try:
                    self._libc.shmdt(self._shm_info.shmaddr)
                except Exception:
                    pass
        if self._shm_image:
            # XDestroyImage frees the XImage struct; clear data first because shm owns the buffer.
            try:
                self._shm_image.contents.data = None
                self._x11.XFree(self._shm_image)
            except Exception:
                pass
        self._shm_image = None
        self._shm_info = None
        self._shm_size = (0, 0)
        self._shm_byte_size = 0

    def _ensure_shm_locked(self, width: int, height: int, depth: int, visual) -> bool:
        if self._shm_image is not None and self._shm_size == (width, height):
            return True
        self._release_shm_locked()
        info = _XShmSegmentInfo()
        img = self._xext.XShmCreateImage(
            self._display, visual, depth, _ZPIXMAP, None, ctypes.byref(info), width, height
        )
        if not img:
            return False
        raw_img = img.contents
        if (
            raw_img.bits_per_pixel != 32
            or raw_img.byte_order != _LSB_FIRST
            or raw_img.red_mask != 0xFF0000
            or raw_img.green_mask != 0x00FF00
            or raw_img.blue_mask != 0x0000FF
        ):
            self._x11.XFree(img)
            self._shm_available = False
            return False
        byte_size = raw_img.bytes_per_line * raw_img.height
        shmid = self._libc.shmget(_IPC_PRIVATE, byte_size, _IPC_CREAT | 0o600)
        if shmid < 0:
            self._x11.XFree(img)
            self._shm_available = False
            return False
        addr = self._libc.shmat(shmid, None, 0)
        # Mark segment for removal immediately so even SIGKILL never leaks SysV SHM.
        self._libc.shmctl(shmid, _IPC_RMID, None)
        if not addr or addr == ctypes.c_void_p(-1).value:
            self._x11.XFree(img)
            self._shm_available = False
            return False
        info.shmid = shmid
        info.shmaddr = addr
        info.readOnly = 0
        raw_img.data = addr
        _clear_x11_error(self._display)
        if not self._xext.XShmAttach(self._display, ctypes.byref(info)):
            self._libc.shmdt(addr)
            raw_img.data = None
            self._x11.XFree(img)
            self._shm_available = False
            return False
        self._x11.XSync(self._display, 0)
        if _pop_x11_error(self._display) is not None:
            try:
                self._xext.XShmDetach(self._display, ctypes.byref(info))
            except Exception:
                pass
            self._libc.shmdt(addr)
            raw_img.data = None
            self._x11.XFree(img)
            self._shm_available = False
            return False
        self._shm_image = img
        self._shm_info = info
        self._shm_size = (width, height)
        self._shm_byte_size = byte_size
        return True

    def capture_image(self):
        """Capture the root window via MIT-SHM into a PIL RGB Image, or return None on fallback."""
        if not self._shm_available:
            return None
        try:
            from PIL import Image
        except ImportError:
            return None
        with self._lock:
            if self._closed or not self._shm_available:
                return None
            attrs = _XWindowAttributes()
            if not self._x11.XGetWindowAttributes(self._display, self._root, ctypes.byref(attrs)):
                return None
            w, h = int(attrs.width), int(attrs.height)
            if w <= 0 or h <= 0 or w > 8192 or h > 8192:
                return None
            if not self._ensure_shm_locked(w, h, int(attrs.depth), attrs.visual):
                return None
            _clear_x11_error(self._display)
            ok = self._xext.XShmGetImage(self._display, self._root, self._shm_image, 0, 0, 0xFFFFFFFF)
            err = _pop_x11_error(self._display)
            if not ok or err is not None:
                self._release_shm_locked()
                self._shm_available = False
                return None
            raw_img = self._shm_image.contents
            arr = (ctypes.c_char * self._shm_byte_size).from_address(raw_img.data)
            return Image.frombytes("RGB", (w, h), memoryview(arr), "raw", "BGRX", raw_img.bytes_per_line, 1)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._release_shm_locked()
            if self._display:
                try:
                    self._x11.XCloseDisplay(self._display)
                except Exception:
                    pass
                self._display = None
