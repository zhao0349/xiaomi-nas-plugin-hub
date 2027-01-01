"""Single-process SQLite sync ledger for Xiaomi Cloud Backup.

Explicitly uses `PRAGMA journal_mode=DELETE` (never WAL) to avoid the RP05
system libsqlite3 `/dev/shm` shared-memory redirection quirk.
"""

from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Collection, Iterable, Mapping
from typing import Any

from paths import drive_smb_name_key

MAX_RUNS_RETAINED = 200
DRIVE_LOCAL_RECONCILE_KEY = "__drive_local_reconcile__"
_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}\Z")
REBUILD_CONFLICT_CODES = frozenset({"REBUILD_CONFLICT", "REBUILD_TYPE_CONFLICT", "REBUILD_UNKNOWN_DIGEST"})
_REBUILD_CONFLICT_ACTIONS = ("keep_cloud", "keep_local", "keep_both")
_REBUILD_REPORT_NAME = re.compile(r"rebuild-local-only-[0-9]{8}-[0-9]{6}\.txt\Z")


def _conflict_payload(item_json: str) -> dict:
    try:
        payload = json.loads(item_json)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _conflict_actions(error_code: str, payload: dict) -> list[str]:
    default = _REBUILD_CONFLICT_ACTIONS if error_code == "REBUILD_CONFLICT" else ("keep_local",)
    explicit = payload.get("allowedActions")
    if not isinstance(explicit, list) or any(a not in _REBUILD_CONFLICT_ACTIONS for a in explicit):
        return list(default)
    return [a for a in _REBUILD_CONFLICT_ACTIONS if a in explicit]


@dataclass(frozen=True)
class RebuildLedgerScope:
    """Internal identity of a retired, validated task; never built from a client proof."""

    account_id: str
    task_type: str
    target_dir: str
    private_dir: str
    layout: str

    @property
    def source_key(self) -> str:
        # One retired snapshot per account/type/root, not one for every old task ID.
        return json.dumps((self.account_id, self.task_type, self.target_dir), ensure_ascii=False,
                          separators=(",", ":"))

    @property
    def binding(self) -> str:
        return json.dumps((self.private_dir, self.layout), ensure_ascii=False, separators=(",", ":"))


def _relative_parts(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or "\\" in path or "\x00" in path:
        raise ValueError("invalid rebuild ledger path")
    parts = tuple(path.split("/"))
    if any(not part or part in (".", "..") for part in parts):
        raise ValueError("invalid rebuild ledger path")
    return parts


def _root_path(path: Any) -> str:
    value = str(path or "")
    if not value.startswith("/"):
        raise ValueError("rebuild task root was not normalized")
    _relative_parts(value[1:])
    return value


def rebuild_scope(task: dict[str, Any]) -> RebuildLedgerScope:
    """Bind evidence to saved task roots, content selection and output layout.

    Caller supplies the service's validated task (not an untrusted request or
    the local directory's contents). Names, schedules and speed limits are not
    output settings. Defaults agree with save_task for pre-existing tasks.
    """
    account_id = str(task.get("accountId") or "")
    task_type = str(task.get("taskType") or "gallery")
    if not account_id:
        raise ValueError("rebuild task has no account")
    defaults: dict[str, dict[str, Any]] = {
        "gallery": {"selectedAlbumIds": [], "selectedSharedAlbumIds": [],
                    "dirPreset": "album_flat", "mediaFilter": "all", "xmpSidecar": False,
                    "exifBackfillJpeg": False, "includePrivateAlbum": False},
        "recorder": {"selectedCategories": [], "dirPreset": "category_ym",
                     "metadataSidecar": False, "audioTagBackfillMp3": False},
        "drive": {"driveScope": "all", "selectedDriveFolderIds": [],
                  "includeDriveRootFiles": True, "driveSyncMode": "smart"},
        "note": {"includeTodo": True, "noteArchiveHistory": True, "includePrivateNotes": False},
        "contact": {"contactSnapshotRetention": 0},
        "sms": {"smsIncludeLocked": True, "smsExportMarkdown": True,
                "smsExportCsv": True, "smsLookupContacts": True},
        "calllog": {"calllogExportCsv": True, "calllogLookupContacts": True},
    }
    if task_type not in defaults:
        raise ValueError("unsupported rebuild task type")
    layout: dict[str, Any] = {}
    for name, default in defaults[task_type].items():
        value = task.get(name, default)
        if isinstance(default, list):
            if not isinstance(value, list):
                raise ValueError("invalid rebuild task selection")
            value = sorted({str(part) for part in value})
        elif type(value) is not type(default):
            raise ValueError("invalid rebuild task layout")
        layout[name] = value
    if task_type == "drive" and layout["driveScope"] == "all":
        layout["selectedDriveFolderIds"] = []
        layout["includeDriveRootFiles"] = True
    target_dir = _root_path(task.get("targetDir"))
    private_dir = (_root_path(task.get("privateEffectivePath"))
                   if layout.get("includePrivateAlbum") or layout.get("includePrivateNotes") else "")
    return RebuildLedgerScope(account_id, task_type, target_dir, private_dir,
                              json.dumps(layout, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _rebuild_row_rel(scope: RebuildLedgerScope, album_id: str, path: str,
                     logical_root: str) -> str | None:
    """Translate only rows actually belonging to the selected task root.

    Legacy absolute private paths can outlive a destination change. Never turn
    those into evidence for the new private directory or the main directory.
    """
    private = ((scope.task_type == "gallery" and album_id == "1000")
               or (scope.task_type == "note" and album_id == "2"))
    if private:
        if not scope.private_dir or logical_root != scope.private_dir or not path.startswith(logical_root + "/"):
            return None
        path = path[len(logical_root) + 1:]
    elif logical_root != scope.target_dir or path.startswith("/"):
        return None
    try:
        _relative_parts(path)
    except ValueError:
        return None
    if not private and scope.private_dir.startswith(scope.target_dir + "/"):
        # Rows outside their current root (e.g. from a legacy overlapping task)
        # cannot become evidence for that private subtree.
        prefix = scope.private_dir[len(scope.target_dir) + 1:]
        rel_keys = tuple(drive_smb_name_key(p) for p in path.split("/"))
        private_keys = tuple(drive_smb_name_key(p) for p in prefix.split("/"))
        if rel_keys[:len(private_keys)] == private_keys:
            return None
    return path


class AccountLedger:
    """Thread-safe SQLite ledger storing sync cursors, synced items, failures, and run history."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=10.0)
        self._conn.row_factory = sqlite3.Row
        try:
            if os.name == "posix":
                os.chmod(self.db_path, 0o600)
        except OSError:
            pass
        try:
            self._init_schema()
        except BaseException:
            self._conn.close()
            raise

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("PRAGMA journal_mode=DELETE;")
            cur.execute("PRAGMA synchronous=NORMAL;")
            cur.execute("PRAGMA busy_timeout=5000;")
            cur.executescript(
                """
                CREATE TABLE IF NOT EXISTS task_cursors (
                    task_id TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    sync_tag TEXT NOT NULL DEFAULT '0',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (task_id, album_id)
                );
                CREATE TABLE IF NOT EXISTS synced_items (
                    task_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    is_shared INTEGER NOT NULL DEFAULT 0,
                    file_name TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    rel_path_key TEXT NOT NULL DEFAULT '',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha1 TEXT NOT NULL DEFAULT '',
                    disk_sha1 TEXT NOT NULL DEFAULT '',
                    media_type TEXT NOT NULL DEFAULT '',
                    mime_type TEXT NOT NULL DEFAULT '',
                    date_taken_ms INTEGER NOT NULL DEFAULT 0,
                    cloud_deleted INTEGER NOT NULL DEFAULT 0,
                    synced_at INTEGER NOT NULL,
                    PRIMARY KEY (task_id, item_id)
                );
                CREATE TABLE IF NOT EXISTS verify_probe_cursors (
                    task_id TEXT PRIMARY KEY,
                    last_item_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS verify_reports (
                    task_id TEXT PRIMARY KEY,
                    mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    checked_at INTEGER NOT NULL,
                    total_checked INTEGER NOT NULL DEFAULT 0,
                    ok_count INTEGER NOT NULL DEFAULT 0,
                    missing_count INTEGER NOT NULL DEFAULT 0,
                    mismatch_count INTEGER NOT NULL DEFAULT 0,
                    suspected_corrupted_count INTEGER NOT NULL DEFAULT 0,
                    unreadable_count INTEGER NOT NULL DEFAULT 0,
                    pruned_deleted_count INTEGER NOT NULL DEFAULT 0,
                    truncated INTEGER NOT NULL DEFAULT 0,
                    items_json TEXT NOT NULL DEFAULT '[]'
                );
                CREATE TABLE IF NOT EXISTS failed_items (
                    task_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    is_shared INTEGER NOT NULL DEFAULT 0,
                    file_name TEXT NOT NULL,
                    error_code TEXT NOT NULL,
                    error_message TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    item_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (task_id, item_id)
                );
                CREATE TABLE IF NOT EXISTS sync_runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    task_name TEXT NOT NULL,
                    trigger_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER,
                    downloaded_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    bytes_transferred INTEGER NOT NULL DEFAULT 0,
                    message TEXT NOT NULL DEFAULT '',
                    local_only_report TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS drive_path_segments (
                    task_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    base_key TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    PRIMARY KEY (task_id, parent_id, node_id, base_key)
                );
                CREATE TABLE IF NOT EXISTS drive_nodes (
                    task_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'normal',
                    privacy_status TEXT NOT NULL DEFAULT 'NORMAL',
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha1 TEXT NOT NULL DEFAULT '',
                    create_time_ms INTEGER NOT NULL DEFAULT 0,
                    modify_time_ms INTEGER NOT NULL DEFAULT 0,
                    revision TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (task_id, node_id)
                );
                CREATE TABLE IF NOT EXISTS rebuild_receipts (task_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS rebuild_choices (
                    task_id TEXT NOT NULL, item_id TEXT NOT NULL, action TEXT NOT NULL,
                    original TEXT NOT NULL, path_key TEXT NOT NULL, actual TEXT NOT NULL, actual_key TEXT NOT NULL,
                    cloud_sha1 TEXT NOT NULL, PRIMARY KEY(task_id, item_id)
                );
                CREATE INDEX IF NOT EXISTS rebuild_choices_paths ON rebuild_choices(task_id, path_key);
                CREATE INDEX IF NOT EXISTS rebuild_choices_actual ON rebuild_choices(task_id, actual_key);
                CREATE TABLE IF NOT EXISTS rebuild_sources (
                    source_key TEXT PRIMARY KEY,
                    binding TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rebuild_source_items (
                    source_key TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    album_id TEXT NOT NULL,
                    is_shared INTEGER NOT NULL,
                    file_name TEXT NOT NULL,
                    rel_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha1 TEXT NOT NULL,
                    disk_sha1 TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    date_taken_ms INTEGER NOT NULL,
                    PRIMARY KEY (source_key, item_id)
                );
                CREATE TABLE IF NOT EXISTS rebuild_source_drive_segments (
                    source_key TEXT NOT NULL,
                    parent_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    base_key TEXT NOT NULL,
                    segment TEXT NOT NULL,
                    PRIMARY KEY (source_key, parent_id, node_id, base_key)
                );
                CREATE TABLE IF NOT EXISTS sms_thread_cache (
                    task_id TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    messages_json TEXT NOT NULL DEFAULT '',
                    published INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (task_id, thread_id)
                );
                """
            )
            cols = {str(r[1]) for r in cur.execute("PRAGMA table_info(synced_items)").fetchall()}
            if "disk_sha1" not in cols:
                cur.execute("ALTER TABLE synced_items ADD COLUMN disk_sha1 TEXT NOT NULL DEFAULT ''")
            if "media_type" not in cols:
                cur.execute("ALTER TABLE synced_items ADD COLUMN media_type TEXT NOT NULL DEFAULT ''")
            if "mime_type" not in cols:
                cur.execute("ALTER TABLE synced_items ADD COLUMN mime_type TEXT NOT NULL DEFAULT ''")
            if "cloud_deleted" not in cols:
                cur.execute("ALTER TABLE synced_items ADD COLUMN cloud_deleted INTEGER NOT NULL DEFAULT 0")
            if "rel_path_key" not in cols:
                if self._conn.in_transaction:
                    self._conn.commit()
                cur.execute("BEGIN IMMEDIATE")
                try:
                    cur.execute("ALTER TABLE synced_items ADD COLUMN rel_path_key TEXT NOT NULL DEFAULT ''")
                    missing_keys = cur.execute(
                        "SELECT task_id, item_id, rel_path FROM synced_items WHERE rel_path_key = '' AND rel_path != ''"
                    ).fetchall()
                    if missing_keys:
                        cur.executemany(
                            "UPDATE synced_items SET rel_path_key = ? WHERE task_id = ? AND item_id = ?",
                            (
                                (self._choice_path_key(str(r[2] or "")), str(r[0]), str(r[1]))
                                for r in missing_keys
                            ),
                        )
                    self._conn.commit()
                except BaseException:
                    if self._conn.in_transaction:
                        self._conn.rollback()
                    raise
            vcols = {str(r[1]) for r in cur.execute("PRAGMA table_info(verify_reports)").fetchall()}
            if "pruned_deleted_count" not in vcols:
                cur.execute("ALTER TABLE verify_reports ADD COLUMN pruned_deleted_count INTEGER NOT NULL DEFAULT 0")
            rcols = {str(r[1]) for r in cur.execute("PRAGMA table_info(sync_runs)").fetchall()}
            if "local_only_report" not in rcols:
                cur.execute("ALTER TABLE sync_runs ADD COLUMN local_only_report TEXT NOT NULL DEFAULT ''")
            user_version = int(cur.execute("PRAGMA user_version").fetchone()[0] or 0)
            if user_version < 1:
                cur.execute(
                    """
                    UPDATE drive_nodes
                    SET parent_id = CASE
                        WHEN TRIM(parent_id, ' ' || char(9) || char(10) || char(13)) = '' THEN '0'
                        ELSE TRIM(parent_id, ' ' || char(9) || char(10) || char(13))
                    END
                    WHERE parent_id != TRIM(parent_id, ' ' || char(9) || char(10) || char(13))
                       OR parent_id = ''
                    """
                )
                cur.execute("PRAGMA user_version = 1")
            if user_version < 2:
                seg_rows = cur.execute(
                    "SELECT s.task_id, s.rel_path FROM synced_items s "
                    "WHERE EXISTS (SELECT 1 FROM drive_path_segments d WHERE d.task_id = s.task_id)"
                ).fetchall()
                paths_by_task: dict[str, list[tuple[str, ...]]] = collections.defaultdict(list)
                for row in seg_rows:
                    rel = str(row[1] or "")
                    if rel:
                        paths_by_task[str(row[0])].append(
                            tuple(drive_smb_name_key(part) for part in rel.split("/"))
                        )
                for tid, keys in paths_by_task.items():
                    counts = collections.Counter(keys)
                    dir_keys = {key[:depth] for key in counts for depth in range(1, len(key))}
                    if any(c > 1 for c in counts.values()) or bool(counts.keys() & dir_keys):
                        self._mark_drive_local_reconcile_locked(tid)
                cur.execute("PRAGMA user_version = 2")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_synced_items_item_id ON synced_items(item_id)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_synced_items_task_rel_path_key ON synced_items(task_id, rel_path_key)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_drive_nodes_task_parent ON drive_nodes(task_id, parent_id)"
            )
            self._conn.commit()
        try:
            if os.name == "posix":
                os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def get_cursor(self, task_id: str, album_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT sync_tag FROM task_cursors WHERE task_id = ? AND album_id = ?",
                (task_id, str(album_id)),
            ).fetchone()
            return str(row["sync_tag"]) if row else "0"

    def set_cursor(self, task_id: str, album_id: str, sync_tag: str) -> None:
        with self._lock, self._conn:
            self._set_cursor_locked(task_id, album_id, sync_tag)

    def _set_cursor_locked(self, task_id: str, album_id: str, sync_tag: str) -> None:
        self._conn.execute(
            """
            INSERT INTO task_cursors (task_id, album_id, sync_tag, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(task_id, album_id) DO UPDATE SET sync_tag = excluded.sync_tag, updated_at = excluded.updated_at
            """,
            (task_id, str(album_id), str(sync_tag), int(time.time())),
        )

    def reset_task_cursors(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM task_cursors WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def reset_album_cursors(self, task_id: str, album_ids: Iterable[str]) -> int:
        ids = sorted({str(a or "").strip() for a in album_ids if str(a or "").strip()})
        if not ids:
            return 0
        removed = 0
        with self._lock, self._conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM task_cursors WHERE task_id = ? AND album_id IN ({placeholders})",
                    [task_id, *chunk],
                )
                removed += int(cur.rowcount or 0)
        return removed

    def _mark_drive_local_reconcile_locked(self, task_id: str) -> str:
        row = self._conn.execute(
            "SELECT sync_tag FROM task_cursors WHERE task_id = ? AND album_id = ?",
            (task_id, DRIVE_LOCAL_RECONCILE_KEY),
        ).fetchone()
        cur_val = int(row["sync_tag"]) if (row and str(row["sync_tag"]).isdigit()) else 0
        next_val = str(cur_val + 1)
        self._set_cursor_locked(task_id, DRIVE_LOCAL_RECONCILE_KEY, next_val)
        return next_val

    def get_drive_local_reconcile_token(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT sync_tag FROM task_cursors WHERE task_id = ? AND album_id = ?",
                (task_id, DRIVE_LOCAL_RECONCILE_KEY),
            ).fetchone()
            val = str(row["sync_tag"]) if row else ""
            return "" if val in ("", "0") else val

    def mark_drive_local_reconcile(self, task_id: str) -> str:
        with self._lock, self._conn:
            return self._mark_drive_local_reconcile_locked(task_id)

    def consume_drive_local_reconcile(self, task_id: str, token: str) -> None:
        if not token:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM task_cursors WHERE task_id = ? AND album_id = ? AND sync_tag = ?",
                (task_id, DRIVE_LOCAL_RECONCILE_KEY, str(token)),
            )

    def is_item_synced(self, task_id: str, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM synced_items WHERE task_id = ? AND item_id = ?",
                (task_id, str(item_id)),
            ).fetchone()
            return row is not None

    def count_synced(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM synced_items WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def find_known_disk_sha1s(self, item_id: str) -> set[str]:
        """Return known cloud & on-disk SHA-1 hashes for an item across all tasks of this account."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT sha1, disk_sha1 FROM synced_items WHERE item_id = ?",
                (str(item_id),),
            ).fetchall()
        out: set[str] = set()
        for r in rows:
            for col in ("sha1", "disk_sha1"):
                val = str(r[col] or "").strip().lower()
                if val:
                    out.add(val)
        return out

    def record_synced_item(
        self,
        *,
        task_id: str,
        item_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        rel_path: str,
        size_bytes: int,
        sha1: str,
        disk_sha1: str = "",
        media_type: str = "",
        mime_type: str = "",
        date_taken_ms: int,
        pending_sidecar: str = "",
    ) -> None:
        with self._lock, self._conn:
            if self._is_rebuild_conflict_pending_locked(task_id, item_id):
                raise ValueError("unresolved rebuild conflict cannot be recorded as synced")
            self._record_synced_item_locked(task_id=task_id, item_id=item_id, album_id=album_id,
                is_shared=is_shared, file_name=file_name, rel_path=rel_path, size_bytes=size_bytes,
                sha1=sha1, disk_sha1=disk_sha1, media_type=media_type, mime_type=mime_type,
                date_taken_ms=date_taken_ms)
            self._finish_synced_item_failed_locked(task_id, item_id, pending_sidecar)

    def _finish_synced_item_failed_locked(self, task_id: str, item_id: str, pending_sidecar: str) -> None:
        if pending_sidecar:
            # A retried primary is durable evidence even if its companion fails or the worker stops.
            self._conn.execute(
                """UPDATE failed_items SET file_name=?, error_code='REBUILD_SIDECAR_PENDING',
                error_message=?, attempts=attempts+1, updated_at=? WHERE task_id=? AND item_id=?""",
                (pending_sidecar, "主文件已保存，伴随文件尚未完成，请重试", int(time.time()), task_id, item_id),
            )
        else:
            self._conn.execute("DELETE FROM failed_items WHERE task_id=? AND item_id=?", (task_id, item_id))

    def _record_synced_item_locked(
        self,
        *,
        task_id: str,
        item_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        rel_path: str,
        size_bytes: int,
        sha1: str,
        disk_sha1: str = "",
        media_type: str = "",
        mime_type: str = "",
        date_taken_ms: int,
    ) -> None:
        effective_disk_sha1 = (disk_sha1 or sha1).lower()
        rel_path_key = self._choice_path_key(str(rel_path or ""))
        self._conn.execute(
            """
            INSERT INTO synced_items (
                task_id, item_id, album_id, is_shared, file_name, rel_path, rel_path_key,
                size_bytes, sha1, disk_sha1, media_type, mime_type, date_taken_ms, cloud_deleted, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(task_id, item_id) DO UPDATE SET
                album_id = excluded.album_id,
                file_name = excluded.file_name,
                rel_path = excluded.rel_path,
                rel_path_key = excluded.rel_path_key,
                size_bytes = excluded.size_bytes,
                sha1 = excluded.sha1,
                disk_sha1 = excluded.disk_sha1,
                media_type = CASE WHEN excluded.media_type != '' THEN excluded.media_type ELSE synced_items.media_type END,
                mime_type = CASE WHEN excluded.mime_type != '' THEN excluded.mime_type ELSE synced_items.mime_type END,
                cloud_deleted = 0,
                synced_at = excluded.synced_at
            """,
            (
                task_id,
                str(item_id),
                str(album_id),
                1 if is_shared else 0,
                file_name,
                rel_path,
                rel_path_key,
                int(size_bytes),
                sha1.lower(),
                effective_disk_sha1,
                str(media_type or "").lower(),
                str(mime_type or "").lower(),
                int(date_taken_ms or 0),
                int(time.time()),
            ),
        )
        if item_id in ("sms:json", "calllog:json"):
            # Their source and published bytes coincide. Keep the last verified copy digest
            # alongside the durable choice so forgetting its ordinary row never trusts a rollback.
            self._conn.execute(
                "UPDATE rebuild_choices SET cloud_sha1=? WHERE task_id=? AND item_id=? AND action='keep_both' AND actual=?",
                (effective_disk_sha1, task_id, item_id, rel_path),
            )

    def _synced_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "taskId": str(r["task_id"]),
            "itemId": str(r["item_id"]),
            "albumId": str(r["album_id"]),
            "isShared": bool(r["is_shared"]),
            "fileName": str(r["file_name"]),
            "relPath": str(r["rel_path"]),
            "sizeBytes": int(r["size_bytes"] or 0),
            "sha1": str(r["sha1"] or ""),
            "diskSha1": str(r["disk_sha1"] or ""),
            "mediaType": str(r["media_type"] or ""),
            "mimeType": str(r["mime_type"] or ""),
            "dateTakenMs": int(r["date_taken_ms"] or 0),
            "cloudDeleted": bool(r["cloud_deleted"]),
            "syncedAt": int(r["synced_at"] or 0),
        }

    def mark_items_cloud_deleted(self, task_id: str, item_ids: Iterable[str], *, deleted: bool = True) -> int:
        ids = sorted({str(iid or "").strip() for iid in item_ids if str(iid or "").strip()})
        if not ids:
            return 0
        flag = 1 if deleted else 0
        total = 0
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"UPDATE synced_items SET cloud_deleted = ? WHERE task_id = ? AND cloud_deleted != ? AND item_id IN ({placeholders})",
                    [flag, task_id, flag, *chunk],
                )
                total += int(cur.rowcount or 0)
            self._conn.commit()
        return total

    def mark_unlisted_items_cloud_deleted(self, task_id: str, active_ids: Iterable[str]) -> int:
        active_set = {str(iid or "").strip() for iid in active_ids if str(iid or "").strip()}
        with self._lock:
            if not active_set:
                cur = self._conn.execute(
                    "UPDATE synced_items SET cloud_deleted = 1 WHERE task_id = ? AND cloud_deleted = 0",
                    (task_id,),
                )
                self._conn.commit()
                return int(cur.rowcount or 0)
            rows = self._conn.execute(
                "SELECT item_id FROM synced_items WHERE task_id = ? AND cloud_deleted = 0",
                (task_id,),
            ).fetchall()
            to_mark = [str(r["item_id"]) for r in rows if str(r["item_id"]) not in active_set]
            if not to_mark:
                return 0
            total = 0
            for i in range(0, len(to_mark), 500):
                chunk = to_mark[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"UPDATE synced_items SET cloud_deleted = 1 WHERE task_id = ? AND item_id IN ({placeholders})",
                    [task_id, *chunk],
                )
                total += int(cur.rowcount or 0)
            self._conn.commit()
        return total

    def delete_synced_items(self, task_id: str, item_ids: Iterable[str]) -> int:
        ids = sorted({str(iid or "").strip() for iid in item_ids if str(iid or "").strip()})
        if not ids:
            return 0
        total = 0
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM synced_items WHERE task_id = ? AND item_id IN ({placeholders})",
                    [task_id, *chunk],
                )
                total += int(cur.rowcount or 0)
                self._conn.execute(
                    f"DELETE FROM failed_items WHERE task_id = ? AND item_id IN ({placeholders})",
                    [task_id, *chunk],
                )
            self._conn.commit()
        return total

    def iter_synced_items(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM synced_items WHERE task_id = ? ORDER BY synced_at ASC, item_id ASC",
                (task_id,),
            ).fetchall()
        return [self._synced_row_to_dict(r) for r in rows]

    def rebuild_managed_paths(self, task_id: str) -> set[str]:
        """Published files, including companions tracked outside the media inventory."""
        with self._lock:
            return {row[0] for row in self._conn.execute("""
                SELECT rel_path FROM synced_items WHERE task_id=?
                UNION ALL
                SELECT actual FROM rebuild_choices WHERE task_id=? AND action IN ('keep_both','track_sidecar')
                """, (task_id, task_id))}

    def get_synced_item(self, task_id: str, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM synced_items WHERE task_id = ? AND item_id = ?",
                (task_id, str(item_id)),
            ).fetchone()
        return self._synced_row_to_dict(row) if row is not None else None

    def get_synced_items_by_ids(self, task_id: str, item_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = sorted({str(iid or "").strip() for iid in item_ids if str(iid or "").strip()})
        if not ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM synced_items WHERE task_id = ? AND item_id IN ({placeholders})",
                    [task_id, *chunk],
                ).fetchall()
                for r in rows:
                    row_dict = self._synced_row_to_dict(r)
                    out[row_dict["itemId"]] = row_dict
        return out

    def list_synced_item_paths(
        self, task_id: str, *, exclude_pending_conflicts: bool = False,
    ) -> list[tuple[str, str]]:
        with self._lock:
            if exclude_pending_conflicts:
                rows = self._conn.execute(
                    """
                    SELECT s.item_id, s.rel_path
                    FROM synced_items s
                    WHERE s.task_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM rebuild_choices c
                          WHERE c.task_id = s.task_id
                            AND c.item_id = s.item_id
                            AND c.action = 'pending_conflict'
                      )
                    """,
                    (task_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT item_id, rel_path FROM synced_items WHERE task_id = ?",
                    (task_id,),
                ).fetchall()
        return [(str(r["item_id"]), str(r["rel_path"])) for r in rows]

    def is_rel_path_owned_by_other(self, task_id: str, rel_path: str, *, item_id: str) -> bool:
        """Return True if another item in `task_id` already owns `rel_path` (by SMB normalized key)."""
        target = str(rel_path or "")
        if not target:
            return False
        target_key = self._choice_path_key(target)
        exclude_id = str(item_id or "")
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM synced_items WHERE task_id = ? AND rel_path_key = ? AND item_id != ? LIMIT 1",
                    (task_id, target_key, exclude_id),
                ).fetchone()
                is not None
            )

    def record_failed_item(
        self,
        *,
        task_id: str,
        item_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        error_code: str,
        error_message: str,
        attempts: int,
        item_json: str,
    ) -> None:
        with self._lock, self._conn:
            if self._is_rebuild_conflict_pending_locked(task_id, item_id):
                return
            self._record_failed_item_locked(task_id=task_id, item_id=item_id, album_id=album_id,
                is_shared=is_shared, file_name=file_name, error_code=error_code,
                error_message=error_message, attempts=attempts, item_json=item_json)

    def _record_failed_item_locked(
        self,
        *,
        task_id: str,
        item_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        error_code: str,
        error_message: str,
        attempts: int,
        item_json: str,
    ) -> None:
        self._conn.execute(
            """
            INSERT INTO failed_items (
                task_id, item_id, album_id, is_shared, file_name,
                error_code, error_message, attempts, item_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(task_id, item_id) DO UPDATE SET
                error_code = excluded.error_code,
                error_message = excluded.error_message,
                attempts = excluded.attempts,
                item_json = excluded.item_json,
                updated_at = excluded.updated_at
            """,
            (
                task_id,
                str(item_id),
                str(album_id),
                1 if is_shared else 0,
                file_name,
                error_code,
                error_message[:300],
                int(attempts),
                item_json,
                int(time.time()),
            ),
        )

    def count_failed(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM failed_items WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_failed_items(self, task_id: str, *, include_payload: bool = False, limit: int = 200,
                          include_conflicts: bool = True, offset: int = 0) -> list[dict[str, Any]]:
        return self._failed_items(task_id, include_payload=include_payload,
                                  limit=max(1, min(int(limit), 500)),
                                  pending=None if include_conflicts else False, offset=max(0, int(offset)))

    def count_rebuild_conflicts(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute("""SELECT COUNT(*) FROM failed_items f JOIN rebuild_choices c
                ON f.task_id=c.task_id AND f.item_id=c.item_id AND c.action='pending_conflict'
                WHERE f.task_id=?""", (task_id,)).fetchone()
            return int(row[0])

    def list_rebuild_conflicts(self, task_id: str, *, include_payload: bool = True) -> list[dict[str, Any]]:
        # A bulk decision covers all pending rows, not just the first UI page.
        return self._failed_items(task_id, include_payload=include_payload, limit=None, pending=True)

    def list_non_conflict_failed_items(self, task_id: str, *, include_payload: bool = True) -> list[dict[str, Any]]:
        # Scope pruning evaluates all ordinary failed rows, not just the first UI page.
        return self._failed_items(task_id, include_payload=include_payload, limit=None, pending=False)

    def _failed_items(self, task_id: str, *, include_payload: bool, limit: int | None,
                      pending: bool | None, offset: int = 0) -> list[dict[str, Any]]:
        sql = """
            SELECT f.*, c.original AS conflict_path
            FROM failed_items f LEFT JOIN rebuild_choices c
                ON f.task_id = c.task_id AND f.item_id = c.item_id AND c.action = 'pending_conflict'
            WHERE f.task_id = ?
        """
        params = [task_id]
        if pending is not None:
            sql += " AND c.item_id IS NOT NULL" if pending else " AND c.item_id IS NULL"
        sql += " ORDER BY (c.item_id IS NULL), f.updated_at DESC, f.item_id"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            is_conflict = r["conflict_path"] is not None
            entry: dict[str, Any] = {
                "itemId": str(r["item_id"]),
                "albumId": str(r["album_id"]),
                "isShared": bool(r["is_shared"]),
                "fileName": str(r["file_name"]),
                "errorCode": str(r["error_code"]),
                "errorMessage": str(r["error_message"]),
                "attempts": int(r["attempts"]),
                "updatedAt": int(r["updated_at"]),
                "isRebuildConflict": is_conflict,
            }
            if is_conflict:
                entry["relPath"] = str(r["conflict_path"])
                payload = _conflict_payload(r["item_json"])
                entry["allowedDecisions"] = _conflict_actions(r["error_code"], payload)
                if payload.get("anchor"):
                    entry["anchorItemId"] = payload["anchor"]
                if payload.get("dependsOn"):
                    entry["dependsOnItemIds"] = payload["dependsOn"]
            if include_payload:
                entry["itemJson"] = str(r["item_json"])
            out.append(entry)
        return out

    def list_failed_item_ids(self, task_id: str, *, error_code: str | None = None,
                             include_conflicts: bool = True) -> set[str]:
        sql = "SELECT f.item_id FROM failed_items f WHERE f.task_id = ?"
        params = [task_id]
        if error_code is not None:
            sql += " AND f.error_code = ?"
            params.append(error_code)
        if not include_conflicts:
            sql += " AND NOT EXISTS (SELECT 1 FROM rebuild_choices c WHERE c.task_id=f.task_id AND c.item_id=f.item_id AND c.action='pending_conflict')"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return {str(r["item_id"]) for r in rows if r["item_id"]}

    def has_failed_item(self, task_id: str, item_id: str, error_code: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM failed_items WHERE task_id=? AND item_id=? AND error_code=?",
                (task_id, item_id, error_code),
            ).fetchone() is not None

    def remove_failed_item(self, task_id: str, item_id: str) -> None:
        with self._lock:
            if self._is_rebuild_conflict_pending_locked(task_id, item_id):
                return
            self._conn.execute(
                "DELETE FROM failed_items WHERE task_id = ? AND item_id = ?",
                (task_id, str(item_id)),
            )
            self._conn.commit()

    def prune_failed_items(
        self,
        task_id: str,
        item_ids: Iterable[str],
        *,
        invalidate_cursor_albums: Iterable[str] = (),
    ) -> int:
        ids = sorted({str(iid or "").strip() for iid in item_ids if str(iid or "").strip()})
        albums = sorted({str(aid or "").strip() for aid in invalidate_cursor_albums if str(aid or "").strip()})
        if not ids and not albums:
            return 0
        removed = 0
        with self._lock, self._conn:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"""
                    DELETE FROM failed_items
                    WHERE task_id = ? AND item_id IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1 FROM rebuild_choices c
                          WHERE c.task_id = failed_items.task_id
                            AND c.item_id = failed_items.item_id
                            AND c.action = 'pending_conflict'
                      )
                    """,
                    [task_id, *chunk],
                )
                removed += int(cur.rowcount or 0)
            for i in range(0, len(albums), 500):
                chunk = albums[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"DELETE FROM task_cursors WHERE task_id = ? AND album_id IN ({placeholders})",
                    [task_id, *chunk],
                )
        return removed

    def clear_failed_items(self, task_id: str) -> int:
        with self._lock:
            cur = self._conn.execute("""DELETE FROM failed_items WHERE task_id = ? AND NOT EXISTS (
                SELECT 1 FROM rebuild_choices c WHERE c.task_id=failed_items.task_id
                    AND c.item_id=failed_items.item_id AND c.action='pending_conflict')""", (task_id,))
            removed = int(cur.rowcount or 0)
            if removed > 0 and self._conn.execute(
                "SELECT 1 FROM drive_nodes WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone() is not None:
                self._mark_drive_local_reconcile_locked(task_id)
            self._conn.commit()
            return removed

    def get_verify_probe_cursor(self, task_id: str) -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT last_item_id FROM verify_probe_cursors WHERE task_id = ?", (task_id,)
            ).fetchone()
            return str(row["last_item_id"]) if row else ""

    def set_verify_probe_cursor(self, task_id: str, item_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO verify_probe_cursors (task_id, last_item_id) VALUES (?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET last_item_id = excluded.last_item_id",
                (task_id, item_id),
            )
            self._conn.commit()

    def save_verify_report(self, task_id: str, report: dict[str, Any]) -> None:
        items_json = json.dumps(list(report.get("items") or []), ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO verify_reports (
                    task_id, mode, status, checked_at, total_checked, ok_count,
                    missing_count, mismatch_count, suspected_corrupted_count,
                    unreadable_count, pruned_deleted_count, truncated, items_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    mode = excluded.mode,
                    status = excluded.status,
                    checked_at = excluded.checked_at,
                    total_checked = excluded.total_checked,
                    ok_count = excluded.ok_count,
                    missing_count = excluded.missing_count,
                    mismatch_count = excluded.mismatch_count,
                    suspected_corrupted_count = excluded.suspected_corrupted_count,
                    unreadable_count = excluded.unreadable_count,
                    pruned_deleted_count = excluded.pruned_deleted_count,
                    truncated = excluded.truncated,
                    items_json = excluded.items_json
                """,
                (
                    task_id,
                    str(report.get("mode") or "quick"),
                    str(report.get("status") or "succeeded"),
                    int(report.get("checkedAt") or int(time.time())),
                    int(report.get("totalChecked") or 0),
                    int(report.get("okCount") or 0),
                    int(report.get("missingCount") or 0),
                    int(report.get("mismatchCount") or 0),
                    int(report.get("suspectedCorruptedCount") or 0),
                    int(report.get("unreadableCount") or 0),
                    int(report.get("prunedDeletedCount") or 0),
                    1 if report.get("truncated") else 0,
                    items_json,
                ),
            )
            self._conn.commit()

    def get_verify_report(self, task_id: str, *, include_items: bool = True) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM verify_reports WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        out: dict[str, Any] = {
            "taskId": str(row["task_id"]),
            "mode": str(row["mode"]),
            "status": str(row["status"]),
            "checkedAt": int(row["checked_at"]),
            "totalChecked": int(row["total_checked"]),
            "okCount": int(row["ok_count"]),
            "missingCount": int(row["missing_count"]),
            "mismatchCount": int(row["mismatch_count"]),
            "suspectedCorruptedCount": int(row["suspected_corrupted_count"]),
            "unreadableCount": int(row["unreadable_count"]),
            "prunedDeletedCount": int(row["pruned_deleted_count"] or 0),
            "truncated": bool(row["truncated"]),
        }
        if include_items:
            try:
                parsed = json.loads(str(row["items_json"] or "[]"))
                out["items"] = parsed if isinstance(parsed, list) else []
            except ValueError:
                out["items"] = []
        return out

    def delete_verify_report(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM verify_reports WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def _drive_node_row_to_dict(self, r: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": str(r["node_id"]),
            "parentId": str(r["parent_id"]),
            "type": str(r["node_type"]),
            "name": str(r["name"]),
            "status": str(r["status"] or "normal"),
            "privacyStatus": str(r["privacy_status"] or "NORMAL"),
            "size": int(r["size_bytes"] or 0),
            "sha1": str(r["sha1"] or ""),
            "createTimeMs": int(r["create_time_ms"] or 0),
            "modifyTimeMs": int(r["modify_time_ms"] or 0),
            "revision": str(r["revision"] or ""),
            "updatedAt": int(r["updated_at"] or 0),
        }

    def _prepare_drive_node_rows(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> list[tuple[Any, ...]]:
        rows_to_write: list[tuple[Any, ...]] = []
        now = int(time.time())
        for n in nodes:
            if not isinstance(n, dict):
                continue
            nid = str(n.get("id") or "").strip()
            if not nid:
                continue
            raw_parent = n.get("parentId")
            parent_id = str(raw_parent if raw_parent is not None else "0").strip() or "0"
            rows_to_write.append(
                (
                    task_id,
                    nid,
                    parent_id,
                    str(n.get("type") or "file").lower(),
                    str(n.get("name") or ""),
                    str(n.get("status") or "normal").lower(),
                    str(n.get("privacyStatus") or "NORMAL").upper(),
                    max(0, int(n.get("size") or 0)),
                    str(n.get("sha1") or "").lower(),
                    max(0, int(n.get("createTimeMs") or 0)),
                    max(0, int(n.get("modifyTimeMs") or 0)),
                    str(n.get("revision") or ""),
                    now,
                )
            )
        return rows_to_write

    def upsert_drive_nodes(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> int:
        rows_to_write = self._prepare_drive_node_rows(task_id, nodes)
        if not rows_to_write:
            return 0
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO drive_nodes (
                    task_id, node_id, parent_id, node_type, name, status, privacy_status,
                    size_bytes, sha1, create_time_ms, modify_time_ms, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, node_id) DO UPDATE SET
                    parent_id = excluded.parent_id,
                    node_type = excluded.node_type,
                    name = excluded.name,
                    status = excluded.status,
                    privacy_status = excluded.privacy_status,
                    size_bytes = excluded.size_bytes,
                    sha1 = excluded.sha1,
                    create_time_ms = excluded.create_time_ms,
                    modify_time_ms = excluded.modify_time_ms,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                rows_to_write,
            )
            self._conn.commit()
        return len(rows_to_write)

    def replace_drive_nodes(self, task_id: str, nodes: Iterable[dict[str, Any]]) -> int:
        rows_to_write = self._prepare_drive_node_rows(task_id, nodes)
        with self._lock, self._conn:
            self._replace_drive_nodes_locked(task_id, rows_to_write)
        return len(rows_to_write)

    def _replace_drive_nodes_locked(self, task_id: str, rows_to_write: list[tuple[Any, ...]]) -> None:
        self._conn.execute("DELETE FROM drive_nodes WHERE task_id = ?", (task_id,))
        if rows_to_write:
            self._conn.executemany(
                """
                INSERT INTO drive_nodes (
                    task_id, node_id, parent_id, node_type, name, status, privacy_status,
                    size_bytes, sha1, create_time_ms, modify_time_ms, revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id, node_id) DO UPDATE SET
                    parent_id = excluded.parent_id,
                    node_type = excluded.node_type,
                    name = excluded.name,
                    status = excluded.status,
                    privacy_status = excluded.privacy_status,
                    size_bytes = excluded.size_bytes,
                    sha1 = excluded.sha1,
                    create_time_ms = excluded.create_time_ms,
                    modify_time_ms = excluded.modify_time_ms,
                    revision = excluded.revision,
                    updated_at = excluded.updated_at
                """,
                rows_to_write,
            )

    def list_drive_nodes(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM drive_nodes WHERE task_id = ? ORDER BY node_type DESC, node_id ASC",
                (task_id,),
            ).fetchall()
        return [self._drive_node_row_to_dict(r) for r in rows]

    def get_drive_node(self, task_id: str, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM drive_nodes WHERE task_id = ? AND node_id = ?",
                (task_id, str(node_id)),
            ).fetchone()
        return self._drive_node_row_to_dict(row) if row is not None else None

    def get_drive_nodes_by_ids(self, task_id: str, node_ids: Iterable[str]) -> list[dict[str, Any]]:
        ids = sorted({str(nid or "").strip() for nid in node_ids if str(nid or "").strip()})
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM drive_nodes WHERE task_id = ? AND node_id IN ({placeholders})",
                    [task_id, *chunk],
                ).fetchall()
                out.extend(self._drive_node_row_to_dict(r) for r in rows)
        return out

    def list_drive_node_descendants(self, task_id: str, folder_ids: Iterable[str]) -> list[dict[str, Any]]:
        frontier = sorted({str(fid or "").strip() for fid in folder_ids if str(fid or "").strip()})
        if not frontier:
            return []
        visited_folders: set[str] = set(frontier)
        seen_nodes: set[str] = set()
        out: list[dict[str, Any]] = []
        with self._lock:
            while frontier:
                next_frontier: list[str] = []
                for i in range(0, len(frontier), 500):
                    chunk = frontier[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT * FROM drive_nodes WHERE task_id = ? AND parent_id IN ({placeholders})",
                        [task_id, *chunk],
                    ).fetchall()
                    for r in rows:
                        node = self._drive_node_row_to_dict(r)
                        nid = node["id"]
                        if nid in seen_nodes:
                            continue
                        seen_nodes.add(nid)
                        out.append(node)
                        if node.get("type") == "folder" and nid not in visited_folders:
                            visited_folders.add(nid)
                            next_frontier.append(nid)
                frontier = next_frontier
        return out

    def has_drive_path_segments(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM drive_path_segments WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone() is not None

    def _drive_path_segments_locked(
        self, task_id: str, parent_ids: Collection[str] | None = None
    ) -> list[tuple[str, str, str, str]]:
        if parent_ids is None:
            rows = self._conn.execute(
                "SELECT parent_id, node_id, base_key, segment FROM drive_path_segments WHERE task_id = ? "
                "ORDER BY parent_id, node_id, base_key",
                (task_id,),
            ).fetchall()
        else:
            pids = sorted({str(pid) for pid in parent_ids})
            if not pids:
                return []
            rows = []
            for i in range(0, len(pids), 500):
                chunk = pids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    self._conn.execute(
                        f"SELECT parent_id, node_id, base_key, segment FROM drive_path_segments "
                        f"WHERE task_id = ? AND parent_id IN ({placeholders}) "
                        f"ORDER BY parent_id, node_id, base_key",
                        [task_id, *chunk],
                    ).fetchall()
                )
        occupied = {}
        result = []
        for row in rows:
            parent, nid, base, segment = tuple(row)
            slot = (parent, drive_smb_name_key(segment))
            if slot in occupied and occupied[slot] != nid:
                # Return only the deterministic winner. Keep the invalid
                # assignment on disk until a replacement is written atomically.
                continue
            occupied[slot] = nid
            result.append((parent, nid, base, segment))
        return result

    def list_drive_path_segments(
        self, task_id: str, *, parent_ids: Collection[str] | None = None
    ) -> list[tuple[str, str, str, str]]:
        with self._lock:
            return self._drive_path_segments_locked(task_id, parent_ids=parent_ids)

    def reserve_drive_path_segments(
        self,
        task_id: str,
        rows: Iterable[tuple[str, str, str, str]],
        *,
        mark_local_reconcile: bool = False,
    ) -> None:
        row_list = list(rows)
        if not row_list and not mark_local_reconcile:
            return
        with self._lock, self._conn:
            if row_list:
                self._reserve_drive_path_segments_locked(task_id, row_list)
            if mark_local_reconcile:
                self._mark_drive_local_reconcile_locked(task_id)

    def _reserve_drive_path_segments_locked(self, task_id: str, rows: Iterable[tuple[str, str, str, str]]) -> None:
        row_list = list(rows)
        if not row_list:
            return
        affected_parents = {parent for parent, _, _, _ in row_list}
        existing = self._drive_path_segments_locked(task_id, parent_ids=affected_parents)
        occupied = {(parent, drive_smb_name_key(segment)): nid for parent, nid, _, segment in existing}
        valid_keys = {(parent, nid, base) for parent, nid, base, _ in existing}
        for parent, nid, base, segment in row_list:
            slot = (parent, drive_smb_name_key(segment))
            if slot in occupied and occupied[slot] != nid:
                raise ValueError("conflicting Drive sibling name reservation")
            key = (parent, nid, base)
            if key in valid_keys:
                continue
            # Only invalid/missing keys can be replaced. A conflicting
            # row's removal and fresh assignment share one transaction.
            self._conn.execute(
                "INSERT OR REPLACE INTO drive_path_segments "
                "(task_id, parent_id, node_id, base_key, segment) VALUES (?, ?, ?, ?, ?)",
                (task_id, parent, nid, base, segment),
            )
            valid_keys.add(key)
            occupied[slot] = nid

    def reset_task_target_state(
        self, task_id: str, *, before_commit: Callable[[], None] | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM task_cursors WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM verify_probe_cursors WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM rebuild_choices WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM synced_items WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM failed_items WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM verify_reports WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM drive_nodes WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM drive_path_segments WHERE task_id = ?", (task_id,))
            self._conn.execute("DELETE FROM sms_thread_cache WHERE task_id = ?", (task_id,))
            if before_commit is not None:
                before_commit()

    def get_sms_thread_cache_meta(self, task_id: str) -> dict[str, tuple[str, bool, bool]]:
        """Return `{thread_id: (fingerprint, published, has_messages)}` without loading blobs."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT thread_id, fingerprint, published, LENGTH(messages_json) > 0 AS has_msgs "
                "FROM sms_thread_cache WHERE task_id = ?",
                (task_id,),
            ).fetchall()
        return {
            str(r["thread_id"]): (str(r["fingerprint"]), bool(r["published"]), bool(r["has_msgs"]))
            for r in rows
        }

    def save_sms_thread_checkpoints(
        self,
        task_id: str,
        rows: Iterable[tuple[str, str, list[dict[str, Any]]]],
    ) -> None:
        now_ts = int(time.time())
        payload = [
            (task_id, str(tid), str(fp), json.dumps(msgs, ensure_ascii=False, separators=(",", ":")), now_ts)
            for tid, fp, msgs in rows
            if tid and fp
        ]
        if not payload:
            return
        with self._lock, self._conn:
            self._conn.executemany(
                """
                INSERT INTO sms_thread_cache (task_id, thread_id, fingerprint, messages_json, published, updated_at)
                VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(task_id, thread_id) DO UPDATE SET
                    fingerprint = excluded.fingerprint,
                    messages_json = excluded.messages_json,
                    published = 0,
                    updated_at = excluded.updated_at
                """,
                payload,
            )

    def load_sms_thread_checkpoint_messages(
        self,
        task_id: str,
        thread_ids: Iterable[str],
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(str(tid) for tid in thread_ids if tid))
        if not ids:
            return []
        out: list[dict[str, Any]] = []
        with self._lock:
            for off in range(0, len(ids), 400):
                chunk = ids[off : off + 400]
                placeholders = ",".join("?" * len(chunk))
                rows = self._conn.execute(
                    f"SELECT messages_json FROM sms_thread_cache "
                    f"WHERE task_id = ? AND thread_id IN ({placeholders}) AND published = 0 AND LENGTH(messages_json) > 0",
                    [task_id, *chunk],
                ).fetchall()
                if len(rows) != len(chunk):
                    raise ValueError("SMS checkpoint missing")
                for r in rows:
                    parsed = json.loads(str(r["messages_json"]))
                    if not isinstance(parsed, list) or any(not isinstance(m, dict) for m in parsed):
                        raise ValueError("SMS checkpoint invalid")
                    out.extend(parsed)
        return out

    def mark_sms_threads_published(self, task_id: str, thread_fps: dict[str, str]) -> None:
        """Persist published fingerprints, wipe cached message blobs, and prune deleted threads."""
        now_ts = int(time.time())
        with self._lock, self._conn:
            existing_rows = self._conn.execute(
                "SELECT thread_id FROM sms_thread_cache WHERE task_id = ?",
                (task_id,),
            ).fetchall()
            to_delete = [str(r["thread_id"]) for r in existing_rows if str(r["thread_id"]) not in thread_fps]
            if to_delete:
                for off in range(0, len(to_delete), 400):
                    chunk = to_delete[off : off + 400]
                    placeholders = ",".join("?" * len(chunk))
                    self._conn.execute(
                        f"DELETE FROM sms_thread_cache WHERE task_id = ? AND thread_id IN ({placeholders})",
                        [task_id, *chunk],
                    )
            if thread_fps:
                self._conn.executemany(
                    """
                    INSERT INTO sms_thread_cache (task_id, thread_id, fingerprint, messages_json, published, updated_at)
                    VALUES (?, ?, ?, '', 1, ?)
                    ON CONFLICT(task_id, thread_id) DO UPDATE SET
                        fingerprint = excluded.fingerprint,
                        messages_json = '',
                        published = 1,
                        updated_at = excluded.updated_at
                    """,
                    [(task_id, str(tid), str(fp), now_ts) for tid, fp in thread_fps.items() if tid and fp],
                )

    def clear_sms_thread_cache(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sms_thread_cache WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def delete_drive_nodes(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM drive_nodes WHERE task_id = ?", (task_id,))
            self._conn.commit()

    def _discard_rebuild_source_locked(self, source_key: str) -> None:
        self._conn.execute("DELETE FROM rebuild_source_items WHERE source_key = ?", (source_key,))
        self._conn.execute("DELETE FROM rebuild_source_drive_segments WHERE source_key = ?", (source_key,))
        self._conn.execute("DELETE FROM rebuild_sources WHERE source_key = ?", (source_key,))

    def _source_matches_locked(self, scope: RebuildLedgerScope) -> bool:
        row = self._conn.execute("SELECT binding FROM rebuild_sources WHERE source_key = ?", (scope.source_key,)).fetchone()
        return row is not None and row["binding"] == scope.binding

    def _retain_rebuild_source_locked(self, task_id: str, scope: RebuildLedgerScope, keep_existing: bool) -> None:
        key = scope.source_key
        if keep_existing:
            has_items = self._conn.execute(
                "SELECT 1 FROM synced_items WHERE task_id = ? AND cloud_deleted = 0 LIMIT 1",
                (task_id,),
            ).fetchone() is not None
            new_segments = self._drive_path_segments_locked(task_id) if scope.task_type == "drive" else []
            if not has_items and not new_segments:
                return
            existing = self._conn.execute(
                "SELECT binding FROM rebuild_sources WHERE source_key = ?",
                (key,),
            ).fetchone()
            if existing is not None:
                if existing["binding"] != scope.binding:
                    return
                if has_items:
                    self._conn.execute(
                        """INSERT INTO rebuild_source_items
                            SELECT ?, item_id, album_id, is_shared, file_name, rel_path, size_bytes,
                                   sha1, disk_sha1, media_type, mime_type, date_taken_ms
                            FROM synced_items WHERE task_id = ? AND cloud_deleted = 0
                            ON CONFLICT(source_key, item_id) DO UPDATE SET
                                album_id = excluded.album_id,
                                is_shared = excluded.is_shared,
                                file_name = excluded.file_name,
                                rel_path = excluded.rel_path,
                                size_bytes = excluded.size_bytes,
                                sha1 = excluded.sha1,
                                disk_sha1 = excluded.disk_sha1,
                                media_type = excluded.media_type,
                                mime_type = excluded.mime_type,
                                date_taken_ms = excluded.date_taken_ms
                            WHERE excluded.disk_sha1 != '' OR rebuild_source_items.disk_sha1 = ''""",
                        (key, task_id),
                    )
                if new_segments:
                    existing_rows = self._conn.execute(
                        "SELECT parent_id, node_id, base_key, segment FROM rebuild_source_drive_segments WHERE source_key = ?",
                        (key,),
                    ).fetchall()
                    existing_identities: set[tuple[str, str, str]] = set()
                    occupied_slots: dict[tuple[str, str], str] = {}
                    for row in existing_rows:
                        parent_id, node_id, base_key, segment = tuple(row)
                        existing_identities.add((parent_id, node_id, base_key))
                        occupied_slots[(parent_id, drive_smb_name_key(segment))] = node_id
                    to_insert: list[tuple[str, str, str, str, str]] = []
                    for parent_id, node_id, base_key, segment in new_segments:
                        identity = (parent_id, node_id, base_key)
                        slot = (parent_id, drive_smb_name_key(segment))
                        if identity in existing_identities:
                            continue
                        if slot in occupied_slots and occupied_slots[slot] != node_id:
                            continue
                        existing_identities.add(identity)
                        occupied_slots[slot] = node_id
                        to_insert.append((key, parent_id, node_id, base_key, segment))
                    if to_insert:
                        self._conn.executemany(
                            "INSERT INTO rebuild_source_drive_segments VALUES (?, ?, ?, ?, ?)",
                            to_insert,
                        )
                return
        self._discard_rebuild_source_locked(key)
        self._conn.execute("INSERT INTO rebuild_sources VALUES (?, ?)", (key, scope.binding))
        # Do not archive locally generated payloads, failed request contents,
        # cursors or run records. Only copy the existing trusted ledger fields.
        # A blank old disk_sha1 remains blank; it cannot prove a transformed file.
        self._conn.execute(
            """INSERT INTO rebuild_source_items
                SELECT ?, item_id, album_id, is_shared, file_name, rel_path, size_bytes,
                       sha1, disk_sha1, media_type, mime_type, date_taken_ms
                FROM synced_items WHERE task_id = ? AND cloud_deleted = 0""", (key, task_id),
        )
        if scope.task_type == "drive":
            self._conn.executemany(
                "INSERT INTO rebuild_source_drive_segments VALUES (?, ?, ?, ?, ?)",
                ((key, *row) for row in self._drive_path_segments_locked(task_id)),
            )

    def get_rebuild_evidence(self, scope: RebuildLedgerScope, logical_root: str | None = None) -> list[dict[str, Any]]:
        """Return candidate proof rows for exactly this account, type, root and layout.

        These rows are not a current cloud manifest. The planner must still
        match item ID, relative path and a fresh known cloud digest as well as
        the scanned disk digest/size. Local-only or deleted rows never prove
        current cloud content.
        """
        root = logical_root or scope.target_dir
        result: list[dict[str, Any]] = []
        with self._lock:
            if not self._source_matches_locked(scope):
                return result
            for row in self._conn.execute("SELECT * FROM rebuild_source_items WHERE source_key = ? ORDER BY item_id",
                                          (scope.source_key,)):
                path = _rebuild_row_rel(scope, row["album_id"], row["rel_path"], root)
                if (path is None or not _SHA1_RE.fullmatch(row["sha1"] or "")
                        or not _SHA1_RE.fullmatch(row["disk_sha1"] or "") or row["size_bytes"] < 0):
                    continue
                result.append({"itemId": row["item_id"], "albumId": row["album_id"],
                               "isShared": bool(row["is_shared"]), "fileName": row["file_name"],
                               "relPath": path, "sizeBytes": row["size_bytes"],
                               "sha1": row["sha1"], "diskSha1": row["disk_sha1"],
                               "mediaType": row["media_type"], "mimeType": row["mime_type"],
                               "dateTakenMs": row["date_taken_ms"]})
        return result

    def get_rebuild_drive_segments(self, scope: RebuildLedgerScope) -> list[tuple[str, str, str, str]]:
        """Old Drive reservations are useful to the current path allocator, not proof of bytes."""
        with self._lock:
            if scope.task_type != "drive" or not self._source_matches_locked(scope):
                return []
            return [tuple(row) for row in self._conn.execute(
                "SELECT parent_id, node_id, base_key, segment FROM rebuild_source_drive_segments "
                "WHERE source_key = ? ORDER BY parent_id, node_id, base_key", (scope.source_key,),
            )]

    def discard_rebuild_evidence(self, scope: RebuildLedgerScope) -> None:
        """Explicitly forget a matching retired snapshot; no user files are touched."""
        with self._lock, self._conn:
            if self._source_matches_locked(scope):
                self._discard_rebuild_source_locked(scope.source_key)

    @staticmethod
    def _choice_path_key(path: str) -> str:
        return "/".join(drive_smb_name_key(part) for part in path.split("/"))

    def _is_rebuild_conflict_pending_locked(self, task_id: str, item_id: str) -> bool:
        return self._conn.execute(
            "SELECT 1 FROM rebuild_choices WHERE task_id=? AND item_id=? AND action='pending_conflict'",
            (task_id, item_id),
        ).fetchone() is not None

    def is_rebuild_conflict_pending(self, task_id: str, item_id: str) -> bool:
        with self._lock:
            return self._is_rebuild_conflict_pending_locked(task_id, item_id)

    def mark_rebuild_started(self, task_id: str, *, before_commit: Callable[[], None] | None = None) -> None:
        """Record the creation of a real background task, not a completed scan."""
        if not task_id:
            raise ValueError("new rebuild task ID is required")
        with self._lock, self._conn:
            self._conn.execute("INSERT INTO rebuild_receipts VALUES (?)", (task_id,))
            if before_commit is not None:
                before_commit()

    def commit_rebuild_manifest(self, task_id: str, *,
                                drive_segments: Iterable[tuple[str, str, str, str]] = (),
                                gallery_cursors: Iterable[tuple[str, str]] = (),
                                drive_cursor: tuple[str, str] | None = None,
                                drive_nodes: Iterable[dict[str, Any]] | None = None,
                                scope: RebuildLedgerScope | None = None) -> None:
        """Publish a completed cloud enumeration without erasing partial rows or choices."""
        segments = list(drive_segments)
        cursors = list(gallery_cursors)
        if ((segments or drive_cursor is not None or drive_nodes is not None) and scope and scope.task_type != "drive"):
            raise ValueError("Drive manifest belongs to a Drive task")
        if cursors and scope and scope.task_type != "gallery":
            raise ValueError("gallery cursors belong to a gallery task")
        if drive_cursor is not None and drive_nodes is None:
            raise ValueError("Drive cursor requires a complete node snapshot")
        if any(not node or len(_relative_parts(segment)) != 1 for _, node, _, segment in segments):
            raise ValueError("invalid Drive reservation")
        if drive_cursor is not None:
            cursors.append(drive_cursor)
        if any(not key or not tag for key, tag in cursors):
            raise ValueError("invalid rebuild cursor")
        rows = self._prepare_drive_node_rows(task_id, drive_nodes) if drive_nodes is not None else None
        with self._lock, self._conn:
            self._reserve_drive_path_segments_locked(task_id, segments)
            if rows is not None:
                self._replace_drive_nodes_locked(task_id, rows)
            for key, tag in cursors:
                self._set_cursor_locked(task_id, key, tag)
            if scope is not None and self._source_matches_locked(scope):
                self._discard_rebuild_source_locked(scope.source_key)

    @staticmethod
    def _validate_rebuild_conflict(
        task_id: str,
        item_id: str,
        album_id: str,
        rel_path: str,
        error_code: str,
        item_json: str,
        cloud_sha1: str = "",
    ) -> None:
        if (not task_id or not item_id or not album_id or error_code not in REBUILD_CONFLICT_CODES
                or (cloud_sha1 and not _SHA1_RE.fullmatch(cloud_sha1))):
            raise ValueError("invalid rebuild conflict")
        _relative_parts(rel_path.removeprefix("/"))
        if not isinstance(json.loads(item_json), dict):
            raise ValueError("rebuild conflict payload must be an object")

    def _record_rebuild_conflict_locked(
        self,
        task_id: str,
        item_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        rel_path: str,
        error_code: str,
        error_message: str,
        item_json: str,
        cloud_sha1: str = "",
        *,
        refresh_pending: bool = False,
        existing: Mapping[str, Any] | sqlite3.Row | None = None,
    ) -> bool:
        if refresh_pending:
            # A stale decision may be refreshed for a new confirmation, but
            # never move the reserved original or undo a committed choice.
            if not existing or existing["action"] != "pending_conflict" or existing["original"] != rel_path:
                return False
            updated = self._conn.execute(
                """UPDATE failed_items SET file_name=?,error_code=?,error_message=?,
                attempts=0,item_json=?,updated_at=? WHERE task_id=? AND item_id=? AND album_id=? AND is_shared=?""",
                (file_name, error_code, error_message[:300], item_json, int(time.time()),
                 task_id, item_id, album_id, int(is_shared)),
            )
            if not updated.rowcount:
                return False
            self._conn.execute(
                "UPDATE rebuild_choices SET cloud_sha1=? WHERE task_id=? AND item_id=?",
                (cloud_sha1.lower(), task_id, item_id),
            )
            return True
        if existing:
            # A restart must not undo a completed resolution or move a pending original.
            return existing["action"] == "pending_conflict"
        self._conn.execute(
            "INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
            (task_id, item_id, "pending_conflict", rel_path, self._choice_path_key(rel_path),
             "", "", cloud_sha1.lower()),
        )
        self._conn.execute("DELETE FROM synced_items WHERE task_id=? AND item_id=?", (task_id, item_id))
        self._conn.execute("DELETE FROM failed_items WHERE task_id=? AND item_id=?", (task_id, item_id))
        self._record_failed_item_locked(
            task_id=task_id, item_id=item_id, album_id=album_id,
            is_shared=is_shared, file_name=file_name, error_code=error_code,
            error_message=error_message, attempts=0, item_json=item_json,
        )
        return True

    def record_rebuild_conflict(self, task_id: str, item_id: str, album_id: str, is_shared: bool,
                                file_name: str, rel_path: str, error_code: str, error_message: str,
                                item_json: str, cloud_sha1: str = "", *, refresh_pending: bool = False) -> bool:
        """Keep the disputed path and failure payload together until an explicit decision."""
        self._validate_rebuild_conflict(task_id, item_id, album_id, rel_path, error_code, item_json, cloud_sha1)
        with self._lock, self._conn:
            existing = self._conn.execute("SELECT action,original FROM rebuild_choices WHERE task_id=? AND item_id=?",
                                          (task_id, item_id)).fetchone()
            return self._record_rebuild_conflict_locked(
                task_id, item_id, album_id, is_shared, file_name, rel_path,
                error_code, error_message, item_json, cloud_sha1,
                refresh_pending=refresh_pending, existing=existing,
            )

    def record_rebuild_conflicts_batch(
        self, task_id: str, conflicts: Iterable[Mapping[str, Any]],
    ) -> list[bool]:
        """Record a bounded chunk of rebuild conflicts in one SQLite transaction."""
        conflict_list = list(conflicts)
        if not conflict_list:
            return []
        for c in conflict_list:
            self._validate_rebuild_conflict(
                task_id,
                str(c["item_id"]),
                str(c["album_id"]),
                str(c["rel_path"]),
                str(c["error_code"]),
                str(c["item_json"]),
                str(c.get("cloud_sha1") or ""),
            )
        results: list[bool] = []
        with self._lock, self._conn:
            item_ids = list(dict.fromkeys(str(c["item_id"]) for c in conflict_list))
            existing_map: dict[str, dict[str, str]] = {}
            for i in range(0, len(item_ids), 500):
                chunk = item_ids[i : i + 500]
                placeholders = ",".join("?" for _ in chunk)
                for r in self._conn.execute(
                    f"SELECT item_id,action,original FROM rebuild_choices WHERE task_id=? AND item_id IN ({placeholders})",
                    (task_id, *chunk),
                ):
                    existing_map[str(r["item_id"])] = {
                        "action": str(r["action"]),
                        "original": str(r["original"]),
                    }
            for c in conflict_list:
                iid = str(c["item_id"])
                rel_path = str(c["rel_path"])
                refresh = bool(c.get("refresh_pending", False))
                prev = existing_map.get(iid)
                recorded = self._record_rebuild_conflict_locked(
                    task_id,
                    iid,
                    str(c["album_id"]),
                    bool(c["is_shared"]),
                    str(c["file_name"]),
                    rel_path,
                    str(c["error_code"]),
                    str(c["error_message"]),
                    str(c["item_json"]),
                    str(c.get("cloud_sha1") or ""),
                    refresh_pending=refresh,
                    existing=prev,
                )
                if not refresh and prev is None and recorded:
                    existing_map[iid] = {"action": "pending_conflict", "original": rel_path}
                results.append(recorded)
        return results

    def choice_path_matches(self, left: str, right: str) -> bool:
        return self._choice_path_key(left) == self._choice_path_key(right)

    def _preserve_old_local_path_locked(self, task_id: str, old_local_id: str, old_original: str) -> None:
        old_key = self._choice_path_key(old_original)
        if self._conn.execute(
            "SELECT 1 FROM rebuild_choices WHERE task_id=? AND (path_key=? OR actual_key=?)",
            (task_id, old_key, old_key),
        ).fetchone():
            return
        self._conn.execute(
            "INSERT OR IGNORE INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
            (task_id, old_local_id, "keep_local", old_original, old_key, "", "", ""),
        )

    def reclassify_rebuild_conflict(
        self,
        task_id: str,
        item_id: str,
        *,
        old_local_id: str,
        album_id: str,
        is_shared: bool,
        file_name: str,
        new_rel_path: str | None,
        error_code: str = "",
        error_message: str = "",
        item_json: str = "{}",
        cloud_sha1: str = "",
        ordinary_error_code: str = "REBUILD_PATH_CHANGED",
        ordinary_error_message: str = "云端文件已重命名，原路径本地文件已保留，请重试或运行普通同步",
        ordinary_payload_json: str | None = None,
    ) -> bool:
        """Retire a renamed pending conflict while preserving protection on the old local path."""
        if not task_id or not item_id or not old_local_id.startswith("local:"):
            raise ValueError("invalid conflict reclassification")
        if new_rel_path is not None:
            if (not album_id or error_code not in REBUILD_CONFLICT_CODES
                    or (cloud_sha1 and not _SHA1_RE.fullmatch(cloud_sha1))):
                raise ValueError("invalid rebuild conflict")
            _relative_parts(new_rel_path.removeprefix("/"))
            if not isinstance(json.loads(item_json), dict):
                raise ValueError("rebuild conflict payload must be an object")
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT action,original FROM rebuild_choices WHERE task_id=? AND item_id=?",
                (task_id, item_id),
            ).fetchone()
            if not existing or existing["action"] != "pending_conflict":
                return False
            old_original = str(existing["original"])
            self._conn.execute("DELETE FROM rebuild_choices WHERE task_id=? AND item_id=?", (task_id, item_id))
            self._conn.execute("DELETE FROM failed_items WHERE task_id=? AND item_id=?", (task_id, item_id))
            self._preserve_old_local_path_locked(task_id, old_local_id, old_original)
            if new_rel_path is not None:
                self._conn.execute(
                    "INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, item_id, "pending_conflict", new_rel_path,
                     self._choice_path_key(new_rel_path), "", "", cloud_sha1.lower()),
                )
                self._conn.execute("DELETE FROM synced_items WHERE task_id=? AND item_id=?", (task_id, item_id))
                self._record_failed_item_locked(
                    task_id=task_id, item_id=item_id, album_id=album_id,
                    is_shared=is_shared, file_name=file_name, error_code=error_code,
                    error_message=error_message, attempts=0, item_json=item_json,
                )
            elif ordinary_payload_json is not None:
                self._record_failed_item_locked(
                    task_id=task_id, item_id=item_id, album_id=album_id,
                    is_shared=is_shared, file_name=file_name, error_code=ordinary_error_code,
                    error_message=ordinary_error_message, attempts=0, item_json=ordinary_payload_json,
                )
            return True

    def release_renamed_keep_local(self, task_id: str, item_id: str, *, old_local_id: str) -> bool:
        """Keep the old path protected while allowing a renamed cloud item to sync at its new name."""
        if not task_id or not item_id or not old_local_id.startswith("local:"):
            raise ValueError("invalid keep-local release")
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT action,original FROM rebuild_choices WHERE task_id=? AND item_id=?",
                (task_id, item_id),
            ).fetchone()
            if not existing or existing["action"] != "keep_local":
                return False
            old_original = str(existing["original"])
            self._conn.execute("DELETE FROM rebuild_choices WHERE task_id=? AND item_id=?", (task_id, item_id))
            self._conn.execute(
                "DELETE FROM failed_items WHERE task_id=? AND item_id=? AND error_code='REBUILD_LOCAL_RETAINED'",
                (task_id, item_id),
            )
            self._preserve_old_local_path_locked(task_id, old_local_id, old_original)
            return True

    def _validate_rebuild_local_only(self, task_id: str, item_id: str, album_id: str, rel_path: str) -> str:
        if not task_id or not item_id.startswith("local:") or not album_id:
            raise ValueError("invalid local-only rebuild choice")
        _relative_parts(rel_path.removeprefix("/"))
        return self._choice_path_key(rel_path)

    def record_rebuild_local_only(self, task_id: str, item_id: str, album_id: str, rel_path: str) -> None:
        """A local-only file remains outside the managed inventory, even on later syncs."""
        key = self._validate_rebuild_local_only(task_id, item_id, album_id, rel_path)
        with self._lock, self._conn:
            if self._conn.execute("SELECT 1 FROM rebuild_choices WHERE task_id=? AND (path_key=? OR actual_key=?)",
                                  (task_id, key, key)).fetchone():
                return
            self._conn.execute("INSERT OR IGNORE INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
                               (task_id, item_id, "keep_local", rel_path, key, "", "", ""))

    def record_rebuild_local_only_batch(self, task_id: str, rows: Iterable[tuple[str, str, str]]) -> None:
        """Record a bounded chunk of unmatched local-only choices in one SQLite transaction."""
        prepared = [
            (str(item_id), str(rel_path), self._validate_rebuild_local_only(task_id, str(item_id), str(album_id), str(rel_path)))
            for item_id, album_id, rel_path in rows
        ]
        if not prepared:
            return
        with self._lock, self._conn:
            keys = sorted({key for _, _, key in prepared})
            occupied: set[str] = set()
            for i in range(0, len(keys), 400):
                chunk = keys[i : i + 400]
                placeholders = ",".join("?" for _ in chunk)
                for r in self._conn.execute(
                    f"SELECT path_key,actual_key FROM rebuild_choices WHERE task_id=? "
                    f"AND (path_key IN ({placeholders}) OR actual_key IN ({placeholders}))",
                    (task_id, *chunk, *chunk),
                ):
                    if r["path_key"]:
                        occupied.add(str(r["path_key"]))
                    if r["actual_key"]:
                        occupied.add(str(r["actual_key"]))
            for item_id, rel_path, key in prepared:
                if key in occupied:
                    continue
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)",
                    (task_id, item_id, "keep_local", rel_path, key, "", "", ""),
                )
                if cur.rowcount:
                    occupied.add(key)

    def _record_rebuild_sidecar_locked(self, task_id: str, item_id: str, rel_path: str, disk_sha1: str,
                                       *, finish_retry: bool = False) -> None:
        if not task_id or not item_id.startswith("sidecar:") or not _SHA1_RE.fullmatch(disk_sha1):
            raise ValueError("invalid generated sidecar evidence")
        _relative_parts(rel_path.removeprefix("/"))
        written = self._conn.execute(
            """INSERT INTO rebuild_choices VALUES (?,?,?,?,?,?,?,?)
            ON CONFLICT(task_id,item_id) DO UPDATE SET cloud_sha1=excluded.cloud_sha1
            WHERE rebuild_choices.action='track_sidecar' AND rebuild_choices.actual=excluded.actual""",
            (task_id, item_id, "track_sidecar", rel_path, "", rel_path,
             self._choice_path_key(rel_path), disk_sha1.lower()),
        )
        if finish_retry:
            if not written.rowcount:
                raise ValueError("companion decision changed during retry")
            self._conn.execute(
                """DELETE FROM failed_items WHERE task_id=? AND item_id=?
                AND error_code='REBUILD_SIDECAR_PENDING'""",
                (task_id, item_id.removeprefix("sidecar:")),
            )

    def record_rebuild_sidecar(self, task_id: str, item_id: str, rel_path: str, disk_sha1: str,
                               *, finish_retry: bool = False) -> None:
        """Remember a verified generated companion without inventing a primary synced row."""
        with self._lock, self._conn:
            self._record_rebuild_sidecar_locked(task_id, item_id, rel_path, disk_sha1, finish_retry=finish_retry)

    def record_rebuild_verified_batch(
        self,
        task_id: str,
        *,
        drive_segments: Iterable[tuple[str, str, str, str]] = (),
        synced_items: Iterable[Mapping[str, Any]] = (),
        sidecars: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        """Commit verified rebuild files, sidecars, and Drive path reservations in one transaction."""
        segment_list = list(drive_segments)
        synced_list = list(synced_items)
        sidecar_list = list(sidecars)
        if not segment_list and not synced_list and not sidecar_list:
            return
        with self._lock, self._conn:
            if segment_list:
                self._reserve_drive_path_segments_locked(task_id, segment_list)
            if synced_list:
                synced_ids = list(dict.fromkeys(str(row["item_id"]) for row in synced_list))
                for i in range(0, len(synced_ids), 500):
                    chunk = synced_ids[i : i + 500]
                    placeholders = ",".join("?" for _ in chunk)
                    if self._conn.execute(
                        f"SELECT 1 FROM rebuild_choices WHERE task_id=? AND action='pending_conflict' "
                        f"AND item_id IN ({placeholders}) LIMIT 1",
                        (task_id, *chunk),
                    ).fetchone() is not None:
                        raise ValueError("unresolved rebuild conflict cannot be recorded as synced")
                for row in synced_list:
                    iid = str(row["item_id"])
                    self._record_synced_item_locked(
                        task_id=task_id,
                        item_id=iid,
                        album_id=str(row["album_id"]),
                        is_shared=bool(row["is_shared"]),
                        file_name=str(row["file_name"]),
                        rel_path=str(row["rel_path"]),
                        size_bytes=int(row["size_bytes"]),
                        sha1=str(row["sha1"]),
                        disk_sha1=str(row.get("disk_sha1") or ""),
                        media_type=str(row.get("media_type") or ""),
                        mime_type=str(row.get("mime_type") or ""),
                        date_taken_ms=int(row["date_taken_ms"]),
                    )
                    self._finish_synced_item_failed_locked(task_id, iid, str(row.get("pending_sidecar") or ""))
            for sc in sidecar_list:
                self._record_rebuild_sidecar_locked(
                    task_id,
                    str(sc["item_id"]),
                    str(sc["rel_path"]),
                    str(sc["disk_sha1"]),
                    finish_retry=bool(sc.get("finish_retry", False)),
                )

    def resolve_rebuild_conflict(self, task_id: str, item_id: str, action: str, *, actual_path: str = "",
                                 cloud_sha1: str = "", disk_sha1: str = "",
                                 synced_row: dict[str, Any] | None = None) -> None:
        """Finalize one already safely processed choice and its verified output atomically."""
        with self._lock, self._conn:
            self._resolve_rebuild_conflict_locked(task_id, item_id, action, actual_path=actual_path,
                cloud_sha1=cloud_sha1, disk_sha1=disk_sha1, synced_row=synced_row)

    def resolve_rebuild_conflicts(self, task_id: str, resolutions: Iterable[dict[str, Any]]) -> None:
        """Related outputs become resolved together, even if one final row is rejected."""
        with self._lock, self._conn:
            for resolution in resolutions:
                self._resolve_rebuild_conflict_locked(task_id, **resolution)

    def _resolve_rebuild_conflict_locked(self, task_id: str, item_id: str, action: str, *, actual_path: str = "",
                                 cloud_sha1: str = "", disk_sha1: str = "",
                                 synced_row: dict[str, Any] | None = None) -> None:
        if cloud_sha1 and not _SHA1_RE.fullmatch(cloud_sha1):
            raise ValueError("invalid resolved conflict digest")
        conflict = self._conn.execute("""
            SELECT c.original,c.cloud_sha1,f.album_id,f.error_code,f.item_json
            FROM rebuild_choices c JOIN failed_items f ON c.task_id=f.task_id AND c.item_id=f.item_id
            WHERE c.task_id=? AND c.item_id=? AND c.action='pending_conflict'
            """, (task_id, item_id)).fetchone()
        if conflict is None or action not in _conflict_actions(conflict["error_code"], _conflict_payload(conflict["item_json"])):
            raise ValueError("rebuild conflict or permitted decision no longer exists")
        original = str(conflict["original"])
        digest = (cloud_sha1 or conflict["cloud_sha1"]).lower()
        if action == "keep_local":
            if synced_row is not None or actual_path:
                raise ValueError("keep-local choice cannot publish an output")
            self._conn.execute("DELETE FROM synced_items WHERE task_id=? AND item_id=?", (task_id, item_id))
        else:
            if synced_row is not None and not actual_path:
                actual_path = str(synced_row.get("relPath") or "")
            _relative_parts(actual_path.removeprefix("/"))
            path_key = self._choice_path_key(actual_path)
            original_key = self._choice_path_key(original)
            if (action == "keep_cloud" and actual_path != original
                    or action == "keep_both" and (path_key == original_key or actual_path.rpartition("/")[0] != original.rpartition("/")[0])):
                raise ValueError("resolved output path does not match conflict decision")
            # Retained originals and other verified copies cannot be claimed as new output.
            prefixes = [path_key[:i] for i, c in enumerate(path_key) if c == "/" and i] + [path_key]
            slots = ",".join("?" for _ in prefixes)
            if self._conn.execute(f"""SELECT 1 FROM rebuild_choices WHERE task_id=? AND item_id!=?
                   AND (path_key IN ({slots}) OR actual_key IN ({slots}))""",
                   (task_id, item_id, *prefixes, *prefixes)).fetchone():
                raise ValueError("resolved output path belongs to another choice")
            if item_id.startswith("sidecar:"):
                if synced_row is not None or not _SHA1_RE.fullmatch(disk_sha1):
                    raise ValueError("generated conflict requires verified companion digest")
                digest = disk_sha1.lower()
            else:
                row = synced_row or {}
                row_sha = row.get("sha1") or ""
                row_disk_sha = row.get("diskSha1") or ""
                if (str(row.get("itemId")) != item_id or str(row.get("albumId")) != conflict["album_id"]
                        or row.get("relPath") != actual_path or row.get("fileName") != actual_path.rsplit("/", 1)[-1]
                        or type(row.get("sizeBytes")) is not int or row["sizeBytes"] < 0 or row.get("cloudDeleted")
                        or not isinstance(row_sha, str) or not _SHA1_RE.fullmatch(row_sha)
                        or not isinstance(row_disk_sha, str) or not _SHA1_RE.fullmatch(row_disk_sha)):
                    raise ValueError("resolved conflict requires a verified output row")
                digest = row_sha.lower()
                self._record_synced_item_locked(task_id=task_id, item_id=item_id, album_id=row["albumId"],
                    is_shared=row.get("isShared", False), file_name=row["fileName"], rel_path=actual_path,
                    size_bytes=row["sizeBytes"], sha1=row_sha, disk_sha1=row_disk_sha,
                    media_type=row.get("mediaType", ""), mime_type=row.get("mimeType", ""),
                    date_taken_ms=row.get("dateTakenMs", 0))
        if action == "keep_cloud" and not item_id.startswith("sidecar:"):
            self._conn.execute("DELETE FROM rebuild_choices WHERE task_id=? AND item_id=?", (task_id, item_id))
        else:
            stored_action = "track_sidecar" if action == "keep_cloud" else action
            self._conn.execute("""UPDATE rebuild_choices SET action=?,path_key=?,actual=?,actual_key=?,cloud_sha1=?
                WHERE task_id=? AND item_id=?""",
                (stored_action, "" if stored_action == "track_sidecar" else self._choice_path_key(original),
                 actual_path, self._choice_path_key(actual_path), digest, task_id, item_id))
        self._conn.execute("DELETE FROM failed_items WHERE task_id=? AND item_id=?", (task_id, item_id))

    def get_rebuild_committed(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM rebuild_receipts WHERE task_id=?", (task_id,)).fetchone() is not None

    def update_generated_copy_digest(self, task_id: str, item_id: str, digest: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE rebuild_choices SET cloud_sha1=? WHERE task_id=? AND item_id=? AND action IN ('keep_both','track_sidecar')",
                (digest, task_id, item_id),
            )

    def iter_rebuild_sidecars(self, task_id: str) -> list[dict]:
        """Verification targets, not media inventory. Ignore originals retained by their owner."""
        with self._lock:
            rows = self._conn.execute("""
                SELECT c.item_id AS itemId,c.actual AS relPath,c.cloud_sha1 AS diskSha1,
                       p.album_id AS albumId,p.is_shared AS isShared,
                       (p.item_id IS NULL AND IFNULL(k.cloud_sha1,'')='') AS unboundSidecar
                FROM rebuild_choices c LEFT JOIN synced_items p ON p.task_id=c.task_id AND p.item_id=substr(c.item_id,9)
                LEFT JOIN rebuild_choices k ON k.task_id=c.task_id AND k.item_id=substr(c.item_id,9) AND k.action='keep_local'
                WHERE c.task_id=? AND substr(c.item_id,1,8)='sidecar:' AND c.action IN ('keep_both','track_sidecar')
            """, (task_id,)).fetchall()
            return [dict(row, fileName=row["relPath"].rsplit("/", 1)[-1], generatedSidecar=True) for row in rows]

    def has_rebuild_choices(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM rebuild_choices WHERE task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone() is not None

    def has_private_rebuild_choices(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM rebuild_choices WHERE task_id=? AND original LIKE '/%' LIMIT 1", (task_id,),
            ).fetchone() is not None

    def get_rebuild_decision(self, task_id: str, item_id: str) -> dict[str, str] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT action,original AS relPath,actual AS actualPath,cloud_sha1 AS cloudSha1 "
                "FROM rebuild_choices WHERE task_id=? AND item_id=?", (task_id, item_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_rebuild_decisions(self, task_id: str) -> dict[str, dict[str, str]]:
        """Bulk-load all rebuild choices for a task keyed by item_id."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_id,action,original AS relPath,actual AS actualPath,cloud_sha1 AS cloudSha1 "
                "FROM rebuild_choices WHERE task_id=?",
                (task_id,),
            ).fetchall()
            return {
                str(row["item_id"]): {
                    "action": str(row["action"]),
                    "relPath": str(row["relPath"]),
                    "actualPath": str(row["actualPath"]),
                    "cloudSha1": str(row["cloudSha1"]),
                }
                for row in rows
            }

    def is_rebuild_path_retained(self, task_id: str, path: str, *, item_id: str | None = None) -> bool:
        # A retained file or unsafe directory also bars writes below that name.
        key = self._choice_path_key(path)
        prefixes = [key[:i] for i, c in enumerate(key) if c == "/" and i] + [key]
        with self._lock:
            placeholders = ",".join("?" for _ in prefixes)
            if self._conn.execute(f"SELECT 1 FROM rebuild_choices WHERE task_id=? AND path_key IN ({placeholders}) LIMIT 1",
                                  (task_id, *prefixes)).fetchone() is not None:
                return True
            return item_id is not None and self._conn.execute(
                f"SELECT 1 FROM rebuild_choices WHERE task_id=? AND actual_key IN ({placeholders}) AND item_id!=? LIMIT 1",
                (task_id, *prefixes, item_id),
            ).fetchone() is not None

    def is_rebuild_path_retained_by_other(self, task_id: str, path: str, *, item_id: str) -> bool:
        """True when a different rebuild choice owns `path` or any of its ancestor directories."""
        key = self._choice_path_key(path)
        prefixes = [key[:i] for i, c in enumerate(key) if c == "/" and i] + [key]
        placeholders = ",".join("?" for _ in prefixes)
        with self._lock:
            return self._conn.execute(
                f"SELECT 1 FROM rebuild_choices WHERE task_id=? AND item_id!=? "
                f"AND (path_key IN ({placeholders}) OR actual_key IN ({placeholders})) LIMIT 1",
                (task_id, item_id, *prefixes, *prefixes),
            ).fetchone() is not None

    def delete_task_records(
        self, task_id: str, *, retain_rebuild_scope: RebuildLedgerScope | None = None, keep_existing_source: bool = False,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        with self._lock, self._conn:
            if retain_rebuild_scope is not None:
                self._retain_rebuild_source_locked(task_id, retain_rebuild_scope, keep_existing_source)
            for table in ("task_cursors", "verify_probe_cursors", "synced_items", "failed_items", "sync_runs",
                          "verify_reports", "drive_nodes", "drive_path_segments", "sms_thread_cache", "rebuild_choices", "rebuild_receipts"):
                self._conn.execute(f"DELETE FROM {table} WHERE task_id = ?", (task_id,))
            if before_commit is not None:
                before_commit()

    def recover_interrupted_runs(self) -> None:
        """On the service's first open, reconcile runs left by a dead predecessor."""
        with self._lock:
            self._conn.execute(
                "UPDATE sync_runs SET status = 'interrupted', message = ? WHERE status = 'running'",
                ("上次服务中断，未记录结束时间",),
            )
            self._conn.commit()

    def record_run_start(
        self,
        *,
        run_id: str,
        task_id: str,
        account_id: str,
        task_name: str,
        trigger_type: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sync_runs (
                    run_id, task_id, account_id, task_name, trigger_type, status, started_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?)
                """,
                (run_id, task_id, account_id, task_name, trigger_type, int(time.time())),
            )
            self._conn.commit()

    def record_run_finish(
        self,
        *,
        run_id: str,
        status: str,
        downloaded_count: int,
        skipped_count: int,
        failed_count: int,
        bytes_transferred: int,
        message: str,
        retain_limit: int = MAX_RUNS_RETAINED,
    ) -> None:
        eff_limit = max(1, min(int(retain_limit), MAX_RUNS_RETAINED))
        with self._lock:
            self._conn.execute(
                """
                UPDATE sync_runs
                SET status = ?, finished_at = ?, downloaded_count = ?, skipped_count = ?,
                    failed_count = ?, bytes_transferred = ?, message = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    int(time.time()),
                    int(downloaded_count),
                    int(skipped_count),
                    int(failed_count),
                    int(bytes_transferred),
                    str(message or "")[:400],
                    run_id,
                ),
            )
            self._conn.execute(
                """
                DELETE FROM sync_runs WHERE status != 'running' AND run_id NOT IN (
                    SELECT run_id FROM sync_runs ORDER BY started_at DESC, rowid DESC LIMIT ?
                )
                """,
                (eff_limit,),
            )
            self._conn.commit()

    def set_run_local_only_report(self, run_id: str, path: str) -> None:
        if not path.startswith("/"):
            raise ValueError("report path must be absolute")
        parts = _relative_parts(path[1:])
        if len(parts) < 3 or parts[-2] != "_history" or not _REBUILD_REPORT_NAME.fullmatch(parts[-1]):
            raise ValueError("invalid local-only report path")
        with self._lock, self._conn:
            cur = self._conn.execute("UPDATE sync_runs SET local_only_report=? WHERE run_id=?", (path, run_id))
            if cur.rowcount != 1:
                raise ValueError("rebuild run does not exist")

    def get_run_local_only_report(self, run_id: str, task_id: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT local_only_report FROM sync_runs WHERE run_id=? AND task_id=?",
                                     (run_id, task_id)).fetchone()
        return str(row["local_only_report"]) if row and row["local_only_report"] else None

    def list_run_headers(self) -> list[tuple[int, int, str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT rowid AS rid, run_id, started_at, status
                FROM sync_runs
                ORDER BY started_at DESC, rowid DESC
                """
            ).fetchall()
        return [
            (int(r["started_at"]), int(r["rid"]), str(r["run_id"]), str(r["status"]))
            for r in rows
        ]

    def delete_runs_by_ids(self, run_ids: list[str]) -> int:
        if not run_ids:
            return 0
        deleted = 0
        with self._lock:
            for idx in range(0, len(run_ids), 500):
                chunk = run_ids[idx : idx + 500]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"DELETE FROM sync_runs WHERE status != 'running' AND run_id IN ({placeholders})",
                    chunk,
                )
                deleted += max(0, int(cur.rowcount or 0))
            self._conn.commit()
        return deleted

    def list_runs(self, *, task_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), MAX_RUNS_RETAINED))
        with self._lock:
            if task_id:
                rows = self._conn.execute(
                    """
                    SELECT * FROM sync_runs WHERE task_id = ?
                    ORDER BY started_at DESC, rowid DESC LIMIT ?
                    """,
                    (task_id, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM sync_runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [
            {
                "runId": str(r["run_id"]),
                "taskId": str(r["task_id"]),
                "accountId": str(r["account_id"]),
                "taskName": str(r["task_name"]),
                "triggerType": str(r["trigger_type"]),
                "status": str(r["status"]),
                "startedAt": int(r["started_at"]),
                "finishedAt": int(r["finished_at"]) if r["finished_at"] is not None else None,
                "downloadedCount": int(r["downloaded_count"]),
                "skippedCount": int(r["skipped_count"]),
                "failedCount": int(r["failed_count"]),
                "bytesTransferred": int(r["bytes_transferred"]),
                "message": str(r["message"]),
                "localOnlyReportPath": str(r["local_only_report"]) if r["local_only_report"] else None,
            }
            for r in rows
        ]

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
