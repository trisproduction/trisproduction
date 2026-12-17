#!/usr/bin/env python3
"""One-shot OCR test — auto-finds gold badge or uses ROI, saves debug images."""

from __future__ import annotations

from pathlib import Path

import cv2

from badge_scan import has_calibrated_roi, max_team_number, valid_team_number
from ocr_worker import CaptureSource, ensure_tesseract, load_config, ocr_number, preprocess_variants

ROOT = Path(__file__).resolve().parent
DEBUG_DIR = ROOT / "debug"


def main() -> int:
    cfg = load_config()
    DEBUG_DIR.mkdir(exist_ok=True)

    ensure_tesseract()

    roi = cfg.get("roi") or {}
    roi_ready = has_calibrated_roi(cfg)
    capture = CaptureSource(cfg)
    print(f"Capture: {capture.label()}")
    print(f"ROI calibrated: {roi_ready}")
    if roi_ready:
        print(f"ROI box: left={roi.get('left')} top={roi.get('top')} width={roi.get('width')} height={roi.get('height')}")
    else:
        print("Auto-find badge: OFF (calibrate ROI first — drag box on white slot number only)")
    print(f"Team slots: 1-{max_team_number(cfg)}")

    if cfg.get("captureMode", "window") == "window" and not roi_ready and not cfg.get("autoFindBadge", False):
        print("ERROR: No ROI calibrated. Click Calibrate ROI in admin, drag tight box on white slot number, press ENTER.")
        return 1

    frame, detected, score = capture.grab_for_ocr()
    capture.close()
    if frame is None:
        print("ERROR: Could not grab ROI crop. Open OBS, Calibrate ROI on the white slot number.")
        return 1

    raw_path = DEBUG_DIR / "roi_raw.png"
    cv2.imwrite(str(raw_path), frame)

    for i, processed in enumerate(preprocess_variants(frame)):
        cv2.imwrite(str(DEBUG_DIR / f"roi_processed_{i}.png"), processed)

    if detected is None:
        detected, score = ocr_number(frame, cfg)

    print(f"Saved: {raw_path}")
    print(f"Saved processed variants in: {DEBUG_DIR}")
    if detected is not None and valid_team_number(detected, cfg):
        print(f"Detected number: {detected} (confidence {score:.2f})")
        return 0
    print("No number detected (1-25) in ROI — re-calibrate: drag ONLY the white slot digit (e.g. 14), not Team14.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
