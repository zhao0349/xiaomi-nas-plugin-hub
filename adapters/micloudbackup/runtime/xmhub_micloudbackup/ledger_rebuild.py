"""Rebuild scope, evidence retention, conflict tracking, and decision queries for AccountLedger."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from xmhub_micloudbackup.paths import drive_smb_name_key


def _ltime() -> Any:
    mod = sys.modules.get("xmhub_micloudbackup.ledger")
    return getattr(mod, "time", time) if mod is not None else time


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




class AccountLedgerRebuildMixin:
    """Rebuild manifest, evidence, conflict, and decision persistence methods."""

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
                (file_name, error_code, error_message[:300], item_json, int(_ltime().time()),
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
