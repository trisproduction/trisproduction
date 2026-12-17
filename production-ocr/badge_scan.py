"""Auto-find the BGMI team-number badge (white digit on dark box) in OBS preview."""

from __future__ import annotations

import cv2
import numpy as np

MIN_TEAM = 1
MAX_TEAM = 25


def max_team_number(cfg: dict | None = None) -> int:
    if cfg is None:
        return MAX_TEAM
    return max(MIN_TEAM, min(MAX_TEAM, int(cfg.get("maxTeamNumber", MAX_TEAM))))


def valid_team_number(num: int | None, cfg: dict | None = None) -> bool:
    if num is None:
        return False
    cap = max_team_number(cfg)
    return MIN_TEAM <= num <= cap


def has_calibrated_roi(cfg: dict | None) -> bool:
    """True when admin Calibrate ROI saved a tight slot-number box."""
    if cfg is None:
        return False
    roi = cfg.get("roi") or {}
    return int(roi.get("width") or 0) >= 20 and int(roi.get("height") or 0) >= 15


def _has_calibrated_roi(cfg: dict) -> bool:
    return has_calibrated_roi(cfg)


def _gold_mask(bgr: np.ndarray) -> np.ndarray:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    mask1 = cv2.inRange(hsv, np.array([12, 90, 120]), np.array([38, 255, 255]))
    mask2 = cv2.inRange(hsv, np.array([18, 70, 90]), np.array([45, 255, 255]))
    mask = cv2.bitwise_or(mask1, mask2)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
    return mask


def _white_digit_mask(bgr: np.ndarray) -> np.ndarray:
    """White team number on dark player-card box (e.g. 14)."""
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    _, bright = cv2.threshold(gray, 185, 255, cv2.THRESH_BINARY)
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    bright = cv2.morphologyEx(bright, cv2.MORPH_OPEN, kernel, iterations=1)
    bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, kernel, iterations=2)
    return bright


def _obs_preview_canvas(frame: np.ndarray, cfg: dict | None = None) -> tuple[np.ndarray, int, int]:
    """Crop OBS center preview canvas (excludes sources/audio docks)."""
    cfg = cfg or {}
    obs = cfg.get("obsPreview") or {}
    h, w = frame.shape[:2]
    x1 = int(w * float(obs.get("leftPct", 0.20)))
    y1 = int(h * float(obs.get("topPct", 0.05)))
    cw = int(w * float(obs.get("widthPct", 0.58)))
    ch = int(h * float(obs.get("heightPct", 0.82)))
    x2 = min(w, x1 + max(1, cw))
    y2 = min(h, y1 + max(1, ch))
    return frame[y1:y2, x1:x2], x1, y1


def _preview_hud_band(frame: np.ndarray, cfg: dict | None = None) -> tuple[np.ndarray, int, int]:
    """Bottom-center of OBS game preview — player card with white team number."""
    canvas, cx, cy = _obs_preview_canvas(frame, cfg)
    ch, cw = canvas.shape[:2]
    x1 = int(cw * 0.12)
    x2 = int(cw * 0.72)
    y1 = int(ch * 0.72)
    y2 = ch
    return canvas[y1:y2, x1:x2], cx + x1, cy + y1


def _overlay_exclude_rect(frame: np.ndarray, cfg: dict | None = None) -> tuple[int, int, int, int]:
    """Bottom-left branding/overlay area — ignore OCR candidates here."""
    cfg = cfg or {}
    obs = cfg.get("overlayExclude") or {}
    canvas, cx, cy = _obs_preview_canvas(frame, cfg)
    ch, cw = canvas.shape[:2]
    width = int(cw * float(obs.get("widthPct", 0.34)))
    height = int(ch * float(obs.get("heightPct", 0.30)))
    left = cx + int(cw * float(obs.get("leftPct", 0.0)))
    top = cy + ch - height
    return left, top, width, height


def _center_in_rect(px: int, py: int, rx: int, ry: int, rw: int, rh: int) -> bool:
    return rx <= px <= rx + rw and ry <= py <= ry + rh


def _score_candidate(lx1: int, ly1: int, cw: int, ch: int, band_w: int, band_h: int, area: float) -> float:
    """Prefer compact bottom-left digit boxes (team number, not Team14 bar)."""
    aspect = cw / max(ch, 1)
    if aspect < 0.65 or aspect > 1.45:
        return 0.0
    if cw < 24 or ch < 24 or cw > band_w * 0.22 or ch > band_h * 0.45:
        return 0.0
    left_bias = 1.0 - (lx1 / max(band_w, 1)) * 0.55
    bottom_bias = 1.0 + (ly1 / max(band_h, 1)) * 0.35
    compact = 1.0 if 900 <= area <= band_w * band_h * 0.04 else 0.65
    return area * left_bias * bottom_bias * compact


def _candidate_crops_from_mask(
    band: np.ndarray,
    mask: np.ndarray,
    ox: int,
    oy: int,
    band_w: int,
    band_h: int,
    frame_h: int,
    frame_w: int,
    exclude_rect: tuple[int, int, int, int] | None = None,
) -> list[tuple[np.ndarray, tuple[int, int, int, int], float]]:
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    candidates: list[tuple[np.ndarray, tuple[int, int, int, int], float]] = []

    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
        area = cw * ch
        if area < 300 or area > frame_h * frame_w * 0.06:
            continue
        score = _score_candidate(x, y, cw, ch, band_w, band_h, area)
        if score <= 0:
            continue
        pad = max(3, int(min(cw, ch) * 0.12))
        lx1 = max(0, x - pad)
        ly1 = max(0, y - pad)
        lx2 = min(band_w, x + cw + pad)
        ly2 = min(band_h, y + ch + pad)
        crop = band[ly1:ly2, lx1:lx2]
        if crop.size == 0:
            continue
        abs_box = (ox + lx1, oy + ly1, lx2 - lx1, ly2 - ly1)
        if exclude_rect is not None:
            bx, by, bw, bh = abs_box
            center_x = bx + bw // 2
            center_y = by + bh // 2
            ex, ey, ew, eh = exclude_rect
            if _center_in_rect(center_x, center_y, ex, ey, ew, eh):
                continue
        candidates.append((crop, abs_box, score))

    candidates.sort(key=lambda item: -item[2])
    return candidates


def _candidate_crops(frame: np.ndarray, cfg: dict | None = None) -> list[tuple[np.ndarray, tuple[int, int, int, int]]]:
    """Return candidate team-number crops from OBS preview, best first."""
    band, ox, oy = _preview_hud_band(frame, cfg)
    band_h, band_w = band.shape[:2]
    frame_h, frame_w = frame.shape[:2]

    all_candidates: list[tuple[np.ndarray, tuple[int, int, int, int], float]] = []
    exclude_rect = _overlay_exclude_rect(frame, cfg)

    # White digit on player card first — gold/yellow UI is fallback only.
    for mask in (_white_digit_mask(band), _gold_mask(band)):
        all_candidates.extend(
            _candidate_crops_from_mask(
                band, mask, ox, oy, band_w, band_h, frame_h, frame_w, exclude_rect
            )
        )

    all_candidates.sort(key=lambda item: -item[2])
    seen: set[tuple[int, int, int, int]] = set()
    out: list[tuple[np.ndarray, tuple[int, int, int, int]]] = []
    for crop, box, _score in all_candidates:
        if box in seen:
            continue
        seen.add(box)
        out.append((crop, box))
    return out


def find_gold_team_badge(
    frame: np.ndarray,
    ocr_fn,
    cfg: dict | None = None,
) -> tuple[np.ndarray | None, int | None, float, tuple[int, int, int, int] | None]:
    """
    Scan frame for team-number badge crops. Returns (crop, number, confidence, box).
    ocr_fn(crop) -> (number|None, confidence)
    """
    best_crop = None
    best_num = None
    best_score = 0.0
    best_box = None

    for crop, box in _candidate_crops(frame, cfg):
        num, score = ocr_fn(crop)
        if num is not None and valid_team_number(num, cfg) and score > best_score:
            best_crop = crop
            best_num = num
            best_score = score
            best_box = box

    return best_crop, best_num, best_score, best_box


def extract_badge_frame(
    full_frame: np.ndarray,
    cfg: dict,
    ocr_fn,
) -> tuple[np.ndarray | None, int | None, float]:
    """
    Read the white slot number only (1–25).
    Calibrated ROI is exclusive — when set, auto-find is skipped entirely.
    Returns (ocr_crop, detected_number, confidence).
    """
    from window_capture import crop_relative_roi

    if _has_calibrated_roi(cfg):
        manual = crop_relative_roi(full_frame, cfg.get("roi") or {})
        if manual is None or manual.size == 0:
            return None, None, 0.0
        num, score = ocr_fn(manual)
        if num is not None and not valid_team_number(num, cfg):
            return manual, None, 0.0
        return manual, num, score

    if not bool(cfg.get("autoFindBadge", True)):
        return None, None, 0.0

    crop, num, score, _box = find_gold_team_badge(full_frame, ocr_fn, cfg)
    if num is not None and crop is not None:
        return crop, num, score

    return None, None, 0.0
