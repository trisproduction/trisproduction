#!/usr/bin/env python3
"""
Drag a box on the OBS/game window around the BGMI gold team-number badge.
Saves window-relative ROI to config.json.
"""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import mss
import numpy as np

from badge_scan import _obs_preview_canvas
from ocr_worker import resolve_monitor_index
from window_capture import find_window, grab_window_bgr, list_windows

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"

selection = {"start": None, "end": None, "dragging": False}
frame_copy = None


def on_mouse(event, x, y, flags, param):
    global frame_copy
    if event == cv2.EVENT_LBUTTONDOWN:
        selection["start"] = (x, y)
        selection["end"] = (x, y)
        selection["dragging"] = True
    elif event == cv2.EVENT_MOUSEMOVE and selection["dragging"]:
        selection["end"] = (x, y)
    elif event == cv2.EVENT_LBUTTONUP:
        selection["end"] = (x, y)
        selection["dragging"] = False


def grab_snapshot(cfg: dict) -> tuple[np.ndarray, dict]:
    mode = str(cfg.get("captureMode", "window")).lower()
    window_title = str(cfg.get("windowTitle") or "OBS").strip()

    if mode == "window":
        hwnd, title = find_window(window_title)
        if hwnd is None:
            print(f'Could not find window matching "{window_title}". Open windows:')
            for _, wtitle in list_windows()[:20]:
                print(f"  - {wtitle}")
            raise RuntimeError(f'No window found matching "{window_title}"')
        with mss.MSS() as sct:
            bgr = grab_window_bgr(sct, hwnd)
        if bgr is None:
            raise RuntimeError("Could not grab window frame.")
        meta = {"mode": "window", "windowTitle": window_title, "windowLabel": title}
        return bgr, meta

    with mss.MSS() as sct:
        monitors = sct.monitors
        monitor_index = resolve_monitor_index(cfg, monitors)
        mon = monitors[monitor_index]
        print(f"Using monitor #{monitor_index}: {mon.get('width')}x{mon.get('height')} at ({mon['left']}, {mon['top']})")
        shot = sct.grab(mon)
        bgr = cv2.cvtColor(np.array(shot), cv2.COLOR_BGRA2BGR)
        meta = {"mode": "monitor", "monitorIndex": monitor_index, "mon": mon}
    return bgr, meta


def main() -> int:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if str(cfg.get("captureMode", "")).lower() != "window":
        cfg["captureMode"] = "window"
    if not cfg.get("windowTitle"):
        cfg["windowTitle"] = "OBS"

    try:
        bgr, meta = grab_snapshot(cfg)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1

    global frame_copy
    frame_copy = bgr.copy()
    win = "Pick team number ROI — drag box around FULL white number (both digits e.g. 14), ENTER save, ESC cancel"
    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    cv2.setMouseCallback(win, on_mouse)

    print()
    if meta["mode"] == "window":
        print(f'Window: {meta.get("windowLabel")}')
    print("Instructions:")
    print("  1. Make sure OBS preview shows the player card with white team number (e.g. 14)")
    print("  2. Drag a TIGHT box around ONLY the white number — not Team14 / player name")
    print("  3. Press ENTER to save, ESC to cancel")

    preview_rect = None
    try:
        canvas, px, py = _obs_preview_canvas(frame_copy, cfg)
        preview_rect = (px, py, canvas.shape[1], canvas.shape[0])
    except Exception:
        preview_rect = None

    while True:
        display = frame_copy.copy()
        if preview_rect is not None:
            px, py, pw, ph = preview_rect
            cv2.rectangle(display, (px, py), (px + pw, py + ph), (255, 180, 0), 2)
            cv2.putText(
                display,
                "game preview",
                (px + 8, py + 24),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.7,
                (255, 180, 0),
                2,
            )
        if selection["start"] and selection["end"]:
            x1, y1 = selection["start"]
            x2, y2 = selection["end"]
            cv2.rectangle(display, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.imshow(win, display)
        key = cv2.waitKey(20) & 0xFF
        if key == 27:
            print("Cancelled.")
            break
        if key in (13, 10):
            if not selection["start"] or not selection["end"]:
                print("Draw a box first.")
                continue
            x1, y1 = selection["start"]
            x2, y2 = selection["end"]
            left = min(x1, x2)
            top = min(y1, y2)
            width = abs(x2 - x1)
            height = abs(y2 - y1)
            if width < 20 or height < 15:
                print("Box too small — drag a larger area around the white number.")
                continue
            if width < 55:
                print(f"Warning: width {width}px is narrow for two-digit slots (14, 16). Include BOTH digits with a little padding.")

            if meta["mode"] == "window":
                cfg["captureMode"] = "window"
                cfg["windowTitle"] = meta["windowTitle"]
                cfg["roiRelative"] = True
                cfg["autoFindBadge"] = False
                cfg["roi"] = {"left": left, "top": top, "width": width, "height": height}
            else:
                mon = meta["mon"]
                cfg["captureMode"] = "monitor"
                cfg["monitorIndex"] = meta["monitorIndex"]
                cfg["roiRelative"] = False
                cfg["roi"] = {
                    "left": left + int(mon["left"]),
                    "top": top + int(mon["top"]),
                    "width": width,
                    "height": height,
                }

            CONFIG_PATH.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
            print(f"Saved ROI: left={cfg['roi']['left']}, top={cfg['roi']['top']}, width={width}, height={height}")
            print(f"Updated {CONFIG_PATH}")
            break

    cv2.destroyAllWindows()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
