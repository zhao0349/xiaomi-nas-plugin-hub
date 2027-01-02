"""Drive node catalog, SMS thread cache, and run history methods for AccountLedger."""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Collection, Iterable
from typing import Any

from xmhub_micloudbackup.ledger_rebuild import RebuildLedgerScope, _relative_parts
from xmhub_micloudbackup.paths import drive_smb_name_key

MAX_RUNS_RETAINED = 200
DRIVE_LOCAL_RECONCILE_KEY = "__drive_local_reconcile__"
_SHA1_RE = re.compile(r"[0-9a-fA-F]{40}\Z")
REBUILD_CONFLICT_CODES = frozenset({"REBUILD_CONFLICT", "REBUILD_TYPE_CONFLICT", "REBUILD_UNKNOWN_DIGEST"})
_REBUILD_CONFLICT_ACTIONS = ("keep_cloud", "keep_local", "keep_both")
_REBUILD_REPORT_NAME = re.compile(r"rebuild-local-only-[0-9]{8}-[0-9]{6}\.txt\Z")


def _ltime() -> Any:
    mod = sys.modules.get("xmhub_micloudbackup.ledger")
    return getattr(mod, "time", time) if mod is not None else time


class AccountLedgerDriveRunsMixin:
    """Drive node, path-segment, SMS cache, and run-history SQLite operations."""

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
        now = int(_ltime().time())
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

    def reset_task_album_state(
        self,
        task_id: str,
        album_id: str,
        *,
        reset_all_cursors: bool = False,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        aid = str(album_id)
        with self._lock, self._conn:
            if reset_all_cursors:
                self._conn.execute(
                    "DELETE FROM task_cursors WHERE task_id = ?",
                    (task_id,),
                )
            else:
                self._conn.execute(
                    "DELETE FROM task_cursors WHERE task_id = ? AND album_id = ?",
                    (task_id, aid),
                )
            self._conn.execute(
                "DELETE FROM synced_items WHERE task_id = ? AND album_id = ?",
                (task_id, aid),
            )
            self._conn.execute(
                "DELETE FROM failed_items WHERE task_id = ? AND album_id = ?",
                (task_id, aid),
            )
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
        now_ts = int(_ltime().time())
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
        now_ts = int(_ltime().time())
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
                (run_id, task_id, account_id, task_name, trigger_type, int(_ltime().time())),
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
                    int(_ltime().time()),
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
