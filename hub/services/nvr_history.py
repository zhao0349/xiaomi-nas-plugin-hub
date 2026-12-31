"""Indexed history navigation and owner-confirmed release of tracked originals."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import hashlib
import json
import logging
import re
import secrets
import sqlite3
import threading
import time

from ..security import SecurityBoundaryError
from .nvr_media import MAX_COVERAGE_INTERVALS, _RECORD, ID, _date_range, _db_time, _db_time_upper, _denied, _iso, _param, _utc

try:
    from .. import log_utils as _log_utils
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


BULK_TTL = 300
BULK_DELAY = 3


def invalid(message):
    return SecurityBoundaryError("NVR_INVALID_QUERY", message, 400)


class RecordingHistory:
    def __init__(self, media):
        self.media = media
        self.pending = {}
        self.bulk_pending = {}
        self.lock = threading.Lock()

    @contextmanager
    def _connection(self, *, writable=False, tz=None):
        try:
            with closing(self.media._db(writable=writable, tz=tz)) as db:
                if tz is not None:
                    db.create_function("local_clock", 1, lambda stamp: _utc(stamp).astimezone(tz).strftime("%H:%M"))
                yield db
        except sqlite3.Error as exc:
            _log(
                logging.WARNING,
                "nvr_history_index_error",
                writable=writable,
                exc_type=type(exc).__name__,
                sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                sqlite_errorname=getattr(exc, "sqlite_errorname", None),
            )
            raise SecurityBoundaryError("NVR_INDEX_UNAVAILABLE", "录像索引暂不可用，请刷新后重试", 503) from None

    def bounds(self, query):
        cam = _param(query, "cameraId")
        _, where, args = self.media._index_scope(cam)
        first, last = None, None
        if self.media.engine.database_path.exists():
            with self._connection() as db:
                # Each endpoint has a different camera/time index. Combining
                # min and max in one aggregate scans the entire camera history.
                first, last = db.execute(
                    f"SELECT (SELECT CAST(started_at AS TEXT) FROM recordings WHERE {where} ORDER BY started_at LIMIT 1),"
                    f"(SELECT CAST(ended_at AS TEXT) FROM recordings WHERE {where} ORDER BY ended_at DESC LIMIT 1)",
                    (*args, *args),
                ).fetchone()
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
                    " AND 1 PRECEDING) prev FROM bounds WHERE b>a),"
                    " groups AS (SELECT a,b,sum(CASE WHEN prev IS NULL OR round((julianday(a)-julianday(prev))*86400000)>=1000"
                    " THEN 1 ELSE 0 END) OVER (ORDER BY a,b ROWS UNBOUNDED PRECEDING) grp FROM spans)"
                    " SELECT min(a),max(b) FROM groups GROUP BY grp ORDER BY min(a) LIMIT ?",
                    (a, b, *args, _db_time_upper(start), b, MAX_COVERAGE_INTERVALS + 1)).fetchall()
                if len(rows) > MAX_COVERAGE_INTERVALS:
                    raise invalid("该范围断档过多，请选择更短的时间范围")
                spans = [{"startTime": _iso(_utc(left)), "endTime": _iso(_utc(right))}
                         for left, right in rows if _utc(right) > _utc(left)]
        motion_intervals = []
        motion_provider = getattr(self.media.engine, "motion_events", None)
        if callable(motion_provider):
            for item in motion_provider(cam, start, end):
                try:
                    m_start = max(start, _utc(item["startTime"].replace("Z", "+00:00")))
                    m_end = min(end, _utc(item["endTime"].replace("Z", "+00:00")))
                except (KeyError, TypeError, ValueError):
                    continue
                if m_end > m_start:
                    motion_intervals.append((m_start, m_end))
        cam_info = self.media._camera(cam)
        if isinstance(cam_info, dict) and cam_info.get("recordingMode") == "motion":
            for span in spans:
                m_start = _utc(span["startTime"].replace("Z", "+00:00"))
                m_end = _utc(span["endTime"].replace("Z", "+00:00"))
                if m_end > m_start:
                    motion_intervals.append((m_start, m_end))
        motion_intervals.sort(key=lambda pair: (pair[0], pair[1]))
        merged_motion = []
        for m_start, m_end in motion_intervals:
            if merged_motion and (m_start - merged_motion[-1][1]).total_seconds() < 1.0:
                if m_end > merged_motion[-1][1]:
                    merged_motion[-1] = (merged_motion[-1][0], m_end)
            else:
                merged_motion.append((m_start, m_end))
        motion_spans = [{"startTime": _iso(left), "endTime": _iso(right)} for left, right in merged_motion]
        return {"cameraId": cam, "from": _iso(start), "to": _iso(end), "coverage": spans,
                "motionEvents": motion_spans, **self.media._calendar_info(start)}

    def locate(self, query):
        cam = _param(query, "cameraId")
        at = _param(query, "at" if "at" in query else "from")
        if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", at):
            raise invalid("定位时间需要包含时区")
        try:
            value = _db_time_upper(datetime.fromisoformat(at.replace("Z", "+00:00")))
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

    def exhausted_resume(self, camera, media_end, window_end, indexed_end):
        media_end_key = _db_time_upper(media_end)
        if indexed_end <= media_end_key:
            return None
        if indexed_end > _db_time_upper(window_end):
            # A different recording may start inside the tail beyond the
            # prepared window. Only read its indexed start, never its media.
            _, where, args = self.media._index_scope(camera)
            with self._connection() as db:
                row = db.execute("SELECT CAST(started_at AS TEXT) FROM recordings WHERE " + where
                                 + " AND started_at>=? AND started_at<? AND ended_at>?"
                                 " ORDER BY started_at,id LIMIT 1",
                                 (*args, _db_time(window_end), indexed_end, media_end_key)).fetchone()
            if row:
                if row[0] <= media_end_key:
                    return _iso(media_end)
                indexed_end = row[0]
        # Python ranges use microseconds. Round up only when the index has
        # a non-zero nanosecond remainder so locate can consume this verbatim.
        resume = _utc(indexed_end)
        if indexed_end > _db_time_upper(resume):
            resume += timedelta(microseconds=1)
        return _iso(resume)

    def _day_scope(self, query):
        cam, date = _param(query, "cameraId"), _param(query, "date")
        tz = self.media._timezone()
        start, end = _date_range({"date": date}, tz)
        hour = _param(query, "hour") if "hour" in query else None
        minute = _param(query, "minute") if "minute" in query else None
        if hour is not None and (not re.fullmatch(r"[0-9]{1,2}", hour) or int(hour) > 23):
            raise invalid("小时必须在 0 至 23 之间")
        if minute is not None and (hour is None or not re.fullmatch(r"[0-9]{1,2}", minute) or int(minute) > 59):
            raise invalid("请先选择小时和有效的分钟")
        root, where, args = self.media._index_scope(cam)
        where += " AND started_at>=? AND started_at<?"
        args.extend((_db_time(start), _db_time(end)))
        if hour is not None:
            # Filter by NAS wall time inside this one indexed date. This includes
            # both occurrences of a repeated hour at a daylight-saving transition.
            clock = f"{int(hour):02d}" + (f":{int(minute):02d}" if minute is not None else "")
            where += " AND substr(local_clock(started_at),1,?)=?"
            args.extend((len(clock), clock))
        return root, tz, start, end, where, args

    def list(self, query):
        cam, date = _param(query, "cameraId"), _param(query, "date")
        # Installed Hub bridges already forward seq. Keep the same pagination
        # and wall-time filters when an owner updates just the NVR package.
        if "seq" in query:
            pieces = _param(query, "seq").split(",")
            if len(pieces) != 4:
                raise invalid("分页筛选参数无效")
            query = {**dict(zip(("page", "pageSize", "hour", "minute"), pieces)), **query}
            query = {k: v for k, v in query.items() if v != ""}
        page, size = _param(query, "page", "1"), _param(query, "pageSize", "20", {"20", "50", "100"})
        if not re.fullmatch(r"[1-9][0-9]{0,8}", page):
            raise invalid("页码必须是正整数")
        page, size = int(page), int(size)
        _, tz, start, end, where, args = self._day_scope(query)
        rows, count = [], 0
        if self.media.engine.database_path.exists():
            with self._connection(tz=tz) as db:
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
            self._protect_originals(db)
            db.execute("UPDATE recordings SET archived=1,format='hub_untracked' WHERE id=?", (rid,))
        return {"recordingId": rid, "deleted": True}

    @staticmethod
    def _protect_originals(db):
        # MiBee's orphan/legacy cleanup protects files by their registered path.
        # Keep the path as an archived, non-playable marker. Deleting the row
        # would let a recovery scan resurrect it or deep cleanup unlink it.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='hub_archive_retained_aliases'").fetchone():
            return
        # Migrate the previous camera-scoped guards. Different cameras can
        # have maintenance rows that refer to the same physical original.
        db.execute("DROP TRIGGER IF EXISTS hub_ignore_untracked")
        db.execute("DROP TRIGGER IF EXISTS hub_protect_untracked")
        db.execute("DROP TRIGGER IF EXISTS hub_protect_untracked_path")
        db.execute("DROP INDEX IF EXISTS hub_untracked_path")
        db.execute("CREATE INDEX IF NOT EXISTS hub_recording_file_path ON recordings(file_path)")
        db.execute("CREATE TRIGGER hub_ignore_untracked BEFORE INSERT ON recordings"
                   " WHEN EXISTS(SELECT 1 FROM recordings WHERE format='hub_untracked' AND file_path=NEW.file_path)"
                   " BEGIN SELECT RAISE(IGNORE); END")
        # A retention worker may have selected this row immediately before our
        # transaction. It unlinks files only after its delete batch succeeds.
        db.execute("CREATE TRIGGER hub_protect_untracked_path BEFORE DELETE ON recordings"
                   " WHEN EXISTS(SELECT 1 FROM recordings WHERE format='hub_untracked' AND file_path=OLD.file_path)"
                   " BEGIN SELECT RAISE(ABORT,'retained original'); END")
        db.execute("CREATE TRIGGER IF NOT EXISTS hub_keep_untracked BEFORE UPDATE ON recordings"
                   " WHEN OLD.format='hub_untracked' BEGIN SELECT RAISE(IGNORE); END")
        # Leave unselected aliases browsable in their original format, while
        # excluding their physical file from active retention and disk eviction.
        db.execute("CREATE TRIGGER hub_archive_retained_aliases AFTER UPDATE OF format,archived,file_path ON recordings"
                   " WHEN (NEW.format='hub_untracked' OR NEW.archived=0) AND EXISTS("
                   " SELECT 1 FROM recordings WHERE format='hub_untracked' AND file_path=NEW.file_path)"
                   " BEGIN UPDATE recordings SET archived=1 WHERE file_path=NEW.file_path AND archived=0; END")
        db.execute("UPDATE recordings SET archived=1 WHERE archived=0 AND file_path IN"
                   " (SELECT file_path FROM recordings WHERE format='hub_untracked')")

    @staticmethod
    def _bulk_filter(body):
        if not isinstance(body.get("cameraId"), str) or not isinstance(body.get("date"), str):
            raise invalid("需要摄像头和设备当地日期")
        query = {"cameraId": body["cameraId"], "date": body["date"]}
        for part in ("hour", "minute"):
            if part in body:
                if type(body[part]) is not int:
                    raise invalid("小时和分钟必须为整数")
                query[part] = str(body[part])
        return query

    @staticmethod
    def _snapshot(db, where, args):
        # Keep a constant-size token even for a whole day. Stream stable row
        # identities from one SQLite snapshot instead of sending or retaining IDs.
        fingerprint = hashlib.sha256()
        count = 0
        for row in db.execute(_RECORD + " WHERE " + where + " ORDER BY started_at,id", args):
            fingerprint.update(json.dumps(tuple(row), separators=(",", ":")).encode())
            fingerprint.update(b"\n")
            count += 1
        return count, fingerprint.digest()

    def bulk_preview(self, body, session=None):
        query = self._bulk_filter(body)
        with self.media.engine.lock:
            root, tz, _, _, where, args = self._day_scope(query)
            count, fingerprint = 0, None
            if self.media.engine.database_path.exists():
                with self._connection(tz=tz) as db:
                    if session is None:
                        count = db.execute("SELECT count(*) FROM recordings WHERE " + where, args).fetchone()[0]
                    else:
                        count, fingerprint = self._snapshot(db, where, args)
        if session is None:
            return {"count": count}
        now, issued = time.monotonic(), int(time.time() * 1000)
        with self.lock:
            self.bulk_pending = {s: p for s, p in self.bulk_pending.items()
                                 if now - p["started"] < BULK_TTL and issued < p["expiresAtMs"]}
            self.bulk_pending.pop(session, None)
            if not count:
                return {"count": 0, "challenge": None}
            if len(self.bulk_pending) >= 64:
                raise SecurityBoundaryError("NVR_CONFIRMATION_BUSY", "待确认的操作过多，请稍后重试", 429)
            challenge = {"challengeId": secrets.token_hex(16), "nonce": secrets.token_hex(32), "issuedAtMs": issued,
                         "expiresAtMs": issued + BULK_TTL * 1000, "ttlSec": BULK_TTL, "minDelaySec": BULK_DELAY}
            self.bulk_pending[session] = {**challenge, "started": now, "confirmed": False, "root": root,
                                          "filter": query, "snapshot": (count, fingerprint)}
        return {"count": count, "challenge": challenge}

    def bulk_action(self, action, body, session):
        with self.lock:
            p = self.bulk_pending.get(session)
            if p is None and action == "cancel":
                return {"cancelled": True}
            if (not p or type(body.get("issuedAtMs")) is not int or body["issuedAtMs"] != p["issuedAtMs"]
                    or any(not isinstance(body.get(k), str) or not body[k].isascii()
                           or not secrets.compare_digest(p[k], body[k]) for k in ("challengeId", "nonce"))):
                raise SecurityBoundaryError("NVR_CONFIRMATION_INVALID", "批量删除确认无效，请重新预览", 409)
            now = time.monotonic()
            if now - p["started"] >= BULK_TTL or int(time.time() * 1000) >= p["expiresAtMs"]:
                del self.bulk_pending[session]
                if action != "cancel":
                    raise SecurityBoundaryError("NVR_CONFIRMATION_EXPIRED", "批量删除确认已过期，请重新预览", 409)
                return {"cancelled": True}
            if action == "cancel":
                del self.bulk_pending[session]
                return {"cancelled": True}
            if action == "confirm":
                if body.get("confirmed") is not True:
                    del self.bulk_pending[session]
                    raise SecurityBoundaryError("NVR_CONFIRMATION_INVALID", "请明确勾选保留原片并解除索引", 409)
                p["confirmed"] = True
                return {"confirmed": True}
            if action != "submit" or not p["confirmed"]:
                raise SecurityBoundaryError("NVR_CONFIRMATION_REQUIRED", "请先勾选确认", 409)
            if now - p["started"] < BULK_DELAY:
                raise SecurityBoundaryError("NVR_CONFIRMATION_TOO_EARLY", "请等待三秒倒计时结束", 409)
            del self.bulk_pending[session]

        changed = SecurityBoundaryError("NVR_RECORDING_CHANGED", "筛选范围内的录像已变化，请重新预览", 409)
        with self.media.engine.lock:
            root, tz, _, _, where, args = self._day_scope(p["filter"])
            if root != p["root"] or not self.media.engine.database_path.exists():
                raise changed
            with self._connection(writable=True, tz=tz) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if self._snapshot(db, where, args) != p["snapshot"]:
                    raise changed
                self._protect_originals(db)
                result = db.execute("UPDATE recordings SET archived=1,format='hub_untracked' WHERE " + where, args)
                if result.rowcount != p["snapshot"][0]:
                    raise changed
                return {"count": result.rowcount}
