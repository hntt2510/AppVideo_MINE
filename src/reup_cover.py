"""Fast, high-CTR Reup Video Cover Generator (Frame Keyframe + Yellow Rounded-Pill Label).

Extracts the sharpest non-black frame from a rendered video and optionally draws a crisp
yellow rounded-rectangle hook badge (`#FFE135`) with bold black Vietnamese text on top
(positioned at upper 1/3 by default, center, or lower_mid) — zero external AI image API cost.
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


def _pick_sharpest_frame(ffmpeg_exe: str, video_path: str, duration_sec: float, tmp_dir: str) -> Optional[Path]:
    from PIL import Image, ImageFilter, ImageStat

    dur = float(duration_sec or 0.0)
    if dur <= 0.5:
        dur = _probe_duration(ffmpeg_exe, video_path)
    if dur > 2.5:
        ratios = (0.14, 0.28, 0.45)
        timestamps = [max(0.4, min(dur - 0.3, dur * r)) for r in ratios]
    else:
        timestamps = [0.3, 0.8, 1.4] if dur <= 0.1 else [max(0.1, min(dur * 0.3, dur - 0.1))]

    candidates: List[Tuple[float, Path]] = []
    for idx, ts in enumerate(timestamps):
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
                with Image.open(out_p) as im:
                    gray = im.convert("L")
                    mean_luma = ImageStat.Stat(gray).mean[0]
                    # Prefer well-lit sharp frames (penalize near-black or blown-out frames)
                    edge_mean = ImageStat.Stat(gray.filter(ImageFilter.FIND_EDGES)).mean[0]
                    luma_penalty = 0.25 if (mean_luma < 22 or mean_luma > 240) else 1.0
                    score = float(edge_mean) * luma_penalty
                    candidates.append((score, out_p))
        except Exception:
            continue

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _wrap_cover_lines(draw, text: str, max_width: int, base_font_size: int):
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
            bbox = draw.textbbox((0, 0), cand, font=font)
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
) -> Dict[str, Any]:
    """Generate a high-CTR cover JPEG for a Reup video (`yellow_pill` or `raw_frame`)."""
    from PIL import Image, ImageDraw

    if not video_path or not os.path.isfile(video_path):
        return {"ok": False, "error": "missing_video"}

    if not ffmpeg_exe:
        try:
            import reup_pipeline
            ffmpeg_exe = reup_pipeline.get_ffmpeg_exe()
        except Exception:
            ffmpeg_exe = "ffmpeg"

    style = str(cover_style or "yellow_pill").strip().lower()
    if style not in ("yellow_pill", "raw_frame"):
        style = "yellow_pill"

    pos = str(label_position or "upper").strip().lower()
    if pos not in ("upper", "center", "lower_mid"):
        pos = "upper"

    os.makedirs(os.path.dirname(os.path.abspath(out_jpg)), exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="reup_cover_") as tmp_dir:
        best_frame = _pick_sharpest_frame(ffmpeg_exe, video_path, duration_sec, tmp_dir)
        if best_frame is None:
            return {"ok": False, "error": "frame_extract_failed"}

        with Image.open(best_frame) as im:
            rgb = im.convert("RGB")
            w, h = rgb.size

            if style == "raw_frame":
                rgb.save(out_jpg, format="JPEG", quality=92)
                return {"ok": True, "source": "raw_frame", "cover_style": "raw_frame", "width": w, "height": h}

            clean_title = _clean_cover_title(title)
            if not clean_title:
                rgb.save(out_jpg, format="JPEG", quality=92)
                return {"ok": True, "source": "raw_frame", "cover_style": "yellow_pill", "width": w, "height": h}

            rgba = rgb.convert("RGBA")
            overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            draw = ImageDraw.Draw(overlay)

            base_font_sz = max(28, int(round(w * 0.056)))
            max_text_w = int(w * 0.78)
            lines, font = _wrap_cover_lines(draw, clean_title, max_text_w, base_font_sz)

            line_heights: List[int] = []
            line_widths: List[int] = []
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
                # upper 1/3 safe area (below platform header bar, matching reference Image 5)
                anchor_y = int(h * 0.24) - pill_h // 2

            pill_y1 = max(int(h * 0.08), min(h - pill_h - int(h * 0.14), anchor_y))
            pill_y2 = pill_y1 + pill_h

            radius = max(14, min(36, int(round(w * 0.026))))
            bg_rgb = _parse_hex_rgb(label_bg_color, (255, 225, 53))
            txt_rgb = _parse_hex_rgb(label_text_color, (17, 17, 17))

            # Subtle drop shadow behind pill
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

            # Draw centered text lines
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
            composed.save(out_jpg, format="JPEG", quality=92)

    return {
        "ok": True,
        "source": "reup_yellow_pill",
        "cover_style": style,
        "label_position": pos,
        "label_bg_color": label_bg_color,
        "lines": lines,
    }
