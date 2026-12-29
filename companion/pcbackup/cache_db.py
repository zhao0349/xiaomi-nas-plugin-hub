"""Rebuildable SQLite hash cache and run-history store with automatic corruption self-healing."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .paths import ensure_private_dir


class _QuickCheckFailed(sqlite3.DatabaseError):
    pass


class CacheDB:
    """Thread-safe local SQLite metadata/SHA-256 cache (performance layer, safe to rebuild)."""

    def __init__(self, db_path: Path, *, logger: logging.Logger | None = None) -> None:
        self.db_path = Path(db_path)
        self.logger = logger or logging.getLogger(__name__)
        ensure_private_dir(self.db_path.parent)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self.corrupt_recoveries = 0
        self._open_or_recover()

    def _quarantine_corrupt_files(self) -> None:
        self._close_locked()
        ts = int(time.time())
        for suffix in ("", "-wal", "-shm"):
            target = Path(f"{self.db_path}{suffix}")
            if target.exists() and not target.is_symlink():
                dest = Path(f"{self.db_path}.corrupt.{ts}{suffix}")
                try:
                    target.replace(dest)
                except OSError:
                    try:
                        target.unlink(missing_ok=True)
                    except OSError:
                        pass
        self.corrupt_recoveries += 1

    def _retry_corruption(self, exc: sqlite3.DatabaseError, attempt: int) -> bool:
        # Closing also rolls back an interrupted batch. connect's built-in
        # busy timeout already retries lock contention; busy/IO are not corruption.
        self._close_locked()
        code = getattr(exc, "sqlite_errorcode", None)
        if code is not None:
            damaged = (code & 0xff) in (11, 26)  # SQLITE_CORRUPT / SQLITE_NOTADB
        else:  # Python 3.10 has no sqlite_errorcode.
            damaged = str(exc).lower() in ("database disk image is malformed", "file is not a database")
        if not attempt and (damaged or isinstance(exc, _QuickCheckFailed)):
            self._quarantine_corrupt_files()
            return True
        return False

    def _init_schema_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        check_row = conn.execute("PRAGMA quick_check(1);").fetchone()
        if not check_row or str(check_row[0]).lower() != "ok":
            raise _QuickCheckFailed(f"SQLite quick_check failed: {check_row}")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS file_hashes (
                source_id TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                identity TEXT,
                sha256 TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                PRIMARY KEY (source_id, rel_path)
            );
            """
        )
        if "identity" not in {row[1] for row in conn.execute("PRAGMA table_info(file_hashes)")}:
            try:
                conn.execute("ALTER TABLE file_hashes ADD COLUMN identity TEXT")
            except sqlite3.OperationalError:
                # Another companion process may have migrated the cache.
                if "identity" not in {row[1] for row in conn.execute("PRAGMA table_info(file_hashes)")}:
                    raise
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS run_history (
                run_id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                started_at INTEGER NOT NULL,
                finished_at INTEGER NOT NULL,
                phase TEXT NOT NULL,
                backed_up INTEGER NOT NULL,
                unchanged INTEGER NOT NULL,
                filtered INTEGER NOT NULL,
                skipped INTEGER NOT NULL,
                failed INTEGER NOT NULL,
                summary_json TEXT NOT NULL
            );
            """
        )
        conn.commit()

    def _open_or_recover(self) -> None:
        with self._lock:
            for attempt in range(2):
                conn: sqlite3.Connection | None = None
                try:
                    conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                    self._conn = conn
                    self._init_schema_locked(conn)
                    return
                except sqlite3.DatabaseError as exc:
                    if not self._retry_corruption(exc, attempt):
                        raise

    def _close_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def get_cached_hash(self, *, source_id: str, rel_path: str, size: int, mtime_ns: int, identity: str | None) -> str | None:
        if identity is None:
            return None
        with self._lock:
            for attempt in range(2):
                try:
                    if self._conn is None:
                        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                        self._init_schema_locked(self._conn)
                    row = self._conn.execute(
                        "SELECT size, mtime_ns, sha256, identity FROM file_hashes WHERE source_id = ? AND rel_path = ?",
                        (source_id, rel_path),
                    ).fetchone()
                    if (row and int(row[0]) == int(size) and int(row[1]) == int(mtime_ns)
                            and row[3] == identity):
                        return str(row[2])
                    return None
                except sqlite3.DatabaseError as exc:
                    if not self._retry_corruption(exc, attempt):
                        return None
        return None

    def upsert_hashes(self, rows: list[tuple[str, str, int, int, str, int, str]]) -> None:
        if not rows:
            return
        with self._lock:
            for attempt in range(2):
                try:
                    if self._conn is None:
                        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                        self._init_schema_locked(self._conn)
                    self._conn.executemany(
                        """
                        INSERT INTO file_hashes (source_id, rel_path, size, mtime_ns, sha256, updated_at, identity)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(source_id, rel_path) DO UPDATE SET
                            size = excluded.size,
                            mtime_ns = excluded.mtime_ns,
                            sha256 = excluded.sha256,
                            updated_at = excluded.updated_at,
                            identity = excluded.identity
                        """,
                        rows,
                    )
                    self._conn.commit()
                    return
                except sqlite3.DatabaseError as exc:
                    if not self._retry_corruption(exc, attempt):
                        raise

    def record_run(
        self,
        *,
        run_id: str,
        job_id: str,
        started_at: int,
        finished_at: int,
        phase: str,
        summary: dict[str, Any],
    ) -> None:
        with self._lock:
            for attempt in range(2):
                try:
                    if self._conn is None:
                        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                        self._init_schema_locked(self._conn)
                    self._conn.execute(
                        """
                        INSERT OR REPLACE INTO run_history (
                            run_id, job_id, started_at, finished_at, phase,
                            backed_up, unchanged, filtered, skipped, failed, summary_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            job_id,
                            int(started_at),
                            int(finished_at),
                            phase,
                            int(summary.get("backedUp", 0)),
                            int(summary.get("unchanged", 0)),
                            int(summary.get("filtered", 0)),
                            int(summary.get("skipped", 0)),
                            int(summary.get("failed", 0)),
                            json.dumps(summary, ensure_ascii=False),
                        ),
                    )
                    self._conn.commit()
                    return
                except sqlite3.DatabaseError as exc:
                    if not self._retry_corruption(exc, attempt):
                        self.logger.warning("Unable to record backup history: %s", exc)
                        return

    def list_runs(self, *, job_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            for attempt in range(2):
                try:
                    if self._conn is None:
                        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
                        self._init_schema_locked(self._conn)
                    if job_id:
                        rows = self._conn.execute(
                            "SELECT run_id, job_id, started_at, finished_at, phase, backed_up, unchanged, filtered, skipped, failed, summary_json "
                            "FROM run_history WHERE job_id = ? ORDER BY finished_at DESC LIMIT ?",
                            (job_id, int(limit)),
                        ).fetchall()
                    else:
                        rows = self._conn.execute(
                            "SELECT run_id, job_id, started_at, finished_at, phase, backed_up, unchanged, filtered, skipped, failed, summary_json "
                            "FROM run_history ORDER BY finished_at DESC LIMIT ?",
                            (int(limit),),
                        ).fetchall()
                    out: list[dict[str, Any]] = []
                    for r in rows:
                        try:
                            sdoc = json.loads(str(r[10]))
                        except Exception:
                            sdoc = {}
                        out.append(
                            {
                                "runId": r[0],
                                "jobId": r[1],
                                "startedAt": r[2],
                                "finishedAt": r[3],
                                "phase": r[4],
                                "backedUp": r[5],
                                "unchanged": r[6],
                                "filtered": r[7],
                                "skipped": r[8],
                                "failed": r[9],
                                "summary": sdoc,
                            }
                        )
                    return out
                except sqlite3.DatabaseError as exc:
                    if not self._retry_corruption(exc, attempt):
                        self.logger.warning("Unable to read backup history: %s", exc)
                        return []
        return []
