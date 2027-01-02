"""Keep-alive HTTP connection and bounded sliding-window batch fetcher for NVR playlists."""

from __future__ import annotations

from concurrent.futures import CancelledError
import http.client
import threading

from hub.security import SecurityBoundaryError
from .media_helpers import MAX_MANIFEST

PLAYLIST_FETCH_WORKERS = 4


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
