"""Automatic multi-region AI OCR & subtitle band detector for Reup Studio.

Supports Gemini Vision OCR (full-frame top/mid/bottom persistent text boxes),
local EasyOCR (`ch_sim` + `en`) pixel bounding-box clustering, and OpenCV/Pillow
high-contrast band heuristics as offline fallbacks.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

_EASYOCR_LOCK = threading.Lock()
_EASYOCR_READER = None

MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT = 0.60

_EDITOR_NOTE_PAT = re.compile(
    r"(?:视角|慢动作|慢放|注意看?|重点|演示|教学|步骤|"
    r"第[一二三四五六七八九十1-9]步|双击|点赞|关注|特效|原速|加速|回放)"
)


def is_editor_note_text(text: str) -> bool:
    """Return True if OCR text looks like a short on-screen editor/tutorial note rather than spoken subtitle."""
    raw = re.sub(r"[\s\.,!?;:\"'`~·…\-—()\[\]{}]+", "", str(text or ""))
    if not raw:
        return False
    cjk_chars = [ch for ch in raw if "\u4e00" <= ch <= "\u9fff"]
    if 1 <= len(cjk_chars) <= 7 and _EDITOR_NOTE_PAT.search(raw):
        return True
    return False


def _box_y_center(box: Dict[str, Any]) -> float:
    try:
        y = float(box.get("y_percent") or 0.0)
        h = float(box.get("height_percent") or 0.0)
        return y + h * 0.5
    except (TypeError, ValueError):
        return 0.0


def _effective_single_line_max_height(
    max_sub_height: float,
    *,
    src_w: int = 0,
    src_h: int = 0,
) -> float:
    """Scale 1-line vertical height cap fairly for landscape sources inside a 9:16 canvas."""
    base = max(0.055, min(0.22, float(max_sub_height or 0.09)))
    if int(src_w or 0) > int(src_h or 0) > 0:
        aspect = float(src_w) / float(src_h)
        return round(min(0.145, max(base, base * (aspect ** 0.75))), 4)
    return round(base, 4)


def _probe_video_dimensions(video_path: str, frames: Optional[List[Path]] = None) -> Tuple[int, int]:
    """Read `(width, height)` cheaply from already extracted frames or OpenCV header."""
    for fp in (frames or []):
        try:
            from PIL import Image
            with Image.open(fp) as im:
                w, h = im.size
                if w > 0 and h > 0:
                    return int(w), int(h)
        except Exception:
            continue
    try:
        import cv2
        cap = cv2.VideoCapture(str(video_path))
        if cap.isOpened():
            w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
            cap.release()
            if w > 0 and h > 0:
                return w, h
        cap.release()
    except Exception:
        pass
    return 0, 0


def _is_corner_disclaimer_box(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    text: str,
) -> bool:
    """Detect tiny edge copyright/source disclaimers (e.g. `*部分素材来源于网络` at extreme bottom corner)."""
    bw = max(0.0, float(x2) - float(x1))
    bh = max(0.0, float(y2) - float(y1))
    t = str(text or "").strip()
    if any(tok in t for tok in ("素材来源", "部分素材", "来源于网络", "仅供娱乐", "纯属虚构")):
        return y1 >= 0.88 and bh <= 0.065
    if y1 >= 0.92 and y2 >= 0.935 and bh <= 0.055 and bw <= 0.36 and (x1 >= 0.62 or x2 <= 0.38):
        return True
    return False


def _is_sparse_or_note_only_detections(
    dynamic_tracks: List[Dict[str, Any]],
    summary_boxes: List[Dict[str, Any]],
    duration_sec: float,
) -> bool:
    """Return True when detections are empty, mid-screen notes, or sparse isolated popups rather than dialogue subtitles."""
    valid_summary = [
        b for b in (summary_boxes or [])
        if _box_y_center(b) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
        and not is_editor_note_text(str(b.get("sample_text") or ""))
    ]
    if not valid_summary:
        return True

    if dynamic_tracks:
        valid_tracks = [
            t for t in dynamic_tracks
            if _box_y_center(t) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
            and not is_editor_note_text(str(t.get("sample_text") or ""))
        ]
        if not valid_tracks:
            return True
        dur = float(duration_sec or 0.0)
        if dur >= 10.0:
            non_bridged = [
                t for t in valid_tracks
                if not t.get("anchor_bridged") and float(t.get("confidence") or 0.0) >= 0.30
            ]
            covered_sec = sum(
                max(0.0, float(t.get("end_sec") or 0.0) - float(t.get("start_sec") or 0.0))
                for t in non_bridged
            )
            if len(non_bridged) <= 1 or (len(non_bridged) <= 2 and covered_sec < dur * 0.16):
                return True
    return False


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
    """Clamp & apply tight glyph-hugging padding to a detected normalized OCR bounding box dict."""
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

    if h <= 0.012 or h > 0.55 or w <= 0.04 or y < 0.0 or y >= 0.98:
        return None

    # Tight padding so subtitle cover hugs actual Chinese glyphs with minimal extra margin
    x_pad = max(0.0, x - 0.010)
    y_pad = max(0.0, y - 0.004)
    w_pad = min(1.0 - x_pad, w + 0.020)
    h_pad = min(1.0 - y_pad, max(0.032, min(0.32, h + 0.008)))
    yc = y_pad + h_pad / 2.0
    default_region = "top_title" if yc < 0.34 else ("mid_text" if yc < 0.56 else "bottom_sub")
    out_box: Dict[str, Any] = {
        "x_percent": round(x_pad, 3),
        "y_percent": round(y_pad, 3),
        "width_percent": round(w_pad, 3),
        "height_percent": round(h_pad, 3),
        "region": str(raw_box.get("region") or default_region),
        "sample_text": str(raw_box.get("sample_text") or "")[:60],
        "confidence": round(min(1.0, max(0.1, float(raw_box.get("confidence") or 0.85))), 2),
    }
    if raw_box.get("line_count") is not None:
        out_box["line_count"] = max(1, min(3, int(raw_box["line_count"])))
    return out_box


def _cluster_and_build_tight_box(
    valid_hits: List[Tuple[float, float, float, float, str, float]],
    *,
    region: str = "bottom_sub",
) -> Optional[Dict[str, Any]]:
    """Cluster OCR line fragments into contiguous 1..3 stacked subtitle lines and return a tight box."""
    if not valid_hits:
        return None

    # 1. Group horizontal fragments sharing the same visual text row
    sorted_hits = sorted(valid_hits, key=lambda h: ((h[1] + h[3]) * 0.5, h[0]))
    rows: List[List[Tuple[float, float, float, float, str, float]]] = []
    for h in sorted_hits:
        hx1, hy1, hx2, hy2, _txt, _c = h
        hyc = (hy1 + hy2) * 0.5
        hh = max(0.012, hy2 - hy1)
        placed = False
        for row in rows:
            ry1 = min(r[1] for r in row)
            ry2 = max(r[3] for r in row)
            ryc = (ry1 + ry2) * 0.5
            rh = max(0.012, ry2 - ry1)
            if abs(hyc - ryc) <= max(hh, rh) * 0.65:
                row.append(h)
                placed = True
                break
        if not placed:
            rows.append([h])

    row_summaries: List[Tuple[float, float, float, float, str, float]] = []
    for row in rows:
        rx1 = min(r[0] for r in row)
        ry1 = min(r[1] for r in row)
        rx2 = max(r[2] for r in row)
        ry2 = max(r[3] for r in row)
        rtxt = " ".join(r[4] for r in sorted(row, key=lambda r: r[0]))
        rconf = max(r[5] for r in row)
        row_summaries.append((rx1, ry1, rx2, ry2, rtxt, rconf))

    # 2. Pick primary anchor row (widest / lower dialogue row) and stack up to 3 contiguous lines
    row_summaries.sort(key=lambda r: r[1])
    anchor_idx = max(
        range(len(row_summaries)),
        key=lambda i: (
            1 if ((row_summaries[i][1] + row_summaries[i][3]) * 0.5) >= 0.50 else 0,
            round(row_summaries[i][2] - row_summaries[i][0], 2),
            row_summaries[i][3],
        ),
    )
    selected_indices = {anchor_idx}
    cur_y1 = row_summaries[anchor_idx][1]
    cur_y2 = row_summaries[anchor_idx][3]
    anchor_h = max(0.02, cur_y2 - cur_y1)
    max_gap = max(0.048, anchor_h * 0.95)

    # Expand upward then downward for contiguous 2-line / 3-line subtitles (never swallow distant UI labels)
    for i in range(anchor_idx - 1, -1, -1):
        if len(selected_indices) >= 3:
            break
        ry1, ry2 = row_summaries[i][1], row_summaries[i][3]
        if (cur_y1 - ry2) <= max_gap and (cur_y2 - ry1) <= 0.30:
            selected_indices.add(i)
            cur_y1 = min(cur_y1, ry1)
    for i in range(anchor_idx + 1, len(row_summaries)):
        if len(selected_indices) >= 3:
            break
        ry1, ry2 = row_summaries[i][1], row_summaries[i][3]
        if (ry1 - cur_y2) <= max_gap and (ry2 - cur_y1) <= 0.30:
            selected_indices.add(i)
            cur_y2 = max(cur_y2, ry2)

    chosen = [row_summaries[i] for i in sorted(selected_indices)]
    gx1 = min(c[0] for c in chosen)
    gy1 = min(c[1] for c in chosen)
    gx2 = max(c[2] for c in chosen)
    gy2 = max(c[3] for c in chosen)

    x_pad = max(0.0, gx1 - 0.010)
    y_pad = max(0.0, gy1 - 0.004)
    w_pad = min(1.0 - x_pad, (gx2 - gx1) + 0.020)
    h_pad = min(1.0 - y_pad, max(0.032, min(0.30, (gy2 - gy1) + 0.008)))
    line_count = max(1, min(3, len(chosen)))
    sample = " / ".join(c[4] for c in chosen)[:60]
    return {
        "x_percent": round(x_pad, 3),
        "y_percent": round(y_pad, 3),
        "width_percent": round(w_pad, 3),
        "height_percent": round(h_pad, 3),
        "region": region,
        "line_count": line_count,
        "sample_text": sample,
        "confidence": round(max(c[5] for c in chosen), 2),
    }


def _summarize_boxes_result(
    boxes: List[Dict[str, Any]],
    source: str,
    *,
    preserve_tight_width: bool = False,
) -> Dict[str, Any]:
    """Build unified detector response from >=1 validated `mask_boxes`."""
    norm_boxes: List[Dict[str, Any]] = []
    for box in boxes:
        nb = dict(box)
        if not preserve_tight_width and str(nb.get("region") or "bottom_sub") == "bottom_sub" and float(nb.get("width_percent") or 0.0) < 0.86:
            # Static single-mask fallback widens caption bar across long/short turns when not cutting per segment
            nb["x_percent"] = min(float(nb.get("x_percent") or 0.06), 0.06)
            nb["width_percent"] = round(min(1.0 - nb["x_percent"], max(float(nb.get("width_percent") or 0.88), 0.88)), 3)
        norm_boxes.append(nb)
    boxes = norm_boxes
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
        "Act as a strict OCR detector for ONLY horizontal burned-in SPOKEN DIALOGUE SUBTITLES in Chinese (汉字) inside THIS SINGLE FRAME.\n"
        "IMPORTANT:\n"
        "- Coordinates (x_percent, y_percent, width_percent, height_percent) MUST be tight around the Chinese subtitle glyph bounding box (0.0 to 1.0), typically height_percent=0.04..0.10 in the LOWER third Y=60%..94%.\n"
        "- Detect ONLY horizontal burned-in Chinese spoken subtitle lines (`bottom_sub`, wider than tall, y_center >= 60%, containing actual spoken dialogue in 汉字).\n"
        "- STRICTLY IGNORE mid-screen editor notes / perspective tags (`观众视角`, `魔术师视角`, `第一视角`, `摩擦摩擦`, `慢动作`, `注意`, step labels), gameplay HUD counters (`Ping: 0`, `Score`, `FPS`, `0/0`), UI buttons, vertical decorative text, prop labels, T-shirt prints, and corner watermarks.\n"
        "- Return TIGHT height around the subtitle line itself — NEVER expand upward into mid-screen hands, faces, objects or notes.\n"
        "Return STRICT JSON only:\n"
        '{"has_text": true, "regions": ['
        '{"x_percent": 0.10, "y_percent": 0.78, "width_percent": 0.80, "height_percent": 0.08, "region": "bottom_sub", "sample_text": "中文台词", "confidence": 0.92}'
        '], "has_subtitle": true, "y_top_percent": 0.78, "y_bottom_percent": 0.86, "confidence": 0.92}\n'
        "If there is NO burned-in Chinese spoken dialogue subtitle line in the lower zone (Y >= 60%), you MUST return {\"has_text\": false, \"has_subtitle\": false, \"regions\": [], \"confidence\": 0.9}."
    )

    try:
        from reup_pipeline import (
            _make_gemini_client,
            iter_gemini_candidates,
            mark_gemini_pair_error,
            mark_gemini_pair_success,
            should_skip_gemini_candidate,
        )
    except Exception:
        _make_gemini_client = None
        iter_gemini_candidates = None
        mark_gemini_pair_error = None
        mark_gemini_pair_success = None
        should_skip_gemini_candidate = None

    ocr_models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
    pairs = (
        iter_gemini_candidates(keys, ocr_models)
        if iter_gemini_candidates is not None
        else [(k, m) for m in ocr_models for k in keys]
    )
    clients: Dict[str, Any] = {}
    for key, model_name in pairs:
        if should_skip_gemini_candidate is not None and should_skip_gemini_candidate(key, model_name):
            continue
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
                    stxt = str(r.get("sample_text") or "").strip()
                    # Reject false-positive non-Chinese HUD hits (e.g., "Ping: 0", "0/0", empty labels)
                    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in stxt)
                    if not has_cjk:
                        continue
                    norm = _normalize_region_box(r)
                    if norm:
                        boxes.append(norm)

            if not boxes and data.get("has_subtitle"):
                stxt_top = str(data.get("sample_text") or "").strip()
                has_cjk_top = any("\u4e00" <= ch <= "\u9fff" for ch in stxt_top)
                y_top = float(data.get("y_top_percent") or 0.0)
                y_bot = float(data.get("y_bottom_percent") or 0.0)
                if has_cjk_top and 0.05 <= y_top < y_bot <= 0.98:
                    norm = _normalize_region_box({
                        "x_percent": 0.04,
                        "y_top_percent": y_top,
                        "y_bottom_percent": y_bot,
                        "width_percent": 0.92,
                        "sample_text": stxt_top,
                        "confidence": data.get("confidence", 0.85),
                    })
                    if norm:
                        boxes.append(norm)

            if mark_gemini_pair_success is not None:
                mark_gemini_pair_success(key, model_name)

            if not boxes:
                return {"detected": False, "source": "gemini_vision_ocr", "mask_boxes": [], "confidence": float(data.get("confidence") or 0.85)}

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


def _detect_with_easyocr(frames: List[Path], *, preserve_tight_width: bool = False) -> Optional[Dict[str, Any]]:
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
                txt_s = str(txt or "").strip()
                if c_val < 0.35 or not txt_s:
                    continue
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                x1 = max(0.0, min(xs) / float(w))
                y1 = max(0.0, min(ys) / float(h))
                x2 = min(1.0, max(xs) / float(w))
                y2 = min(1.0, max(ys) / float(h))
                if (x2 - x1) < 0.04 or (y2 - y1) < 0.015:
                    continue
                # In lower/middle video bands (where subtitles sit), require CJK so game HUD ("Ping: 0", "0/0") is ignored
                yc = (y1 + y2) / 2.0
                if yc >= 0.33 and not any("\u4e00" <= ch <= "\u9fff" for ch in txt_s):
                    continue
                if yc < 0.68 and is_editor_note_text(txt_s):
                    continue
                hits.append((f_idx, x1, y1, x2, y2, txt_s, c_val))
        except Exception:
            continue

    if not hits:
        return {"detected": False, "source": "easyocr_none_found", "mask_boxes": []}

    # Cluster into vertical bands: protect mid-screen visual zone (< 0.60) from being labeled bottom_sub
    bands: Dict[str, List[Tuple[int, float, float, float, float, str, float]]] = {}
    for item in hits:
        _f, hx1, hy1, hx2, hy2, _txt, _c = item
        hw = hx2 - hx1
        hh = hy2 - hy1
        yc = (hy1 + hy2) / 2.0
        if hw < 0.24 and hh < 0.16 and ((hy1 <= 0.25 and (hx1 <= 0.18 or hx2 >= 0.82 or hw < 0.20)) or (hy2 >= 0.85 and (hx1 <= 0.18 or hx2 >= 0.82))):
            bkey = "watermark"
        else:
            bkey = "top_title" if yc < 0.33 else ("mid_text" if yc < MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT else "bottom_sub")
        bands.setdefault(bkey, []).append(item)

    min_frames = 2 if len(frames[:4]) >= 2 else 1
    boxes: List[Dict[str, Any]] = []
    for bkey, cluster in bands.items():
        frame_ids = {h[0] for h in cluster}
        max_conf = max(h[6] for h in cluster)
        if len(frame_ids) < min_frames and max_conf < 0.78:
            continue
        norm: Optional[Dict[str, Any]] = None
        if preserve_tight_width and bkey in ("bottom_sub", "mid_text"):
            raw_hits = [(h[1], h[2], h[3], h[4], h[5], h[6]) for h in cluster]
            norm = _cluster_and_build_tight_box(raw_hits, region=bkey)
        if norm is None:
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
        return {"detected": False, "source": "easyocr_none_found", "mask_boxes": []}
    return _summarize_boxes_result(boxes, "easyocr", preserve_tight_width=preserve_tight_width)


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
        from PIL import Image, ImageStat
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
    max_probes: int = 48,
) -> List[Tuple[float, float, float]]:
    """Build (probe_time_sec, window_start_sec, window_end_sec) tuples, slicing long segments at cut cadence."""
    dur = max(0.5, float(duration_sec or 0.0))
    probes: List[Tuple[float, float, float]] = []

    valid_segs = [
        s for s in (segments or [])
        if isinstance(s, dict) and int(s.get("end_ms") or 0) > int(s.get("start_ms") or 0)
    ]
    if valid_segs:
        # Scale probe budget cleanly with segment count & duration so long (10-15m) videos stay segment-locked
        eff_max_probes = (
            min(360, max(int(max_probes or 48), int(math.ceil(len(valid_segs) * 1.5)), int(round(dur / 2.2))))
            if int(max_probes or 48) == 48
            else max(1, int(max_probes))
        )
        raw_windows: List[Tuple[float, float]] = []
        for seg in valid_segs:
            s_sec = max(0.0, (int(seg.get("start_ms") or 0) / 1000.0) - 0.05)
            e_sec = min(dur, (int(seg.get("end_ms") or 0) / 1000.0) + 0.05)
            if e_sec <= s_sec + 0.08:
                continue
            span = e_sec - s_sec
            # Subdivide long segments ONLY when total window budget stays well under eff_max_probes; otherwise 1 probe per speech segment
            can_subdivide = len(valid_segs) * 2 <= eff_max_probes
            if span > 1.5 and can_subdivide:
                n_sub = max(2, min(5, int(math.ceil(span / 1.35))))
                sub_len = span / float(n_sub)
                for k in range(n_sub):
                    ws = s_sec + k * sub_len
                    we = e_sec if k == (n_sub - 1) else (s_sec + (k + 1) * sub_len)
                    raw_windows.append((ws, we))
            else:
                raw_windows.append((s_sec, e_sec))

        # Close tiny unprobed speech pauses (<= 0.45s) while leaving genuine longer pauses (> 0.45s) separate
        for idx in range(len(raw_windows) - 1):
            ps, pe = raw_windows[idx]
            ns, ne = raw_windows[idx + 1]
            if 0.0 < (ns - pe) <= 0.45:
                mid = (pe + ns) * 0.5
                raw_windows[idx] = (ps, mid)
                raw_windows[idx + 1] = (mid, ne)

        step = max(1, math.ceil(len(raw_windows) / float(eff_max_probes)))
        for idx in range(0, len(raw_windows), step):
            group = raw_windows[idx:idx + step]
            # Never merge across silent pauses > 0.65s inside one step bucket
            sub_chunk: List[Tuple[float, float]] = [group[0]]
            for nxt_w in group[1:]:
                if (nxt_w[0] - sub_chunk[-1][1]) > 0.65:
                    ws, we = sub_chunk[0][0], sub_chunk[-1][1]
                    mid_t = max(0.05, min(dur - 0.05, (ws + we) / 2.0))
                    probes.append((mid_t, ws, we))
                    sub_chunk = [nxt_w]
                else:
                    sub_chunk.append(nxt_w)
            ws, we = sub_chunk[0][0], sub_chunk[-1][1]
            mid_t = max(0.05, min(dur - 0.05, (ws + we) / 2.0))
            probes.append((mid_t, ws, we))
        if probes:
            return probes

    # Fallback when segments absent: dense uniform grid (~0.8-1.2s slices)
    n_probes = max(3, min(48, int(round(dur / 1.0))))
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
    anchor_box: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Detect tight bounding box of active subtitle text inside a horizontal strip crop [strip_y0..strip_y1]."""
    sh, sw = strip_rgb.shape[:2]
    if sh < 16 or sw < 32:
        return None

    if use_easyocr:
        try:
            reader = _get_easyocr_reader()
            try:
                results = reader.readtext(strip_rgb, detail=1, paragraph=False, text_threshold=0.55, low_text=0.30)
            except TypeError:
                results = reader.readtext(strip_rgb, detail=1, paragraph=False)
            if anchor_box:
                anchor_yc = float(anchor_box.get("y_percent") or 0.72) + float(anchor_box.get("height_percent") or 0.08) * 0.5
                anchor_h = max(0.04, float(anchor_box.get("height_percent") or 0.08))
                anchor_sample = str(anchor_box.get("sample_text") or "")
                require_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in anchor_sample) or not anchor_sample
            else:
                anchor_yc = 0.76
                anchor_h = 0.08
                require_cjk = True
            valid_hits: List[Tuple[float, float, float, float, str, float]] = []
            for box, txt, conf in (results or []):
                c_val = float(conf or 0.0)
                t_clean = str(txt or "").strip()
                if not t_clean:
                    continue
                xs = [pt[0] for pt in box]
                ys = [pt[1] for pt in box]
                x1 = max(0.0, min(xs) / float(sw))
                x2 = min(1.0, max(xs) / float(sw))
                y1_loc = max(0.0, min(ys) / float(sh))
                y2_loc = min(1.0, max(ys) / float(sh))
                y1_full = strip_y0 + y1_loc * (strip_y1 - strip_y0)
                y2_full = strip_y0 + y2_loc * (strip_y1 - strip_y0)
                bw = x2 - x1
                bh = y2_full - y1_full
                yc = (y1_full + y2_full) * 0.5
                # Reject tall vertical edge noise (e.g. scissors, rulers, bottle seams)
                if bh > 0.14 and bw < bh * 1.15:
                    continue
                if _is_corner_disclaimer_box(x1, y1_full, x2, y2_full, t_clean):
                    continue
                # Reject tiny/narrow phone & app UI button labels sitting well outside active subtitle baseline
                if anchor_box and (
                    (bh < max(0.025, anchor_h * 0.45) and abs(yc - anchor_yc) > max(0.05, anchor_h * 0.65))
                    or (bw < 0.11 and abs(yc - anchor_yc) > max(0.075, anchor_h * 0.85))
                ):
                    continue
                cjk_count = sum(1 for ch in t_clean if "\u4e00" <= ch <= "\u9fff")
                has_cjk = cjk_count > 0
                non_ws = [ch for ch in t_clean if not ch.isspace()]
                cjk_ratio = cjk_count / float(max(1, len(non_ws)))
                # Reject short non-CJK product-label artifacts ('C', '1', '|') and brand prints ('OPPO', 'HONOR', 'BALENCIAGA')
                if not has_cjk and len(t_clean) <= 2:
                    continue
                if not has_cjk and require_cjk:
                    # Allow pure English/digit line ONLY if wide and directly on subtitle row (e.g. "T OSMO POCKET3")
                    if not (c_val >= 0.45 and bw >= 0.24 and abs(yc - anchor_yc) <= 0.045):
                        continue
                on_anchor_row = bool(anchor_box) and abs(yc - anchor_yc) <= max(0.048, anchor_h * 0.70)
                if has_cjk and c_val < 0.15 and cjk_count < 2:
                    continue
                # Mixed model/brand + Chinese subtitle on active anchor row (e.g. "Vivo Y500的简易模式") has low CJK ratio
                if has_cjk and c_val < 0.22 and cjk_ratio < 0.5 and not (on_anchor_row and bw >= 0.18 and cjk_count >= 2):
                    continue
                band_tol = 0.042 if c_val < 0.25 else 0.14
                if has_cjk and bw >= 0.08 and bw >= bh * 1.10 and abs(yc - anchor_yc) <= band_tol:
                    pass  # Accept CRNN low/zero-conf ONLY when CRAFT localized clean CJK tightly on the active subtitle anchor row
                elif has_cjk and c_val >= 0.22 and bw >= 0.06 and abs(yc - anchor_yc) <= 0.14:
                    pass
                elif c_val >= 0.32 and (not has_cjk or abs(yc - anchor_yc) <= 0.16):
                    pass
                else:
                    continue
                cand = {
                    "x_percent": x1,
                    "y_percent": y1_full,
                    "width_percent": max(0.02, bw),
                    "height_percent": max(0.015, bh),
                    "region": "bottom_sub",
                }
                if _is_corner_watermark(cand):
                    continue
                valid_hits.append((x1, y1_full, x2, y2_full, t_clean, c_val))
            if valid_hits:
                cjk_only = [h for h in valid_hits if any("\u4e00" <= ch <= "\u9fff" for ch in h[4])]
                return _cluster_and_build_tight_box(cjk_only or valid_hits, region="bottom_sub")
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
    """Merge consecutive timed subtitle boxes ONLY when geometry & line count stay tightly matched, and eliminate overlap."""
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
        same_lines = int(prev.get("line_count") or 1) == int(cur.get("line_count") or 1)
        if gap <= 0.40 and same_lines and dx <= 0.035 and dy <= 0.020 and dw <= 0.060 and dh <= 0.020:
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
            # Clamp boundary overlap AND bridge tiny transition gaps (<= 0.35s) at same Y row so cuts don't flicker OFF
            nxt = dict(cur)
            if float(cur["start_sec"]) < float(prev["end_sec"]):
                mid = round((float(prev["end_sec"]) + float(cur["start_sec"])) / 2.0, 2)
                prev["end_sec"] = mid
                nxt["start_sec"] = mid
            elif 0.0 < gap <= 0.35 and abs(float(cur["y_percent"]) - float(prev["y_percent"])) <= 0.05:
                mid = round((float(prev["end_sec"]) + float(cur["start_sec"])) / 2.0, 2)
                prev["end_sec"] = mid
                nxt["start_sec"] = mid
            if float(nxt["end_sec"]) > float(nxt["start_sec"]) + 0.05:
                merged.append(nxt)
    return merged


def _percentile_sorted(vals: List[float], pct: float) -> float:
    """Compute linear-interpolated percentile on non-empty float list."""
    if not vals:
        return 0.0
    s = sorted(float(v) for v in vals)
    if len(s) == 1:
        return s[0]
    pos = max(0.0, min(1.0, pct)) * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def _estimate_char_width_pct(tracks: List[Dict[str, Any]], default_w: float = 0.036) -> float:
    """Estimate normalized width per source CJK character from high-confidence 1-line OCR hits."""
    ratios: List[float] = []
    for t in tracks or []:
        if int(t.get("line_count") or 1) > 1 or float(t.get("confidence") or 0.0) < 0.42:
            continue
        txt = "".join(str(t.get("sample_text") or "").split())
        cjk_n = sum(1 for ch in txt if "\u4e00" <= ch <= "\u9fff")
        if cjk_n < 3:
            continue
        bw = float(t.get("width_percent") or 0.0)
        if 0.06 <= bw <= 0.92:
            ratios.append(bw / float(max(cjk_n, int(round(len(txt) * 0.85)))))
    if len(ratios) >= 2:
        return max(0.028, min(0.048, _percentile_sorted(ratios, 0.70)))
    return default_w


def _stabilize_hybrid_anchor_tracks(
    tracks: List[Dict[str, Any]],
    *,
    duration_sec: float,
    max_sub_height: float = 0.09,
    anchor_box: Optional[Dict[str, Any]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
    char_width_pct: Optional[float] = None,
    src_w: int = 0,
    src_h: int = 0,
) -> List[Dict[str, Any]]:
    """Hybrid Anchor-Lock stabilizer: lock top & bottom CJK bounds, adapt height cap to source aspect ratio, insure continuous lines."""
    if not tracks:
        return []
    ordered = _merge_adjacent_dynamic_tracks(tracks)
    dur = max(1.0, float(duration_sec or 0.0))
    detected_span = sum(max(0.0, float(t["end_sec"]) - float(t["start_sec"])) for t in ordered)
    is_continuous_sub = (len(ordered) >= 4 or len(tracks) >= 4) and (detected_span >= 4.0 or (detected_span / dur) >= 0.30)
    if not is_continuous_sub:
        return ordered

    valid_segs: List[Tuple[float, float, int, int]] = []
    for s in (segments or []):
        if not isinstance(s, dict):
            continue
        sm = int(s.get("start_ms") or 0)
        em = int(s.get("end_ms") or 0)
        if em <= sm + 120:
            continue
        orig = str(s.get("original_text") or s.get("zh_text") or "").strip()
        non_ws = "".join(orig.split())
        cjk_n = sum(1 for ch in non_ws if "\u4e00" <= ch <= "\u9fff")
        valid_segs.append((max(0.0, sm / 1000.0), min(dur, em / 1000.0), len(non_ws), cjk_n))

    def _has_speech_in(a_sec: float, b_sec: float) -> bool:
        if not valid_segs:
            return True
        if b_sec <= a_sec + 0.05:
            return False
        for ss, ee, _n, _cn in valid_segs:
            ov = min(b_sec, ee) - max(a_sec, ss)
            if ov >= 0.18:
                return True
        return False

    def _max_chars_in(a_sec: float, b_sec: float) -> Tuple[int, int]:
        best_len, best_cjk = 0, 0
        for ss, ee, n_ch, cjk_ch in valid_segs:
            if min(b_sec, ee) - max(a_sec, ss) >= 0.12:
                if n_ch > best_len:
                    best_len = n_ch
                if cjk_ch > best_cjk:
                    best_cjk = cjk_ch
        return best_len, best_cjk

    eff_char_w = float(char_width_pct or _estimate_char_width_pct(tracks))
    eff_cap_h = _effective_single_line_max_height(max_sub_height, src_w=src_w, src_h=src_h)

    # 1. Compute 1-line anchor top AND bottom bounds across reliable CJK single-line hits
    raw_single = [t for t in tracks if int(t.get("line_count") or 1) <= 1] or tracks
    reliable_cjk_single = [
        t for t in raw_single
        if float(t.get("confidence") or 0.0) >= 0.25
        and _box_y_center(t) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
        and (any("\u4e00" <= ch <= "\u9fff" for ch in str(t.get("sample_text") or "")) or not str(t.get("sample_text") or "").strip())
    ]
    reliable_single = reliable_cjk_single or [
        t for t in raw_single if float(t.get("confidence") or 0.0) >= 0.25 and _box_y_center(t) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
    ] or [t for t in raw_single if float(t.get("confidence") or 0.0) >= 0.25]
    single_hits = reliable_single or ([t for t in ordered if int(t.get("line_count") or 1) <= 1] or ordered)
    y1s = [float(t["y_percent"]) for t in single_hits]
    y2s = [float(t["y_percent"]) + float(t["height_percent"]) for t in single_hits]
    hs = [float(t["height_percent"]) for t in single_hits]
    x1s = [float(t["x_percent"]) for t in single_hits]
    x2s = [float(t["x_percent"]) + float(t["width_percent"]) for t in single_hits]
    cxs = [(float(t["x_percent"]) + float(t["width_percent"]) * 0.5) for t in single_hits]

    measured_p80_h = _percentile_sorted(hs, 0.80)
    # Allow verified taller CJK single-line glyphs (common on 16:9 videos) without bloating slim portrait boxes
    if int(src_w or 0) > int(src_h or 0) > 0:
        smart_cap_h = max(eff_cap_h, min(0.145, measured_p80_h + 0.008))
    elif len(reliable_cjk_single) >= 2 and measured_p80_h > 0.078:
        smart_cap_h = min(0.125, measured_p80_h + 0.006)
    else:
        smart_cap_h = min(eff_cap_h, max(0.072, measured_p80_h + 0.004))

    anc_y1 = max(0.45, _percentile_sorted(y1s, 0.25))
    anc_y2 = min(0.97, _percentile_sorted(y2s, 0.85))
    anc_span = max(0.056, anc_y2 - anc_y1)
    anc_h = max(0.056, min(smart_cap_h, anc_span + 0.002))
    # Preserve bottom descender coverage if anc_h is clamped smaller than anc_span
    if anc_h < anc_span:
        anc_y = max(0.45, anc_y2 - anc_h)
    else:
        anc_y = anc_y1
    if anc_y + anc_h > 0.97:
        anc_y = max(0.45, 0.97 - anc_h)

    anc_cx = _percentile_sorted(cxs, 0.50) if cxs else 0.50
    if abs(anc_cx - 0.50) <= 0.06:
        anc_cx = 0.50
    anc_x1 = max(0.08, _percentile_sorted(x1s, 0.35) - 0.022)
    anc_x2 = min(0.92, _percentile_sorted(x2s, 0.65) + 0.022)
    if (anc_x2 - anc_x1) < 0.44 and abs(((anc_x1 + anc_x2) * 0.5) - 0.5) <= 0.12:
        anc_x1 = min(anc_x1, 0.28)
        anc_x2 = max(anc_x2, 0.72)
    anc_w = max(0.32, min(0.78, anc_x2 - anc_x1))

    # 2. Hug each 1-line hit cleanly, locking BOTH top & bottom bounds instead of shifting up & chopping bottoms
    padded: List[Dict[str, Any]] = []
    for t in ordered:
        nt = dict(t)
        lc = int(nt.get("line_count") or 1)
        x = float(nt["x_percent"])
        y = float(nt["y_percent"])
        w = float(nt["width_percent"])
        h = float(nt["height_percent"])
        conf_v = float(nt.get("confidence") or 0.0)
        samp_txt = str(nt.get("sample_text") or "")
        has_cjk_samp = any("\u4e00" <= ch <= "\u9fff" for ch in samp_txt)
        ws_t = float(nt.get("start_sec") or 0.0)
        we_t = float(nt.get("end_sec") or (ws_t + 0.5))
        if lc <= 1:
            seg_chars, seg_cjk = _max_chars_in(ws_t, we_t) if valid_segs else (0, 0)
            samp_non_ws = len("".join(samp_txt.split()))
            eff_chars = max(seg_chars, samp_non_ws) if seg_cjk > 0 or has_cjk_samp else seg_chars
            # Snap non-CJK/low-conf or narrow off-row UI chips (e.g. phone logos, '切换中' at y=0.68) back onto true CJK subtitle baseline
            off_row_outlier = (
                (abs(y - anc_y) > 0.030 and conf_v < 0.28)
                or (abs((y + h * 0.5) - (anc_y + anc_h * 0.5)) > 0.085 and (not has_cjk_samp or w < 0.18))
            )
            if off_row_outlier:
                nx, ny, nw, nh = anc_x1, anc_y, anc_w, anc_h
            else:
                nx = max(0.03, x - 0.024)
                nx2 = min(0.97, x + w + 0.024)
                if (nx2 - nx) < 0.44 and conf_v < 0.30 and abs(y - anc_y) <= 0.06:
                    nx = min(nx, 0.28)
                    nx2 = max(nx2, 0.72)
                nw = min(1.0 - nx, nx2 - nx)
                t_y1 = y
                t_y2 = y + h
                if abs(y - anc_y) <= 0.040 or abs(t_y2 - (anc_y + anc_h)) <= 0.040:
                    u_y1 = min(t_y1, anc_y)
                    u_y2 = max(t_y2, anc_y + anc_h)
                else:
                    u_y1 = t_y1
                    u_y2 = t_y2 + 0.004
                nh = max(0.056, min(smart_cap_h, u_y2 - u_y1))
                ny = max(0.45, u_y2 - nh) if (u_y2 - u_y1) > nh else u_y1
            if eff_chars >= 4 and (seg_cjk >= 2 or valid_segs):
                min_phys_w = min(0.90, max(0.18, eff_chars * eff_char_w + 0.058))
                if nw < min_phys_w:
                    box_cx = nx + nw * 0.5
                    # Blend toward video subtitle center axis if one end was clipped off by bottle/hand occlusion
                    use_cx = anc_cx if abs(box_cx - anc_cx) <= 0.14 else box_cx
                    nx = max(0.03, min(nx, use_cx - min_phys_w * 0.5))
                    nx2 = min(0.97, max(nx + nw, use_cx + min_phys_w * 0.5))
                    nw = min(0.94, min(1.0 - nx, nx2 - nx))
            nt["x_percent"] = round(nx, 3)
            nt["y_percent"] = round(ny, 3)
            nt["width_percent"] = round(nw, 3)
            nt["height_percent"] = round(min(1.0 - ny, nh), 3)
        padded.append(nt)

    # 3. Extend subtle intro/tail boundaries only when dialogue overlaps edge
    if padded[0]["start_sec"] > 0.0 and padded[0]["start_sec"] <= 1.2:
        if not valid_segs or _has_speech_in(0.0, float(padded[0]["start_sec"])):
            padded[0]["start_sec"] = 0.0
    if dur - padded[-1]["end_sec"] <= 1.5 and padded[-1]["end_sec"] < dur:
        if not valid_segs or _has_speech_in(float(padded[-1]["end_sec"]), dur):
            padded[-1]["end_sec"] = round(dur, 2)

    # 4. Bridge white-on-white / bright-tape blind gaps (< 3.5s) ONLY during active dialogue windows (never mask silent pauses!)
    bridged: List[Dict[str, Any]] = []
    for idx, cur in enumerate(padded):
        if bridged:
            prev = bridged[-1]
            gap = float(cur["start_sec"]) - float(prev["end_sec"])
            if 0.0 < gap < 3.5 and _has_speech_in(float(prev["end_sec"]), float(cur["start_sec"])):
                px1 = float(prev["x_percent"])
                px2 = px1 + float(prev["width_percent"])
                cx1 = float(cur["x_percent"])
                cx2 = cx1 + float(cur["width_percent"])
                bx1 = round(max(0.04, min(anc_x1, px1 if int(prev.get("line_count") or 1) == 1 else anc_x1, cx1 if int(cur.get("line_count") or 1) == 1 else anc_x1)), 3)
                bx2 = round(min(0.96, max(anc_x2, px2 if int(prev.get("line_count") or 1) == 1 else anc_x2, cx2 if int(cur.get("line_count") or 1) == 1 else anc_x2)), 3)
                bw = round(max(anc_w, min(0.88, bx2 - bx1)), 3)
                bridged.append({
                    "start_sec": round(float(prev["end_sec"]), 2),
                    "end_sec": round(float(cur["start_sec"]), 2),
                    "x_percent": bx1,
                    "y_percent": round(anc_y, 3),
                    "width_percent": bw,
                    "height_percent": round(anc_h, 3),
                    "region": "bottom_sub",
                    "line_count": 1,
                    "sample_text": str((anchor_box or {}).get("sample_text") or prev.get("sample_text") or "")[:40],
                    "confidence": 0.75,
                    "anchor_bridged": True,
                })
        bridged.append(cur)

    # 4B. Dialogue-segment insurance: if video has continuous CJK subtitles and an active dialogue segment was missed by OCR,
    # synthesize a slim segment-timed cover box from anc_y/anc_h + transcript length so zero sentences go uncovered!
    if valid_segs and is_continuous_sub:
        segs_with_cjk = sum(1 for _s, _e, _n, cn in valid_segs if cn >= 1)
        tracks_with_cjk = sum(
            1 for t in ordered
            if any("\u4e00" <= ch <= "\u9fff" for ch in str(t.get("sample_text") or ""))
        )
        continuous_cjk = (segs_with_cjk >= max(2, len(valid_segs) // 3)) or (tracks_with_cjk >= max(3, len(ordered) // 2))
        if continuous_cjk:
            insured_additions: List[Dict[str, Any]] = []
            for ss, ee, n_ch, cjk_ch in valid_segs:
                if (ee - ss) < 0.35 or (cjk_ch == 0 and n_ch > 0):
                    continue
                covered_time = sum(
                    max(0.0, min(ee, float(b["end_sec"])) - max(ss, float(b["start_sec"])))
                    for b in bridged
                )
                if covered_time >= (ee - ss) * 0.65:
                    continue
                # Find uncovered sub-intervals >= 0.35s inside [ss, ee]
                overlapping = sorted(
                    (max(ss, float(b["start_sec"])), min(ee, float(b["end_sec"])))
                    for b in bridged
                    if float(b["end_sec"]) > ss and float(b["start_sec"]) < ee
                )
                cursor = ss
                missing_spans: List[Tuple[float, float]] = []
                for os_t, oe_t in overlapping:
                    if os_t > cursor + 0.35:
                        missing_spans.append((cursor, os_t))
                    cursor = max(cursor, oe_t)
                if ee > cursor + 0.35:
                    missing_spans.append((cursor, ee))
                if missing_spans:
                    ins_w = max(anc_w, min(0.88, max(0.32, n_ch * eff_char_w + 0.058))) if n_ch >= 2 else anc_w
                    ins_x1 = round(max(0.04, min(0.96 - ins_w, anc_cx - ins_w * 0.5)), 3)
                    for ms_t, me_t in missing_spans:
                        insured_additions.append({
                            "start_sec": round(ms_t, 2),
                            "end_sec": round(me_t, 2),
                            "x_percent": ins_x1,
                            "y_percent": round(anc_y, 3),
                            "width_percent": round(ins_w, 3),
                            "height_percent": round(anc_h, 3),
                            "region": "bottom_sub",
                            "line_count": 1,
                            "sample_text": str((anchor_box or {}).get("sample_text") or "")[:40],
                            "confidence": 0.72,
                            "segment_insured": True,
                        })
            if insured_additions:
                bridged.extend(insured_additions)
                bridged.sort(key=lambda t: (float(t.get("start_sec") or 0.0), float(t.get("end_sec") or 0.0)))
                bridged = _merge_adjacent_dynamic_tracks(bridged)

    # 5. Smooth adjacent 1-line bands with similar Y & moderate width delta so frosted box glides cleanly without micro-jitter
    smoothed: List[Dict[str, Any]] = [dict(bridged[0])]
    for cur in bridged[1:]:
        prev = smoothed[-1]
        gap = float(cur["start_sec"]) - float(prev["end_sec"])
        same_lines = int(prev.get("line_count") or 1) == int(cur.get("line_count") or 1)
        dy = abs(float(cur["y_percent"]) - float(prev["y_percent"]))
        dw = abs(float(cur["width_percent"]) - float(prev["width_percent"]))
        if same_lines and int(cur.get("line_count") or 1) <= 1 and gap <= 0.10 and dy <= 0.015 and dw <= 0.06:
            x1 = min(float(prev["x_percent"]), float(cur["x_percent"]))
            y1 = min(float(prev["y_percent"]), float(cur["y_percent"]))
            y2 = max(float(prev["y_percent"]) + float(prev["height_percent"]), float(cur["y_percent"]) + float(cur["height_percent"]))
            x2 = max(float(prev["x_percent"]) + float(prev["width_percent"]), float(cur["x_percent"]) + float(cur["width_percent"]))
            prev["end_sec"] = round(max(float(prev["end_sec"]), float(cur["end_sec"])), 2)
            prev["x_percent"] = round(x1, 3)
            prev["y_percent"] = round(y1, 3)
            prev["width_percent"] = round(min(1.0 - x1, x2 - x1), 3)
            prev["height_percent"] = round(min(smart_cap_h, max(float(prev["height_percent"]), float(cur["height_percent"]), y2 - y1)), 3)
        else:
            smoothed.append(dict(cur))
    return smoothed


def _track_dynamic_subtitles(
    video_path: str,
    *,
    duration_sec: float,
    anchor_box: Dict[str, Any],
    segments: Optional[List[Dict[str, Any]]] = None,
    use_easyocr: bool = True,
    max_sub_height_percent: float = 0.09,
    src_w: int = 0,
    src_h: int = 0,
) -> List[Dict[str, Any]]:
    """Track subtitle appearance & tight 1..3-line geometry over time ('cắt theo khung chữ, hết câu dài về 1 dòng')."""
    probes = _build_temporal_probes(duration_sec, segments=segments)
    if not probes:
        return []
    probe_max_w = 960 if (int(src_w or 0) > int(src_h or 0) > 0) else 640
    frames_map = _read_frames_at_timestamps(video_path, [p[0] for p in probes], max_width=probe_max_w)
    if not frames_map:
        return []
    if (not src_w or not src_h) and frames_map:
        sample_arr = next(iter(frames_map.values()))
        if hasattr(sample_arr, "shape") and len(sample_arr.shape) >= 2:
            src_h, src_w = int(sample_arr.shape[0]), int(sample_arr.shape[1])

    ay = float(anchor_box.get("y_percent") or 0.72)
    ah = float(anchor_box.get("height_percent") or 0.08)
    strip_y0 = max(0.45, min(ay - 0.14, 0.56))
    strip_y1 = min(0.98, max(ay + ah + 0.08, 0.92))
    # Ensure strip height stays under ~52% of frame height so strip crops stay distinct on compact 360p inputs
    if (strip_y1 - strip_y0) > 0.48:
        strip_y0 = max(0.45, strip_y1 - 0.48)

    prev_sig = None
    prev_det: Optional[Dict[str, Any]] = None
    tracks: List[Dict[str, Any]] = []
    missed_windows: List[Tuple[Tuple[float, ...], float, float]] = []
    dur_safe = max(0.5, float(duration_sec or 1.0))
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

        # Fast pixel-diff skip ONLY within short static windows (<= 1.2s) so changing subtitle lines always re-detect
        det: Optional[Dict[str, Any]] = None
        cur_sig = None
        try:
            import cv2
            import numpy as np
            cur_sig = cv2.resize(cv2.cvtColor(strip_rgb, cv2.COLOR_RGB2GRAY), (96, 40), interpolation=cv2.INTER_AREA)
            if prev_sig is not None and (we - ws) <= 1.2 and float(np.mean(cv2.absdiff(prev_sig, cur_sig))) < 1.3:
                det = dict(prev_det) if prev_det is not None else None
            else:
                det = _detect_sub_in_strip_numpy(
                    strip_rgb, strip_y0, strip_y1, use_easyocr=use_easyocr, anchor_box=anchor_box
                )
        except Exception:
            det = _detect_sub_in_strip_numpy(
                strip_rgb, strip_y0, strip_y1, use_easyocr=use_easyocr, anchor_box=anchor_box
            )

        if cur_sig is not None:
            prev_sig = cur_sig
            prev_det = dict(det) if det is not None else None

        if det is not None:
            tracks.append({
                "start_sec": round(ws, 2),
                "end_sec": round(we, 2),
                **det,
            })
        elif (we - ws) >= 0.55:
            alt_ts = (
                round(max(0.05, min(dur_safe - 0.05, ws + (we - ws) * 0.28)), 3),
                round(max(0.05, min(dur_safe - 0.05, ws + (we - ws) * 0.72)), 3),
            )
            missed_windows.append((alt_ts, ws, we))

    # Rescue missed fade/transition windows using batched 30% & 72% probe points
    if missed_windows:
        all_alt_ts = [t for alt_ts, _, _ in missed_windows for t in alt_ts]
        alt_frames = _read_frames_at_timestamps(video_path, all_alt_ts, max_width=probe_max_w)
        for alt_ts, ws, we in missed_windows:
            det_alt: Optional[Dict[str, Any]] = None
            for alt_t in alt_ts:
                rgb = alt_frames.get(alt_t)
                if rgb is None:
                    continue
                fh, _fw = rgb.shape[:2]
                py0 = max(0, int(fh * strip_y0))
                py1 = min(fh, int(fh * strip_y1))
                if py1 - py0 < 16:
                    continue
                det_alt = _detect_sub_in_strip_numpy(
                    rgb[py0:py1, :], strip_y0, strip_y1, use_easyocr=use_easyocr, anchor_box=anchor_box
                )
                if det_alt is not None:
                    break
            if det_alt is not None:
                tracks.append({
                    "start_sec": round(ws, 2),
                    "end_sec": round(we, 2),
                    **det_alt,
                })
    raw_merged = _merge_adjacent_dynamic_tracks(tracks)
    char_w = _estimate_char_width_pct(tracks)
    return _stabilize_hybrid_anchor_tracks(
        raw_merged,
        duration_sec=duration_sec,
        max_sub_height=max_sub_height_percent,
        anchor_box=anchor_box,
        segments=segments,
        char_width_pct=char_w,
        src_w=src_w,
        src_h=src_h,
    )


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
    src_w: int = 0,
    src_h: int = 0,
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
    if not src_w or not src_h:
        src_w, src_h = _probe_video_dimensions(video_path, frames)

    eng = (ocr_engine or "auto").strip().lower()
    tmode = (tracking_mode or "static_sub_only").strip().lower()
    if tmode not in ("auto", "dynamic_sub_only", "static_sub_only", "all_text"):
        tmode = "static_sub_only"

    discovery: Optional[Dict[str, Any]] = None
    gemini_saw_clean = False
    is_dynamic_tight = (tmode == "dynamic_sub_only")
    if eng == "easyocr" and use_easyocr:
        discovery = _detect_with_easyocr(frames, preserve_tight_width=is_dynamic_tight)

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
                        and not is_editor_note_text(str(b.get("sample_text") or ""))
                        and _box_y_center(b) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
                    ]
                    if not usable:
                        gemini_saw_clean = True
                        continue
                discovery = gem
                break
            elif gem is not None:
                gemini_saw_clean = True

    if discovery is None and eng != "easyocr" and use_easyocr:
        easy_res = _detect_with_easyocr(frames, preserve_tight_width=is_dynamic_tight)
        if easy_res is not None:
            discovery = easy_res

    # Do NOT fall back to blind OpenCV/Pillow pixel heuristics if Gemini Vision or EasyOCR already confirmed no Chinese subtitles
    if discovery is None and gemini_saw_clean:
        discovery = {"detected": False, "source": "no_chinese_sub_detected", "mask_boxes": []}

    if discovery is None:
        discovery = _detect_with_opencv_heuristic(frames)
    if discovery is None:
        discovery = _detect_with_pillow_heuristic(frames)

    if not discovery or not discovery.get("detected"):
        sample_meta = _extract_ocr_sample_frames(
            video_path,
            work_dir,
            duration_sec=float(duration_sec or 0.0),
            dynamic_tracks=[],
            summary_boxes=[],
            ffmpeg_exe=ffmpeg_exe,
            fallback_frames=frames,
        )
        return {
            "detected": False,
            "source": (discovery or {}).get("source") or "none_found",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": 0,
            "ocr_sample_frames": sample_meta,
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

    # In subtitle-only modes, keep ONLY lower spoken dialogue subtitles (protect mid-screen visual action & notes < 0.60)
    if tmode in ("dynamic_sub_only", "static_sub_only") and raw_boxes:
        horiz_boxes = [
            b for b in raw_boxes
            if not _is_vertical_or_decorative_box(b)
            and not is_editor_note_text(str(b.get("sample_text") or ""))
        ]
        raw_boxes = [
            b for b in horiz_boxes
            if _box_y_center(b) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT
        ]

    if not raw_boxes:
        sample_meta = _extract_ocr_sample_frames(
            video_path,
            work_dir,
            duration_sec=float(duration_sec or 0.0),
            dynamic_tracks=[],
            summary_boxes=[],
            ffmpeg_exe=ffmpeg_exe,
            fallback_frames=frames,
        )
        return {
            "detected": False,
            "source": "mid_note_only_skipped" if discovery.get("mask_boxes") else (discovery.get("source") or "watermark_only"),
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": ignored_wm,
            "ocr_sample_frames": sample_meta,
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
            max_sub_height_percent=max_sub_height_percent,
            src_w=src_w,
            src_h=src_h,
        )

    # Summary boxes: adapt 1-line ceiling fairly for landscape sources; preserve 2-3 line tracks full height
    max_h = _effective_single_line_max_height(max_sub_height_percent, src_w=src_w, src_h=src_h)
    min_h = 0.032 if tmode == "dynamic_sub_only" else 0.055

    def _clamp_sub_box_height(box_in: Dict[str, Any]) -> Dict[str, Any]:
        nb = dict(box_in)
        if tmode not in ("static_sub_only", "dynamic_sub_only"):
            return nb
        by = float(nb.get("y_percent") or 0.0)
        bh = float(nb.get("height_percent") or min_h)
        line_cnt = int(nb.get("line_count") or 1)
        samp = str(nb.get("sample_text") or "")
        conf_b = float(nb.get("confidence") or 0.0)
        has_cjk_b = any("\u4e00" <= ch <= "\u9fff" for ch in samp)
        eff_cap = max_h if (tmode == "static_sub_only" or line_cnt <= 1) else 0.28
        # Never slice off real localized CJK 1-line glyphs on landscape/tall-font clips
        if tmode == "dynamic_sub_only" and line_cnt <= 1 and has_cjk_b and (conf_b >= 0.25 or int(src_w or 0) > int(src_h or 0)):
            eff_cap = max(eff_cap, min(0.145, bh))
        y_bot = min(0.99, by + bh)
        if bh > eff_cap:
            trim_bot = max(by + eff_cap, y_bot - 0.012) if y_bot > 0.91 else y_bot
            bh = eff_cap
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
        rep_tracks = [t for t in dynamic_tracks if int(t.get("line_count") or 1) <= 1] or dynamic_tracks
        rep_x1 = _percentile_sorted([float(t["x_percent"]) for t in rep_tracks], 0.20)
        rep_x2 = _percentile_sorted([float(t["x_percent"]) + float(t["width_percent"]) for t in rep_tracks], 0.80)
        rep_y1 = _percentile_sorted([float(t["y_percent"]) for t in rep_tracks], 0.25)
        rep_y2 = _percentile_sorted([float(t["y_percent"]) + float(t["height_percent"]) for t in rep_tracks], 0.80)
        rep_h_raw = max(_percentile_sorted([float(t["height_percent"]) for t in rep_tracks], 0.70), rep_y2 - rep_y1)
        rep_lc = 1 if any(int(t.get("line_count") or 1) <= 1 for t in dynamic_tracks) else max(int(t.get("line_count") or 1) for t in dynamic_tracks)
        eh = min(max(max_h, 0.135 if int(src_w or 0) > int(src_h or 0) else max_h) if rep_lc <= 1 else 0.16, max(min_h, rep_h_raw))
        summary_boxes = [{
            "x_percent": round(max(0.02, rep_x1), 3),
            "y_percent": round(max(0.0, min(1.0 - eh, rep_y1)), 3),
            "width_percent": round(min(1.0 - max(0.02, rep_x1), max(0.18, rep_x2 - rep_x1)), 3),
            "height_percent": round(min(1.0 - max(0.0, min(1.0 - eh, rep_y1)), eh), 3),
            "region": "bottom_sub",
            "line_count": rep_lc,
            "sample_text": dynamic_tracks[0].get("sample_text") or anchor_box.get("sample_text") or "",
            "confidence": round(max(float(t.get("confidence") or 0.8) for t in dynamic_tracks), 2),
        }]

    if tmode in ("dynamic_sub_only", "static_sub_only") and _is_sparse_or_note_only_detections(dynamic_tracks, summary_boxes, float(duration_sec or 0.0)):
        sample_meta = _extract_ocr_sample_frames(
            video_path,
            work_dir,
            duration_sec=float(duration_sec or 0.0),
            dynamic_tracks=[],
            summary_boxes=[],
            ffmpeg_exe=ffmpeg_exe,
            fallback_frames=frames,
        )
        return {
            "detected": False,
            "source": "note_only_skipped",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": ignored_wm,
            "tracking_mode": tmode,
            "ocr_sample_frames": sample_meta,
        }

    out = _summarize_boxes_result(
        summary_boxes,
        str(discovery.get("source") or "easyocr"),
        preserve_tight_width=(tmode == "dynamic_sub_only"),
    )
    out["anchor_box"] = dict(anchor_box)
    out["tracked_with_segments"] = bool(segments and dynamic_tracks)
    out["dynamic_mask_tracks"] = dynamic_tracks
    out["ignored_watermarks_count"] = ignored_wm
    out["tracking_mode"] = tmode
    out["ocr_sample_frames"] = _extract_ocr_sample_frames(
        video_path,
        work_dir,
        duration_sec=float(duration_sec or 0.0),
        dynamic_tracks=dynamic_tracks,
        summary_boxes=list(out.get("mask_boxes") or summary_boxes),
        ffmpeg_exe=ffmpeg_exe,
        fallback_frames=frames,
    )
    return out


def retrack_dynamic_subtitles_with_segments(
    video_path: str,
    work_dir: str,
    prior_band: Dict[str, Any],
    *,
    duration_sec: float = 0.0,
    segments: Optional[List[Dict[str, Any]]] = None,
    use_easyocr: bool = True,
    ffmpeg_exe: str = "",
    max_sub_height_percent: float = 0.09,
    src_w: int = 0,
    src_h: int = 0,
) -> Optional[Dict[str, Any]]:
    """Refine dynamic subtitle tracks 1:1 against transcribed speech segments using prior Phase-1 anchor (no extra Gemini OCR)."""
    if not video_path or not os.path.exists(video_path) or not isinstance(prior_band, dict):
        return None
    if not prior_band.get("detected") or not segments:
        return None
    prior_boxes = list(prior_band.get("mask_boxes") or [])
    anchor_box = prior_band.get("anchor_box") or (prior_boxes[0] if prior_boxes else None)
    if not isinstance(anchor_box, dict):
        return None

    if not src_w or not src_h:
        src_w, src_h = _probe_video_dimensions(video_path)

    dur_val = float(duration_sec or 0.0) or 4.0
    tracks = _track_dynamic_subtitles(
        video_path,
        duration_sec=dur_val,
        anchor_box=anchor_box,
        segments=segments,
        use_easyocr=use_easyocr,
        max_sub_height_percent=max_sub_height_percent,
        src_w=src_w,
        src_h=src_h,
    )
    if not tracks:
        return None

    max_h = _effective_single_line_max_height(max_sub_height_percent, src_w=src_w, src_h=src_h)
    min_h = 0.032
    clean_tracks: List[Dict[str, Any]] = []
    for box_in in tracks:
        nb = dict(box_in)
        by = float(nb.get("y_percent") or 0.0)
        bh = float(nb.get("height_percent") or min_h)
        line_cnt = int(nb.get("line_count") or 1)
        samp = str(nb.get("sample_text") or "")
        conf_b = float(nb.get("confidence") or 0.0)
        has_cjk_b = any("\u4e00" <= ch <= "\u9fff" for ch in samp)
        eff_cap = max_h if line_cnt <= 1 else 0.28
        if line_cnt <= 1 and has_cjk_b and (conf_b >= 0.25 or int(src_w or 0) > int(src_h or 0)):
            eff_cap = max(eff_cap, min(0.145, bh))
        y_bot = min(0.99, by + bh)
        if bh > eff_cap:
            trim_bot = max(by + eff_cap, y_bot - 0.012) if y_bot > 0.91 else y_bot
            bh = eff_cap
            by = max(0.0, trim_bot - bh)
        elif bh < min_h:
            bh = min(min_h, 1.0 - by)
        nb["y_percent"] = round(by, 3)
        nb["height_percent"] = round(bh, 3)
        clean_tracks.append(nb)

    rep_tracks = [t for t in clean_tracks if int(t.get("line_count") or 1) <= 1] or clean_tracks
    rep_x1 = _percentile_sorted([float(t["x_percent"]) for t in rep_tracks], 0.20)
    rep_x2 = _percentile_sorted([float(t["x_percent"]) + float(t["width_percent"]) for t in rep_tracks], 0.80)
    rep_y1 = _percentile_sorted([float(t["y_percent"]) for t in rep_tracks], 0.25)
    rep_y2 = _percentile_sorted([float(t["y_percent"]) + float(t["height_percent"]) for t in rep_tracks], 0.80)
    rep_h_raw = max(_percentile_sorted([float(t["height_percent"]) for t in rep_tracks], 0.70), rep_y2 - rep_y1)
    rep_lc = 1 if any(int(t.get("line_count") or 1) <= 1 for t in clean_tracks) else max(int(t.get("line_count") or 1) for t in clean_tracks)
    eh = min(max(max_h, 0.135 if int(src_w or 0) > int(src_h or 0) else max_h) if rep_lc <= 1 else 0.16, max(min_h, rep_h_raw))
    summary_boxes = [{
        "x_percent": round(max(0.02, rep_x1), 3),
        "y_percent": round(max(0.0, min(1.0 - eh, rep_y1)), 3),
        "width_percent": round(min(1.0 - max(0.02, rep_x1), max(0.18, rep_x2 - rep_x1)), 3),
        "height_percent": round(min(1.0 - max(0.0, min(1.0 - eh, rep_y1)), eh), 3),
        "region": "bottom_sub",
        "line_count": rep_lc,
        "sample_text": clean_tracks[0].get("sample_text") or anchor_box.get("sample_text") or "",
        "confidence": round(max(float(t.get("confidence") or 0.8) for t in clean_tracks), 2),
    }]

    if _is_sparse_or_note_only_detections(clean_tracks, summary_boxes, dur_val):
        return {
            "detected": False,
            "source": "note_only_skipped",
            "mask_boxes": [],
            "dynamic_mask_tracks": [],
            "ignored_watermarks_count": int(prior_band.get("ignored_watermarks_count") or 0),
            "tracking_mode": "dynamic_sub_only",
            "tracked_with_segments": True,
            "ocr_sample_frames": _extract_ocr_sample_frames(
                video_path,
                work_dir,
                duration_sec=dur_val,
                dynamic_tracks=[],
                summary_boxes=[],
                ffmpeg_exe=ffmpeg_exe or "ffmpeg",
            ),
        }

    out = _summarize_boxes_result(
        summary_boxes,
        str(prior_band.get("source") or "easyocr"),
        preserve_tight_width=True,
    )
    out["anchor_box"] = dict(anchor_box)
    out["tracked_with_segments"] = True
    out["dynamic_mask_tracks"] = clean_tracks
    out["ignored_watermarks_count"] = int(prior_band.get("ignored_watermarks_count") or 0)
    out["tracking_mode"] = "dynamic_sub_only"
    out["ocr_sample_frames"] = _extract_ocr_sample_frames(
        video_path,
        work_dir,
        duration_sec=dur_val,
        dynamic_tracks=clean_tracks,
        summary_boxes=list(out.get("mask_boxes") or summary_boxes),
        ffmpeg_exe=ffmpeg_exe or "ffmpeg",
    )
    return out


def _extract_ocr_sample_frames(
    video_path: str,
    work_dir: str,
    *,
    duration_sec: float = 0.0,
    dynamic_tracks: Optional[List[Dict[str, Any]]] = None,
    summary_boxes: Optional[List[Dict[str, Any]]] = None,
    ffmpeg_exe: str = "ffmpeg",
    fallback_frames: Optional[List[Path]] = None,
    max_samples: int = 4,
) -> List[Dict[str, Any]]:
    """Extract up to 4 representative source frames at subtitled timestamps for early UI inspection."""
    import shutil

    samples_dir = Path(work_dir) / "ocr_samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    for old in samples_dir.glob("sample_*.jpg"):
        try:
            old.unlink()
        except OSError:
            pass

    dur = max(0.0, float(duration_sec or 0.0))
    tracks = [t for t in (dynamic_tracks or []) if isinstance(t, dict)]
    boxes = [b for b in (summary_boxes or []) if isinstance(b, dict)]

    # Build (time_sec, sample_boxes, line_count, sample_text) candidates
    candidates: List[Tuple[float, List[Dict[str, Any]], int, str]] = []
    if tracks:
        ordered = sorted(tracks, key=lambda t: float(t.get("start_sec") or 0.0))

        def _track_tuple(tr: Dict[str, Any]) -> Tuple[float, List[Dict[str, Any]], int, str]:
            s_t = float(tr.get("start_sec") or 0.0)
            e_t = float(tr.get("end_sec") or (s_t + 0.5))
            mid = round(max(0.05, (s_t + e_t) * 0.5), 2)
            b_clean = {
                "x_percent": float(tr.get("x_percent") or 0.04),
                "y_percent": float(tr.get("y_percent") or 0.72),
                "width_percent": float(tr.get("width_percent") or 0.92),
                "height_percent": float(tr.get("height_percent") or 0.08),
                "region": str(tr.get("region") or "bottom_sub"),
                "line_count": int(tr.get("line_count") or 1),
                "sample_text": str(tr.get("sample_text") or ""),
            }
            return (mid, [b_clean], int(tr.get("line_count") or 1), str(tr.get("sample_text") or ""))

        def _add_candidate(cand: Tuple[float, List[Dict[str, Any]], int, str]) -> None:
            t_val = cand[0]
            if any(abs(t_val - c[0]) < 0.9 for c in candidates):
                return
            candidates.append(cand)

        one_liners = [t for t in ordered if int(t.get("line_count") or 1) <= 1]
        multi_liners = [t for t in ordered if int(t.get("line_count") or 1) >= 2]
        if one_liners:
            _add_candidate(_track_tuple(one_liners[min(len(one_liners) - 1, max(0, len(one_liners) // 4))]))
        elif ordered:
            _add_candidate(_track_tuple(ordered[0]))
        if multi_liners:
            _add_candidate(_track_tuple(multi_liners[0]))
        for frac in (0.52, 0.80, 0.15, 0.92):
            if len(candidates) >= max_samples:
                break
            idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * frac))))
            _add_candidate(_track_tuple(ordered[idx]))
    else:
        eff_dur = dur if dur > 0.5 else 4.0
        fracs = (0.20, 0.45, 0.72, 0.88) if boxes else (0.22, 0.52, 0.80)
        for frac in fracs:
            ts = round(max(0.1, min(eff_dur - 0.1, eff_dur * frac)), 2)
            if candidates and any(abs(ts - c[0]) < 0.7 for c in candidates):
                continue
            lc = max((int(b.get("line_count") or 1) for b in boxes), default=1) if boxes else 0
            stxt = str(boxes[0].get("sample_text") or "") if boxes else ""
            candidates.append((ts, boxes, lc, stxt))
            if len(candidates) >= max_samples:
                break

    if not candidates:
        return []

    ts_list = [c[0] for c in candidates[:max_samples]]
    frames_map = _read_frames_at_timestamps(video_path, ts_list, max_width=1080)

    saved: List[Dict[str, Any]] = []
    for idx, (ts, c_boxes, lc, stxt) in enumerate(candidates[:max_samples]):
        out_jpg = samples_dir / f"sample_{idx}.jpg"
        ok_save = False
        rgb = frames_map.get(ts)
        if rgb is not None:
            try:
                from PIL import Image
                Image.fromarray(rgb).save(out_jpg, format="JPEG", quality=88)
                ok_save = out_jpg.is_file() and out_jpg.stat().st_size > 400
            except Exception:
                ok_save = False
        if not ok_save:
            try:
                res = subprocess.run(
                    [
                        ffmpeg_exe or "ffmpeg",
                        "-y",
                        "-nostdin",
                        "-ss",
                        f"{ts:.2f}",
                        "-i",
                        str(video_path),
                        "-frames:v",
                        "1",
                        "-q:v",
                        "3",
                        str(out_jpg),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                ok_save = res.returncode == 0 and out_jpg.is_file() and out_jpg.stat().st_size > 400
            except Exception:
                ok_save = False
        if not ok_save and fallback_frames:
            fb = fallback_frames[min(idx, len(fallback_frames) - 1)]
            if fb.is_file():
                try:
                    shutil.copyfile(fb, out_jpg)
                    ok_save = out_jpg.is_file() and out_jpg.stat().st_size > 200
                except Exception:
                    ok_save = False
        if ok_save:
            saved.append({
                "idx": idx,
                "time_sec": round(float(ts), 2),
                "file_path": str(out_jpg),
                "file_name": out_jpg.name,
                "line_count": int(lc or 0),
                "sample_text": str(stxt or ""),
                "mask_boxes": c_boxes,
            })
    return saved


def _contains_cjk_or_text(text: str) -> bool:
    t = str(text or "").strip()
    if not t:
        return False
    has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in t)
    alnum_cnt = sum(1 for ch in t if ch.isalnum())
    return has_cjk or alnum_cnt >= 2


def _read_qa_sample_frames(
    video_path: str,
    duration_sec: float,
    segments: Optional[List[Dict[str, Any]]] = None,
    max_samples: int = 4,
    *,
    dynamic_tracks: Optional[List[Dict[str, Any]]] = None,
    src_w: int = 0,
    src_h: int = 0,
) -> List[Tuple[float, Any]]:
    """Sample representative RGB frames (preferring dialogue midpoints, bridged/insured tracks, avoiding dark frames)."""
    dur = max(0.0, float(duration_sec or 0.0))
    ts_list: List[float] = []
    valid_segs = [
        s for s in (segments or [])
        if isinstance(s, dict) and int(s.get("end_ms") or 0) > int(s.get("start_ms") or 0)
    ]
    priority_ts: List[float] = []
    # Prioritize bridged, insured, or low-conf dynamic tracks where leaks happen most often
    for tr in (dynamic_tracks or []):
        if not isinstance(tr, dict):
            continue
        if tr.get("anchor_bridged") or tr.get("segment_insured") or float(tr.get("confidence") or 1.0) < 0.25:
            s_t = float(tr.get("start_sec") or 0.0)
            e_t = float(tr.get("end_sec") or (s_t + 0.5))
            mt = (s_t + e_t) * 0.5
            if dur > 0.5:
                mt = max(0.15, min(dur - 0.15, mt))
            rt = round(mt, 2)
            if not any(abs(rt - pt) < 2.0 for pt in priority_ts):
                priority_ts.append(rt)
            if len(priority_ts) >= 2:
                break

    if valid_segs:
        # Prioritize up to 2 longest original_text lines (to catch horizontal side leaks) + even temporal coverage
        by_len = sorted(
            valid_segs,
            key=lambda sg: len("".join(str(sg.get("original_text") or sg.get("zh_text") or "").split())),
            reverse=True,
        )
        for sg in by_len[:2]:
            orig = "".join(str(sg.get("original_text") or sg.get("zh_text") or "").split())
            if len(orig) >= 8:
                mt = (int(sg["start_ms"]) + int(sg["end_ms"])) / 2000.0
                if dur > 0.5:
                    mt = max(0.15, min(dur - 0.15, mt))
                rt = round(mt, 2)
                if not any(abs(rt - pt) < 2.0 for pt in priority_ts):
                    priority_ts.append(rt)

        grid_budget = max(1, max_samples - len(priority_ts))
        step = max(1, math.ceil(len(valid_segs) / float(grid_budget)))
        for idx in range(0, len(valid_segs), step):
            seg = valid_segs[idx]
            mid_t = (int(sg["start_ms"]) + int(sg["end_ms"])) / 2000.0 if False else (int(seg["start_ms"]) + int(seg["end_ms"])) / 2000.0
            if dur > 0.5:
                mid_t = max(0.15, min(dur - 0.15, mid_t))
            rt = round(mid_t, 2)
            if not any(abs(rt - pt) < 0.8 for pt in ts_list):
                ts_list.append(rt)
        for pt in priority_ts:
            if len(ts_list) < max_samples and not any(abs(pt - xt) < 0.8 for xt in ts_list):
                ts_list.append(pt)
        ts_list.sort()
    if not ts_list and dur > 1.0:
        for frac in (0.18, 0.42, 0.65, 0.84):
            ts_list.append(round(max(0.15, min(dur - 0.15, dur * frac)), 2))

    if ts_list:
        read_w = 960 if int(src_w or 0) > int(src_h or 0) > 0 else 720
        fmap = _read_frames_at_timestamps(video_path, ts_list[:max_samples], max_width=read_w)
        if fmap:
            return [(ts, fmap[ts]) for ts in sorted(fmap)]

    # Fallback: read single image path or first frame
    try:
        from PIL import Image
        import numpy as np

        with Image.open(video_path) as im:
            rgb = np.array(im.convert("RGB"))
            return [(0.0, rgb)]
    except Exception:
        return []


def _canvas_to_source_box(
    x_c: float,
    y_c: float,
    w_c: float,
    h_c: float,
    *,
    fg_x0: float,
    fg_y0: float,
    fg_w: float,
    fg_h: float,
    pw: int,
    ph: int,
    crop_ratio: float = 1.0,
    mirror_video: bool = False,
) -> Optional[Dict[str, Any]]:
    """Map normalized [0..1] preview-canvas coordinates back to unflipped normalized source [0..1]."""
    px1 = max(fg_x0, x_c * pw)
    py1 = max(fg_y0, y_c * ph)
    px2 = min(fg_x0 + fg_w, (x_c + w_c) * pw)
    py2 = min(fg_y0 + fg_h, (y_c + h_c) * ph)
    if px2 <= px1 + 4 or py2 <= py1 + 4:
        return None

    x1_fg = (px1 - fg_x0) / max(1.0, fg_w)
    x2_fg = (px2 - fg_x0) / max(1.0, fg_w)
    y1_fg = (py1 - fg_y0) / max(1.0, fg_h)
    y2_fg = (py2 - fg_y0) / max(1.0, fg_h)

    cr = max(0.5, min(1.0, float(crop_ratio or 1.0)))
    x1_s = max(0.0, min(1.0, 0.5 + (x1_fg - 0.5) * cr))
    x2_s = max(0.0, min(1.0, 0.5 + (x2_fg - 0.5) * cr))
    y1_s = max(0.0, min(1.0, 0.5 + (y1_fg - 0.5) * cr))
    y2_s = max(0.0, min(1.0, 0.5 + (y2_fg - 0.5) * cr))
    w_s = max(0.02, x2_s - x1_s)
    h_s = max(0.015, y2_s - y1_s)
    if mirror_video:
        x1_s = max(0.0, min(0.98, 1.0 - x2_s))

    return {
        "x_percent": round(x1_s, 3),
        "y_percent": round(y1_s, 3),
        "width_percent": round(min(1.0 - x1_s, w_s), 3),
        "height_percent": round(min(1.0 - y1_s, h_s), 3),
        "region": "bottom_sub",
    }


def _render_qa_preview_canvases(
    samples: List[Tuple[float, Any]],
    candidate_boxes: List[Dict[str, Any]],
    dynamic_tracks: Optional[List[Dict[str, Any]]],
    *,
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    frame_mode: str,
    crop_ratio: float,
    mirror_video: bool,
    sub_y_canvas_pct: float,
    frost_opacity: float = 0.22,
    out_dir: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Build lightweight 9:16 preview canvases (masked_only + annotated QA guide) for pre-render inspection."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter
    import reup_pipeline

    scale_p = 0.75 if int(src_w or 0) > int(src_h or 0) > 0 else 0.5
    pw = max(270, int(round(out_w * scale_p)))
    ph = max(480, int(round(out_h * scale_p)))
    fg_x0, fg_y0, fg_w, fg_h = reup_pipeline.compute_canvas_layout(src_w, src_h, pw, ph, frame_mode)

    previews: List[Dict[str, Any]] = []
    for idx, (ts, src_rgb) in enumerate(samples):
        im_src = Image.fromarray(src_rgb)
        if mirror_video:
            im_src = im_src.transpose(Image.FLIP_LEFT_RIGHT)
        sw_i, sh_i = im_src.size
        if crop_ratio < 0.999 and sw_i > 16 and sh_i > 16:
            cw = max(8, int(round(sw_i * crop_ratio)))
            ch = max(8, int(round(sh_i * crop_ratio)))
            cx0 = (sw_i - cw) // 2
            cy0 = (sh_i - ch) // 2
            im_src = im_src.crop((cx0, cy0, cx0 + cw, cy0 + ch))

        if frame_mode == "black_bg":
            canvas = Image.new("RGB", (pw, ph), (12, 12, 14))
        elif frame_mode == "white_bg":
            canvas = Image.new("RGB", (pw, ph), (244, 244, 246))
        else:
            bg_img = im_src.resize((max(32, pw // 4), max(32, ph // 4)), Image.BILINEAR).filter(ImageFilter.GaussianBlur(radius=10))
            canvas = bg_img.resize((pw, ph), Image.BILINEAR)

        fg_img = im_src.resize((max(8, int(round(fg_w))), max(8, int(round(fg_h)))), Image.BILINEAR)
        canvas.paste(fg_img, (int(round(fg_x0)), int(round(fg_y0))))

        # Pick active mask boxes at timestamp ts
        if dynamic_tracks:
            active = [
                t for t in dynamic_tracks
                if float(t.get("start_sec") or 0.0) - 0.05 <= ts <= float(t.get("end_sec") or 0.0) + 0.05
            ]
            # Also include non-bottom persistent regions if any
            active.extend(b for b in candidate_boxes if str(b.get("region") or "") != "bottom_sub")
        else:
            active = list(candidate_boxes)

        for box in active:
            bx, by, bw, bh = reup_pipeline._compute_subtitle_mask_rect(
                src_w,
                src_h,
                pw,
                ph,
                frame_mode,
                crop_ratio,
                float(box.get("y_percent") or 0.76),
                float(box.get("height_percent") or 0.08),
                float(box.get("x_percent") or 0.04),
                float(box.get("width_percent") or 0.92),
                mirror_video=mirror_video,
            )
            rx1 = max(0, min(pw - 2, bx))
            ry1 = max(0, min(ph - 2, by))
            rx2 = max(rx1 + 2, min(pw, bx + bw))
            ry2 = max(ry1 + 2, min(ph, by + bh))
            patch = canvas.crop((rx1, ry1, rx2, ry2))
            patch = patch.resize((max(8, (rx2 - rx1) // 8), max(4, (ry2 - ry1) // 8)), Image.BILINEAR)
            patch = patch.resize((rx2 - rx1, ry2 - ry1), Image.BILINEAR).filter(ImageFilter.GaussianBlur(radius=14))
            tint = Image.new("RGB", patch.size, (242, 244, 248))
            frosted = Image.blend(patch, tint, max(0.22, min(0.55, float(frost_opacity or 0.22))))
            canvas.paste(frosted, (rx1, ry1))

        masked_np = np.array(canvas)
        ann = canvas.copy()
        draw = ImageDraw.Draw(ann)
        for pct in (0.40, 0.50, 0.60, 0.70, 0.80, 0.90):
            yy = int(ph * pct)
            draw.line([(pw - 48, yy), (pw, yy)], fill=(255, 80, 80), width=2)
            draw.text((pw - 46, max(0, yy - 12)), f"{int(pct * 100)}%", fill=(255, 220, 80))
        sub_y_px = int(round(max(0.05, min(0.95, float(sub_y_canvas_pct or 0.80))) * ph))
        draw.rectangle([(int(pw * 0.08), sub_y_px - 18), (int(pw * 0.92), sub_y_px + 18)], outline=(0, 235, 255), width=2)
        draw.text((int(pw * 0.10), max(4, sub_y_px - 32)), f"VI SUB ({int(sub_y_canvas_pct * 100)}%)", fill=(0, 235, 255))

        ann_path = None
        if out_dir is not None:
            out_dir.mkdir(parents=True, exist_ok=True)
            ann_path = out_dir / f"qa_preview_{idx}.jpg"
            ann.save(ann_path, quality=88)

        previews.append({
            "ts": ts,
            "masked_rgb": masked_np,
            "ann_path": ann_path,
            "fg_x0": fg_x0,
            "fg_y0": fg_y0,
            "fg_w": fg_w,
            "fg_h": fg_h,
            "pw": pw,
            "ph": ph,
        })
    return previews


def _scan_masked_preview_for_leaked_subtitles(
    previews: List[Dict[str, Any]],
    *,
    crop_ratio: float,
    mirror_video: bool,
    ignore_watermarks: bool = True,
    use_easyocr: bool = True,
) -> List[Dict[str, Any]]:
    """Run deterministic EasyOCR on masked preview lower zones to catch ANY leaked/uncovered Chinese sub glyphs."""
    if not use_easyocr or not previews:
        return []
    try:
        reader = _get_easyocr_reader()
    except Exception:
        return []

    leaks: List[Dict[str, Any]] = []
    for pv in previews:
        rgb = pv["masked_rgb"]
        fg_x0, fg_y0, fg_w, fg_h = pv["fg_x0"], pv["fg_y0"], pv["fg_w"], pv["fg_h"]
        pw, ph = pv["pw"], pv["ph"]
        strip_y0_px = max(0, int(round(fg_y0 + 0.58 * fg_h)))
        strip_y1_px = min(ph, int(round(fg_y0 + fg_h)))
        if strip_y1_px <= strip_y0_px + 20:
            continue
        strip = rgb[strip_y0_px:strip_y1_px, :, :]
        try:
            results = reader.readtext(strip, detail=1, paragraph=False)
        except Exception:
            continue
        frame_hits: List[Dict[str, Any]] = []
        for box, txt, conf in (results or []):
            c_val = float(conf or 0.0)
            t_clean = str(txt or "").strip()
            if c_val < 0.25 or not _contains_cjk_or_text(t_clean):
                continue
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            x_c = max(0.0, min(xs) / float(pw))
            w_c = max(0.01, (max(xs) - min(xs)) / float(pw))
            y_c = (strip_y0_px + min(ys)) / float(ph)
            h_c = max(0.01, (max(ys) - min(ys)) / float(ph))
            src_box = _canvas_to_source_box(
                x_c, y_c, w_c, h_c,
                fg_x0=fg_x0, fg_y0=fg_y0, fg_w=fg_w, fg_h=fg_h, pw=pw, ph=ph,
                crop_ratio=crop_ratio, mirror_video=mirror_video,
            )
            if not src_box:
                continue
            if ignore_watermarks and _is_corner_watermark(src_box):
                continue
            # Ignore non-CJK strings (e.g. game UI/Ping/Scorebars) when scanning for leaked Chinese subtitles
            has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in t_clean)
            if not has_cjk:
                continue
            if is_editor_note_text(t_clean):
                continue
            # Spoken subtitles sit in lower band [0.60..0.94] — never confuse mid-screen hands/props/notes
            if _box_y_center(src_box) < MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT:
                continue
            src_box["sample_text"] = t_clean[:40]
            src_box["confidence"] = round(c_val, 2)
            src_box["has_cjk"] = has_cjk
            if pv.get("ts") is not None:
                src_box["ts"] = float(pv["ts"])
            frame_hits.append(src_box)

        # Reject dense multi-line product/packaging/label text dumps spanning >20% vertically on a single close-up shot
        if len(frame_hits) >= 4:
            span_y = max(h["y_percent"] + h["height_percent"] for h in frame_hits) - min(h["y_percent"] for h in frame_hits)
            if span_y > 0.20:
                continue
        leaks.extend(frame_hits)
    return leaks


def _run_gemini_vision_qa(
    annotated_paths: List[Path],
    *,
    has_mask: bool,
    sub_y_canvas_pct: float,
    fg_bounds: Tuple[float, float, float, float, int, int],
    crop_ratio: float,
    mirror_video: bool,
    preview_timestamps: Optional[List[float]] = None,
) -> Optional[Dict[str, Any]]:
    """Ask Gemini Vision AI QA whether the preview mask cleanly covers old Chinese subs & aligns VI subs."""
    valid_entries: List[Tuple[Path, Optional[float]]] = []
    for idx, p in enumerate(annotated_paths):
        if p and p.is_file():
            ts_val = (
                float(preview_timestamps[idx])
                if (preview_timestamps and idx < len(preview_timestamps) and preview_timestamps[idx] is not None)
                else None
            )
            valid_entries.append((p, ts_val))
        if len(valid_entries) >= 2:
            break
    if not valid_entries:
        return None
    valid_paths = [e[0] for e in valid_entries]
    valid_ts = [e[1] for e in valid_entries]
    try:
        from google import genai
        from google.genai import types
        import reup_pipeline
    except Exception:
        return None

    keys = reup_pipeline._get_gemini_keys()
    if not keys:
        return None
    try:
        from reup_pipeline import (
            _make_gemini_client,
            iter_gemini_candidates,
            mark_gemini_pair_error,
            mark_gemini_pair_success,
            should_skip_gemini_candidate,
        )
    except Exception:
        _make_gemini_client = None
        iter_gemini_candidates = None
        mark_gemini_pair_error = None
        mark_gemini_pair_success = None
        should_skip_gemini_candidate = None

    ocr_models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-flash"]
    pairs = (
        iter_gemini_candidates(keys, ocr_models)
        if iter_gemini_candidates is not None
        else [(k, m) for m in ocr_models for k in keys]
    )

    prompt = (
        "You are a strict Visual QA inspector for a short-form Vietnamese video reup renderer.\n"
        f"Look at the attached 9:16 preview frame(s) (indexed 0..{len(valid_paths) - 1}). White/frosted blur boxes cover original Chinese subtitles ONLY IF the source video actually has Chinese spoken subtitles (has_mask={has_mask}). "
        f"The cyan box at ~{int(sub_y_canvas_pct * 100)}% marks where the new Vietnamese subtitle will sit.\n"
        "Inspect carefully:\n"
        "1. Does the source video have ANY burned-in spoken Chinese dialogue subtitle (汉字)? "
        "(Strictly IGNORE mid-screen editor/tutorial notes such as `观众视角`, `魔术师视角`, `摩擦摩擦`, `慢动作`, `注意`, step labels, prop labels, gameplay HUD counters `Ping: 0` / `0/0`, buttons, corner logos/watermarks, small printed product labels, AND text/brand logos printed on clothing/T-shirts/hats).\n"
        "   - If there are NO burned-in Chinese dialogue subtitles in the lower zone (y >= 0.60): set `chinese_sub_visible: false`, `exposed_sub_boxes: []`. If `has_mask=true` is needlessly blurring mid-screen action/notes/clean gameplay/empty floor, set `mask_wrong_position: true` and `passed: false`; if `has_mask=false`, set `passed: true` and `mask_wrong_position: false`.\n"
        "2. If Chinese spoken subtitles ARE present, is ANY burned-in Chinese dialogue subtitle in the lower zone (y >= 0.60) still visible/uncovered or peeking above/below the frosted box? Box ONLY the uncovered Chinese subtitle line tightly (do NOT include already-frosted blur boxes or mid-screen notes/T-shirt prints), and specify `frame_index` (0 or 1).\n"
        "3. Does the cyan VI SUB band overlap/replace the covered subtitle (for portrait) or sit cleanly in the blurred bottom margin (for landscape)?\n"
        "Return STRICT JSON ONLY:\n"
        "{\n"
        '  "passed": true or false,\n'
        '  "chinese_sub_visible": true or false,\n'
        '  "exposed_sub_boxes": [{"frame_index": 0, "x_percent": 0.1, "y_percent": 0.72, "width_percent": 0.8, "height_percent": 0.06}],\n'
        '  "mask_wrong_position": true or false,\n'
        '  "vn_sub_aligned": true or false,\n'
        '  "reason": "short explanation"\n'
        "}"
    )

    fg_x0, fg_y0, fg_w, fg_h, pw, ph = fg_bounds
    clients: Dict[str, Any] = {}
    for key, model_name in pairs:
        if should_skip_gemini_candidate is not None and should_skip_gemini_candidate(key, model_name):
            continue
        try:
            client = clients.get(key) or (
                _make_gemini_client(key, timeout_ms=35000) if _make_gemini_client else genai.Client(api_key=key)
            )
            clients[key] = client
            contents: List[Any] = [prompt]
            for ap in valid_paths:
                contents.append(types.Part.from_bytes(data=ap.read_bytes(), mime_type="image/jpeg"))
            res = client.models.generate_content(
                model=model_name,
                contents=contents,
                config=types.GenerateContentConfig(temperature=0.1, response_mime_type="application/json"),
            )
            txt = (res.text or "").strip()
            if txt.startswith("```"):
                lines = [ln for ln in txt.splitlines() if not ln.strip().startswith("```")]
                txt = "\n".join(lines).strip()
            parsed = json.loads(txt)
            if mark_gemini_pair_success is not None:
                mark_gemini_pair_success(key, model_name)

            exposed_src: List[Dict[str, Any]] = []
            if bool(parsed.get("chinese_sub_visible", False)):
                for rb in (parsed.get("exposed_sub_boxes") or []):
                    if not isinstance(rb, dict):
                        continue
                    try:
                        xc = float(rb.get("x_percent") or 0.0)
                        yc = float(rb.get("y_percent") or 0.0)
                        wc = float(rb.get("width_percent") or 0.0)
                        hc = float(rb.get("height_percent") or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if max(xc, yc, wc, hc) > 1.5:
                        xc, yc, wc, hc = xc / 100.0, yc / 100.0, wc / 100.0, hc / 100.0
                    sb = _canvas_to_source_box(
                        xc, yc, wc, hc,
                        fg_x0=fg_x0, fg_y0=fg_y0, fg_w=fg_w, fg_h=fg_h, pw=pw, ph=ph,
                        crop_ratio=crop_ratio, mirror_video=mirror_video,
                    )
                    if sb and _box_y_center(sb) >= MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT and not _is_corner_watermark(sb):
                        f_idx_raw = rb.get("frame_index")
                        try:
                            f_idx = int(f_idx_raw) if f_idx_raw is not None else None
                        except (TypeError, ValueError):
                            f_idx = None
                        if f_idx is not None and 0 <= f_idx < len(valid_ts) and valid_ts[f_idx] is not None:
                            sb["ts"] = float(valid_ts[f_idx])
                        elif len(valid_ts) == 1 and valid_ts[0] is not None:
                            sb["ts"] = float(valid_ts[0])
                        exposed_src.append(sb)

            return {
                "passed": bool(parsed.get("passed", True)),
                "chinese_sub_visible": bool(parsed.get("chinese_sub_visible", False)),
                "exposed_src_boxes": exposed_src,
                "mask_wrong_position": bool(parsed.get("mask_wrong_position", False)),
                "vn_sub_aligned": bool(parsed.get("vn_sub_aligned", True)),
                "reason": str(parsed.get("reason") or ""),
            }
        except Exception as exc:
            if mark_gemini_pair_error is not None:
                mark_gemini_pair_error(key, model_name, exc)
            continue
    return None


def _raw_samples_have_bottom_cjk(
    samples: List[Tuple[float, Any]],
    *,
    ignore_watermarks: bool = True,
    use_easyocr: bool = True,
) -> bool:
    """Verify on UNMASKED raw source frames whether burned-in Chinese glyphs exist before allowing QA to drop masks."""
    if not use_easyocr or not samples:
        return False
    try:
        reader = _get_easyocr_reader()
    except Exception:
        return False
    for _ts, rgb_src in samples[:4]:
        if rgb_src is None:
            continue
        fh, fw = rgb_src.shape[:2]
        if fh < 64 or fw < 64:
            continue
        sy0 = int(round(fh * 0.58))
        sy1 = int(round(fh * 0.96))
        strip = rgb_src[sy0:sy1, :]
        try:
            res = reader.readtext(strip, detail=1, paragraph=False, text_threshold=0.55, low_text=0.30)
        except TypeError:
            res = reader.readtext(strip, detail=1, paragraph=False)
        except Exception:
            continue
        sh = max(1, sy1 - sy0)
        for box, txt, _conf in (res or []):
            t_clean = str(txt or "").strip()
            cjk_n = sum(1 for ch in t_clean if "\u4e00" <= ch <= "\u9fff")
            if cjk_n < 1 or is_editor_note_text(t_clean):
                continue
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            x1 = max(0.0, min(xs) / float(fw))
            x2 = min(1.0, max(xs) / float(fw))
            y1 = (sy0 + max(0.0, min(ys))) / float(fh)
            y2 = (sy0 + min(float(sh), max(ys))) / float(fh)
            bw, bh = max(0.01, x2 - x1), max(0.01, y2 - y1)
            if bh > 0.16 and bw < bh * 1.1:
                continue
            cand = {"x_percent": x1, "y_percent": y1, "width_percent": bw, "height_percent": bh, "region": "bottom_sub"}
            if ignore_watermarks and _is_corner_watermark(cand):
                continue
            if bw >= 0.06:
                return True
    return False


def _audit_unmasked_cjk_against_masks(
    samples: List[Tuple[float, Any]],
    *,
    cur_boxes: List[Dict[str, Any]],
    cur_tracks: List[Dict[str, Any]],
    ignore_watermarks: bool = True,
    use_easyocr: bool = True,
) -> List[Dict[str, Any]]:
    """Ground-truth geometric QA: OCR unmasked lower bands and flag any real CJK glyph edge sticking outside active masks."""
    if not use_easyocr or not samples:
        return []
    try:
        reader = _get_easyocr_reader()
    except Exception:
        return []

    ref_pool = cur_tracks or cur_boxes
    ref_single = [b for b in ref_pool if int(b.get("line_count") or 1) <= 1] or ref_pool
    ref_yc = (
        _percentile_sorted([_box_y_center(b) for b in ref_single], 0.50)
        if ref_single
        else 0.82
    )
    ref_h = (
        _percentile_sorted([float(b.get("height_percent") or 0.08) for b in ref_single], 0.50)
        if ref_single
        else 0.08
    )

    leaks: List[Dict[str, Any]] = []
    for ts, rgb_src in samples:
        if rgb_src is None:
            continue
        fh, fw = rgb_src.shape[:2]
        if fh < 64 or fw < 64:
            continue
        sy0 = int(round(fh * 0.55))
        sy1 = int(round(fh * 0.96))
        if sy1 <= sy0 + 20:
            continue
        strip = rgb_src[sy0:sy1, :, :]
        try:
            res = reader.readtext(strip, detail=1, paragraph=False, text_threshold=0.55, low_text=0.30)
        except TypeError:
            res = reader.readtext(strip, detail=1, paragraph=False)
        except Exception:
            continue

        sh = max(1, sy1 - sy0)
        cjk_hits: List[Tuple[float, float, float, float, str, float]] = []
        for box, txt, conf in (res or []):
            t_clean = str(txt or "").strip()
            c_val = float(conf or 0.0)
            cjk_n = sum(1 for ch in t_clean if "\u4e00" <= ch <= "\u9fff")
            if cjk_n < 1 or is_editor_note_text(t_clean):
                continue
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            gx1 = max(0.0, min(xs) / float(fw))
            gx2 = min(1.0, max(xs) / float(fw))
            gy1 = (sy0 + max(0.0, min(ys))) / float(fh)
            gy2 = (sy0 + min(float(sh), max(ys))) / float(fh)
            bw, bh = max(0.01, gx2 - gx1), max(0.01, gy2 - gy1)
            gyc = (gy1 + gy2) * 0.5
            if gyc < MIN_DIALOGUE_SUB_Y_CENTER_PORTRAIT:
                continue
            if bh > 0.16 and bw < bh * 1.1:
                continue
            if _is_corner_disclaimer_box(gx1, gy1, gx2, gy2, t_clean):
                continue
            if ignore_watermarks and _is_corner_watermark({"x_percent": gx1, "y_percent": gy1, "width_percent": bw, "height_percent": bh, "region": "bottom_sub"}):
                continue
            if bh < max(0.025, ref_h * 0.45) and abs(gyc - ref_yc) > max(0.055, ref_h * 0.70):
                continue
            # Reject single low-conf noisy ASCII/CJK artifact far from the subtitle band
            non_ws = [ch for ch in t_clean if not ch.isspace()]
            cjk_ratio = cjk_n / float(max(1, len(non_ws)))
            if c_val < 0.15 and cjk_n < 2:
                continue
            if c_val < 0.22 and cjk_ratio < 0.5 and abs(gyc - ref_yc) > 0.045:
                continue
            if bw < 0.05 and c_val < 0.30:
                continue
            cjk_hits.append((gx1, gy1, gx2, gy2, t_clean, c_val))

        if not cjk_hits:
            continue

        # Active mask(s) at timestamp ts
        if cur_tracks:
            active_masks = [
                t for t in cur_tracks
                if float(t.get("start_sec") or 0.0) - 0.05 <= float(ts) <= float(t.get("end_sec") or 0.0) + 0.05
            ]
        else:
            active_masks = [
                b for b in cur_boxes
                if str(b.get("region") or "bottom_sub") != "split_outro"
            ]

        for gx1, gy1, gx2, gy2, t_clean, c_val in cjk_hits:
            is_covered = False
            for m in active_masks:
                mx1 = float(m.get("x_percent") or 0.0)
                my1 = float(m.get("y_percent") or 0.0)
                mx2 = mx1 + float(m.get("width_percent") or 0.0)
                my2 = my1 + float(m.get("height_percent") or 0.0)
                if (mx1 <= gx1 + 0.004) and (mx2 >= gx2 - 0.004) and (my1 <= gy1 + 0.003) and (my2 >= gy2 - 0.003):
                    is_covered = True
                    break
            if not is_covered:
                leaks.append({
                    "x_percent": round(gx1, 3),
                    "y_percent": round(gy1, 3),
                    "width_percent": round(max(0.04, gx2 - gx1), 3),
                    "height_percent": round(max(0.03, gy2 - gy1), 3),
                    "region": "bottom_sub",
                    "sample_text": t_clean[:40],
                    "confidence": round(max(0.55, c_val), 2),
                    "has_cjk": True,
                    "ts": float(ts),
                })
    return leaks


def qa_verify_and_refine_subtitle_mask(
    source_video: str,
    work_dir: str,
    *,
    duration_sec: float = 0.0,
    src_w: int = 1080,
    src_h: int = 1920,
    out_w: int = 1080,
    out_h: int = 1920,
    frame_mode: str = "blur_bg",
    crop_ratio: float = 1.0,
    mirror_video: bool = False,
    subtitle_position_mode: str = "auto_by_aspect",
    subtitle_y_percent: float = 0.76,
    subtitle_font_size: int = 44,
    mask_boxes: Optional[List[Dict[str, Any]]] = None,
    dynamic_tracks: Optional[List[Dict[str, Any]]] = None,
    mask_frost_opacity: float = 0.22,
    max_sub_height_percent: float = 0.09,
    ignore_watermarks: bool = True,
    segments: Optional[List[Dict[str, Any]]] = None,
    use_gemini: bool = True,
    use_easyocr: bool = True,
    log_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Pre-render Visual QA gate: preview frosted cover + audit ground-truth CJK glyphs & self-heal leaks."""
    import reup_pipeline

    cand_boxes = [dict(b) for b in (mask_boxes or []) if isinstance(b, dict)]
    cand_tracks = [dict(t) for t in (dynamic_tracks or []) if isinstance(t, dict)]
    has_cjk_evidence = (
        any(
            any("\u4e00" <= ch <= "\u9fff" for ch in str(b.get("sample_text") or ""))
            for b in (cand_boxes + cand_tracks)
        )
        or len(cand_tracks) >= 2
    )
    qa_max_samples = 8 if (float(duration_sec or 0.0) >= 120.0 or len(segments or []) >= 40) else 4
    try:
        samples = _read_qa_sample_frames(
            source_video,
            duration_sec,
            segments=segments,
            max_samples=qa_max_samples,
            dynamic_tracks=cand_tracks,
            src_w=src_w,
            src_h=src_h,
        )
    except TypeError:
        samples = _read_qa_sample_frames(source_video, duration_sec, segments=segments, max_samples=qa_max_samples)
    if not samples:
        return {
            "passed": True,
            "healed": False,
            "mask_boxes": cand_boxes,
            "clear_dynamic_tracks": False,
            "qa_reason": "no_frames_to_verify",
        }

    qa_dir = Path(work_dir) / "sub_detect" / "qa_preview"
    eff_max_h = _effective_single_line_max_height(max_sub_height_percent, src_w=src_w, src_h=src_h)
    cur_boxes = list(cand_boxes)
    cur_tracks = list(cand_tracks)
    healed = False
    clear_dyn = False
    reasons: List[str] = []

    for attempt in range(2):
        layout_boxes = cur_boxes or cur_tracks
        ref_y = float(cur_boxes[0]["y_percent"]) if cur_boxes else 0.76
        ref_h = float(cur_boxes[0]["height_percent"]) if cur_boxes else 0.08
        ref_x = float(cur_boxes[0]["x_percent"]) if cur_boxes else 0.04
        ref_w = float(cur_boxes[0]["width_percent"]) if cur_boxes else 0.92
        sub_lay = reup_pipeline.compute_effective_subtitle_layout(
            src_w, src_h, out_w, out_h,
            frame_mode=frame_mode,
            crop_ratio=crop_ratio,
            subtitle_position_mode=subtitle_position_mode,
            subtitle_y_percent=subtitle_y_percent,
            mask_boxes=layout_boxes,
            mask_y_percent=ref_y,
            mask_height_percent=ref_h,
            mask_x_percent=ref_x,
            mask_width_percent=ref_w,
            mirror_video=mirror_video,
            subtitle_font_size=subtitle_font_size,
        )

        previews = _render_qa_preview_canvases(
            samples, cur_boxes, cur_tracks,
            src_w=src_w, src_h=src_h, out_w=out_w, out_h=out_h,
            frame_mode=frame_mode, crop_ratio=crop_ratio, mirror_video=mirror_video,
            sub_y_canvas_pct=float(sub_lay["subtitle_y_percent"]),
            frost_opacity=mask_frost_opacity,
            out_dir=qa_dir,
        )

        unmasked_leaks = _audit_unmasked_cjk_against_masks(
            samples,
            cur_boxes=cur_boxes,
            cur_tracks=cur_tracks,
            ignore_watermarks=ignore_watermarks,
            use_easyocr=use_easyocr,
        )
        ocr_leaks = _scan_masked_preview_for_leaked_subtitles(
            previews,
            crop_ratio=crop_ratio,
            mirror_video=mirror_video,
            ignore_watermarks=ignore_watermarks,
            use_easyocr=use_easyocr,
        )

        gemini_res: Optional[Dict[str, Any]] = None
        ann_previews = [pv for pv in previews if pv.get("ann_path")][:2]
        if attempt == 0 and use_gemini and ann_previews:
            p0 = ann_previews[0]
            ann_paths = [pv["ann_path"] for pv in ann_previews]
            ann_ts = [float(pv["ts"]) if pv.get("ts") is not None else None for pv in ann_previews]
            gemini_res = _run_gemini_vision_qa(
                ann_paths,
                has_mask=bool(cur_boxes or cur_tracks),
                sub_y_canvas_pct=float(sub_lay["subtitle_y_percent"]),
                fg_bounds=(p0["fg_x0"], p0["fg_y0"], p0["fg_w"], p0["fg_h"], p0["pw"], p0["ph"]),
                crop_ratio=crop_ratio,
                mirror_video=mirror_video,
                preview_timestamps=ann_ts,
            )

        gemini_exposed = [dict(b) for b in (gemini_res.get("exposed_src_boxes") or [])] if gemini_res else []
        det_leaks = list(unmasked_leaks) + [
            ol for ol in ocr_leaks
            if not any(
                ul.get("ts") == ol.get("ts")
                and abs(float(ul["y_percent"]) - float(ol["y_percent"])) <= 0.04
                for ul in unmasked_leaks
            )
        ]
        if gemini_exposed and det_leaks:
            for gb in gemini_exposed:
                if gb.get("ts") is None:
                    gyc = float(gb.get("y_percent") or 0.0) + float(gb.get("height_percent") or 0.0) * 0.5
                    near_ocr = [
                        ob for ob in det_leaks
                        if ob.get("ts") is not None
                        and abs((float(ob["y_percent"]) + float(ob["height_percent"]) * 0.5) - gyc) <= 0.14
                    ]
                    if near_ocr:
                        best_ob = min(
                            near_ocr,
                            key=lambda ob: abs((float(ob["y_percent"]) + float(ob["height_percent"]) * 0.5) - gyc),
                        )
                        gb["ts"] = float(best_ob["ts"])
                        # Prefer deterministic EasyOCR vertical bounds if Gemini boxed T-shirt + mask loosely together
                        if float(gb.get("height_percent") or 0.0) > eff_max_h * 1.25 and float(best_ob.get("height_percent") or 0.0) <= max(eff_max_h, 0.135):
                            gb["y_percent"] = float(best_ob["y_percent"])
                            gb["height_percent"] = float(best_ob["height_percent"])
        if gemini_res and gemini_res.get("reason"):
            reasons.append(gemini_res["reason"])

        # Remove unnecessary mask ONLY if source video truly has ZERO Chinese subtitles (never wipe confirmed CJK masks!)
        if (
            gemini_res
            and gemini_res.get("chinese_sub_visible") is False
            and gemini_res.get("mask_wrong_position") is True
            and not det_leaks
            and (cur_boxes or cur_tracks)
        ):
            raw_has_cjk = has_cjk_evidence or _raw_samples_have_bottom_cjk(
                samples, ignore_watermarks=ignore_watermarks, use_easyocr=use_easyocr
            )
            if raw_has_cjk:
                reasons.append("qa_kept_confirmed_cjk_mask")
                break
            cur_boxes = []
            cur_tracks = []
            clear_dyn = True
            healed = True
            reasons.append("no_chinese_sub_removed_mask")
            if log_cb:
                log_cb("🧹 [AI QA] Video không có sub Trung gốc -> tự gỡ khung che thừa để giữ khung hình sạch.")
            break

        if unmasked_leaks:
            all_leaks = list(det_leaks)
            for gb in gemini_exposed:
                if not any(
                    gb.get("ts") == dl.get("ts")
                    and abs(float(gb["y_percent"]) - float(dl["y_percent"])) <= 0.05
                    for dl in all_leaks
                ):
                    all_leaks.append(gb)
        elif gemini_exposed:
            all_leaks = gemini_exposed
        elif gemini_res and gemini_res.get("passed") is True and not gemini_res.get("chinese_sub_visible") and not gemini_res.get("mask_wrong_position"):
            # Gemini Visual QA confirmed clean; only keep tight offline CJK leaks if localized
            if ocr_leaks:
                ocr_span = max(l["y_percent"] + l["height_percent"] for l in ocr_leaks) - min(l["y_percent"] for l in ocr_leaks)
                all_leaks = list(ocr_leaks) if (len(ocr_leaks) <= 4 and ocr_span <= 0.14) else []
            else:
                all_leaks = []
        else:
            all_leaks = list(ocr_leaks)

        needs_heal = bool(all_leaks)
        if gemini_res and (not gemini_res.get("passed", True)) and (
            gemini_res.get("chinese_sub_visible") or gemini_res.get("mask_wrong_position")
        ) and all_leaks:
            needs_heal = True

        # Do NOT invent a full-video frosted mask on an unmasked clean video from 1 isolated frame hit or note
        if needs_heal and not cand_boxes and not cand_tracks and not cur_boxes:
            lower_leaks = [
                l for l in all_leaks
                if _box_y_center(l) >= 0.62 and not is_editor_note_text(str(l.get("sample_text") or ""))
            ]
            distinct_ts = {round(float(l.get("ts") or -1.0), 1) for l in lower_leaks if l.get("ts") is not None}
            not_enough = (len(lower_leaks) < 1) if len(samples) <= 1 else (len(lower_leaks) < 2 or len(distinct_ts) < 2)
            if not_enough:
                reasons.append("qa_kept_clean_unmasked_sparse_note")
                needs_heal = False
            else:
                all_leaks = lower_leaks

        if not needs_heal:
            if gemini_res and gemini_res.get("passed") is False and cur_boxes:
                reasons.append("qa_minor_flag")
            break

        # Build healed bottom_sub union box over leaked glyphs (+ existing valid bottom_sub if compatible)
        valid_dyn_tracks = [
            t for t in cur_tracks
            if 0.56 <= float(t.get("y_percent") or 0.0) <= 0.94
        ]
        if cand_tracks and cur_tracks and valid_dyn_tracks:
            # Dynamic mode: NEVER smear an untimestamped QA box globally across all tracks in the video
            anc_pool = [t for t in valid_dyn_tracks if int(t.get("line_count") or 1) <= 1] or valid_dyn_tracks
            anc_y_med = _percentile_sorted([float(t["y_percent"]) for t in anc_pool], 0.50)
            qa_seen_ts = [
                float(pv["ts"])
                for pv in (ann_previews or previews[:2])
                if pv.get("ts") is not None
            ]
            tracks_updated = False
            for leak in all_leaks:
                lx1 = max(0.02, float(leak["x_percent"]) - 0.012)
                lx2 = min(0.98, float(leak["x_percent"]) + float(leak["width_percent"]) + 0.012)
                ly1 = max(0.45, float(leak["y_percent"]) - 0.005)
                ly2 = min(0.95, float(leak["y_percent"]) + float(leak["height_percent"]) + 0.006)
                leak_ts = leak.get("ts")
                if leak_ts is not None:
                    target_ts_list = [float(leak_ts)]
                else:
                    # Untimestamped Gemini leak: restrict strictly to QA-inspected timestamp(s) where [ly1..ly2] was NOT already covered
                    target_ts_list = []
                    for pts in qa_seen_ts:
                        active_here = [
                            t for t in cur_tracks
                            if float(t.get("start_sec") or 0.0) - 0.08 <= pts <= float(t.get("end_sec") or 0.0) + 0.08
                        ]
                        already_covered = any(
                            float(t.get("y_percent") or 0.0) <= (ly1 + 0.010)
                            and (float(t.get("y_percent") or 0.0) + float(t.get("height_percent") or 0.0)) >= (ly2 - 0.010)
                            for t in active_here
                        )
                        if not already_covered:
                            target_ts_list.append(pts)
                    if not target_ts_list:
                        continue
                    # Reject bloated untimestamped Gemini box (>1.35x max_h) when deterministic EasyOCR saw zero CJK leak
                    if (ly2 - ly1) > eff_max_h * 1.35 and not ocr_leaks:
                        continue

                matched = False
                for tr in cur_tracks:
                    ts0 = float(tr.get("start_sec") or 0.0) - 0.08
                    ts1 = float(tr.get("end_sec") or 0.0) + 0.08
                    if not any(ts0 <= pts <= ts1 for pts in target_ts_list):
                        continue
                    ty1 = float(tr.get("y_percent") or 0.76)
                    th = float(tr.get("height_percent") or 0.07)
                    tr_conf = float(tr.get("confidence") or 0.0)
                    relocate_misaligned = (
                        (tr_conf < 0.30 and abs(ty1 - ly1) > 0.030)
                        or (abs(ty1 - anc_y_med) > 0.045 and abs(ly1 - anc_y_med) <= 0.045)
                    )
                    if relocate_misaligned:
                        is_multi = (ly2 - ly1) >= 0.115 or (int(src_w or 0) <= int(src_h or 0) and (ly2 - ly1) >= 0.095)
                        has_leak_cjk = bool(leak.get("has_cjk"))
                        cap_tr_h = 0.22 if is_multi else max(eff_max_h, 0.13 if has_leak_cjk else 0.078)
                        nh = min(cap_tr_h, max(0.056, ly2 - ly1))
                        ny1 = max(0.45, min(ly1, ly2 - nh)) if (ly2 - ly1) > nh else ly1
                        tr["x_percent"] = round(max(0.02, lx1), 3)
                        tr["y_percent"] = round(ny1, 3)
                        tr["width_percent"] = round(min(0.96, max(0.16, lx2 - lx1)), 3)
                        tr["height_percent"] = round(nh, 3)
                        tr["line_count"] = 2 if (is_multi or nh >= 0.12) else 1
                        tr["confidence"] = max(tr_conf, 0.75)
                        matched = True
                        tracks_updated = True
                    elif abs((ty1 + th * 0.5) - ((ly1 + ly2) * 0.5)) <= 0.085:
                        tx1 = min(float(tr.get("x_percent") or lx1), lx1)
                        tx2 = max(float(tr.get("x_percent") or lx1) + float(tr.get("width_percent") or 0.2), lx2)
                        ny1 = min(ty1, ly1)
                        ny2 = max(ty1 + th, ly2)
                        is_multi = int(tr.get("line_count") or 1) >= 2 or (ly2 - ly1) >= 0.115 or (int(src_w or 0) <= int(src_h or 0) and (ly2 - ly1) >= 0.095)
                        has_leak_cjk = bool(leak.get("has_cjk"))
                        cap_tr_h = 0.22 if is_multi else max(eff_max_h, 0.13 if has_leak_cjk else 0.082)
                        nh = min(cap_tr_h, max(0.032, ny2 - ny1))
                        if ny2 - ny1 > nh:
                            ny1 = max(0.45, ny2 - nh)
                        tr["x_percent"] = round(max(0.02, tx1), 3)
                        tr["y_percent"] = round(ny1, 3)
                        tr["width_percent"] = round(min(0.96, max(0.10, tx2 - tx1)), 3)
                        tr["height_percent"] = round(nh, 3)
                        tr["line_count"] = max(int(tr.get("line_count") or 1), 2 if (is_multi or nh >= 0.12) else 1)
                        matched = True
                        tracks_updated = True
                if not matched and leak_ts is not None and any(abs((float(tr.get("y_percent") or 0.76)) - ly1) <= 0.18 for tr in valid_dyn_tracks):
                    is_multi = (ly2 - ly1) >= 0.115 or (int(src_w or 0) <= int(src_h or 0) and (ly2 - ly1) >= 0.095)
                    has_leak_cjk = bool(leak.get("has_cjk"))
                    cap_tr_h = 0.22 if is_multi else max(eff_max_h, 0.13 if has_leak_cjk else 0.078)
                    cur_tracks.append({
                        "start_sec": round(max(0.0, float(leak_ts) - 0.5), 3),
                        "end_sec": round(float(leak_ts) + 0.5, 3),
                        "x_percent": round(lx1, 3),
                        "y_percent": round(ly1, 3),
                        "width_percent": round(min(0.96, max(0.10, lx2 - lx1)), 3),
                        "height_percent": round(min(cap_tr_h, max(0.056, ly2 - ly1)), 3),
                        "region": "bottom_sub",
                        "line_count": 2 if (is_multi or (ly2 - ly1) >= 0.12) else 1,
                        "sample_text": str(leak.get("sample_text") or "")[:40],
                    })
                    tracks_updated = True
            cur_tracks.sort(key=lambda t: (float(t.get("start_sec") or 0.0), float(t.get("end_sec") or 0.0)))
            if tracks_updated:
                rep_tr = [t for t in cur_tracks if int(t.get("line_count") or 1) <= 1] or cur_tracks
                if cur_boxes:
                    cur_boxes[0]["y_percent"] = round(_percentile_sorted([float(t["y_percent"]) for t in rep_tr], 0.25), 3)
                    cur_boxes[0]["height_percent"] = round(
                        min(max(eff_max_h, 0.135 if int(src_w or 0) > int(src_h or 0) else eff_max_h), max(0.056, _percentile_sorted([float(t["height_percent"]) for t in rep_tr], 0.70))),
                        3,
                    )
                healed = True
                reasons.append(f"healed_dynamic_tracks={len(cur_tracks)}")
                if log_cb:
                    log_cb(f"🛠️ [AI QA] Tự căn chỉnh {len(all_leaks)} vùng chữ lộ theo đúng mốc giây (giữ khung mỏng từng câu).")
                continue
            # Never wipe valid bottom dynamic tracks into a full-video static box when an untimestamped QA box didn't match
            reasons.append("qa_preserved_slim_dynamic_tracks")
            break

        valid_bottom_existing = [
            b for b in cur_boxes
            if str(b.get("region") or "bottom_sub") == "bottom_sub"
            and 0.58 <= float(b.get("y_percent") or 0.0) <= 0.94
        ]
        # Drop mismatched old box if all leaks sit far outside (>0.12 away vertically)
        leak_y1 = min(float(l["y_percent"]) for l in all_leaks)
        leak_y2 = max(float(l["y_percent"]) + float(l["height_percent"]) for l in all_leaks)
        compatible_existing = [
            b for b in valid_bottom_existing
            if abs((float(b["y_percent"]) + float(b["height_percent"]) * 0.5) - ((leak_y1 + leak_y2) * 0.5)) <= 0.10
        ]
        merge_pool = compatible_existing + all_leaks
        mx1 = max(0.02, min(float(b["x_percent"]) for b in merge_pool) - 0.02)
        mx2 = min(0.98, max(float(b["x_percent"]) + float(b["width_percent"]) for b in merge_pool) + 0.02)
        my1 = max(0.58, min(float(b["y_percent"]) for b in merge_pool) - 0.008)
        my2 = min(0.95, max(float(b["y_percent"]) + float(b["height_percent"]) for b in merge_pool) + 0.010)

        raw_h = my2 - my1
        cap_h = max(eff_max_h, min(0.24, raw_h + 0.01))
        final_h = max(0.08, min(cap_h, raw_h))
        if final_h < raw_h:
            # Anchor near bottom of leaked subtitle strokes so descenders stay covered
            my1 = max(0.58, my2 - final_h)

        mw = max(0.30, min(1.0 - mx1, mx2 - mx1))
        if mw < 0.86:
            mx1 = min(mx1, 0.06)
            mw = max(mw, min(1.0 - mx1, 0.88))

        healed_box = {
            "x_percent": round(mx1, 3),
            "y_percent": round(my1, 3),
            "width_percent": round(mw, 3),
            "height_percent": round(final_h, 3),
            "region": "bottom_sub",
            "sample_text": str(all_leaks[0].get("sample_text") or "")[:40],
            "confidence": 0.95,
        }
        other_boxes = [b for b in cur_boxes if str(b.get("region") or "") not in ("", "bottom_sub", "mid_text")]
        cur_boxes = [healed_box] + other_boxes
        if cur_tracks:
            cur_tracks = []
            clear_dyn = True
        healed = True
        reasons.append(f"healed_leak_y={my1:.3f}_h={final_h:.3f}")
        if log_cb:
            log_cb(f"🛠️ [AI QA] Phát hiện sub gốc còn lộ ({len(all_leaks)} vùng) -> tự chỉnh khung che Y={int(my1*100)}% H={int(final_h*100)}%")

    top_box = cur_boxes[0] if cur_boxes else None
    return {
        "passed": True,
        "healed": healed,
        "mask_boxes": cur_boxes,
        "dynamic_mask_tracks": cur_tracks,
        "clear_dynamic_tracks": clear_dyn,
        "clear_all_masks": bool(healed and not cur_boxes),
        "mask_x_percent": float(top_box["x_percent"]) if top_box else None,
        "mask_y_percent": float(top_box["y_percent"]) if top_box else None,
        "mask_width_percent": float(top_box["width_percent"]) if top_box else None,
        "mask_height_percent": float(top_box["height_percent"]) if top_box else None,
        "qa_reason": "; ".join(dict.fromkeys(reasons)) or "qa_clean",
    }


def detect_split_black_outro(
    video_path: str,
    *,
    duration_sec: float = 0.0,
    ffmpeg_exe: str = "ffmpeg",
    sample_tail_sec: int = 14,
) -> Optional[Dict[str, Any]]:
    """Detect Douyin split-screen outro (left pet/scene clip + right black panel with giant Chinese epilogue text).

    Returns a timed normalized mask box covering the right black panel only during the outro window,
    or ``None`` if no split-black outro is detected.
    """
    import tempfile
    try:
        from PIL import Image, ImageStat
    except Exception:
        return None

    dur = float(duration_sec or 0.0)
    if dur <= 0.0:
        try:
            r = subprocess.run(
                [ffmpeg_exe.replace("ffmpeg", "ffprobe") if "ffmpeg" in ffmpeg_exe.lower() else "ffprobe",
                 "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", video_path],
                capture_output=True, text=True, timeout=10,
            )
            dur = float((r.stdout or "").strip() or 0.0)
        except Exception:
            dur = 0.0
    if dur < 10.0:
        return None

    tail = max(4, min(int(sample_tail_sec), int(dur - 1)))
    matched_times: List[float] = []
    with tempfile.TemporaryDirectory() as tmpd:
        for dt in range(tail, 0, -1):
            t_pos = max(0.5, dur - dt)
            frame_jpg = os.path.join(tmpd, f"tail_{dt}.jpg")
            try:
                subprocess.run(
                    [ffmpeg_exe, "-y", "-nostdin", "-ss", f"{t_pos:.2f}", "-i", video_path, "-vframes", "1", "-q:v", "6", frame_jpg],
                    capture_output=True, timeout=12,
                )
            except Exception:
                continue
            if not os.path.exists(frame_jpg):
                continue
            try:
                with Image.open(frame_jpg) as im:
                    gray = im.convert("L")
                    w, h = gray.size
                    if w < 64 or h < 64 or w < h:
                        # Split-screen side-by-side outro is landscape/square; skip portrait frames cleanly
                        return None
                    # Compute mean luminance on mid-band left [5%..45%] vs right [55%..95%]
                    y0, y1 = int(h * 0.15), int(h * 0.85)
                    left_box = gray.crop((int(w * 0.05), y0, int(w * 0.45), y1))
                    right_box = gray.crop((int(w * 0.55), y0, int(w * 0.95), y1))
                    l_mean = float(ImageStat.Stat(left_box).mean[0])
                    r_mean = float(ImageStat.Stat(right_box).mean[0])
                    if r_mean < 30.0 and l_mean > 35.0:
                        matched_times.append(t_pos)
            except Exception:
                continue

    if len(matched_times) < 2:
        return None
    # Guard against isolated single dark cut or very long segments; keep contiguous outro near end
    matched_times.sort()
    split_start = matched_times[0]
    if split_start < max(1.0, dur - float(tail) - 1.5):
        return None
    return {
        "x_percent": 0.48,
        "y_percent": 0.08,
        "width_percent": 0.52,
        "height_percent": 0.84,
        "start_sec": round(max(0.0, split_start - 0.5), 2),
        "end_sec": round(dur + 2.0, 2),
        "region": "split_outro",
        "confidence": 0.95,
    }


def _rect_overlap_area(ax: float, ay: float, aw: float, ah: float, bx: float, by: float, bw: float, bh: float) -> float:
    ix1 = max(ax, bx)
    iy1 = max(ay, by)
    ix2 = min(ax + aw, bx + bw)
    iy2 = min(ay + ah, by + bh)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    return (ix2 - ix1) * (iy2 - iy1)


def pick_clean_patch_source_for_box(
    frame_img: Any,
    target_box: Dict[str, Any],
    *,
    avoid_boxes: Optional[List[Dict[str, Any]]] = None,
    default_gap: float = 0.018,
) -> Tuple[float, float]:
    """Find cleanest same-frame source patch `(patch_src_x_percent, patch_src_y_percent)` for `target_box`.

    Prefers low-edge, smooth regions near `target_box` that match its surrounding border color and
    never overlap subtitles, watermarks, or high-detail foreground subjects.
    """
    tx = max(0.0, min(0.92, float(target_box.get("x_percent") if target_box.get("x_percent") is not None else 0.04)))
    ty = max(0.0, min(0.94, float(target_box.get("y_percent") if target_box.get("y_percent") is not None else 0.76)))
    tw = max(0.04, min(0.96, float(target_box.get("width_percent") if target_box.get("width_percent") is not None else 0.50)))
    th = max(0.03, min(0.60, float(target_box.get("height_percent") if target_box.get("height_percent") is not None else 0.08)))

    max_x = max(0.0, 0.99 - tw)
    max_y = max(0.0, 0.99 - th)
    fallback_x = round(max(0.01, min(max_x, tx)), 4)
    fallback_y = round(
        max(0.01, min(max_y, (ty - th - default_gap) if ty >= (th + default_gap + 0.02) else min(max_y, ty + th + default_gap))),
        4,
    )
    if frame_img is None or not hasattr(frame_img, "shape") or len(frame_img.shape) < 2:
        return fallback_x, fallback_y

    try:
        import numpy as np
        arr = np.asarray(frame_img)
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        fh, fw = arr.shape[:2]
        if fh < 24 or fw < 24:
            return fallback_x, fallback_y

        # Downscale cleanly to fast analysis grid
        scale = min(1.0, 320.0 / float(max(fw, fh)))
        sw = max(48, int(round(fw * scale)))
        sh = max(48, int(round(fh * scale)))
        try:
            import cv2
            small = cv2.resize(arr, (sw, sh), interpolation=cv2.INTER_AREA).astype(np.float32)
        except Exception:
            step_y = max(1, fh // sh)
            step_x = max(1, fw // sw)
            small = arr[::step_y, ::step_x, :3].astype(np.float32)
            sh, sw = small.shape[:2]

        gray = small.mean(axis=2)
        gx = np.abs(np.diff(gray, axis=1, prepend=gray[:, :1]))
        gy = np.abs(np.diff(gray, axis=0, prepend=gray[:1, :]))
        edges = gx + gy

        # Estimate clean perimeter color directly outside target_box
        bx0 = max(0, min(sw - 2, int(round(tx * sw))))
        by0 = max(0, min(sh - 2, int(round(ty * sh))))
        bx1 = max(bx0 + 1, min(sw, int(round((tx + tw) * sw))))
        by1 = max(by0 + 1, min(sh, int(round((ty + th) * sh))))
        pad_px = max(3, int(round(min(sw, sh) * 0.025)))
        rx0, ry0 = max(0, bx0 - pad_px), max(0, by0 - pad_px)
        rx1, ry1 = min(sw, bx1 + pad_px), min(sh, by1 + pad_px)
        ring_samples: List[Any] = []
        if ry0 < by0:
            ring_samples.append(small[ry0:by0, rx0:rx1].reshape(-1, 3))
        if by1 < ry1:
            ring_samples.append(small[by1:ry1, rx0:rx1].reshape(-1, 3))
        if rx0 < bx0:
            ring_samples.append(small[by0:by1, rx0:bx0].reshape(-1, 3))
        if bx1 < rx1:
            ring_samples.append(small[by0:by1, bx1:rx1].reshape(-1, 3))
        if ring_samples:
            ring_cat = np.concatenate(ring_samples, axis=0)
            border_mean = ring_cat.mean(axis=0)
        else:
            border_mean = small.mean(axis=(0, 1))

        # Avoid overlapping target_box itself, explicit avoid_boxes, and typical top-right watermark corners
        blocked: List[Tuple[float, float, float, float]] = [(max(0.0, tx - 0.01), max(0.0, ty - 0.01), min(1.0, tw + 0.02), min(1.0, th + 0.02))]
        for ab in (avoid_boxes or []):
            if not isinstance(ab, dict):
                continue
            try:
                blocked.append((
                    float(ab.get("x_percent") or 0.0),
                    float(ab.get("y_percent") or 0.0),
                    float(ab.get("width_percent") or 0.1),
                    float(ab.get("height_percent") or 0.05),
                ))
            except (TypeError, ValueError):
                continue

        x_cands_raw = [
            tx,
            max(0.015, tx - 0.12),
            min(max_x, tx + 0.12),
            0.02,
            max(0.02, (0.98 - tw) * 0.5),
            max(0.02, 0.98 - tw),
        ]
        x_cands = sorted(set(round(max(0.01, min(max_x, xc)), 4) for xc in x_cands_raw))

        y_cands_raw = [
            ty,
            ty - th - default_gap,
            ty - th - 0.045,
            ty - th - 0.095,
            ty - 2.0 * th - 0.055,
            ty + th + default_gap,
            ty + th + 0.045,
            0.015,
            0.045,
            0.12,
            0.22,
            0.34,
            0.48,
            0.84,
            0.89,
            max(0.015, max_y - 0.01),
        ]
        y_cands = sorted(set(round(max(0.01, min(max_y, yc)), 4) for yc in y_cands_raw if 0.0 <= yc <= max_y + 0.01))
        if not y_cands:
            y_cands = [fallback_y]

        target_area = tw * th
        best_cost = float("inf")
        best_xy: Optional[Tuple[float, float]] = None

        for cy in y_cands:
            for cx in x_cands:
                # Reject overlapping with target box or OCR/avoid regions
                hit_blocked = False
                for bx, by, bw_b, bh_b in blocked:
                    ov = _rect_overlap_area(cx, cy, tw, th, bx, by, bw_b, bh_b)
                    if ov > max(1e-5, target_area * 0.05):
                        hit_blocked = True
                        break
                if hit_blocked:
                    continue

                px0 = max(0, min(sw - 4, int(round(cx * sw))))
                py0 = max(0, min(sh - 4, int(round(cy * sh))))
                px1 = max(px0 + 3, min(sw, int(round((cx + tw) * sw))))
                py1 = max(py0 + 3, min(sh, int(round((cy + th) * sh))))
                patch_rgb = small[py0:py1, px0:px1]
                patch_e = edges[py0:py1, px0:px1]
                if patch_e.size < 4:
                    continue

                edge_mean = float(patch_e.mean())
                edge_p95 = float(np.percentile(patch_e, 95))
                cand_std = float(patch_rgb.std())
                cand_mean = patch_rgb.mean(axis=(0, 1))
                color_diff = float(np.linalg.norm(cand_mean - border_mean))
                dist_y = abs((cy + th * 0.5) - (ty + th * 0.5))
                dist_x = abs((cx + tw * 0.5) - (tx + tw * 0.5))
                # Penalize any localized foreground intrusion (p95 edges) + dead-center subject/face zone unless genuinely flat
                mid_cx, mid_cy = cx + tw * 0.5, cy + th * 0.5
                face_pen = 6.0 if (cand_std > 7.5 and 0.25 <= mid_cx <= 0.75 and 0.18 <= mid_cy <= 0.56) else 0.0
                cost = edge_mean * 2.2 + edge_p95 * 2.4 + cand_std * 2.2 + color_diff * 0.45 + dist_y * 3.0 + dist_x * 1.5 + face_pen
                if cost < best_cost:
                    best_cost = cost
                    best_xy = (round(cx, 4), round(cy, 4))

        return best_xy if best_xy is not None else (fallback_x, fallback_y)
    except Exception:
        return fallback_x, fallback_y


def attach_clean_patch_sources(
    video_path: str,
    boxes: List[Dict[str, Any]],
    *,
    duration_sec: float = 0.0,
    avoid_boxes: Optional[List[Dict[str, Any]]] = None,
    force: bool = False,
) -> List[Dict[str, Any]]:
    """Populate `patch_src_x_percent` and `patch_src_y_percent` on subtitle mask boxes from representative clean frames."""
    if not boxes:
        return []
    out: List[Dict[str, Any]] = [dict(b) for b in boxes if isinstance(b, dict)]
    if not out:
        return out

    needs = [
        b for b in out
        if force
        or b.get("patch_src_x_percent") is None
        or b.get("patch_src_y_percent") is None
        or float(b.get("patch_src_x_percent", -1.0)) < 0.0
        or float(b.get("patch_src_y_percent", -1.0)) < 0.0
    ]
    if not needs:
        return out

    frame_cache: Dict[float, Any] = {}
    cap = None
    try:
        if video_path and os.path.exists(video_path):
            import cv2
            cap = cv2.VideoCapture(str(video_path))
    except Exception:
        cap = None

    def _read_at(sec: float) -> Any:
        key = round(max(0.0, sec), 1)
        if key in frame_cache:
            return frame_cache[key]
        if cap is None or not cap.isOpened():
            return None
        try:
            cap.set(cv2.CAP_PROP_POS_MSEC, key * 1000.0)
            ok, frm = cap.read()
            if ok and frm is not None:
                # Keep cache bounded
                if len(frame_cache) >= 8:
                    frame_cache.clear()
                frame_cache[key] = frm
                return frm
        except Exception:
            pass
        return None

    mid_default = max(0.2, (float(duration_sec or 4.0)) * 0.35)
    try:
        # For cohesive multi-track streams anchored near the same row, compute consensus clean source patch across 2-3 keyframes first
        for b in needs:
            s_t = b.get("start_sec")
            e_t = b.get("end_sec")
            ts = ((float(s_t) + float(e_t)) * 0.5) if (s_t is not None and e_t is not None) else mid_default
            if duration_sec and duration_sec > 0.4:
                ts = max(0.1, min(float(duration_sec) - 0.1, ts))
            frm = _read_at(ts)
            if frm is None and mid_default != ts:
                frm = _read_at(mid_default)
            px, py = pick_clean_patch_source_for_box(frm, b, avoid_boxes=avoid_boxes or out)
            b["patch_src_x_percent"] = px
            b["patch_src_y_percent"] = py
    finally:
        try:
            if cap is not None:
                cap.release()
        except Exception:
            pass
    return out

