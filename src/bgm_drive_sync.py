"""On-demand Google Drive Background Music (BGM) Sync & Tag-based Random Picker.

Syncs `music_manifest.json` from the shared Drive Music Library folder
(`1Uuv6Mw_-7FvVzeS5pd1rpUALPHIHiddH`) into `data/bgm_drive_manifest.json`
and downloads requested tracks on-demand into `assets/bgm/`.
"""

from __future__ import annotations

import html as _html
import json
import os
import random
import re
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import unicodedata

BASE_DIR = Path(__file__).resolve().parents[1]
BGM_DIR = BASE_DIR / "assets" / "bgm"
BGM_MANIFEST_PATH = BASE_DIR / "data" / "bgm_drive_manifest.json"

DEFAULT_BGM_DRIVE_FOLDER_ID = "1Uuv6Mw_-7FvVzeS5pd1rpUALPHIHiddH"
DEFAULT_BGM_MANIFEST_FILE_ID = "13xPT7Qqal6LQU5nbstBQygfv2WZvlXZj"
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".aac", ".flac")

BGM_CATEGORY_LABELS: Dict[str, str] = {
    "funny": "😂 Hài hước / Tấu hài / Meme",
    "upbeat": "⚡ Vui tươi / Sôi động / Nhịp nhanh",
    "tension": "⏳ Kịch tính / Hồi hộp / Rượt đuổi",
    "horror": "👻 Kinh dị / Ma mị / Rùng rợn",
    "epic": "⚔️ Sử thi / Lật kèo / Ngầu",
    "lofi": "☕ Lofi Chill / Ấm áp / Thư giãn",
    "curious": "🔬 Khoa học / Khám phá / Công nghệ",
    "gentle": "🎹 Piano nhẹ / Tâm sự",
    "sad": "🌧️ Buồn / Sâu lắng",
    "phonk": "🏎️ Phonk / Drift Kịch tính",
    "cine_epic": "⚔️ Sử thi / Hoành tráng",
    "cine_tension": "⏳ Căng thẳng / Hồi hộp",
    "cine_dark": "🌑 U ám / Nặng nề",
    "cine_mystery": "🕵️ Bí ẩn / Trinh thám",
    "cine_emotion": "💫 Cảm xúc / Điện ảnh",
    "custom": "🎵 Nhạc Drive (Tùy chỉnh)",
}

CATEGORY_ALIASES: Dict[str, str] = {
    "funny": "funny",
    "hai": "funny",
    "hai huoc": "funny",
    "tau hai": "funny",
    "meme": "funny",
    "vui nhon": "funny",
    "troll": "funny",
    "upbeat": "upbeat",
    "vui": "upbeat",
    "vui ve": "upbeat",
    "vui tuoi": "upbeat",
    "soi dong": "upbeat",
    "nang dong": "upbeat",
    "happy": "upbeat",
    "energetic": "upbeat",
    "tension": "tension",
    "cine_tension": "tension",
    "kich tinh": "tension",
    "hoi hop": "tension",
    "ruot duoi": "tension",
    "cang thang": "tension",
    "suspense": "tension",
    "chase": "tension",
    "drama": "tension",
    "horror": "horror",
    "kinh di": "horror",
    "ma": "horror",
    "ma mi": "horror",
    "rung ron": "horror",
    "creepy": "horror",
    "scary": "horror",
    "epic": "epic",
    "cine_epic": "epic",
    "su thi": "epic",
    "hoanh trang": "epic",
    "lat keo": "epic",
    "battle": "epic",
    "heroic": "epic",
    "lofi": "lofi",
    "chill": "lofi",
    "thu gian": "lofi",
    "am ap": "lofi",
    "cozy": "lofi",
    "vlog": "lofi",
    "curious": "curious",
    "khoa hoc": "curious",
    "kham pha": "curious",
    "cong nghe": "curious",
    "science": "curious",
    "tech": "curious",
    "documentary": "curious",
    "gentle": "gentle",
    "piano": "gentle",
    "nhe nhang": "gentle",
    "piano nhe": "gentle",
    "tam su": "gentle",
    "acoustic": "gentle",
    "soft": "gentle",
    "sad": "sad",
    "buon": "sad",
    "sau lang": "sad",
    "cam xuc": "sad",
    "cine_emotion": "sad",
    "melancholy": "sad",
    "phonk": "phonk",
    "drift": "phonk",
    "edm": "phonk",
    "cine_dark": "horror",
    "cine_mystery": "tension",
}

CATEGORY_EQUIVALENTS: Dict[str, List[str]] = {
    "funny": ["funny"],
    "upbeat": ["upbeat"],
    "tension": ["tension", "cine_tension", "cine_mystery"],
    "cine_tension": ["cine_tension", "tension", "cine_mystery"],
    "horror": ["horror", "cine_dark"],
    "epic": ["epic", "cine_epic"],
    "cine_epic": ["cine_epic", "epic"],
    "lofi": ["lofi"],
    "curious": ["curious"],
    "gentle": ["gentle", "cine_emotion"],
    "sad": ["sad", "cine_emotion"],
    "phonk": ["phonk"],
}

TONE_DEFAULT_BGM_MOODS: Dict[str, List[str]] = {
    "gaming_comedy": ["funny", "upbeat", "tension", "epic"],
    "pet_drama": ["funny", "tension", "epic"],
    "cooking_home": ["lofi", "upbeat", "gentle"],
    "cleaning_makeover": ["upbeat", "lofi", "gentle"],
    "science_explainer": ["curious", "lofi", "gentle"],
    "life_hacks": ["upbeat", "lofi", "gentle"],
    "review_phim": ["tension", "sad", "epic", "gentle"],
    "genz_viet": ["upbeat", "funny", "lofi"],
    "viral": ["tension", "upbeat", "epic"],
    "funny": ["funny", "upbeat"],
    "dramatic": ["tension", "epic", "sad"],
    "natural": ["gentle", "lofi"],
}


def _strip_accents(text: str) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return s.replace("đ", "d").replace("Đ", "D")


def _normalize_bgm_category_name(raw: str) -> str:
    """Map Drive subfolder names or tag names (Vietnamese/English) to canonical category keys."""
    s = _strip_accents(raw).lower().strip()
    s = re.sub(r"^\d+[._\-\s]*", "", s)
    s = re.sub(r"[^a-z0-9_]+", " ", s).strip()
    if not s:
        return ""
    if s in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[s]
    s_under = s.replace(" ", "_")
    if s_under in CATEGORY_ALIASES:
        return CATEGORY_ALIASES[s_under]
    for alias, target in sorted(CATEGORY_ALIASES.items(), key=lambda kv: len(kv[0]), reverse=True):
        if alias in s:
            return target
    return ""


def is_likely_vocal_track(
    filename: str,
    display_name: str = "",
    meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Detect whether a track is likely a vocal song (to exclude from background narration beds)."""
    if isinstance(meta, dict) and "has_vocal" in meta:
        return bool(meta.get("has_vocal"))
    fn_low = str(filename or "").lower().strip()
    if fn_low.startswith(("funny_", "upbeat_", "tension_", "horror_", "epic_", "lofi_", "curious_", "gentle_", "sad_", "phonk_", "cine_")):
        return False
    combined = f"{fn_low} {str(display_name or '').lower()}".strip()
    combined_ascii = _strip_accents(combined)
    norm_ascii = re.sub(r"[^a-z0-9]+", " ", combined_ascii).strip()
    if any(k in combined_ascii or k in norm_ascii for k in (
        "instrumental", "no vocal", "no-vocal", "khong loi", "beat only",
        "music box", "relaxingmusic", "piano", "ambient", "soundtrack",
    )):
        return False
    if re.search(r"\bmv\b", norm_ascii):
        return True
    vocal_markers = (
        "vietsub", "lyric", "lyrics", "ft.", " feat ", "featuring",
        "official music video", "official mv", "vocal", "karaoke",
        "lullaby", "asphyxia", "beast fiction", "beast-fiction",
        "tuy hong nhan", "noi nho tua thien ha", "nu cuoi cua co ay",
        "you don t know me", "you don't know me", "despair looked at her",
        "nevada", "cartoon jeja on on", "cartoon-jeja-on-on",
        "cartoon on on",
    )
    return any(m in combined_ascii or m in norm_ascii for m in vocal_markers)


def _resolve_bgm_folder_id(folder_id: str = "") -> str:
    fid = str(folder_id or "").strip()
    if fid and fid != DEFAULT_BGM_DRIVE_FOLDER_ID:
        return fid
    try:
        import drive_sync_orchestrator
        return drive_sync_orchestrator.load_drive_sync_config().get("bgm_folder_id") or DEFAULT_BGM_DRIVE_FOLDER_ID
    except Exception:
        return fid or DEFAULT_BGM_DRIVE_FOLDER_ID


def _list_drive_folder_via_api(folder_id: str, oauth_token: str) -> Optional[Tuple[List[Dict[str, str]], List[Dict[str, str]]]]:
    """List files and subfolders in a Drive folder using OAuth v3 API when token is available."""
    tok = str(oauth_token or "").strip()
    if not tok or not folder_id:
        return None
    try:
        import requests
        q = f"'{folder_id}' in parents and trashed = false"
        url = (
            "https://www.googleapis.com/drive/v3/files"
            f"?q={urllib.parse.quote(q)}&fields=files(id,name,mimeType)&pageSize=200"
        )
        r = requests.get(url, headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        if r.status_code != 200:
            return None
        files_out: List[Dict[str, str]] = []
        subfolders_out: List[Dict[str, str]] = []
        for f in (r.json().get("files") or []):
            fid = str(f.get("id") or "").strip()
            name = str(f.get("name") or "").strip()
            mime = str(f.get("mimeType") or "").lower()
            if not fid or not name:
                continue
            if mime == "application/vnd.google-apps.folder":
                subfolders_out.append({"drive_id": fid, "name": name})
            elif name.lower().endswith(AUDIO_EXTS) or name.lower() == "music_manifest.json":
                files_out.append({"drive_id": fid, "name": name})
        return files_out, subfolders_out
    except Exception:
        return None


def _parse_embeddedfolderview_entries(html: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Extract both audio/manifest files and category subfolders from Drive embeddedfolderview HTML."""
    files_out: List[Dict[str, str]] = []
    subfolders_out: List[Dict[str, str]] = []
    seen_f = set()
    seen_d = set()
    blocks = re.findall(
        r'(<div[^>]+id="entry-([A-Za-z0-9_-]{15,})"[^>]*>.*?)(?=<div[^>]+id="entry-|\Z)',
        html,
        re.S,
    )
    if not blocks:
        entries = re.findall(r'id="entry-([A-Za-z0-9_-]{15,})".*?flip-entry-title">([^<]+)<', html, re.S)
        for fid, raw_name in entries:
            nm = _html.unescape(raw_name.strip())
            low = nm.lower()
            if low.endswith(AUDIO_EXTS) or low == "music_manifest.json":
                if fid not in seen_f:
                    seen_f.add(fid)
                    files_out.append({"drive_id": fid, "name": nm})
            elif "." not in nm and fid not in seen_d:
                seen_d.add(fid)
                subfolders_out.append({"drive_id": fid, "name": nm})
        return files_out, subfolders_out

    for block, fid in blocks:
        m_title = re.search(r'flip-entry-title">([^<]+)<', block)
        if not m_title:
            continue
        nm = _html.unescape(m_title.group(1).strip())
        low = nm.lower()
        is_folder_link = ("/drive/folders/" in block) or ("/folderview" in block) or ("folder" in block.lower() and not low.endswith(AUDIO_EXTS) and low != "music_manifest.json")
        if low.endswith(AUDIO_EXTS) or low == "music_manifest.json":
            if fid not in seen_f:
                seen_f.add(fid)
                files_out.append({"drive_id": fid, "name": nm})
        elif is_folder_link or ("." not in nm and fid not in seen_d):
            if fid not in seen_d:
                seen_d.add(fid)
                subfolders_out.append({"drive_id": fid, "name": nm})
    return files_out, subfolders_out


def list_drive_bgm_files(
    folder_id: str = DEFAULT_BGM_DRIVE_FOLDER_ID,
    *,
    oauth_token: str = "",
    max_depth: int = 2,
) -> List[Dict[str, str]]:
    """List MP3/audio files, manifest JSON, and category subfolders recursively from Google Drive."""
    items: List[Dict[str, str]] = []
    seen_files = set()
    visited_folders = set()

    def _walk(fid: str, subfolder_name: str, folder_cat: str, depth: int) -> None:
        if not fid or fid in visited_folders or depth > max_depth:
            return
        visited_folders.add(fid)

        api_res = _list_drive_folder_via_api(fid, oauth_token)
        if api_res is not None:
            files_found, subfolders_found = api_res
        else:
            url = f"https://drive.google.com/embeddedfolderview?id={urllib.parse.quote(fid)}#list"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            html = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", errors="ignore")
            files_found, subfolders_found = _parse_embeddedfolderview_entries(html)

        for f in files_found:
            did = f["drive_id"]
            if did in seen_files:
                continue
            seen_files.add(did)
            items.append({
                "drive_id": did,
                "name": f["name"],
                "subfolder": subfolder_name,
                "folder_category": folder_cat,
            })

        if depth < max_depth:
            for sf in subfolders_found:
                sf_name = sf["name"]
                sf_cat = _normalize_bgm_category_name(sf_name) or folder_cat
                _walk(sf["drive_id"], sf_name, sf_cat, depth + 1)

    _walk(folder_id, "", "", 0)
    return items


def _download_json_from_drive(file_id: str) -> Optional[Dict[str, Any]]:
    try:
        url = f"https://drive.google.com/uc?export=download&id={urllib.parse.quote(file_id)}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        raw = urllib.request.urlopen(req, timeout=25).read().decode("utf-8", errors="ignore")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _download_bgm_file(file_id: str, dest_path: Path, oauth_token: str = "") -> bool:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if oauth_token:
        try:
            import drive_sync_orchestrator
            return drive_sync_orchestrator.download_drive_file_with_oauth(
                file_id, dest_path, oauth_token=oauth_token, timeout=90
            )
        except Exception:
            pass
    try:
        import meme_drive_sync
        return meme_drive_sync.download_drive_file(file_id, dest_path, timeout=90)
    except Exception:
        return False


def _clean_bgm_display_name(filename: str) -> str:
    """Turn raw downloader filenames (e.g. `YTSave.to_YouTube_Media_<id>_Title_008_128k.m4a`) into clean labels."""
    stem = Path(str(filename or "")).stem.strip()
    if not stem:
        return "Track"
    stem = re.sub(r"^YTSave\.to_YouTube_Media_[A-Za-z0-9_-]{6,15}_", "", stem, flags=re.I)
    stem = re.sub(r"_(?:\d{2,4}k|\d{3}_\d{2,4}k)$", "", stem, flags=re.I)
    stem = re.sub(r"[-_]+", " ", stem)
    stem = re.sub(r"\s{2,}", " ", stem).strip(" -_")
    return stem or Path(str(filename)).stem


def _infer_bgm_category(filename: str) -> str:
    low = (filename or "").lower()
    low_ascii = _strip_accents(low)
    for prefix in sorted(BGM_CATEGORY_LABELS.keys(), key=len, reverse=True):
        if low.startswith(prefix):
            return prefix
    if "upbeat" in low_ascii or "happy" in low_ascii:
        return "upbeat"
    if any(k in low_ascii for k in ("horror", "scary", "creepy", "ghost", "kinh di", "rung ron")):
        return "horror"
    if any(k in low_ascii for k in ("tension", "suspense", "chase", "kich tinh", "hoi hop")):
        return "tension"
    if any(k in low_ascii for k in ("curious", "science", "khoa hoc", "kham pha")):
        return "curious"
    if any(k in low_ascii for k in ("two-steps", "two steps", "epic", "ost", "orchestra", "battle", "star-sky", "star sky")):
        return "cine_epic"
    if any(k in low_ascii for k in ("phonk", "drift", "bad-style", "bad style")):
        return "phonk"
    if any(k in low_ascii for k in ("funny", "meme", "duck", "weasel", "hai huoc")):
        return "funny"
    if any(k in low_ascii for k in ("sad", "melancholy", "despair", "noi nho", "noi-nho", "buon", "lullaby")):
        return "sad"
    if any(k in low_ascii for k in ("piano", "gentle", "daytime", "guitar", "nhe nhang")):
        return "gentle"
    if "chill" in low_ascii or "lofi" in low_ascii:
        return "lofi"
    return "custom"


def _resolve_local_rel_path(item: Dict[str, Any]) -> str:
    rel = str(item.get("local_rel_path") or "").strip()
    if rel:
        return rel
    fname = str(item.get("filename") or "").strip()
    sub = str(item.get("subfolder") or "").strip()
    cat = str(item.get("folder_category") or item.get("category") or "").strip()
    if sub and cat:
        return f"{cat}/{fname}"
    return fname


def _find_local_track_path(item: Dict[str, Any], bgm_dir: Optional[Path] = None) -> Optional[Path]:
    bgm_dir = bgm_dir or BGM_DIR
    fname = str(item.get("filename") or "").strip()
    if not fname:
        return None
    rel = _resolve_local_rel_path(item)
    cat = str(item.get("category") or "").strip()
    candidates = [bgm_dir / rel, bgm_dir / fname]
    if cat:
        candidates.append(bgm_dir / cat / fname)
    for cand in candidates:
        if cand.is_file() and cand.stat().st_size > 2048:
            return cand
    return None


def _dest_local_track_path(item: Dict[str, Any], bgm_dir: Optional[Path] = None) -> Path:
    bgm_dir = bgm_dir or BGM_DIR
    rel = _resolve_local_rel_path(item)
    return bgm_dir / rel


def sync_bgm_manifest(
    folder_id: str = "",
    oauth_token: str = "",
    manifest_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Sync BGM catalog (including category subfolders) from live Google Drive into manifest JSON."""
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    fid = _resolve_bgm_folder_id(folder_id)
    live_entries: List[Dict[str, str]] = []
    try:
        if oauth_token:
            try:
                live_entries = list_drive_bgm_files(fid, oauth_token=oauth_token)
            except TypeError:
                live_entries = list_drive_bgm_files(fid)
        else:
            live_entries = list_drive_bgm_files(fid)
    except Exception:
        live_entries = []

    manifest_fid = DEFAULT_BGM_MANIFEST_FILE_ID
    live_audio: List[Dict[str, str]] = []
    for e in live_entries:
        nm = str(e.get("name") or "").strip()
        if nm.lower() == "music_manifest.json":
            manifest_fid = e["drive_id"]
        elif nm.lower().endswith(AUDIO_EXTS):
            live_audio.append({
                "drive_id": e["drive_id"],
                "name": nm,
                "subfolder": str(e.get("subfolder") or "").strip(),
                "folder_category": str(e.get("folder_category") or "").strip(),
            })

    # Load optional remote manifest ONLY as a metadata lookup map (never keeps deleted Drive tracks)
    meta_by_filename: Dict[str, Dict[str, Any]] = {}
    remote_manifest = _download_json_from_drive(manifest_fid)
    if isinstance(remote_manifest, dict) and isinstance(remote_manifest.get("items"), list):
        for raw_it in remote_manifest["items"]:
            if not isinstance(raw_it, dict):
                continue
            fname = str(raw_it.get("filename") or "").strip()
            if fname:
                meta_by_filename[fname.lower()] = raw_it

    items: List[Dict[str, Any]] = []
    live_synced = bool(live_audio)
    if live_audio:
        for idx, e in enumerate(live_audio, 1):
            fname = e["name"]
            meta = meta_by_filename.get(fname.lower()) or {}
            folder_cat = str(e.get("folder_category") or "").strip()
            inferred_cat = _infer_bgm_category(fname)
            cat = folder_cat or str(meta.get("category") or inferred_cat).strip()
            disp = str(meta.get("name") or _clean_bgm_display_name(fname)).strip()
            has_vocal = is_likely_vocal_track(fname, disp, meta)
            sub_name = str(e.get("subfolder") or "").strip()
            local_rel = f"{cat}/{fname}" if (sub_name and cat) else fname
            tags = [str(t).strip() for t in (meta.get("tags") or [cat]) if str(t).strip()]
            if cat and cat not in tags:
                tags.insert(0, cat)
            items.append({
                **meta,
                "id": str(meta.get("id") or f"mus-live-{idx:03d}"),
                "filename": fname,
                "name": disp,
                "category": cat,
                "subfolder": sub_name,
                "folder_category": folder_cat,
                "local_rel_path": local_rel,
                "has_vocal": has_vocal,
                "drive_file_id": e["drive_id"],
                "mood": str(meta.get("mood") or ""),
                "tags": tags,
                "duration_sec": float(meta.get("duration_sec") or 0.0),
            })
    else:
        for raw_it in meta_by_filename.values():
            fname = str(raw_it.get("filename") or "").strip()
            cat = str(raw_it.get("category") or _infer_bgm_category(fname)).strip()
            disp = str(raw_it.get("name") or _clean_bgm_display_name(fname)).strip()
            items.append({
                **raw_it,
                "filename": fname,
                "name": disp,
                "category": cat,
                "has_vocal": is_likely_vocal_track(fname, disp, raw_it),
                "local_rel_path": str(raw_it.get("local_rel_path") or fname),
                "drive_file_id": str(raw_it.get("drive_file_id") or "").strip(),
                "tags": [str(t).strip() for t in (raw_it.get("tags") or [cat]) if str(t).strip()],
            })

    payload = {
        "folder_id": fid,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "live_synced": live_synced,
        "count": len(items),
        "items": items,
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(".tmp.json")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(manifest_path)
    return payload


def load_bgm_manifest(
    auto_sync: bool = False,
    manifest_path: Optional[Path] = None,
) -> Dict[str, Any]:
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    if manifest_path.is_file():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                return data
        except Exception:
            pass
    if auto_sync and not os.environ.get("PYTEST_CURRENT_TEST"):
        try:
            return sync_bgm_manifest(manifest_path=manifest_path)
        except Exception:
            pass
    return {"folder_id": DEFAULT_BGM_DRIVE_FOLDER_ID, "updated_at": None, "count": 0, "items": []}


def _format_duration_mmss(sec: float) -> str:
    s = max(0, int(round(float(sec or 0.0))))
    if s <= 0:
        return ""
    return f"{s // 60}:{s % 60:02d}"


def _scan_local_bgm_entries(bgm_dir: Path) -> List[Dict[str, Any]]:
    """Scan local `assets/bgm/` (both root and category subfolders) for cached/built-in audio files."""
    if not bgm_dir.is_dir():
        return []
    entries: List[Dict[str, Any]] = []
    seen = set()
    for p in sorted(bgm_dir.rglob("*")):
        if not (p.is_file() and p.suffix.lower() in AUDIO_EXTS):
            continue
        rel = p.relative_to(bgm_dir).as_posix()
        key = rel.lower()
        if key in seen:
            continue
        seen.add(key)
        parts = p.relative_to(bgm_dir).parts
        sub_name = parts[0] if len(parts) >= 2 else ""
        folder_cat = _normalize_bgm_category_name(sub_name) if sub_name else ""
        cat = folder_cat or _infer_bgm_category(p.name)
        disp = _clean_bgm_display_name(p.name)
        entries.append({
            "filename": p.name,
            "name": disp,
            "category": cat,
            "subfolder": sub_name,
            "folder_category": folder_cat,
            "local_rel_path": rel,
            "has_vocal": is_likely_vocal_track(p.name, disp),
            "drive_file_id": "",
            "duration_sec": 0.0,
            "tags": [cat] if cat else [],
            "local_only": True,
        })
    return entries


def get_bgm_catalog(
    include_local_only: bool = True,
    manifest_path: Optional[Path] = None,
    bgm_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build UI catalog options with AI Concept mode, Random, Category tags & individual tracks."""
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    bgm_dir = bgm_dir or BGM_DIR
    manifest = load_bgm_manifest(auto_sync=True, manifest_path=manifest_path)
    raw_items = [dict(it) for it in (manifest.get("items") or []) if str(it.get("filename") or "").strip()]
    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    seen_files = set()

    for it in raw_items:
        fname = str(it.get("filename") or "").strip()
        seen_files.add(fname.lower())
        cat = str(it.get("category") or _infer_bgm_category(fname)).strip()
        it["category"] = cat
        if "has_vocal" not in it:
            it["has_vocal"] = is_likely_vocal_track(fname, str(it.get("name") or ""), it)
        by_cat.setdefault(cat, []).append(it)

    if include_local_only and (not manifest.get("live_synced") or not raw_items) and bgm_dir.is_dir():
        for entry in _scan_local_bgm_entries(bgm_dir):
            if entry["filename"].lower() not in seen_files:
                raw_items.append(entry)
                by_cat.setdefault(entry["category"], []).append(entry)
                seen_files.add(entry["filename"].lower())

    total_tracks = len(raw_items)
    options: List[Dict[str, Any]] = [
        {"id": "auto_ai", "name": "🤖 Tự động chọn nhạc theo kịch bản & Concept (AI)", "kind": "meta"},
        {"id": "random", "name": f"🎲 Ngẫu nhiên (Toàn bộ {total_tracks} bài nhạc Drive)", "kind": "meta"},
        {"id": "none", "name": "🔇 Tắt nhạc nền (Chỉ giọng đọc & SFX)", "kind": "meta"},
    ]

    categories_summary: List[Dict[str, Any]] = []
    # 1. Category Random tags first (only categories with >= 1 track)
    ordered_cats = list(BGM_CATEGORY_LABELS.keys()) + sorted(c for c in by_cat if c not in BGM_CATEGORY_LABELS)
    for cat in ordered_cats:
        cat_items = by_cat.get(cat) or []
        if not cat_items:
            continue
        lbl = BGM_CATEGORY_LABELS.get(cat, f"🎵 {cat}")
        categories_summary.append({"category": cat, "label": lbl, "count": len(cat_items)})
        options.append({
            "id": f"tag:{cat}",
            "name": f"🎲 Random {lbl} ({len(cat_items)} bài)",
            "kind": "tag",
            "category": cat,
            "count": len(cat_items),
        })

    # 2. Individual tracks grouped neatly
    for cat in ordered_cats:
        cat_items = by_cat.get(cat) or []
        if not cat_items:
            continue
        lbl = BGM_CATEGORY_LABELS.get(cat, cat)
        short_tag = lbl.split(" ", 1)[1].split("/")[0].strip() if " " in lbl else lbl
        for it in sorted(cat_items, key=lambda x: str(x.get("filename") or "")):
            fname = it["filename"]
            disp = str(it.get("name") or fname).strip()
            dur_str = _format_duration_mmss(it.get("duration_sec"))
            cached = _find_local_track_path(it, bgm_dir) is not None
            mark = "✓" if cached else "☁️"
            vocal_badge = "🎤 " if it.get("has_vocal") else ""
            dur_txt = f" ({dur_str})" if dur_str else ""
            options.append({
                "id": fname,
                "name": f"{mark} [{short_tag}] {vocal_badge}{disp}{dur_txt}",
                "kind": "track",
                "category": cat,
                "filename": fname,
                "cached": cached,
                "has_vocal": bool(it.get("has_vocal")),
                "mood": it.get("mood", ""),
            })

    return {
        "options": options,
        "categories": categories_summary,
        "items": raw_items,
        "total": total_tracks,
        "updated_at": manifest.get("updated_at"),
    }


def _match_item_category(it: Dict[str, Any], target_cat: str) -> bool:
    tk = str(target_cat or "").strip().lower()
    if not tk:
        return False
    accepted = CATEGORY_EQUIVALENTS.get(tk, [tk])
    cat = str(it.get("category") or "").strip().lower()
    if cat in accepted:
        return True
    tags = [str(t).strip().lower() for t in (it.get("tags") or [])]
    return any(a in tags or any(a in tg for tg in tags) for a in accepted)


def _materialize_track_item(
    picked: Dict[str, Any],
    oauth_token: str = "",
    bgm_dir: Optional[Path] = None,
) -> Optional[str]:
    bgm_dir = bgm_dir or BGM_DIR
    local_hit = _find_local_track_path(picked, bgm_dir)
    if local_hit is not None:
        return str(local_hit)
    fid = str(picked.get("drive_file_id") or "").strip()
    if not fid:
        return None
    dest = _dest_local_track_path(picked, bgm_dir)
    if _download_bgm_file(fid, dest, oauth_token=oauth_token):
        return str(dest)
    return None


def infer_bgm_mood_from_script(
    *,
    title: str = "",
    caption: str = "",
    segments: Optional[List[Dict[str, Any]]] = None,
    translation_mode: str = "genz_viet",
    script_bgm_mood: Optional[Any] = None,
    script_bgm_reason: str = "",
) -> Tuple[List[str], str]:
    """Derive prioritized BGM category tags + human reason from script text, Gemini hint, and tone."""
    seg_texts = [
        str(s.get("vi_text") or s.get("vi") or s.get("text") or "").strip()
        for s in (segments or [])[:25]
        if isinstance(s, dict)
    ]
    raw_blob = f"{title} {caption} {' '.join(seg_texts)}".strip()
    blob_ascii = _strip_accents(raw_blob).lower()

    ordered_moods: List[str] = []
    reasons: List[str] = []

    def _push(tag: str) -> None:
        t = _normalize_bgm_category_name(tag) or str(tag or "").strip().lower()
        if t and t not in ordered_moods:
            ordered_moods.append(t)

    def _has_kw(keywords: tuple[str, ...]) -> bool:
        for kw in keywords:
            k = kw.strip()
            if k and re.search(rf"(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])", blob_ascii):
                return True
        return False

    # 1. Strong content-concept rules from actual script keywords (override generic tone defaults)
    horror_kw = ("kinh di", "rung ron", "am anh", "ma mi", "con ma", "bong ma", "xac song", "zombie", "nghia dia", "ma quy", "con quy", "hu doa", "ma am")
    chase_kw = ("ca map", "ruot duoi", "duoi theo", "chay ban song", "sap sap", "thoat hiem", "dung tim", "nguy hiem", "qua bay", "boss", "quai vat", "giet")
    funny_kw = ("tau hai", "cuoi", "tu huy", "bop team", "vo tri", "ca khia", "con dung cai nit", "ao ma", "toang", "het cuu", "ngao")
    sad_kw = ("tram cam", "khoc", "toi nghiep", "bo roi", "co don", "roi nuoc mat", "xot xa", "nghen ngao")
    science_kw = ("vat ly", "nguyen ly", "thi nghiem", "co che", "ap suat", "tu truong", "dien tich", "tai sao", "vi sao")
    cooking_kw = ("nau an", "chien", "thit kho", "uop", "chao nong", "hao com", "mon ngon", "hap tom")
    cleaning_kw = ("don nha", "don bep", "sach bong", "bai rac", "bua bon", "cai tao", "lot xac")

    tone_key = str(translation_mode or "genz_viet").strip().lower()
    if _has_kw(horror_kw):
        _push("horror")
        _push("tension")
        reasons.append("Nội dung mang yếu tố kinh dị/ma")
    elif _has_kw(chase_kw):
        if tone_key in ("gaming_comedy", "funny", "pet_drama"):
            _push("funny")
            _push("tension")
            _push("upbeat")
            reasons.append("Tình huống rượt đuổi/gay cấn kết hợp tấu hài")
        else:
            _push("tension")
            _push("epic")
            reasons.append("Tình huống rượt đuổi/kịch tính")
    elif _has_kw(funny_kw):
        _push("funny")
        _push("upbeat")
        reasons.append("Tình huống hài hước/cà khịa")
    elif _has_kw(sad_kw):
        _push("gentle")
        _push("sad")
        reasons.append("Mạch chuyện cảm xúc/xót xa")
    elif _has_kw(science_kw):
        _push("curious")
        _push("lofi")
        _push("gentle")
        reasons.append("Giải thích nguyên lý/khoa học")
    elif _has_kw(cooking_kw):
        _push("lofi")
        _push("upbeat")
        _push("gentle")
        reasons.append("Ẩm thực/nấu ăn ấm áp")
    elif _has_kw(cleaning_kw):
        _push("upbeat")
        _push("lofi")
        _push("gentle")
        reasons.append("Dọn dẹp/cải tạo không gian")

    # 2. Gemini script-level mood tags (place right after hard horror override, or first if no keyword matched)
    raw_hints: List[str] = []
    if isinstance(script_bgm_mood, str):
        raw_hints = [x.strip() for x in re.split(r"[,;/|]+", script_bgm_mood) if x.strip()]
    elif isinstance(script_bgm_mood, (list, tuple)):
        raw_hints = [str(x).strip() for x in script_bgm_mood if str(x).strip()]
    if raw_hints:
        if "horror" not in ordered_moods:
            # Let Gemini's direct understanding of the full video lead unless horror override fired
            prior = list(ordered_moods)
            ordered_moods = []
            for h in raw_hints:
                _push(h)
            for p in prior:
                _push(p)
        else:
            for h in raw_hints:
                _push(h)
        if script_bgm_reason:
            reasons.insert(0, str(script_bgm_reason).strip())

    # 3. Tone defaults as safe fallback
    for dt in TONE_DEFAULT_BGM_MOODS.get(tone_key, ["upbeat", "lofi", "gentle"]):
        _push(dt)

    reason_text = "; ".join(dict.fromkeys(r for r in reasons if r)) or f"Phù hợp tone {tone_key}"
    return ordered_moods, reason_text


def select_bgm_for_script(
    bgm_choice: str = "auto_ai",
    *,
    title: str = "",
    caption: str = "",
    segments: Optional[List[Dict[str, Any]]] = None,
    translation_mode: str = "genz_viet",
    profile_slug: str = "",
    script_bgm_mood: Optional[Any] = None,
    script_bgm_reason: str = "",
    recent_filenames: Optional[List[str]] = None,
    oauth_token: str = "",
    manifest_path: Optional[Path] = None,
    bgm_dir: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    """Choose the best BGM file for a video AFTER script/TTS generation, excluding vocal songs in auto modes."""
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    bgm_dir = bgm_dir or BGM_DIR
    choice = str(bgm_choice or "auto_ai").strip()
    low = choice.lower()
    if low == "none":
        return None

    manifest = load_bgm_manifest(auto_sync=True, manifest_path=manifest_path)
    drive_items = [dict(it) for it in (manifest.get("items") or []) if str(it.get("filename") or "").strip()]
    for it in drive_items:
        it["category"] = str(it.get("category") or _infer_bgm_category(it["filename"])).strip()
        if "has_vocal" not in it:
            it["has_vocal"] = is_likely_vocal_track(it["filename"], str(it.get("name") or ""), it)
        it["_from_drive"] = True

    local_entries = _scan_local_bgm_entries(bgm_dir)
    for le in local_entries:
        le["_from_drive"] = False

    recent_set = {str(fn).strip().lower() for fn in (recent_filenames or []) if str(fn).strip()}

    def _pick_from_pool(pool: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not pool:
            return None
        fresh = [it for it in pool if str(it.get("filename") or "").lower() not in recent_set]
        cands = fresh or pool
        # Shuffle order slightly while preferring cached/Drive-present items cleanly
        random.shuffle(cands)
        for cand in cands:
            resolved = _materialize_track_item(cand, oauth_token=oauth_token, bgm_dir=bgm_dir)
            if resolved:
                return {
                    "path": resolved,
                    "filename": str(cand.get("filename") or os.path.basename(resolved)),
                    "display_name": str(cand.get("name") or _clean_bgm_display_name(resolved)),
                    "category": str(cand.get("category") or _infer_bgm_category(resolved)),
                }
        return None

    # 1. Explicit manual track
    if low not in ("auto_ai", "auto", "random") and not low.startswith("tag:"):
        for it in drive_items + local_entries:
            fn = str(it.get("filename") or "")
            rel = str(it.get("local_rel_path") or "")
            if fn.lower() == low or rel.lower() == low or str(it.get("id") or "").lower() == low:
                picked = _pick_from_pool([it])
                if picked:
                    picked["mood_tags"] = [picked["category"]]
                    picked["reason"] = "Chọn thủ công theo cấu hình"
                    return picked
        direct = bgm_dir / choice
        if direct.is_file() and direct.stat().st_size > 2048:
            cat = _infer_bgm_category(direct.name)
            return {
                "path": str(direct),
                "filename": direct.name,
                "display_name": _clean_bgm_display_name(direct.name),
                "category": cat,
                "mood_tags": [cat],
                "reason": "Chọn thủ công file cục bộ",
            }
        return None

    # 2. Explicit tag:<cat>
    if low.startswith("tag:"):
        tag_raw = low.split(":", 1)[1].strip()
        tag_key = _normalize_bgm_category_name(tag_raw) or tag_raw
        drive_clean = [it for it in drive_items if not it.get("has_vocal") and _match_item_category(it, tag_key)]
        local_clean = [it for it in local_entries if not it.get("has_vocal") and _match_item_category(it, tag_key)]
        picked = _pick_from_pool(drive_clean) or _pick_from_pool(local_clean)
        if picked:
            picked["mood_tags"] = [tag_key]
            picked["reason"] = f"Theo tag cố định `{tag_key}`"
            return picked

    # 3. AI Concept / Smart Auto selection
    moods, reason_text = infer_bgm_mood_from_script(
        title=title,
        caption=caption,
        segments=segments,
        translation_mode=translation_mode,
        script_bgm_mood=script_bgm_mood,
        script_bgm_reason=script_bgm_reason,
    )
    drive_inst = [it for it in drive_items if not it.get("has_vocal")]
    local_inst = [it for it in local_entries if not it.get("has_vocal")]

    for mood in moods:
        d_cands = [it for it in drive_inst if _match_item_category(it, mood)]
        picked = _pick_from_pool(d_cands)
        if picked:
            picked["mood_tags"] = moods
            picked["reason"] = reason_text
            return picked
        l_cands = [it for it in local_inst if _match_item_category(it, mood)]
        picked = _pick_from_pool(l_cands)
        if picked:
            picked["mood_tags"] = moods
            picked["reason"] = f"{reason_text} (dùng kho instrumental dự phòng theo đúng tag `{mood}`)"
            return picked

    # Last clean fallback: avoid horror/vocal tracks when concept wasn't horror
    safe_drive = [it for it in drive_inst if not _match_item_category(it, "horror")]
    safe_local = [it for it in local_inst if not _match_item_category(it, "horror")]
    picked = _pick_from_pool(safe_drive) or _pick_from_pool(safe_local) or _pick_from_pool(drive_items) or _pick_from_pool(local_entries)
    if picked:
        picked["mood_tags"] = moods
        picked["reason"] = reason_text
        return picked
    return None


def resolve_bgm_file(
    bgm_choice: str = "random",
    mood_hint: str = "",
    oauth_token: str = "",
    manifest_path: Optional[Path] = None,
    bgm_dir: Optional[Path] = None,
) -> Optional[str]:
    """Resolve `bgm_choice` ('none' | 'auto_ai' | 'random' | 'auto' | 'tag:<cat>' | '<filename>') to a local path."""
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    bgm_dir = bgm_dir or BGM_DIR
    choice = str(bgm_choice or "random").strip()
    low = choice.lower()
    if low == "none":
        return None

    if low == "auto_ai":
        sel = select_bgm_for_script(
            "auto_ai",
            script_bgm_mood=[mood_hint] if mood_hint else None,
            oauth_token=oauth_token,
            manifest_path=manifest_path,
            bgm_dir=bgm_dir,
        )
        return sel["path"] if sel else None

    if low not in ("random", "auto") and not low.startswith("tag:"):
        for cand in bgm_dir.rglob("*") if bgm_dir.is_dir() else []:
            if cand.is_file() and cand.name.lower() == choice.lower() and cand.stat().st_size > 2048:
                return str(cand)

    manifest = load_bgm_manifest(auto_sync=True, manifest_path=manifest_path)
    items = list(manifest.get("items") or [])
    picked: Optional[Dict[str, Any]] = None

    if low.startswith("tag:"):
        tag_key = low.split(":", 1)[1].strip()
        cands = [
            it for it in items
            if _match_item_category(it, tag_key)
        ]
        if cands:
            picked = random.choice(cands)
        else:
            local_entries = _scan_local_bgm_entries(bgm_dir)
            loc_cands = [it for it in local_entries if _match_item_category(it, tag_key)]
            if loc_cands:
                return str(_find_local_track_path(random.choice(loc_cands), bgm_dir))
    elif low not in ("random", "auto"):
        for it in items:
            if str(it.get("filename") or "").lower() == low:
                picked = it
                break
    else:
        cands = [it for it in items if not is_likely_vocal_track(str(it.get("filename") or ""), str(it.get("name") or ""), it)] or items
        if mood_hint and cands:
            mh = mood_hint.lower()
            mood_cands = [it for it in cands if _match_item_category(it, mh) or mh in str(it.get("mood") or "").lower()]
            if mood_cands:
                cands = mood_cands
        if cands:
            picked = random.choice(cands)

    if picked:
        mat = _materialize_track_item(picked, oauth_token=oauth_token, bgm_dir=bgm_dir)
        if mat:
            return mat

    local_entries = _scan_local_bgm_entries(bgm_dir)
    if low.startswith("tag:"):
        tag_key = low.split(":", 1)[1].strip()
        tag_locals = [it for it in local_entries if _match_item_category(it, tag_key)]
        if tag_locals:
            p = _find_local_track_path(random.choice(tag_locals), bgm_dir)
            if p:
                return str(p)
    non_vocal = [it for it in local_entries if not it.get("has_vocal")]
    pool = non_vocal or local_entries
    if pool:
        p = _find_local_track_path(random.choice(pool), bgm_dir)
        if p:
            return str(p)
    return None


def download_all_bgm_files(
    oauth_token: str = "",
    manifest_path: Optional[Path] = None,
    bgm_dir: Optional[Path] = None,
    *,
    prune_stale: bool = False,
) -> Dict[str, Any]:
    """Download all Drive manifest tracks locally into `assets/bgm/` (organizing subfolders cleanly)."""
    manifest_path = manifest_path or BGM_MANIFEST_PATH
    bgm_dir = bgm_dir or BGM_DIR
    manifest = load_bgm_manifest(auto_sync=True, manifest_path=manifest_path)
    items = list(manifest.get("items") or [])
    bgm_dir.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    skipped = 0
    failed = 0
    keep_paths = set()
    for it in items:
        fname = str(it.get("filename") or "").strip()
        fid = str(it.get("drive_file_id") or "").strip()
        if not fname:
            continue
        existing = _find_local_track_path(it, bgm_dir)
        dest = _dest_local_track_path(it, bgm_dir)
        if existing is not None:
            keep_paths.add(str(existing.resolve()))
            skipped += 1
            continue
        if fid and _download_bgm_file(fid, dest, oauth_token=oauth_token):
            keep_paths.add(str(dest.resolve()))
            downloaded += 1
        else:
            failed += 1

    pruned = 0
    if prune_stale and manifest.get("live_synced"):
        live_names = {str(it.get("filename") or "").strip().lower() for it in items if str(it.get("filename") or "").strip()}
        for p in list(bgm_dir.rglob("*")):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTS:
                # Keep built-in tagged starter tracks unless specifically not in drive and explicitly replaced
                if str(p.resolve()) not in keep_paths and p.name.lower() not in live_names and p.name.startswith("YTSave.to_"):
                    try:
                        p.unlink()
                        pruned += 1
                    except OSError:
                        pass

    return {
        "total": len(items),
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
        "pruned": pruned,
    }
