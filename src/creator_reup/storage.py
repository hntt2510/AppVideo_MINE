"""Isolated SQLite storage for Creator Crawler & Phase 1 Batch Reup."""

from contextlib import contextmanager
import hashlib
import json
import sqlite3
import threading
import time
import uuid
import os
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from .filters import evaluate_video_filters, sort_and_filter_videos
from .models import (
    CREATOR_BLOCKED_STOP_REASONS,
    CREATOR_SCHEMA_VERSION,
    RIGHTS_STATUSES,
    SUPPORTED_PLATFORMS,
    canonicalize_video_url,
    coerce_exact_int,
    normalize_platform,
    sanitize_job_config,
    utc_now_iso,
    verify_local_mp4_output,
)
from .parser import CreatorParseError, is_acceptance_sample, normalize_item_metrics, parse_creator_crawl_payload
from .rendered_index import collect_durable_rendered_refs, extract_source_ref


class CreatorRequestCorrelationError(ValueError):
    """Raised when imported JSON request_id/crawl_id/platform/creator correlation fails."""


def _norm_profile_url(url: Any) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _should_use_supabase_memory(data_dir: Optional[str]) -> bool:
    if data_dir is not None:
        return False
    if os.environ.get("APP_VIDEO_DISABLE_SUPABASE", "").strip() == "1":
        return False
    if os.environ.get("CREATOR_REUP_LOCAL_DB", "").strip() == "1":
        return False
    try:
        import supabase_store
        return supabase_store.is_configured()
    except Exception:
        return False


class CreatorReupStore:
    """Thread-safe isolated SQLite repository under `data/creator_reup/`.

    When `data_dir is None` and Supabase is configured, runs SQLite in RAM (`:memory:`)
    and syncs compressed snapshots to Supabase Storage without keeping `.db` files on disk.
    """

    def __init__(self, data_dir: Optional[str] = None, *, output_dir: Optional[str] = None):
        explicit_dir = data_dir
        self._explicit_data_dir = explicit_dir
        self._explicit_output_dir = Path(output_dir).resolve() if output_dir else None
        if data_dir is None:
            base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            data_dir = os.path.join(base_dir, "data", "creator_reup")
        self.data_dir = os.path.abspath(data_dir)
        self._lock = threading.RLock()
        self._in_memory = _should_use_supabase_memory(explicit_dir)
        self._mem_conn: Optional[sqlite3.Connection] = None
        self._hydrated_workspace: Optional[str] = None
        self._cloud_hydrated_cleanly: bool = not self._in_memory
        self._last_reconcile_ts: float = 0.0

        if self._in_memory:
            self.db_path = ":memory:"
            self._mem_conn = sqlite3.connect(
                ":memory:",
                timeout=30.0,
                isolation_level="",
                check_same_thread=False,
            )
            self._mem_conn.row_factory = sqlite3.Row
            self._hydrate_memory_from_supabase()
            try:
                import supabase_store
                supabase_store.register_snapshot_serializer("creator_reup", self._serialize_snapshot)
            except Exception:
                pass
        else:
            os.makedirs(self.data_dir, exist_ok=True)
            self.db_path = os.path.join(self.data_dir, "creator_reup.db")

        self._init_schema()
        self.reconcile_external_rendered_videos(force=True)

    def _serialize_snapshot(self) -> Optional[bytes]:
        with self._lock:
            if self._mem_conn is None:
                return None
            return self._mem_conn.serialize()

    def _hydrate_memory_from_supabase(self) -> None:
        if self._mem_conn is None:
            return
        self._cloud_hydrated_cleanly = False
        cur_ws = "default"
        raw: Optional[bytes] = None
        download_ok = False
        try:
            import supabase_store
            cur_ws = str((supabase_store.get_supabase_config() or {}).get("workspace") or "default")
            raw = supabase_store.download_sqlite_bytes("creator_reup")
            download_ok = True
        except Exception as exc:
            raw = None
            download_ok = False
            print(f"[CreatorReupStore] ⚠️ Lỗi tải snapshot creator_reup ({cur_ws}): {exc} — tạm khóa ghi đè cloud để bảo vệ dữ liệu.")

        legacy_disk = os.path.join(self.data_dir, "creator_reup.db")
        if download_ok and raw is None and cur_ws == "default" and os.path.exists(legacy_disk):
            disk_conn = sqlite3.connect(legacy_disk, timeout=15.0)
            try:
                disk_conn.backup(self._mem_conn)
                self._mem_conn.row_factory = sqlite3.Row
                self._mem_conn.execute("PRAGMA foreign_keys=ON;")
                self._hydrated_workspace = cur_ws
                self._cloud_hydrated_cleanly = True
                return
            finally:
                disk_conn.close()

        if raw:
            self._mem_conn.deserialize(raw)
            self._mem_conn.row_factory = sqlite3.Row
            self._mem_conn.execute("PRAGMA foreign_keys=ON;")
            self._cloud_hydrated_cleanly = True
        elif download_ok:
            # Workspace legitimately has no snapshot yet (404 Not Found) -> allow saving new imports
            self._cloud_hydrated_cleanly = True

        self._hydrated_workspace = cur_ws

    def rehydrate_from_supabase(self, force: bool = False) -> None:
        """Switch to / refresh in-memory SQLite snapshot from the currently active Supabase workspace.

        Never drops an existing in-memory DB while queued/running jobs exist, and skips redundant
        rehydration when already connected to the same Supabase workspace (unless `force=True`).
        """
        with self._lock:
            if not _should_use_supabase_memory(None):
                return
            if self._mem_conn is not None:
                try:
                    row = self._mem_conn.execute(
                        "SELECT COUNT(*) FROM creator_reup_jobs WHERE status IN ('queued', 'running')"
                    ).fetchone()
                    if row and int(row[0] or 0) > 0:
                        return
                except Exception:
                    pass
                try:
                    import supabase_store
                    target_ws = str((supabase_store.get_supabase_config() or {}).get("workspace") or "default")
                except Exception:
                    target_ws = "default"
                if not force and self._in_memory and self._hydrated_workspace == target_ws:
                    return
                try:
                    self._mem_conn.close()
                except Exception:
                    pass
            self._in_memory = True
            self.db_path = ":memory:"
            self._mem_conn = sqlite3.connect(
                ":memory:",
                timeout=30.0,
                isolation_level="",
                check_same_thread=False,
            )
            self._mem_conn.row_factory = sqlite3.Row
            self._hydrate_memory_from_supabase()
            try:
                import supabase_store
                supabase_store.register_snapshot_serializer("creator_reup", self._serialize_snapshot)
            except Exception:
                pass
            self._init_schema()
            self.reconcile_external_rendered_videos(force=True)

    @contextmanager
    def _connect(self, *, manual_tx: bool = False) -> Iterator[sqlite3.Connection]:
        if self._in_memory and self._mem_conn is not None:
            with self._lock:
                conn = self._mem_conn
                prev_iso = conn.isolation_level
                conn.isolation_level = None if manual_tx else ""
                conn.execute("PRAGMA foreign_keys=ON;")
                before_changes = conn.total_changes
                try:
                    yield conn
                    if not manual_tx or conn.in_transaction:
                        conn.commit()
                    if conn.total_changes > before_changes and self._cloud_hydrated_cleanly:
                        try:
                            import supabase_store
                            cur_ws = str((supabase_store.get_supabase_config() or {}).get("workspace") or "default")
                            if self._hydrated_workspace == cur_ws:
                                supabase_store.schedule_snapshot_upload("creator_reup", self._serialize_snapshot)
                        except Exception:
                            pass
                except Exception:
                    if conn.in_transaction:
                        conn.rollback()
                    raise
                finally:
                    conn.isolation_level = prev_iso
            return

        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None if manual_tx else "",
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            if not manual_tx:
                conn.commit()
        except Exception:
            if not manual_tx:
                conn.rollback()
            raise
        finally:
            conn.close()

    def close(self) -> None:
        """Flush any pending cloud snapshot and close in-memory handle if present."""
        if self._in_memory:
            try:
                import supabase_store
                supabase_store.flush_snapshot("creator_reup")
            except Exception:
                pass
            with self._lock:
                if self._mem_conn is not None:
                    self._mem_conn.close()
                    self._mem_conn = None
        return None

    def _ensure_column(self, conn: sqlite3.Connection, table: str, column: str, ddl_type: str) -> None:
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS creator_sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS creator_crawl_requests (
                    request_id TEXT PRIMARY KEY,
                    crawl_id TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    profile_url TEXT NOT NULL,
                    creator_id TEXT,
                    requested_count INTEGER NOT NULL DEFAULT 20,
                    filters_json TEXT NOT NULL,
                    drive_folder_id TEXT,
                    prompt_text TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'awaiting_muse',
                    matched_file_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS creator_raw_files (
                    file_id TEXT PRIMARY KEY,
                    file_name TEXT NOT NULL,
                    source_kind TEXT NOT NULL DEFAULT 'manual',
                    drive_folder_id TEXT,
                    modified_time TEXT,
                    md5_checksum TEXT,
                    sha256_checksum TEXT NOT NULL,
                    request_id TEXT,
                    crawl_id TEXT,
                    platform TEXT,
                    schema_version TEXT,
                    items_parsed INTEGER NOT NULL DEFAULT 0,
                    notes_excluded INTEGER NOT NULL DEFAULT 0,
                    videos_inserted INTEGER NOT NULL DEFAULT 0,
                    videos_deduped INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'synced',
                    error_message TEXT,
                    imported_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS creator_profiles (
                    profile_key TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    creator_handle TEXT,
                    creator_name TEXT,
                    profile_url TEXT NOT NULL,
                    followers_display TEXT,
                    followers INTEGER,
                    request_id TEXT,
                    last_crawled_at TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS creator_videos (
                    video_key TEXT PRIMARY KEY,
                    source_platform TEXT NOT NULL,
                    source_video_id TEXT NOT NULL,
                    video_id_secondary TEXT,
                    secondary_video_key TEXT,
                    creator_key TEXT NOT NULL,
                    creator_id TEXT NOT NULL,
                    creator_name TEXT,
                    request_id TEXT,
                    crawl_id TEXT,
                    raw_file_id TEXT,
                    video_url TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    content_type TEXT NOT NULL DEFAULT 'video',
                    title TEXT,
                    thumbnail TEXT,
                    views INTEGER,
                    views_display TEXT,
                    effective_views INTEGER,
                    likes INTEGER,
                    likes_display TEXT,
                    effective_likes INTEGER,
                    metrics_precision TEXT NOT NULL DEFAULT 'exact',
                    comments INTEGER,
                    shares INTEGER,
                    favorites INTEGER,
                    duration_seconds INTEGER,
                    published_at TEXT,
                    published_at_display TEXT,
                    registry_status TEXT NOT NULL DEFAULT 'unknown',
                    filter_status TEXT NOT NULL DEFAULT 'filtered_out',
                    passed_filter INTEGER NOT NULL DEFAULT 0,
                    age_exception_applied INTEGER NOT NULL DEFAULT 0,
                    exclusion_reasons_json TEXT NOT NULL DEFAULT '[]',
                    needs_verification INTEGER NOT NULL DEFAULT 0,
                    verification_reasons_json TEXT NOT NULL DEFAULT '[]',
                    applied_filters_json TEXT NOT NULL DEFAULT '{}',
                    rights_status TEXT NOT NULL DEFAULT 'pending_review',
                    rights_note TEXT,
                    rights_updated_at TEXT,
                    dedup_status TEXT NOT NULL DEFAULT 'new',
                    matched_job_id TEXT,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    target_profile_slug TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS creator_reup_jobs (
                    job_id TEXT PRIMARY KEY,
                    video_key TEXT NOT NULL,
                    secondary_video_key TEXT,
                    source_platform TEXT NOT NULL,
                    source_video_id TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    config_json TEXT NOT NULL DEFAULT '{}',
                    output_filename TEXT,
                    output_path TEXT,
                    caption TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );
                """
            )
            self._ensure_column(conn, "creator_videos", "secondary_video_key", "TEXT")
            self._ensure_column(conn, "creator_videos", "crawl_method", "TEXT")
            self._ensure_column(conn, "creator_videos", "render_order", "INTEGER")
            self._ensure_column(conn, "creator_videos", "grid_index", "INTEGER")
            self._ensure_column(conn, "creator_videos", "series_id", "TEXT")
            self._ensure_column(conn, "creator_videos", "pair_id", "TEXT")
            self._ensure_column(conn, "creator_videos", "episode_number", "INTEGER")
            self._ensure_column(conn, "creator_videos", "episode_label", "TEXT")
            self._ensure_column(conn, "creator_videos", "below_floor_kept_for_series", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "creator_videos", "ocr_check_required", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "creator_reup_jobs", "secondary_video_key", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "job_stage", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "work_dir", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "source_local_path", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "worker_id", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "progress_percent", "INTEGER DEFAULT 0")
            self._ensure_column(conn, "creator_reup_jobs", "progress_message", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "log_path", "TEXT")
            self._ensure_column(conn, "creator_reup_jobs", "studio_job_id", "TEXT")
            self._ensure_column(conn, "creator_raw_files", "result_json", "TEXT")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS creator_rendered_tombstones (
                    video_key TEXT PRIMARY KEY,
                    secondary_video_key TEXT,
                    canonical_url TEXT,
                    source_platform TEXT,
                    source_video_id TEXT,
                    profile_slug TEXT,
                    reel_url TEXT,
                    published_at TEXT,
                    reason TEXT NOT NULL DEFAULT 'rendered',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_crt_canonical_url
                    ON creator_rendered_tombstones (canonical_url);
                CREATE INDEX IF NOT EXISTS idx_crt_source_video_id
                    ON creator_rendered_tombstones (source_video_id);
                CREATE INDEX IF NOT EXISTS idx_crt_secondary_key
                    ON creator_rendered_tombstones (secondary_video_key);

                CREATE INDEX IF NOT EXISTS idx_cv_platform_filter
                    ON creator_videos (source_platform, filter_status, rights_status, dedup_status);
                CREATE INDEX IF NOT EXISTS idx_cv_creator
                    ON creator_videos (creator_key, request_id);
                CREATE INDEX IF NOT EXISTS idx_cv_canonical_url
                    ON creator_videos (canonical_url);
                CREATE INDEX IF NOT EXISTS idx_cv_secondary_key
                    ON creator_videos (secondary_video_key);

                CREATE INDEX IF NOT EXISTS idx_crj_video_status
                    ON creator_reup_jobs (video_key, status);
                CREATE UNIQUE INDEX IF NOT EXISTS uq_crj_active_video_key
                    ON creator_reup_jobs (video_key)
                    WHERE status IN ('queued', 'running', 'completed');
                CREATE UNIQUE INDEX IF NOT EXISTS uq_crj_active_canonical_url
                    ON creator_reup_jobs (canonical_url)
                    WHERE status IN ('queued', 'running', 'completed');
                CREATE UNIQUE INDEX IF NOT EXISTS uq_crj_active_secondary_key
                    ON creator_reup_jobs (secondary_video_key)
                    WHERE secondary_video_key IS NOT NULL AND status IN ('queued', 'running', 'completed');
                """
            )
            self._ensure_column(conn, "creator_videos", "target_profile_slug", "TEXT DEFAULT ''")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_cv_target_profile ON creator_videos (target_profile_slug)")

    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM creator_sync_state WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_state(self, key: str, value: Optional[str]) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO creator_sync_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, "" if value is None else str(value), now),
            )

    def is_file_unchanged(
        self,
        file_id: str,
        *,
        modified_time: Optional[str] = None,
        md5_checksum: Optional[str] = None,
        sha256_checksum: Optional[str] = None,
    ) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT modified_time, md5_checksum, sha256_checksum, status FROM creator_raw_files WHERE file_id = ?",
                (file_id,),
            ).fetchone()
            if not row or row["status"] == "error":
                return False
            if sha256_checksum and row["sha256_checksum"] == sha256_checksum:
                return True
            if md5_checksum and row["md5_checksum"] == md5_checksum:
                return True
            if modified_time and row["modified_time"] == modified_time and not sha256_checksum and not md5_checksum:
                return True
            return False

    def mark_ignored_remote_file(
        self,
        *,
        file_id: str,
        file_name: str,
        modified_time: Optional[str],
        md5_checksum: Optional[str],
        sha256_checksum: str,
        folder_path: Optional[str] = None,
    ) -> None:
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO creator_raw_files (
                    file_id, file_name, source_kind, drive_folder_id, modified_time,
                    md5_checksum, sha256_checksum, status, imported_at
                ) VALUES (?, ?, 'drive', ?, ?, ?, ?, 'ignored_non_creator', ?)
                ON CONFLICT(file_id) DO UPDATE SET
                    file_name = excluded.file_name,
                    modified_time = excluded.modified_time,
                    md5_checksum = excluded.md5_checksum,
                    sha256_checksum = excluded.sha256_checksum,
                    status = 'ignored_non_creator',
                    imported_at = excluded.imported_at
                """,
                (file_id, file_name, folder_path, modified_time, md5_checksum, sha256_checksum, now),
            )

    def create_crawl_request(self, request_spec: Dict[str, Any]) -> Dict[str, Any]:
        now = utc_now_iso()
        filters_json = json.dumps(request_spec.get("filters") or {}, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO creator_crawl_requests (
                    request_id, crawl_id, platform, profile_url, creator_id,
                    requested_count, filters_json, drive_folder_id, prompt_text,
                    status, matched_file_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'awaiting_muse', 0, ?, ?)
                """,
                (
                    request_spec["request_id"],
                    request_spec["crawl_id"],
                    request_spec["platform"],
                    request_spec["profile_url"],
                    request_spec.get("creator_id"),
                    int(request_spec.get("requested_count") or 20),
                    filters_json,
                    request_spec.get("drive_folder_id"),
                    request_spec["prompt_text"],
                    now,
                    now,
                ),
            )
        return self.get_crawl_request(request_spec["request_id"]) or request_spec

    def get_crawl_request(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """SELECT r.*, (
                       SELECT f.result_json FROM creator_raw_files f
                       WHERE f.request_id = r.request_id AND f.result_json IS NOT NULL
                       ORDER BY f.imported_at DESC, f.rowid DESC LIMIT 1
                   ) AS result_json FROM creator_crawl_requests r WHERE r.request_id = ?""",
                (request_id,),
            ).fetchone()
            return self._row_to_request(row) if row else None

    def list_crawl_requests(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """SELECT r.*, (
                       SELECT f.result_json FROM creator_raw_files f
                       WHERE f.request_id = r.request_id AND f.result_json IS NOT NULL
                       ORDER BY f.imported_at DESC, f.rowid DESC LIMIT 1
                   ) AS result_json FROM creator_crawl_requests r ORDER BY r.created_at DESC LIMIT ?""",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            return [self._row_to_request(r) for r in rows]

    def has_pending_crawl_requests(self) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM creator_crawl_requests WHERE status = 'awaiting_muse' LIMIT 1"
            ).fetchone()
            return row is not None

    def _row_to_request(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["filters"] = json.loads(d.pop("filters_json") or "{}")
        except json.JSONDecodeError:
            d["filters"] = {}
        result_json = d.pop("result_json", None)
        if result_json:
            d["last_result"] = json.loads(result_json)
        return d

    def _assert_request_matches_bundle(
        self,
        req: Dict[str, Any],
        *,
        platform: str,
        creator_ids: List[str],
        profile_urls: List[str],
        explicit_crawl_id: Optional[str],
        muse_crawl_id: bool = False,
    ) -> None:
        if explicit_crawl_id and not muse_crawl_id and req.get("crawl_id") != explicit_crawl_id:
            raise CreatorRequestCorrelationError(
                f"crawl_id không khớp với request_id {req['request_id']}: nhận {explicit_crawl_id!r}, cần {req.get('crawl_id')!r}."
            )
        if req.get("platform") != platform:
            raise CreatorRequestCorrelationError(
                f"platform ({platform}) không khớp request {req['request_id']} ({req.get('platform')})."
            )
        req_creator = str(req.get("creator_id") or "").strip()
        req_prof = _norm_profile_url(req.get("profile_url"))
        norm_bundle_urls = {_norm_profile_url(u) for u in profile_urls if _norm_profile_url(u)}
        clean_creator_ids = {str(cid).strip() for cid in creator_ids if str(cid).strip()}
        if req_creator and clean_creator_ids and req_creator not in clean_creator_ids:
            raise CreatorRequestCorrelationError(
                f"creator_id trong JSON ({sorted(clean_creator_ids)}) không khớp request {req['request_id']} ({req_creator})."
            )
        same_creator = req_creator and req_creator in clean_creator_ids
        if req_prof and norm_bundle_urls and req_prof not in norm_bundle_urls and not (muse_crawl_id and same_creator):
            raise CreatorRequestCorrelationError(
                f"profile_url trong JSON không khớp request {req['request_id']}."
            )

    def _find_matching_request(
        self,
        conn: sqlite3.Connection,
        *,
        platform: str,
        source_format: str,
        explicit_request_id: Optional[str],
        explicit_crawl_id: Optional[str],
        drive_folder_id: Optional[str],
        creator_ids: List[str],
        creator_profile_urls: List[str],
        muse_crawl_id: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Resolve matching crawl request strictly without falling back across mismatched IDs."""
        if explicit_request_id:
            row = conn.execute(
                "SELECT * FROM creator_crawl_requests WHERE request_id = ?",
                (explicit_request_id,),
            ).fetchone()
            if not row:
                raise CreatorRequestCorrelationError(f"Không tìm thấy request_id={explicit_request_id!r} (không fallback sang request khác).")
            req = self._row_to_request(row)
            self._assert_request_matches_bundle(
                req,
                platform=platform,
                creator_ids=creator_ids,
                profile_urls=creator_profile_urls,
                explicit_crawl_id=explicit_crawl_id,
                muse_crawl_id=muse_crawl_id,
            )
            if muse_crawl_id:
                conflicting = conn.execute(
                    """
                    SELECT 1 FROM creator_raw_files WHERE crawl_id = ? AND request_id != ?
                    UNION ALL
                    SELECT 1 FROM creator_crawl_requests WHERE crawl_id = ? AND request_id != ?
                    LIMIT 1
                    """,
                    (explicit_crawl_id, explicit_request_id, explicit_crawl_id, explicit_request_id),
                ).fetchone()
                if conflicting:
                    raise CreatorRequestCorrelationError("crawl_id đã được gắn với request khác.")
            return req

        if explicit_crawl_id:
            row = conn.execute(
                "SELECT * FROM creator_crawl_requests WHERE crawl_id = ?",
                (explicit_crawl_id,),
            ).fetchone()
            if not row:
                raise CreatorRequestCorrelationError(f"Không tìm thấy crawl_id={explicit_crawl_id!r} (không fallback sang request khác).")
            req = self._row_to_request(row)
            self._assert_request_matches_bundle(
                req,
                platform=platform,
                creator_ids=creator_ids,
                profile_urls=creator_profile_urls,
                explicit_crawl_id=explicit_crawl_id,
            )
            return req

        # Discovery sample payloads must NEVER auto-pair or close production requests.
        if source_format != "muse_v1":
            return None

        if drive_folder_id:
            rows = conn.execute(
                """
                SELECT * FROM creator_crawl_requests
                WHERE drive_folder_id = ? AND platform = ? AND status = 'awaiting_muse'
                ORDER BY created_at DESC
                """,
                (drive_folder_id, platform),
            ).fetchall()
            for r in rows:
                req = self._row_to_request(r)
                try:
                    self._assert_request_matches_bundle(
                        req,
                        platform=platform,
                        creator_ids=creator_ids,
                        profile_urls=creator_profile_urls,
                        explicit_crawl_id=None,
                    )
                    return req
                except CreatorRequestCorrelationError:
                    continue

        for url in creator_profile_urls:
            if not url:
                continue
            rows = conn.execute(
                """
                SELECT * FROM creator_crawl_requests
                WHERE platform = ? AND status = 'awaiting_muse'
                ORDER BY created_at DESC
                """,
                (platform,),
            ).fetchall()
            norm_u = _norm_profile_url(url)
            for r in rows:
                req = self._row_to_request(r)
                if _norm_profile_url(req.get("profile_url")) != norm_u:
                    continue
                try:
                    self._assert_request_matches_bundle(
                        req,
                        platform=platform,
                        creator_ids=creator_ids,
                        profile_urls=creator_profile_urls,
                        explicit_crawl_id=None,
                    )
                    return req
                except CreatorRequestCorrelationError:
                    continue
        return None

    def list_profiles(self, platform: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if platform and normalize_platform(platform):
                rows = conn.execute(
                    "SELECT * FROM creator_profiles WHERE platform = ? ORDER BY updated_at DESC",
                    (normalize_platform(platform),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM creator_profiles ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    def _alias_keys_for_item(
        self,
        *,
        video_key: str,
        canonical_url: str,
        secondary_video_key: Optional[str],
        platform: str,
    ) -> Tuple[List[str], List[str]]:
        keys = [video_key]
        urls = [canonical_url]
        if secondary_video_key and secondary_video_key not in keys:
            keys.append(secondary_video_key)
            sec_id = secondary_video_key.split(":", 1)[1] if ":" in secondary_video_key else secondary_video_key
            sec_url = canonicalize_video_url("", platform=platform, video_id=sec_id)
            if sec_url and sec_url not in urls:
                urls.append(sec_url)
        return keys, urls

    def _find_existing_video_conn(
        self,
        conn: sqlite3.Connection,
        *,
        keys: List[str],
        urls: List[str],
    ) -> Optional[sqlite3.Row]:
        key_ph = ",".join("?" for _ in keys)
        url_ph = ",".join("?" for _ in urls)
        return conn.execute(
            f"""
            SELECT video_key, secondary_video_key, canonical_url, rights_status, rights_note,
                   rights_updated_at, dedup_status, matched_job_id
            FROM creator_videos
            WHERE video_key IN ({key_ph})
               OR secondary_video_key IN ({key_ph})
               OR canonical_url IN ({url_ph})
            LIMIT 1
            """,
            (*keys, *keys, *urls),
        ).fetchone()

    def _upsert_tombstone_conn(
        self,
        conn: sqlite3.Connection,
        *,
        video_key: str,
        secondary_video_key: Optional[str] = None,
        canonical_url: Optional[str] = None,
        source_platform: Optional[str] = None,
        source_video_id: Optional[str] = None,
        profile_slug: Optional[str] = None,
        reel_url: Optional[str] = None,
        published_at: Optional[str] = None,
        reason: str = "rendered",
        now: Optional[str] = None,
    ) -> None:
        vk = str(video_key or "").strip()
        if not vk:
            return
        eff_now = now or utc_now_iso()
        plat = str(source_platform or "").strip().lower()
        sid = str(source_video_id or "").strip()
        if not (plat and sid):
            ep, es = extract_source_ref(vk or canonical_url or "")
            plat = plat or ep
            sid = sid or es
        canon = str(canonical_url or "").strip()
        if not canon and plat and sid:
            canon = canonicalize_video_url("", platform=plat, video_id=sid) or ""
        conn.execute(
            """
            INSERT INTO creator_rendered_tombstones (
                video_key, secondary_video_key, canonical_url, source_platform,
                source_video_id, profile_slug, reel_url, published_at, reason, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(video_key) DO UPDATE SET
                secondary_video_key = COALESCE(NULLIF(excluded.secondary_video_key, ''), creator_rendered_tombstones.secondary_video_key),
                canonical_url = COALESCE(NULLIF(excluded.canonical_url, ''), creator_rendered_tombstones.canonical_url),
                source_platform = COALESCE(NULLIF(excluded.source_platform, ''), creator_rendered_tombstones.source_platform),
                source_video_id = COALESCE(NULLIF(excluded.source_video_id, ''), creator_rendered_tombstones.source_video_id),
                profile_slug = COALESCE(NULLIF(excluded.profile_slug, ''), creator_rendered_tombstones.profile_slug),
                reel_url = COALESCE(NULLIF(excluded.reel_url, ''), creator_rendered_tombstones.reel_url),
                published_at = COALESCE(NULLIF(excluded.published_at, ''), creator_rendered_tombstones.published_at),
                reason = CASE WHEN excluded.reason IN ('published', 'sheet_deleted') THEN excluded.reason ELSE creator_rendered_tombstones.reason END
            """,
            (
                vk,
                str(secondary_video_key or "").strip() or None,
                canon or None,
                plat or None,
                sid or None,
                str(profile_slug or "").strip() or None,
                str(reel_url or "").strip() or None,
                str(published_at or "").strip() or None,
                str(reason or "rendered").strip() or "rendered",
                eff_now,
            ),
        )

    def _load_tombstone_sets_conn(
        self,
        conn: sqlite3.Connection,
        *,
        output_dir: Optional[Path] = None,
    ) -> Dict[str, Set[str]]:
        vkeys: Set[str] = set()
        curls: Set[str] = set()
        sids: Set[str] = set()
        for r in conn.execute(
            "SELECT video_key, secondary_video_key, canonical_url, source_video_id FROM creator_rendered_tombstones"
        ).fetchall():
            for fk in ("video_key", "secondary_video_key"):
                val = str(r[fk] or "").strip()
                if val:
                    vkeys.add(val)
            cu = str(r["canonical_url"] or "").strip()
            if cu:
                curls.add(cu)
            sid = str(r["source_video_id"] or "").strip()
            if sid:
                sids.add(sid)
        target_out = self._resolve_durable_output_dir(output_dir)
        if target_out is not None and target_out.is_dir():
            vlc_path = target_out / "video_lifecycle_registry.json"
            if vlc_path.is_file():
                try:
                    import video_lifecycle_store
                    vlc_tombs = video_lifecycle_store.get_all_dedup_tombstones(vlc_path, sync_db=False)
                    vkeys.update(vlc_tombs.get("video_keys") or set())
                    curls.update(vlc_tombs.get("canonical_urls") or set())
                    sids.update(vlc_tombs.get("source_ids") or set())
                except Exception:
                    pass
        return {"video_keys": vkeys, "canonical_urls": curls, "source_ids": sids}

    @staticmethod
    def _matches_tombstone_sets(
        tomb_sets: Dict[str, Set[str]],
        *,
        video_key: str = "",
        secondary_video_key: Optional[str] = None,
        canonical_url: str = "",
        source_platform: str = "",
        source_video_id: str = "",
        alias_keys: Iterable[str] = (),
        alias_urls: Iterable[str] = (),
    ) -> bool:
        vk_set = tomb_sets.get("video_keys") or set()
        cu_set = tomb_sets.get("canonical_urls") or set()
        sid_set = tomb_sets.get("source_ids") or set()
        if not (vk_set or cu_set or sid_set):
            return False
        for k in (video_key, secondary_video_key or "", *alias_keys):
            kk = str(k or "").strip()
            if kk and kk in vk_set:
                return True
        if source_platform and source_video_id and f"{source_platform}:{source_video_id}" in vk_set:
            return True
        if source_video_id and str(source_video_id).strip() in sid_set:
            return True
        for u in (canonical_url, *alias_urls):
            uu = str(u or "").strip()
            if uu and uu in cu_set:
                return True
        return False

    def _find_competing_job_conn(
        self,
        conn: sqlite3.Connection,
        *,
        keys: List[str],
        urls: List[str],
        exclude_job_id: Optional[str] = None,
    ) -> Optional[sqlite3.Row]:
        key_ph = ",".join("?" for _ in keys)
        url_ph = ",".join("?" for _ in urls)
        excl_sql = "AND job_id != ?" if exclude_job_id else ""
        params: List[Any] = [*keys, *keys, *urls]
        if exclude_job_id:
            params.append(exclude_job_id)
        return conn.execute(
            f"""
            SELECT job_id, status FROM creator_reup_jobs
            WHERE (video_key IN ({key_ph})
                   OR secondary_video_key IN ({key_ph})
                   OR canonical_url IN ({url_ph}))
              AND status IN ('completed', 'running', 'queued')
              {excl_sql}
            ORDER BY CASE status WHEN 'completed' THEN 0 WHEN 'running' THEN 1 ELSE 2 END,
                     created_at DESC
            LIMIT 1
            """,
            tuple(params),
        ).fetchone()

    def ingest_creator_json(
        self,
        *,
        raw_payload: Any,
        file_name: str = "manual_import.json",
        file_id: Optional[str] = None,
        source_kind: str = "manual",
        modified_time: Optional[str] = None,
        md5_checksum: Optional[str] = None,
        drive_folder_id: Optional[str] = None,
        request_id: Optional[str] = None,
        crawl_id: Optional[str] = None,
        filter_overrides: Optional[Dict[str, Any]] = None,
        reference_time: Any = None,
        allow_standalone_manual: bool = False,
        target_profile_slug: Optional[str] = None,
        replace_existing: bool = False,
    ) -> Dict[str, Any]:
        """Parse, correlate strictly with request, evaluate filters, and dedup idempotently."""
        clean_target_profile = str(target_profile_slug or "").strip()
        if clean_target_profile in ("all", "auto", "__global__"):
            clean_target_profile = ""
        if isinstance(raw_payload, (bytes, bytearray)):
            raw_bytes = bytes(raw_payload)
        elif isinstance(raw_payload, str):
            raw_bytes = raw_payload.encode("utf-8")
        else:
            raw_bytes = json.dumps(raw_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")

        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        effective_file_id = str(file_id or f"{source_kind}:{sha256[:24]}").strip()

        bundle = parse_creator_crawl_payload(raw_bytes)
        if source_kind == "drive" and bundle["source_format"] != "muse_v1":
            raise CreatorParseError(
                "JSON discovery sample chỉ dùng để import thủ công, không tự đồng bộ từ Drive."
            )
        result_meta = {
            "schema_version": bundle["schema_version"],
            "crawl_id": bundle.get("crawl_id"),
            "stop_reason": bundle.get("stop_reason"),
            "crawl": bundle.get("crawl", {}),
            "stats": bundle["stats"],
        }
        if is_acceptance_sample(bundle) or bundle["source_format"] == "discovery_sample":
            sample_items = [
                evaluate_video_filters(
                    item,
                    filter_overrides=filter_overrides if filter_overrides is not None else bundle["filters_hint"],
                    reference_time=bundle["reference_time"],
                )
                for item in bundle["items"]
            ]
            return {
                **result_meta,
                "acceptance_only": True,
                "source_format": bundle["source_format"],
                "platform": bundle["platform"],
                "request_id": bundle["request_id"],
                "valid_videos_count": len(sample_items),
                "notes_excluded": bundle["stats"]["notes_excluded"],
                "videos_inserted": 0,
                "videos_deduped": 0,
                "passed_count": sum(item["passed_filter"] for item in sample_items),
                "needs_verification_count": sum(item["needs_verification"] for item in sample_items),
            }

        for key, supplied in (("request_id", request_id), ("crawl_id", crawl_id)):
            if supplied and bundle.get(key) and supplied != bundle[key]:
                raise CreatorRequestCorrelationError(f"{key} nhập tay không khớp JSON.")

        with self._lock:
            if not replace_existing and self.is_file_unchanged(
                effective_file_id,
                modified_time=modified_time,
                md5_checksum=md5_checksum,
                sha256_checksum=sha256,
            ):
                with self._connect() as conn:
                    existing_file = conn.execute(
                        "SELECT * FROM creator_raw_files WHERE file_id = ?",
                        (effective_file_id,),
                    ).fetchone()
                    return {
                        **(json.loads(existing_file["result_json"]) if existing_file and existing_file["result_json"] else result_meta),
                        "idempotent_skip": True,
                        "file_id": effective_file_id,
                        "file_name": file_name,
                        "sha256_checksum": sha256,
                        "request_id": existing_file["request_id"] if existing_file else request_id,
                        "crawl_id": existing_file["crawl_id"] if existing_file else crawl_id,
                        "valid_videos_count": existing_file["items_parsed"] if existing_file else 0,
                        "notes_excluded": existing_file["notes_excluded"] if existing_file else 0,
                        "videos_inserted": 0,
                        "videos_deduped": existing_file["videos_deduped"] if existing_file else 0,
                    }

            platform = bundle["platform"]
            eff_req_id = request_id or bundle.get("request_id")
            eff_crawl_id = crawl_id or bundle.get("crawl_id")
            eff_folder_id = drive_folder_id or bundle.get("drive_folder_id")
            ref_time = reference_time or bundle.get("reference_time")
            now = utc_now_iso()

            creator_ids = [c.get("creator_id") or "" for c in bundle["creators"]]
            creator_urls = [c.get("profile_url") or "" for c in bundle["creators"]]
            muse_crawl_id = bundle["schema_version"] == CREATOR_SCHEMA_VERSION

            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cleared_previous_videos = 0
                cleared_previous_files = 0
                if replace_existing:
                    eff_prof = str(target_profile_slug or "").strip()
                    if eff_prof:
                        # Replace ONLY the target Profile Page's video pool (keep other pages & creator_reup_jobs dedup history intact)
                        cleared_previous_files = int(
                            conn.execute(
                                """
                                DELETE FROM creator_raw_files
                                WHERE file_id IN (
                                    SELECT DISTINCT raw_file_id FROM creator_videos
                                    WHERE target_profile_slug = ? AND COALESCE(raw_file_id, '') != ''
                                )
                                AND file_id NOT IN (
                                    SELECT DISTINCT raw_file_id FROM creator_videos
                                    WHERE COALESCE(target_profile_slug, '') != ? AND COALESCE(raw_file_id, '') != ''
                                )
                                """,
                                (eff_prof, eff_prof),
                            ).rowcount
                            or 0
                        )
                        cleared_previous_videos = int(
                            conn.execute(
                                "DELETE FROM creator_videos WHERE target_profile_slug = ?",
                                (eff_prof,),
                            ).rowcount
                            or 0
                        )
                    else:
                        cleared_previous_videos = int(conn.execute("DELETE FROM creator_videos").rowcount or 0)
                        cleared_previous_files = int(conn.execute("DELETE FROM creator_raw_files").rowcount or 0)
                try:
                    matched_req = self._find_matching_request(
                        conn,
                        platform=platform,
                        source_format=bundle["source_format"],
                        explicit_request_id=eff_req_id,
                        explicit_crawl_id=eff_crawl_id,
                        drive_folder_id=eff_folder_id,
                        creator_ids=creator_ids,
                        creator_profile_urls=creator_urls,
                        muse_crawl_id=muse_crawl_id,
                    )
                except CreatorRequestCorrelationError:
                    if not (allow_standalone_manual and source_kind == "manual" and not request_id):
                        raise
                    # Standalone manual JSON import: allow when request_id does not exist in DB and crawl_id does not conflict
                    req_exists = bool(
                        eff_req_id
                        and conn.execute(
                            "SELECT 1 FROM creator_crawl_requests WHERE request_id = ? LIMIT 1",
                            (eff_req_id,),
                        ).fetchone()
                    )
                    crawl_conflict = bool(
                        eff_crawl_id
                        and conn.execute(
                            """
                            SELECT 1 FROM creator_crawl_requests WHERE crawl_id = ? AND request_id != ?
                            UNION ALL
                            SELECT 1 FROM creator_raw_files WHERE crawl_id = ? AND request_id != ?
                            LIMIT 1
                            """,
                            (eff_crawl_id, eff_req_id or "", eff_crawl_id, eff_req_id or ""),
                        ).fetchone()
                    )
                    if req_exists or crawl_conflict:
                        raise
                    matched_req = None

                if matched_req:
                    eff_req_id = eff_req_id or matched_req["request_id"]
                    eff_crawl_id = eff_crawl_id or matched_req["crawl_id"]
                    active_filter_overrides = matched_req["filters"] if muse_crawl_id or filter_overrides is None else filter_overrides
                    if muse_crawl_id and bundle["stats"]["target_count"] != matched_req["requested_count"]:
                        raise CreatorRequestCorrelationError("target_count trong JSON không khớp request.")
                    if muse_crawl_id and source_kind == "drive" and matched_req.get("drive_folder_id") and (
                        matched_req["drive_folder_id"] != drive_folder_id
                    ):
                        raise CreatorRequestCorrelationError("Thư mục Drive của file không khớp request.")
                    if muse_crawl_id:
                        ref_time = bundle["reference_time"]
                        prior = conn.execute(
                            "SELECT request_id, crawl_id FROM creator_raw_files WHERE file_id = ? AND request_id IS NOT NULL",
                            (effective_file_id,),
                        ).fetchone()
                        if prior and (prior["request_id"], prior["crawl_id"]) != (eff_req_id, eff_crawl_id):
                            raise CreatorRequestCorrelationError("File Drive đã liên kết với kết quả crawl khác.")
                else:
                    active_filter_overrides = (
                        filter_overrides
                        if filter_overrides is not None
                        else (bundle.get("filters_hint") or None)
                    )
                if not eff_crawl_id and source_kind == "manual":
                    eff_crawl_id = f"manual_{sha256[:12]}"
                result_meta["crawl_id"] = eff_crawl_id

                for c in bundle["creators"]:
                    conn.execute(
                        """
                        INSERT INTO creator_profiles (
                            profile_key, platform, creator_id, creator_handle, creator_name,
                            profile_url, followers_display, followers, request_id,
                            last_crawled_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(profile_key) DO UPDATE SET
                            creator_handle = COALESCE(excluded.creator_handle, creator_profiles.creator_handle),
                            creator_name = COALESCE(excluded.creator_name, creator_profiles.creator_name),
                            profile_url = excluded.profile_url,
                            followers_display = excluded.followers_display,
                            followers = excluded.followers,
                            request_id = COALESCE(excluded.request_id, creator_profiles.request_id),
                            last_crawled_at = excluded.last_crawled_at,
                            updated_at = excluded.updated_at
                        """,
                        (
                            c["profile_key"],
                            c["platform"],
                            c["creator_id"],
                            c.get("creator_handle"),
                            c.get("creator_name"),
                            c.get("profile_url") or "",
                            c.get("followers_display"),
                            c.get("followers"),
                            eff_req_id,
                            ref_time or now,
                            now,
                        ),
                    )

                videos_inserted = 0
                videos_deduped = 0
                skipped_tombstones = 0
                passed_count = 0
                needs_verification_count = 0
                qualified_keys = set()
                tomb_sets = self._load_tombstone_sets_conn(conn)

                for item in bundle["items"]:
                    evaluated = evaluate_video_filters(
                        item,
                        platform=platform,
                        filter_overrides=active_filter_overrides,
                        reference_time=ref_time,
                    )
                    evaluated["request_id"] = eff_req_id or evaluated.get("request_id")
                    evaluated["crawl_id"] = eff_crawl_id or evaluated.get("crawl_id")
                    if evaluated["passed_filter"]:
                        passed_count += 1
                    if evaluated["needs_verification"]:
                        needs_verification_count += 1

                    vkey = evaluated["video_key"]
                    sec_key = evaluated.get("secondary_video_key")
                    ckey = f"{platform}:{evaluated['creator_id']}"
                    canonical = canonicalize_video_url(
                        evaluated["video_url"],
                        platform=platform,
                        video_id=evaluated["source_video_id"],
                    )
                    alias_keys, alias_urls = self._alias_keys_for_item(
                        video_key=vkey,
                        canonical_url=canonical,
                        secondary_video_key=sec_key,
                        platform=platform,
                    )

                    if self._matches_tombstone_sets(
                        tomb_sets,
                        video_key=vkey,
                        secondary_video_key=sec_key,
                        canonical_url=canonical,
                        source_platform=platform,
                        source_video_id=str(evaluated.get("source_video_id") or ""),
                        alias_keys=alias_keys,
                        alias_urls=alias_urls,
                    ):
                        skipped_tombstones += 1
                        videos_deduped += 1
                        conn.execute(
                            "DELETE FROM creator_videos WHERE video_key = ? OR canonical_url = ?",
                            (vkey, canonical),
                        )
                        continue

                    existing_video = self._find_existing_video_conn(conn, keys=alias_keys, urls=alias_urls)
                    job_row = self._find_competing_job_conn(conn, keys=alias_keys, urls=alias_urls)

                    dedup_status = "new"
                    matched_job_id = None
                    if job_row:
                        matched_job_id = job_row["job_id"]
                        dedup_status = "duplicate_processed" if job_row["status"] == "completed" else "duplicate_in_queue"
                    elif existing_video and existing_video["dedup_status"] in ("duplicate_processed", "duplicate_in_queue", "duplicate_external"):
                        dedup_status = existing_video["dedup_status"]
                        matched_job_id = existing_video["matched_job_id"]

                    raw_item_json = json.dumps(evaluated.get("raw_item") or {}, ensure_ascii=False)
                    excl_json = json.dumps(evaluated["exclusion_reasons"], ensure_ascii=False)
                    verif_json = json.dumps(evaluated["verification_reasons"], ensure_ascii=False)
                    applied_json = json.dumps(evaluated["applied_filters"], ensure_ascii=False)

                    if existing_video:
                        videos_deduped += 1
                        merged_sec_key = sec_key or existing_video["secondary_video_key"]
                        conn.execute(
                            """
                            UPDATE creator_videos SET
                                secondary_video_key = COALESCE(?, secondary_video_key),
                                video_id_secondary = COALESCE(?, video_id_secondary),
                                creator_name = COALESCE(?, creator_name),
                                request_id = COALESCE(?, request_id),
                                crawl_id = COALESCE(?, crawl_id),
                                raw_file_id = ?,
                                title = COALESCE(?, title),
                                thumbnail = COALESCE(?, thumbnail),
                                views = ?,
                                views_display = ?,
                                effective_views = ?,
                                likes = ?,
                                likes_display = ?,
                                effective_likes = ?,
                                metrics_precision = ?,
                                comments = ?,
                                shares = ?,
                                favorites = ?,
                                duration_seconds = COALESCE(?, duration_seconds),
                                published_at = COALESCE(?, published_at),
                                published_at_display = COALESCE(?, published_at_display),
                                registry_status = ?,
                                filter_status = ?,
                                passed_filter = ?,
                                age_exception_applied = ?,
                                exclusion_reasons_json = ?,
                                needs_verification = ?,
                                verification_reasons_json = ?,
                                applied_filters_json = ?,
                                dedup_status = ?,
                                matched_job_id = COALESCE(?, matched_job_id),
                                last_seen_at = ?,
                                crawl_method = COALESCE(?, crawl_method),
                                render_order = ?,
                                grid_index = ?,
                                series_id = ?,
                                pair_id = ?,
                                episode_number = ?,
                                episode_label = ?,
                                below_floor_kept_for_series = ?,
                                raw_json = ?,
                                target_profile_slug = CASE WHEN ? != '' THEN ? ELSE COALESCE(target_profile_slug, '') END
                            WHERE video_key = ?
                            """,
                            (
                                merged_sec_key,
                                evaluated.get("video_id_secondary"),
                                evaluated.get("creator_name"),
                                evaluated.get("request_id"),
                                evaluated.get("crawl_id"),
                                effective_file_id,
                                evaluated.get("title"),
                                evaluated.get("thumbnail"),
                                evaluated.get("views"),
                                evaluated.get("views_display"),
                                evaluated.get("effective_views"),
                                evaluated.get("likes"),
                                evaluated.get("likes_display"),
                                evaluated.get("effective_likes"),
                                evaluated.get("metrics_precision") or "exact",
                                evaluated.get("comments"),
                                evaluated.get("shares"),
                                evaluated.get("favorites"),
                                evaluated.get("duration_seconds"),
                                evaluated.get("published_at"),
                                evaluated.get("published_at_display"),
                                evaluated.get("registry_status") or "unknown",
                                evaluated["filter_status"],
                                1 if evaluated["passed_filter"] else 0,
                                1 if evaluated["age_exception_applied"] else 0,
                                excl_json,
                                1 if evaluated["needs_verification"] else 0,
                                verif_json,
                                applied_json,
                                dedup_status,
                                matched_job_id,
                                now,
                                evaluated.get("crawl_method"),
                                evaluated.get("render_order"),
                                evaluated.get("grid_index"),
                                evaluated.get("series_id"),
                                evaluated.get("pair_id"),
                                evaluated.get("episode_number"),
                                evaluated.get("episode_label"),
                                1 if evaluated.get("below_floor_kept_for_series") else 0,
                                raw_item_json,
                                clean_target_profile,
                                clean_target_profile,
                                existing_video["video_key"],
                            ),
                        )
                    else:
                        videos_inserted += 1
                        conn.execute(
                            """
                            INSERT INTO creator_videos (
                                video_key, source_platform, source_video_id, video_id_secondary, secondary_video_key,
                                creator_key, creator_id, creator_name, request_id, crawl_id, raw_file_id,
                                video_url, canonical_url, content_type, title, thumbnail,
                                views, views_display, effective_views, likes, likes_display, effective_likes,
                                metrics_precision, comments, shares, favorites, duration_seconds,
                                published_at, published_at_display, registry_status,
                                filter_status, passed_filter, age_exception_applied,
                                exclusion_reasons_json, needs_verification, verification_reasons_json,
                                applied_filters_json, rights_status, rights_note, rights_updated_at,
                                dedup_status, matched_job_id, first_seen_at, last_seen_at,
                                crawl_method, render_order, grid_index, series_id, pair_id,
                                episode_number, episode_label, below_floor_kept_for_series,
                                raw_json, target_profile_slug
                            ) VALUES (
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'video', ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, 'pending_review', '', NULL,
                                ?, ?, ?, ?,
                                ?, ?, ?, ?, ?, ?, ?, ?,
                                ?, ?
                            )
                            """,
                            (
                                vkey,
                                platform,
                                evaluated["source_video_id"],
                                evaluated.get("video_id_secondary"),
                                sec_key,
                                ckey,
                                evaluated["creator_id"],
                                evaluated.get("creator_name"),
                                evaluated.get("request_id"),
                                evaluated.get("crawl_id"),
                                effective_file_id,
                                evaluated["video_url"],
                                canonical,
                                evaluated.get("title"),
                                evaluated.get("thumbnail"),
                                evaluated.get("views"),
                                evaluated.get("views_display"),
                                evaluated.get("effective_views"),
                                evaluated.get("likes"),
                                evaluated.get("likes_display"),
                                evaluated.get("effective_likes"),
                                evaluated.get("metrics_precision") or "exact",
                                evaluated.get("comments"),
                                evaluated.get("shares"),
                                evaluated.get("favorites"),
                                evaluated.get("duration_seconds"),
                                evaluated.get("published_at"),
                                evaluated.get("published_at_display"),
                                evaluated.get("registry_status") or "unknown",
                                evaluated["filter_status"],
                                1 if evaluated["passed_filter"] else 0,
                                1 if evaluated["age_exception_applied"] else 0,
                                excl_json,
                                1 if evaluated["needs_verification"] else 0,
                                verif_json,
                                applied_json,
                                dedup_status,
                                matched_job_id,
                                now,
                                now,
                                evaluated.get("crawl_method"),
                                evaluated.get("render_order"),
                                evaluated.get("grid_index"),
                                evaluated.get("series_id"),
                                evaluated.get("pair_id"),
                                evaluated.get("episode_number"),
                                evaluated.get("episode_label"),
                                1 if evaluated.get("below_floor_kept_for_series") else 0,
                                raw_item_json,
                                clean_target_profile,
                            ),
                        )
                    resolved_key = existing_video["video_key"] if existing_video else vkey
                    if evaluated["filter_status"] == "passed":
                        qualified_keys.add(resolved_key)
                    else:
                        qualified_keys.discard(resolved_key)

                result_meta["qualified_local"] = len(qualified_keys)
                result_meta["passed_count"] = passed_count
                result_meta["needs_verification_count"] = needs_verification_count
                stop_reason = bundle.get("stop_reason")
                result_is_terminal = matched_req and stop_reason not in CREATOR_BLOCKED_STOP_REASONS
                if muse_crawl_id and matched_req and stop_reason == "target_reached":
                    result_is_terminal = len(qualified_keys) >= matched_req["requested_count"]
                    if not result_is_terminal:
                        result_meta["completion_note"] = "target_not_met_locally"
                conn.execute(
                    """
                    INSERT INTO creator_raw_files (
                        file_id, file_name, source_kind, drive_folder_id, modified_time,
                        md5_checksum, sha256_checksum, request_id, crawl_id, platform,
                        schema_version, items_parsed, notes_excluded, videos_inserted,
                        videos_deduped, status, error_message, imported_at, result_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'synced', NULL, ?, ?)
                    ON CONFLICT(file_id) DO UPDATE SET
                        file_name = excluded.file_name,
                        source_kind = excluded.source_kind,
                        drive_folder_id = excluded.drive_folder_id,
                        modified_time = excluded.modified_time,
                        md5_checksum = excluded.md5_checksum,
                        sha256_checksum = excluded.sha256_checksum,
                        request_id = excluded.request_id,
                        crawl_id = excluded.crawl_id,
                        platform = excluded.platform,
                        schema_version = excluded.schema_version,
                        items_parsed = excluded.items_parsed,
                        notes_excluded = excluded.notes_excluded,
                        videos_inserted = excluded.videos_inserted,
                        videos_deduped = excluded.videos_deduped,
                        status = 'synced',
                        error_message = NULL,
                        imported_at = excluded.imported_at,
                        result_json = excluded.result_json
                    """,
                    (
                        effective_file_id,
                        file_name,
                        source_kind,
                        eff_folder_id,
                        modified_time,
                        md5_checksum,
                        sha256,
                        eff_req_id,
                        eff_crawl_id,
                        platform,
                        bundle["schema_version"],
                        len(bundle["items"]),
                        bundle["stats"]["notes_excluded"],
                        videos_inserted,
                        videos_deduped,
                        now,
                        json.dumps(result_meta, ensure_ascii=False),
                    ),
                )

                if matched_req and bundle["source_format"] == "muse_v1":
                    conn.execute(
                        """
                        UPDATE creator_crawl_requests SET
                            status = CASE WHEN ? THEN 'synced' ELSE status END,
                            matched_file_count = (SELECT COUNT(DISTINCT sha256_checksum) FROM creator_raw_files WHERE request_id = ? AND status = 'synced'),
                            updated_at = ?
                        WHERE request_id = ?
                        """,
                        (bool(result_is_terminal), matched_req["request_id"], now, matched_req["request_id"]),
                    )

            self.reconcile_external_rendered_videos(force=True)
            return {
                **result_meta,
                "idempotent_skip": False,
                "file_id": effective_file_id,
                "file_name": file_name,
                "sha256_checksum": sha256,
                "platform": platform,
                "source_format": bundle["source_format"],
                "schema_version": bundle["schema_version"],
                "request_id": eff_req_id,
                "crawl_id": eff_crawl_id,
                "valid_videos_count": len(bundle["items"]),
                "notes_excluded": bundle["stats"]["notes_excluded"],
                "invalid_excluded": bundle["stats"]["invalid_excluded"],
                "videos_inserted": videos_inserted,
                "videos_deduped": videos_deduped,
                "skipped_tombstones": skipped_tombstones,
                "passed_count": passed_count,
                "needs_verification_count": needs_verification_count,
                "creators": bundle["creators"],
                "replaced_existing": bool(replace_existing),
                "cleared_previous_videos": cleared_previous_videos,
                "cleared_previous_files": cleared_previous_files,
            }

    def reapply_filters(
        self,
        *,
        platform: Optional[str] = None,
        request_id: Optional[str] = None,
        filter_overrides: Optional[Dict[str, Any]] = None,
        reference_time: Any = None,
        allow_standalone_manual: bool = False,
    ) -> Dict[str, Any]:
        """Re-evaluate filter verdicts on stored videos while preserving rights/dedup states."""
        with self._lock, self._connect() as conn:
            clauses = []
            params: List[Any] = []
            if platform and normalize_platform(platform):
                clauses.append("source_platform = ?")
                params.append(normalize_platform(platform))
            if request_id:
                clauses.append("request_id = ?")
                params.append(request_id)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(f"SELECT * FROM creator_videos {where_sql}", tuple(params)).fetchall()

            updated = 0
            passed = 0
            for r in rows:
                item = self._row_to_video(r)
                ev = evaluate_video_filters(
                    item,
                    platform=item["source_platform"],
                    filter_overrides=filter_overrides,
                    reference_time=reference_time,
                )
                if ev["passed_filter"]:
                    passed += 1
                conn.execute(
                    """
                    UPDATE creator_videos SET
                        filter_status = ?,
                        passed_filter = ?,
                        age_exception_applied = ?,
                        exclusion_reasons_json = ?,
                        needs_verification = ?,
                        verification_reasons_json = ?,
                        applied_filters_json = ?
                    WHERE video_key = ?
                    """,
                    (
                        ev["filter_status"],
                        1 if ev["passed_filter"] else 0,
                        1 if ev["age_exception_applied"] else 0,
                        json.dumps(ev["exclusion_reasons"], ensure_ascii=False),
                        1 if ev["needs_verification"] else 0,
                        json.dumps(ev["verification_reasons"], ensure_ascii=False),
                        json.dumps(ev["applied_filters"], ensure_ascii=False),
                        item["video_key"],
                    ),
                )
                updated += 1
            return {"updated": updated, "passed": passed}

    def _row_to_video(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        d["passed_filter"] = bool(d.get("passed_filter"))
        d["age_exception_applied"] = bool(d.get("age_exception_applied"))
        d["needs_verification"] = bool(d.get("needs_verification"))
        for src_col, dst_key, default_val in (
            ("exclusion_reasons_json", "exclusion_reasons", []),
            ("verification_reasons_json", "verification_reasons", []),
            ("applied_filters_json", "applied_filters", {}),
            ("raw_json", "raw_item", {}),
        ):
            raw_s = d.pop(src_col, None)
            try:
                d[dst_key] = json.loads(raw_s) if raw_s else default_val
            except json.JSONDecodeError:
                d[dst_key] = default_val
        raw_item = d["raw_item"]
        for key, value in normalize_item_metrics(raw_item).items():
            if key not in d:
                d[key] = value
        for key in ("metrics_source", "crawled_at"):
            d[key] = raw_item.get(key)

        for int_key in ("render_order", "grid_index", "episode_number"):
            if d.get(int_key) is None:
                d[int_key] = coerce_exact_int(raw_item.get(int_key))
        for txt_key in ("episode_label", "pair_id", "series_id", "crawl_method"):
            if not d.get(txt_key):
                raw_txt = raw_item.get(txt_key)
                clean_txt = str(raw_txt).strip() if raw_txt is not None else ""
                d[txt_key] = clean_txt.lower() if (clean_txt and txt_key == "crawl_method") else (clean_txt or None)
        d["below_floor_kept_for_series"] = bool(
            d.get("below_floor_kept_for_series") or raw_item.get("below_floor_kept_for_series") is True
        )
        d["ocr_check_required"] = bool(d.get("ocr_check_required"))
        return d

    def query_videos(
        self,
        *,
        platform: Optional[str] = None,
        creator_id: Optional[str] = None,
        request_id: Optional[str] = None,
        crawl_id: Optional[str] = None,
        profile_slug: Optional[str] = None,
        min_likes: Optional[int] = None,
        duration_bucket: Optional[str] = None,
        filter_status: Optional[str] = None,
        rights_status: Optional[str] = None,
        dedup_status: Optional[str] = None,
        search: Optional[str] = None,
        sort_by: str = "render_order_asc",
        limit: int = 200,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """Query stored creator videos with SQL filters and engagement/recency/duration sorting."""
        clauses: List[str] = []
        params: List[Any] = []
        if platform and platform != "all":
            plat = normalize_platform(platform)
            if plat:
                clauses.append("source_platform = ?")
                params.append(plat)
        if creator_id and creator_id != "all":
            clauses.append("creator_id = ?")
            params.append(str(creator_id).strip())
        if request_id and request_id != "all":
            clauses.append("request_id = ?")
            params.append(str(request_id).strip())
        if crawl_id and crawl_id != "all":
            clauses.append("crawl_id = ?")
            params.append(str(crawl_id).strip())
        pslug = str(profile_slug or "").strip()
        if pslug and pslug != "all":
            if pslug == "unassigned":
                clauses.append("COALESCE(target_profile_slug, '') = ''")
            else:
                clauses.append("target_profile_slug = ?")
                params.append(pslug)
        if min_likes is not None:
            try:
                ml_val = int(min_likes)
            except (TypeError, ValueError):
                ml_val = 0
            if ml_val > 0:
                clauses.append("(COALESCE(effective_likes, likes, 0) >= ? OR COALESCE(below_floor_kept_for_series, 0) = 1)")
                params.append(ml_val)
        dbuck = str(duration_bucket or "").strip().lower()
        if dbuck == "short":
            clauses.append("duration_seconds IS NOT NULL AND duration_seconds <= 60")
        elif dbuck == "medium":
            clauses.append("duration_seconds IS NOT NULL AND duration_seconds > 60 AND duration_seconds <= 120")
        elif dbuck == "long":
            clauses.append("duration_seconds IS NOT NULL AND duration_seconds > 120")
        if rights_status and rights_status != "all":
            clauses.append("rights_status = ?")
            params.append(rights_status)
        if dedup_status and dedup_status != "all":
            clauses.append("dedup_status = ?")
            params.append(dedup_status)
        if search:
            q = f"%{str(search).strip().lower()}%"
            clauses.append("(LOWER(COALESCE(title, '')) LIKE ? OR LOWER(COALESCE(creator_name, '')) LIKE ? OR LOWER(source_video_id) LIKE ?)")
            params.extend([q, q, q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM creator_videos {where_sql}", tuple(params)).fetchall()

        videos = [self._row_to_video(r) for r in rows]
        ordered = sort_and_filter_videos(
            videos,
            sort_by=sort_by,
            filter_status=filter_status if filter_status and filter_status != "all" else None,
        )
        start = max(0, int(offset or 0))
        lim = max(1, min(int(limit or 200), 2000))
        return ordered[start : start + lim]

    def query_videos_paged(
        self,
        *,
        platform: Optional[str] = None,
        creator_id: Optional[str] = None,
        request_id: Optional[str] = None,
        crawl_id: Optional[str] = None,
        profile_slug: Optional[str] = None,
        min_likes: Optional[int] = None,
        duration_bucket: Optional[str] = None,
        filter_status: Optional[str] = None,
        rights_status: Optional[str] = None,
        dedup_status: Optional[str] = None,
        search: Optional[str] = None,
        sort_by: str = "render_order_asc",
        page: int = 1,
        page_size: int = 24,
    ) -> Dict[str, Any]:
        """Return paginated creator videos alongside total count for clean UI paging."""
        all_items = self.query_videos(
            platform=platform,
            creator_id=creator_id,
            request_id=request_id,
            crawl_id=crawl_id,
            profile_slug=profile_slug,
            min_likes=min_likes,
            duration_bucket=duration_bucket,
            filter_status=filter_status,
            rights_status=rights_status,
            dedup_status=dedup_status,
            search=search,
            sort_by=sort_by,
            limit=2000,
            offset=0,
        )
        total = len(all_items)
        ps = max(1, min(int(page_size or 24), 200))
        total_pages = max(1, (total + ps - 1) // ps)
        cur_page = max(1, min(int(page or 1), total_pages))
        start = (cur_page - 1) * ps
        return {
            "videos": all_items[start : start + ps],
            "total": total,
            "page": cur_page,
            "page_size": ps,
            "total_pages": total_pages,
        }

    def list_facets(self) -> Dict[str, Any]:
        """Return distinct crawl runs, profiles, and creators for Warehouse filtering."""
        with self._lock, self._connect() as conn:
            run_rows = conn.execute(
                """
                SELECT
                    COALESCE(NULLIF(crawl_id, ''), request_id, 'legacy') AS run_key,
                    MAX(crawl_id) AS crawl_id,
                    MAX(source_platform) AS platform,
                    MAX(creator_name) AS creator_name,
                    MAX(creator_id) AS creator_id,
                    MAX(COALESCE(target_profile_slug, '')) AS target_profile_slug,
                    MAX(last_seen_at) AS latest_at,
                    COUNT(*) AS video_count,
                    SUM(CASE WHEN rights_status = 'approved_for_reup' THEN 1 ELSE 0 END) AS approved_count
                FROM creator_videos
                GROUP BY run_key
                ORDER BY latest_at DESC
                LIMIT 50
                """
            ).fetchall()
            creator_rows = conn.execute(
                """
                SELECT
                    creator_id,
                    MAX(creator_name) AS creator_name,
                    MAX(source_platform) AS platform,
                    COUNT(*) AS video_count
                FROM creator_videos
                WHERE COALESCE(creator_id, '') != ''
                GROUP BY creator_id
                ORDER BY video_count DESC, creator_name ASC
                LIMIT 100
                """
            ).fetchall()
            profile_rows = conn.execute(
                """
                SELECT
                    COALESCE(NULLIF(target_profile_slug, ''), 'unassigned') AS profile_slug,
                    COUNT(*) AS video_count
                FROM creator_videos
                GROUP BY profile_slug
                ORDER BY video_count DESC
                """
            ).fetchall()
        return {
            "crawl_runs": [dict(r) for r in run_rows],
            "creators": [dict(r) for r in creator_rows],
            "profiles": [dict(r) for r in profile_rows],
        }

    def assign_profile_to_crawl(self, crawl_id: str, profile_slug: str) -> int:
        """Assign or clear `target_profile_slug` across all videos belonging to a crawl run."""
        cid = str(crawl_id or "").strip()
        if not cid or cid == "all":
            return 0
        pslug = str(profile_slug or "").strip()
        if pslug in ("all", "auto", "unassigned", "__global__"):
            pslug = ""
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE creator_videos SET target_profile_slug = ? WHERE crawl_id = ? OR request_id = ?",
                (pslug, cid, cid),
            )
            return int(cur.rowcount or 0)

    def delete_crawl_run(self, crawl_id: str) -> Dict[str, int]:
        """Delete all non-queued videos in a crawl run and clean up raw file metadata."""
        cid = str(crawl_id or "").strip()
        if not cid or cid == "all":
            return {"deleted_videos": 0, "deleted_files": 0, "skipped_in_queue": 0}
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            in_queue = conn.execute(
                """
                SELECT COUNT(*) FROM creator_videos
                WHERE (crawl_id = ? OR request_id = ?) AND dedup_status = 'duplicate_in_queue'
                """,
                (cid, cid),
            ).fetchone()[0]
            cur_v = conn.execute(
                """
                DELETE FROM creator_videos
                WHERE (crawl_id = ? OR request_id = ?) AND dedup_status != 'duplicate_in_queue'
                """,
                (cid, cid),
            )
            cur_f = conn.execute(
                "DELETE FROM creator_raw_files WHERE crawl_id = ? OR request_id = ?",
                (cid, cid),
            )
            return {
                "deleted_videos": int(cur_v.rowcount or 0),
                "deleted_files": int(cur_f.rowcount or 0),
                "skipped_in_queue": int(in_queue or 0),
            }

    def update_video_rights(
        self,
        video_keys: List[str],
        *,
        rights_status: str,
        rights_note: str = "",
    ) -> Dict[str, Any]:
        status = str(rights_status or "").strip()
        if status not in RIGHTS_STATUSES:
            raise ValueError(f"rights_status không hợp lệ: {status!r}")
        clean_keys = [str(k).strip() for k in (video_keys or []) if str(k).strip()]
        if not clean_keys:
            return {"updated": 0, "rights_status": status}

        now = utc_now_iso()
        placeholders = ",".join("?" for _ in clean_keys)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"""
                UPDATE creator_videos SET
                    rights_status = ?,
                    rights_note = ?,
                    rights_updated_at = ?
                WHERE video_key IN ({placeholders})
                """,
                (status, str(rights_note or "").strip(), now, *clean_keys),
            )
            return {"updated": int(cur.rowcount or 0), "rights_status": status}

    def set_videos_ocr_check(
        self,
        video_keys: List[str],
        required: bool = True,
    ) -> Dict[str, Any]:
        """Toggle `ocr_check_required` tag on one or more Creator videos."""
        clean_keys = [str(k).strip() for k in (video_keys or []) if str(k).strip()]
        if not clean_keys:
            return {"updated": 0, "ocr_check_required": bool(required)}
        val = 1 if required else 0
        placeholders = ",".join("?" for _ in clean_keys)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE creator_videos SET ocr_check_required = ? WHERE video_key IN ({placeholders})",
                (val, *clean_keys),
            )
            return {"updated": int(cur.rowcount or 0), "ocr_check_required": bool(required)}

    def _supersede_completed_jobs_conn(
        self,
        conn: sqlite3.Connection,
        *,
        alias_keys: List[str],
        alias_urls: List[str],
        video_key: str,
        now: str,
    ) -> int:
        """Mark prior completed jobs as 'superseded' and clear duplicate_processed so a video can be re-queued."""
        key_ph = ",".join("?" for _ in alias_keys)
        url_ph = ",".join("?" for _ in alias_urls)
        cur = conn.execute(
            f"""
            UPDATE creator_reup_jobs SET
                status = 'superseded',
                updated_at = ?
            WHERE status = 'completed'
              AND (video_key IN ({key_ph}) OR secondary_video_key IN ({key_ph}) OR canonical_url IN ({url_ph}))
            """,
            (now, *alias_keys, *alias_keys, *alias_urls),
        )
        conn.execute(
            f"""
            UPDATE creator_videos SET
                dedup_status = 'new',
                matched_job_id = NULL
            WHERE (video_key = ? OR video_key IN ({key_ph}) OR canonical_url IN ({url_ph}))
              AND dedup_status = 'duplicate_processed'
            """,
            (video_key, *alias_keys, *alias_urls),
        )
        return int(cur.rowcount or 0)

    def _validate_single_video_for_production_conn(
        self,
        conn: sqlite3.Connection,
        vk: str,
        *,
        exclude_job_id: Optional[str] = None,
        force_reprocess: bool = False,
        bypass_filter: bool = False,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Validate filter=passed (unless bypassed), not needs_verification, approved rights, and local dedup."""
        row = conn.execute("SELECT * FROM creator_videos WHERE video_key = ?", (vk,)).fetchone()
        if not row:
            return None, {"video_key": vk, "reason": "video_not_found"}

        vid = self._row_to_video(row)
        alias_keys, alias_urls = self._alias_keys_for_item(
            video_key=vk,
            canonical_url=vid["canonical_url"],
            secondary_video_key=vid.get("secondary_video_key"),
            platform=vid["source_platform"],
        )
        if not force_reprocess:
            tomb_sets = self._load_tombstone_sets_conn(conn)
            if self._matches_tombstone_sets(
                tomb_sets,
                video_key=vk,
                secondary_video_key=vid.get("secondary_video_key"),
                canonical_url=vid["canonical_url"],
                source_platform=vid["source_platform"],
                source_video_id=vid["source_video_id"],
                alias_keys=alias_keys,
                alias_urls=alias_urls,
            ):
                return None, {"video_key": vk, "reason": "already_processed"}

        job_row = self._find_competing_job_conn(
            conn,
            keys=alias_keys,
            urls=alias_urls,
            exclude_job_id=exclude_job_id,
        )
        own_queue_only = (
            exclude_job_id is not None
            and vid.get("dedup_status") == "duplicate_in_queue"
            and vid.get("matched_job_id") == exclude_job_id
        )
        is_active_job = bool(job_row and job_row["status"] in ("running", "queued"))
        blocked_dedup_statuses = (
            ("duplicate_in_queue",)
            if force_reprocess
            else ("duplicate_processed", "duplicate_in_queue", "duplicate_external")
        )
        if is_active_job or (job_row and not force_reprocess) or (
            vid.get("dedup_status") in blocked_dedup_statuses
            and not own_queue_only
        ):
            reason = "already_processed"
            if is_active_job or vid.get("dedup_status") == "duplicate_in_queue":
                reason = "already_in_queue"
            return None, {
                "video_key": vk,
                "reason": reason,
                "matched_job_id": job_row["job_id"] if job_row else vid.get("matched_job_id"),
            }

        if not bypass_filter:
            if vid.get("needs_verification"):
                return None, {
                    "video_key": vk,
                    "reason": "needs_verification",
                }

            if vid.get("filter_status") != "passed" or not vid.get("passed_filter"):
                return None, {
                    "video_key": vk,
                    "reason": f"filter_not_passed:{vid.get('filter_status')}",
                }

        if vid.get("rights_status") != "approved_for_reup":
            return None, {
                "video_key": vk,
                "reason": f"rights_not_approved:{vid.get('rights_status')}",
            }

        return vid, None

    def check_videos_ready_for_production(
        self,
        video_keys: List[str],
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Read-only preflight checking filter=passed, no needs_verification, rights, and dedup."""
        clean_keys = [str(k).strip() for k in (video_keys or []) if str(k).strip()]
        ready: List[Dict[str, Any]] = []
        blocked: List[Dict[str, Any]] = []
        seen_aliases = set()

        with self._lock, self._connect() as conn:
            for vk in clean_keys:
                if vk in seen_aliases:
                    blocked.append({"video_key": vk, "reason": "duplicate_in_batch"})
                    continue
                vid, blk = self._validate_single_video_for_production_conn(conn, vk)
                if blk is not None:
                    blocked.append(blk)
                    continue
                alias_keys, alias_urls = self._alias_keys_for_item(
                    video_key=vk,
                    canonical_url=vid["canonical_url"],
                    secondary_video_key=vid.get("secondary_video_key"),
                    platform=vid["source_platform"],
                )
                if any(a in seen_aliases for a in (*alias_keys, *alias_urls)):
                    blocked.append({"video_key": vk, "reason": "duplicate_in_batch"})
                    continue
                seen_aliases.update(alias_keys)
                seen_aliases.update(alias_urls)
                ready.append(vid)

        return ready, blocked

    def claim_and_create_reup_jobs(
        self,
        video_keys: List[str],
        config: Optional[Dict[str, Any]] = None,
        *,
        force_reprocess: bool = False,
        bypass_filter: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Atomically validate ALL rules and insert Reup jobs inside a single BEGIN IMMEDIATE transaction.

        Never persists raw cookies or credentials in SQLite (`sanitize_job_config`).
        Protected by SQLite partial UNIQUE indexes against concurrent inserts.
        """
        clean_keys = [str(k).strip() for k in (video_keys or []) if str(k).strip()]
        if not clean_keys:
            return [], [{"video_key": "", "reason": "empty_selection"}]

        cfg_dict = sanitize_job_config(config)
        if bypass_filter:
            cfg_dict["bypass_filter"] = True
        safe_cfg_json = json.dumps(cfg_dict, ensure_ascii=False)
        now = utc_now_iso()

        if not force_reprocess:
            self.reconcile_external_rendered_videos(force=True)

        with self._lock, self._connect(manual_tx=True) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                ready_videos: List[Dict[str, Any]] = []
                blocked: List[Dict[str, Any]] = []
                seen_aliases = set()

                for vk in clean_keys:
                    if vk in seen_aliases:
                        blocked.append({"video_key": vk, "reason": "duplicate_in_batch"})
                        continue
                    vid, blk = self._validate_single_video_for_production_conn(
                        conn,
                        vk,
                        force_reprocess=force_reprocess,
                        bypass_filter=bypass_filter,
                    )
                    if blk is not None:
                        blocked.append(blk)
                        continue
                    alias_keys, alias_urls = self._alias_keys_for_item(
                        video_key=vk,
                        canonical_url=vid["canonical_url"],
                        secondary_video_key=vid.get("secondary_video_key"),
                        platform=vid["source_platform"],
                    )
                    if any(a in seen_aliases for a in (*alias_keys, *alias_urls)):
                        blocked.append({"video_key": vk, "reason": "duplicate_in_batch"})
                        continue
                    seen_aliases.update(alias_keys)
                    seen_aliases.update(alias_urls)
                    ready_videos.append(vid)

                if blocked:
                    conn.execute("ROLLBACK;")
                    return [], blocked

                if any(vid.get("render_order") is not None for vid in ready_videos):
                    ready_videos.sort(
                        key=lambda vid: (
                            1 if vid.get("render_order") is None else 0,
                            int(vid["render_order"]) if vid.get("render_order") is not None else 0,
                        )
                    )

                created_jobs: List[Dict[str, Any]] = []
                for vid in ready_videos:
                    if force_reprocess:
                        ak, au = self._alias_keys_for_item(
                            video_key=vid["video_key"],
                            canonical_url=vid["canonical_url"],
                            secondary_video_key=vid.get("secondary_video_key"),
                            platform=vid["source_platform"],
                        )
                        self._supersede_completed_jobs_conn(
                            conn,
                            alias_keys=ak,
                            alias_urls=au,
                            video_key=vid["video_key"],
                            now=now,
                        )
                    job_id = f"crjob_{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO creator_reup_jobs (
                            job_id, video_key, secondary_video_key, source_platform,
                            source_video_id, source_url, canonical_url, status,
                            config_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)
                        """,
                        (
                            job_id,
                            vid["video_key"],
                            vid.get("secondary_video_key"),
                            vid["source_platform"],
                            vid["source_video_id"],
                            vid["video_url"],
                            vid["canonical_url"],
                            safe_cfg_json,
                            now,
                            now,
                        ),
                    )
                    conn.execute(
                        """
                        UPDATE creator_videos SET
                            dedup_status = 'duplicate_in_queue',
                            matched_job_id = ?
                        WHERE video_key = ? AND dedup_status != 'duplicate_processed'
                        """,
                        (job_id, vid["video_key"]),
                    )
                    row = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
                    created_jobs.append(self._row_to_job(row))

                conn.execute("COMMIT;")
                return created_jobs, []
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK;")
                return [], [{"video_key": clean_keys[0], "reason": "already_in_queue"}]
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def create_reup_job(self, video: Dict[str, Any], config: Dict[str, Any]) -> Dict[str, Any]:
        """Backward-compatible wrapper routing single-video job creation through atomic claim."""
        jobs, blocked = self.claim_and_create_reup_jobs([video["video_key"]], config=config)
        if blocked or not jobs:
            reason = blocked[0]["reason"] if blocked else "claim_failed"
            raise ValueError(f"Không thể tạo Reup job ({reason}).")
        return jobs[0]

    def reverify_and_start_job(
        self,
        job_id: str,
        *,
        bypass_filter: Optional[bool] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        """Re-check filter/rights/dedup immediately before processing an individual queued job."""
        now = utc_now_iso()
        with self._lock, self._connect(manual_tx=True) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                job_row = conn.execute(
                    "SELECT * FROM creator_reup_jobs WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if not job_row:
                    conn.execute("ROLLBACK;")
                    return False, None, "job_not_found"
                if job_row["status"] != "queued":
                    conn.execute("ROLLBACK;")
                    return False, None, f"invalid_job_status:{job_row['status']}"

                if bypass_filter is None:
                    try:
                        job_cfg = json.loads(job_row["config_json"] or "{}")
                    except Exception:
                        job_cfg = {}
                    effective_bypass_filter = bool(job_cfg.get("bypass_filter", False))
                else:
                    effective_bypass_filter = bool(bypass_filter)

                vk = job_row["video_key"]
                vid, blk = self._validate_single_video_for_production_conn(
                    conn,
                    vk,
                    exclude_job_id=job_id,
                    bypass_filter=effective_bypass_filter,
                )
                if blk is not None:
                    reason = blk["reason"]
                    conn.execute(
                        """
                        UPDATE creator_reup_jobs SET
                            status = 'cancelled',
                            error_message = ?,
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (f"Pre-run re-validation blocked: {reason}", now, job_id),
                    )
                    conn.execute(
                        """
                        UPDATE creator_videos SET
                            dedup_status = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN 'new' ELSE dedup_status END,
                            matched_job_id = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN NULL ELSE matched_job_id END
                        WHERE video_key = ?
                        """,
                        (job_id, job_id, vk),
                    )
                    conn.execute("COMMIT;")
                    return False, None, reason

                conn.execute(
                    "UPDATE creator_reup_jobs SET status = 'running', updated_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
                updated_job = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
                conn.execute("COMMIT;")
                return True, self._row_to_job(updated_job), ""
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def update_reup_job_stage(
        self,
        job_id: str,
        *,
        job_stage: str,
        work_dir: Optional[str] = None,
        source_local_path: Optional[str] = None,
        worker_id: Optional[str] = None,
        progress_percent: Optional[int] = None,
        progress_message: Optional[str] = None,
        log_path: Optional[str] = None,
        studio_job_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Update execution stage (`downloading`/`waiting_ocr_review`/`processing`/`downloaded`) and per-job progress."""
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE creator_reup_jobs SET
                    job_stage = ?,
                    work_dir = COALESCE(?, work_dir),
                    source_local_path = COALESCE(?, source_local_path),
                    worker_id = COALESCE(?, worker_id),
                    progress_percent = COALESCE(?, progress_percent),
                    progress_message = COALESCE(?, progress_message),
                    log_path = COALESCE(?, log_path),
                    studio_job_id = COALESCE(?, studio_job_id),
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    job_stage,
                    work_dir,
                    source_local_path,
                    worker_id,
                    progress_percent,
                    progress_message,
                    log_path,
                    studio_job_id,
                    now,
                    job_id,
                ),
            )
            updated = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(updated) if updated else None

    def claim_next_queued_job(self, worker_id: str) -> Optional[Dict[str, Any]]:
        """Atomically claim the oldest queued/retry_pending approved job for a parallel worker."""
        now = utc_now_iso()
        with self._lock, self._connect(manual_tx=True) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                rows = conn.execute(
                    """
                    SELECT * FROM creator_reup_jobs
                    WHERE status = 'queued'
                    ORDER BY created_at ASC, rowid ASC
                    LIMIT 25
                    """
                ).fetchall()
                for job_row in rows:
                    jid = job_row["job_id"]
                    vk = job_row["video_key"]
                    _, blk = self._validate_single_video_for_production_conn(conn, vk, exclude_job_id=jid)
                    if blk is not None:
                        conn.execute(
                            """
                            UPDATE creator_reup_jobs SET
                                status = 'cancelled',
                                error_message = ?,
                                updated_at = ?
                            WHERE job_id = ?
                            """,
                            (f"Pre-run re-validation blocked: {blk['reason']}", now, jid),
                        )
                        conn.execute(
                            """
                            UPDATE creator_videos SET
                                dedup_status = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN 'new' ELSE dedup_status END,
                                matched_job_id = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN NULL ELSE matched_job_id END
                            WHERE video_key = ?
                            """,
                            (jid, jid, vk),
                        )
                        continue

                    next_stage = "processing" if job_row["source_local_path"] else "downloading"
                    conn.execute(
                        """
                        UPDATE creator_reup_jobs SET
                            status = 'running',
                            job_stage = ?,
                            worker_id = ?,
                            progress_percent = CASE WHEN progress_percent > 5 THEN progress_percent ELSE 5 END,
                            updated_at = ?
                        WHERE job_id = ? AND status = 'queued'
                        """,
                        (next_stage, worker_id, now, jid),
                    )
                    claimed = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (jid,)).fetchone()
                    conn.execute("COMMIT;")
                    return self._row_to_job(claimed) if claimed else None
                conn.execute("COMMIT;")
                return None
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def retry_failed_reup_jobs(
        self,
        job_ids: Optional[List[str]] = None,
        *,
        config: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
        """Re-queue failed/interrupted jobs in-place (`retry_pending` -> `queued`) without touching completed jobs."""
        now = utc_now_iso()
        safe_cfg = sanitize_job_config(config or {}) if config is not None else None
        safe_cfg_json = json.dumps(safe_cfg, ensure_ascii=False) if safe_cfg is not None else None

        requeued: List[Dict[str, Any]] = []
        blocked: List[Dict[str, Any]] = []
        with self._lock, self._connect(manual_tx=True) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                if job_ids is None:
                    target_ids = [
                        r["job_id"]
                        for r in conn.execute(
                            "SELECT job_id FROM creator_reup_jobs WHERE status IN ('failed', 'interrupted') ORDER BY created_at ASC"
                        ).fetchall()
                    ]
                else:
                    target_ids = [str(j).strip() for j in job_ids if str(j).strip()]

                for jid in target_ids:
                    job_row = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (jid,)).fetchone()
                    if not job_row:
                        blocked.append({"job_id": jid, "reason": "job_not_found"})
                        continue
                    if job_row["status"] not in ("failed", "cancelled", "interrupted"):
                        blocked.append({"job_id": jid, "reason": f"invalid_retry_status:{job_row['status']}"})
                        continue
                    vk = job_row["video_key"]
                    _, blk = self._validate_single_video_for_production_conn(conn, vk, exclude_job_id=jid)
                    if blk is not None:
                        blocked.append({"job_id": jid, "video_key": vk, "reason": blk["reason"]})
                        continue

                    conn.execute(
                        """
                        UPDATE creator_reup_jobs SET
                            status = 'queued',
                            job_stage = 'retry_pending',
                            worker_id = NULL,
                            progress_percent = 0,
                            progress_message = 'Đang chờ worker thử lại...',
                            config_json = COALESCE(?, config_json),
                            error_message = NULL,
                            updated_at = ?
                        WHERE job_id = ?
                        """,
                        (safe_cfg_json, now, jid),
                    )
                    conn.execute(
                        """
                        UPDATE creator_videos SET
                            dedup_status = 'duplicate_in_queue',
                            matched_job_id = ?
                        WHERE video_key = ? AND dedup_status != 'duplicate_processed'
                        """,
                        (jid, vk),
                    )
                    updated = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (jid,)).fetchone()
                    if updated:
                        requeued.append(self._row_to_job(updated))
                conn.execute("COMMIT;")
                return requeued, blocked
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK;")
                return [], [{"job_id": "batch", "reason": "already_in_queue"}]
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def requeue_interrupted_jobs(self) -> int:
        """On App startup, requeue any interrupted/running jobs back to `queued` (`retry_pending`) so queue persists across restarts."""
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id, video_key FROM creator_reup_jobs WHERE status IN ('running', 'interrupted')"
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                """
                UPDATE creator_reup_jobs SET
                    status = 'queued',
                    job_stage = 'retry_pending',
                    worker_id = NULL,
                    error_message = NULL,
                    progress_message = 'Khôi phục hàng đợi sau khi khởi động lại App',
                    updated_at = ?
                WHERE status IN ('running', 'interrupted')
                """,
                (now,),
            )
            for r in rows:
                conn.execute(
                    """
                    UPDATE creator_videos SET
                        dedup_status = 'duplicate_in_queue',
                        matched_job_id = ?
                    WHERE video_key = ? AND dedup_status != 'duplicate_processed'
                    """,
                    (r["job_id"], r["video_key"]),
                )
            return len(rows)

    def get_warehouse_summary(self) -> Dict[str, Any]:
        """Return unified warehouse & queue counts."""
        with self._lock, self._connect() as conn:
            vrow = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN rights_status != 'approved_for_reup' AND dedup_status = 'new' THEN 1 ELSE 0 END) AS pending_approval,
                    SUM(CASE WHEN rights_status = 'approved_for_reup' AND dedup_status = 'new' THEN 1 ELSE 0 END) AS approved
                FROM creator_videos
                """
            ).fetchone()
            jrow = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN status = 'queued' AND COALESCE(job_stage, '') != 'retry_pending' THEN 1 ELSE 0 END) AS queued,
                    SUM(CASE WHEN status = 'queued' AND job_stage = 'retry_pending' THEN 1 ELSE 0 END) AS retry_pending,
                    SUM(CASE WHEN status = 'running' AND job_stage = 'downloading' THEN 1 ELSE 0 END) AS downloading,
                    SUM(CASE WHEN status = 'running' AND COALESCE(job_stage, 'processing') != 'downloading' THEN 1 ELSE 0 END) AS processing,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status IN ('failed', 'interrupted') THEN 1 ELSE 0 END) AS failed
                FROM creator_reup_jobs
                """
            ).fetchone()
        return {
            "total": int((vrow["total"] if vrow else 0) or 0),
            "pending_approval": int((vrow["pending_approval"] if vrow else 0) or 0),
            "approved": int((vrow["approved"] if vrow else 0) or 0),
            "queued": int((jrow["queued"] if jrow else 0) or 0),
            "retry_pending": int((jrow["retry_pending"] if jrow else 0) or 0),
            "downloading": int((jrow["downloading"] if jrow else 0) or 0),
            "processing": int((jrow["processing"] if jrow else 0) or 0),
            "completed": int((jrow["completed"] if jrow else 0) or 0),
            "failed": int((jrow["failed"] if jrow else 0) or 0),
        }

    def update_reup_job_status(
        self,
        job_id: str,
        *,
        status: str,
        job_stage: Optional[str] = None,
        work_dir: Optional[str] = None,
        source_local_path: Optional[str] = None,
        output_filename: Optional[str] = None,
        output_path: Optional[str] = None,
        caption: Optional[str] = None,
        error_message: Optional[str] = None,
        progress_percent: Optional[int] = None,
        progress_message: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Transition a Reup job; completion requires a verified local MP4 output file."""
        now = utc_now_iso()
        target_status = str(status or "").strip().lower()
        target_error = error_message

        if target_status == "completed":
            mp4_ok, mp4_err = verify_local_mp4_output(output_path)
            if not mp4_ok:
                target_status = "failed"
                target_error = f"MP4 output verification failed: {mp4_err}"

        target_stage = job_stage or ("completed" if target_status == "completed" else ("failed" if target_status in ("failed", "cancelled", "interrupted") else None))
        completed_at = now if target_status == "completed" else None
        final_pct = 100 if target_status == "completed" else progress_percent
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            conn.execute(
                """
                UPDATE creator_reup_jobs SET
                    status = ?,
                    job_stage = COALESCE(?, job_stage),
                    work_dir = COALESCE(?, work_dir),
                    source_local_path = COALESCE(?, source_local_path),
                    worker_id = CASE WHEN ? IN ('completed', 'failed', 'cancelled', 'interrupted') THEN NULL ELSE worker_id END,
                    progress_percent = COALESCE(?, progress_percent),
                    progress_message = COALESCE(?, progress_message),
                    output_filename = COALESCE(?, output_filename),
                    output_path = COALESCE(?, output_path),
                    caption = COALESCE(?, caption),
                    error_message = ?,
                    updated_at = ?,
                    completed_at = COALESCE(?, completed_at)
                WHERE job_id = ?
                """,
                (
                    target_status,
                    target_stage,
                    work_dir,
                    source_local_path,
                    target_status,
                    final_pct,
                    progress_message,
                    output_filename,
                    output_path,
                    caption,
                    target_error,
                    now,
                    completed_at,
                    job_id,
                ),
            )
            if target_status == "completed":
                vrow = conn.execute(
                    "SELECT secondary_video_key, canonical_url, source_platform, source_video_id, target_profile_slug FROM creator_videos WHERE video_key = ?",
                    (row["video_key"],),
                ).fetchone()
                self._upsert_tombstone_conn(
                    conn,
                    video_key=row["video_key"],
                    secondary_video_key=(vrow["secondary_video_key"] if vrow else row["secondary_video_key"]),
                    canonical_url=(vrow["canonical_url"] if vrow else row["canonical_url"]),
                    source_platform=(vrow["source_platform"] if vrow else row["source_platform"]),
                    source_video_id=(vrow["source_video_id"] if vrow else row["source_video_id"]),
                    profile_slug=(vrow["target_profile_slug"] if vrow else ""),
                    reason="rendered",
                    now=now,
                )
                conn.execute("DELETE FROM creator_videos WHERE video_key = ?", (row["video_key"],))
            elif target_status in ("failed", "cancelled", "interrupted"):
                conn.execute(
                    """
                    UPDATE creator_videos SET
                        dedup_status = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN 'new' ELSE dedup_status END,
                        matched_job_id = CASE WHEN matched_job_id = ? AND dedup_status = 'duplicate_in_queue' THEN NULL ELSE matched_job_id END
                    WHERE video_key = ?
                    """,
                    (job_id, job_id, row["video_key"]),
                )
            updated = conn.execute("SELECT * FROM creator_reup_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(updated) if updated else None

    def cancel_unfinished_jobs(
        self,
        job_ids: List[str],
        *,
        status: str = "cancelled",
        reason: str = "Đã hủy hàng loạt.",
    ) -> int:
        """Finalize any queued/running jobs in a batch so none stay wedged in duplicate_in_queue."""
        clean_ids = [str(j).strip() for j in (job_ids or []) if str(j).strip()]
        if not clean_ids:
            return 0
        now = utc_now_iso()
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT job_id, video_key FROM creator_reup_jobs
                WHERE job_id IN ({placeholders}) AND status IN ('queued', 'running')
                """,
                tuple(clean_ids),
            ).fetchall()
            if not rows:
                return 0
            conn.execute(
                f"""
                UPDATE creator_reup_jobs SET
                    status = ?,
                    error_message = ?,
                    updated_at = ?
                WHERE job_id IN ({placeholders}) AND status IN ('queued', 'running')
                """,
                (status, reason, now, *clean_ids),
            )
            for r in rows:
                conn.execute(
                    """
                    UPDATE creator_videos SET
                        dedup_status = CASE
                            WHEN dedup_status = 'duplicate_in_queue' AND (matched_job_id = ? OR matched_job_id IS NULL) THEN 'new'
                            ELSE dedup_status
                        END,
                        matched_job_id = CASE
                            WHEN dedup_status = 'duplicate_in_queue' AND (matched_job_id = ? OR matched_job_id IS NULL) THEN NULL
                            ELSE matched_job_id
                        END
                    WHERE video_key = ?
                    """,
                    (r["job_id"], r["job_id"], r["video_key"]),
                )
            return len(rows)

    def unlock_and_cancel_jobs_by_video_keys(
        self,
        video_keys: Optional[List[str]] = None,
        *,
        job_ids: Optional[List[str]] = None,
        reason: str = "Đã hủy/xóa khỏi Hàng đợi Reup.",
    ) -> Dict[str, Any]:
        """Cancel queued/running creator_reup_jobs and reset dedup_status='new' when no completed job remains."""
        clean_vks = [str(v).strip() for v in (video_keys or []) if str(v).strip()]
        clean_jids = [str(j).strip() for j in (job_ids or []) if str(j).strip()]
        if not clean_vks and not clean_jids:
            return {"cancelled_jobs": 0, "unlocked_keys": []}

        now = utc_now_iso()
        cancelled_jobs = 0
        unlocked_keys: List[str] = []
        with self._lock, self._connect() as conn:
            resolved_vks = list(clean_vks)
            if clean_jids:
                ph_j = ",".join("?" for _ in clean_jids)
                for r in conn.execute(
                    f"SELECT video_key FROM creator_reup_jobs WHERE job_id IN ({ph_j})",
                    tuple(clean_jids),
                ).fetchall():
                    if r["video_key"] and r["video_key"] not in resolved_vks:
                        resolved_vks.append(r["video_key"])

            if resolved_vks:
                ph_v = ",".join("?" for _ in resolved_vks)
                cur = conn.execute(
                    f"""
                    UPDATE creator_reup_jobs SET
                        status = 'cancelled',
                        error_message = ?,
                        updated_at = ?
                    WHERE video_key IN ({ph_v}) AND status IN ('queued', 'running')
                    """,
                    (reason, now, *resolved_vks),
                )
                cancelled_jobs = int(cur.rowcount or 0)

                for vk in resolved_vks:
                    done_row = conn.execute(
                        "SELECT job_id FROM creator_reup_jobs WHERE video_key = ? AND status = 'completed' LIMIT 1",
                        (vk,),
                    ).fetchone()
                    if done_row is not None:
                        continue
                    vcur = conn.execute(
                        """
                        UPDATE creator_videos SET
                            dedup_status = 'new',
                            matched_job_id = NULL
                        WHERE video_key = ? AND dedup_status = 'duplicate_in_queue'
                        """,
                        (vk,),
                    )
                    if (vcur.rowcount or 0) > 0:
                        unlocked_keys.append(vk)
        return {"cancelled_jobs": cancelled_jobs, "unlocked_keys": unlocked_keys}

    def recover_interrupted_jobs(
        self,
        *,
        reason: str = "Tiến trình bị gián đoạn khi ứng dụng đóng/khởi động lại.",
    ) -> int:
        """Recover orphaned queued/running jobs left behind after crash or unexpected shutdown."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id FROM creator_reup_jobs WHERE status IN ('queued', 'running') AND COALESCE(job_stage, '') != 'waiting_ocr_review'"
            ).fetchall()
            orphan_ids = [r["job_id"] for r in rows]
        if not orphan_ids:
            return 0
        return self.cancel_unfinished_jobs(orphan_ids, status="interrupted", reason=reason)

    def _row_to_job(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            raw_cfg = json.loads(d.pop("config_json") or "{}")
        except json.JSONDecodeError:
            raw_cfg = {}
        d["config"] = sanitize_job_config(raw_cfg)
        return d

    def list_reup_jobs(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM creator_reup_jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            return [self._row_to_job(r) for r in rows]

    def list_raw_files(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM creator_raw_files
                WHERE status != 'ignored_non_creator'
                ORDER BY imported_at DESC LIMIT ?
                """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def reset_video_dedup_status(self, video_keys: List[str]) -> Dict[str, Any]:
        """Reset processed videos back to `new` and remove matching tombstones (skipping active queued/running jobs)."""
        clean_keys = [str(k).strip() for k in (video_keys or []) if str(k).strip()]
        if not clean_keys:
            return {"reset_count": 0, "reset_keys": [], "skipped_active": []}
        now = utc_now_iso()
        reset_keys: List[str] = []
        skipped_active: List[str] = []
        with self._lock, self._connect(manual_tx=True) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for vk in clean_keys:
                    plat_hint, sid_hint = extract_source_ref(vk)
                    row = conn.execute("SELECT * FROM creator_videos WHERE video_key = ?", (vk,)).fetchone()
                    if not row:
                        # Still remove any matching tombstone if the video row was already pruned!
                        t_clauses = ["video_key = ?", "secondary_video_key = ?"]
                        t_params: List[Any] = [vk, vk]
                        if sid_hint:
                            t_clauses.append("source_video_id = ?")
                            t_params.append(sid_hint)
                        del_cur = conn.execute(
                            f"DELETE FROM creator_rendered_tombstones WHERE {' OR '.join(t_clauses)}",
                            tuple(t_params),
                        )
                        if (del_cur.rowcount or 0) > 0:
                            reset_keys.append(vk)
                        continue
                    vid = self._row_to_video(row)
                    ak, au = self._alias_keys_for_item(
                        video_key=vk,
                        canonical_url=vid["canonical_url"],
                        secondary_video_key=vid.get("secondary_video_key"),
                        platform=vid["source_platform"],
                    )
                    comp = self._find_competing_job_conn(conn, keys=ak, urls=au)
                    if comp and comp["status"] in ("running", "queued"):
                        skipped_active.append(vk)
                        continue
                    self._supersede_completed_jobs_conn(conn, alias_keys=ak, alias_urls=au, video_key=vk, now=now)
                    t_clauses = ["video_key = ?", "secondary_video_key = ?"]
                    t_params = [vk, vk]
                    if vid.get("source_video_id"):
                        t_clauses.append("source_video_id = ?")
                        t_params.append(vid["source_video_id"])
                    if vid.get("canonical_url"):
                        t_clauses.append("canonical_url = ?")
                        t_params.append(vid["canonical_url"])
                    conn.execute(
                        f"DELETE FROM creator_rendered_tombstones WHERE {' OR '.join(t_clauses)}",
                        tuple(t_params),
                    )
                    reset_keys.append(vk)
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return {"reset_count": len(reset_keys), "reset_keys": reset_keys, "skipped_active": skipped_active}

    def archive_and_prune_rendered_videos(
        self,
        tombstones: Optional[List[Dict[str, Any]]] = None,
        *,
        delete_rows: bool = True,
        output_dir: Optional[Path] = None,
    ) -> Dict[str, int]:
        """Persist rendered/published tombstones and optionally delete matching `creator_videos` rows + queued jobs."""
        now = utc_now_iso()
        pruned_videos = 0
        cancelled_queued = 0
        tombstones_saved = 0

        target_out = self._resolve_durable_output_dir(output_dir)
        ext_refs: Dict[str, Set[str]] = {"video_keys": set(), "canonical_urls": set(), "source_ids": set()}
        if target_out is not None and target_out.is_dir():
            ext_refs = collect_durable_rendered_refs(target_out)

        with self._lock, self._connect() as conn:
            # 1. Persist incoming tombstones
            published_vks: Set[str] = set()
            published_sids: Set[str] = set()
            for item in tombstones or []:
                if not isinstance(item, dict):
                    continue
                raw_vk = str(item.get("video_key") or item.get("source_post_id") or item.get("post_url") or "").strip()
                plat, sid = extract_source_ref(raw_vk)
                vk = f"{plat}:{sid}" if (plat and sid) else (raw_vk if ":" in raw_vk and not raw_vk.startswith("http") else "")
                if not vk:
                    continue
                st = str(item.get("status") or "").strip().lower()
                sh_st = str(item.get("sheet_status") or "").strip()
                reason = "published" if (st == "published" or sh_st == "Đã đăng") else ("sheet_deleted" if sh_st == "Đã xóa" else str(item.get("reason") or "rendered"))
                self._upsert_tombstone_conn(
                    conn,
                    video_key=vk,
                    secondary_video_key=item.get("secondary_video_key"),
                    canonical_url=item.get("canonical_url") or item.get("post_url"),
                    source_platform=plat or item.get("source_platform"),
                    source_video_id=sid or item.get("source_video_id"),
                    profile_slug=item.get("profile_slug"),
                    reel_url=item.get("reel_url"),
                    published_at=item.get("published_at"),
                    reason=reason,
                    now=now,
                )
                tombstones_saved += 1
                if reason in ("published", "sheet_deleted"):
                    published_vks.add(vk)
                    if sid:
                        published_sids.add(sid)

            # 2. Persist tombstones from external durable refs (disk final/, lifecycle registry, reup_work)
            for vk in ext_refs.get("video_keys") or set():
                plat, sid = extract_source_ref(vk)
                self._upsert_tombstone_conn(
                    conn,
                    video_key=vk,
                    source_platform=plat,
                    source_video_id=sid,
                    reason="rendered",
                    now=now,
                )
                tombstones_saved += 1

            # 3. Also archive any creator_videos already flagged duplicate_processed or having completed job
            proc_rows = conn.execute(
                """
                SELECT video_key, secondary_video_key, canonical_url, source_platform, source_video_id, target_profile_slug
                FROM creator_videos
                WHERE dedup_status = 'duplicate_processed'
                   OR video_key IN (SELECT video_key FROM creator_reup_jobs WHERE status = 'completed')
                """
            ).fetchall()
            for r in proc_rows:
                self._upsert_tombstone_conn(
                    conn,
                    video_key=r["video_key"],
                    secondary_video_key=r["secondary_video_key"],
                    canonical_url=r["canonical_url"],
                    source_platform=r["source_platform"],
                    source_video_id=r["source_video_id"],
                    profile_slug=r["target_profile_slug"],
                    reason="rendered",
                    now=now,
                )
                tombstones_saved += 1

            if delete_rows:
                tomb_sets = self._load_tombstone_sets_conn(conn, output_dir=target_out)
                all_rows = conn.execute(
                    "SELECT video_key, secondary_video_key, canonical_url, source_platform, source_video_id, dedup_status FROM creator_videos"
                ).fetchall()
                to_delete: List[str] = []
                for r in all_rows:
                    if r["dedup_status"] == "duplicate_processed" or self._matches_tombstone_sets(
                        tomb_sets,
                        video_key=str(r["video_key"] or ""),
                        secondary_video_key=r["secondary_video_key"],
                        canonical_url=str(r["canonical_url"] or ""),
                        source_platform=str(r["source_platform"] or ""),
                        source_video_id=str(r["source_video_id"] or ""),
                    ):
                        to_delete.append(str(r["video_key"]))
                if to_delete:
                    ph = ",".join("?" for _ in to_delete)
                    cur = conn.execute(f"DELETE FROM creator_videos WHERE video_key IN ({ph})", tuple(to_delete))
                    pruned_videos = int(cur.rowcount or 0)

                # Cancel any queued jobs whose source video is already published/deleted on Sheet
                if published_vks or published_sids:
                    q_clauses: List[str] = []
                    q_params: List[Any] = []
                    if published_vks:
                        ph_v = ",".join("?" for _ in published_vks)
                        q_clauses.append(f"video_key IN ({ph_v})")
                        q_params.extend(published_vks)
                    if published_sids:
                        ph_s = ",".join("?" for _ in published_sids)
                        q_clauses.append(f"source_video_id IN ({ph_s})")
                        q_params.extend(published_sids)
                    cur_q = conn.execute(
                        f"""
                        UPDATE creator_reup_jobs SET
                            status = 'cancelled',
                            error_message = 'Bài đã đăng/đã xóa trên Sheet Lịch đăng.',
                            updated_at = ?
                        WHERE status = 'queued' AND ({' OR '.join(q_clauses)})
                        """,
                        (now, *q_params),
                    )
                    cancelled_queued = int(cur_q.rowcount or 0)

        return {
            "tombstones_saved": tombstones_saved,
            "pruned_videos": pruned_videos,
            "cancelled_queued": cancelled_queued,
        }

    def list_tombstones(self, limit: int = 500) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM creator_rendered_tombstones ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 5000)),),
            ).fetchall()
            return [dict(r) for r in rows]

    def _resolve_durable_output_dir(self, output_dir: Optional[Path] = None) -> Optional[Path]:
        if output_dir is not None:
            return Path(output_dir).resolve()
        if self._explicit_output_dir is not None:
            return self._explicit_output_dir
        if self._explicit_data_dir is None and not os.environ.get("PYTEST_CURRENT_TEST"):
            return (Path(self.data_dir).resolve().parent.parent / "output").resolve()
        return None

    def reconcile_external_rendered_videos(
        self,
        *,
        output_dir: Optional[Path] = None,
        force: bool = False,
    ) -> Dict[str, int]:
        """Record tombstones & prune any `creator_videos` row already rendered/backed on disk or tombstoned."""
        target_out = self._resolve_durable_output_dir(output_dir)
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_reconcile_ts) < 3.0:
            return {"updated": 0, "pruned": 0}
        self._last_reconcile_ts = now_mono

        refs: Dict[str, Set[str]] = {"video_keys": set(), "canonical_urls": set(), "source_ids": set()}
        if target_out is not None and target_out.is_dir():
            refs = collect_durable_rendered_refs(target_out)
        vkeys: Set[str] = set(refs.get("video_keys") or set())
        curls: Set[str] = set(refs.get("canonical_urls") or set())
        sids: Set[str] = set(refs.get("source_ids") or set())

        matched_rows: List[sqlite3.Row] = []
        now = utc_now_iso()
        with self._lock, self._connect() as conn:
            tomb_sets = self._load_tombstone_sets_conn(conn, output_dir=target_out)
            vkeys.update(tomb_sets.get("video_keys") or set())
            curls.update(tomb_sets.get("canonical_urls") or set())
            sids.update(tomb_sets.get("source_ids") or set())
            if not vkeys and not curls and not sids:
                return {"updated": 0, "pruned": 0}

            rows = conn.execute(
                """
                SELECT video_key, secondary_video_key, canonical_url, source_platform, source_video_id, target_profile_slug
                FROM creator_videos
                """
            ).fetchall()
            for r in rows:
                vk = str(r["video_key"] or "").strip()
                sk = str(r["secondary_video_key"] or "").strip()
                cu = str(r["canonical_url"] or "").strip()
                sp = str(r["source_platform"] or "").strip().lower()
                sid = str(r["source_video_id"] or "").strip()
                cand_key = f"{sp}:{sid}" if (sp and sid) else ""
                if (
                    (vk and vk in vkeys)
                    or (sk and sk in vkeys)
                    or (cand_key and cand_key in vkeys)
                    or (cu and cu in curls)
                    or (sid and sid in sids)
                ):
                    matched_rows.append(r)

            if matched_rows:
                for r in matched_rows:
                    self._upsert_tombstone_conn(
                        conn,
                        video_key=r["video_key"],
                        secondary_video_key=r["secondary_video_key"],
                        canonical_url=r["canonical_url"],
                        source_platform=r["source_platform"],
                        source_video_id=r["source_video_id"],
                        profile_slug=r["target_profile_slug"],
                        reason="rendered",
                        now=now,
                    )
                ph = ",".join("?" for _ in matched_rows)
                conn.execute(
                    f"DELETE FROM creator_videos WHERE video_key IN ({ph})",
                    tuple(r["video_key"] for r in matched_rows),
                )
        return {"updated": len(matched_rows), "pruned": len(matched_rows)}

    def mark_video_processed_by_source(
        self,
        *,
        video_key: str = "",
        source_url: str = "",
    ) -> int:
        """Persist tombstone & remove matching `creator_videos` row even without a linked crjob_id."""
        plat, sid = extract_source_ref(video_key or source_url)
        vkey = f"{plat}:{sid}" if (plat and sid) else str(video_key or "").strip()
        canon = canonicalize_video_url(source_url, platform=plat or None, video_id=sid or None) if (source_url or (plat and sid)) else ""
        clauses: List[str] = []
        params: List[Any] = []
        if vkey:
            clauses.append("video_key = ? OR secondary_video_key = ?")
            params.extend([vkey, vkey])
        if sid:
            clauses.append("source_video_id = ?")
            params.append(sid)
        if canon:
            clauses.append("canonical_url = ?")
            params.append(canon)
        if not vkey and not clauses:
            return 0
        with self._lock, self._connect() as conn:
            if vkey:
                self._upsert_tombstone_conn(
                    conn,
                    video_key=vkey,
                    canonical_url=canon,
                    source_platform=plat,
                    source_video_id=sid,
                    reason="rendered",
                )
            if not clauses:
                return 0
            matched = conn.execute(
                f"SELECT video_key, secondary_video_key, canonical_url, source_platform, source_video_id, target_profile_slug FROM creator_videos WHERE {' OR '.join(clauses)}",
                tuple(params),
            ).fetchall()
            for r in matched:
                self._upsert_tombstone_conn(
                    conn,
                    video_key=r["video_key"],
                    secondary_video_key=r["secondary_video_key"],
                    canonical_url=r["canonical_url"],
                    source_platform=r["source_platform"],
                    source_video_id=r["source_video_id"],
                    profile_slug=r["target_profile_slug"],
                    reason="rendered",
                )
            cur = conn.execute(
                f"DELETE FROM creator_videos WHERE {' OR '.join(clauses)}",
                tuple(params),
            )
            return int(cur.rowcount or 0)

    def get_summary(self, *, profile_slug: Optional[str] = None) -> Dict[str, Any]:
        pslug = str(profile_slug or "").strip()
        where_sql = ""
        params: List[Any] = []
        if pslug and pslug != "all":
            if pslug == "unassigned":
                where_sql = "WHERE COALESCE(target_profile_slug, '') = ''"
            else:
                where_sql = "WHERE target_profile_slug = ?"
                params.append(pslug)
        with self._lock, self._connect() as conn:
            counts = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_videos,
                    SUM(CASE WHEN filter_status = 'passed' THEN 1 ELSE 0 END) AS passed_count,
                    SUM(CASE WHEN filter_status = 'needs_verification' THEN 1 ELSE 0 END) AS needs_verification_count,
                    SUM(CASE WHEN filter_status = 'filtered_out' THEN 1 ELSE 0 END) AS filtered_out_count,
                    SUM(CASE WHEN rights_status = 'approved_for_reup' THEN 1 ELSE 0 END) AS approved_rights_count,
                    SUM(CASE WHEN dedup_status != 'new' THEN 1 ELSE 0 END) AS duplicate_count,
                    SUM(CASE WHEN dedup_status = 'new' THEN 1 ELSE 0 END) AS new_count,
                    SUM(CASE WHEN dedup_status = 'duplicate_in_queue' THEN 1 ELSE 0 END) AS in_queue_count,
                    SUM(CASE WHEN dedup_status = 'duplicate_processed' THEN 1 ELSE 0 END) AS processed_count
                FROM creator_videos
                {where_sql}
                """,
                params,
            ).fetchone()
            req_pending = conn.execute(
                "SELECT COUNT(*) AS cnt FROM creator_crawl_requests WHERE status = 'awaiting_muse'"
            ).fetchone()["cnt"]
            files_synced = conn.execute(
                "SELECT COUNT(*) AS cnt FROM creator_raw_files WHERE status = 'synced'"
            ).fetchone()["cnt"]
        return {
            "total_videos": int((counts["total_videos"] if counts else 0) or 0),
            "passed_count": int((counts["passed_count"] if counts else 0) or 0),
            "needs_verification_count": int((counts["needs_verification_count"] if counts else 0) or 0),
            "filtered_out_count": int((counts["filtered_out_count"] if counts else 0) or 0),
            "approved_rights_count": int((counts["approved_rights_count"] if counts else 0) or 0),
            "duplicate_count": int((counts["duplicate_count"] if counts else 0) or 0),
            "new_count": int((counts["new_count"] if counts else 0) or 0),
            "in_queue_count": int((counts["in_queue_count"] if counts else 0) or 0),
            "processed_count": int((counts["processed_count"] if counts else 0) or 0),
            "pending_requests": int(req_pending or 0),
            "files_synced": int(files_synced or 0),
            "last_sync_at": self.get_state("last_sync_at"),
            "last_sync_status": self.get_state("last_sync_status", "idle"),
            "last_error": self.get_state("last_error", ""),
            "drive_scope_folder_id": self.get_state("drive_scope_folder_id", ""),
            "supported_platforms": list(SUPPORTED_PLATFORMS),
        }
