"""Unified SQLite access routed through the bundled MiBeeNvr hub-sql bridge.

On Xiaomi NAS hosts, the OS `/usr/lib/libsqlite3.so.0` rewrites WAL `-shm`
paths to `/dev/shm/sqlite-shm-<ino>-<dev>` where `fs.protected_regular=1`
breaks root writes against owner-owned DB files and splits WAL shared memory
from `mibee-nvr`'s upstream `modernc.org/sqlite` driver. Routing all NVR SQLite
operations through `mibee-nvr hub-sql` under the data-pool owner UID keeps the
engine and plugin service on a single SQLite driver, sidecar `-shm`, and UID.
"""

from __future__ import annotations

import base64
from datetime import timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import threading
from typing import Any

from shared.plugin_runtime.security import resolve_data_owner_identity


_ETC_GMT_RE = re.compile(r"^Etc/GMT([+-])(0|[1-9]|1[0-4])$")


def format_tz_name(tz: Any) -> str:
    """Serialize a Python tzinfo into an IANA or fixed-offset string for hub-sql."""
    if tz is None:
        return ""
    key = getattr(tz, "key", None)
    if isinstance(key, str) and key:
        return key
    try:
        name = tz.tzname(None)
    except Exception:
        name = None
    if isinstance(name, str) and (name in {"UTC", "Etc/UTC", "Etc/GMT", "Etc/GMT0"} or _ETC_GMT_RE.fullmatch(name)):
        return name
    try:
        offset = tz.utcoffset(None)
    except Exception:
        offset = None
    if offset is not None:
        total_min = int(round(offset.total_seconds() / 60))
        sign = "+" if total_min >= 0 else "-"
        hh, mm = divmod(abs(total_min), 60)
        return f"{sign}{hh:02d}:{mm:02d}"
    return str(name or "")


def make_sqlite_error(code: int | None, error_name: str | None, message: str) -> sqlite3.Error:
    """Build a sqlite3.Error preserving numeric error code and SQLite error name."""
    primary = (code & 0xFF) if isinstance(code, int) else 0
    if primary == 19:
        exc: sqlite3.Error = sqlite3.IntegrityError(message)
    elif primary in (11, 26):
        exc = sqlite3.DatabaseError(message)
    else:
        exc = sqlite3.OperationalError(message)
    if isinstance(code, int) and code:
        try:
            setattr(exc, "sqlite_errorcode", code)
        except Exception:
            pass
    if isinstance(error_name, str) and error_name:
        try:
            setattr(exc, "sqlite_errorname", error_name)
        except Exception:
            pass
    return exc


class BridgeRow:
    """Sequence- and case-insensitive mapping row compatible with sqlite3.Row."""

    __slots__ = ("_columns", "_lookup", "_values")

    def __init__(self, columns: tuple[str, ...], lookup: dict[str, int], values: tuple[Any, ...]):
        self._columns = columns
        self._lookup = lookup
        self._values = values

    def keys(self) -> list[str]:
        return list(self._columns)

    def __len__(self) -> int:
        return len(self._values)

    def __iter__(self):
        return iter(self._values)

    def __getitem__(self, key):
        if isinstance(key, str):
            idx = self._lookup.get(key.lower())
            if idx is None:
                raise IndexError("No item with that key")
            return self._values[idx]
        return self._values[key]

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (BridgeRow, sqlite3.Row, tuple)):
            return self._values == tuple(other)
        return NotImplemented

    def __repr__(self) -> str:
        return repr(self._values)


class BridgeCursor:
    """Minimal sqlite3.Cursor-compatible result container for hub-sql queries."""

    def __init__(self, columns: tuple[str, ...], rows: list[Any], rowcount: int = -1):
        self._columns = columns
        self._rows = rows
        self._pos = 0
        self.rowcount = rowcount

    def fetchone(self) -> Any:
        if self._pos >= len(self._rows):
            return None
        row = self._rows[self._pos]
        self._pos += 1
        return row

    def fetchall(self) -> list[Any]:
        if self._pos >= len(self._rows):
            return []
        rest = self._rows[self._pos :]
        self._pos = len(self._rows)
        return rest

    def __iter__(self):
        return self

    def __next__(self) -> Any:
        item = self.fetchone()
        if item is None:
            raise StopIteration
        return item


def _encode_arg(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _decode_cell(value: Any) -> Any:
    if isinstance(value, dict) and "__b64__" in value:
        return base64.b64decode(value["__b64__"])
    return value


def _utc(stamp: str):
    from datetime import datetime
    return datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc)


def open_local_sqlite(
    db_path: Path,
    *,
    writable: bool = False,
    tz: Any = None,
    timeout_ms: int = 15000,
) -> "NvrSqliteConnection":
    """Open via Python stdlib sqlite3 with explicit transactions (unit-test fallback only)."""
    mode = "rw" if writable else "ro"
    uri = db_path.absolute().as_uri() + f"?mode={mode}"
    conn = sqlite3.connect(
        uri,
        uri=True,
        timeout=max(0.1, float(timeout_ms) / 1000.0),
        isolation_level=None,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout_ms)}")
        if tz is not None:
            conn.create_function("local_clock", 1, lambda stamp: _utc(stamp).astimezone(tz).strftime("%H:%M"))
    except Exception:
        conn.close()
        raise
    return NvrSqliteConnection(local_conn=conn)


class NvrSqliteConnection:
    """Connection facade wrapping either a hub-sql bridge handle or stdlib sqlite3."""

    def __init__(
        self,
        *,
        bridge: "NvrSqliteBridgePool | None" = None,
        conn_id: int | None = None,
        local_conn: sqlite3.Connection | None = None,
        rpc_timeout_sec: float = 30.0,
    ):
        self._bridge = bridge
        self._conn_id = conn_id
        self._local = local_conn
        self._rpc_timeout_sec = rpc_timeout_sec
        self._in_tx = False
        self._closed = False
        self._row_factory: Any = None

    @property
    def row_factory(self) -> Any:
        if self._local is not None:
            return self._local.row_factory
        return self._row_factory

    @row_factory.setter
    def row_factory(self, value: Any) -> None:
        self._row_factory = value
        if self._local is not None:
            self._local.row_factory = value

    @property
    def in_transaction(self) -> bool:
        if self._local is not None:
            return self._local.in_transaction
        return self._in_tx

    def create_function(self, name: str, num_params: int, func: Any, *, deterministic: bool = False) -> None:
        if self._local is not None:
            self._local.create_function(name, num_params, func)
            return
        if name != "local_clock" or num_params != 1:
            raise NotImplementedError(f"Unsupported SQLite UDF over hub-sql bridge: {name}/{num_params}")
        # `local_clock` is natively registered per connection in `hub-sql` when opened with `tz`.

    def execute(self, sql: str, params: Any = ()) -> Any:
        if self._closed:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")
        if self._local is not None:
            return self._local.execute(sql, tuple(params) if not isinstance(params, tuple) else params)

        assert self._bridge is not None and self._conn_id is not None
        encoded_args = [_encode_arg(v) for v in params] if params else []
        resp = self._bridge._exec(self._conn_id, sql, encoded_args, timeout_sec=self._rpc_timeout_sec)
        self._in_tx = bool(resp.get("inTx", self._in_tx))
        raw_cols = resp.get("columns") or []
        raw_rows = resp.get("rows") or []
        columns = tuple(str(c) for c in raw_cols)
        use_row = self._row_factory is sqlite3.Row
        lookup = {col.lower(): idx for idx, col in enumerate(columns)} if use_row else {}
        formatted_rows: list[Any] = []
        for raw in raw_rows:
            vals = tuple(_decode_cell(v) for v in raw)
            if use_row:
                formatted_rows.append(BridgeRow(columns, lookup, vals))
            else:
                formatted_rows.append(vals)
        return BridgeCursor(columns, formatted_rows, rowcount=int(resp.get("rowcount", -1)))

    def commit(self) -> None:
        if self._closed:
            return
        if self._local is not None:
            if self._local.in_transaction:
                self._local.commit()
            return
        if self._in_tx:
            self.execute("COMMIT")

    def rollback(self) -> None:
        if self._closed:
            return
        if self._local is not None:
            if self._local.in_transaction:
                self._local.rollback()
            return
        if self._in_tx:
            self.execute("ROLLBACK")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._local is not None:
            try:
                if self._local.in_transaction:
                    self._local.rollback()
            finally:
                self._local.close()
            return
        if self._bridge is not None and self._conn_id is not None:
            conn_id = self._conn_id
            self._conn_id = None
            try:
                self._bridge._close_conn(conn_id)
            except sqlite3.Error:
                pass

    def __enter__(self) -> "NvrSqliteConnection":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        if exc_type is None:
            self.commit()
        else:
            try:
                self.rollback()
            except sqlite3.Error:
                pass
        return False


class _PendingWaiter:
    __slots__ = ("proc", "event", "resp", "error")

    def __init__(self, proc: subprocess.Popen[bytes]):
        self.proc = proc
        self.event = threading.Event()
        self.resp: dict[str, Any] | None = None
        self.error: Exception | None = None


class NvrSqliteBridgePool:
    """Manages an idle-auto-exiting `mibee-nvr hub-sql` worker running as the pool owner."""

    def __init__(
        self,
        binary: Path,
        state_dir: Path,
        child_state: Path,
        sandbox: Any,
        *,
        idle_ms: int = 30000,
    ):
        self.binary = Path(binary)
        self.state_dir = Path(state_dir)
        self.child_state = Path(child_state)
        self.sandbox = sandbox
        self.idle_ms = max(100, int(idle_ms))
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._reader: threading.Thread | None = None
        self._err_reader: threading.Thread | None = None
        self._waiters: dict[int, _PendingWaiter] = {}
        self._next_id = 0
        self._closed = False

    def is_executable_binary(self) -> bool:
        try:
            st = self.binary.stat()
            return self.binary.is_file() and st.st_size > 0 and os.access(self.binary, os.X_OK)
        except OSError:
            return False

    def _effective_cwd(self) -> Path:
        try:
            if self.child_state.is_dir() and self.child_state.samefile(self.state_dir):
                return self.child_state
        except OSError:
            pass
        return self.state_dir

    def _bridge_db_path(self, db_path: Path) -> str:
        candidate = Path(db_path)
        try:
            if (
                candidate.parent.exists()
                and self.state_dir.exists()
                and candidate.parent.samefile(self.state_dir)
                and self.child_state.is_dir()
                and self.child_state.samefile(self.state_dir)
            ):
                return str(self.child_state / candidate.name)
        except OSError:
            pass
        return str(candidate.absolute())

    def _spawn_locked(self) -> subprocess.Popen[bytes]:
        if not self.is_executable_binary():
            raise make_sqlite_error(None, "NVR_SQL_BRIDGE_UNAVAILABLE", "受管录像引擎二进制不可执行，无法打开 SQLite 桥接")
        cwd = self._effective_cwd()
        kwargs: dict[str, Any] = {}
        if os.name == "posix":
            kwargs["umask"] = 0o007
            if os.geteuid() == 0:
                identity = resolve_data_owner_identity(self.sandbox.data_root)
                if not identity:
                    raise make_sqlite_error(None, "DATA_POOL_OWNER_UNKNOWN", "无法解析机主身份和附加组")
                uid, gid, groups = identity
                if self.state_dir.exists():
                    st = os.lstat(self.state_dir)
                    if st.st_uid != uid or st.st_gid != gid:
                        os.chown(self.state_dir, uid, gid, follow_symlinks=False)
                kwargs.update(user=uid, group=gid, extra_groups=groups)

        env = {
            "HOME": str(cwd),
            "GOMEMLIMIT": "32MiB",
            "NVR_HUB_SQL_IDLE_MS": str(self.idle_ms),
            "PATH": "/usr/bin:/bin",
        }
        try:
            proc = subprocess.Popen(
                [str(self.binary), "hub-sql"],
                cwd=cwd,
                shell=False,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                **kwargs,
            )
        except OSError as exc:
            raise make_sqlite_error(None, "NVR_SQL_BRIDGE_START_FAILED", f"无法启动录像库桥接进程: {exc}") from None

        self._proc = proc
        stderr_tail = bytearray()
        self._reader = threading.Thread(
            target=self._read_loop,
            args=(proc, stderr_tail),
            name="nvr-hub-sql-reader",
            daemon=True,
        )
        self._err_reader = threading.Thread(
            target=self._drain_stderr,
            args=(proc, stderr_tail),
            name="nvr-hub-sql-stderr",
            daemon=True,
        )
        self._reader.start()
        self._err_reader.start()
        return proc

    def _drain_stderr(self, proc: subprocess.Popen[bytes], stderr_tail: bytearray) -> None:
        pipe = proc.stderr
        if pipe is None:
            return
        try:
            with pipe:
                while True:
                    chunk = pipe.read(512)
                    if not chunk:
                        break
                    if len(stderr_tail) < 2048:
                        stderr_tail.extend(chunk[: 2048 - len(stderr_tail)])
        except Exception:
            pass

    def _read_loop(self, proc: subprocess.Popen[bytes], stderr_tail: bytearray) -> None:
        pipe = proc.stdout
        if pipe is not None:
            try:
                with pipe:
                    for raw_line in pipe:
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            resp = json.loads(line.decode("utf-8"))
                        except Exception:
                            continue
                        req_id = resp.get("id")
                        waiter = None
                        with self._lock:
                            if isinstance(req_id, int):
                                candidate = self._waiters.get(req_id)
                                if candidate is not None and candidate.proc is proc:
                                    waiter = self._waiters.pop(req_id)
                        if waiter is not None:
                            waiter.resp = resp
                            waiter.event.set()
            except Exception:
                pass

        rc = proc.poll()
        if rc is None:
            try:
                rc = proc.wait(timeout=0.5)
            except Exception:
                rc = None
        detail = bytes(stderr_tail).decode("utf-8", errors="replace").strip()
        msg = f"录像库桥接进程意外退出 (rc={rc})" + (f": {detail}" if detail else "")
        err = make_sqlite_error(None, "NVR_SQL_BRIDGE_EXITED", msg)
        with self._lock:
            if self._proc is proc:
                self._proc = None
            stale_ids = [rid for rid, candidate in self._waiters.items() if candidate.proc is proc]
            pending = [self._waiters.pop(rid) for rid in stale_ids]
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        for waiter in pending:
            waiter.error = err
            waiter.event.set()

    def _dispatch_locked(
        self,
        proc: subprocess.Popen[bytes],
        payload: dict[str, Any],
    ) -> tuple[subprocess.Popen[bytes], int, _PendingWaiter]:
        self._next_id += 1
        req_id = self._next_id
        frame = (json.dumps({**payload, "id": req_id}, separators=(",", ":")) + "\n").encode("utf-8")
        waiter = _PendingWaiter(proc)
        self._waiters[req_id] = waiter
        try:
            assert proc.stdin is not None
            proc.stdin.write(frame)
            proc.stdin.flush()
            return proc, req_id, waiter
        except OSError:
            self._waiters.pop(req_id, None)
            raise

    def _send_locked(
        self,
        payload: dict[str, Any],
        *,
        allow_respawn: bool,
    ) -> tuple[subprocess.Popen[bytes], int, _PendingWaiter]:
        if self._closed:
            raise make_sqlite_error(None, "NVR_SQL_BRIDGE_CLOSED", "录像库桥接已关闭")
        proc = self._proc
        if proc is None or proc.poll() is not None:
            if not allow_respawn:
                if self._proc is proc:
                    self._proc = None
                raise make_sqlite_error(None, "NVR_SQL_BRIDGE_EXITED", "录像库桥接进程已退出")
            proc = self._spawn_locked()

        try:
            return self._dispatch_locked(proc, payload)
        except OSError:
            if self._proc is proc:
                self._proc = None
            if not allow_respawn:
                raise make_sqlite_error(None, "NVR_SQL_BRIDGE_PIPE_ERROR", "录像库桥接通信管道已断开") from None

        # Retry once transparently when an idle worker exits concurrently during `open`.
        proc = self._spawn_locked()
        try:
            return self._dispatch_locked(proc, payload)
        except OSError as exc:
            if self._proc is proc:
                self._proc = None
            raise make_sqlite_error(None, "NVR_SQL_BRIDGE_PIPE_ERROR", f"录像库桥接发送失败: {exc}") from None

    def _rpc(self, payload: dict[str, Any], *, timeout_sec: float, allow_respawn: bool = False) -> dict[str, Any]:
        attempts = 2 if allow_respawn else 1
        for attempt in range(attempts):
            with self._lock:
                proc, req_id, waiter = self._send_locked(payload, allow_respawn=allow_respawn)
            if not waiter.event.wait(timeout=timeout_sec):
                with self._lock:
                    self._waiters.pop(req_id, None)
                raise make_sqlite_error(None, "NVR_SQL_BRIDGE_TIMEOUT", "录像库桥接响应超时")
            if waiter.error is not None:
                if (
                    attempt + 1 < attempts
                    and getattr(waiter.error, "sqlite_errorname", None) == "NVR_SQL_BRIDGE_EXITED"
                ):
                    with self._lock:
                        if not self._closed:
                            continue
                raise waiter.error
            resp = waiter.resp
            if resp is None:
                raise make_sqlite_error(None, "NVR_SQL_BRIDGE_EMPTY", "录像库桥接未返回响应")
            if not resp.get("ok"):
                if attempt + 1 < attempts and str(resp.get("error") or "") == "bridge closing":
                    with self._lock:
                        if not self._closed:
                            if self._proc is proc:
                                self._proc = None
                            continue
                raise make_sqlite_error(
                    resp.get("code"),
                    resp.get("errorName"),
                    str(resp.get("error") or "SQLite error"),
                )
            return resp
        raise make_sqlite_error(None, "NVR_SQL_BRIDGE_EMPTY", "录像库桥接未返回响应")

    def open(
        self,
        db_path: Path,
        *,
        writable: bool = False,
        tz: Any = None,
        timeout_ms: int = 15000,
    ) -> NvrSqliteConnection:
        rpc_timeout = max(30.0, float(timeout_ms) / 1000.0 + 15.0)
        resp = self._rpc(
            {
                "op": "open",
                "path": self._bridge_db_path(db_path),
                "writable": bool(writable),
                "tz": format_tz_name(tz),
                "timeoutMs": int(timeout_ms),
            },
            timeout_sec=rpc_timeout,
            allow_respawn=True,
        )
        return NvrSqliteConnection(
            bridge=self,
            conn_id=int(resp["conn"]),
            rpc_timeout_sec=rpc_timeout,
        )

    def _exec(self, conn_id: int, sql: str, args: list[Any], *, timeout_sec: float) -> dict[str, Any]:
        return self._rpc(
            {"op": "exec", "conn": int(conn_id), "sql": sql, "args": args},
            timeout_sec=timeout_sec,
            allow_respawn=False,
        )

    def _close_conn(self, conn_id: int) -> None:
        self._rpc({"op": "close", "conn": int(conn_id)}, timeout_sec=10.0, allow_respawn=False)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            proc = self._proc
            reader = self._reader
            err_reader = self._err_reader
            self._proc = None
            self._reader = None
            self._err_reader = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=1.0)
        if err_reader is not None and err_reader is not threading.current_thread():
            err_reader.join(timeout=1.0)


def open_nvr_sqlite(
    engine: Any,
    db_path: Path,
    *,
    writable: bool = False,
    tz: Any = None,
    timeout_ms: int = 15000,
) -> NvrSqliteConnection:
    """Open an NVR database through the engine's hub-sql bridge when present, else stdlib sqlite3.

    Fail-closed: whenever an executable `mibee-nvr` binary is installed, its
    `sqlBridge` capability is mandatory and errors never fall back to host `libsqlite3`.
    """
    bridge: NvrSqliteBridgePool | None = getattr(engine, "sqlite_bridge", None)
    if bridge is not None and bridge.is_executable_binary():
        if not getattr(engine, "sql_bridge_available", False):
            raise make_sqlite_error(
                None,
                "NVR_SQL_BRIDGE_REQUIRED",
                "受管录像引擎缺少 SQLite 桥接能力标记，已拒绝回退系统数据库驱动",
            )
        return bridge.open(db_path, writable=writable, tz=tz, timeout_ms=timeout_ms)
    return open_local_sqlite(db_path, writable=writable, tz=tz, timeout_ms=timeout_ms)
