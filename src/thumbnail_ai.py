"""Gemini AI 9:16 Photorealistic Thumbnail Generator (threads_video_thumbnail_vertical_v1)."""

from __future__ import annotations

import copy
import io
import json
import os
import re
from typing import Any, Callable, Dict, List, Optional

THREADS_THUMBNAIL_TEMPLATE: Dict[str, Any] = {
    "template_name": "threads_video_thumbnail_vertical_v1",
    "version": "1.0",
    "style_lock": {
        "format": "Vertical 9:16 (1080x1920), video thumbnail for Shorts/Reels/TikTok",
        "base_style": (
            "PHOTOREALISTIC — must look like a real photo shot on a phone at the actual location. "
            "Natural skin texture, real-world lighting, believable props and environment. "
            "The photo is the base; only the meme is a cartoon sticker pasted on top."
        ),
        "selection_by_emotion": [
            {
                "post_emotion": "kiệt sức, tội nghiệp, đáng thương (exhausted, pitiful)",
                "meme": "Cheems — sad Shiba Inu sitting with a teary, pitiful expression",
                "approved_default": True,
            },
            {
                "post_emotion": "hỗn loạn nhưng giả vờ ổn (chaos but pretending to be fine)",
                "meme": "'This is fine' dog — cartoon dog drinking coffee while everything burns behind it",
            },
            {
                "post_emotion": "cạn lời, muốn khóc, bất lực (speechless, about to cry)",
                "meme": "Crying cat — white cat face with big teary eyes and a wobbly mouth",
            },
            {
                "post_emotion": "sốc, không tin nổi (shocked, unbelievable)",
                "meme": "Surprised Pikachu face",
            },
            {
                "post_emotion": "tự tin, ngầu, áp đảo (confident, dominant)",
                "meme": "Buff Doge — muscular Shiba with arms crossed",
            },
        ],
    },
    "prompt_skeleton": (
        "PHOTOREALISTIC vertical 9:16 candid real-life photograph shot on a phone camera (35mm f/1.8 lens, street-level documentary realism, "
        "natural skin texture, realistic practical lighting, shallow depth of field, NO cartoon, NO 3D render, NO plastic AI skin). "
        "Scene: {{scene}}. "
        "Main subject: {{main_character}}, {{emotion_pose}}. "
        "Exaggerated storytelling prop: {{key_prop}}. "
        "Framing & headroom: center the subject in the middle 55% of the vertical frame, leaving clean uncluttered negative space "
        "in the top 22% and bottom 22% for overlay typography. "
        "STRICTLY NO text, NO letters, NO words, NO subtitles, NO meme stickers, NO watermark anywhere in the image."
    ),
    "negative_prompt": [
        "cartoon base image", "3d render", "cgi", "plastic skin", "beauty filter",
        "distorted hands", "extra fingers", "deformed face", "floating objects",
        "cluttered composition", "more than one meme", "meme covering the face",
        "misspelled Vietnamese text", "missing diacritics", "small text", "watermark", "logo",
    ],
    "quality_checklist": [
        "Nhìn xa 1 mét vẫn đọc được cả 2 dòng chữ?",
        "Mặt nhân vật thấy rõ MỘT cảm xúc mạnh trong 1 giây đầu?",
        "Meme nhận ra ngay là meme nào, kích thước ~1/3 chiều cao ảnh, không che mặt/đạo cụ/chữ?",
        "Ảnh nền trông như ảnh chụp thật (da, ánh sáng, vật thể đều tự nhiên)?",
        "Chữ tiếng Việt đúng chính tả và đủ dấu 100%?",
        "Toàn ảnh chỉ có 3 điểm nhìn: mặt nhân vật — đạo cụ — meme?",
    ],
}


def _get_gemini_keys() -> List[str]:
    try:
        import reup_pipeline
        return reup_pipeline._get_gemini_keys()
    except Exception:
        k = os.environ.get("GEMINI_API_KEY", "").strip()
        return [k] if k else []


def _default_variables(post_text: str) -> Dict[str, str]:
    clean = re.sub(r"\s+", " ", (post_text or "").strip())
    low = clean.lower()
    words = clean.split()
    top_words = " ".join(words[:4]).upper() if words else "CHUYỆN THREADS HOT"
    if "trump" in low or "trăm" in low:
        return {
            "scene": "in a sunlit Vietnamese bamboo forest with dramatic golden light",
            "main_character": "a humorous cute chibi-style Donald Trump character wearing a suit and red tie",
            "emotion_pose": "looking shocked and scratching his head in confusion",
            "key_prop": "a giant glowing bamboo stalk with one hundred segments",
            "headline_top": top_words[:32],
            "headline_bottom": "CHUYỆN GÌ ĐÂY?!",
            "meme_choice": "Surprised Pikachu face",
        }
    return {
        "scene": "in a busy Vietnamese street cafe at dusk with warm practical lights and realistic everyday background",
        "main_character": "a young Vietnamese office worker in casual everyday clothes",
        "emotion_pose": "holding their forehead with an overwhelmed, shocked expression",
        "key_prop": "a smartphone glowing in one hand",
        "headline_top": top_words[:32],
        "headline_bottom": "CHUYỆN GÌ ĐÂY?!",
        "meme_choice": "Cheems — sad Shiba Inu sitting with a teary, pitiful, exhausted expression",
    }


def extract_thumbnail_variables(
    post_text: str,
    *,
    author_handle: str = "",
    comments: Optional[List[str]] = None,
) -> Dict[str, str]:
    """Use Gemini Flash to fill the 7 locked-style thumbnail variables from a Threads post."""
    defaults = _default_variables(post_text)
    keys = _get_gemini_keys()
    if not keys or not (post_text or "").strip():
        return defaults

    try:
        from google import genai
    except Exception:
        return defaults

    cmt_preview = "\n".join(f"- {c[:140]}" for c in (comments or [])[:4] if c)
    emotion_table = json.dumps(
        THREADS_THUMBNAIL_TEMPLATE["style_lock"]["selection_by_emotion"],
        ensure_ascii=False,
    )
    sys_prompt = (
        "Bạn là Art Director cho kênh Threads Storytelling 9:16 (phong cách ảnh chụp đời thực Việt Nam đậm chất điện ảnh như poster TikTok viral). "
        "Đọc bài đăng và điền ĐÚNG 7 biến JSON:\n"
        "- scene: 1-2 câu tiếng Anh mô tả bối cảnh đời thực Việt Nam cực chân thực (ánh sáng ban đêm/vỉa hè/cửa hàng/văn phòng/quán ăn, mặt đường phản chiếu đèn, ống kính 35mm).\n"
        "- main_character: 1 câu tiếng Anh mô tả 1 nhân vật người Việt thật (tuổi, ngoại hình, trang phục/đồng phục sát chủ đề).\n"
        "- emotion_pose: 1 câu tiếng Anh mô tả MỘT cảm xúc cực mạnh (ôm mặt kiệt sức, sốc há hốc, cạn lời ngồi bệt...) + tư thế cơ thể rõ nét.\n"
        "- key_prop: 1 câu tiếng Anh mô tả ĐÚNG 1 đạo cụ kể chuyện được phóng đại nhẹ để gây chú ý thị giác (VD: cuộn hóa đơn dài lê thê đổ ra đất, xấp tiền lẻ, màn hình điện thoại sáng rực...).\n"
        "- headline_top: Tiếng Việt đủ dấu 100%, <= 4 từ, VIẾT HOA, nêu chủ thể/bối cảnh câu chuyện (VD: 'NHÂN VIÊN WINMART+', 'SỰ TÍCH CÂY TRE').\n"
        "- headline_bottom: Tiếng Việt đủ dấu 100%, <= 4 từ, VIẾT HOA, câu hook tò mò cực mạnh kết thúc bằng '?!' hoặc '...' (VD: 'ĐÃ TRẢI QUA GÌ?!', 'CHUYỆN GÌ ĐÂY?!').\n"
        f"- meme_choice: chọn 1 mô tả meme phù hợp nhất từ bảng: {emotion_table}.\n"
        "Trả về STRICT JSON gồm đúng 7 key trên."
    )
    user_msg = f"Tác giả: @{author_handle}\nBài đăng:\n{post_text}\n\nBình luận nổi bật:\n{cmt_preview}"

    for key in keys[:2]:
        try:
            client = genai.Client(api_key=key)
            for m in ("gemini-2.5-flash", "gemini-3.5-flash", "gemini-2.5-flash-lite"):
                try:
                    res = client.models.generate_content(
                        model=m,
                        contents=f"{sys_prompt}\n\n{user_msg}",
                        config={"response_mime_type": "application/json"},
                    )
                    parsed = json.loads((getattr(res, "text", None) or "").strip())
                    merged = copy.deepcopy(defaults)
                    for k in defaults:
                        if isinstance(parsed.get(k), str) and parsed[k].strip():
                            merged[k] = parsed[k].strip()
                    merged["headline_top"] = merged["headline_top"].upper()
                    merged["headline_bottom"] = merged["headline_bottom"].upper()
                    return merged
                except Exception:
                    continue
        except Exception:
            continue
    return defaults


def build_thumbnail_prompt(variables: Dict[str, str]) -> str:
    """Substitute the 7 variables into prompt_skeleton cleanly."""
    prompt = THREADS_THUMBNAIL_TEMPLATE["prompt_skeleton"]
    for key, val in variables.items():
        prompt = prompt.replace(f"{{{{{key}}}}}", str(val or "").strip())
    neg = ", ".join(THREADS_THUMBNAIL_TEMPLATE.get("negative_prompt") or [])
    if neg:
        prompt = f"{prompt} Avoid: {neg}."
    return prompt


def _save_vertical_9x16_jpeg(raw_bytes: bytes, out_jpg: str) -> bool:
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
        fitted = ImageOps.fit(im, (1080, 1920), method=Image.Resampling.LANCZOS)
        os.makedirs(os.path.dirname(os.path.abspath(out_jpg)), exist_ok=True)
        fitted.save(out_jpg, format="JPEG", quality=92)
        return os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 2000
    except Exception:
        return False


def _get_ffmpeg_exe() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _extract_video_frame_image(video_path: str, seek_sec: float = 1.5):
    """Extract a single RGB PIL.Image frame from an MP4 file using imageio_ffmpeg."""
    import subprocess
    from PIL import Image

    if not video_path or not os.path.exists(video_path):
        return None
    tmp_frame = f"{video_path}.thumb_tmp_{os.getpid()}.jpg"
    try:
        subprocess.run(
            [_get_ffmpeg_exe(), "-y", "-ss", str(seek_sec), "-i", video_path, "-vframes", "1", "-q:v", "2", tmp_frame],
            capture_output=True,
            timeout=15,
        )
        if os.path.exists(tmp_frame) and os.path.getsize(tmp_frame) > 1000:
            with Image.open(tmp_frame) as raw:
                return raw.convert("RGB")
    except Exception:
        return None
    finally:
        if os.path.exists(tmp_frame):
            try:
                os.remove(tmp_frame)
            except OSError:
                pass
    return None


def _strip_chroma_and_add_diecut_border(rgba_img, border_px: int = 12):
    """Remove solid chroma-green/white background if opaque, add clean white die-cut outline + soft drop shadow."""
    from PIL import Image, ImageFilter

    img = rgba_img.convert("RGBA")
    pixels = img.load()
    w, h = img.size
    # Check if image is largely opaque (e.g. chroma-green generated PNG)
    corners = [pixels[0, 0], pixels[w - 1, 0], pixels[0, h - 1], pixels[w - 1, h - 1]]
    if all(c[3] > 240 for c in corners):
        # Detect chroma green background
        if any(c[1] > 160 and c[0] < 110 and c[2] < 110 for c in corners):
            for y in range(h):
                for x in range(w):
                    r, g, b, a = pixels[x, y]
                    if g > 140 and g > r * 1.35 and g > b * 1.35:
                        pixels[x, y] = (0, 0, 0, 0)

    alpha = img.getchannel("A")
    # Dilate alpha for crisp white die-cut sticker border
    dilated = alpha.filter(ImageFilter.MaxFilter(border_px * 2 + 1))
    canvas = Image.new("RGBA", (w + border_px * 4, h + border_px * 4), (0, 0, 0, 0))
    # Soft drop shadow
    shadow = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    shadow_alpha = dilated.filter(ImageFilter.GaussianBlur(8))
    shadow.paste((0, 0, 0, 150), (border_px * 2 + 6, border_px * 2 + 10), shadow_alpha)
    canvas = Image.alpha_composite(canvas, shadow)
    # White die-cut border
    white_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    white_layer.paste((255, 255, 255, 255), (border_px * 2, border_px * 2), dilated)
    canvas = Image.alpha_composite(canvas, white_layer)
    # Foreground sticker
    canvas.paste(img, (border_px * 2, border_px * 2), img)
    bbox = canvas.getbbox()
    return canvas.crop(bbox) if bbox else canvas


def _pick_meme_sticker_image(meme_choice: str = "", target_w: int = 380):
    """Build a die-cut white-bordered meme sticker from assets/stickers/, assets/memes/, or local MP4 meme catalog."""
    from PIL import Image, ImageDraw, ImageOps

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    low_choice = (meme_choice or "").lower()

    # 1. Prefer true transparent/die-cut stickers in assets/stickers/
    stickers_dir = os.path.join(base_dir, "assets", "stickers")
    if os.path.isdir(stickers_dir):
        sticker_files = [f for f in os.listdir(stickers_dir) if f.lower().endswith(".png")]
        picked_file = None
        for kw, fname in (
            ("cheems", "cheems_cry.png"),
            ("shiba", "cheems_cry.png"),
            ("crying cat", "crying_cat.png"),
            ("pikachu", "surprised_pikachu.png"),
            ("fine", "this_is_fine.png"),
            ("buff", "buff_doge.png"),
        ):
            if kw in low_choice and fname in sticker_files:
                picked_file = os.path.join(stickers_dir, fname)
                break
        if not picked_file and sticker_files:
            picked_file = os.path.join(stickers_dir, sticker_files[0])
        if picked_file and os.path.exists(picked_file):
            try:
                with Image.open(picked_file) as im:
                    die_cut = _strip_chroma_and_add_diecut_border(im, border_px=10)
                    aspect = die_cut.height / max(1, die_cut.width)
                    th = max(220, min(520, int(target_w * aspect)))
                    return die_cut.resize((target_w, th), Image.Resampling.LANCZOS)
            except Exception:
                pass

    # 2. Try transparent PNG stickers in assets/memes/
    memes_dir = os.path.join(base_dir, "assets", "memes")
    if os.path.isdir(memes_dir):
        for fname in os.listdir(memes_dir):
            if fname.lower().endswith(".png"):
                try:
                    with Image.open(os.path.join(memes_dir, fname)) as im:
                        if im.mode in ("RGBA", "LA"):
                            die_cut = _strip_chroma_and_add_diecut_border(im, border_px=10)
                            aspect = die_cut.height / max(1, die_cut.width)
                            th = max(220, min(480, int(target_w * aspect)))
                            return die_cut.resize((target_w, th), Image.Resampling.LANCZOS)
                except Exception:
                    continue

    # 3. Fallback to matching local video meme frame as rounded white-bordered sticker
    sticker_raw = None
    try:
        import meme_sound_manager
        picked = meme_sound_manager.pick_meme_with_audio(keywords=meme_choice or "shock", require_audio=False)
        if picked and picked.get("visual_path") and os.path.exists(picked["visual_path"]):
            sticker_raw = _extract_video_frame_image(picked["visual_path"], seek_sec=0.8)
    except Exception:
        pass

    if sticker_raw is None:
        return None

    aspect = sticker_raw.height / max(1, sticker_raw.width)
    th = max(240, min(460, int(target_w * aspect)))
    cropped = ImageOps.fit(sticker_raw, (target_w, th), method=Image.Resampling.LANCZOS).convert("RGBA")

    pad = 12
    canvas = Image.new("RGBA", (target_w + pad * 2, th + pad * 2), (0, 0, 0, 0))
    border_mask = Image.new("L", (target_w + pad * 2, th + pad * 2), 0)
    ImageDraw.Draw(border_mask).rounded_rectangle([0, 0, target_w + pad * 2 - 1, th + pad * 2 - 1], radius=34, fill=255)
    white_bg = Image.new("RGBA", (target_w + pad * 2, th + pad * 2), (255, 255, 255, 255))
    canvas.paste(white_bg, (0, 0), border_mask)

    inner_mask = Image.new("L", (target_w, th), 0)
    ImageDraw.Draw(inner_mask).rounded_rectangle([0, 0, target_w - 1, th - 1], radius=24, fill=255)
    canvas.paste(cropped, (pad, pad), inner_mask)
    return canvas


def _generate_pollinations_base_image(variables: Dict[str, str]) -> Optional[bytes]:
    """Generate a free AI photorealistic 9:16 base image via Pollinations FLUX (clean, no text)."""
    try:
        import urllib.parse
        import requests

        concise_prompt = (
            f"{variables.get('main_character', '')}, "
            f"{variables.get('emotion_pose', '')}, "
            f"{variables.get('key_prop', '')}, "
            f"setting: {variables.get('scene', '')}. "
            "Sharp focus, candid portrait photography, expressive face, clear foreground subject, cinematic lighting, no text, no watermark."
        )
        encoded = urllib.parse.quote(concise_prompt[:650])
        for attempt in range(2):
            seed = 101 + attempt * 37
            url = f"https://image.pollinations.ai/prompt/{encoded}?width=1080&height=1920&nologo=true&model=flux&seed={seed}"
            resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=35)
            ct = (resp.headers.get("Content-Type") or "").lower()
            if resp.status_code == 200 and "image" in ct and len(resp.content) > 8000:
                return resp.content
    except Exception:
        pass
    return None


def render_styled_fallback_thumbnail(
    out_jpg: str,
    variables: Dict[str, str],
    video_path: Optional[str] = None,
    ai_base_bytes: Optional[bytes] = None,
) -> bool:
    """Render a 9:16 (1080x1920) viral poster thumbnail with AI/video base + die-cut meme sticker + bold Vietnamese headlines."""
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps

        w, h = 1080, 1920
        base_img = None
        if ai_base_bytes:
            try:
                with Image.open(io.BytesIO(ai_base_bytes)) as raw:
                    rgb = raw.convert("RGB")
                    if rgb.height > 200:
                        rgb = rgb.crop((0, 0, rgb.width, int(rgb.height * 0.95)))
                    base_img = ImageOps.fit(rgb, (w, h), method=Image.Resampling.LANCZOS)
            except Exception:
                base_img = None

        if base_img is None and video_path and os.path.exists(video_path):
            vid_frame = _extract_video_frame_image(video_path, seek_sec=1.5)
            if vid_frame is not None:
                base_img = ImageOps.fit(vid_frame, (w, h), method=Image.Resampling.LANCZOS)

        if base_img is None:
            base_img = Image.new("RGB", (w, h), (22, 27, 42))

        # Subtle center band scrim so centered yellow/white hook pops cleanly
        base_rgba = base_img.convert("RGBA")
        scrim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(scrim)
        mid_y = int(h * 0.50)
        band_half = int(h * 0.18)
        for dy in range(-band_half, band_half + 1):
            yy = mid_y + dy
            if 0 <= yy < h:
                norm = abs(dy) / max(1, band_half)
                alpha = int(145 * (1.0 - norm * norm))
                sdraw.line([(0, yy), (w, yy)], fill=(0, 0, 0, alpha))
        base_rgba = Image.alpha_composite(base_rgba, scrim)

        # Paste ONE die-cut meme sticker on the lower-right below the centered hook
        sticker = _pick_meme_sticker_image(variables.get("meme_choice", ""), target_w=360)
        if sticker is not None:
            sx = w - sticker.width - 28
            sy = int(h * 0.65)
            base_rgba.paste(sticker, (sx, sy), sticker)

        base_img = base_rgba.convert("RGB")
        draw = ImageDraw.Draw(base_img)

        def _load_font(size: int):
            for fp in (
                "C:/Windows/Fonts/segoeuib.ttf",
                "C:/Windows/Fonts/tahomabd.ttf",
                "C:/Windows/Fonts/arialbd.ttf",
                "C:/Windows/Fonts/verdanab.ttf",
                "C:/Windows/Fonts/segoeui.ttf",
            ):
                if os.path.exists(fp):
                    try:
                        return ImageFont.truetype(fp, size)
                    except Exception:
                        continue
            return ImageFont.load_default()

        def _wrap_lines(txt: str, font, stroke_w: int) -> list[str]:
            words = txt.split()
            lines = []
            cur = ""
            for wd in words:
                cand = f"{cur} {wd}".strip()
                bbox = draw.textbbox((0, 0), cand, font=font, stroke_width=stroke_w)
                if bbox[2] - bbox[0] <= w - 90 or not cur:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = wd
            if cur:
                lines.append(cur)
            return lines[:2]

        def _draw_lines(lines: list[str], y_start: int, font, line_h: int, fill_color, stroke_color, stroke_w: int):
            for idx, ln in enumerate(lines):
                bbox = draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_w)
                tw = bbox[2] - bbox[0]
                x = (w - tw) // 2
                y_line = y_start + idx * line_h
                draw.text((x + 5, y_line + 7), ln, font=font, fill=(0, 0, 0), stroke_width=stroke_w, stroke_fill=(0, 0, 0))
                draw.text((x, y_line), ln, font=font, fill=fill_color, stroke_width=stroke_w, stroke_fill=stroke_color)

        top_txt = (variables.get("headline_top", "") or "").strip().upper()
        bot_txt = (variables.get("headline_bottom", "") or "").strip().upper()
        top_font = _load_font(96)
        bot_font = _load_font(104)
        top_lines = _wrap_lines(top_txt, top_font, 10) if top_txt else []
        bot_lines = _wrap_lines(bot_txt, bot_font, 13) if bot_txt else []
        top_lh = int(96 * 1.15)
        bot_lh = int(104 * 1.15)
        gap = 18 if (top_lines and bot_lines) else 0
        total_h = len(top_lines) * top_lh + gap + len(bot_lines) * bot_lh
        y_cursor = int(h * 0.49) - total_h // 2
        if top_lines:
            _draw_lines(top_lines, y_cursor, top_font, top_lh, (255, 225, 0), (0, 0, 0), 10)
            y_cursor += len(top_lines) * top_lh + gap
        if bot_lines:
            _draw_lines(bot_lines, y_cursor, bot_font, bot_lh, (255, 255, 255), (200, 16, 46), 13)

        os.makedirs(os.path.dirname(os.path.abspath(out_jpg)), exist_ok=True)
        base_img.save(out_jpg, format="JPEG", quality=93)
        return os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 2000
    except Exception:
        return False


def generate_gemini_thumbnail(
    post_text: str,
    out_jpg: str,
    *,
    author_handle: str = "",
    comments: Optional[List[str]] = None,
    video_path: Optional[str] = None,
    fallback_card_fn: Optional[Callable[[str], Any]] = None,
) -> Dict[str, Any]:
    """Generate a 9:16 photorealistic + meme sticker thumbnail with Gemini AI (with styled fallback)."""
    variables = extract_thumbnail_variables(post_text, author_handle=author_handle, comments=comments)
    prompt = build_thumbnail_prompt(variables)
    keys = _get_gemini_keys()
    last_error = ""

    if keys:
        try:
            from google import genai
            from google.genai import types
        except Exception as exc:
            genai = None
            types = None
            last_error = str(exc)

        if genai is not None:
            for key in keys:
                client = genai.Client(api_key=key)
                # 1. Try Gemini multimodal image generation models (available on current Gemini API keys)
                for img_model in (
                    "gemini-2.5-flash-image",
                    "gemini-3.1-flash-image-preview",
                    "gemini-3.1-flash-image",
                    "gemini-3.1-flash-lite-image",
                    "gemini-3-pro-image-preview",
                ):
                    try:
                        res = client.models.generate_content(
                            model=img_model,
                            contents=prompt,
                            config=types.GenerateContentConfig(
                                response_modalities=["IMAGE"],
                                image_config=types.ImageConfig(aspect_ratio="9:16"),
                            ),
                        )
                        for cand in getattr(res, "candidates", None) or []:
                            for part in getattr(getattr(cand, "content", None), "parts", None) or []:
                                inline = getattr(part, "inline_data", None)
                                if inline and getattr(inline, "data", None):
                                    if render_styled_fallback_thumbnail(out_jpg, variables, video_path=video_path, ai_base_bytes=inline.data):
                                        return {
                                            "ok": True,
                                            "source": f"{img_model}_composite",
                                            "thumbnail_path": out_jpg,
                                            "variables": variables,
                                            "prompt": prompt,
                                        }
                    except Exception as exc:
                        last_error = f"{img_model}: {str(exc)[:180]}"
                        continue

                # 2. Try Imagen 3 as secondary fallback
                try:
                    img_res = client.models.generate_images(
                        model="imagen-3.0-generate-002",
                        prompt=prompt,
                        config=types.GenerateImagesConfig(
                            number_of_images=1,
                            aspect_ratio="9:16",
                            output_mime_type="image/jpeg",
                        ),
                    )
                    gen_list = getattr(img_res, "generated_images", None) or []
                    if gen_list and getattr(gen_list[0], "image", None) and getattr(gen_list[0].image, "image_bytes", None):
                        if render_styled_fallback_thumbnail(out_jpg, variables, video_path=video_path, ai_base_bytes=gen_list[0].image.image_bytes):
                            return {
                                "ok": True,
                                "source": "gemini_imagen3_composite",
                                "thumbnail_path": out_jpg,
                                "variables": variables,
                                "prompt": prompt,
                            }
                except Exception as exc:
                    if not last_error:
                        last_error = f"imagen-3.0: {str(exc)[:180]}"

    # Tier 2: Pollinations.ai FLUX AI base scene + Pillow Vietnamese headlines & meme sticker
    if fallback_card_fn is None or video_path or keys:
        ai_base = _generate_pollinations_base_image(variables)
        if ai_base and render_styled_fallback_thumbnail(out_jpg, variables, video_path=video_path, ai_base_bytes=ai_base):
            return {
                "ok": True,
                "source": "pollinations_flux_composite",
                "thumbnail_path": out_jpg,
                "variables": variables,
                "prompt": prompt,
                "error": last_error,
            }

    # Tier 3: Styled 9:16 fallback using AI-extracted headline_top + headline_bottom + meme sticker on real video frame
    if video_path and os.path.exists(video_path) and render_styled_fallback_thumbnail(out_jpg, variables, video_path=video_path):
        return {
            "ok": True,
            "source": "styled_frame_fallback",
            "thumbnail_path": out_jpg,
            "variables": variables,
            "prompt": prompt,
            "error": last_error,
        }

    # Final fallback to existing card thumbnail renderer if requested
    if fallback_card_fn is not None:
        try:
            fallback_card_fn(out_jpg)
            if os.path.exists(out_jpg) and os.path.getsize(out_jpg) > 500:
                return {
                    "ok": True,
                    "source": "fallback_card",
                    "thumbnail_path": out_jpg,
                    "variables": variables,
                    "prompt": prompt,
                    "error": last_error,
                }
        except Exception:
            pass

    if render_styled_fallback_thumbnail(out_jpg, variables, video_path=None):
        return {
            "ok": True,
            "source": "styled_frame_fallback",
            "thumbnail_path": out_jpg,
            "variables": variables,
            "prompt": prompt,
            "error": last_error,
        }

    return {
        "ok": False,
        "source": "none",
        "thumbnail_path": out_jpg,
        "variables": variables,
        "prompt": prompt,
        "error": last_error,
    }
