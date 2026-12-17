"""Independent Reup Studio settings manager (isolated from Threads Studio config.json)."""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

BASE_DIR = Path(__file__).resolve().parents[1]
DEFAULT_REUP_SETTINGS_PATH = BASE_DIR / "data" / "reup_settings.json"
DEFAULT_PROFILE_SETTINGS_PATH = BASE_DIR / "data" / "reup_profile_settings.json"

_settings_lock = threading.Lock()

DEFAULT_REUP_SETTINGS: Dict[str, Any] = {
    # 1. Giọng đọc & Dịch thuật
    "voice": "capcut:BV075_streaming",
    "rate": "+15%",
    "pitch": "+0Hz",
    "translation_mode": "genz_viet",  # genz_viet | review_phim | viral | funny | dramatic | serious | natural | literal
    "custom_prompt_default": "",
    "auto_fit_speed": True,
    "max_fit_speed": 1.35,
    "multi_voice_enabled": False,
    "align_to_audio_onsets": True,
    "voice_role_map": {
        "narrator": "",
        "male_main": "capcut:BV075_streaming",
        "male_cocky": "capcut:BV560_streaming",
        "female_main": "capcut:BV074_streaming",
        "female_warm": "capcut:BV562_streaming",
        "cute_child": "capcut:BV421_vivn_streaming",
        "villain": "capcut:BV560_streaming",
    },
    # 2. Âm thanh 3 kênh
    "original_volume": 0.0,
    "tts_volume": 1.0,
    "bgm_volume": 0.15,
    "bgm_choice": "auto_ai",
    "ducking_db": -8.0,
    # 3. Che sub cũ & Đè sub mới
    "mask_old_sub": True,
    "mask_mode": "auto_ocr",  # auto_ocr | manual | none
    "ocr_engine": "auto",  # auto (Gemini Vision -> EasyOCR -> OpenCV) | easyocr
    "ocr_tracking_mode": "static_sub_only",  # static_sub_only | dynamic_sub_only | all_text
    "mask_ignore_watermarks": True,
    "auto_detect_sub_box": True,
    "qa_verify_ocr_before_render": True,
    "subtitle_cover_mode": "auto_by_aspect",  # auto_by_aspect (Dọc: patch_clone / Ngang: frosted_white) | patch_clone | frosted_white | feathered_blur | blur_band | solid_box | none
    "patch_src_mode": "auto",  # auto | manual
    "patch_src_x_percent": -1.0,  # < 0 = auto clean neighbor search; [0.0..0.96] = manual Khung Trắng X
    "patch_src_y_percent": -1.0,  # < 0 = auto clean neighbor search; [0.0..0.96] = manual Khung Trắng Y
    "mask_blur_strength": 18,
    "mask_feather_px": 16,
    "mask_frost_opacity": 0.22,
    "mask_x_percent": 0.04,
    "mask_width_percent": 0.92,
    "mask_y_percent": 0.76,
    "mask_height_percent": 0.08,
    "mask_max_height_percent": 0.09,
    "mask_bg_opacity": 0.75,
    "manual_mask_boxes": [],  # Per-profile saved manual boxes
    "auto_sync_manual_mask_to_settings": True,
    "subtitles_enabled": True,
    "subtitle_display_mode": "progressive_1line",  # progressive_1line | karaoke_1line | static_1line | kinetic_2line
    "subtitle_max_chars_per_line": 28,
    "subtitle_position_mode": "auto_by_aspect",  # auto_by_aspect | at_old_sub | below_video
    "subtitle_y_percent": 0.76,
    "subtitle_font_size": 44,
    "subtitle_color": "#FFE135",
    "subtitle_outline_color": "#000000",
    "video_title_mode": "off",  # off | first_3s | always
    # 3b. Ảnh bìa (Cover Thumbnail)
    "cover_style": "yellow_pill",  # yellow_pill | yellow_outline | raw_frame | gemini_ai
    "cover_label_position": "upper",  # upper | center | lower_mid
    "cover_label_bg_color": "#FFE135",
    "thumbnail_sanitize_cjk": True,  # 3-layer CJK clean scan + patch/inpaint + post-audit
    "thumbnail_fallback_gemini_on_cjk": True,
    # 4. Chèn Meme tùy ý (kèm âm thanh)
    "enable_meme_inserts": False,
    "meme_mode": "auto",  # auto | manual
    "meme_volume": 0.30,
    "meme_position": "bottom_center",  # top_right | bottom_center | center
    "manual_memes": [],  # [{"time_sec": 5.0, "meme_file": "bruh.gif", "duration_sec": 2.0}]
    # 5. Khung hình, Anti-Reup & Branding
    "frame_mode": "white_bg",  # white_bg | blur_bg | crop_fill | ratio_4x5 | original
    "anti_reup": True,
    "video_speed": 1.04,
    "anti_reup_brightness": 0.02,
    "anti_reup_contrast": 1.04,
    "anti_reup_saturation": 1.07,
    "zoom_percent": 102,
    "mirror_video": False,
    "use_db_channel_watermark": True,
    "logo_path": "",
    "logo_opacity": 0.90,
    "watermark_text": "",
    "watermark_position": "top_right",  # top_right | top_left | top_center | bottom_right | bottom_left | center
    "watermark_text_size": 56,
    "watermark_logo_size": 120,
    "watermark_text_color": "#FFFFFF",
    "watermark_circle_logo": True,
    "watermark_center_enabled": True,
    "watermark_center_opacity": 0.22,
    "enable_voice_cta": False,
    "voice_cta_text": "Nếu thấy hay hãy bấm tim và theo dõi kênh để xem thêm nhiều video thú vị nhé!",
    # 6. Hàng đợi đa luồng & Phân kho theo Profile
    "max_workers": 2,
    "default_profile_slug": "default",
    "auto_profile_by_creator": False,
}


def merge_with_defaults(raw: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Merge partial settings dict onto DEFAULT_REUP_SETTINGS with safe bounds."""
    merged = copy.deepcopy(DEFAULT_REUP_SETTINGS)
    if not isinstance(raw, dict):
        return merged

    for k, default_val in DEFAULT_REUP_SETTINGS.items():
        if k not in raw or raw[k] is None:
            continue
        val = raw[k]
        if isinstance(default_val, bool):
            merged[k] = bool(val)
        elif isinstance(default_val, int):
            try:
                merged[k] = int(val)
            except (TypeError, ValueError):
                pass
        elif isinstance(default_val, float):
            try:
                merged[k] = float(val)
            except (TypeError, ValueError):
                pass
        elif isinstance(default_val, list):
            merged[k] = list(val) if isinstance(val, list) else copy.deepcopy(default_val)
        elif isinstance(default_val, dict):
            base_map = copy.deepcopy(default_val)
            if isinstance(val, dict):
                for dk, dv in val.items():
                    if dk is not None and dv is not None:
                        base_map[str(dk).strip()] = str(dv).strip()
            merged[k] = base_map
        else:
            merged[k] = str(val)

    # Clamp numeric bounds
    merged["max_fit_speed"] = max(1.0, min(float(merged["max_fit_speed"]), 2.0))
    merged["original_volume"] = max(0.0, min(float(merged["original_volume"]), 2.0))
    merged["tts_volume"] = max(0.1, min(float(merged["tts_volume"]), 2.0))
    merged["bgm_volume"] = max(0.0, min(float(merged["bgm_volume"]), 1.5))
    merged["meme_volume"] = max(0.0, min(float(merged["meme_volume"]), 2.0))
    merged["mask_x_percent"] = max(0.0, min(float(merged.get("mask_x_percent") or 0.04), 0.90))
    merged["mask_width_percent"] = max(0.08, min(float(merged.get("mask_width_percent") or 0.92), 1.0 - merged["mask_x_percent"]))
    merged["mask_y_percent"] = max(0.0, min(float(merged["mask_y_percent"]), 0.92))
    merged["mask_height_percent"] = max(0.04, min(float(merged["mask_height_percent"]), 0.45))
    merged["mask_max_height_percent"] = max(0.05, min(float(merged.get("mask_max_height_percent") or 0.09), 0.24))
    merged["mask_bg_opacity"] = max(0.0, min(float(merged["mask_bg_opacity"]), 1.0))
    merged["mask_frost_opacity"] = max(0.10, min(float(merged.get("mask_frost_opacity") or 0.22), 0.70))
    merged["mask_blur_strength"] = max(4, min(int(merged.get("mask_blur_strength") or 18), 35))
    merged["mask_feather_px"] = max(6, min(int(merged.get("mask_feather_px") or 16), 96))
    if merged.get("subtitle_cover_mode") not in ("auto_by_aspect", "patch_clone", "frosted_white", "feathered_blur", "blur_band", "solid_box", "none"):
        merged["subtitle_cover_mode"] = "auto_by_aspect"
    if merged.get("patch_src_mode") not in ("auto", "manual"):
        merged["patch_src_mode"] = "auto"
    for _pk in ("patch_src_x_percent", "patch_src_y_percent"):
        try:
            _pv = float(merged.get(_pk) if merged.get(_pk) is not None else -1.0)
            merged[_pk] = round(max(0.0, min(_pv, 0.96)), 4) if _pv >= 0.0 else -1.0
        except (TypeError, ValueError):
            merged[_pk] = -1.0
    merged["subtitle_y_percent"] = max(0.05, min(float(merged["subtitle_y_percent"]), 0.95))
    merged["subtitle_font_size"] = max(24, min(int(merged["subtitle_font_size"]), 120))
    if merged.get("subtitle_display_mode") not in ("progressive_1line", "karaoke_1line", "static_1line", "kinetic_2line"):
        merged["subtitle_display_mode"] = "progressive_1line"
    merged["subtitle_max_chars_per_line"] = max(18, min(int(merged.get("subtitle_max_chars_per_line") or 30), 44))
    if merged.get("subtitle_position_mode") not in ("auto_by_aspect", "at_old_sub", "below_video"):
        merged["subtitle_position_mode"] = "auto_by_aspect"
    if merged.get("video_title_mode") not in ("off", "first_3s", "always"):
        merged["video_title_mode"] = "off"
    merged["video_speed"] = round(max(0.85, min(float(merged.get("video_speed") or 1.0), 1.25)), 2)
    merged["anti_reup_brightness"] = round(max(-0.15, min(float(merged.get("anti_reup_brightness") or 0.0), 0.15)), 3)
    merged["anti_reup_contrast"] = round(max(0.85, min(float(merged.get("anti_reup_contrast") or 1.04), 1.25)), 2)
    merged["anti_reup_saturation"] = round(max(0.80, min(float(merged.get("anti_reup_saturation") or 1.07), 1.35)), 2)
    merged["zoom_percent"] = max(100, min(int(merged["zoom_percent"]), 125))
    merged["logo_opacity"] = max(0.1, min(float(merged["logo_opacity"]), 1.0))
    if merged.get("watermark_position") not in ("top_right", "top_left", "top_center", "bottom_right", "bottom_left", "center"):
        merged["watermark_position"] = "top_right"
    merged["watermark_text_size"] = max(16, min(int(merged.get("watermark_text_size") or 32), 96))
    merged["watermark_logo_size"] = max(40, min(int(merged.get("watermark_logo_size") or 96), 320))
    merged["max_workers"] = max(1, min(int(merged.get("max_workers") or 2), 3))
    if merged.get("mask_mode") not in ("auto_ocr", "manual", "none"):
        merged["mask_mode"] = "auto_ocr" if merged.get("auto_detect_sub_box", True) else "manual"
    if merged.get("ocr_tracking_mode") not in ("static_sub_only", "dynamic_sub_only", "all_text"):
        merged["ocr_tracking_mode"] = "static_sub_only"
    merged["mask_ignore_watermarks"] = bool(merged.get("mask_ignore_watermarks", True))
    merged["qa_verify_ocr_before_render"] = bool(merged.get("qa_verify_ocr_before_render", True))
    clean_boxes = []
    for box in (merged.get("manual_mask_boxes") or []):
        if not isinstance(box, dict):
            continue
        try:
            bx = max(0.0, min(float(box.get("x_percent", 0.04)), 0.90))
            by = max(0.0, min(float(box.get("y_percent", 0.72)), 0.92))
            bw = max(0.06, min(float(box.get("width_percent", 0.92)), 1.0 - bx))
            bh = max(0.04, min(float(box.get("height_percent", 0.14)), 1.0 - by))
            box_item = {
                "x_percent": round(bx, 3),
                "y_percent": round(by, 3),
                "width_percent": round(bw, 3),
                "height_percent": round(bh, 3),
                "region": str(box.get("region") or "manual")[:24],
            }
            for _pk, _limit in (("patch_src_x_percent", 1.0 - bw), ("patch_src_y_percent", 1.0 - bh)):
                if box.get(_pk) is not None:
                    try:
                        _pv = float(box.get(_pk))
                        if _pv >= 0.0:
                            box_item[_pk] = round(max(0.0, min(_pv, max(0.0, _limit))), 4)
                    except (TypeError, ValueError):
                        pass
            clean_boxes.append(box_item)
        except (TypeError, ValueError):
            continue
    merged["manual_mask_boxes"] = clean_boxes
    sc_hex = str(merged.get("subtitle_color") or "#FFE135").strip()
    if not (sc_hex.startswith("#") and len(sc_hex) == 7):
        sc_hex = "#FFE135"
    merged["subtitle_color"] = sc_hex.upper()
    so_hex = str(merged.get("subtitle_outline_color") or "#000000").strip()
    if not (so_hex.startswith("#") and len(so_hex) == 7):
        so_hex = "#000000"
    merged["subtitle_outline_color"] = so_hex.upper()
    if merged.get("cover_style") not in ("yellow_pill", "yellow_outline", "raw_frame", "gemini_ai"):
        merged["cover_style"] = "yellow_pill"
    merged["thumbnail_sanitize_cjk"] = bool(merged.get("thumbnail_sanitize_cjk", True))
    merged["thumbnail_fallback_gemini_on_cjk"] = bool(merged.get("thumbnail_fallback_gemini_on_cjk", True))
    if merged.get("cover_label_position") not in ("upper", "center", "lower_mid"):
        merged["cover_label_position"] = "upper"
    bg_hex = str(merged.get("cover_label_bg_color") or "#FFE135").strip()
    if not (bg_hex.startswith("#") and len(bg_hex) == 7):
        bg_hex = "#FFE135"
    merged["cover_label_bg_color"] = bg_hex.upper()
    return merged


def _resolve_settings_path(settings_path: str | Path | None = None) -> Path:
    if settings_path:
        return Path(settings_path)
    env_p = os.environ.get("REUP_SETTINGS_PATH", "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_REUP_SETTINGS_PATH


def _local_load_reup_settings(path: Path) -> Dict[str, Any]:
    with _settings_lock:
        if not path.exists():
            return copy.deepcopy(DEFAULT_REUP_SETTINGS)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return merge_with_defaults(data)
        except Exception:
            return copy.deepcopy(DEFAULT_REUP_SETTINGS)


def _local_save_reup_settings(merged: Dict[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    target = path or _resolve_settings_path(None)
    clean = merge_with_defaults(merged)
    with _settings_lock:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
    return clean


def _use_supabase(settings_path: str | Path | None) -> bool:
    return settings_path is None and not os.environ.get("REUP_SETTINGS_PATH", "").strip()


def load_reup_settings(settings_path: str | Path | None = None) -> Dict[str, Any]:
    """Load Reup settings from Supabase (if configured) or JSON file fallback."""
    if _use_supabase(settings_path):
        try:
            import supabase_store
            if supabase_store.is_configured():
                client = supabase_store.get_client()
                ws = supabase_store.get_workspace()
                if client is not None:
                    rows = client.select("studio_reup_settings", {"workspace": f"eq.{ws}", "select": "settings"})
                    if rows and isinstance(rows[0].get("settings"), dict):
                        return merge_with_defaults(rows[0]["settings"])
        except Exception:
            pass
    return _local_load_reup_settings(_resolve_settings_path(settings_path))


def save_reup_settings(new_settings: Dict[str, Any], settings_path: str | Path | None = None) -> Dict[str, Any]:
    """Validate, merge, and save Reup settings to Supabase (if configured) and local JSON mirror."""
    path = _resolve_settings_path(settings_path)
    current = load_reup_settings(settings_path)
    merged = _local_save_reup_settings({**current, **(new_settings or {})}, path)
    if _use_supabase(settings_path):
        try:
            import supabase_store
            if supabase_store.is_configured():
                client = supabase_store.get_client()
                ws = supabase_store.get_workspace()
                if client is not None:
                    client.upsert(
                        "studio_reup_settings",
                        [{"workspace": ws, "settings": merged}],
                        on_conflict="workspace",
                        returning="minimal",
                    )
        except Exception:
            pass
    return merged


# ---------------------------------------------------------------------------
# Per-Profile Reup Settings Overrides (`data/reup_profile_settings.json`)
# ---------------------------------------------------------------------------

def _resolve_profile_settings_path(profile_settings_path: str | Path | None = None) -> Path:
    if profile_settings_path:
        return Path(profile_settings_path)
    env_p = os.environ.get("REUP_PROFILE_SETTINGS_PATH", "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_PROFILE_SETTINGS_PATH


def _use_profile_cloud(profile_settings_path: str | Path | None) -> bool:
    return (
        profile_settings_path is None
        and not os.environ.get("REUP_PROFILE_SETTINGS_PATH", "").strip()
        and not os.environ.get("REUP_SETTINGS_PATH", "").strip()
        and not os.environ.get("PYTEST_CURRENT_TEST")
    )


def _normalize_profile_key(profile_slug: str) -> str:
    raw = str(profile_slug or "").strip()
    if not raw or raw in ("__global__", "global", "all"):
        return ""
    return raw


def _read_all_profile_overrides(profile_settings_path: str | Path | None = None) -> Dict[str, Dict[str, Any]]:
    path = _resolve_profile_settings_path(profile_settings_path)
    data: Dict[str, Dict[str, Any]] = {}
    with _settings_lock:
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, dict) and str(k).strip():
                            data[str(k).strip()] = dict(v)
            except Exception:
                data = {}
    if not data and _use_profile_cloud(profile_settings_path):
        try:
            import db_store
            st = db_store.get_studio_settings()
            raw_cloud = st.get("reup_profile_settings")
            if raw_cloud:
                parsed = json.loads(raw_cloud) if isinstance(raw_cloud, str) else raw_cloud
                if isinstance(parsed, dict):
                    data = {str(k).strip(): dict(v) for k, v in parsed.items() if isinstance(v, dict) and str(k).strip()}
        except Exception:
            pass
    return data


def _write_all_profile_overrides(data: Dict[str, Dict[str, Any]], profile_settings_path: str | Path | None = None) -> None:
    path = _resolve_profile_settings_path(profile_settings_path)
    with _settings_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    if _use_profile_cloud(profile_settings_path):
        try:
            import db_store
            db_store.save_studio_settings({"reup_profile_settings": json.dumps(data, ensure_ascii=False)})
        except Exception:
            pass


def list_profile_reup_settings(profile_settings_path: str | Path | None = None) -> Dict[str, Dict[str, Any]]:
    """Return map of profile_slug -> custom Reup settings override dict."""
    return _read_all_profile_overrides(profile_settings_path)


def load_profile_reup_settings(
    profile_slug: str = "",
    *,
    settings_path: str | Path | None = None,
    profile_settings_path: str | Path | None = None,
) -> Dict[str, Any]:
    """Load effective Reup settings for a profile (Global defaults merged with profile override)."""
    base = load_reup_settings(settings_path)
    pkey = _normalize_profile_key(profile_slug)
    if not pkey:
        return base
    overrides = _read_all_profile_overrides(profile_settings_path)
    prof_ov = overrides.get(pkey)
    if not isinstance(prof_ov, dict) or not prof_ov:
        return base
    merged = merge_with_defaults({**base, **prof_ov})
    # max_workers is strictly global across all Pages so switching/queuing Pages cannot multiply threads
    merged["max_workers"] = base["max_workers"]
    return merged


def save_profile_reup_settings(
    profile_slug: str,
    new_settings: Dict[str, Any],
    *,
    settings_path: str | Path | None = None,
    profile_settings_path: str | Path | None = None,
) -> Dict[str, Any]:
    """Save Reup settings either globally (`__global__`) or scoped cleanly to a single profile."""
    pkey = _normalize_profile_key(profile_slug)
    if not pkey:
        return save_reup_settings(new_settings, settings_path=settings_path)
    base = load_reup_settings(settings_path)
    overrides = _read_all_profile_overrides(profile_settings_path)
    prev_ov = overrides.get(pkey) if isinstance(overrides.get(pkey), dict) else {}
    raw_new = dict(new_settings or {})
    raw_new.pop("max_workers", None)
    cleaned = merge_with_defaults({**base, **prev_ov, **raw_new})
    cleaned["max_workers"] = base["max_workers"]
    overrides[pkey] = {k: v for k, v in cleaned.items() if k != "max_workers"}
    _write_all_profile_overrides(overrides, profile_settings_path)
    return cleaned


def reset_profile_reup_settings(
    profile_slug: str,
    *,
    profile_settings_path: str | Path | None = None,
) -> bool:
    """Remove per-profile override so profile falls back to Global Reup settings."""
    pkey = _normalize_profile_key(profile_slug)
    if not pkey:
        return False
    overrides = _read_all_profile_overrides(profile_settings_path)
    if pkey not in overrides:
        return False
    overrides.pop(pkey, None)
    _write_all_profile_overrides(overrides, profile_settings_path)
    return True


def copy_profile_reup_settings(
    src_profile_slug: str,
    dst_profile_slug: str,
    *,
    settings_path: str | Path | None = None,
    profile_settings_path: str | Path | None = None,
) -> Dict[str, Any]:
    """Copy effective settings from `src_profile_slug` into `dst_profile_slug`."""
    src_cfg = load_profile_reup_settings(
        src_profile_slug,
        settings_path=settings_path,
        profile_settings_path=profile_settings_path,
    )
    return save_profile_reup_settings(
        dst_profile_slug,
        src_cfg,
        settings_path=settings_path,
        profile_settings_path=profile_settings_path,
    )
