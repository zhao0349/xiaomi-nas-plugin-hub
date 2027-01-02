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
from pathlib import Path
from collections.abc import Callable, Iterable
from typing import Any

from xmhub_micloudbackup.paths import drive_smb_name_key

MAX_RUNS_RETAINED = 200
DRIVE_LOCAL_RECONCILE_KEY = "__drive_local_reconcile__"
_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}\Z")
REBUILD_CONFLICT_CODES = frozenset({"REBUILD_CONFLICT", "REBUILD_TYPE_CONFLICT", "REBUILD_UNKNOWN_DIGEST"})
_REBUILD_CONFLICT_ACTIONS = ("keep_cloud", "keep_local", "keep_both")
_REBUILD_REPORT_NAME = re.compile(r"rebuild-local-only-[0-9]{8}-[0-9]{6}\.txt\Z")

from xmhub_micloudbackup.ledger_drive_runs import AccountLedgerDriveRunsMixin
from xmhub_micloudbackup.ledger_rebuild import (  # noqa: F401
    AccountLedgerRebuildMixin,
    RebuildLedgerScope,
    _conflict_actions,
    _conflict_payload,
    rebuild_scope,
)


class AccountLedger(AccountLedgerDriveRunsMixin, AccountLedgerRebuildMixin):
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
        self._init_schema()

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

    def reset_task_cursors(
        self,
        task_id: str,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM task_cursors WHERE task_id = ?", (task_id,))
            if before_commit is not None:
                before_commit()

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
        self._conn.execute(
            """
            INSERT INTO synced_items (
                task_id, item_id, album_id, is_shared, file_name, rel_path,
                size_bytes, sha1, disk_sha1, media_type, mime_type, date_taken_ms, cloud_deleted, synced_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(task_id, item_id) DO UPDATE SET
                album_id = excluded.album_id,
                file_name = excluded.file_name,
                rel_path = excluded.rel_path,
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
