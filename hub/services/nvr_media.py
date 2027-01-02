"""Owner-scoped recording index, HTTP media routes and file-service bridge."""

from __future__ import annotations

import base64
import calendar
from collections import deque
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
from itertools import islice
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shared.plugin_runtime import media_relay as nvr_transport
try:
    from flv_normalizer import FlvStreamNormalizer
except ImportError:
    from adapters.nvr.runtime.flv_normalizer import FlvStreamNormalizer
from shared.plugin_runtime.security import SecurityBoundaryError
from .nvr_mp4 import inspect_mp4, media_identity
from .nvr_renditions import Renditions, open_regular
from .nvr_sqlite import open_local_sqlite

try:
    from shared.plugin_runtime import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, **fields: object) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("nvr")
        _log_utils.log_event(logger, level, event, **fields)
    except Exception:
        pass


ID = r"[A-Za-z0-9_-]{1,96}"
HLS_ASSET = r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,170}\.(?:m3u8|m4s|mp4|ts)"
VOD_NATIVE = r"(?:init\.mp4|f\d+-\d+\.m4s)"
VOD_CACHE = r"(aac|none)-(init\.mp4|seg\d+\.m4s)"
CHUNK = 64 * 1024
MAX_MANIFEST = 2 * 1024 * 1024
UTC = timezone.utc
_RECORD = ("SELECT id,camera_id,file_path,format,"
           "CAST(started_at AS TEXT) AS started_at,"
           "CAST(ended_at AS TEXT) AS ended_at,duration,file_size FROM recordings")
INDEX_PAGE_SIZE = 100
MAX_INDEX_PAGE_SIZE = 200
MAX_TIMELINE_HOURS = 48
MAX_COVERAGE_INTERVALS = 4096
PLAYLIST_FETCH_WORKERS = 4


def _denied():
    return SecurityBoundaryError("NVR_MEDIA_FORBIDDEN", "此媒体资源不可访问", 403)


def _param(query, name, default=None, allowed=None):
    value = query.get(name, default)
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if not isinstance(value, str) or (allowed and value not in allowed):
        raise SecurityBoundaryError("NVR_INVALID_QUERY", f"参数 {name} 无效", 400)
    return value


def _date_range(q, tz=None):
    try:
        if "date" in q:
            value = _param(q, "date")
            if not re.fullmatch(r"\d{4}-\d\d-\d\d", value):
                raise ValueError()
            # The NAS local calendar is used for date/month UI selection.
            day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=tz)
            return day.astimezone(UTC), (day + timedelta(days=1)).astimezone(UTC)
        values = []
        for key in ("from", "to"):
            raw = _param(q, key)
            if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", raw):
                raise ValueError()
            values.append(datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC))
        if values[1] <= values[0]:
            raise ValueError()
        return tuple(values)
    except (ValueError, OverflowError):
        raise SecurityBoundaryError("NVR_INVALID_RANGE", "请选择有效的日期或 RFC3339 起止时间", 400) from None


def _utc(value):
    return datetime.fromisoformat(value).replace(tzinfo=UTC)


def _iso(value):
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


# A recording nominally set to 600 seconds may close at a late keyframe.
# Keep the normal legacy range cap, allow a bounded overrun only for one clip.
MAX_LEGACY_CLIP_SECONDS = 610


def _db_time(value):
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".")


def _db_time_upper(value):
    # MiBee omits trailing zeros or stores up to nine fractional digits.
    # The padded spelling sorts after every equivalent spelling in the index.
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f") + "000"


def inspect_original(path, expected):
    """Check the opened recording, then verify its name still points to it."""
    try:
        with open_regular(path) as stream:
            audio = inspect_mp4(stream, expected)
            if media_identity(path.stat()) != media_identity(expected):
                raise SecurityBoundaryError("NVR_RECORDING_CHANGED", "录像文件已变更，请刷新后重试", 409)
            return audio
    except OSError:
        raise _denied() from None


def _playlist_lines(text, change_uri):
    lines = []
    for line in text.splitlines():
        if line.startswith("#"):
            line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{change_uri(m[1])}"', line)
        elif line:
            line = change_uri(line)
        lines.append(line)
    if not lines or lines[0] != "#EXTM3U":
        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "媒体引擎返回了无效清单", 502)
    return lines


def _manifest_response(handler, lines):
    data = ("\n".join(lines) + "\n").encode("utf-8")
    if len(data) > MAX_MANIFEST:
        raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "播放清单超出容量，请选择更短的时间范围", 400)
    handler.send_response(200)
    handler.send_header("Content-Type", "application/vnd.apple.mpegurl")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "private, no-store")
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(data)


def _stream_file(handler, path, mime, download=False, *, expected=None):
    try:
        stream = open_regular(path)
    except OSError:
        raise _denied() from None
    with stream as f:
        if expected is not None:
            inspect_mp4(f, expected)
        size = f.seek(0, 2)
        start, end = 0, size - 1
        value = handler.headers.get("Range")
        if value is not None:
            match = re.fullmatch(r"bytes=(\d{0,19})-(\d{0,19})", value.strip())
            if match and match[1]:
                start = int(match[1])
                if match[2]:
                    end = min(end, int(match[2]))
            elif match and match[2] and int(match[2]) > 0:
                start = max(0, size - int(match[2]))
            else:
                start = size
            if start > end:
                handler.send_response(416)
                handler.send_header("Content-Range", f"bytes */{size}")
                handler.send_header("Accept-Ranges", "bytes")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
        length = end + 1 - start
        handler.send_response(206 if value is not None else 200)
        handler.send_header("Content-Type", mime)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        handler.send_header("Cache-Control", "private, no-store")
        disposition = "attachment" if download else "inline"
        handler.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{quote(path.name, safe='')}")
        if value is not None:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        if handler.command == "HEAD":
            return
        f.seek(start)
        while length:
            chunk = f.read(min(CHUNK, length))
            if not chunk:
                handler.close_connection = True
                break
            handler.wfile.write(chunk)
            length -= len(chunk)


class _BatchStopped(Exception):
    """Internal signal that a playlist batch stopped early after an error."""


class _PlaylistConnection:
    """Reusable HTTP/1.1 keep-alive connection for one playlist fetch worker."""

    def __init__(self, factory):
        self._factory = factory
        self._lock = threading.Lock()
        self._conn = None
        self._used = False
        self._closed = False

    def _acquire(self):
        with self._lock:
            if self._closed:
                raise OSError("playlist connection closed")
            if self._conn is not None and self._used and getattr(self._conn, "sock", True) is not None:
                return self._conn, True
            old = self._conn
            self._conn = None
            self._used = False
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        conn = self._factory()
        with self._lock:
            if self._closed:
                try:
                    conn.close()
                except Exception:
                    pass
                raise OSError("playlist connection closed")
            self._conn = conn
            self._used = False
            return conn, False

    def _discard(self, conn):
        to_close = None
        with self._lock:
            if self._conn is conn:
                to_close = self._conn
                self._conn = None
                self._used = False
            elif conn is not None:
                to_close = conn
        if to_close is not None:
            try:
                to_close.close()
            except Exception:
                pass

    def request_text(self, path, headers):
        for attempt in range(2):
            conn, reused = self._acquire()
            try:
                conn.request("GET", path, headers=headers)
                with conn.getresponse() as res:
                    if res.status != 200:
                        self._discard(conn)
                        raise SecurityBoundaryError(
                            "NVR_PLAYLIST_UNAVAILABLE",
                            "媒体引擎暂时没有可播放清单",
                            503,
                        )
                    data = res.read(MAX_MANIFEST + 1)
                    if len(data) > MAX_MANIFEST:
                        self._discard(conn)
                        raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "媒体清单超出容量", 502)
                    if res.will_close:
                        self._discard(conn)
                    else:
                        with self._lock:
                            if self._conn is conn:
                                self._used = True
                    return data.decode("utf-8")
            except SecurityBoundaryError:
                raise
            except (OSError, http.client.HTTPException):
                self._discard(conn)
                if reused and attempt == 0 and not self._closed:
                    continue
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503) from None
            except UnicodeError:
                self._discard(conn)
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503) from None
        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)

    def close(self):
        with self._lock:
            self._closed = True
            conn = self._conn
            self._conn = None
            self._used = False
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


class _PlaylistBatchFetcher:
    """Sliding-window playlist fetcher sharing plugin-wide concurrency and keep-alive sockets."""

    def __init__(self, media, max_workers=None):
        limit = PLAYLIST_FETCH_WORKERS if max_workers is None else max_workers
        self._media = media
        self._max_workers = max(1, min(int(limit), PLAYLIST_FETCH_WORKERS))
        self._stop = threading.Event()
        self._pending = set()
        self._entered = False

    @property
    def max_workers(self):
        return self._max_workers

    def __enter__(self):
        self._media._enter_playlist_batch()
        self._entered = True
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def _run_one(self, cam, rec, cancel):
        if cancel is not None and cancel.is_set():
            return None, SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
        if self._stop.is_set():
            return None, _BatchStopped()
        try:
            self._media._acquire_playlist_slot(self._max_workers, cancel=cancel, stop=self._stop)
        except Exception as exc:
            return None, exc
        conn = None
        try:
            if cancel is not None and cancel.is_set():
                return None, SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
            if self._stop.is_set():
                return None, _BatchStopped()
            conn = self._media._checkout_playlist_connection()
            previous = getattr(self._media._playlist_local, "connection", None)
            self._media._playlist_local.connection = conn
            try:
                return self._media._recording_playlist(cam, rec), None
            except Exception as exc:
                return None, exc
            finally:
                self._media._playlist_local.connection = previous
        except Exception as exc:
            return None, exc
        finally:
            if conn is not None:
                self._media._checkin_playlist_connection(conn)
            self._media._release_playlist_slot()

    def submit(self, cam, rec, *, cancel=None):
        if cancel is not None and cancel.is_set():
            raise SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
        if self._max_workers <= 1:
            return (cam, rec, cancel)
        executor = self._media._get_playlist_executor()
        fut = executor.submit(self._run_one, cam, rec, cancel)
        self._pending.add(fut)
        return fut

    def wait(self, handle, *, cancel=None):
        if isinstance(handle, tuple):
            cam, rec, item_cancel = handle
            result, error = self._run_one(cam, rec, item_cancel or cancel)
        else:
            self._pending.discard(handle)
            try:
                if cancel is None:
                    result, error = handle.result()
                else:
                    while True:
                        if cancel.is_set():
                            handle.cancel()
                            self.abort()
                            raise SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
                        try:
                            result, error = handle.result(timeout=0.05)
                            break
                        except TimeoutError:
                            continue
            except CancelledError:
                result, error = None, SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
        if error is not None:
            self.abort()
            raise error
        return result

    def discard(self, handle):
        if handle is None or isinstance(handle, tuple):
            return
        self._pending.discard(handle)
        handle.cancel()

    def fetch_one(self, cam, rec, *, cancel=None):
        result, error = self._run_one(cam, rec, cancel)
        if error is not None:
            self.abort()
            raise error
        return result

    def abort(self):
        self._stop.set()
        pending = list(self._pending)
        self._pending.clear()
        for fut in pending:
            fut.cancel()
        self._media._notify_playlist_waiters()

    def close(self):
        self.abort()
        if self._entered:
            self._entered = False
            self._media._exit_playlist_batch()


class NvrMedia:
    def __init__(self, engine, sandbox, *, notification_reporter=None):
        from .nvr_history import RecordingHistory
        from .nvr_missing_cleanup import MissingRecordingCleanup
        from .nvr_preparations import Preparations

        self.engine = engine
        self.sandbox = sandbox
        self._playlist_local = threading.local()
        self._playlist_pool_lock = threading.Lock()
        self._playlist_cond = threading.Condition(self._playlist_pool_lock)
        self._active_playlist_connections = set()
        self._idle_playlist_connections = []
        self._playlist_executor = None
        self._playlist_active_batches = 0
        self._playlist_inflight = 0
        self._closed = threading.Event()
        self.renditions = Renditions(engine, sandbox)
        self.preparations = Preparations(self)
        self.history = RecordingHistory(self)
        self.missing_cleanup = MissingRecordingCleanup(
            engine,
            sandbox,
            notification_reporter=notification_reporter,
        )

    def _register_playlist_connection(self, conn):
        with self._playlist_pool_lock:
            if self._closed.is_set():
                conn.close()
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)
            self._active_playlist_connections.add(conn)

    def _enter_playlist_batch(self):
        with self._playlist_pool_lock:
            if self._closed.is_set():
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)
            self._playlist_active_batches += 1

    def _exit_playlist_batch(self):
        to_close = []
        with self._playlist_pool_lock:
            self._playlist_active_batches = max(0, self._playlist_active_batches - 1)
            if self._playlist_active_batches == 0 and self._idle_playlist_connections:
                to_close = list(self._idle_playlist_connections)
                self._idle_playlist_connections.clear()
                for conn in to_close:
                    self._active_playlist_connections.discard(conn)
        for conn in to_close:
            conn.close()

    def _notify_playlist_waiters(self):
        with self._playlist_cond:
            self._playlist_cond.notify_all()

    def _acquire_playlist_slot(self, limit, *, cancel=None, stop=None):
        with self._playlist_cond:
            while not self._closed.is_set():
                if cancel is not None and cancel.is_set():
                    raise SecurityBoundaryError("NVR_PREPARATION_CANCELLED", "录像准备已取消", 409)
                if stop is not None and stop.is_set():
                    raise _BatchStopped()
                cap = max(1, min(int(limit), PLAYLIST_FETCH_WORKERS))
                if self._playlist_inflight < cap:
                    self._playlist_inflight += 1
                    return
                self._playlist_cond.wait(timeout=0.05)
            raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)

    def _release_playlist_slot(self):
        with self._playlist_cond:
            self._playlist_inflight = max(0, self._playlist_inflight - 1)
            self._playlist_cond.notify_all()

    def _checkout_playlist_connection(self):
        with self._playlist_pool_lock:
            if self._closed.is_set():
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)
            if self._idle_playlist_connections:
                return self._idle_playlist_connections.pop()
            conn = _PlaylistConnection(self._connection)
            self._active_playlist_connections.add(conn)
            return conn

    def _checkin_playlist_connection(self, conn):
        should_close = False
        with self._playlist_pool_lock:
            if self._closed.is_set() or self._playlist_active_batches == 0:
                self._active_playlist_connections.discard(conn)
                should_close = True
            else:
                self._idle_playlist_connections.append(conn)
        if should_close:
            conn.close()

    def _get_playlist_executor(self):
        with self._playlist_pool_lock:
            if self._closed.is_set():
                raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503)
            if self._playlist_executor is None:
                self._playlist_executor = ThreadPoolExecutor(
                    max_workers=PLAYLIST_FETCH_WORKERS,
                    thread_name_prefix="nvr-playlist",
                )
            return self._playlist_executor

    def _close_playlist_connections(self):
        with self._playlist_pool_lock:
            connections = list(self._active_playlist_connections)
            self._active_playlist_connections.clear()
            self._idle_playlist_connections.clear()
        for conn in connections:
            conn.close()

    def _playlist_batch(self, max_workers=None):
        return _PlaylistBatchFetcher(self, max_workers=max_workers)

    def close(self):
        self._closed.set()
        with self._playlist_cond:
            self._playlist_cond.notify_all()
            executor = self._playlist_executor
            self._playlist_executor = None
        self._close_playlist_connections()
        self.missing_cleanup.close()
        self.preparations.close()
        if executor is not None:
            executor.shutdown(wait=True)
        self._close_playlist_connections()
        self.renditions.close()

    def invalidate_live(self, camera_id=None):
        self.renditions.stop_live(camera_id)

    def require_history_engine(self, *, export=False):
        if not self.engine.running():
            action = "准备范围导出" if export else "回放历史录像"
            raise SecurityBoundaryError("STREAM_UNAVAILABLE", f"请先启动录像引擎以{action}", 409)

    def _camera(self, camera_id):
        if not re.fullmatch(ID, camera_id):
            raise _denied()
        try:
            return self.engine.camera(camera_id)
        except SecurityBoundaryError:
            raise _denied() from None

    def _db(self, *, writable=False, tz=None):
        db = self.engine.database_path
        if db.is_symlink():
            raise _denied()
        opener = getattr(self.engine, "open_sqlite", None)
        if callable(opener):
            conn = opener(db, writable=writable, tz=tz)
        else:
            conn = open_local_sqlite(db, writable=writable, tz=tz)
        conn.row_factory = sqlite3.Row
        return conn

    def _timezone(self):
        name = getattr(self.engine, "device_time_zone", None)
        if name:
            try:
                return ZoneInfo(name)
            except (ValueError, ZoneInfoNotFoundError):
                # OpenWrt may provide only a POSIX fixed-offset TZ and no
                # zoneinfo files. These IANA names have no historical/DST
                # rules; other named zones still require the real database.
                if name in {"UTC", "Etc/UTC", "Etc/GMT", "Etc/GMT0"}:
                    return timezone(timedelta(0), name)
                fixed = re.fullmatch(r"Etc/GMT([+-])(0|[1-9]|1[0-4])", name)
                if fixed and int(fixed[2]) <= (14 if fixed[1] == "-" else 12):
                    hours = int(fixed[2]) * (1 if fixed[1] == "-" else -1)
                    return timezone(timedelta(hours=hours), name)
                raise SecurityBoundaryError("NVR_INVALID_TIMEZONE", "录像时区设置无效", 503) from None
        return None

    def _calendar_info(self, reference=None):
        tz = self._timezone()
        now = datetime.now(tz).astimezone(tz)
        local = (reference or now).astimezone(tz)
        return {"deviceTimeZone": getattr(self.engine, "device_time_zone", None) or getattr(tz, "key", None),
                "deviceUtcOffsetMinutes": int(local.utcoffset().total_seconds() // 60),
                "deviceToday": now.date().isoformat()}

    def _directories(self, camera_id):
        provider = getattr(self.engine, "recording_directories", None)
        names = provider(camera_id) if provider else [camera_id]
        # The engine owns the registration; never infer a directory from a
        # mutable camera display name or accept one supplied by the browser.
        return tuple(name for name in names if isinstance(name, str) and name not in {"", ".", ".."}
                     and "/" not in name and "\\" not in name)

    def _index_scope(self, camera_id):
        self._camera(camera_id)
        root = self.engine.recording_root()
        prefixes = [str(root / name) + os.sep for name in self._directories(camera_id)]
        if not prefixes:
            raise _denied()
        # These are string predicates over the index, not filesystem probes.
        # Keep stale rows from a different library/camera out of the results.
        paths = " OR ".join("substr(file_path,1,?)=?" for _ in prefixes)
        where = ("camera_id=? AND format IN ('h264','h265') AND ended_at IS NOT NULL"
                 " AND ended_at > started_at AND file_size > 0"
                 " AND length(id) BETWEEN 1 AND 96 AND id NOT GLOB '*[^A-Za-z0-9_-]*'"
                 " AND lower(substr(file_path,-4))='.mp4' AND instr(file_path,'/../')=0"
                 " AND instr(file_path,'/./')=0 AND (" + paths + ")")
        params = [camera_id]
        for prefix in prefixes:
            params.extend((len(prefix), prefix))
        return root, where, params

    def _rows(self, camera_id, start, end, *, scope=None):
        _, where, params = scope if scope is not None else self._index_scope(camera_id)
        if not self.engine.database_path.exists():
            return
        last = None
        try:
            while True:
                after = " AND (started_at > ? OR (started_at=? AND id>?))" if last else ""
                values = [*params, _db_time_upper(start), _db_time(end)]
                if last:
                    values.extend((last[0], last[0], last[1]))
                with closing(self._db()) as db:
                    batch = db.execute(_RECORD + " WHERE " + where
                                       + " AND ended_at > ? AND started_at < ?" + after
                                       + " ORDER BY started_at,id LIMIT ?",
                                       (*values, MAX_INDEX_PAGE_SIZE)).fetchall()
                # Never hold a SQLite read cursor/transaction while a consumer
                # validates files, fetches a playlist or prepares media.
                if not batch:
                    return
                yield from batch
                last = batch[-1]["started_at"], batch[-1]["id"]
                if len(batch) < MAX_INDEX_PAGE_SIZE:
                    return
        except sqlite3.Error as exc:
            _log(
                logging.WARNING,
                "nvr_media_rows_error",
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            raise SecurityBoundaryError("NVR_INDEX_UNAVAILABLE", "录像索引尚不可用", 503) from None

    def _record(self, recording_id, camera_id=None, *, root=None):
        if not isinstance(recording_id, str) or not re.fullmatch(ID, recording_id):
            raise _denied()
        try:
            with closing(self._db()) as db:
                rec = db.execute(_RECORD + " WHERE id=?", (recording_id,)).fetchone()
        except sqlite3.Error as exc:
            _log(
                logging.WARNING,
                "nvr_media_record_error",
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            raise _denied() from None
        if rec is None or (camera_id is not None and rec["camera_id"] != camera_id):
            raise _denied()
        self._camera(rec["camera_id"])
        self._path(rec, root)
        return rec

    def _path(self, rec, root=None):
        if (not rec["ended_at"] or not rec["file_size"] or rec["format"] not in {"h264", "h265"}
                or not re.fullmatch(ID, rec["id"])):
            raise _denied()
        root = root if root is not None else self.engine.recording_root()
        path = Path(rec["file_path"])
        try:
            rel = path.relative_to(root)
            if (".." in rel.parts or len(rel.parts) < 2 or rel.parts[0] not in self._directories(rec["camera_id"])
                    or path.suffix.lower() != ".mp4"):
                raise ValueError()
            logical = self.sandbox.default_logical_root + "/" + path.relative_to(self.sandbox.data_root).as_posix()
            _, path = self.sandbox.normalize_logical_and_host_path(logical)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != rec["file_size"]:
                raise ValueError()
            return path, info
        except (OSError, ValueError, SecurityBoundaryError):
            raise _denied() from None

    def days(self, q):
        cam, month = _param(q, "cameraId"), _param(q, "month")
        try:
            if not re.fullmatch(r"\d{4}-\d\d", month):
                raise ValueError()
            first = datetime.strptime(month, "%Y-%m").replace(tzinfo=self._timezone())
            count = calendar.monthrange(first.year, first.month)[1]
            first + timedelta(days=count)
        except (ValueError, OverflowError):
            raise SecurityBoundaryError("NVR_INVALID_RANGE", "month 应为 YYYY-MM", 400) from None
        _, where, params = self._index_scope(cam)
        values = []
        for offset in range(count):
            day = first + timedelta(days=offset)
            values.extend((day.date().isoformat(), _db_time_upper(day), _db_time(day + timedelta(days=1))))
        result = {"cameraId": cam, "month": month, "days": [], **self._calendar_info(first)}
        if not self.engine.database_path.exists():
            return result
        try:
            with closing(self._db()) as db:
                # At most 31 answers; EXISTS stops on the first matching index
                # entry, rather than walking every MP4 in the requested month.
                query = ("WITH calendar(day,a,b) AS (VALUES " + ",".join("(?,?,?)" for _ in range(count))
                         + ") SELECT day FROM calendar WHERE EXISTS (SELECT 1 FROM recordings WHERE "
                         + where + " AND ended_at > calendar.a AND started_at < calendar.b) ORDER BY day")
                result["days"] = [row[0] for row in db.execute(query, (*values, *params))]
            return result
        except sqlite3.Error as exc:
            _log(
                logging.WARNING,
                "nvr_media_days_error",
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            raise SecurityBoundaryError("NVR_INDEX_UNAVAILABLE", "录像索引尚不可用", 503) from None

    @staticmethod
    def _page_cursor(value, identity):
        if value is None:
            return None
        try:
            if len(value) > 1024:
                raise ValueError()
            data = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
            if (not isinstance(data, list) or len(data) != 3 or data[0] != identity
                    or not isinstance(data[1], str) or len(data[1]) > 40
                    or not isinstance(data[2], str) or not re.fullmatch(ID, data[2])):
                raise ValueError()
            _utc(data[1])
            return data[1], data[2]
        except (ValueError, TypeError, UnicodeError):
            raise SecurityBoundaryError("NVR_INVALID_QUERY", "分页位置已失效，请刷新录像列表", 400) from None

    @staticmethod
    def _segment(rec, camera_id):
        file_url = f"media/recordings/{rec['id']}/file"
        query = urlencode({"recordingId": rec["id"], "audio": "aac"})
        return {"id": rec["id"], "cameraId": camera_id,
                "startTime": _iso(_utc(rec["started_at"])), "endTime": _iso(_utc(rec["ended_at"])),
                "durationSec": rec["duration"], "fileSize": rec["file_size"],
                "displayName": Path(rec["file_path"]).name,
                "videoCodec": "hevc" if rec["format"] == "h265" else "h264",
                "audioCodec": None, "audioSampleRate": None, "audioChannels": None, "audioKnown": False,
                "finalized": True, "playUrl": file_url + "?download=0",
                "aacHlsUrl": f"media/vod/{camera_id}/playlist.m3u8?{query}",
                "downloadUrl": file_url + "?download=1"}

    def timeline(self, q):
        camera_id = _param(q, "cameraId")
        start, end = _date_range(q, self._timezone())
        if end - start > timedelta(hours=MAX_TIMELINE_HOURS):
            raise SecurityBoundaryError("NVR_INVALID_RANGE", "一次时间轴查询最多 48 小时", 400)
        raw_limit = _param(q, "limit", str(INDEX_PAGE_SIZE))
        if not re.fullmatch(r"[1-9]\d{0,2}", raw_limit) or int(raw_limit) > MAX_INDEX_PAGE_SIZE:
            raise SecurityBoundaryError("NVR_INVALID_QUERY", "每页录像数量应为 1–200", 400)
        limit = int(raw_limit)
        root, where, params = self._index_scope(camera_id)
        identity = [camera_id, str(root), _iso(start), _iso(end)]
        # The original Hub bridge already forwards seq. Keep cursor for direct API callers.
        cursor_key = "cursor" if "cursor" in q else "seq"
        after = self._page_cursor(_param(q, cursor_key) if cursor_key in q else None, identity)
        result = {"cameraId": camera_id, "from": _iso(start), "to": _iso(end), "segments": [],
                  "coverage": [], "gaps": [], "totalRecordings": 0, "nextCursor": None, "hasMore": False,
                  **self._calendar_info(start)}
        a, b = _db_time(start), _db_time(end)
        if not self.engine.database_path.exists():
            result["gaps"] = [{"startTime": _iso(start), "endTime": _iso(end)}]
            return result
        try:
            with closing(self._db()) as db:
                # Merge intervals inside SQLite. A normal day containing 2,880
                # files is one coverage interval, not 2,880 media inspections.
                overview = db.execute(
                    "WITH bounds AS (SELECT max(started_at,?) a,min(ended_at,?) b FROM recordings WHERE "
                    + where + " AND ended_at > ? AND started_at < ?),"
                    " running AS (SELECT a,b,max(b) OVER (ORDER BY a,b ROWS BETWEEN UNBOUNDED PRECEDING"
                    " AND 1 PRECEDING) previous_end FROM bounds),"
                    " grouped AS (SELECT a,b,sum(CASE WHEN previous_end IS NULL OR a>previous_end THEN 1 ELSE 0 END)"
                    " OVER (ORDER BY a,b ROWS UNBOUNDED PRECEDING) bucket FROM running)"
                    " SELECT min(a) a,max(b) b,count(*) n FROM grouped GROUP BY bucket ORDER BY a LIMIT ?",
                    (a, b, *params, _db_time_upper(start), b, MAX_COVERAGE_INTERVALS + 1)).fetchall()
                if len(overview) > MAX_COVERAGE_INTERVALS:
                    raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "该范围断档过多，请选择更短的时间范围", 400)
                page_where = " AND (started_at > ? OR (started_at=? AND id>?))" if after else ""
                page_values = [*params, _db_time_upper(start), b]
                if after:
                    page_values.extend((after[0], after[0], after[1]))
                records = db.execute(_RECORD + " WHERE " + where + " AND ended_at > ? AND started_at < ?"
                                     + page_where + " ORDER BY started_at,id LIMIT ?",
                                     (*page_values, limit + 1)).fetchall()
            position = start
            for interval in overview:
                left, right = _utc(interval["a"]), _utc(interval["b"])
                if right <= left:
                    continue
                if left > position:
                    result["gaps"].append({"startTime": _iso(position), "endTime": _iso(left)})
                result["coverage"].append({"startTime": _iso(left), "endTime": _iso(right)})
                result["totalRecordings"] += interval["n"]
                position = max(position, right)
            if position < end:
                result["gaps"].append({"startTime": _iso(position), "endTime": _iso(end)})
            result["hasMore"] = len(records) > limit
            page = records[:limit]
            result["segments"] = [self._segment(rec, camera_id) for rec in page]
            if result["hasMore"]:
                last = page[-1]
                data = json.dumps([identity, last["started_at"], last["id"]], separators=(",", ":")).encode()
                result["nextCursor"] = base64.urlsafe_b64encode(data).rstrip(b"=").decode()
            return result
        except (sqlite3.Error, ValueError, OverflowError) as exc:
            _log(
                logging.WARNING,
                "nvr_media_timeline_error",
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            raise SecurityBoundaryError("NVR_INDEX_UNAVAILABLE", "录像索引尚不可用", 503) from None

    def prepare_download(self, body):
        if set(body) != {"recordingId", "mode"}:
            raise _denied()
        rec = self._record(body["recordingId"])
        path, info = self._path(rec)
        mode = _param(body, "mode", allowed={"original", "compat_aac"})
        if mode == "compat_aac":
            if (_utc(rec["ended_at"]) - _utc(rec["started_at"])).total_seconds() > MAX_LEGACY_CLIP_SECONDS:
                raise SecurityBoundaryError("NVR_INVALID_RANGE", "兼容导出每次最多 10 分钟，请选择较短的时间范围", 400)
            path, info = self.renditions.export(path, rec["id"], create=True, expected=info)
        inspect_original(path, info)
        return {"fileServicePath": "/pool0/data/" + path.relative_to(self.sandbox.data_root).as_posix(),
                "filename": path.name, "size": info.st_size, "mtime": int(info.st_mtime),
                "mimeType": "video/mp4",
                "browserDownloadUrl": f"media/recordings/{rec['id']}/file?download=1&mode={mode}"}

    @staticmethod
    def _connection():
        return http.client.HTTPConnection("127.0.0.1", 18125, timeout=15)

    def _fetch_playlist(self, path):
        conn_slot = getattr(self._playlist_local, "connection", None)
        if conn_slot is not None:
            return conn_slot.request_text(path, {"Connection": "keep-alive", **self.engine.api_headers()})
        try:
            with closing(self._connection()) as conn:
                conn.request("GET", path, headers=self.engine.api_headers())
                with conn.getresponse() as res:
                    if res.status != 200:
                        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "媒体引擎暂时没有可播放清单", 503)
                    data = res.read(MAX_MANIFEST + 1)
                    if len(data) > MAX_MANIFEST:
                        raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "媒体清单超出容量", 502)
                    return data.decode("utf-8")
        except (OSError, http.client.HTTPException, UnicodeError):
            raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "无法读取媒体引擎清单", 503) from None

    def _relay(self, handler, path, *, body_filter=None):
        return nvr_transport.relay(
            handler,
            self._connection(),
            path,
            self.engine.api_headers(),
            upstream_method="GET",
            body_filter=body_filter,
        )

    def _live(self, handler, cam, endpoint, q):
        camera = self._camera(cam)
        if not camera.get("enabled"):
            raise _denied()
        self.engine.recording_root()
        if not self.engine.running():
            raise SecurityBoundaryError("STREAM_UNAVAILABLE", "录像引擎尚未运行", 409)
        base = f"/api/cameras/{cam}/stream"
        quality = _param(q, "quality", "main", {"main", "sub"})
        if quality == "sub" and not camera["subUrlMasked"]:
            raise SecurityBoundaryError("STREAM_UNAVAILABLE", "未配置副码流", 409)
        if endpoint in ("ws", "flv"):
            if handler.command != "GET":
                raise _denied()
            if endpoint == "ws":
                audio_only = _param(q, "audio_only", "0", {"0", "1"})
                if audio_only == "1" and not camera["audioEnabled"]:
                    raise SecurityBoundaryError("STREAM_UNAVAILABLE", "该摄像头未启用声音", 409)
                return self._relay(handler, base + f"/ws?quality={quality}&audio_only={audio_only}")
            return self._relay(
                handler,
                base + f".flv?quality={quality}",
                body_filter=FlvStreamNormalizer(clear_audio_flag=True),
            )
        match = re.fullmatch(f"hls/({HLS_ASSET})", endpoint)
        if not match:
            raise _denied()
        asset = match[1]
        audio = _param(q, "audio", "none", {"aac", "none"})
        prefix = base + ("/sub/" if quality == "sub" else "/")
        if audio == "aac":
            if not camera["audioEnabled"]:
                raise SecurityBoundaryError("STREAM_UNAVAILABLE", "该摄像头未启用声音", 409)
            if not re.fullmatch(r"index\.m3u8|init\.mp4|seg\d+\.m4s", asset):
                raise _denied()
            directory = self.renditions.live_dir(cam, quality, start=asset == "index.m3u8")
            if not asset.endswith(".m3u8"):
                return _stream_file(handler, directory / asset, "video/mp4")
            text = self._read_manifest(directory)
        elif asset.endswith(".m3u8"):
            text = self._fetch_playlist(prefix + asset)
        else:
            return self._relay(handler, prefix + asset)

        def rewrite(uri):
            if uri.startswith(prefix):
                uri = uri[len(prefix):]
            if not re.fullmatch(HLS_ASSET, uri):
                raise _denied()
            return uri + f"?quality={quality}&audio={audio}"

        return _manifest_response(handler, _playlist_lines(text, rewrite))

    @staticmethod
    def _read_manifest(directory):
        try:
            with (directory / "index.m3u8").open("rb") as f:
                data = f.read(MAX_MANIFEST + 1)
            if len(data) <= MAX_MANIFEST:
                return data.decode("utf-8")
        except (OSError, UnicodeError):
            pass
        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "播放缓存清单尚不可用", 503)

    def _vod_playlist(self, handler, cam, q):
        audio = _param(q, "audio", "auto", {"auto", "aac", "none"})
        scope = self._index_scope(cam)
        root = scope[0]
        if "recordingId" in q:
            records = (self._record(_param(q, "recordingId"), cam, root=root),)
        else:
            start, end = _date_range(q, self._timezone())
            if end - start > timedelta(seconds=600):
                raise SecurityBoundaryError("NVR_INVALID_RANGE", "一次播放最多准备 10 分钟，请缩小范围", 400)
            records = list(islice(self._rows(cam, start, end, scope=scope), 257))
        conversion_limit = MAX_LEGACY_CLIP_SECONDS if len(records) == 1 and "recordingId" in q else 600
        if len(records) > 256 or sum((_utc(rec["ended_at"]) - _utc(rec["started_at"])).total_seconds()
                                     for rec in records) > conversion_limit:
            raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "录像范围过大，请从时间轴选择较短的播放范围", 400)
        periods = []
        leased_directories = set()
        target = 1
        manifest_size = 256
        with self._playlist_batch() as batch:
            window = deque()
            window_limit = batch.max_workers
            rec_iter = iter(records)
            input_exhausted = False

            def fill_window():
                nonlocal input_exhausted
                while not input_exhausted and len(window) < window_limit:
                    try:
                        rec = next(rec_iter)
                    except StopIteration:
                        input_exhausted = True
                        break
                    try:
                        path, info = self._path(rec, root)
                    except SecurityBoundaryError:
                        continue
                    try:
                        codec, _, _ = inspect_original(path, info)
                        mode = self._vod_mode(audio, codec)
                    except Exception as exc:
                        window.append((rec, path, info, None, None, exc))
                        input_exhausted = True
                        break
                    handle = None if mode else batch.submit(cam, rec)
                    window.append((rec, path, info, mode, handle, None))

            while True:
                fill_window()
                if not window:
                    break
                rec, path, info, mode, handle, precheck_error = window.popleft()
                if precheck_error is not None:
                    raise precheck_error
                self.renditions.extend_leases(leased_directories, seconds=180)
                rid = rec["id"]
                if mode:
                    directory = self.renditions.vod(path, mode, expected=info)
                    self.renditions.pin(directory)
                    leased_directories.add(directory)
                    self.renditions.extend_leases(leased_directories, seconds=180)
                    text = self._read_manifest(directory)

                    def rewrite(uri):
                        if not re.fullmatch(r"init\.mp4|seg\d+\.m4s", uri):
                            raise _denied()
                        return f"{rid}/{mode}-{uri}"
                else:
                    prefix, text = batch.wait(handle)

                    def rewrite(uri):
                        if not uri.startswith(prefix) or not re.fullmatch(VOD_NATIVE, uri[len(prefix):]):
                            raise _denied()
                        return f"{rid}/" + uri[len(prefix):]
                lines = _playlist_lines(text, rewrite)
                period = [f"#EXT-X-PROGRAM-DATE-TIME:{_iso(_utc(rec['started_at']))}"]
                for line in lines:
                    if line.startswith("#EXTINF:"):
                        target = max(target, math.ceil(float(line[8:].split(",")[0])))
                    if line.startswith(("#EXT-X-MAP:", "#EXTINF:")) or (line and not line.startswith("#")):
                        period.append(line)
                if len(period) > 1:
                    manifest_size += sum(len(line.encode("utf-8")) + 1 for line in period) + 32
                    if manifest_size > MAX_MANIFEST:
                        raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "播放清单超出容量，请缩小范围", 400)
                    if periods:
                        periods.append("#EXT-X-DISCONTINUITY")
                    periods.extend(period)
        if not periods:
            raise SecurityBoundaryError("NVR_RECORDINGS_EMPTY", "该时段没有已封口的录像", 404)
        self.renditions.extend_leases(leased_directories)
        return _manifest_response(handler, ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-PLAYLIST-TYPE:VOD",
                                            f"#EXT-X-TARGETDURATION:{target}", "#EXT-X-MEDIA-SEQUENCE:0",
                                            *periods, "#EXT-X-ENDLIST"])

    def _recording_playlist(self, cam, rec):
        # Date-only playlists omit archived aliases and can include other
        # recordings that started in the same second. Select the indexed ID.
        stamp = rec["started_at"].replace(" ", "T") + "Z"
        later = _iso(_utc(rec["started_at"]) + timedelta(seconds=1))
        base = f"/api/cameras/{cam}/playback/"
        query = urlencode({"recordingId": rec["id"], "start": stamp, "end": later})
        text = self._fetch_playlist(base + "playlist.m3u8?" + query)
        prefix = base + rec["id"] + "/"
        for section in text.split("#EXT-X-DISCONTINUITY"):
            if f'URI="{prefix}init.mp4"' in section:
                return prefix, "#EXTM3U\n" + section
        raise SecurityBoundaryError("NVR_PLAYLIST_UNAVAILABLE", "录像切片已变化，请刷新时间轴", 409)

    @staticmethod
    def _vod_mode(audio, codec):
        if audio == "none":
            # MiBeeNvr omits G.711 itself when building browser VOD.
            return "none" if codec not in {None, "pcm_alaw", "pcm_mulaw"} else None
        if audio == "auto" and codec == "opus":
            return None
        if codec not in {None, "aac"}:
            return "aac"
        return None

    def serve(self, handler, path, q):
        if handler.command not in ("GET", "HEAD"):
            raise _denied()
        if match := re.fullmatch(r"/media/prepared/([a-f0-9]{32})/(.+)", path):
            return self.preparations.serve(handler, *match.groups())
        if match := re.fullmatch(f"/media/live/({ID})/(.+)", path):
            return self._live(handler, *match.groups(), q)
        if match := re.fullmatch(f"/media/recordings/({ID})/file", path):
            root = self.engine.recording_root()
            rec = self._record(match[1], root=root)
            source, info = self._path(rec, root)
            mode = _param(q, "mode", "original", {"original", "compat_aac"})
            download = _param(q, "download", "0", {"0", "1"}) == "1"
            if mode == "compat_aac":
                source, info = self.renditions.export(source, rec["id"], create=False, expected=info)
            return _stream_file(handler, source, "video/mp4", download, expected=info)
        if match := re.fullmatch(f"/media/vod/({ID})/playlist\\.m3u8", path):
            self.require_history_engine()
            return self._vod_playlist(handler, match[1], q)
        if match := re.fullmatch(f"/media/vod/({ID})/({ID})/({HLS_ASSET})", path):
            self.require_history_engine()
            cam, rid, asset = match.groups()
            root = self.engine.recording_root()
            rec = self._record(rid, cam, root=root)
            source, info = self._path(rec, root)
            if cached := re.fullmatch(VOD_CACHE, asset):
                if (_utc(rec["ended_at"]) - _utc(rec["started_at"])).total_seconds() > MAX_LEGACY_CLIP_SECONDS:
                    raise SecurityBoundaryError("NVR_PLAYLIST_LIMIT", "录像范围过大，请从时间轴选择较短的播放范围", 400)
                inspect_original(source, info)
                directory = self.renditions.vod(source, cached[1], expected=info)
                self.renditions.pin(directory)
                return _stream_file(handler, directory / cached[2], "video/mp4")
            if re.fullmatch(VOD_NATIVE, asset):
                inspect_original(source, info)
                return self._relay(handler, f"/api/cameras/{cam}/playback/{rid}/{asset}")
        raise _denied()
