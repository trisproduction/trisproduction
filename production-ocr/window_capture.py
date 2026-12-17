"""Windows window discovery and screen capture for OBS / game HUD OCR."""

from __future__ import annotations

import sys
from typing import Callable

import cv2
import mss
import numpy as np

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    PW_RENDERFULLCONTENT = 0x00000002
else:
    user32 = None
    gdi32 = None
    PW_RENDERFULLCONTENT = 0


def _require_win32() -> None:
    if user32 is None:
        raise RuntimeError("Window capture is only supported on Windows.")


def list_windows() -> list[tuple[int, str]]:
    """Return visible top-level windows as (hwnd, title) pairs."""
    _require_win32()
    results: list[tuple[int, str]] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if title:
            results.append((int(hwnd), title))
        return True

    user32.EnumWindows(callback, 0)
    results.sort(key=lambda item: item[1].lower())
    return results


def find_window(title_substr: str) -> tuple[int | None, str]:
    """Find the first visible window whose title contains title_substr (case-insensitive)."""
    needle = str(title_substr or "").strip().lower()
    if not needle:
        return None, ""
    for hwnd, title in list_windows():
        if needle in title.lower():
            return hwnd, title
    return None, ""


def get_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) in screen pixels."""
    _require_win32()
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise RuntimeError(f"Could not read window rect for hwnd={hwnd}")
    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)


def _grab_window_printwindow(hwnd: int) -> np.ndarray | None:
    """Capture window pixels via PrintWindow (works when another app covers OBS)."""
    _require_win32()
    left, top, right, bottom = get_window_rect(hwnd)
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None

    hwnd_dc = user32.GetWindowDC(hwnd)
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    if not mem_dc or not bitmap:
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hwnd_dc)
        return None

    gdi32.SelectObject(mem_dc, bitmap)
    ok = user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
    if not ok:
        ok = user32.PrintWindow(hwnd, mem_dc, 0)

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = width
    bmi.biHeight = -height
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0

    buffer_size = width * height * 4
    buffer = (ctypes.c_char * buffer_size)()
    lines = gdi32.GetDIBits(mem_dc, bitmap, 0, height, buffer, ctypes.byref(bmi), 0)

    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(hwnd, hwnd_dc)

    if not ok or lines == 0:
        return None

    frame = np.frombuffer(buffer, dtype=np.uint8).reshape((height, width, 4))
    return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)


def grab_window_bgr(sct: mss.mss, hwnd: int) -> np.ndarray | None:
    """Grab the full window frame as a BGR image."""
    printed = _grab_window_printwindow(hwnd)
    if printed is not None and printed.size > 0:
        return printed

    left, top, right, bottom = get_window_rect(hwnd)
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return None
    shot = sct.grab({"left": left, "top": top, "width": width, "height": height})
    frame = np.array(shot)
    return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)


def crop_relative_roi(frame: np.ndarray, roi: dict) -> np.ndarray | None:
    """Crop ROI relative to the top-left of frame (window or camera frame)."""
    h, w = frame.shape[:2]
    left = int(roi.get("left", 0))
    top = int(roi.get("top", 0))
    width = int(roi.get("width") or 0)
    height = int(roi.get("height") or 0)
    if width < 20 or height < 15:
        return None
    x1 = max(0, min(left, w - 1))
    y1 = max(0, min(top, h - 1))
    x2 = min(w, x1 + width)
    y2 = min(h, y1 + height)
    if x2 <= x1 or y2 <= y1:
        return None
    return frame[y1:y2, x1:x2]
