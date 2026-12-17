"""Accurate white-digit OCR for BGMI slot numbers (1–25)."""

from __future__ import annotations

import cv2
import numpy as np
import pytesseract

from badge_scan import max_team_number, valid_team_number


def _scale_factor(crop: np.ndarray) -> float:
    h, w = crop.shape[:2]
    short = max(1, min(h, w))
    return max(5.0, 140.0 / short)


def _white_masks(bgr: np.ndarray) -> list[np.ndarray]:
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    scale = _scale_factor(bgr)
    gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

    masks: list[np.ndarray] = []
    for thresh in (155, 170, 185, 200):
        _, white = cv2.threshold(gray, thresh, 255, cv2.THRESH_BINARY)
        masks.append(white)
        _, inv = cv2.threshold(gray, thresh, 255, cv2.THRESH_BINARY_INV)
        masks.append(inv)

    adaptive = cv2.adaptiveThreshold(
        gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 5
    )
    masks.append(adaptive)

    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    cleaned: list[np.ndarray] = []
    for mask in masks:
        m = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel, iterations=1)
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, kernel, iterations=2)
        cleaned.append(m)
    return cleaned


def _trim_ink(image: np.ndarray) -> np.ndarray:
    if image.ndim == 3:
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    else:
        gray = image
    ys, xs = np.where(gray > 0)
    if len(xs) == 0 or len(ys) == 0:
        return image
    pad = max(4, int(min(image.shape[:2]) * 0.08))
    x1 = max(0, int(xs.min()) - pad)
    x2 = min(gray.shape[1], int(xs.max()) + pad + 1)
    y1 = max(0, int(ys.min()) - pad)
    y2 = min(gray.shape[0], int(ys.max()) + pad + 1)
    return image[y1:y2, x1:x2]


def _component_split(binary: np.ndarray) -> list[np.ndarray] | None:
    h, w = binary.shape[:2]
    if w < h * 0.85:
        return None
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes: list[tuple[int, int, int, int, float]] = []
    min_area = max(40, h * w * 0.04)
    for cnt in contours:
        x, y, bw, bh = cv2.boundingRect(cnt)
        area = bw * bh
        if area < min_area or bh < h * 0.35:
            continue
        boxes.append((x, y, bw, bh, area))
    if len(boxes) < 2:
        return None
    boxes.sort(key=lambda item: item[0])
    left = boxes[0]
    right = boxes[-1]
    if right[0] <= left[0]:
        return None
    pad = max(2, int(h * 0.06))
    crops: list[np.ndarray] = []
    for x, y, bw, bh, _ in (left, right):
        x1 = max(0, x - pad)
        y1 = max(0, y - pad)
        x2 = min(w, x + bw + pad)
        y2 = min(h, y + bh + pad)
        crops.append(binary[y1:y2, x1:x2])
    return crops if len(crops) == 2 else None


def _vertical_split(binary: np.ndarray) -> list[np.ndarray] | None:
    by_components = _component_split(binary)
    if by_components is not None:
        return by_components

    h, w = binary.shape[:2]
    if w < h * 1.05:
        return None
    proj = np.sum(binary > 0, axis=0)
    if proj.max() <= 0:
        return None
    mid_lo = int(w * 0.28)
    mid_hi = int(w * 0.72)
    if mid_hi <= mid_lo:
        return None
    gap_idx = int(mid_lo + np.argmin(proj[mid_lo:mid_hi]))
    if proj[gap_idx] > proj.max() * 0.35:
        return None
    left = binary[:, : gap_idx + 1]
    right = binary[:, gap_idx + 1 :]
    if left.size == 0 or right.size == 0:
        return None
    return [_trim_ink(left), _trim_ink(right)]


def _tess_digits(image: np.ndarray, psm: int) -> tuple[str, float]:
    config = f"--psm {psm} -c tessedit_char_whitelist=0123456789"
    data = pytesseract.image_to_data(image, config=config, output_type=pytesseract.Output.DICT)
    chars: list[str] = []
    confs: list[float] = []
    for text, conf in zip(data.get("text", []), data.get("conf", [])):
        t = str(text or "").strip()
        if not t.isdigit():
            continue
        try:
            c = float(conf)
        except ValueError:
            continue
        if c < 0:
            continue
        chars.append(t)
        confs.append(c / 100.0)
    if chars:
        return "".join(chars)[:2], max(confs)
    raw = pytesseract.image_to_string(image, config=config).strip()
    digits = "".join(ch for ch in raw if ch.isdigit())[:2]
    if not digits:
        return "", 0.0
    return digits, 0.42


def _parse_number(text: str, cfg: dict | None) -> int | None:
    if not text:
        return None
    try:
        num = int(text[:2])
    except ValueError:
        return None
    return num if valid_team_number(num, cfg) else None


def _score_candidate(num: int | None, conf: float, method: str, crop: np.ndarray) -> float:
    if num is None:
        return 0.0
    h, w = crop.shape[:2]
    aspect = w / max(h, 1)
    score = conf
    if num >= 10 and aspect >= 0.95:
        score += 0.18
    if num < 10 and aspect >= 1.15:
        score -= 0.22
    if num == 7 and aspect >= 1.1:
        score -= 0.15
    if method == "split":
        score += 0.12
    if method == "line" and num >= 10:
        score += 0.08
    return score


def ocr_slot_number(crop: np.ndarray, cfg: dict | None = None) -> tuple[int | None, float]:
    """
    Read BGMI white slot digits (1–25) from a tight ROI crop.
    Uses line OCR plus per-digit splitting for two-digit slots like 14.
    """
    if crop is None or crop.size == 0:
        return None, 0.0

    best_num: int | None = None
    best_score = 0.0

    for mask in _white_masks(crop):
        trimmed = _trim_ink(mask)
        if trimmed.size == 0:
            continue

        for psm in (7, 8, 13):
            text, conf = _tess_digits(trimmed, psm)
            num = _parse_number(text, cfg)
            score = _score_candidate(num, conf, "line", crop)
            if score > best_score:
                best_num, best_score = num, score

        parts = _vertical_split(trimmed)
        if parts and len(parts) == 2:
            digits: list[str] = []
            confs: list[float] = []
            for part in parts:
                part = _trim_ink(part)
                if part.size == 0:
                    continue
                for psm in (10, 8, 7):
                    text, conf = _tess_digits(part, psm)
                    if text:
                        digits.append(text[0])
                        confs.append(conf)
                        break
            if len(digits) == 2:
                joined = "".join(digits)
                num = _parse_number(joined, cfg)
                conf = sum(confs) / len(confs)
                score = _score_candidate(num, conf, "split", crop)
                if score > best_score:
                    best_num, best_score = num, score

    return best_num, best_score
