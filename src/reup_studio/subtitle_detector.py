"""Automatic multi-region AI OCR & subtitle band detector for Reup Studio.

Supports Gemini Vision OCR (full-frame top/mid/bottom persistent text boxes),
local EasyOCR (`ch_sim` + `en`) pixel bounding-box clustering, and OpenCV/Pillow
high-contrast band heuristics as offline fallbacks.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_EASYOCR_LOCK = threading.Lock()
_EASYOCR_READER = None


def _extract_sample_frames(
    video_path: str,
    frame_dir: Path,
    duration_sec: float = 0.0,
    max_samples: int = 6,
    ffmpeg_exe: str = "ffmpeg",
) -> List[Path]:
    """Extract evenly spaced sample frames across the video using FFmpeg."""
    frame_dir.mkdir(parents=True, exist_ok=True)
    for old in frame_dir.glob("sub_sample_*.jpg"):
        try:
            old.unlink()
        except OSError:
            pass

    dur = float(duration_sec or 0.0)
    if dur > 1.0:
        fps = max(0.05, min(2.0, max_samples / dur))
    else:
        fps = 1.0

    pattern = str(frame_dir / "sub_sample_%03d.jpg")
    cmd = [
        ffmpeg_exe or "ffmpeg",
        "-y",
        "-nostdin",
        "-i",
        str(video_path),
        "-vf",
        f"fps={fps:.4f}",
        "-frames:v",
        str(max_samples),
        "-q:v",
        "4",
        pattern,
    ]
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True)
    except Exception:
        return []
    return sorted(frame_dir.glob("sub_sample_*.jpg"))


def _annotate_single_frame(frame_path: Path, out_path: Path) -> Optional[Path]:
    """Annotate ONE single representative frame with X/Y% ruler ticks (never a 2x2 grid)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None

    try:
        with Image.open(frame_path) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size
            if w > 720:
                nh = max(64, int(round(h * (720.0 / w))))
                rgb = rgb.resize((720, nh))
                w, h = 720, nh
            draw = ImageDraw.Draw(rgb)
            for pct in (0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90):
                yy = int(h * pct)
                draw.line([(w - 44, yy), (w, yy)], fill=(255, 80, 80), width=2)
                draw.text((w - 42, max(0, yy - 12)), f"{int(pct * 100)}%", fill=(255, 220, 80))
            for xp in (0.20, 0.50, 0.80):
                xx = int(w * xp)
                draw.line([(xx, 0), (xx, 16)], fill=(80, 220, 255), width=2)
            rgb.save(out_path, quality=90)
        return out_path
    except Exception:
        return None


def _build_contact_sheet(frames: List[Path], out_path: Path) -> Optional[Path]:
    """Deprecated 2x2 grid name preserved as alias -> picks the clearest mid-video single frame."""
    if not frames:
        return None
    picked = frames[min(len(frames) - 1, len(frames) // 2)]
    return _annotate_single_frame(picked, out_path)


def _is_corner_watermark(box: Dict[str, Any]) -> bool:
    """Detect small static corner logos/watermarks (top/bottom edges, narrow width)."""
    try:
        x = float(box.get("x_percent") or 0.0)
        y = float(box.get("y_percent") or 0.0)
        w = float(box.get("width_percent") or 0.0)
        h = float(box.get("height_percent") or 0.0)
    except (TypeError, ValueError):
        return False
    reg = str(box.get("region") or "").lower()
    if "watermark" in reg or "logo" in reg:
        return True
    # Small corner logo (e.g., top-left/top-right channel badge like 特工一号, or small corner tag)
    if w < 0.32 and h < 0.18:
        in_left_corner = x <= 0.18
        in_right_corner = (x + w) >= 0.82
        in_top = y <= 0.25
        in_bottom_corner = (y + h) >= 0.85 and (in_left_corner or in_right_corner)
        if (in_top and (in_left_corner or in_right_corner or w < 0.22)) or in_bottom_corner:
            return True
    return False


def _is_vertical_or_decorative_box(box: Dict[str, Any]) -> bool:
    """Detect tall/vertical stacked text (e.g. floating vertical captions along objects) or non-subtitle graphics."""
    try:
        w = float(box.get("width_percent") or 0.0)
        h = float(box.get("height_percent") or 0.0)
    except (TypeError, ValueError):
        return False
    if h > max(0.05, w * 1.05):
        return True
    if w < 0.22 and h > 0.14:
        return True
    return False


def _normalize_region_box(raw_box: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Clamp & apply tight padding to a detected normalized OCR bounding box dict."""
    try:
        x = float(raw_box.get("x_percent") if raw_box.get("x_percent") is not None else 0.04)
        w = float(raw_box.get("width_percent") if raw_box.get("width_percent") is not None else 0.92)
        if "y_top_percent" in raw_box and "y_bottom_percent" in raw_box:
            yt = float(raw_box.get("y_top_percent") or 0.0)
            yb = float(raw_box.get("y_bottom_percent") or 0.0)
            y = yt
            h = yb - yt
        else:
            y = float(raw_box.get("y_percent") or 0.0)
            h = float(raw_box.get("height_percent") or 0.0)
    except (TypeError, ValueError):
        return None

    if h <= 0.015 or h > 0.55 or w <= 0.04 or y < 0.0 or y >= 0.98:
        return None

    # Tight padding so 1-line subtitle cover hugs the glyph box without bloating onto the video
    x_pad = max(0.0, x - 0.02)
    y_pad = max(0.0, y - 0.008)
    w_pad = min(1.0 - x_pad, w + 0.04)
    h_pad = min(1.0 - y_pad, max(0.052, min(0.32, h + 0.016)))
    yc = y_pad + h_pad / 2.0
    default_region = "top_title" if yc < 0.34 else ("mid_text" if yc < 0.56 else "bottom_sub")
    return {
        "x_percent": round(x_pad, 3),
        "y_percent": round(y_pad, 3),
        "width_percent": round(w_pad, 3),
        "height_percent": round(h_pad, 3),
        "region": str(raw_box.get("region") or default_region),
        "sample_text": str(raw_box.get("sample_text") or "")[:60],
        "confidence": round(min(1.0, max(0.1, float(raw_box.get("confidence") or 0.85))), 2),
    }


def _summarize_boxes_result(boxes: List[Dict[str, Any]], source: str) -> Dict[str, Any]:
    """Build unified detector response from >=1 validated `mask_boxes`."""
    # Sort so bottom_sub becomes the primary mask_y_percent/mask_height_percent for backward compatibility
    bottom_cands = [b for b in boxes if (b["y_percent"] + b["height_percent"] / 2.0) >= 0.50]
    primary = max(bottom_cands, key=lambda b: b["confidence"]) if bottom_cands else max(boxes, key=lambda b: b["width_percent"] * b["height_percent"])
    conf = round(max(b["confidence"] for b in boxes), 2)
    return {
        "detected": True,
        "source": source,
        "mask_boxes": boxes,
        "mask_y_percent": primary["y_percent"],
        "mask_height_percent": primary["height_percent"],
        "confidence": conf,
    }


def _detect_with_gemini_vision(sheet_path: Path) -> Optional[Dict[str, Any]]:
    """Ask Gemini Vision OCR to locate ALL persistent burned-in text/subtitle boxes across the whole frame."""
    try:
        from google import genai
        from google.genai import types
        import reup_pipeline
    except Exception:
        return None

    keys = reup_pipeline._get_gemini_keys()
    if not keys:
        return None

    img_bytes = sheet_path.read_bytes()
    prompt = (
        "Inspect this SINGLE video frame (red ruler ticks on right edge mark Y=10%..90% height; cyan ticks on top mark X=20%,50%,80%).\n"
        "Act as a precise OCR detector for ONLY horizontal burned-in spoken subtitles inside THIS SINGLE FRAME.\n"
        "IMPORTANT:\n"
        "- Coordinates (x_percent, y_percent, width_percent, height_percent) MUST be tight around the glyph bounding box (0.0 to 1.0), typically height_percent=0.04..0.10 in lower half Y=58%..94%.\n"
        "- Detect ONLY horizontal spoken subtitle lines (`bottom_sub`, wider than tall).\n"
        "- STRICTLY IGNORE vertical stacked decorative text (characters arranged top-to-bottom along an object), floating product labels, stickers, and corner logos.\n"
        "- Return TIGHT height around the subtitle line itself — NEVER expand upward into empty video background or the object.\n"
        "Return STRICT JSON only:\n"
        '{"has_text": true, "regions": ['
        '{"x_percent": 0.10, "y_percent": 0.78, "width_percent": 0.80, "height_percent": 0.08, "region": "bottom_sub", "sample_text": "...", "confidence": 0.92}'
        '], "has_subtitle": true, "y_top_percent": 0.78, "y_bottom_percent": 0.86, "confidence": 0.92}\n'
        "If there is NO horizontal spoken subtitle line in this frame, return {\"has_text\": false, \"has_subtitle\": false, \"regions\": [], \"confidence\": 0.8}."
    )

    try:
        from reup_pipeline import (
            _make_gemini_client,
            iter_gemini_candidates,
            mark_gemini_pair_error,
            mark_gemini_pair_success,
        )
    except Exception:
        _make_gemini_client = None
        iter_gemini_candidates = None
        mark_gemini_pair_error = None
        mark_gemini_pair_success = None

    ocr_models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
    pairs = (
        iter_gemini_candidates(keys, ocr_models)
        if iter_gemini_candidates is not None
        else [(k, m) for m in ocr_models for k in keys]
    )
    clients: Dict[str, Any] = {}
    for key, model_name in pairs:
        try:
            client = clients.get(key) or (
                _make_gemini_client(key, timeout_ms=45000)
                if _make_gemini_client is not None
                else genai.Client(api_key=key)
            )
            clients[key] = client
            res = client.models.generate_content(
                model=model_name,
                contents=[
                    types.Part.from_bytes(data=img_bytes, mime_type="image/jpeg"),
                    prompt,
                ],
                config={"response_mime_type": "application/json"},
            )
            raw = (getattr(res, "text", None) or "").strip()
            data = json.loads(raw)
            if isinstance(data, list):
                data = data[0] if data and isinstance(data[0], dict) else {}
            if not isinstance(data, dict):
                continue

            boxes: List[Dict[str, Any]] = []
            for r in (data.get("regions") or []):
                if isinstance(r, dict):
                    norm = _normalize_region_box(r)
                    if norm:
                        boxes.append(norm)

            if not boxes and data.get("has_subtitle"):
                y_top = float(data.get("y_top_percent") or 0.0)
                y_bot = float(data.get("y_bottom_percent") or 0.0)
                if 0.05 <= y_top < y_bot <= 0.98:
                    norm = _normalize_region_box({
                        "x_percent": 0.04,
                        "y_top_percent": y_top,
                        "y_bottom_percent": y_bot,
                        "width_percent": 0.92,
                        "confidence": data.get("confidence", 0.85),
                    })
                    if norm:
                        boxes.append(norm)

            if mark_gemini_pair_success is not None:
                mark_gemini_pair_success(key, model_name)

            if not boxes:
                if data.get("has_text") is False or data.get("has_subtitle") is False:
                    return {"detected": False, "source": "gemini_vision_ocr", "mask_boxes": [], "confidence": float(data.get("confidence") or 0.7)}
                continue

            return _summarize_boxes_result(boxes, "gemini_vision_ocr")
        except Exception as e:
            if mark_gemini_pair_error is not None:
                mark_gemini_pair_error(key, model_name, e)
            continue
    return None


def _get_easyocr_reader():
    global _EASYOCR_READER
    if _EASYOCR_READER is not None:
        return _EASYOCR_READER
    with _EASYOCR_LOCK:
        if _EASYOCR_READER is not None:
            return _EASYOCR_READER
        import easyocr  # type: ignore
        use_gpu = False
        try:
            import torch  # type: ignore
            use_gpu = bool(torch.cuda.is_available())
        except Exception:
            use_gpu = False
        _EASYOCR_READER = easyocr.Reader(["ch_sim", "en"], gpu=use_gpu, verbose=False)
        return _EASYOCR_READER


def _detect_with_easyocr(frames: List[Path]) -> Optional[Dict[str, Any]]:
    """Run local EasyOCR (`ch_sim+en`) across sample frames and cluster persistent text regions."""
    try:
        from PIL import Image
        import numpy as np
        reader = _get_easyocr_reader()
    except Exception:
        return None

    hits: List[Tuple[int, float, float, float, float, str, float]] = []
    for f_idx, fp in enumerate(frames[:6]):
        try:
            with Image.open(fp) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                if w <= 0 or h <= 0:
                    continue
                if w > 540:
                    nh = max(64, int(round(h * (540.0 / w))))
                    rgb = rgb.resize((540, nh))
                    w, h = 540, nh
                arr = np.array(rgb)
            results = reader.readtext(arr, detail=1, paragraph=False)
            for box, txt, conf in results:
                c_val = float(conf or 0.0)
                if c_val < 0.35 or not str(txt or "").strip():
                    continue
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                x1 = max(0.0, min(xs) / float(w))
                y1 = max(0.0, min(ys) / float(h))
                x2 = min(1.0, max(xs) / float(w))
                y2 = min(1.0, max(ys) / float(h))
                if (x2 - x1) < 0.04 or (y2 - y1) < 0.015:
                    continue
                hits.append((f_idx, x1, y1, x2, y2, str(txt).strip(), c_val))
        except Exception:
            continue

    if not hits:
        return None

    # Cluster into vertical bands: separate small corner watermarks from top_title/mid_text/bottom_sub
    bands: Dict[str, List[Tuple[int, float, float, float, float, str, float]]] = {}
    for item in hits:
        _f, hx1, hy1, hx2, hy2, _txt, _c = item
        hw = hx2 - hx1
        hh = hy2 - hy1
        yc = (hy1 + hy2) / 2.0
        if hw < 0.24 and hh < 0.16 and ((hy1 <= 0.25 and (hx1 <= 0.18 or hx2 >= 0.82 or hw < 0.20)) or (hy2 >= 0.85 and (hx1 <= 0.18 or hx2 >= 0.82))):
            bkey = "watermark"
        else:
            bkey = "top_title" if yc < 0.33 else ("mid_text" if yc < 0.55 else "bottom_sub")
        bands.setdefault(bkey, []).append(item)

    min_frames = 2 if len(frames[:4]) >= 2 else 1
    boxes: List[Dict[str, Any]] = []
    for bkey, cluster in bands.items():
        frame_ids = {h[0] for h in cluster}
        max_conf = max(h[6] for h in cluster)
        if len(frame_ids) < min_frames and max_conf < 0.78:
            continue
        x1 = min(h[1] for h in cluster)
        y1 = min(h[2] for h in cluster)
        x2 = max(h[3] for h in cluster)
        y2 = max(h[4] for h in cluster)
        norm = _normalize_region_box({
            "x_percent": x1,
            "y_percent": y1,
            "width_percent": x2 - x1,
            "height_percent": y2 - y1,
            "region": bkey,
            "sample_text": cluster[0][5],
            "confidence": max_conf,
        })
        if norm:
            boxes.append(norm)

    if not boxes:
        return None
    return _summarize_boxes_result(boxes, "easyocr")


def _detect_with_opencv_heuristic(frames: List[Path], crop_bottom_ratio: float = 0.45) -> Optional[Dict[str, Any]]:
    """Offline OpenCV heuristic to detect horizontal subtitle bands in the lower 45% of frames."""
    try:
        import cv2
    except Exception:
        return None

    boxes: List[Tuple[int, int, int, int]] = []
    frame_w, frame_h = 0, 0
    for fp in frames:
        img = cv2.imread(str(fp))
        if img is None:
            continue
        frame_h, frame_w = img.shape[:2]
        if frame_w <= 0 or frame_h <= 0:
            continue
        crop_y = int(frame_h * (1.0 - crop_bottom_ratio))
        crop = img[crop_y:, :]
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        bright = cv2.inRange(gray, 185, 255)
        dark = cv2.inRange(gray, 0, 70)
        mask = cv2.bitwise_or(bright, dark)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (18, 5))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=2)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        crop_h, crop_w = crop.shape[:2]
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if w * h < crop_w * crop_h * 0.002:
                continue
            if w < crop_w * 0.14 or h < 12 or h > crop_h * 0.45:
                continue
            boxes.append((x, y + crop_y, x + w, y + h + crop_y))

    if not boxes or frame_h <= 0 or frame_w <= 0:
        return None

    y_centers = sorted((b[1] + b[3]) / 2.0 for b in boxes)
    median_y = y_centers[len(y_centers) // 2]
    filtered = [b for b in boxes if abs(((b[1] + b[3]) / 2.0) - median_y) < frame_h * 0.16]
    if not filtered:
        filtered = boxes

    x1 = max(0.02, (min(b[0] for b in filtered) / float(frame_w)) - 0.02)
    x2 = min(0.98, (max(b[2] for b in filtered) / float(frame_w)) + 0.02)
    y1 = max(0, min(b[1] for b in filtered) - int(frame_h * 0.012))
    y2 = min(frame_h, max(b[3] for b in filtered) + int(frame_h * 0.015))
    y_pct = round(max(0.45, min(0.90, y1 / float(frame_h))), 3)
    h_pct = round(max(0.055, min(0.24, (y2 - y1) / float(frame_h))), 3)
    conf = round(min(1.0, len(filtered) / max(3.0, float(len(frames)))), 2)
    return {
        "detected": True,
        "source": "opencv_heuristic",
        "mask_y_percent": y_pct,
        "mask_height_percent": h_pct,
        "mask_boxes": [{
            "x_percent": round(x1, 3),
            "y_percent": y_pct,
            "width_percent": round(max(0.20, x2 - x1), 3),
            "height_percent": h_pct,
            "region": "bottom_sub",
            "sample_text": "",
            "confidence": conf,
        }],
        "confidence": conf,
    }


def _detect_with_pillow_heuristic(frames: List[Path], crop_bottom_ratio: float = 0.45) -> Optional[Dict[str, Any]]:
    """Pure-Pillow fallback to locate horizontal high-contrast subtitle bands when OpenCV is absent."""
    try:
        from PIL import Image
    except Exception:
        return None

    bins = 100
    acc = [0.0] * bins
    used = 0

    for fp in frames:
        try:
            with Image.open(fp) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                if w < 32 or h < 32:
                    continue
                tw = 160
                th = max(90, int(round(160 * h / float(w))))
                small = rgb.resize((tw, th)).convert("L")
                px = small.load()
                y_start = int(th * (1.0 - crop_bottom_ratio))
                x_left = int(tw * 0.12)
                x_right = int(tw * 0.88)
                span_x = max(1, x_right - x_left)
                for y in range(y_start, th):
                    bright_edges = 0.0
                    bright_runs = 0.0
                    for x in range(x_left + 1, x_right):
                        val = px[x, y]
                        prev = px[x - 1, y]
                        diff = abs(val - prev)
                        if val >= 205 and diff >= 35:
                            bright_edges += 2.0
                        elif diff >= 65:
                            bright_edges += 1.0
                        if val >= 220:
                            bright_runs += 0.25
                    norm_y = y / float(th)
                    b_idx = min(bins - 1, max(0, int(norm_y * bins)))
                    acc[b_idx] += (bright_edges + bright_runs) / span_x
                used += 1
        except Exception:
            continue

    if used == 0:
        return None

    row_scores = [v / used for v in acc]
    start_bin = max(50, int((1.0 - crop_bottom_ratio) * bins))
    sub_slice = row_scores[start_bin:97]
    if not sub_slice:
        return None
    peak_val = max(sub_slice)
    if peak_val < 0.04:
        return None

    peak_bin = start_bin + sub_slice.index(peak_val)
    thresh = max(0.025, peak_val * 0.30)
    b_top = peak_bin
    while b_top > start_bin and row_scores[b_top - 1] >= thresh:
        b_top -= 1
    b_bot = peak_bin
    while b_bot < 96 and row_scores[b_bot + 1] >= thresh:
        b_bot += 1

    y_pct = round(max(0.50, min(0.84, (b_top / float(bins)) - 0.035)), 3)
    y_end = min(0.97, ((b_bot + 1) / float(bins)) + 0.025)
    h_pct = round(max(0.08, min(0.24, y_end - y_pct)), 3)
    conf = round(min(0.95, max(0.35, peak_val * 2.5)), 2)
    return {
        "detected": True,
        "source": "pillow_heuristic",
        "mask_y_percent": y_pct,
        "mask_height_percent": h_pct,
        "mask_boxes": [{
            "x_percent": 0.04,
            "y_percent": y_pct,
            "width_percent": 0.92,
            "height_percent": h_pct,
            "region": "bottom_sub",
            "sample_text": "",
            "confidence": conf,
        }],
        "confidence": conf,
    }


def _build_temporal_probes(
    duration_sec: float,
    segments: Optional[List[Dict[str, Any]]] = None,
    max_probes: int = 36,
) -> List[Tuple[float, float, float]]:
    """Build (probe_time_sec, window_start_sec, window_end_sec) tuples aligned with subtitles or uniform sampling."""
    dur = max(0.5, float(duration_sec or 0.0))
    probes: List[Tuple[float, float, float]] = []

    valid_segs = [
        s for s in (segments or [])
        if isinstance(s, dict) and int(s.get("end_ms") or 0) > int(s.get("start_ms") or 0)
    ]
    if valid_segs:
        # Subsample evenly if video has more segments than max_probes
        step = max(1, math.ceil(len(valid_segs) / float(max_probes)))
        for idx in range(0, len(valid_segs), step):
            group = valid_segs[idx:idx + step]
            s_sec = max(0.0, (int(group[0].get("start_ms") or 0) / 1000.0) - 0.12)
            e_sec = min(dur, (int(group[-1].get("end_ms") or 0) / 1000.0) + 0.15)
            if e_sec <= s_sec + 0.08:
                continue
            mid_t = max(0.05, min(dur - 0.05, (s_sec + e_sec) / 2.0))
            probes.append((mid_t, s_sec, e_sec))
        if probes:
            return probes

    # Fallback when segments absent: dense uniform grid (e.g. ~0.8-1.5s slices, max 28 probes)
    n_probes = max(3, min(28, int(round(dur / 1.0))))
    slice_len = dur / float(n_probes)
    for i in range(n_probes):
        ws = max(0.0, i * slice_len)
        we = min(dur, (i + 1) * slice_len)
        mid_t = max(0.05, min(dur - 0.05, (ws + we) / 2.0))
        probes.append((mid_t, ws, we))
    return probes


def _read_frames_at_timestamps(video_path: str, timestamps: List[float], max_width: int = 540) -> Dict[float, Any]:
    """Read RGB numpy arrays at given timestamps efficiently via OpenCV VideoCapture."""
    frames_map: Dict[float, Any] = {}
    if not timestamps:
        return frames_map
    try:
        import cv2
    except Exception:
        return frames_map

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return frames_map
    try:
        for ts in sorted(set(timestamps)):
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, float(ts)) * 1000.0)
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            h, w = bgr.shape[:2]
            if w <= 0 or h <= 0:
                continue
            if w > max_width:
                nh = max(64, int(round(h * (max_width / float(w)))))
                bgr = cv2.resize(bgr, (max_width, nh))
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            frames_map[ts] = rgb
    finally:
        cap.release()
    return frames_map


def _detect_sub_in_strip_numpy(
    strip_rgb: Any,
    strip_y0: float,
    strip_y1: float,
    *,
    use_easyocr: bool = True,
) -> Optional[Dict[str, Any]]:
    """Detect tight bounding box of active subtitle text inside a horizontal strip crop [strip_y0..strip_y1]."""
    sh, sw = strip_rgb.shape[:2]
    if sh < 16 or sw < 32:
        return None

    if use_easyocr:
        try:
            reader = _get_easyocr_reader()
            results = reader.readtext(strip_rgb, detail=1, paragraph=False)
            valid_hits: List[Tuple[float, float, float, float, str, float]] = []
            for box, txt, conf in (results or []):
                c_val = float(conf or 0.0)
                t_clean = str(txt or "").strip()
                if c_val < 0.30 or not t_clean:
                    continue
                # Ignore single punctuation / noise glyphs
                if len(t_clean) == 1 and not any("\u4e00" <= ch <= "\u9fff" for ch in t_clean) and not t_clean.isalnum():
                    continue
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                x1 = max(0.0, min(xs) / float(sw))
                x2 = min(1.0, max(xs) / float(sw))
                y1_loc = max(0.0, min(ys) / float(sh))
                y2_loc = min(1.0, max(ys) / float(sh))
                y1_full = strip_y0 + y1_loc * (strip_y1 - strip_y0)
                y2_full = strip_y0 + y2_loc * (strip_y1 - strip_y0)
                cand = {
                    "x_percent": x1,
                    "y_percent": y1_full,
                    "width_percent": max(0.02, x2 - x1),
                    "height_percent": max(0.015, y2_full - y1_full),
                    "region": "bottom_sub",
                }
                if _is_corner_watermark(cand):
                    continue
                valid_hits.append((x1, y1_full, x2, y2_full, t_clean, c_val))
            if valid_hits:
                gx1 = min(h[0] for h in valid_hits)
                gy1 = min(h[1] for h in valid_hits)
                gx2 = max(h[2] for h in valid_hits)
                gy2 = max(h[3] for h in valid_hits)
                x_pad = max(0.0, gx1 - 0.04)
                y_pad = max(0.0, gy1 - 0.024)
                w_pad = min(1.0 - x_pad, (gx2 - gx1) + 0.08)
                h_pad = min(1.0 - y_pad, max(0.075, min(0.36, (gy2 - gy1) + 0.048)))
                sample = " ".join(h[4] for h in valid_hits)[:60]
                return {
                    "x_percent": round(x_pad, 3),
                    "y_percent": round(y_pad, 3),
                    "width_percent": round(w_pad, 3),
                    "height_percent": round(h_pad, 3),
                    "region": "bottom_sub",
                    "sample_text": sample,
                    "confidence": round(max(h[5] for h in valid_hits), 2),
                }
            return None
        except Exception:
            pass

    # Pure OpenCV fallback inside strip: white/bright subtitle stroke edges with dark outline
    try:
        import cv2
        gray = cv2.cvtColor(strip_rgb, cv2.COLOR_RGB2GRAY)
        bright = cv2.inRange(gray, 200, 255)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (16, 4))
        closed = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, kernel, iterations=1)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        c_boxes: List[Tuple[int, int, int, int]] = []
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if w >= sw * 0.14 and 8 <= h <= sh * 0.72 and w * h >= sw * sh * 0.008:
                # Require centered/horizontal text band rather than solid full-frame snow background
                if w <= sw * 0.94:
                    c_boxes.append((x, y, x + w, y + h))
        if not c_boxes:
            return None
        gx1 = max(0.0, (min(b[0] for b in c_boxes) / float(sw)) - 0.02)
        gx2 = min(1.0, (max(b[2] for b in c_boxes) / float(sw)) + 0.02)
        gy1 = strip_y0 + (min(b[1] for b in c_boxes) / float(sh)) * (strip_y1 - strip_y0)
        gy2 = strip_y0 + (max(b[3] for b in c_boxes) / float(sh)) * (strip_y1 - strip_y0)
        y_pad = max(0.0, gy1 - 0.012)
        h_pad = min(1.0 - y_pad, max(0.05, min(0.30, (gy2 - gy1) + 0.024)))
        return {
            "x_percent": round(gx1, 3),
            "y_percent": round(y_pad, 3),
            "width_percent": round(max(0.14, gx2 - gx1), 3),
            "height_percent": round(h_pad, 3),
            "region": "bottom_sub",
            "sample_text": "",
            "confidence": 0.72,
        }
    except Exception:
        return None


def _merge_adjacent_dynamic_tracks(tracks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge consecutive timed subtitle boxes with tiny gaps and nearly identical geometry."""
    if not tracks:
        return []
    ordered = sorted(tracks, key=lambda t: (float(t.get("start_sec") or 0.0), float(t.get("end_sec") or 0.0)))
    merged: List[Dict[str, Any]] = [dict(ordered[0])]
    for cur in ordered[1:]:
        prev = merged[-1]
        gap = float(cur["start_sec"]) - float(prev["end_sec"])
        dx = abs(float(cur["x_percent"]) - float(prev["x_percent"]))
        dy = abs(float(cur["y_percent"]) - float(prev["y_percent"]))
        dw = abs(float(cur["width_percent"]) - float(prev["width_percent"]))
        dh = abs(float(cur["height_percent"]) - float(prev["height_percent"]))
        if gap <= 0.90 and dx <= 0.12 and dy <= 0.05 and dw <= 0.25 and dh <= 0.06:
            x1 = min(float(prev["x_percent"]), float(cur["x_percent"]))
            y1 = min(float(prev["y_percent"]), float(cur["y_percent"]))
            x2 = max(float(prev["x_percent"]) + float(prev["width_percent"]), float(cur["x_percent"]) + float(cur["width_percent"]))
            y2 = max(float(prev["y_percent"]) + float(prev["height_percent"]), float(cur["y_percent"]) + float(cur["height_percent"]))
            prev["end_sec"] = round(max(float(prev["end_sec"]), float(cur["end_sec"])), 2)
            prev["x_percent"] = round(x1, 3)
            prev["y_percent"] = round(y1, 3)
            prev["width_percent"] = round(min(1.0 - x1, x2 - x1), 3)
            prev["height_percent"] = round(min(1.0 - y1, y2 - y1), 3)
            prev["confidence"] = round(max(float(prev.get("confidence") or 0.8), float(cur.get("confidence") or 0.8)), 2)
        else:
            merged.append(dict(cur))
    return merged


def _track_dynamic_subtitles(
    video_path: str,
    *,
    duration_sec: float,
    anchor_box: Dict[str, Any],
    segments: Optional[List[Dict[str, Any]]] = None,
    use_easyocr: bool = True,
) -> List[Dict[str, Any]]:
    """Track subtitle appearance & tight width/height over time ('sub tới đâu che tới đó, hết sub hết che')."""
    probes = _build_temporal_probes(duration_sec, segments=segments)
    if not probes:
        return []
    frames_map = _read_frames_at_timestamps(video_path, [p[0] for p in probes])
    if not frames_map:
        return []

    ay = float(anchor_box.get("y_percent") or 0.72)
    ah = float(anchor_box.get("height_percent") or 0.14)
    aw = max(0.72, float(anchor_box.get("width_percent") or 0.78))
    ax = min(0.14, float(anchor_box.get("x_percent") if anchor_box.get("x_percent") is not None else 0.06))
    strip_y0 = max(0.42, ay - 0.08)
    strip_y1 = min(0.99, ay + ah + 0.08)
    if strip_y1 - strip_y0 < 0.16:
        strip_y0 = max(0.45, strip_y1 - 0.24)

    tracks: List[Dict[str, Any]] = []
    for mid_t, ws, we in probes:
        rgb = frames_map.get(mid_t)
        if rgb is None:
            continue
        fh, _fw = rgb.shape[:2]
        py0 = max(0, int(fh * strip_y0))
        py1 = min(fh, int(fh * strip_y1))
        if py1 - py0 < 16:
            continue
        strip_rgb = rgb[py0:py1, :]
        det = _detect_sub_in_strip_numpy(strip_rgb, strip_y0, strip_y1, use_easyocr=use_easyocr)
        if det is not None:
            # Ensure dynamic mask never shrinks narrower than the safe bottom_sub anchor band
            dx1 = min(ax, float(det.get("x_percent") or ax))
            dx2 = max(ax + aw, float(det.get("x_percent") or 0.0) + float(det.get("width_percent") or 0.0))
            det["x_percent"] = round(max(0.0, dx1), 3)
            det["width_percent"] = round(min(1.0 - det["x_percent"], dx2 - det["x_percent"]), 3)
            tracks.append({
                "start_sec": round(ws, 2),
                "end_sec": round(we, 2),
                **det,
            })
    return _merge_adjacent_dynamic_tracks(tracks)


def detect_subtitle_band(
    video_path: str,
    work_dir: str,
    *,
    duration_sec: float = 0.0,
    use_gemini: bool = True,
    use_easyocr: bool = True,
    ocr_engine: str = "auto",
    ffmpeg_exe: str = "",
    segments: Optional[List[Dict[str, Any]]] = None,
    tracking_mode: str = "auto",
    ignore_watermarks: bool = True,
    max_sub_height_percent: float = 0.09,
) -> Dict[str, Any]:
    """Detect text/subtitle regions and optionally track dynamic subtitles over time."""
    if not video_path or not os.path.exists(video_path):
        return {"detected": False, "source": "missing_video", "mask_boxes": [], "dynamic_mask_tracks": []}

    if not ffmpeg_exe:
        try:
            import reup_pipeline
            ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = "ffmpeg"

    detect_dir = Path(work_dir) / "sub_detect"
    detect_dir.mkdir(parents=True, exist_ok=True)
    frames = _extract_sample_frames(video_path, detect_dir, duration_sec=duration_sec, ffmpeg_exe=ffmpeg_exe)
    if not frames:
        return {"detected": False, "source": "no_frames", "mask_boxes": [], "dynamic_mask_tracks": []}

    eng = (ocr_engine or "auto").strip().lower()
    tmode = (tracking_mode or "static_sub_only").strip().lower()
    if tmode not in ("auto", "dynamic_sub_only", "static_sub_only", "all_text"):
        tmode = "static_sub_only"

    discovery: Optional[Dict[str, Any]] = None
    if eng == "easyocr" and use_easyocr:
        discovery = _detect_with_easyocr(frames)

    if discovery is None and use_gemini:
        probe_indices = [min(len(frames) - 1, len(frames) // 2)]
        if tmode in ("static_sub_only", "dynamic_sub_only") and len(frames) >= 3:
            for alt_idx in (len(frames) // 4, min(len(frames) - 1, (3 * len(frames)) // 4)):
                if alt_idx not in probe_indices:
                    probe_indices.append(alt_idx)
        for p_idx in probe_indices:
            single_annotated = _annotate_single_frame(frames[p_idx], detect_dir / f"contact_sheet_{p_idx}.jpg")
            if single_annotated is None:
                continue
            gem = _detect_with_gemini_vision(single_annotated)
            if gem is not None and gem.get("detected"):
                gem_boxes = list(gem.get("mask_boxes") or [])
                if tmode != "all_text":
                    usable = [
                        b for b in gem_boxes
                        if not (ignore_watermarks and _is_corner_watermark(b))
                        and not _is_vertical_or_decorative_box(b)
                        and (float(b.get("y_percent") or 0.0) + float(b.get("height_percent") or 0.0) / 2.0) >= 0.54
                    ]
                    if not usable:
                        continue
                discovery = gem
                break
            elif gem is not None and not use_easyocr and p_idx == probe_indices[-1]:
                discovery = gem

    if discovery is None and eng != "easyocr" and use_easyocr:
        discovery = _detect_with_easyocr(frames)

    if discovery is None:
        discovery = _detect_with_opencv_heuristic(frames)
    if discovery is None:
        discovery = _detect_with_pillow_heuristic(frames)

    if not discovery or not discovery.get("detected"):
        return {
            "detected": False,
            "source": (discovery or {}).get("source") or "none_found",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": 0,
        }

    raw_boxes = list(discovery.get("mask_boxes") or [])
    ignored_wm = 0
    if ignore_watermarks and tmode != "all_text":
        kept_boxes: List[Dict[str, Any]] = []
        for b in raw_boxes:
            if _is_corner_watermark(b):
                ignored_wm += 1
            else:
                kept_boxes.append(b)
        raw_boxes = kept_boxes

    # In subtitle-only modes, keep horizontal spoken subtitles (ignore vertical decorative overlays)
    if tmode in ("dynamic_sub_only", "static_sub_only") and raw_boxes:
        horiz_boxes = [b for b in raw_boxes if not _is_vertical_or_decorative_box(b)]
        raw_boxes = horiz_boxes
        low_cands = [
            b for b in raw_boxes
            if (float(b.get("y_percent") or 0.0) + float(b.get("height_percent") or 0.0) / 2.0) >= 0.56
        ]
        if low_cands:
            raw_boxes = low_cands
        else:
            sub_cands = [
                b for b in raw_boxes
                if str(b.get("region") or "").lower() == "bottom_sub"
                or (float(b.get("y_percent") or 0.0) + float(b.get("height_percent") or 0.0) / 2.0) >= 0.48
            ]
            if sub_cands:
                raw_boxes = sub_cands

    if not raw_boxes:
        return {
            "detected": False,
            "source": discovery.get("source") or "watermark_only",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": ignored_wm,
        }

    # Pick widest/most confident subtitle anchor for temporal tracking
    anchor_box = max(raw_boxes, key=lambda b: (1 if str(b.get("region") or "").lower() == "bottom_sub" else 0, float(b.get("width_percent") or 0.0), float(b.get("confidence") or 0.0)))
    dynamic_tracks: List[Dict[str, Any]] = []
    if tmode == "dynamic_sub_only" or (tmode == "auto" and segments):
        dur_val = float(duration_sec or 0.0)
        if dur_val <= 0.0:
            dur_val = 4.0
        dynamic_tracks = _track_dynamic_subtitles(
            video_path,
            duration_sec=dur_val,
            anchor_box=anchor_box,
            segments=segments,
            use_easyocr=use_easyocr,
        )

    # Summary boxes: clamp slim 1-line subtitle height [0.055 .. max_sub_height_percent] (trim from top so bottom sub stays covered)
    max_h = max(0.055, min(0.22, float(max_sub_height_percent or 0.09)))
    min_h = 0.055

    def _clamp_sub_box_height(box_in: Dict[str, Any]) -> Dict[str, Any]:
        nb = dict(box_in)
        if tmode not in ("static_sub_only", "dynamic_sub_only"):
            return nb
        by = float(nb.get("y_percent") or 0.0)
        bh = float(nb.get("height_percent") or min_h)
        y_bot = min(0.99, by + bh)
        if bh > max_h:
            # Undo bottom padding overhang near frame bottom so trimming upward stays over actual glyphs
            trim_bot = max(by + max_h, y_bot - 0.024) if y_bot > 0.91 else y_bot
            bh = max_h
            by = max(0.0, trim_bot - bh)
        elif bh < min_h:
            bh = min(min_h, 1.0 - by)
        nb["y_percent"] = round(by, 3)
        nb["height_percent"] = round(bh, 3)
        return nb

    summary_boxes = [_clamp_sub_box_height(b) for b in raw_boxes]
    if tmode == "static_sub_only" and summary_boxes:
        # Collapse stacked/overlapping bottom_sub boxes into ONE slim bar so multi-line OCR hits never stack into a 18%+ wall
        bottom_subs = [
            nb for nb in summary_boxes
            if str(nb.get("region") or "").lower() == "bottom_sub"
            or (float(nb.get("y_percent") or 0.0) + float(nb.get("height_percent") or 0.0) / 2.0) >= 0.48
        ]
        if len(bottom_subs) > 1:
            non_bottom = [nb for nb in summary_boxes if nb not in bottom_subs]
            y1_all = min(float(nb["y_percent"]) for nb in bottom_subs)
            y2_all = max(float(nb["y_percent"]) + float(nb["height_percent"]) for nb in bottom_subs)
            if (y2_all - y1_all) <= max_h:
                best_sub = dict(max(bottom_subs, key=lambda b: (float(b.get("confidence") or 0.0), float(b.get("width_percent") or 0.0))))
                best_sub["y_percent"] = round(y1_all, 3)
                best_sub["height_percent"] = round(max(min_h, y2_all - y1_all), 3)
            else:
                best_sub = dict(max(bottom_subs, key=lambda b: (float(b.get("confidence") or 0.0), float(b.get("width_percent") or 0.0), float(b.get("y_percent") or 0.0))))
            summary_boxes = non_bottom + [best_sub]

        widened_boxes: List[Dict[str, Any]] = []
        for nb in summary_boxes:
            reg_l = str(nb.get("region") or "").lower()
            yc = float(nb.get("y_percent") or 0.0) + float(nb.get("height_percent") or 0.0) / 2.0
            if reg_l == "bottom_sub" or yc >= 0.48:
                bx1 = min(0.06, float(nb.get("x_percent") or 0.06))
                bx2 = max(0.94, float(nb.get("x_percent") or 0.0) + float(nb.get("width_percent") or 0.0))
                nb["x_percent"] = round(bx1, 3)
                nb["width_percent"] = round(min(1.0 - bx1, bx2 - bx1), 3)
            widened_boxes.append(nb)
        summary_boxes = widened_boxes
    if dynamic_tracks:
        dynamic_tracks = [_clamp_sub_box_height(t) for t in dynamic_tracks]
        ex1 = min(float(t["x_percent"]) for t in dynamic_tracks)
        ey1 = min(float(t["y_percent"]) for t in dynamic_tracks)
        ex2 = max(float(t["x_percent"]) + float(t["width_percent"]) for t in dynamic_tracks)
        ey2 = max(float(t["y_percent"]) + float(t["height_percent"]) for t in dynamic_tracks)
        eh = min(max_h, max(min_h, ey2 - ey1))
        if (ey2 - ey1) > max_h:
            trim_ey2 = max(ey1 + max_h, ey2 - 0.024) if ey2 > 0.91 else ey2
            ey1 = max(0.0, trim_ey2 - max_h)
        summary_boxes = [{
            "x_percent": round(ex1, 3),
            "y_percent": round(ey1, 3),
            "width_percent": round(min(1.0 - ex1, ex2 - ex1), 3),
            "height_percent": round(min(1.0 - ey1, eh), 3),
            "region": "bottom_sub",
            "sample_text": dynamic_tracks[0].get("sample_text") or anchor_box.get("sample_text") or "",
            "confidence": round(max(float(t.get("confidence") or 0.8) for t in dynamic_tracks), 2),
        }]

    out = _summarize_boxes_result(summary_boxes, str(discovery.get("source") or "easyocr"))
    out["dynamic_mask_tracks"] = dynamic_tracks
    out["ignored_watermarks_count"] = ignored_wm
    out["tracking_mode"] = tmode
    return out
