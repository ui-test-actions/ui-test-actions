"""Persistent Win32 GDI BitBlt + CreateDIBSection screen capture via ctypes.

Eliminates per-frame GDI HBITMAP allocation/teardown and PIL.ImageGrab overhead
on Windows by reusing a single compatible DC and top-down 32-bit BGRX DIBSection
across frames (reallocated automatically if screen resolution changes).

Degrades transparently to `PIL.ImageGrab.grab()` on any error, non-Windows OS,
or when `UI_TEST_WIN32_NATIVE_CAPTURE=0`.
"""

from __future__ import annotations

import ctypes
import os
import threading


_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000
_DIB_RGB_COLORS = 0
_BI_RGB = 0


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


class Win32ScreenCapture:
    """Thread-safe persistent Win32 GDI BitBlt screen grabber."""

    def __init__(self, user32, gdi32):
        self._user32 = user32
        self._gdi32 = gdi32
        self._lock = threading.Lock()
        self._closed = False
        self._mem_dc = None
        self._hbmp = None
        self._old_obj = None
        self._bits_ptr = 0
        self._size = (0, 0)
        self._byte_size = 0

    @classmethod
    def open(cls) -> "Win32ScreenCapture | None":
        if os.name != "nt" or os.environ.get("UI_TEST_WIN32_NATIVE_CAPTURE", "1") == "0":
            return None
        try:
            # Use private WinDLL instances rather than mutating process-wide ctypes.windll singletons.
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
            cls._configure(user32, gdi32)
            return cls(user32, gdi32)
        except Exception:
            return None

    @staticmethod
    def _configure(user32, gdi32):
        user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        user32.GetSystemMetrics.restype = ctypes.c_int
        user32.GetDC.argtypes = [ctypes.c_void_p]
        user32.GetDC.restype = ctypes.c_void_p
        user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        user32.ReleaseDC.restype = ctypes.c_int

        gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
        gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
        gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
        gdi32.DeleteDC.restype = ctypes.c_int
        gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        gdi32.SelectObject.restype = ctypes.c_void_p
        gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
        gdi32.DeleteObject.restype = ctypes.c_int
        gdi32.CreateDIBSection.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_BITMAPINFO),
            ctypes.c_uint,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        gdi32.CreateDIBSection.restype = ctypes.c_void_p
        gdi32.BitBlt.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_uint32,
        ]
        gdi32.BitBlt.restype = ctypes.c_int

    def _release_dib_locked(self) -> None:
        if self._mem_dc and self._old_obj:
            try:
                self._gdi32.SelectObject(self._mem_dc, self._old_obj)
            except Exception:
                pass
            self._old_obj = None
        if self._hbmp:
            try:
                self._gdi32.DeleteObject(self._hbmp)
            except Exception:
                pass
            self._hbmp = None
        if self._mem_dc:
            try:
                self._gdi32.DeleteDC(self._mem_dc)
            except Exception:
                pass
            self._mem_dc = None
        self._bits_ptr = 0
        self._size = (0, 0)
        self._byte_size = 0

    def _ensure_dib_locked(self, screen_dc, width: int, height: int) -> bool:
        if self._mem_dc and self._hbmp and self._bits_ptr and self._size == (width, height):
            return True
        self._release_dib_locked()
        mem_dc = self._gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height  # negative height => top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bits = ctypes.c_void_p()
        hbmp = self._gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), _DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not hbmp or not bits.value:
            self._gdi32.DeleteDC(mem_dc)
            return False
        old_obj = self._gdi32.SelectObject(mem_dc, hbmp)
        self._mem_dc = mem_dc
        self._hbmp = hbmp
        self._old_obj = old_obj
        self._bits_ptr = int(bits.value)
        self._size = (width, height)
        self._byte_size = width * height * 4
        return True

    def capture_image(self):
        """Capture the primary desktop into a PIL RGB Image, or return None on fallback."""
        try:
            from PIL import Image
        except ImportError:
            return None
        with self._lock:
            if self._closed:
                return None
            w = int(self._user32.GetSystemMetrics(_SM_CXSCREEN))
            h = int(self._user32.GetSystemMetrics(_SM_CYSCREEN))
            if w <= 0 or h <= 0 or w > 16384 or h > 16384:
                return None
            screen_dc = self._user32.GetDC(None)
            if not screen_dc:
                return None
            try:
                if not self._ensure_dib_locked(screen_dc, w, h):
                    return None
                ok = self._gdi32.BitBlt(
                    self._mem_dc, 0, 0, w, h, screen_dc, 0, 0, _SRCCOPY | _CAPTUREBLT
                )
                if not ok:
                    self._release_dib_locked()
                    return None
                arr = (ctypes.c_char * self._byte_size).from_address(self._bits_ptr)
                return Image.frombytes("RGB", (w, h), memoryview(arr), "raw", "BGRX", w * 4, 1)
            except Exception:
                self._release_dib_locked()
                return None
            finally:
                try:
                    self._user32.ReleaseDC(None, screen_dc)
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._release_dib_locked()
