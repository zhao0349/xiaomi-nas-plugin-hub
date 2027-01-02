"""Single-process SQLite sync ledger for Xiaomi Cloud Backup.

Explicitly uses `PRAGMA journal_mode=DELETE` (never WAL) to avoid the RP05
system libsqlite3 `/dev/shm` shared-memory redirection quirk.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any

from ledger_drive import _LedgerDriveMixin
from ledger_items import _LedgerItemsMixin
from ledger_rebuild import _LedgerRebuildMixin
from ledger_schema import (
    DRIVE_LOCAL_RECONCILE_KEY,
    MAX_RUNS_RETAINED,
    REBUILD_CONFLICT_CODES,
    RebuildLedgerScope,
    _REBUILD_CONFLICT_ACTIONS,
    _REBUILD_REPORT_NAME,
    _SHA1_RE,
    _conflict_actions,
    _conflict_payload,
    _rebuild_row_rel,
    _relative_parts,
    _root_path,
    init_ledger_schema,
    rebuild_scope,
)


class AccountLedger(_LedgerItemsMixin, _LedgerDriveMixin, _LedgerRebuildMixin):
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
            init_ledger_schema(self)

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
