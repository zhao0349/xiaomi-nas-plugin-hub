"""Schema initialization and rebuild scope helpers for the MiCloudBackup SQLite ledger."""

from __future__ import annotations

import collections
import json
import os
import re
import sqlite3
from dataclasses import dataclass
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


def init_ledger_schema(ledger: Any) -> None:
    """Initialize SQLite pragmas (DELETE journal mode), tables, indexes, and idempotent migrations."""
    conn = ledger._conn
    cur = conn.cursor()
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
                ledger._mark_drive_local_reconcile_locked(tid)
        cur.execute("PRAGMA user_version = 2")
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_synced_items_item_id ON synced_items(item_id)"
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_drive_nodes_task_parent ON drive_nodes(task_id, parent_id)"
    )
    conn.commit()
    try:
        if os.name == "posix":
            os.chmod(ledger.db_path, 0o600)
    except OSError:
        pass
