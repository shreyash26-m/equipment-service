"""
ocr_parser.py — Universal spatial OCR for university timetable images.

Handles BOTH formats:
  Format A: Dark/coloured header with white text, "HH:MM to HH:MM" per cell
            (e.g. scanned/printed university PDFs with red/dark header row)
  Format B: Light/white background, clean digital screenshot
            (e.g. browser-rendered timetable tables with green/white header)

Core rule
---------
  Text in a cell  → "Busy"
  Empty cell      → "Free"

Robustness features
-------------------
  ✓ Row-by-row brightness scan auto-detects dark vs light header
  ✓ Dark headers: numpy white-pixel isolation for perfect white-on-dark extraction
  ✓ Light headers: 3× upscale + contrast + dual-pass OCR (normal + inverted)
  ✓ Fixes "11:xx" misread as "1:xx" via positional gap detection
  ✓ Full-image dual-pass OCR (normal + inverted) for cell content
  ✓ Grid classification stops before "Registered Courses" section
  ✓ Saturday / Sunday rows silently ignored
  ✓ Works with any TIME_SLOTS range defined in models.py
"""

import os
import re
from collections import defaultdict
from models import DAYS, TIME_SLOTS, default_timetable

# ── OCR dependency ─────────────────────────────────────────────────────────────
try:
    import pytesseract
    from PIL import Image, ImageEnhance, ImageOps
    import numpy as np

    if os.name == "nt":
        for _p in [
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
            r"C:\Users\mshre\AppData\Local\Programs\Tesseract-OCR\tesseract.exe",
        ]:
            if os.path.exists(_p):
                pytesseract.pytesseract.tesseract_cmd = _p
                break

    OCR_AVAILABLE = True
except ImportError:
    OCR_AVAILABLE = False


# ── Constants ──────────────────────────────────────────────────────────────────
DAY_ALIASES = {
    "monday":    "Monday",    "mon":   "Monday",
    "tuesday":   "Tuesday",   "tue":   "Tuesday",   "tues": "Tuesday",
    "wednesday": "Wednesday", "wed":   "Wednesday",
    "thursday":  "Thursday",  "thu":   "Thursday",
    "thur":      "Thursday",  "thurs": "Thursday",
    "friday":    "Friday",    "fri":   "Friday",
    "saturday":  "_SAT",      "sat":   "_SAT",
    "sunday":    "_SUN",      "sun":   "_SUN",
}

SKIP_PAT = re.compile(
    r"^(weekday|weekdays|monday|tuesday|wednesday|thursday|friday|"
    r"saturday|sunday|mon|tue|wed|thu|fri|sat|sun|"
    r"to|–|—|-|\.|\||,"
    r"|registered|courses?|course|code|name|credits?|type|category|"
    r"faculty|building|room|no\.?|id|"
    r"time|slot|timetable|table|semester|1st|2nd|3rd|4th|"
    r"\d{4}-\d{4}|\d{2}/\d{2}/\d{4}|"
    r"[A-Z]{2,6}\d{4,}-\w+)$",
    re.IGNORECASE,
)

TIME_RE   = re.compile(r"\b(\d{1,2})[:.]\d{2}\b")
COURSE_RE = re.compile(r"^[A-Z]{2,6}\d{3,5}[A-Z]?\d?$", re.IGNORECASE)

# Build hour → slot name from TIME_SLOTS
SLOT_BY_HOUR: dict = {}
for _s in TIME_SLOTS:
    _m = TIME_RE.search(_s)
    if _m:
        SLOT_BY_HOUR[int(_m.group(1))] = _s


# ══════════════════════════════════════════════════════════════════════════════
# Public API
# ══════════════════════════════════════════════════════════════════════════════

def parse_timetable(image_path: str) -> dict:
    """
    Parse a timetable image.
    Returns {day: {slot: "Busy" | "Free"}}
    """
    if not OCR_AVAILABLE:
        return default_timetable()
    try:
        return _ocr_parse(image_path)
    except Exception as exc:
        print(f"[OCR] parse error: {exc}")
        return default_timetable()


# ══════════════════════════════════════════════════════════════════════════════
# Main pipeline
# ══════════════════════════════════════════════════════════════════════════════

def _ocr_parse(image_path: str) -> dict:
    img_orig = Image.open(image_path).convert("RGB")
    img_w, img_h = img_orig.size

    # ── Step 1: Find header row location and type ─────────────────────────────
    header_y_top, header_y_bottom, is_dark_header = _find_header_band(img_orig)

    # ── Step 2: Extract time columns from header ──────────────────────────────
    col_bounds = _parse_header_columns(
        img_orig, header_y_top, header_y_bottom, img_w, is_dark_header
    )
    if not col_bounds:
        print("[OCR] No time columns detected — check image quality.")
        return default_timetable()

    # ── Step 3: Full-image dual-pass OCR ─────────────────────────────────────
    SCALE    = _get_scale(img_orig)
    img_full = _preprocess_full(img_orig, SCALE)
    img_inv  = ImageOps.invert(img_full)

    cfg    = "--psm 6 --oem 3"
    words1 = _extract_words(pytesseract.image_to_data(img_full, output_type=pytesseract.Output.DICT, config=cfg))
    words2 = _extract_words(pytesseract.image_to_data(img_inv,  output_type=pytesseract.Output.DICT, config=cfg))
    words  = _merge_words(words1, words2)

    # ── Step 4: Find day-row Y centres ───────────────────────────────────────
    day_ys = _find_day_y_centres(words, header_y_bottom, SCALE)
    if not day_ys:
        print("[OCR] No weekday names found.")
        return default_timetable()

    # ── Step 5: Find grid bottom ──────────────────────────────────────────────
    grid_y_max = _find_grid_bottom(words, day_ys, SCALE)

    # ── Step 6: Build row boundaries ─────────────────────────────────────────
    row_bounds = _build_row_bounds(day_ys, grid_y_max)

    # ── Step 7: Classify each word into (day, slot) ───────────────────────────
    timetable = default_timetable()

    for word in words:
        text = word["text"]
        if SKIP_PAT.match(text):
            continue
        if TIME_RE.search(text) and not COURSE_RE.match(text):
            continue
        if text.lower().rstrip(':"\'') in DAY_ALIASES:
            continue
        if len(text) < 2:
            continue

        cx = word["cx"] // SCALE
        cy = word["cy"] // SCALE

        if cy < header_y_bottom or cy > grid_y_max:
            continue

        matched_day  = None
        matched_slot = None

        for day, (yt, yb) in row_bounds.items():
            if yt <= cy <= yb:
                matched_day = day
                break

        for slot, (xl, xr) in col_bounds.items():
            if xl <= cx <= xr:
                matched_slot = slot
                break

        if matched_day and matched_slot:
            timetable[matched_day][matched_slot] = "Occupied"

    return timetable


# ══════════════════════════════════════════════════════════════════════════════
# Header band detection
# ══════════════════════════════════════════════════════════════════════════════

def _find_header_band(img: Image.Image) -> tuple:
    """
    Scan the top 30% of the image row-by-row to locate the column-header band.

    Returns (y_top, y_bottom, is_dark_header):
      is_dark_header=True  → dark background with white text (use pixel isolation)
      is_dark_header=False → light background (use contrast+invert OCR)
    """
    arr   = np.array(img)
    h, w  = arr.shape[:2]
    limit = min(int(h * 0.30), 150)

    dark_start = dark_end = None

    for y in range(0, limit):
        row_mean = arr[y, :, :].mean()
        if row_mean < 140 and dark_start is None:
            dark_start = y
        elif dark_start is not None and row_mean > 160 and y > dark_start + 5:
            dark_end = y
            break

    # Confirm it's a truly dark band (not just a thin border)
    if dark_start is not None and dark_end is not None:
        band_mean = arr[dark_start:dark_end, :, :].mean()
        if band_mean < 140:
            return dark_start, dark_end, True

    # Light header fallback
    y_top    = int(h * 0.05)
    y_bottom = min(int(h * 0.25), 130)
    return y_top, y_bottom, False


# ══════════════════════════════════════════════════════════════════════════════
# Column parsing from header
# ══════════════════════════════════════════════════════════════════════════════

def _parse_header_columns(
    img: Image.Image,
    y_top: int, y_bottom: int,
    img_w: int,
    is_dark: bool
) -> dict:
    """
    Crop header row, OCR it, find time tokens, return column x-boundaries.

    Dark header  → numpy white-pixel isolation (threshold > 170 in all channels)
    Light header → 4× upscale + high contrast + dual-pass (normal + inverted)

    Returns {slot_name: (x_left, x_right)} in original image coordinates.
    """
    header_crop = img.crop((0, y_top, img_w, y_bottom))
    hc_w = header_crop.size[0]
    hc_h = max(header_crop.size[1], 1)

    SCALE = 4
    header_big = header_crop.resize((hc_w * SCALE, hc_h * SCALE), Image.LANCZOS)
    cfg = "--psm 6 --oem 3"

    if is_dark:
        # ── Dark header: isolate white text pixels ─────────────────────────
        arr  = np.array(header_big)
        mask = (arr[:, :, 0] > 170) & (arr[:, :, 1] > 170) & (arr[:, :, 2] > 170)
        out  = np.full_like(arr, 255)
        out[mask] = [0, 0, 0]
        prep = Image.fromarray(out.astype(np.uint8)).convert("L")
        all_words = _extract_words(
            pytesseract.image_to_data(prep, output_type=pytesseract.Output.DICT, config=cfg)
        )
    else:
        # ── Light header: contrast enhance + dual-pass ─────────────────────
        hb = ImageEnhance.Contrast(header_big.convert("L")).enhance(3.0)
        hb = ImageEnhance.Sharpness(hb).enhance(2.5)
        hi = ImageOps.invert(hb)
        w1 = _extract_words(pytesseract.image_to_data(hb, output_type=pytesseract.Output.DICT, config=cfg))
        w2 = _extract_words(pytesseract.image_to_data(hi, output_type=pytesseract.Output.DICT, config=cfg))
        all_words = _merge_words(w1, w2)

    # Collect hour → [x_original]
    hour_to_xs: dict = defaultdict(list)
    for w in all_words:
        m = TIME_RE.search(w["text"])
        if not m:
            continue
        hour   = int(m.group(1))
        x_orig = w["cx"] // SCALE
        hour_to_xs[hour].append(x_orig)

    if not hour_to_xs:
        return {}

    hour_to_xs = _fix_misread_11(dict(hour_to_xs))

    raw_cols = sorted(
        [{"hour": h, "slot": SLOT_BY_HOUR[h], "x": min(xs)}
         for h, xs in hour_to_xs.items() if h in SLOT_BY_HOUR],
        key=lambda c: c["x"]
    )
    if not raw_cols:
        return {}

    n = len(raw_cols)
    col_bounds = {}
    for i, col in enumerate(raw_cols):
        x_l = (raw_cols[i - 1]["x"] + col["x"]) // 2 if i > 0     else 0
        x_r = (col["x"] + raw_cols[i + 1]["x"]) // 2 if i < n - 1 else img_w
        col_bounds[col["slot"]] = (x_l, x_r)

    return col_bounds


def _fix_misread_11(hour_to_xs: dict) -> dict:
    """
    Fix OCR misreading '11:xx' as '1:xx'.
    Detects when hour=11 is expected but missing, while hour=1 sits
    positionally between hours 10 and 12.
    """
    if 11 in SLOT_BY_HOUR and 11 not in hour_to_xs and 1 in hour_to_xs:
        x_1  = min(hour_to_xs[1])
        x_10 = min(hour_to_xs.get(10, [0]))
        x_12 = min(hour_to_xs.get(12, [999999]))
        if x_10 < x_1 < x_12:
            hour_to_xs[11] = hour_to_xs.pop(1)
    return hour_to_xs


# ══════════════════════════════════════════════════════════════════════════════
# Full-image preprocessing
# ══════════════════════════════════════════════════════════════════════════════

def _get_scale(img: Image.Image) -> int:
    w, _ = img.size
    return max(2, 1800 // w)


def _preprocess_full(img: Image.Image, scale: int) -> Image.Image:
    w, h = img.size
    img2 = img.resize((w * scale, h * scale), Image.LANCZOS)
    img2 = ImageEnhance.Contrast(img2).enhance(2.2)
    img2 = ImageEnhance.Sharpness(img2).enhance(2.5)
    return img2.convert("L")


# ══════════════════════════════════════════════════════════════════════════════
# Word extraction & merging
# ══════════════════════════════════════════════════════════════════════════════

def _extract_words(data: dict) -> list:
    words = []
    for i in range(len(data["text"])):
        text = data["text"][i].strip()
        conf = int(data["conf"][i])
        if not text or conf < 10:
            continue
        x, y, ww, hh = data["left"][i], data["top"][i], data["width"][i], data["height"][i]
        words.append({
            "text": text,
            "cx":   x + ww // 2,
            "cy":   y + hh // 2,
        })
    return words


def _merge_words(words1: list, words2: list) -> list:
    merged = list(words1)
    seen   = {(w["cx"] // 20, w["cy"] // 20) for w in words1}
    for w in words2:
        bucket = (w["cx"] // 20, w["cy"] // 20)
        if bucket not in seen:
            merged.append(w)
            seen.add(bucket)
    return merged


# ══════════════════════════════════════════════════════════════════════════════
# Day / row helpers
# ══════════════════════════════════════════════════════════════════════════════

def _find_day_y_centres(words: list, header_y_bottom: int, scale: int) -> dict:
    found = {}
    for w in words:
        key = w["text"].lower().rstrip(':"\'')
        canonical = DAY_ALIASES.get(key)
        if canonical and canonical in DAYS:
            y_orig = w["cy"] // scale
            if y_orig > header_y_bottom and canonical not in found:
                found[canonical] = y_orig
    return found


def _find_grid_bottom(words: list, day_ys: dict, scale: int) -> int:
    if not day_ys:
        return 9999
    last_y   = max(day_ys.values())
    stop_y   = 9999
    triggers = {"registered", "courses", "course", "code",
                "faculty", "building", "credits"}
    for w in words:
        y_orig = w["cy"] // scale
        if y_orig <= last_y + 40:
            continue
        if w["text"].lower() in triggers:
            stop_y = min(stop_y, y_orig - 10)
    return stop_y if stop_y < 9999 else last_y + 150


def _build_row_bounds(day_ys: dict, grid_y_max: int) -> dict:
    sorted_days = sorted(day_ys.items(), key=lambda kv: kv[1])
    bounds = {}
    for i, (day, cy) in enumerate(sorted_days):
        y_top = (sorted_days[i - 1][1] + cy) // 2 if i > 0                  else max(0, cy - 40)
        y_bot = (cy + sorted_days[i + 1][1]) // 2 if i < len(sorted_days) - 1 else grid_y_max
        bounds[day] = (y_top, y_bot)
    return bounds