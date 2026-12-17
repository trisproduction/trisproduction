#!/usr/bin/env python3
"""
BGMI Production OCR worker — detects team NUMBER only (slots 1–25).
Team name/logo/color are resolved by the Node.js production module.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import cv2
import mss
import numpy as np
import pytesseract
import requests
import socketio

from badge_scan import extract_badge_frame, has_calibrated_roi, max_team_number, valid_team_number
from digit_ocr import ocr_slot_number
from window_capture import crop_relative_roi, find_window, grab_window_bgr

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
DEBUG_DIR = ROOT / "debug"


def log(msg: str) -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    print(line, flush=True)


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Missing config: {CONFIG_PATH}")
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg: dict) -> None:
    with CONFIG_PATH.open("w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def primary_monitor_index(monitors: list[dict]) -> int:
    for i in range(1, len(monitors)):
        if monitors[i].get("is_primary"):
            return i
    return 1 if len(monitors) > 1 else 0


def resolve_monitor_index(cfg: dict, monitors: list[dict]) -> int:
    raw = int(cfg.get("monitorIndex", 0))
    if raw <= 0:
        return primary_monitor_index(monitors)
    return min(max(1, raw), len(monitors) - 1)


def preprocess_variants(frame: np.ndarray) -> list[np.ndarray]:
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    gray = cv2.resize(gray, None, fx=4.0, fy=4.0, interpolation=cv2.INTER_CUBIC)
    gray = cv2.GaussianBlur(gray, (3, 3), 0)

    variants: list[np.ndarray] = []

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    for lower, upper in (
        (np.array([12, 90, 120]), np.array([38, 255, 255])),
        (np.array([18, 70, 90]), np.array([45, 255, 255])),
    ):
        mask = cv2.inRange(hsv, lower, upper)
        mask = cv2.resize(mask, None, fx=4.0, fy=4.0, interpolation=cv2.INTER_CUBIC)
        masked = cv2.bitwise_and(gray, gray, mask=mask)
        _, gold = cv2.threshold(masked, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        variants.append(gold)

    _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    _, otsu_inv = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    adaptive = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 8)
    _, white_hi = cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY)
    _, white_hi_inv = cv2.threshold(gray, 195, 255, cv2.THRESH_BINARY_INV)
    variants.extend([otsu, otsu_inv, adaptive, white_hi, white_hi_inv, gray])
    return variants


def _ocr_on_image(image: np.ndarray, psm: int, cfg: dict | None = None) -> tuple[int | None, float]:
    cap = max_team_number(cfg)
    config = f"--psm {psm} -c tessedit_char_whitelist=0123456789"
    data = pytesseract.image_to_data(image, config=config, output_type=pytesseract.Output.DICT)
    texts = []
    confidences = []
    for text, conf in zip(data.get("text", []), data.get("conf", [])):
        t = str(text or "").strip()
        if not t.isdigit():
            continue
        try:
            c = float(conf)
        except ValueError:
            c = -1.0
        if c < 0:
            continue
        texts.append(t)
        confidences.append(c / 100.0)
    if not texts:
        raw = pytesseract.image_to_string(image, config=config).strip()
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not digits:
            return None, 0.0
        num = int(digits[:2])
        return (num if valid_team_number(num, cfg) else None), 0.45
    joined = "".join(texts)[:2]
    num = int(joined)
    if not valid_team_number(num, cfg):
        return None, 0.0
    score = max(confidences) if confidences else 0.45
    return num, score


def ocr_number(frame: np.ndarray, cfg: dict | None = None) -> tuple[int | None, float]:
    """Primary OCR — white-digit slot reader with legacy tesseract fallback."""
    num, score = ocr_slot_number(frame, cfg)
    if num is not None and score >= 0.35:
        return num, score

    best_num = num
    best_score = score
    for variant in preprocess_variants(frame):
        for psm in (7, 8, 10, 13):
            candidate, candidate_score = _ocr_on_image(variant, psm, cfg)
            if candidate is not None and candidate_score > best_score:
                best_num, best_score = candidate, candidate_score
    return best_num, best_score


class CaptureSource:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.mode = str(cfg.get("captureMode", "window")).lower()
        self.camera_index = max(0, int(cfg.get("cameraIndex", 0)))
        self.window_title = str(cfg.get("windowTitle") or "OBS").strip()
        self.roi = cfg.get("roi") or {}
        self.roi_relative = bool(cfg.get("roiRelative", self.mode in ("window", "camera")))
        self.sct = mss.MSS()
        self.monitors = self.sct.monitors
        self.monitor_index = resolve_monitor_index(cfg, self.monitors)
        self.cap = None
        self.window_hwnd: int | None = None
        self.window_label = ""
        self._window_lookup_at = 0.0
        if self.mode == "camera":
            self.cap = cv2.VideoCapture(self.camera_index, cv2.CAP_DSHOW)
            if not self.cap.isOpened():
                self.cap = cv2.VideoCapture(self.camera_index)
            if not self.cap.isOpened():
                raise RuntimeError(f"Could not open camera index {self.camera_index}")
        elif self.mode == "window":
            self._refresh_window(force=True)

    def update_config(self, cfg: dict) -> None:
        prev_mode = self.mode
        prev_title = self.window_title
        prev_camera = self.camera_index
        self.cfg = cfg
        self.mode = str(cfg.get("captureMode", "window")).lower()
        self.camera_index = max(0, int(cfg.get("cameraIndex", 0)))
        self.window_title = str(cfg.get("windowTitle") or "OBS").strip()
        self.roi = cfg.get("roi") or {}
        self.roi_relative = bool(cfg.get("roiRelative", self.mode in ("window", "camera")))
        self.monitors = self.sct.monitors
        self.monitor_index = resolve_monitor_index(cfg, self.monitors)
        if self.mode == "camera" and (prev_mode != "camera" or prev_camera != self.camera_index):
            if self.cap is not None:
                self.cap.release()
            self.cap = cv2.VideoCapture(self.camera_index, cv2.CAP_DSHOW)
            if not self.cap.isOpened():
                self.cap = cv2.VideoCapture(self.camera_index)
        elif prev_mode == "camera" and self.mode != "camera" and self.cap is not None:
            self.cap.release()
            self.cap = None
        if self.mode == "window" and (self.window_title != prev_title or prev_mode != "window"):
            self._refresh_window(force=True)

    def _refresh_window(self, force: bool = False) -> None:
        now = time.time()
        if not force and self.window_hwnd and now - self._window_lookup_at < 5.0:
            return
        hwnd, title = find_window(self.window_title)
        self.window_hwnd = hwnd
        self.window_label = title or ""
        self._window_lookup_at = now
        if hwnd is None:
            raise RuntimeError(
                f'No window found matching "{self.window_title}". Open OBS/game and set windowTitle in config.'
            )

    def label(self) -> str:
        if self.mode == "camera":
            return f"Camera #{self.camera_index}"
        if self.mode == "window":
            short = self.window_label[:48] if self.window_label else self.window_title
            if has_calibrated_roi(self.cfg):
                roi = self.cfg.get("roi") or {}
                return f"Window: {short} ROI({roi.get('left')},{roi.get('top')})"
            if self.cfg.get("autoFindBadge", False):
                return f"Window: {short} auto-badge"
            return f"Window: {short} (no ROI — calibrate first)"
        mon = self.monitors[self.monitor_index]
        name = mon.get("name") or f"Monitor #{self.monitor_index}"
        primary = " primary" if mon.get("is_primary") else ""
        return f"{name}{primary} ROI"

    def _ocr_crop(self, full: np.ndarray) -> np.ndarray | None:
        """Return only the calibrated/manual ROI crop — never the full OBS window."""
        if has_calibrated_roi(self.cfg):
            return crop_relative_roi(full, self.cfg.get("roi") or {})
        if self.mode in ("window", "camera") or self.roi_relative:
            return crop_relative_roi(full, self.roi)
        return None

    def grab_full(self) -> np.ndarray | None:
        if self.mode == "camera":
            ok, frame = self.cap.read()
            return frame if ok and frame is not None else None

        if self.mode == "window":
            try:
                self._refresh_window()
            except RuntimeError:
                return None
            if self.window_hwnd is None:
                return None
            return grab_window_bgr(self.sct, self.window_hwnd)

        mon = self.monitors[self.monitor_index]
        shot = self.sct.grab(mon)
        return cv2.cvtColor(np.array(shot), cv2.COLOR_BGRA2BGR)

    def grab(self) -> np.ndarray | None:
        full = self.grab_full()
        if full is None:
            return None
        crop = self._ocr_crop(full)
        if crop is not None and crop.size > 0:
            return crop
        if self.mode == "window" and bool(self.cfg.get("autoFindBadge", False)):
            crop, _, _ = extract_badge_frame(full, self.cfg, lambda f: ocr_number(f, self.cfg))
            if crop is not None and crop.size > 0:
                return crop
        if self.mode == "monitor":
            mon = self.monitors[self.monitor_index]
            region = {
                "left": int(self.roi.get("left", mon["left"] + 100)),
                "top": int(self.roi.get("top", mon["top"] + 100)),
                "width": int(self.roi.get("width", 120)),
                "height": int(self.roi.get("height", 60)),
            }
            shot = self.sct.grab(region)
            return cv2.cvtColor(np.array(shot), cv2.COLOR_BGRA2BGR)
        return None

    def grab_for_ocr(self) -> tuple[np.ndarray | None, int | None, float]:
        full = self.grab_full()
        if full is None:
            return None, None, 0.0

        # Calibrated ROI = exact detector placement on OBS window (slot number only).
        if has_calibrated_roi(self.cfg):
            crop = crop_relative_roi(full, self.cfg.get("roi") or {})
            if crop is None or crop.size == 0:
                return None, None, 0.0
            num, score = ocr_number(crop, self.cfg)
            if num is not None and not valid_team_number(num, self.cfg):
                return crop, None, 0.0
            return crop, num, score

        # Optional fallback: scan OBS preview (disabled by default — use Calibrate ROI instead).
        if self.mode == "window" and bool(self.cfg.get("autoFindBadge", False)):
            crop, num, score = extract_badge_frame(
                full, self.cfg, lambda f: ocr_number(f, self.cfg)
            )
            if crop is not None and crop.size > 0:
                if num is None:
                    num, score = ocr_number(crop, self.cfg)
                if num is not None and not valid_team_number(num, self.cfg):
                    return crop, None, 0.0
                return crop, num, score

        crop = self._ocr_crop(full)
        if crop is not None and crop.size > 0:
            num, score = ocr_number(crop, self.cfg)
            if num is not None and not valid_team_number(num, self.cfg):
                return crop, None, 0.0
            return crop, num, score

        return None, None, 0.0

    def close(self) -> None:
        if self.cap is not None:
            self.cap.release()
        self.sct.close()


def post_ocr_http(server_url: str, payload: dict) -> None:
    try:
        requests.post(f"{server_url.rstrip('/')}/production/ocr", json=payload, timeout=2)
    except Exception as exc:
        log(f"HTTP fallback error: {exc}")


def ensure_tesseract() -> None:
    tess_path = str(load_config().get("tesseractPath") or "").strip()
    if tess_path:
        pytesseract.pytesseract.tesseract_cmd = tess_path
    elif os.name == "nt":
        default_tess = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
        if os.path.exists(default_tess):
            pytesseract.pytesseract.tesseract_cmd = default_tess


def main() -> int:
    try:
        cfg = load_config()
    except FileNotFoundError as exc:
        log(str(exc))
        return 1
    server_url = str(cfg.get("serverUrl", "http://127.0.0.1:3001")).rstrip("/")
    poll_ms = max(50, int(cfg.get("pollIntervalMs", 120)))
    min_conf = float(cfg.get("minConfidence", 0.35))
    ensure_tesseract()

    log("OCR started")
    try:
        capture = CaptureSource(cfg)
    except Exception as exc:
        log(f"Capture error: {exc}")
        return 1
    log(f"Source: {capture.label()}")
    log(f"Team slots: 1–{max_team_number(cfg)}")

    sio = socketio.Client(reconnection=True, reconnection_attempts=0, reconnection_delay=1)
    connected = {"ok": False}

    @sio.event
    def connect():
        connected["ok"] = True
        log("Server connected")
        log("Socket connected")

    @sio.event
    def disconnect():
        connected["ok"] = False
        log("Socket disconnected")

    try:
        sio.connect(server_url, transports=["websocket", "polling"], wait_timeout=5)
    except Exception as exc:
        log(f"Socket connect failed (HTTP fallback active): {exc}")

    last_sent = None
    frame_times: list[float] = []
    heartbeat_at = 0.0
    config_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.exists() else 0.0
    miss_count = 0

    try:
        while True:
            loop_start = time.perf_counter()

            try:
                mtime = CONFIG_PATH.stat().st_mtime
                if mtime != config_mtime:
                    cfg = load_config()
                    poll_ms = max(50, int(cfg.get("pollIntervalMs", 120)))
                    min_conf = float(cfg.get("minConfidence", 0.35))
                    prev_mode = capture.mode
                    new_mode = str(cfg.get("captureMode", "monitor")).lower()
                    if prev_mode != new_mode:
                        capture.close()
                        capture = CaptureSource(cfg)
                        log(f"Capture mode changed — {capture.label()}")
                    else:
                        capture.update_config(cfg)
                        log(f"Config reloaded — {capture.label()}")
                    config_mtime = mtime
            except Exception as exc:
                log(f"Config reload error: {exc}")

            frame, number, score = capture.grab_for_ocr()
            if frame is None:
                time.sleep(poll_ms / 1000.0)
                continue

            if number is None:
                number, score = ocr_number(frame, cfg)

            if number is None:
                miss_count += 1
                if miss_count == 50:
                    DEBUG_DIR.mkdir(exist_ok=True)
                    if frame is not None and frame.size > 0:
                        cv2.imwrite(str(DEBUG_DIR / "roi_raw.png"), frame)
                    if not has_calibrated_roi(cfg):
                        log("No ROI calibrated — click Calibrate ROI and drag box on white slot number only")
                    else:
                        log("No detections in ROI — check white slot number is visible in calibrated box")
                    miss_count = 0
            else:
                miss_count = 0

            now = time.time()
            if now - heartbeat_at > 3.0 and connected["ok"] and sio.connected:
                try:
                    sio.emit("productionOcrHeartbeat")
                except Exception:
                    pass
                heartbeat_at = now

            if number is not None and valid_team_number(number, cfg) and score >= min_conf:
                elapsed_ms = (time.perf_counter() - loop_start) * 1000.0
                frame_times.append(loop_start)
                frame_times = [t for t in frame_times if loop_start - t <= 1.0]
                fps = len(frame_times)

                payload = {
                    "number": number,
                    "confidence": round(score, 3),
                    "fps": fps,
                    "processMs": round(elapsed_ms, 1),
                    "source": capture.label(),
                }

                if last_sent != number:
                    log(f"Detected: {number}")
                    last_sent = number

                if connected["ok"] and sio.connected:
                    try:
                        sio.emit("productionOcr", payload)
                    except Exception as exc:
                        log(f"Socket emit error: {exc}")
                        post_ocr_http(server_url, payload)
                else:
                    post_ocr_http(server_url, payload)

            time.sleep(max(0.0, poll_ms / 1000.0 - (time.perf_counter() - loop_start)))
    except KeyboardInterrupt:
        log("OCR stopped")
    finally:
        capture.close()
        if sio.connected:
            sio.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
