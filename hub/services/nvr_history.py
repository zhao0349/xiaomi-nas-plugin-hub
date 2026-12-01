"""Indexed history navigation and owner-confirmed release of tracked originals."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import re
import secrets
import sqlite3
import threading
import time

from ..security import SecurityBoundaryError
from .nvr_media import _RECORD, ID, _date_range, _db_time, _denied, _iso, _param, _utc


def invalid(message):
    return SecurityBoundaryError("NVR_INVALID_QUERY", message, 400)


class RecordingHistory:
    def __init__(self, media):
        self.media = media
        self.pending = {}
        self.lock = threading.Lock()

    @contextmanager
    def _connection(self, *, writable=False):
        try:
            with closing(self.media._db(writable=writable)) as db:
                yield db
        except sqlite3.Error:
            raise SecurityBoundaryError("NVR_INDEX_UNAVAILABLE", "录像索引暂不可用，请刷新后重试", 503) from None

    def bounds(self, query):
        cam = _param(query, "cameraId")
        _, where, args = self.media._index_scope(cam)
        first, last = None, None
        if self.media.engine.database_path.exists():
            with self._connection() as db:
                first, last = db.execute("SELECT min(started_at),max(ended_at) FROM recordings WHERE " + where, args).fetchone()
        return {"cameraId": cam, "firstStart": _iso(_utc(first)) if first else None,
                "lastEnd": _iso(_utc(last)) if last else None, **self.media._calendar_info()}

    def coverage(self, query):
        cam = _param(query, "cameraId")
        start, end = _date_range(query, self.media._timezone())
        if end - start > timedelta(days=31):
            raise invalid("可视时间范围最多 31 天")
        _, where, args = self.media._index_scope(cam)
        spans = []
        if self.media.engine.database_path.exists():
            a, b = _db_time(start), _db_time(end)
            # The UI draws seconds. Merge subsecond keyframe seams in the visible
            # overview; media positioning continues to use the original timestamps.
            with self._connection() as db:
                rows = db.execute(
                    "WITH bounds AS (SELECT max(started_at,?) a,min(ended_at,?) b FROM recordings WHERE "
                    + where + " AND ended_at>? AND started_at<?),"
                    " spans AS (SELECT a,b,max(b) OVER (ORDER BY a,b ROWS BETWEEN UNBOUNDED PRECEDING"
                    " AND 1 PRECEDING) prev FROM bounds),"
                    " groups AS (SELECT a,b,sum(CASE WHEN prev IS NULL OR round((julianday(a)-julianday(prev))*86400000)>=1000"
                    " THEN 1 ELSE 0 END) OVER (ORDER BY a,b ROWS UNBOUNDED PRECEDING) grp FROM spans)"
                    " SELECT min(a),max(b) FROM groups GROUP BY grp ORDER BY min(a)", (a, b, *args, a, b))
                spans = [{"startTime": _iso(_utc(left)), "endTime": _iso(_utc(right))} for left, right in rows]
        return {"cameraId": cam, "from": _iso(start), "to": _iso(end), "coverage": spans,
                **self.media._calendar_info(start)}

    def locate(self, query):
        cam = _param(query, "cameraId")
        at = _param(query, "at" if "at" in query else "from")
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", at):
            raise invalid("定位时间需要包含时区")
        try:
            value = _db_time(datetime.fromisoformat(at.replace("Z", "+00:00")))
        except (OverflowError, ValueError):
            raise invalid("定位时间无效") from None
        _, where, args = self.media._index_scope(cam)
        rec = None
        if self.media.engine.database_path.exists():
            with self._connection() as db:
                db.execute("BEGIN")
                rec = db.execute(_RECORD + " WHERE " + where + " AND started_at<=? AND ended_at>?"
                                 " ORDER BY started_at DESC,id LIMIT 1", (*args, value, value)).fetchone()
                if rec is None:
                    rec = db.execute(_RECORD + " WHERE " + where + " AND started_at>?"
                                     " ORDER BY started_at,id LIMIT 1", (*args, value)).fetchone()
        return {"cameraId": cam, "segment": self.media._segment(rec, cam) if rec else None}

    def list(self, query):
        cam, date = _param(query, "cameraId"), _param(query, "date")
        tz = self.media._timezone()
        start, end = _date_range({"date": date}, tz)
        # Installed Hub bridges already forward seq. Keep the same pagination
        # and wall-time filters when an owner updates just the NVR package.
        if "seq" in query:
            pieces = _param(query, "seq").split(",")
            if len(pieces) != 4:
                raise invalid("分页筛选参数无效")
            query = {**dict(zip(("page", "pageSize", "hour", "minute"), pieces)), **query}
            query = {k: v for k, v in query.items() if v != ""}
        hour = _param(query, "hour") if "hour" in query else None
        minute = _param(query, "minute") if "minute" in query else None
        if hour is not None and (not re.fullmatch(r"[0-9]{1,2}", hour) or int(hour) > 23):
            raise invalid("小时必须在 0 到 23 之间")
        if minute is not None and (hour is None or not re.fullmatch(r"[0-9]{1,2}", minute) or int(minute) > 59):
            raise invalid("请选择小时及有效分钟")
        page, size = _param(query, "page", "1"), _param(query, "pageSize", "20", {"20", "50", "100"})
        if not re.fullmatch(r"[1-9][0-9]{0,8}", page):
            raise invalid("页码必须是正整数")
        page, size = int(page), int(size)
        _, where, args = self.media._index_scope(cam)
        where += " AND started_at>=? AND started_at<?"
        args.extend((_db_time(start), _db_time(end)))
        rows, count = [], 0
        if self.media.engine.database_path.exists():
            with self._connection() as db:
                if hour is not None:
                    # Scan only the index slice for this NAS date. Local wall time
                    # handles a repeated hour or missing minute at DST transitions.
                    fmt = "%H:%M" if minute is not None else "%H"
                    db.create_function("local_clock", 1, lambda stamp: _utc(stamp).astimezone(tz).strftime(fmt))
                    where += " AND local_clock(started_at)=?"
                    args.append(f"{int(hour):02d}" + (f":{int(minute):02d}" if minute is not None else ""))
                db.execute("BEGIN")
                count = db.execute("SELECT count(*) FROM recordings WHERE " + where, args).fetchone()[0]
                rows = db.execute(_RECORD + " WHERE " + where + " ORDER BY started_at,id LIMIT ? OFFSET ?",
                                  (*args, size, (page - 1) * size)).fetchall()
        return {"cameraId": cam, "date": date, "from": start.astimezone(tz).isoformat(), "to": end.astimezone(tz).isoformat(),
                "page": page, "pageSize": size, "total": count, "totalPages": (count + size - 1) // size,
                "segments": [self.media._segment(row, cam) for row in rows], **self.media._calendar_info(start)}

    def _target(self, db, cam, rid):
        root, where, args = self.media._index_scope(cam)
        row = db.execute(_RECORD + " WHERE id=? AND " + where, (rid, *args)).fetchone()
        if row is None:
            raise SecurityBoundaryError("NVR_RECORDING_MISSING", "录像条目已不存在，请刷新列表", 404)
        return str(root), row

    def require_tracked(self, records):
        # A prepared playlist may outlive an owner's confirmation to stop
        # tracking its source. Recheck one bounded set of IDs before serving it.
        by_id = {rec["id"]: rec["file_path"] for rec in records}
        with self._connection() as db:
            matched = db.execute("SELECT id,file_path FROM recordings WHERE format IN ('h264','h265')"
                                 " AND id IN (" + ",".join("?" for _ in by_id) + ")", tuple(by_id))
            if dict(matched) != by_id:
                raise _denied()

    def request(self, body, session):
        cam, rid = body.get("cameraId"), body.get("recordingId")
        if not all(isinstance(v, str) and re.fullmatch(ID, v) for v in (cam, rid)):
            raise invalid("需要有效的摄像头和录像标识")
        with self.media.engine.lock, self._connection() as db:
            root, row = self._target(db, cam, rid)
        key = secrets.token_urlsafe(24)
        now = time.monotonic()
        with self.lock:
            self.pending = {k: pending for k, pending in self.pending.items() if pending[0] > now}
            # A new confirmation in the same workbench replaces the previous one.
            self.pending[session] = (now + 120, key, root, tuple(row))
        return {"confirmationId": key, "expiresAt": int(time.time()) + 120, "recordingId": rid,
                "displayName": self.media._segment(row, cam)["displayName"]}

    def confirm(self, body, session):
        key = body.get("confirmationId")
        with self.lock:
            pending = self.pending.get(session)
            if (not pending or not isinstance(key, str) or not key.isascii()
                    or not secrets.compare_digest(pending[1], key) or pending[0] < time.monotonic()):
                raise SecurityBoundaryError("NVR_CONFIRMATION_INVALID", "确认已过期或无效，请重新选择录像", 409)
            del self.pending[session]
        original = pending[3]
        rid, cam = original[:2]
        with self.media.engine.lock, self._connection(writable=True) as db, db:
            db.execute("BEGIN IMMEDIATE")
            root, row = self._target(db, cam, rid)
            if root != pending[2] or tuple(row) != original:
                raise SecurityBoundaryError("NVR_RECORDING_CHANGED", "录像已变更，请重新确认", 409)
            # MiBee's orphan/legacy cleanup protects files by their registered path.
            # Keep the path as an archived, non-playable marker. Deleting the row
            # would let a recovery scan resurrect it or deep cleanup unlink it.
            db.execute("CREATE INDEX IF NOT EXISTS hub_untracked_path ON recordings(camera_id,file_path)"
                       " WHERE format='hub_untracked'")
            db.execute("CREATE TRIGGER IF NOT EXISTS hub_ignore_untracked BEFORE INSERT ON recordings"
                       " WHEN EXISTS(SELECT 1 FROM recordings WHERE format='hub_untracked'"
                       " AND camera_id=NEW.camera_id AND file_path=NEW.file_path)"
                       " BEGIN SELECT RAISE(IGNORE); END")
            # A retention worker may have selected this row immediately before our
            # transaction. It unlinks files only after its delete batch succeeds.
            db.execute("CREATE TRIGGER IF NOT EXISTS hub_protect_untracked BEFORE DELETE ON recordings"
                       " WHEN OLD.format='hub_untracked' BEGIN SELECT RAISE(ABORT,'retained original'); END")
            db.execute("CREATE TRIGGER IF NOT EXISTS hub_keep_untracked BEFORE UPDATE ON recordings"
                       " WHEN OLD.format='hub_untracked' BEGIN SELECT RAISE(IGNORE); END")
            db.execute("UPDATE recordings SET archived=1,format='hub_untracked' WHERE camera_id=? AND file_path=?",
                       (cam, row["file_path"]))
        return {"recordingId": rid, "deleted": True}
