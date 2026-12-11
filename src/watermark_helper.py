"""Shared channel watermark (logo + semi-transparent channel name) helper for FFmpeg pipelines."""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parents[1]
LOGOS_DIR = BASE_DIR / "assets" / "logos"
ALLOWED_LOGO_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

WATERMARK_POSITIONS = {
    "top_right",
    "top_left",
    "top_center",
    "bottom_right",
    "bottom_left",
    "center",
}


def get_logos_dir() -> Path:
    LOGOS_DIR.mkdir(parents=True, exist_ok=True)
    return LOGOS_DIR


def list_logos() -> List[str]:
    """Return sorted list of uploaded logo filenames in assets/logos/."""
    logos_dir = get_logos_dir()
    items = [
        p.name
        for p in logos_dir.iterdir()
        if p.is_file() and p.suffix.lower() in ALLOWED_LOGO_EXTS
    ]
    return sorted(items, key=lambda s: s.lower())


def resolve_logo_path(logo_path: str) -> str:
    """Resolve an absolute, relative, or filename-only logo path if it exists."""
    raw = str(logo_path or "").strip()
    if not raw:
        return ""

    candidates = [
        Path(raw),
        get_logos_dir() / raw,
        BASE_DIR / raw,
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return ""


def resolve_font_path() -> str:
    """Find an existing TTF/OTF font supporting Vietnamese diacritics."""
    candidates = [
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return ""


def _accounts_cache_path() -> Path:
    return BASE_DIR / "data" / "autopub_accounts_cache.json"


def save_autopub_accounts_cache(accounts: List[dict]) -> None:
    """Persist authenticated AutoPub social accounts locally for background render workers."""
    if not isinstance(accounts, list) or not accounts:
        return
    try:
        import json

        p = _accounts_cache_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(accounts, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_autopub_accounts_cache() -> List[dict]:
    """Load cached AutoPub social accounts if available."""
    try:
        import json

        p = _accounts_cache_path()
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [a for a in data if isinstance(a, dict)]
    except Exception:
        pass
    return []


def _fetch_autopub_accounts(*, force_refresh: bool = False, auth_token: str = "") -> List[dict]:
    """Return AutoPub social accounts: cache-first to avoid repeated DB calls unless force_refresh=True."""
    if not force_refresh:
        cached = load_autopub_accounts_cache()
        if cached:
            return cached
    try:
        import requests
        import autopub_proxy

        api_base = autopub_proxy.autopub_api_base()
        headers = {"x-user-id": autopub_proxy.DEFAULT_USER_ID}
        tok = str(auth_token or "").strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        if not tok:
            try:
                import gdrive_uploader
                tok = str(gdrive_uploader.load_drive_prefs(BASE_DIR / "output" / "final").get("token") or "").strip()
            except Exception:
                tok = ""
        if tok:
            headers["Authorization"] = f"Bearer {tok}"

        res = requests.get(f"{api_base}/social-accounts", headers=headers, timeout=5.0)
        if res.status_code < 400 and res.content:
            data = res.json()
            lst = data if isinstance(data, list) else (data.get("accounts") or data.get("data") or [] if isinstance(data, dict) else [])
            clean = [a for a in lst if isinstance(a, dict)]
            if clean:
                save_autopub_accounts_cache(clean)
                return clean
    except Exception:
        pass
    return load_autopub_accounts_cache()


def _download_and_cache_avatar(
    account_id: str,
    avatar_url: str,
    *,
    platform: str = "",
    platform_account_id: str = "",
    force_refresh: bool = False,
) -> str:
    """Download channel avatarUrl from DB and cache in assets/logos/db_<account_id>.*."""
    clean_url = str(avatar_url or "").strip()
    if not clean_url:
        return ""
    if os.path.isfile(clean_url):
        return os.path.abspath(clean_url)
    if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        return ""

    import re
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(account_id or "default")).strip("_") or "default"
    logos_dir = get_logos_dir()
    meta_file = logos_dir / f"db_{safe_id}.url"

    # Reuse cached file unless force_refresh=True or cached FB avatar is an old low-res thumbnail
    existing_cached = ""
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        cand = logos_dir / f"db_{safe_id}{ext}"
        if cand.is_file() and cand.stat().st_size > 100:
            existing_cached = str(cand.resolve())
            break

    if not force_refresh and existing_cached:
        url_matches = False
        if meta_file.is_file():
            try:
                url_matches = meta_file.read_text(encoding="utf-8").strip() == clean_url
            except OSError:
                url_matches = False
        if url_matches or platform.upper() != "FACEBOOK" or not platform_account_id:
            try:
                from PIL import Image
                with Image.open(existing_cached) as _im:
                    if min(_im.size) >= 120 or platform.upper() != "FACEBOOK" or not platform_account_id:
                        return existing_cached
            except Exception:
                return existing_cached

    candidate_urls = []
    if platform.upper() == "FACEBOOK" and str(platform_account_id or "").strip():
        pid = re.sub(r"[^0-9A-Za-z_.-]+", "", str(platform_account_id).strip())
        if pid:
            candidate_urls.append(f"https://graph.facebook.com/{pid}/picture?width=400&height=400")
    candidate_urls.append(clean_url)

    try:
        import requests

        for fetch_url in candidate_urls:
            try:
                resp = requests.get(fetch_url, timeout=6.0)
                if resp.status_code == 200 and len(resp.content) > 100:
                    ct = str(resp.headers.get("Content-Type") or "").lower()
                    if "image" not in ct and not ct.startswith("application/octet-stream"):
                        continue
                    ext = ".png"
                    if "jpeg" in ct or "jpg" in ct:
                        ext = ".jpg"
                    elif "webp" in ct:
                        ext = ".webp"
                    target = logos_dir / f"db_{safe_id}{ext}"
                    for old_ext in (".png", ".jpg", ".jpeg", ".webp"):
                        old_p = logos_dir / f"db_{safe_id}{old_ext}"
                        if old_p != target and old_p.is_file():
                            try:
                                old_p.unlink()
                            except OSError:
                                pass
                    target.write_bytes(resp.content)
                    try:
                        meta_file.write_text(clean_url, encoding="utf-8")
                    except OSError:
                        pass
                    return str(target.resolve())
            except Exception:
                continue
    except Exception:
        pass

    return existing_cached


def resolve_channel_watermark_from_db(
    vault: str = "reup",
    profile_slug: str = "default",
    account_ids: Optional[List[str]] = None,
    *,
    force_refresh: bool = False,
    auth_token: str = "",
) -> dict:
    """
    Resolve channel name and logo file path directly from selected account_ids,
    Vault Profile, and cached/live AutoPub SocialAccount DB.

    Returns dict:
        {"logo_path": str, "channel_name": str, "account_id": str, "avatar_url": str, "source": str}
    """
    result = {
        "logo_path": "",
        "channel_name": "",
        "account_id": "",
        "avatar_url": "",
        "source": "none",
        "cached": not force_refresh,
        "logo_mtime": 0,
    }
    accounts = _fetch_autopub_accounts(force_refresh=force_refresh, auth_token=auth_token)
    if force_refresh and accounts:
        try:
            import vault_manager
            vault_manager.sync_profiles_from_autopub_accounts(accounts, force=True)
        except Exception:
            pass

    try:
        import vault_manager

        prof = vault_manager.get_profile(vault, profile_slug or "default")
    except Exception:
        prof = {}

    prof_name = str(prof.get("name") or "").strip()
    explicit_ids = [str(a).strip() for a in (account_ids or []) if str(a).strip()]
    prof_ids = [str(a).strip() for a in (prof.get("account_ids") or []) if str(a).strip()]
    bound_ids = explicit_ids or prof_ids

    matched_account = None
    if accounts:
        if bound_ids:
            by_id = {str(a.get("id") or ""): a for a in accounts}
            for aid in bound_ids:
                acc = by_id.get(aid)
                if acc:
                    matched_account = acc
                    if acc.get("avatarUrl") and acc.get("accountName"):
                        break
        if not matched_account and prof_name and prof_name not in ("Reup Chung", "Threads Chung", "Profile"):
            prof_low = prof_name.lower()
            for acc in accounts:
                if str(acc.get("accountName") or "").strip().lower() == prof_low:
                    matched_account = acc
                    break
        if not matched_account and len(accounts) == 1:
            matched_account = accounts[0]

    if matched_account:
        acc_id = str(matched_account.get("id") or "")
        acc_name = str(matched_account.get("accountName") or "").strip()
        avatar_url = str(matched_account.get("avatarUrl") or "").strip()
        cached_logo = (
            _download_and_cache_avatar(
                acc_id,
                avatar_url,
                platform=str(matched_account.get("platform") or ""),
                platform_account_id=str(matched_account.get("platformAccountId") or ""),
                force_refresh=force_refresh,
            )
            if avatar_url
            else ""
        )
        result["account_id"] = acc_id
        result["avatar_url"] = avatar_url
        result["logo_path"] = cached_logo
        result["channel_name"] = acc_name or prof_name
        result["source"] = "autopub_db"
        if cached_logo and os.path.isfile(cached_logo):
            try:
                result["logo_mtime"] = int(os.path.getmtime(cached_logo))
            except OSError:
                pass
        return result

    if prof_name and prof_name not in ("Reup Chung", "Threads Chung", "Profile"):
        result["channel_name"] = prof_name
        result["source"] = "profile_name"

    return result


def resolve_effective_watermark(
    *,
    vault: str,
    profile_slug: str = "default",
    account_ids: Optional[List[str]] = None,
    use_db: bool = True,
    manual_logo_path: str = "",
    manual_text: str = "",
) -> Tuple[str, str]:
    """Return (effective_logo_path, effective_watermark_text) preferring DB channel info when use_db=True."""
    db_logo = ""
    db_name = ""
    if use_db:
        db_info = resolve_channel_watermark_from_db(
            vault=vault,
            profile_slug=profile_slug,
            account_ids=account_ids,
        )
        db_logo = db_info.get("logo_path") or ""
        db_name = db_info.get("channel_name") or ""

    eff_logo = db_logo or resolve_logo_path(manual_logo_path)
    eff_text = db_name or str(manual_text or "").strip()
    return eff_logo, eff_text


def _escape_ffmpeg_path(path: str) -> str:
    return os.path.abspath(path).replace("\\", "/").replace(":", "\\:")


def _escape_drawtext_text(text: str) -> str:
    # Escape special FFmpeg drawtext characters
    s = str(text or "")
    s = s.replace("\\", "\\\\")
    s = s.replace(":", "\\:")
    s = s.replace("'", "\\'")
    s = s.replace("%", "\\%")
    return s


def _get_scaled_logo_dims(logo_path: str, target_w: int) -> Tuple[int, int]:
    """Return (scaled_w, scaled_h) preserving aspect ratio."""
    try:
        from PIL import Image

        with Image.open(logo_path) as im:
            ow, oh = im.size
            if ow > 0 and oh > 0:
                scaled_h = max(16, int(round(oh * (target_w / float(ow)))))
                return target_w, scaled_h
    except Exception:
        pass
    return target_w, target_w


def _make_circular_logo(logo_path: str, target_size: int) -> str:
    """Create and cache a smooth anti-aliased circular RGBA PNG version of the logo."""
    try:
        import hashlib
        from PIL import Image, ImageDraw

        st = os.stat(logo_path)
        key = f"{os.path.abspath(logo_path)}|{st.st_mtime_ns}|{st.st_size}|{target_size}"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:14]
        out_path = get_logos_dir() / f"_circle_{digest}.png"
        if out_path.is_file() and out_path.stat().st_size > 100:
            return str(out_path.resolve())

        with Image.open(logo_path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            cropped = rgba.crop((left, top, left + side, top + side))

            ss = target_size * 2
            resized = cropped.resize((ss, ss), Image.Resampling.LANCZOS)
            mask = Image.new("L", (ss, ss), 0)
            draw = ImageDraw.Draw(mask)
            draw.ellipse((0, 0, ss - 1, ss - 1), fill=255)

            # Combine with any existing alpha channel
            r, g, b, orig_a = resized.split()
            from PIL import ImageChops, ImageFilter
            final_a = ImageChops.multiply(orig_a, mask)
            circ = Image.merge("RGBA", (r, g, b, final_a))
            final_img = circ.resize((target_size, target_size), Image.Resampling.LANCZOS)
            if side < target_size:
                # Subtle unsharp mask when upscaling small social avatars (e.g. 50x50)
                final_img = final_img.filter(ImageFilter.UnsharpMask(radius=1.1, percent=120, threshold=2))
            final_img.save(str(out_path), format="PNG")
            return str(out_path.resolve())
    except Exception:
        return logo_path


def _ffmpeg_color(hex_or_name: str, alpha: float) -> str:
    c = str(hex_or_name or "#FFFFFF").strip()
    if c.startswith("#") and len(c) == 7:
        c = "0x" + c[1:]
    elif not c:
        c = "white"
    return f"{c}@{alpha:.2f}"


def build_watermark_filters(
    cur_stream: str,
    next_input_idx: int,
    *,
    canvas_w: int = 1080,
    canvas_h: int = 1920,
    logo_path: str = "",
    watermark_text: str = "",
    opacity: float = 0.90,
    position: str = "top_right",
    logo_size: int = 120,
    text_size: int = 56,
    text_color: str = "#FFFFFF",
    circle_logo: bool = True,
    center_watermark: bool = True,
    center_opacity: float = 0.22,
    center_text_size: int = 82,
) -> Tuple[List[str], List[str], str, int]:
    """
    Build FFmpeg extra_inputs and filter_complex stages for channel logo + watermark text.

    Returns:
        (extra_inputs, filters, output_stream_label, updated_next_input_idx)
    """
    resolved_logo = resolve_logo_path(logo_path)
    clean_text = str(watermark_text or "").strip()

    if not resolved_logo and not clean_text:
        return [], [], cur_stream, next_input_idx

    pos = str(position or "top_right").strip().lower()
    if pos not in WATERMARK_POSITIONS:
        pos = "top_right"

    op = max(0.10, min(float(opacity if opacity is not None else 0.45), 1.0))
    l_size = max(40, min(int(logo_size or 210), 360))
    t_size = max(16, min(int(text_size or 56), 120))
    if resolved_logo and circle_logo:
        resolved_logo = _make_circular_logo(resolved_logo, l_size)

    margin_x = 42
    top_y = 120
    bottom_y_margin = 160  # Keep clear of bottom progress bar & TikTok/Reels UI
    gap = 18

    extra_inputs: List[str] = []
    filters: List[str] = []
    stream = cur_stream

    lw, lh = (0, 0)
    logo_y_px = top_y

    if resolved_logo:
        lw, lh = _get_scaled_logo_dims(resolved_logo, l_size)
        extra_inputs.extend(["-i", resolved_logo])
        l_in = f"[{next_input_idx}:v]"
        next_input_idx += 1

        if pos == "top_left":
            lx_expr, ly_expr = str(margin_x), str(top_y)
            logo_y_px = top_y
        elif pos == "top_center":
            lx_expr, ly_expr = "(W-w)/2", str(top_y)
            logo_y_px = top_y
        elif pos == "bottom_left":
            logo_y_px = max(top_y, canvas_h - bottom_y_margin - lh)
            lx_expr, ly_expr = str(margin_x), f"H-h-{bottom_y_margin}"
        elif pos == "bottom_right":
            logo_y_px = max(top_y, canvas_h - bottom_y_margin - lh)
            lx_expr, ly_expr = f"W-w-{margin_x}", f"H-h-{bottom_y_margin}"
        elif pos == "center":
            offset_up = 24 if clean_text else 0
            logo_y_px = max(0, (canvas_h - lh) // 2 - offset_up)
            lx_expr = "(W-w)/2"
            ly_expr = f"(H-h)/2-{offset_up}" if offset_up else "(H-h)/2"
        else:  # top_right
            lx_expr, ly_expr = f"W-w-{margin_x}", str(top_y)
            logo_y_px = top_y

        filters.append(
            f"{l_in}format=rgba,scale={l_size}:-1:flags=lanczos,colorchannelmixer=aa={op:.2f}[wm_logo]"
        )
        filters.append(f"{stream}[wm_logo]overlay={lx_expr}:{ly_expr}:format=auto[wm_with_logo]")
        stream = "[wm_with_logo]"

    if clean_text:
        font_path = resolve_font_path()
        font_opt = f"fontfile='{_escape_ffmpeg_path(font_path)}':" if font_path else ""
        escaped_text = _escape_drawtext_text(clean_text)
        font_col = _ffmpeg_color(text_color, op)
        shadow_op = max(0.08, op * 0.65)
        shadow_col = f"black@{shadow_op:.2f}"

        if resolved_logo:
            # Align text cleanly beside or below the logo
            if pos == "top_right":
                tx_expr = f"w-{margin_x + lw + gap}-tw"
                ty_expr = f"{logo_y_px + max(0, lh // 2)}-th/2"
            elif pos == "bottom_right":
                tx_expr = f"w-{margin_x + lw + gap}-tw"
                ty_expr = f"h-{bottom_y_margin + max(0, lh // 2)}-th/2"
            elif pos == "top_left":
                tx_expr = str(margin_x + lw + gap)
                ty_expr = f"{logo_y_px + max(0, lh // 2)}-th/2"
            elif pos == "bottom_left":
                tx_expr = str(margin_x + lw + gap)
                ty_expr = f"h-{bottom_y_margin + max(0, lh // 2)}-th/2"
            elif pos == "top_center":
                tx_expr = "(w-tw)/2"
                ty_expr = str(top_y + lh + 10)
            else:  # center
                tx_expr = "(w-tw)/2"
                ty_expr = f"(h/2)+{max(10, lh // 2 - 8)}"
        else:
            if pos == "top_left":
                tx_expr, ty_expr = str(margin_x), str(top_y)
            elif pos == "top_center":
                tx_expr, ty_expr = "(w-tw)/2", str(top_y)
            elif pos == "bottom_left":
                tx_expr, ty_expr = str(margin_x), f"h-th-{bottom_y_margin}"
            elif pos == "bottom_right":
                tx_expr, ty_expr = f"w-tw-{margin_x}", f"h-th-{bottom_y_margin}"
            elif pos == "center":
                tx_expr, ty_expr = "(w-tw)/2", "(h-th)/2"
            else:  # top_right
                tx_expr, ty_expr = f"w-tw-{margin_x}", str(top_y)

        filters.append(
            f"{stream}drawtext={font_opt}text='{escaped_text}':fontsize={t_size}:"
            f"fontcolor={font_col}:shadowcolor={shadow_col}:shadowx=2:shadowy=2:"
            f"x='{tx_expr}':y='{ty_expr}'[wm_with_text]"
        )
        stream = "[wm_with_text]"

        if center_watermark and pos != "center":
            c_op = max(0.08, min(float(center_opacity if center_opacity is not None else 0.22), 0.70))
            c_sz = max(28, min(int(center_text_size or 68), 140))
            c_col = _ffmpeg_color(text_color, c_op)
            c_sh = f"black@{max(0.05, c_op * 0.55):.2f}"
            filters.append(
                f"{stream}drawtext={font_opt}text='{escaped_text}':fontsize={c_sz}:"
                f"fontcolor={c_col}:shadowcolor={c_sh}:shadowx=2:shadowy=2:"
                f"x='(w-tw)/2':y='(h-th)/2'[wm_with_center]"
            )
            stream = "[wm_with_center]"

    return extra_inputs, filters, stream, next_input_idx
