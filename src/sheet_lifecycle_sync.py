"""Google Sheet (`Lịch đăng`) ↔ Google Drive ↔ Local Vault lifecycle sync & cleanup planner.

Reads the `Lịch đăng` tab from the affiliate Google Sheet via Drive API `.xlsx` export
(stdlib `zipfile` + `xml.etree.ElementTree`, no openpyxl needed), cross-references Drive
bundles under `06_Approved/Reup/*` & `07_Published/Reup/*` with local `output/final/` and
`output/reup_work/`, persists dedup tombstones FIRST, then safely trashes published /
expired-pending (15d) / missing-key Drive folders and cleans local artifacts.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import requests

DEFAULT_LIFECYCLE_SHEET_ID = "1daQT5LFOy4XCo1qEIDDXvtUZxUAqH7o6tbHCyY1YCkA"
DEFAULT_SHEET_TAB_NAME = "Lịch đăng"
DEFAULT_DRIVE_RETENTION_DAYS = 15

_XLSX_NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XLSX_NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_XLSX_NS_PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_iso_ts(val: str) -> Optional[float]:
    raw = str(val or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _col_letters(cell_ref: str) -> str:
    m = re.match(r"([A-Z]+)", str(cell_ref or "").upper())
    return m.group(1) if m else ""


def extract_drive_id_from_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    for pat in (
        r"drive\.google\.com/drive/(?:u/\d+/)?folders/([A-Za-z0-9_-]{15,})",
        r"drive\.google\.com/file/d/([A-Za-z0-9_-]{15,})",
        r"[?&]id=([A-Za-z0-9_-]{15,})",
    ):
        m = re.search(pat, text)
        if m:
            return m.group(1)
    return ""


def _extract_source_ref(raw_val: object, *, platform_hint: str = "") -> Tuple[str, str]:
    try:
        from creator_reup.rendered_index import extract_source_ref
        return extract_source_ref(raw_val, platform_hint=platform_hint)
    except Exception:
        text = str(raw_val or "").strip()
        low = text.lower()
        if low.startswith(("douyin:", "bilibili:")):
            plat, _, sid = text.partition(":")
            return plat.strip().lower(), sid.strip()
        m = re.search(r"/(?:video|note)/(\d{8,})", text)
        if m and ("douyin" in low or platform_hint == "douyin"):
            return "douyin", m.group(1)
        m2 = re.search(r"/(?:video)/(BV[0-9A-Za-z]+)", text, re.IGNORECASE)
        if m2:
            return "bilibili", m2.group(1)
        return "", ""


def extract_video_identity_from_meta(meta: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """Extract normalized `(video_key, canonical_url, source_video_id, platform)` from a meta.json dict."""
    if not isinstance(meta, dict):
        return {"video_key": "", "canonical_url": "", "source_video_id": "", "platform": ""}
    plat_hint = str(meta.get("platform") or meta.get("source_platform") or "").strip().lower()
    for field in ("creator_video_key", "source_video_id", "source_post_id", "source_url", "post_url"):
        raw = str(meta.get(field) or "").strip()
        if not raw:
            continue
        plat, sid = _extract_source_ref(raw, platform_hint=plat_hint)
        if plat and sid:
            canon = (
                f"https://www.douyin.com/video/{sid}"
                if plat == "douyin"
                else f"https://www.bilibili.com/video/{sid}"
            )
            return {"video_key": f"{plat}:{sid}", "canonical_url": canon, "source_video_id": sid, "platform": plat}
    return {"video_key": "", "canonical_url": "", "source_video_id": "", "platform": plat_hint}


def _extract_shared_strings(zf: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    out: List[str] = []
    for si in root.findall(f"{{{_XLSX_NS_MAIN}}}si"):
        texts = [t.text or "" for t in si.iter(f"{{{_XLSX_NS_MAIN}}}t")]
        out.append("".join(texts))
    return out


def _resolve_sheet_xml_path(zf: zipfile.ZipFile, tab_name: str = DEFAULT_SHEET_TAB_NAME) -> str:
    names = set(zf.namelist())
    if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
        wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
        rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rid_to_target: Dict[str, str] = {}
        for rel in rels_root.findall(f"{{{_XLSX_NS_PKG_REL}}}Relationship"):
            rid = rel.attrib.get("Id") or ""
            tgt = (rel.attrib.get("Target") or "").lstrip("/")
            if tgt and not tgt.startswith("xl/"):
                tgt = f"xl/{tgt}"
            if rid and tgt:
                rid_to_target[rid] = tgt
        sheets_el = wb_root.find(f"{{{_XLSX_NS_MAIN}}}sheets")
        if sheets_el is not None:
            want = str(tab_name or "").strip().lower()
            fallback = ""
            for sh in sheets_el.findall(f"{{{_XLSX_NS_MAIN}}}sheet"):
                nm = str(sh.attrib.get("name") or "").strip()
                rid = sh.attrib.get(f"{{{_XLSX_NS_REL}}}id") or ""
                target = rid_to_target.get(rid, "")
                if target in names:
                    if not fallback:
                        fallback = target
                    if want and nm.lower() == want:
                        return target
                    if want and want in nm.lower():
                        return target
            if "xl/worksheets/sheet7.xml" in names:
                return "xl/worksheets/sheet7.xml"
            if fallback:
                return fallback
    if "xl/worksheets/sheet7.xml" in names:
        return "xl/worksheets/sheet7.xml"
    for nm in sorted(names):
        if nm.startswith("xl/worksheets/sheet") and nm.endswith(".xml"):
            return nm
    raise RuntimeError("Không tìm thấy worksheet nào trong file .xlsx của Sheet.")


def _extract_cell_hyperlinks(zf: zipfile.ZipFile, sheet_xml_path: str) -> Dict[str, str]:
    links: Dict[str, str] = {}
    names = set(zf.namelist())
    sheet_name = sheet_xml_path.rsplit("/", 1)[-1]
    rels_path = f"xl/worksheets/_rels/{sheet_name}.rels"
    rid_to_url: Dict[str, str] = {}
    if rels_path in names:
        try:
            rroot = ET.fromstring(zf.read(rels_path))
            for rel in rroot.findall(f"{{{_XLSX_NS_PKG_REL}}}Relationship"):
                rid = rel.attrib.get("Id") or ""
                tgt = rel.attrib.get("Target") or ""
                if rid and tgt:
                    rid_to_url[rid] = tgt
        except Exception:
            pass
    try:
        sroot = ET.fromstring(zf.read(sheet_xml_path))
        hl_parent = sroot.find(f"{{{_XLSX_NS_MAIN}}}hyperlinks")
        if hl_parent is not None:
            for hl in hl_parent.findall(f"{{{_XLSX_NS_MAIN}}}hyperlink"):
                ref = hl.attrib.get("ref") or ""
                rid = hl.attrib.get(f"{{{_XLSX_NS_REL}}}id") or ""
                loc = hl.attrib.get("location") or ""
                url = rid_to_url.get(rid) or loc
                if ref and url:
                    links[ref] = url
    except Exception:
        pass
    return links


def parse_lich_dang_xlsx_bytes(
    xlsx_bytes: bytes,
    *,
    tab_name: str = DEFAULT_SHEET_TAB_NAME,
) -> List[Dict[str, Any]]:
    """Parse rows of the `Lịch đăng` Google Sheet exported as `.xlsx` bytes."""
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        shared = _extract_shared_strings(zf)
        sheet_xml_path = _resolve_sheet_xml_path(zf, tab_name=tab_name)
        hyperlinks = _extract_cell_hyperlinks(zf, sheet_xml_path)
        root = ET.fromstring(zf.read(sheet_xml_path))
        sheet_data = root.find(f"{{{_XLSX_NS_MAIN}}}sheetData")
        if sheet_data is None:
            return []

        raw_rows: List[Tuple[int, Dict[str, str], Dict[str, str]]] = []
        for row_el in sheet_data.findall(f"{{{_XLSX_NS_MAIN}}}row"):
            rnum = int(row_el.attrib.get("r") or 0)
            vals: Dict[str, str] = {}
            hvals: Dict[str, str] = {}
            for c_el in row_el.findall(f"{{{_XLSX_NS_MAIN}}}c"):
                cref = c_el.attrib.get("r") or ""
                col = _col_letters(cref)
                if not col:
                    continue
                ctype = c_el.attrib.get("t") or ""
                v_el = c_el.find(f"{{{_XLSX_NS_MAIN}}}v")
                val = ""
                if ctype == "s" and v_el is not None and v_el.text is not None:
                    idx = int(v_el.text)
                    val = shared[idx] if 0 <= idx < len(shared) else ""
                elif ctype == "inlineStr":
                    is_el = c_el.find(f"{{{_XLSX_NS_MAIN}}}is")
                    if is_el is not None:
                        val = "".join(t.text or "" for t in is_el.iter(f"{{{_XLSX_NS_MAIN}}}t"))
                elif ctype == "str" and v_el is not None:
                    val = v_el.text or ""
                elif v_el is not None and v_el.text is not None:
                    val = v_el.text
                if val:
                    vals[col] = str(val).strip()
                if cref in hyperlinks:
                    hvals[col] = hyperlinks[cref]
            if vals:
                raw_rows.append((rnum, vals, hvals))

    if not raw_rows:
        return []

    # Locate header row (first row containing "Trạng thái" or "Page")
    header_idx = 0
    header_map: Dict[str, str] = {}
    for idx, (_rnum, vals, _hvals) in enumerate(raw_rows[:10]):
        joined = " | ".join(vals.values()).lower()
        if "trạng thái" in joined or ("page" in joined and "video" in joined):
            header_idx = idx
            header_map = {col: v.lower() for col, v in vals.items()}
            break

    def _find_col(keywords: Iterable[str], fallback: str) -> str:
        for kw in keywords:
            for col, htxt in header_map.items():
                if kw in htxt:
                    return col
        return fallback

    col_stt = _find_col(("stt",), "A")
    col_page = _find_col(("page",), "B")
    col_video = _find_col(("video", "drive"), "C")
    col_caption = _find_col(("caption",), "D")
    col_sched = _find_col(("hẹn đăng", "scheduled"), "E")
    col_status = _find_col(("trạng thái", "status"), "F")
    col_link = _find_col(("link bài", "đã đăng"), "G")
    col_pub_at = _find_col(("giờ đã đăng", "published"), "H")
    col_note = _find_col(("ghi chú", "note"), "I")

    parsed: List[Dict[str, Any]] = []
    for rnum, vals, hvals in raw_rows[header_idx + 1 :]:
        status = vals.get(col_status, "").strip()
        video_raw = vals.get(col_video, "").strip()
        video_url = hvals.get(col_video, "").strip()
        link_raw = vals.get(col_link, "").strip()
        link_url = hvals.get(col_link, "").strip() or (link_raw if link_raw.startswith("http") else "")
        note = vals.get(col_note, "").strip()
        page_name = vals.get(col_page, "").strip()
        if not any((status, video_raw, video_url, page_name, link_url)):
            continue
        drive_id = (
            extract_drive_id_from_url(video_url)
            or extract_drive_id_from_url(video_raw)
            or extract_drive_id_from_url(note)
        )
        parsed.append({
            "row_number": rnum,
            "sheet_row_stt": vals.get(col_stt, "").strip(),
            "page_name": page_name,
            "video_cell": video_raw,
            "video_url": video_url,
            "drive_folder_id": drive_id,
            "caption": vals.get(col_caption, "").strip(),
            "scheduled_at": vals.get(col_sched, "").strip(),
            "sheet_status": status,
            "reel_url": link_url,
            "published_at": vals.get(col_pub_at, "").strip(),
            "note": note,
        })
    return parsed


def fetch_lich_dang_rows(
    *,
    access_token: str,
    sheet_id: str = DEFAULT_LIFECYCLE_SHEET_ID,
    tab_name: str = DEFAULT_SHEET_TAB_NAME,
    session: Optional[requests.Session] = None,
) -> List[Dict[str, Any]]:
    """Export Google Sheet as `.xlsx` via Drive API and parse the `Lịch đăng` tab."""
    http = session or requests.Session()
    resp = http.get(
        f"https://www.googleapis.com/drive/v3/files/{sheet_id}/export",
        params={
            "mimeType": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "supportsAllDrives": "true",
        },
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=60,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Export Google Sheet failed ({resp.status_code}): {resp.text[:240]}")
    return parse_lich_dang_xlsx_bytes(resp.content, tab_name=tab_name)


def _drive_list_all(
    http: Any,
    access_token: str,
    query: str,
    fields: str = "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,parents,trashed)",
) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        params: Dict[str, Any] = {
            "q": query,
            "fields": fields,
            "pageSize": 200,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        resp = http.get(
            "https://www.googleapis.com/drive/v3/files",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"Drive list failed ({resp.status_code}): {resp.text[:240]}")
        data = resp.json() or {}
        out.extend([f for f in (data.get("files") or []) if isinstance(f, dict)])
        page_token = str(data.get("nextPageToken") or "").strip()
        if not page_token:
            break
    return out


def fetch_drive_json_file(
    file_id: str,
    access_token: str,
    *,
    session: Optional[requests.Session] = None,
) -> Optional[Dict[str, Any]]:
    if not file_id:
        return None
    http = session or requests.Session()
    resp = http.get(
        f"https://www.googleapis.com/drive/v3/files/{file_id}",
        params={"alt": "media", "supportsAllDrives": "true"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=25,
    )
    if resp.status_code in (401, 403):
        raise RuntimeError(f"Drive read JSON failed ({resp.status_code}): {resp.text[:240]}")
    if resp.status_code != 200:
        return None
    try:
        parsed = resp.json()
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def list_drive_reup_bundles(
    *,
    access_token: str,
    root_folder_id: str,
    session: Optional[requests.Session] = None,
) -> List[Dict[str, Any]]:
    """List all Reup video bundle folders under `06_Approved/Reup/*` and `07_Published/Reup/*`."""
    http = session or requests.Session()
    stage_map = (("06_Approved", "approved"), ("07_Published", "published"))
    bundles: List[Dict[str, Any]] = []
    for stage_name, stage_key in stage_map:
        stage_hits = _drive_list_all(
            http,
            access_token,
            f"name = '{stage_name}' and '{root_folder_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
        )
        if not stage_hits:
            continue
        stage_fid = stage_hits[0]["id"]
        reup_hits = _drive_list_all(
            http,
            access_token,
            f"name = 'Reup' and '{stage_fid}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
        )
        if not reup_hits:
            continue
        reup_fid = reup_hits[0]["id"]
        page_folders = _drive_list_all(
            http,
            access_token,
            f"'{reup_fid}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
        )
        for pf in page_folders:
            pf_id = pf["id"]
            pf_name = str(pf.get("name") or "")
            vid_folders = _drive_list_all(
                http,
                access_token,
                f"'{pf_id}' in parents and mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            )
            for vf in vid_folders:
                vf_id = vf["id"]
                files = _drive_list_all(
                    http,
                    access_token,
                    f"'{vf_id}' in parents and trashed = false",
                )
                file_names = {str(x.get("name") or "").lower(): x for x in files}
                meta_f = file_names.get("meta.json")
                cap_f = file_names.get("caption.txt")
                thumb_f = file_names.get("thumbnail.jpg") or file_names.get("thumbnail.png")
                mp4_f = next((x for x in files if str(x.get("name") or "").lower().endswith(".mp4")), None)
                bundles.append({
                    "stage": stage_key,
                    "stage_folder": stage_name,
                    "page_folder_name": pf_name,
                    "page_folder_id": pf_id,
                    "folder_id": vf_id,
                    "folder_name": str(vf.get("name") or ""),
                    "created_time": str(vf.get("createdTime") or ""),
                    "modified_time": str(vf.get("modifiedTime") or ""),
                    "files": files,
                    "has_mp4": mp4_f is not None,
                    "has_meta": meta_f is not None,
                    "has_caption": cap_f is not None,
                    "has_thumbnail": thumb_f is not None,
                    "mp4_file_id": str((mp4_f or {}).get("id") or ""),
                    "meta_file_id": str((meta_f or {}).get("id") or ""),
                    "caption_file_id": str((cap_f or {}).get("id") or ""),
                    "thumbnail_file_id": str((thumb_f or {}).get("id") or ""),
                })
    return bundles


def _scan_local_final_bundles(final_dir: Path) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Return `(reup_bundles, threads_untouched)` under `output/final/`."""
    reup_out: List[Dict[str, Any]] = []
    threads_out: List[Dict[str, Any]] = []
    if not final_dir.is_dir():
        return reup_out, threads_out

    final_resolved = final_dir.resolve()
    reup_root = final_resolved / "reup"
    threads_root = final_resolved / "threads"

    if reup_root.is_dir():
        for prof_dir in sorted(p for p in reup_root.iterdir() if p.is_dir()):
            for item_dir in sorted(p for p in prof_dir.iterdir() if p.is_dir()):
                mp4s = sorted(item_dir.glob("*.mp4"))
                meta_p = item_dir / "meta.json"
                dmeta_p = item_dir / "drive_meta.json"
                cap_p = item_dir / "caption.txt"
                thumb_p = item_dir / "thumbnail.jpg"
                meta: Dict[str, Any] = {}
                dmeta: Dict[str, Any] = {}
                if meta_p.is_file():
                    try:
                        raw = json.loads(meta_p.read_text(encoding="utf-8"))
                        if isinstance(raw, dict):
                            meta = raw
                    except Exception:
                        pass
                if dmeta_p.is_file():
                    try:
                        raw = json.loads(dmeta_p.read_text(encoding="utf-8"))
                        if isinstance(raw, dict):
                            dmeta = raw
                    except Exception:
                        pass
                ident = extract_video_identity_from_meta(meta)
                size_bytes = sum(f.stat().st_size for f in item_dir.rglob("*") if f.is_file())
                mtime = max((f.stat().st_mtime for f in item_dir.rglob("*") if f.is_file()), default=item_dir.stat().st_mtime)
                rel_dir = item_dir.relative_to(final_resolved).as_posix()
                rel_mp4 = mp4s[0].relative_to(final_resolved).as_posix() if mp4s else ""
                reup_out.append({
                    "dir_path": str(item_dir),
                    "rel_dir": rel_dir,
                    "folder_name": item_dir.name,
                    "profile_slug": prof_dir.name,
                    "mp4_path": str(mp4s[0]) if mp4s else "",
                    "rel_mp4": rel_mp4,
                    "has_mp4": bool(mp4s),
                    "has_meta": meta_p.is_file(),
                    "has_drive_meta": bool(str(dmeta.get("driveFileId") or "").strip()),
                    "has_caption": cap_p.is_file(),
                    "has_thumbnail": thumb_p.is_file(),
                    "drive_file_id": str(dmeta.get("driveFileId") or "").strip(),
                    "drive_video_folder_id": str(dmeta.get("driveVideoFolderId") or "").strip(),
                    "drive_url": str(dmeta.get("driveUrl") or "").strip(),
                    "drive_stage": str(dmeta.get("driveStage") or "").strip(),
                    "meta": meta,
                    "drive_meta": dmeta,
                    "video_key": ident["video_key"],
                    "canonical_url": ident["canonical_url"],
                    "source_video_id": ident["source_video_id"],
                    "platform": ident["platform"],
                    "title": str(meta.get("title") or item_dir.name),
                    "size_bytes": size_bytes,
                    "mtime": mtime,
                })

    if threads_root.is_dir():
        for f in sorted(threads_root.rglob("meta.json")):
            parent = f.parent
            sz = sum(x.stat().st_size for x in parent.rglob("*") if x.is_file())
            threads_out.append({
                "dir_path": str(parent),
                "rel_dir": parent.relative_to(final_resolved).as_posix(),
                "folder_name": parent.name,
                "size_mb": round(sz / (1024 * 1024), 2),
            })

    return reup_out, threads_out


def build_lifecycle_cleanup_plan(
    *,
    final_dir: Path,
    reup_work_dir: Optional[Path] = None,
    sheet_rows: Optional[List[Dict[str, Any]]] = None,
    drive_bundles: Optional[List[Dict[str, Any]]] = None,
    drive_retention_days: int = DEFAULT_DRIVE_RETENTION_DAYS,
    drive_retention_scope: str = "pending_only",
    now_ts: Optional[float] = None,
    drive_meta_fetcher: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Cross-reference Sheet `Lịch đăng`, Drive bundles, local vault, and `reup_work` into an explicit cleanup plan."""
    eff_now = float(now_ts if now_ts is not None else time.time())
    retention_days = max(1, int(drive_retention_days or DEFAULT_DRIVE_RETENTION_DAYS))
    cutoff_ts = eff_now - retention_days * 86400.0
    scope = str(drive_retention_scope or "pending_only").strip().lower()

    s_rows = list(sheet_rows or [])
    d_bundles = list(drive_bundles or [])
    local_reup, threads_untouched = _scan_local_final_bundles(final_dir)

    # Index Sheet rows by drive_folder_id and by video_cell normalized
    sheet_by_fid: Dict[str, Dict[str, Any]] = {}
    sheet_by_name: Dict[str, Dict[str, Any]] = {}
    for row in s_rows:
        fid = str(row.get("drive_folder_id") or "").strip()
        if fid:
            sheet_by_fid[fid] = row
        vc = str(row.get("video_cell") or "").strip().lower()
        if vc:
            sheet_by_name[vc] = row

    # Index local bundles by drive_video_folder_id and folder_name
    local_by_vfid: Dict[str, Dict[str, Any]] = {}
    local_by_fname: Dict[str, List[Dict[str, Any]]] = {}
    for lb in local_reup:
        vfid = lb["drive_video_folder_id"]
        if vfid:
            local_by_vfid[vfid] = lb
        local_by_fname.setdefault(lb["folder_name"].lower(), []).append(lb)

    # Build Drive classification + tombstones
    tombstones_map: Dict[str, Dict[str, Any]] = {}

    def _add_tombstone(rec: Dict[str, Any]) -> None:
        key = (
            rec.get("source_post_id")
            or rec.get("drive_video_folder_id")
            or rec.get("file_name")
            or rec.get("reel_url")
            or rec.get("title")
        )
        if not key:
            return
        k = str(key).strip()
        prev = tombstones_map.get(k) or {}
        merged = dict(prev)
        for fk, fv in rec.items():
            if fv not in (None, ""):
                merged[fk] = fv
        tombstones_map[k] = merged

    trash_published: List[Dict[str, Any]] = []
    trash_sheet_deleted: List[Dict[str, Any]] = []
    trash_expired_pending_15d: List[Dict[str, Any]] = []
    trash_unrecoverable_missing_key: List[Dict[str, Any]] = []
    repair_and_keep: List[Dict[str, Any]] = []
    keep_pending: List[Dict[str, Any]] = []

    published_vkeys: Set[str] = set()
    published_vfids: Set[str] = set()
    sheet_deleted_vkeys: Set[str] = set()
    sheet_deleted_vfids: Set[str] = set()
    active_pending_vkeys: Set[str] = set()
    drive_vfids_with_key: Dict[str, str] = {}

    # First ensure every Sheet row that is Đã đăng / Đã xóa gets a tombstone entry right away
    for row in s_rows:
        st = str(row.get("sheet_status") or "").strip()
        fid = str(row.get("drive_folder_id") or "").strip()
        if st not in ("Đã đăng", "Đã xóa"):
            continue
        matched_local = local_by_vfid.get(fid) if fid else None
        if not matched_local and row.get("video_cell"):
            cands = local_by_fname.get(str(row["video_cell"]).strip().lower()) or []
            matched_local = cands[0] if cands else None
        if st == "Đã đăng":
            if fid:
                published_vfids.add(fid)
            if matched_local and matched_local.get("video_key"):
                published_vkeys.add(matched_local["video_key"])
        elif st == "Đã xóa":
            if fid:
                sheet_deleted_vfids.add(fid)
            if matched_local and matched_local.get("video_key"):
                sheet_deleted_vkeys.add(matched_local["video_key"])
        _add_tombstone({
            "source_post_id": (matched_local or {}).get("video_key") or "",
            "post_url": (matched_local or {}).get("canonical_url") or "",
            "file_name": (matched_local or {}).get("rel_mp4") or (matched_local or {}).get("rel_dir") or "",
            "drive_file_id": (matched_local or {}).get("drive_file_id") or "",
            "drive_video_folder_id": fid,
            "sheet_status": st,
            "sheet_row_stt": str(row.get("sheet_row_stt") or ""),
            "reel_url": str(row.get("reel_url") or ""),
            "status": "published" if st == "Đã đăng" else "archived",
            "title": (matched_local or {}).get("title") or str(row.get("video_cell") or ""),
            "video_type": "reup_douyin",
        })

    for b in d_bundles:
        vfid = b["folder_id"]
        sh_row = sheet_by_fid.get(vfid) or sheet_by_name.get(b["folder_name"].lower())
        sh_status = str((sh_row or {}).get("sheet_status") or "").strip()
        matched_local = local_by_vfid.get(vfid)
        if not matched_local:
            cands = local_by_fname.get(b["folder_name"].lower()) or []
            matched_local = cands[0] if cands else None

        vkey = (matched_local or {}).get("video_key") or ""
        canon = (matched_local or {}).get("canonical_url") or ""
        d_meta: Optional[Dict[str, Any]] = None
        if not vkey and b.get("meta_file_id") and drive_meta_fetcher is not None:
            try:
                d_meta = drive_meta_fetcher(b["meta_file_id"])
            except Exception:
                d_meta = None
            ident = extract_video_identity_from_meta(d_meta)
            vkey = ident["video_key"]
            canon = ident["canonical_url"]

        if vkey:
            drive_vfids_with_key[vfid] = vkey

        entry = {
            **b,
            "video_key": vkey,
            "canonical_url": canon,
            "sheet_status": sh_status,
            "sheet_row_stt": str((sh_row or {}).get("sheet_row_stt") or ""),
            "reel_url": str((sh_row or {}).get("reel_url") or ""),
            "local_dir": (matched_local or {}).get("dir_path") or "",
            "local_rel_dir": (matched_local or {}).get("rel_dir") or "",
        }

        if sh_status == "Đã đăng" or b["stage"] == "published":
            published_vfids.add(vfid)
            if vkey:
                published_vkeys.add(vkey)
            _add_tombstone({
                "source_post_id": vkey,
                "post_url": canon,
                "file_name": (matched_local or {}).get("rel_mp4") or "",
                "drive_file_id": b.get("mp4_file_id") or "",
                "drive_video_folder_id": vfid,
                "sheet_status": sh_status or "Đã đăng",
                "sheet_row_stt": entry["sheet_row_stt"],
                "reel_url": entry["reel_url"],
                "status": "published",
                "title": (matched_local or {}).get("title") or (d_meta or {}).get("title") or b["folder_name"],
                "video_type": "reup_douyin",
            })
            trash_published.append(entry)
            continue

        if sh_status == "Đã xóa":
            sheet_deleted_vfids.add(vfid)
            if vkey:
                sheet_deleted_vkeys.add(vkey)
            _add_tombstone({
                "source_post_id": vkey,
                "post_url": canon,
                "file_name": (matched_local or {}).get("rel_mp4") or "",
                "drive_file_id": b.get("mp4_file_id") or "",
                "drive_video_folder_id": vfid,
                "sheet_status": "Đã xóa",
                "sheet_row_stt": entry["sheet_row_stt"],
                "status": "archived",
                "title": (matched_local or {}).get("title") or (d_meta or {}).get("title") or b["folder_name"],
                "video_type": "reup_douyin",
            })
            trash_sheet_deleted.append(entry)
            continue

        # Pending (`Chờ đăng` or not yet listed on Sheet inside `06_Approved`)
        created_ts = _parse_iso_ts(b.get("created_time") or b.get("modified_time") or "")
        is_expired = created_ts is not None and created_ts < cutoff_ts
        missing_sidecars = not (b["has_meta"] and b["has_caption"] and b["has_thumbnail"])
        can_repair = bool(
            missing_sidecars
            and matched_local
            and matched_local.get("video_key")
            and matched_local.get("has_meta")
        )

        is_very_fresh = created_ts is not None and (eff_now - created_ts) < 3600.0
        if not vkey and not can_repair:
            if not is_very_fresh:
                trash_unrecoverable_missing_key.append({**entry, "reason": "missing_video_key"})
            else:
                keep_pending.append({**entry, "reason": "fresh_upload_grace"})
            continue

        if scope in ("pending_only", "all") and is_expired:
            _add_tombstone({
                "source_post_id": vkey,
                "post_url": canon,
                "file_name": (matched_local or {}).get("rel_mp4") or "",
                "drive_file_id": b.get("mp4_file_id") or "",
                "drive_video_folder_id": vfid,
                "sheet_status": sh_status or "Chờ đăng",
                "sheet_row_stt": entry["sheet_row_stt"],
                "status": "archived",
                "title": (matched_local or {}).get("title") or (d_meta or {}).get("title") or b["folder_name"],
                "video_type": "reup_douyin",
            })
            trash_expired_pending_15d.append({**entry, "reason": f"expired_{retention_days}d"})
            continue

        if vkey:
            active_pending_vkeys.add(vkey)
        if can_repair:
            repair_and_keep.append(entry)
        else:
            keep_pending.append(entry)

    # Classify local Reup bundles
    local_purge_published: List[Dict[str, Any]] = []
    local_purge_unrecoverable: List[Dict[str, Any]] = []
    local_purge_duplicates: List[Dict[str, Any]] = []
    local_pending_push: List[Dict[str, Any]] = []

    # Group local un-uploaded MP4s by video_key to detect local duplicates (keep newest)
    unuploaded_by_vkey: Dict[str, List[Dict[str, Any]]] = {}
    for lb in local_reup:
        vfid = lb["drive_video_folder_id"]
        vkey = lb["video_key"]

        if vfid in published_vfids or (vkey and vkey in published_vkeys):
            local_purge_published.append({**lb, "reason": "published"})
            continue
        if vfid in sheet_deleted_vfids or (vkey and vkey in sheet_deleted_vkeys):
            local_purge_published.append({**lb, "reason": "sheet_deleted"})
            continue
        if vfid and vfid in {x["folder_id"] for x in trash_unrecoverable_missing_key}:
            local_purge_unrecoverable.append({**lb, "reason": "drive_missing_key"})
            continue
        if lb["has_mp4"] and not lb["has_drive_meta"] and not vkey:
            local_purge_unrecoverable.append({**lb, "reason": "local_missing_meta_and_key"})
            continue
        if lb["has_mp4"] and not lb["has_drive_meta"]:
            if vkey and vkey in active_pending_vkeys:
                local_purge_duplicates.append({**lb, "reason": "already_pending_on_drive"})
                continue
            if vkey:
                unuploaded_by_vkey.setdefault(vkey, []).append(lb)
            else:
                local_pending_push.append(lb)
        elif vkey:
            _add_tombstone({
                "source_post_id": vkey,
                "post_url": lb["canonical_url"],
                "file_name": lb["rel_mp4"] or lb["rel_dir"],
                "drive_file_id": lb["drive_file_id"],
                "drive_video_folder_id": vfid,
                "status": "ready_on_drive",
                "title": lb["title"],
                "video_type": "reup_douyin",
            })

    for vkey, items in unuploaded_by_vkey.items():
        items.sort(key=lambda x: x["mtime"], reverse=True)
        newest = items[0]
        local_pending_push.append(newest)
        for dup in items[1:]:
            local_purge_duplicates.append({**dup, "reason": f"duplicate_of_{newest['folder_name']}"})

    # Inspect reup_work
    reup_work_purge: List[Dict[str, Any]] = []
    reup_work_keep: List[Dict[str, Any]] = []
    if reup_work_dir is not None and reup_work_dir.is_dir():
        for child in sorted(p for p in reup_work_dir.iterdir() if p.is_dir()):
            jp = child / "job.json"
            sz = sum(f.stat().st_size for f in child.rglob("*") if f.is_file())
            if not jp.is_file():
                reup_work_purge.append({"path": str(child), "name": child.name, "status": "orphan", "size_bytes": sz})
                continue
            try:
                jd = json.loads(jp.read_text(encoding="utf-8"))
                st = str((jd or {}).get("status") or "").strip().lower()
            except Exception:
                st = "orphan"
            if st in ("done", "completed", "cancelled", "orphan"):
                reup_work_purge.append({"path": str(child), "name": child.name, "status": st, "size_bytes": sz})
            else:
                reup_work_keep.append({"path": str(child), "name": child.name, "status": st, "size_bytes": sz})

    return {
        "generated_at": _now_iso(),
        "drive_retention_days": retention_days,
        "drive_retention_scope": scope,
        "sheet_rows_count": len(s_rows),
        "drive_bundles_count": len(d_bundles),
        "local_reup_count": len(local_reup),
        "tombstones_to_write": list(tombstones_map.values()),
        "trash_published": trash_published,
        "trash_sheet_deleted": trash_sheet_deleted,
        "trash_expired_pending_15d": trash_expired_pending_15d,
        "trash_unrecoverable_missing_key": trash_unrecoverable_missing_key,
        "repair_and_keep": repair_and_keep,
        "keep_pending": keep_pending,
        "local_purge_published": local_purge_published,
        "local_purge_unrecoverable": local_purge_unrecoverable,
        "local_purge_duplicates": local_purge_duplicates,
        "local_pending_push": local_pending_push,
        "threads_untouched": threads_untouched,
        "reup_work_purge": reup_work_purge,
        "reup_work_keep": reup_work_keep,
    }


def _backup_lifecycle_state(output_dir: Path, backup_dir: Path, creator_store: Any = None) -> List[str]:
    backup_dir.mkdir(parents=True, exist_ok=True)
    copied: List[str] = []
    for fname in ("video_lifecycle_registry.json", "published_registry.json", ".drive_prefs.json"):
        src = output_dir / fname
        if src.is_file():
            dst = backup_dir / fname
            shutil.copy2(src, dst)
            copied.append(str(dst))
    if creator_store is not None:
        try:
            snap = getattr(creator_store, "_serialize_snapshot", None)
            if callable(snap):
                raw = snap()
                if raw:
                    dst = backup_dir / "creator_reup_snapshot.sqlite"
                    dst.write_bytes(raw)
                    copied.append(str(dst))
            db_p = getattr(creator_store, "db_path", "")
            if db_p and db_p != ":memory:" and Path(db_p).is_file():
                dst = backup_dir / "creator_reup.db"
                shutil.copy2(db_p, dst)
                copied.append(str(dst))
        except Exception:
            pass
    return copied


def execute_lifecycle_cleanup_plan(
    plan: Dict[str, Any],
    *,
    final_dir: Path,
    reup_work_dir: Optional[Path] = None,
    api_base: str = "",
    auth_headers: Optional[Dict[str, str]] = None,
    dry_run: bool = True,
    creator_store: Any = None,
    backup_dir: Optional[Path] = None,
    sync_db: bool = True,
    trash_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    repair_fn: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    log_fn: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """Execute a plan strictly in safe order: backup → repair → write tombstones → trash Drive → delete local → prune Creator → clean reup_work."""
    summary: Dict[str, Any] = {
        "dry_run": dry_run,
        "backup_files": [],
        "repaired_drive": 0,
        "tombstones_written": 0,
        "drive_trashed": 0,
        "drive_trash_errors": [],
        "local_deleted": 0,
        "local_freed_mb": 0.0,
        "reup_work_deleted": 0,
        "reup_work_freed_mb": 0.0,
        "creator_pruned": 0,
        "creator_cancelled_queued": 0,
    }
    if dry_run:
        return summary

    output_dir = final_dir.parent
    if backup_dir is not None:
        summary["backup_files"] = _backup_lifecycle_state(output_dir, backup_dir, creator_store=creator_store)

    # 1. Repair sidecars first so we don't accidentally drop recoverable bundles
    if repair_fn is not None:
        for item in plan.get("repair_and_keep") or []:
            try:
                res = repair_fn(item)
                if res and res.get("repaired"):
                    summary["repaired_drive"] += 1
            except Exception as exc:
                summary["drive_trash_errors"].append(f"repair:{item.get('folder_id')}: {exc}")

    # 2. Persist ALL tombstones BEFORE any Drive trash or local deletion
    import video_lifecycle_store

    tombstones = list(plan.get("tombstones_to_write") or [])
    vlc_path = output_dir / "video_lifecycle_registry.json"
    if tombstones:
        res_b = video_lifecycle_store.upsert_lifecycle_records_batch(
            tombstones,
            registry_path=vlc_path,
            sync_db=sync_db,
        )
        summary["tombstones_written"] = int(res_b.get("upserted") or 0)

    # Pre-write tombstones into Creator store (without deleting yet until Drive/local step finishes)
    if creator_store is not None and hasattr(creator_store, "archive_and_prune_rendered_videos"):
        try:
            creator_store.archive_and_prune_rendered_videos(tombstones, delete_rows=False, output_dir=output_dir)
        except Exception:
            pass

    # 3. Trash Drive folders (using Drive Trash, never permanent delete)
    all_trash_items = (
        list(plan.get("trash_published") or [])
        + list(plan.get("trash_sheet_deleted") or [])
        + list(plan.get("trash_expired_pending_15d") or [])
        + list(plan.get("trash_unrecoverable_missing_key") or [])
    )
    if all_trash_items and (trash_fn is not None or (api_base and auth_headers is not None)):
        if trash_fn is None:
            from gdrive_uploader import trash_drive_file

            def _default_trash(fid: str) -> Dict[str, Any]:
                return trash_drive_file(file_id=fid, api_base=api_base, auth_headers=auth_headers or {})

            active_trash_fn = _default_trash
        else:
            active_trash_fn = trash_fn

        trashed_updates: List[Dict[str, Any]] = []
        now_iso = _now_iso()
        for item in all_trash_items:
            fid = str(item.get("folder_id") or "").strip()
            if not fid:
                continue
            try:
                tres = active_trash_fn(fid)
                if tres and tres.get("trashed"):
                    summary["drive_trashed"] += 1
                    trashed_updates.append({
                        "source_post_id": item.get("video_key") or "",
                        "post_url": item.get("canonical_url") or "",
                        "drive_video_folder_id": fid,
                        "drive_deleted": True,
                        "drive_trashed_at": now_iso,
                        "sheet_status": item.get("sheet_status") or "",
                        "title": item.get("folder_name") or fid,
                        "status": "published" if item.get("sheet_status") == "Đã đăng" or item.get("stage") == "published" else "archived",
                    })
                else:
                    summary["drive_trash_errors"].append(f"{fid}: {tres}")
            except Exception as exc:
                summary["drive_trash_errors"].append(f"{fid}: {exc}")
        if trashed_updates:
            video_lifecycle_store.upsert_lifecycle_records_batch(
                trashed_updates,
                registry_path=vlc_path,
                sync_db=sync_db,
            )

    # 4. Delete local folders (published, sheet_deleted, duplicates, unrecoverable)
    freed_bytes = 0
    local_updates: List[Dict[str, Any]] = []
    now_iso = _now_iso()
    final_resolved = final_dir.resolve()
    for item in (
        list(plan.get("local_purge_published") or [])
        + list(plan.get("local_purge_duplicates") or [])
        + list(plan.get("local_purge_unrecoverable") or [])
    ):
        dpath = Path(str(item.get("dir_path") or ""))
        if not dpath.is_dir():
            continue
        try:
            dpath.resolve().relative_to(final_resolved)
        except ValueError:
            continue
        sz = sum(f.stat().st_size for f in dpath.rglob("*") if f.is_file())
        try:
            shutil.rmtree(dpath)
            summary["local_deleted"] += 1
            freed_bytes += sz
            if item.get("video_key") or item.get("drive_video_folder_id"):
                local_updates.append({
                    "source_post_id": item.get("video_key") or "",
                    "post_url": item.get("canonical_url") or "",
                    "drive_video_folder_id": item.get("drive_video_folder_id") or "",
                    "local_deleted": True,
                    "local_purged_at": now_iso,
                    "title": item.get("title") or item.get("folder_name") or "",
                })
        except OSError:
            pass
    summary["local_freed_mb"] = round(freed_bytes / (1024 * 1024), 2)
    if local_updates:
        video_lifecycle_store.upsert_lifecycle_records_batch(
            local_updates,
            registry_path=vlc_path,
            sync_db=sync_db,
        )

    # 5. Clean output/reup_work (keep failed & active only)
    if reup_work_dir is not None and reup_work_dir.is_dir():
        import storage_cleaner

        rw_res = storage_cleaner.cleanup_reup_work_dirs(reup_work_dir)
        summary["reup_work_deleted"] = int(rw_res.get("deleted_count") or 0)
        summary["reup_work_freed_mb"] = float(rw_res.get("freed_mb") or 0.0)

    # 6. Prune Creator Reup rows matching tombstones & cancel any queued jobs matching Đã đăng
    if creator_store is not None and hasattr(creator_store, "archive_and_prune_rendered_videos"):
        pr = creator_store.archive_and_prune_rendered_videos(
            tombstones,
            delete_rows=True,
            output_dir=output_dir,
        )
        summary["creator_pruned"] = int(pr.get("pruned_videos") or 0)
        summary["creator_cancelled_queued"] = int(pr.get("cancelled_queued") or 0)

    if log_fn:
        log_fn(
            f"🧹 Lifecycle sync xong: sửa={summary['repaired_drive']}, tombstone={summary['tombstones_written']}, "
            f"trash_drive={summary['drive_trashed']}, local={summary['local_deleted']} ({summary['local_freed_mb']} MB), "
            f"reup_work={summary['reup_work_deleted']} ({summary['reup_work_freed_mb']} MB), "
            f"creator_pruned={summary['creator_pruned']}"
        )
    return summary
