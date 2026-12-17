"""Fast, high-CTR, 3-Layer CJK-Clean Reup Video Cover Generator.

Supports:
- `yellow_pill`: Keyframe + bright yellow rounded pill (`#FFE135`) with bold black Vietnamese text.
- `yellow_outline`: Keyframe + vivid yellow bold text (`#FFE135`) with thick black outline (no pill box).
- `raw_frame`: Clean keyframe only.

3-Layer Anti-Chinese Protection (`sanitize_cjk=True`):
1. Smart Clean-Keyframe Selection: Scans multiple candidate frames across the video and prefers 0-CJK sharp frames.
2. Auto-Sanitize Remaining CJK Regions: Removes any lingering CJK titles/notes/subtitles via same-frame clean patch
   cloning (`pick_clean_patch_source_for_box`) or OpenCV `INPAINT_TELEA` + soft border feathering.
3. Post-Audit QA Gate: Re-verifies final thumbnail with EasyOCR; triggers a 2nd strong cleanup pass or optional
   clean Gemini AI fallback if CJK text remains, and records `thumbnail_cjk_clean` metadata.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\tahomabd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
)


def _resolve_bold_font(size: int):
    from PIL import ImageFont

    sz = max(14, int(size))
    base_dir = Path(__file__).resolve().parent.parent
    local_fonts = list((base_dir / "assets" / "fonts").glob("*.ttf")) if (base_dir / "assets" / "fonts").is_dir() else []
    for cand in [*local_fonts, *_FONT_CANDIDATES]:
        p = str(cand)
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, sz)
            except Exception:
                continue
    return ImageFont.load_default()


def _clean_cover_title(title: str) -> str:
    raw = str(title or "").strip()
    raw = re.sub(r"^(?:🎬\s*)?(?:TIÊU ĐỀ|Tiêu đề|Topic|Chủ đề)\s*:\s*", "", raw, flags=re.IGNORECASE).strip()
    raw = " ".join(raw.split())
    return raw


def _parse_hex_rgb(hex_color: str, default: Tuple[int, int, int] = (255, 225, 53)) -> Tuple[int, int, int]:
    h = str(hex_color or "").strip().lstrip("#")
    if len(h) == 6:
        try:
            return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        except ValueError:
            pass
    return default


def _probe_duration(ffmpeg_exe: str, video_path: str) -> float:
    try:
        import reup_pipeline
        info = reup_pipeline.probe_video_info(video_path) or {}
        return float(info.get("duration") or 0.0)
    except Exception:
        return 0.0


def _contains_cjk_chars(text: str) -> int:
    """Count Han / CJK ideographs in `text` (Vietnamese uses Latin diacritics, never CJK ideographs)."""
    cnt = 0
    for ch in str(text or ""):
        if ("\u4e00" <= ch <= "\u9fff") or ("\u3400" <= ch <= "\u4dbf") or ("\uf900" <= ch <= "\ufaff"):
            cnt += 1
    return cnt


def _scan_cjk_boxes_rgb(rgb_img: Any, *, max_w: int = 960, min_conf: float = 0.06) -> List[Dict[str, Any]]:
    """Scan an entire PIL RGB image (or numpy RGB array) for Chinese/CJK text regions using EasyOCR."""
    try:
        import numpy as np
        from PIL import Image
        from reup_studio.subtitle_detector import _get_easyocr_reader
    except Exception:
        return []

    reader = _get_easyocr_reader()
    if reader is None:
        return []

    if isinstance(rgb_img, Image.Image):
        im = rgb_img.convert("RGB")
        orig_w, orig_h = im.size
        arr = np.asarray(im)
    else:
        arr = np.asarray(rgb_img)
        if arr.ndim < 2:
            return []
        orig_h, orig_w = arr.shape[:2]
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)

    if orig_w < 24 or orig_h < 24:
        return []

    scale = 1.0
    work_arr = arr
    if orig_w > max_w:
        scale = float(max_w) / float(orig_w)
        nw = max(48, int(round(orig_w * scale)))
        nh = max(48, int(round(orig_h * scale)))
        try:
            import cv2
            work_arr = cv2.resize(arr, (nw, nh), interpolation=cv2.INTER_AREA)
        except Exception:
            work_arr = np.asarray(Image.fromarray(arr).resize((nw, nh), Image.Resampling.BILINEAR))

    try:
        try:
            raw_hits = reader.readtext(work_arr, detail=1, paragraph=False, min_size=10, text_threshold=0.50)
        except TypeError:
            raw_hits = reader.readtext(work_arr, detail=1, paragraph=False)
    except Exception:
        return []

    boxes: List[Dict[str, Any]] = []
    inv = 1.0 / max(1e-6, scale)
    for pt_box, txt, conf in (raw_hits or []):
        c_val = float(conf or 0.0)
        t_clean = str(txt or "").strip()
        cjk_cnt = _contains_cjk_chars(t_clean)
        if cjk_cnt <= 0:
            continue
        if cjk_cnt == 1 and c_val < max(0.20, min_conf):
            continue
        if c_val < min_conf and cjk_cnt < 2:
            continue
        xs = [float(p[0]) * inv for p in pt_box]
        ys = [float(p[1]) * inv for p in pt_box]
        x1 = max(0, min(orig_w - 2, int(round(min(xs)))))
        y1 = max(0, min(orig_h - 2, int(round(min(ys)))))
        x2 = max(x1 + 2, min(orig_w, int(round(max(xs)))))
        y2 = max(y1 + 2, min(orig_h, int(round(max(ys)))))
        boxes.append({
            "x1": x1,
            "y1": y1,
            "x2": x2,
            "y2": y2,
            "x_percent": round(x1 / float(orig_w), 4),
            "y_percent": round(y1 / float(orig_h), 4),
            "width_percent": round((x2 - x1) / float(orig_w), 4),
            "height_percent": round((y2 - y1) / float(orig_h), 4),
            "text": t_clean,
            "conf": round(c_val, 3),
            "cjk_count": cjk_cnt,
        })
    return boxes


def _merge_cjk_boxes_for_cleaning(boxes: List[Dict[str, Any]], w: int, h: int) -> List[Dict[str, Any]]:
    """Expand slightly and merge nearby/same-row CJK glyph hits into clean rectangular regions."""
    if not boxes:
        return []
    merged: List[Dict[str, Any]] = []
    for b in sorted(boxes, key=lambda item: (item["y1"], item["x1"])):
        bh = max(12, b["y2"] - b["y1"])
        bw = max(12, b["x2"] - b["x1"])
        pad_x = max(8, min(22, int(round(bh * 0.30))))
        pad_y = max(6, min(18, int(round(bh * 0.25))))
        nx1 = max(0, b["x1"] - pad_x)
        ny1 = max(0, b["y1"] - pad_y)
        nx2 = min(w, b["x2"] + pad_x)
        ny2 = min(h, b["y2"] + pad_y)

        did_merge = False
        for m in merged:
            # Merge boxes on roughly same band whose intervals touch/overlap horizontally
            y_ov = min(ny2, m["y2"]) - max(ny1, m["y1"])
            min_h = min(ny2 - ny1, m["y2"] - m["y1"])
            x_gap = max(nx1 - m["x2"], m["x1"] - nx2)
            if y_ov >= min_h * 0.45 and x_gap <= max(24, int(round(w * 0.035))):
                m["x1"] = min(m["x1"], nx1)
                m["y1"] = min(m["y1"], ny1)
                m["x2"] = max(m["x2"], nx2)
                m["y2"] = max(m["y2"], ny2)
                m["x_percent"] = round(m["x1"] / float(w), 4)
                m["y_percent"] = round(m["y1"] / float(h), 4)
                m["width_percent"] = round((m["x2"] - m["x1"]) / float(w), 4)
                m["height_percent"] = round((m["y2"] - m["y1"]) / float(h), 4)
                m["cjk_count"] += int(b.get("cjk_count") or 1)
                m["raw_boxes"].append(dict(b))
                did_merge = True
                break
        if not did_merge:
            merged.append({
                "x1": nx1,
                "y1": ny1,
                "x2": nx2,
                "y2": ny2,
                "x_percent": round(nx1 / float(w), 4),
                "y_percent": round(ny1 / float(h), 4),
                "width_percent": round((nx2 - nx1) / float(w), 4),
                "height_percent": round((ny2 - ny1) / float(h), 4),
                "cjk_count": int(b.get("cjk_count") or 1),
                "raw_boxes": [dict(b)],
            })
    return merged


def sanitize_thumbnail_image(
    rgb_img: Any,
    *,
    ocr_boxes: Optional[List[Dict[str, Any]]] = None,
    strong_pass: bool = False,
) -> Tuple[Any, int, List[Dict[str, Any]]]:
    """Layer 2: Remove detected CJK text regions cleanly using smooth patch-clone or OpenCV Telea inpainting."""
    import numpy as np
    from PIL import Image, ImageFilter

    im = rgb_img.convert("RGB") if isinstance(rgb_img, Image.Image) else Image.fromarray(np.asarray(rgb_img)).convert("RGB")
    w, h = im.size
    boxes = list(ocr_boxes) if ocr_boxes is not None else _scan_cjk_boxes_rgb(im)
    if not boxes:
        return im, 0, []

    targets = _merge_cjk_boxes_for_cleaning(boxes, w, h)
    arr = np.asarray(im, dtype=np.uint8).copy()
    orig_arr = arr.copy()
    healed_cnt = 0

    try:
        import cv2
        has_cv2 = True
    except Exception:
        cv2 = None
        has_cv2 = False

    try:
        from reup_studio import subtitle_detector as _sd
    except Exception:
        _sd = None

    try:
        import reup_pipeline as _rp
    except Exception:
        _rp = None

    for tgt in targets:
        rx1, ry1, rx2, ry2 = tgt["x1"], tgt["y1"], tgt["x2"], tgt["y2"]
        rw, rh = rx2 - rx1, ry2 - ry1
        if rw < 6 or rh < 6:
            continue

        used_clean_patch = False
        # Strategy A: Use clean same-frame patch ONLY when a truly calm, edge-free background patch exists
        if not strong_pass and _sd is not None and _rp is not None and rw >= 16 and rh >= 12 and rw <= int(w * 0.85):
            try:
                px, py = _sd.pick_clean_patch_source_for_box(orig_arr, tgt, avoid_boxes=targets)
                sx1 = max(0, min(w - rw, int(round(px * w))))
                sy1 = max(0, min(h - rh, int(round(py * h))))
                if max(sx1, rx1) >= min(sx1 + rw, rx2) or max(sy1, ry1) >= min(sy1 + rh, ry2):
                    src_patch = orig_arr[sy1:sy1 + rh, sx1:sx1 + rw].astype(np.float32)
                    p_gray = src_patch.mean(axis=2)
                    p_edges = np.abs(np.diff(p_gray, axis=1, prepend=p_gray[:, :1])) + np.abs(np.diff(p_gray, axis=0, prepend=p_gray[:1, :]))
                    p_std = float(src_patch.std())
                    p_edge_p95 = float(np.percentile(p_edges, 95))
                    # Sample clean outer ring around target box
                    ring_pad = 6
                    oy0, oy1 = max(0, ry1 - ring_pad), min(h, ry2 + ring_pad)
                    ox0, ox1 = max(0, rx1 - ring_pad), min(w, rx2 + ring_pad)
                    ring_mean = orig_arr[oy0:oy1, ox0:ox1].reshape(-1, 3).mean(axis=0)
                    c_diff = float(np.linalg.norm(src_patch.mean(axis=(0, 1)) - ring_mean))
                    if p_std <= 14.0 and p_edge_p95 <= 22.0 and c_diff <= 28.0:
                        f_px = max(6, min(12, int(round(min(rw, rh) * 0.22))))
                        alpha_im = _rp._build_feathered_alpha_mask_image(rw, rh, f_px)
                        alpha = (np.asarray(alpha_im, dtype=np.float32) / 255.0)[:, :, None]
                        roi = arr[ry1:ry2, rx1:rx2].astype(np.float32)
                        blended = src_patch * alpha + roi * (1.0 - alpha)
                        arr[ry1:ry2, rx1:rx2] = np.clip(blended, 0, 255).astype(np.uint8)
                        used_clean_patch = True
                        healed_cnt += 1
            except Exception:
                used_clean_patch = False

        if used_clean_patch:
            continue

        # Strategy B: OpenCV INPAINT_TELEA over dilated CJK strokes (with blurred backdrop blend on strong_pass)
        if has_cv2 and cv2 is not None:
            try:
                margin = 16 if strong_pass else 12
                cx1 = max(0, rx1 - margin)
                cy1 = max(0, ry1 - margin)
                cx2 = min(w, rx2 + margin)
                cy2 = min(h, ry2 + margin)
                roi = arr[cy1:cy2, cx1:cx2]
                rh_c, rw_c = roi.shape[:2]
                mask = np.zeros((rh_c, rw_c), dtype=np.uint8)
                # Fill tight CJK sub-boxes inside ROI (dilated so stroke halos/outlines disappear cleanly)
                for rb in (tgt.get("raw_boxes") or [tgt]):
                    bx1 = max(0, int(rb["x1"]) - cx1 - (8 if strong_pass else 5))
                    by1 = max(0, int(rb["y1"]) - cy1 - (8 if strong_pass else 5))
                    bx2 = min(rw_c, int(rb["x2"]) - cx1 + (8 if strong_pass else 5))
                    by2 = min(rh_c, int(rb["y2"]) - cy1 + (8 if strong_pass else 5))
                    if bx2 > bx1 and by2 > by1:
                        mask[by1:by2, bx1:bx2] = 255
                if mask.max() == 0:
                    mask[max(0, ry1 - cy1):max(1, ry2 - cy1), max(0, rx1 - cx1):max(1, rx2 - cx1)] = 255

                bgr = cv2.cvtColor(roi, cv2.COLOR_RGB2BGR)
                inpainted = cv2.inpaint(bgr, mask, 7 if strong_pass else 5, cv2.INPAINT_TELEA)
                inpainted_rgb = cv2.cvtColor(inpainted, cv2.COLOR_BGR2RGB).astype(np.float32)

                if strong_pass:
                    # Mild natural soften inside core to eliminate any faint residual glyph ghost
                    blur_rad = max(5, min(19, int(round(min(rw, rh) * 0.16)) | 1))
                    soft_rgb = cv2.GaussianBlur(inpainted_rgb, (blur_rad, blur_rad), 0)
                    inpainted_rgb = inpainted_rgb * 0.45 + soft_rgb * 0.55

                # Feather outer mask boundary smoothly into surrounding pixels
                feather_k = 11 if strong_pass else 7
                alpha_m = cv2.GaussianBlur(mask.astype(np.float32) / 255.0, (feather_k, feather_k), 0)[:, :, None]
                # Ensure inner 100% mask core remains opaque
                core_m = (mask > 0).astype(np.float32)[:, :, None]
                eff_a = np.maximum(alpha_m, core_m * 0.96)
                out_roi = inpainted_rgb * eff_a + roi.astype(np.float32) * (1.0 - eff_a)
                arr[cy1:cy2, cx1:cx2] = np.clip(out_roi, 0, 255).astype(np.uint8)
                healed_cnt += 1
                continue
            except Exception:
                pass

        # Pure PIL Gaussian soften fallback if OpenCV unavailable
        try:
            sub_im = Image.fromarray(arr).crop((rx1, ry1, rx2, ry2))
            rad = max(6.0, min(18.0, min(rw, rh) * 0.25))
            soft_im = sub_im.filter(ImageFilter.GaussianBlur(radius=rad))
            arr[ry1:ry2, rx1:rx2] = np.asarray(soft_im, dtype=np.uint8)
            healed_cnt += 1
        except Exception:
            pass

    return Image.fromarray(arr, mode="RGB"), healed_cnt, targets


def _extract_candidate_frames(ffmpeg_exe: str, video_path: str, duration_sec: float, tmp_dir: str) -> List[Path]:
    """Extract evenly spaced candidate frames across `[8% .. 84%]` using OpenCV fast-seek or FFmpeg fallback."""
    dur = float(duration_sec or 0.0)
    if dur <= 0.5:
        dur = _probe_duration(ffmpeg_exe, video_path)
    if dur > 2.5:
        ratios = (0.08, 0.16, 0.24, 0.34, 0.44, 0.56, 0.68, 0.80)
        timestamps = [max(0.4, min(dur - 0.35, dur * r)) for r in ratios]
    else:
        timestamps = [max(0.1, min(dur - 0.1, dur * r)) for r in (0.20, 0.50, 0.80)] if dur > 0.3 else [0.2]

    # Deduplicate near-identical timestamps
    uniq_ts: List[float] = []
    for ts in timestamps:
        if not uniq_ts or abs(ts - uniq_ts[-1]) >= 0.25:
            uniq_ts.append(ts)

    out_paths: List[Path] = []
    try:
        import cv2
        cap = cv2.VideoCapture(str(video_path))
        if cap is not None and cap.isOpened():
            for idx, ts in enumerate(uniq_ts):
                cap.set(cv2.CAP_PROP_POS_MSEC, ts * 1000.0)
                ok, frm = cap.read()
                if ok and frm is not None and frm.size > 0:
                    out_p = Path(tmp_dir) / f"cand_{idx}.jpg"
                    cv2.imwrite(str(out_p), frm, [int(cv2.IMWRITE_JPEG_QUALITY), 93])
                    if out_p.is_file() and out_p.stat().st_size > 800:
                        out_paths.append(out_p)
            cap.release()
    except Exception:
        out_paths = []

    if out_paths:
        return out_paths

    for idx, ts in enumerate(uniq_ts):
        out_p = Path(tmp_dir) / f"cand_{idx}.jpg"
        cmd = [
            ffmpeg_exe, "-y", "-nostdin",
            "-ss", f"{ts:.2f}",
            "-i", str(video_path),
            "-frames:v", "1",
            "-q:v", "2",
            str(out_p),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=18)
            if res.returncode == 0 and out_p.is_file() and out_p.stat().st_size > 800:
                out_paths.append(out_p)
        except Exception:
            continue
    return out_paths


def _pick_sharpest_frame(
    ffmpeg_exe: str,
    video_path: str,
    duration_sec: float,
    tmp_dir: str,
    *,
    sanitize_cjk: bool = True,
) -> Optional[Path]:
    """Layer 1: Pre-rank candidates by brightness/sharpness, then scan OCR sharpest-first and stop early on 0-CJK."""
    from PIL import Image, ImageFilter, ImageStat

    cand_paths = _extract_candidate_frames(ffmpeg_exe, video_path, duration_sec, tmp_dir)
    if not cand_paths:
        return None

    pre_scored: List[Tuple[int, float, Path]] = []
    for out_p in cand_paths:
        try:
            with Image.open(out_p) as im:
                gray = im.convert("L")
                mean_luma = float(ImageStat.Stat(gray).mean[0])
                edge_mean = float(ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0])
                luma_ok = 20.0 <= mean_luma <= 240.0
                sharp_score = edge_mean * (1.0 if luma_ok else 0.22)
                pre_scored.append((1 if luma_ok else 0, round(sharp_score, 3), out_p))
        except Exception:
            continue

    if not pre_scored:
        return None
    pre_scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if not sanitize_cjk:
        return pre_scored[0][2]

    candidates: List[Tuple[Tuple[int, float, float], Path]] = []
    for luma_flag, sharp_score, out_p in pre_scored:
        try:
            with Image.open(out_p) as im:
                rgb = im.convert("RGB")
                w, h = rgb.size
                cjk_boxes = _scan_cjk_boxes_rgb(rgb, max_w=640)
                cjk_cnt = sum(int(b.get("cjk_count") or 1) for b in cjk_boxes)
                cjk_area_ratio = sum(
                    max(0, b["x2"] - b["x1"]) * max(0, b["y2"] - b["y1"]) for b in cjk_boxes
                ) / float(max(1, w * h))
                has_clean_luma_zero_cjk = 1 if (cjk_cnt == 0 and luma_flag == 1) else 0
                if has_clean_luma_zero_cjk == 1:
                    # Since pre_scored is strictly sorted brightest & sharpest first, the 1st 0-CJK frame is optimal
                    return out_p
                rank_key = (0, -round(cjk_area_ratio, 4), sharp_score)
                candidates.append((rank_key, out_p))
        except Exception:
            continue

    if not candidates:
        return pre_scored[0][2]
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _wrap_cover_lines(draw, text: str, max_width: int, base_font_size: int, *, stroke_w: int = 0):
    words = text.split()
    if not words:
        return [], _resolve_bold_font(base_font_size)

    for scale in (1.0, 0.88, 0.78, 0.68):
        fsz = max(24, int(round(base_font_size * scale)))
        font = _resolve_bold_font(fsz)
        lines: List[str] = []
        cur = ""
        for w in words:
            cand = w if not cur else f"{cur} {w}"
            bbox = draw.textbbox((0, 0), cand, font=font, stroke_width=stroke_w)
            tw = bbox[2] - bbox[0]
            if tw <= max_width or not cur:
                cur = cand
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) <= 3 or scale <= 0.69:
            # Cap at 3 lines so badge never consumes the whole screen
            if len(lines) > 3:
                lines = lines[:2] + [" ".join(lines[2:])]
            return lines, font

    return [text], _resolve_bold_font(base_font_size)


def _draw_cover_title_overlay(
    rgb_img: Any,
    clean_title: str,
    *,
    style: str,
    pos: str,
    label_bg_color: str,
    label_text_color: str,
) -> Tuple[Any, List[str], Optional[Tuple[int, int, int, int]]]:
    """Composite `yellow_pill` or `yellow_outline` Vietnamese cover headline onto `rgb_img`."""
    from PIL import Image, ImageDraw

    if not clean_title or style == "raw_frame":
        return rgb_img, [], None

    w, h = rgb_img.size
    rgba = rgb_img.convert("RGBA")
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    if style == "yellow_outline":
        # Direct vivid yellow text (#FFE135) with thick crisp black outline & drop shadow (Option A1)
        base_font_sz = max(34, int(round(w * 0.068)))
        stroke_w = max(5, min(14, int(round(base_font_sz * 0.14))))
        max_text_w = int(w * 0.86)
        lines, font = _wrap_cover_lines(draw, clean_title, max_text_w, base_font_sz, stroke_w=stroke_w)
        eff_fsz = getattr(font, "size", base_font_sz)
        eff_stroke = max(4, min(14, int(round(eff_fsz * 0.14))))

        line_heights: List[int] = []
        line_widths: List[int] = []
        for ln in lines:
            bb = draw.textbbox((0, 0), ln, font=font, stroke_width=eff_stroke)
            line_widths.append(max(1, bb[2] - bb[0]))
            line_heights.append(max(24, bb[3] - bb[1]))

        line_gap = max(10, int(round(eff_fsz * 0.25)))
        total_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)
        if pos == "center":
            anchor_y = int(h * 0.48) - total_h // 2
        elif pos == "lower_mid":
            anchor_y = int(h * 0.72) - total_h // 2
        else:
            anchor_y = int(h * 0.22) - total_h // 2
        start_y = max(int(h * 0.08), min(h - total_h - int(h * 0.10), anchor_y))

        yellow_rgb = _parse_hex_rgb(label_bg_color, (255, 225, 53))
        shadow_off = max(3, int(round(w * 0.004)))
        cur_y = start_y
        max_lw = max(line_widths, default=120)
        box_x1 = max(0, (w - max_lw) // 2 - 12)
        box_x2 = min(w, (w + max_lw) // 2 + 12)
        box_y1 = max(0, start_y - 10)
        for idx, ln in enumerate(lines):
            bb = draw.textbbox((0, 0), ln, font=font, stroke_width=eff_stroke)
            lw = bb[2] - bb[0]
            tx = (w - lw) // 2 - bb[0]
            ty = cur_y - bb[1]
            draw.text(
                (tx + shadow_off, ty + shadow_off),
                ln, font=font, fill=(0, 0, 0, 185),
                stroke_width=eff_stroke, stroke_fill=(0, 0, 0, 185),
            )
            draw.text(
                (tx, ty),
                ln, font=font, fill=(*yellow_rgb, 255),
                stroke_width=eff_stroke, stroke_fill=(0, 0, 0, 255),
            )
            cur_y += line_heights[idx] + line_gap

        box_y2 = min(h, cur_y + 10)
        composed = Image.alpha_composite(rgba, overlay).convert("RGB")
        return composed, lines, (box_x1, box_y1, box_x2, box_y2)

    # Default: `yellow_pill`
    base_font_sz = max(28, int(round(w * 0.056)))
    max_text_w = int(w * 0.78)
    lines, font = _wrap_cover_lines(draw, clean_title, max_text_w, base_font_sz)

    line_heights = []
    line_widths = []
    for ln in lines:
        bb = draw.textbbox((0, 0), ln, font=font)
        line_widths.append(max(1, bb[2] - bb[0]))
        line_heights.append(max(20, bb[3] - bb[1]))

    line_gap = max(8, int(round(base_font_sz * 0.28)))
    text_block_w = max(line_widths, default=120)
    text_block_h = sum(line_heights) + line_gap * max(0, len(lines) - 1)

    pad_x = max(24, int(round(w * 0.045)))
    pad_y = max(18, int(round(h * 0.018)))
    pill_w = min(int(w * 0.90), text_block_w + pad_x * 2)
    pill_h = text_block_h + pad_y * 2

    pill_x1 = max(int(w * 0.05), (w - pill_w) // 2)
    pill_x2 = min(w - int(w * 0.05), pill_x1 + pill_w)

    if pos == "center":
        anchor_y = int(h * 0.48) - pill_h // 2
    elif pos == "lower_mid":
        anchor_y = int(h * 0.62) - pill_h // 2
    else:
        anchor_y = int(h * 0.24) - pill_h // 2

    pill_y1 = max(int(h * 0.08), min(h - pill_h - int(h * 0.14), anchor_y))
    pill_y2 = pill_y1 + pill_h

    radius = max(14, min(36, int(round(w * 0.026))))
    bg_rgb = _parse_hex_rgb(label_bg_color, (255, 225, 53))
    txt_rgb = _parse_hex_rgb(label_text_color, (17, 17, 17))

    shadow_off = max(4, int(round(w * 0.006)))
    draw.rounded_rectangle(
        [pill_x1 + shadow_off, pill_y1 + shadow_off, pill_x2 + shadow_off, pill_y2 + shadow_off],
        radius=radius,
        fill=(0, 0, 0, 85),
    )
    draw.rounded_rectangle(
        [pill_x1, pill_y1, pill_x2, pill_y2],
        radius=radius,
        fill=(*bg_rgb, 250),
    )

    cur_y = pill_y1 + pad_y
    center_x = (pill_x1 + pill_x2) // 2
    for idx, ln in enumerate(lines):
        bb = draw.textbbox((0, 0), ln, font=font)
        lw = bb[2] - bb[0]
        tx = center_x - lw // 2 - bb[0]
        ty = cur_y - bb[1]
        draw.text((tx, ty), ln, font=font, fill=(*txt_rgb, 255))
        cur_y += line_heights[idx] + line_gap

    composed = Image.alpha_composite(rgba, overlay).convert("RGB")
    return composed, lines, (pill_x1, pill_y1, pill_x2, pill_y2)


def _filter_non_title_cjk(boxes: List[Dict[str, Any]], title_rect: Optional[Tuple[int, int, int, int]]) -> List[Dict[str, Any]]:
    if not boxes or not title_rect:
        return boxes
    tx1, ty1, tx2, ty2 = title_rect
    out: List[Dict[str, Any]] = []
    for b in boxes:
        bx1, by1, bx2, by2 = b["x1"], b["y1"], b["x2"], b["y2"]
        ix1, iy1 = max(tx1, bx1), max(ty1, by1)
        ix2, iy2 = min(tx2, bx2), min(ty2, by2)
        b_area = max(1, (bx2 - bx1) * (by2 - by1))
        ov = max(0, ix2 - ix1) * max(0, iy2 - iy1)
        inside_title = (ov / float(b_area)) >= 0.70
        # Exclude weak false-positive strokes hallucinated inside our rendered Vietnamese title letters
        if inside_title and (int(b.get("cjk_count") or 0) < 2 or float(b.get("conf") or 0.0) < 0.45):
            continue
        out.append(b)
    return out


def generate_reup_cover(
    video_path: str,
    title: str,
    out_jpg: str,
    *,
    cover_style: str = "yellow_pill",
    label_position: str = "upper",
    label_bg_color: str = "#FFE135",
    label_text_color: str = "#111111",
    ffmpeg_exe: str = "",
    duration_sec: float = 0.0,
    sanitize_cjk: bool = True,
    fallback_to_gemini_on_cjk: bool = True,
) -> Dict[str, Any]:
    """Generate a high-CTR, CJK-clean cover JPEG (`yellow_pill`, `yellow_outline`, or `raw_frame`)."""
    from PIL import Image

    if not video_path or not os.path.isfile(video_path):
        return {"ok": False, "error": "missing_video"}

    if not ffmpeg_exe:
        try:
            import reup_pipeline
            ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = "ffmpeg"

    style = str(cover_style or "yellow_pill").strip().lower()
    if style not in ("yellow_pill", "yellow_outline", "raw_frame"):
        style = "yellow_pill"

    pos = str(label_position or "upper").strip().lower()
    if pos not in ("upper", "center", "lower_mid"):
        pos = "upper"

    clean_title = _clean_cover_title(title)
    os.makedirs(os.path.dirname(os.path.abspath(out_jpg)), exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="reup_cover_") as tmp_dir:
        best_frame = _pick_sharpest_frame(
            ffmpeg_exe, video_path, duration_sec, tmp_dir, sanitize_cjk=bool(sanitize_cjk)
        )
        if best_frame is None:
            return {"ok": False, "error": "frame_extract_failed"}

        with Image.open(best_frame) as im:
            rgb_base = im.convert("RGB")
            w, h = rgb_base.size

            src_cjk_boxes: List[Dict[str, Any]] = []
            healed_total = 0
            clean_base = rgb_base
            qa_reason = "clean_frame_0_cjk"

            if sanitize_cjk:
                src_cjk_boxes = _scan_cjk_boxes_rgb(rgb_base)
                if src_cjk_boxes:
                    clean_base, healed_1, _ = sanitize_thumbnail_image(rgb_base, ocr_boxes=src_cjk_boxes, strong_pass=False)
                    healed_total += healed_1
                    qa_reason = "sanitized_0_cjk"

            composed, lines, title_rect = _draw_cover_title_overlay(
                clean_base, clean_title,
                style=style, pos=pos, label_bg_color=label_bg_color, label_text_color=label_text_color,
            )

            cjk_clean = True
            if sanitize_cjk:
                post_boxes = _filter_non_title_cjk(_scan_cjk_boxes_rgb(composed), title_rect)
                if post_boxes:
                    # 2nd strong cleanup pass directly on clean_base for lingering CJK hits, then re-draw title
                    clean_base, healed_2, _ = sanitize_thumbnail_image(clean_base, ocr_boxes=post_boxes, strong_pass=True)
                    healed_total += healed_2
                    composed, lines, title_rect = _draw_cover_title_overlay(
                        clean_base, clean_title,
                        style=style, pos=pos, label_bg_color=label_bg_color, label_text_color=label_text_color,
                    )
                    final_boxes = _filter_non_title_cjk(_scan_cjk_boxes_rgb(composed), title_rect)
                    if not final_boxes:
                        qa_reason = "second_pass_0_cjk"
                    else:
                        cjk_clean = False
                        qa_reason = "residual_cjk_warning"

            # Optional Layer 3 clean Gemini fallback when persistent CJK text could not be removed from video frames
            if sanitize_cjk and not cjk_clean and fallback_to_gemini_on_cjk:
                try:
                    import thumbnail_ai
                    if thumbnail_ai._get_gemini_keys():
                        ai_res = thumbnail_ai.generate_gemini_thumbnail(
                            clean_title or title or "Video",
                            out_jpg,
                            video_path=None,
                            require_ai_image=True,
                        )
                        if ai_res.get("ok") and os.path.isfile(out_jpg):
                            with Image.open(out_jpg) as ai_im:
                                ai_rem = _scan_cjk_boxes_rgb(ai_im.convert("RGB"))
                            if not ai_rem:
                                return {
                                    "ok": True,
                                    "source": ai_res.get("source") or "gemini_ai_clean_fallback",
                                    "cover_style": "gemini_ai",
                                    "label_position": pos,
                                    "label_bg_color": label_bg_color,
                                    "lines": lines,
                                    "thumbnail_cjk_clean": True,
                                    "thumbnail_cjk_source_count": len(src_cjk_boxes),
                                    "thumbnail_cjk_healed_count": healed_total,
                                    "thumbnail_qa_reason": "gemini_ai_clean_fallback",
                                }
                except Exception:
                    pass

            composed.save(out_jpg, format="JPEG", quality=92)

    src_tag = (
        "raw_frame" if (style == "raw_frame" or not clean_title)
        else ("reup_yellow_outline" if style == "yellow_outline" else "reup_yellow_pill")
    )
    return {
        "ok": True,
        "source": src_tag,
        "cover_style": style,
        "label_position": pos,
        "label_bg_color": label_bg_color,
        "lines": lines,
        "width": w,
        "height": h,
        "thumbnail_cjk_clean": cjk_clean,
        "thumbnail_cjk_source_count": len(src_cjk_boxes),
        "thumbnail_cjk_healed_count": healed_total,
        "thumbnail_qa_reason": qa_reason,
    }
