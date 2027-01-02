"""Bounded per-camera motion event history persistence for ManagedNvrEngine."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging

from hub.security import SecurityBoundaryError, atomic_write_private_bytes, read_private_json

MOTION_EVENTS_MAX_BYTES = 1024 * 1024
MOTION_EVENTS_MAX_PER_CAMERA = 5000


def load_motion_events(engine, log_fn):
    try:
        raw = read_private_json(
            engine.motion_events_file,
            {},
            max_bytes=MOTION_EVENTS_MAX_BYTES,
        )
    except (SecurityBoundaryError, OSError, ValueError) as exc:
        log_fn(
            logging.WARNING,
            "nvr_motion_events_load_failed",
            exc_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
        )
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded = {}
    for cam_id, items in raw.items():
        if not isinstance(cam_id, str) or not isinstance(items, list):
            continue
        valid = []
        for item in items:
            if (isinstance(item, dict) and isinstance(item.get("startTime"), str)
                    and isinstance(item.get("endTime"), str)):
                valid.append({"startTime": item["startTime"], "endTime": item["endTime"]})
        if valid:
            loaded[cam_id] = valid[-MOTION_EVENTS_MAX_PER_CAMERA:]
    return loaded


def encode_motion_events_bounded(engine) -> bytes:
    for cid in list(engine._motion_events.keys()):
        if not engine._motion_events[cid]:
            del engine._motion_events[cid]
        elif len(engine._motion_events[cid]) > MOTION_EVENTS_MAX_PER_CAMERA:
            engine._motion_events[cid] = engine._motion_events[cid][-MOTION_EVENTS_MAX_PER_CAMERA:]

    encoded = json.dumps(engine._motion_events, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    while len(encoded) > MOTION_EVENTS_MAX_BYTES and engine._motion_events:
        all_items = [
            (ev.get("endTime", ""), ev.get("startTime", ""), cid, idx)
            for cid, items in engine._motion_events.items()
            for idx, ev in enumerate(items)
        ]
        total = len(all_items)
        if total == 0:
            engine._motion_events.clear()
            encoded = b"{}"
            break
        keep_ratio = min(0.95, (MOTION_EVENTS_MAX_BYTES * 0.92) / float(len(encoded)))
        drop_count = max(1, total - int(total * keep_ratio))
        all_items.sort()
        drop_set = {(cid, idx) for _, _, cid, idx in all_items[:drop_count]}
        trimmed = {}
        for cid, items in engine._motion_events.items():
            kept = [ev for idx, ev in enumerate(items) if (cid, idx) not in drop_set]
            if kept:
                trimmed[cid] = kept
        engine._motion_events = trimmed
        encoded = json.dumps(engine._motion_events, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return encoded


def save_motion_events(engine, log_fn):
    encoded = encode_motion_events_bounded(engine)
    try:
        atomic_write_private_bytes(engine.motion_events_file, encoded)
    except (SecurityBoundaryError, OSError) as exc:
        log_fn(
            logging.WARNING,
            "nvr_motion_events_save_failed",
            exc_type=type(exc).__name__,
            error_code=getattr(exc, "code", None),
            errno=getattr(exc, "errno", None),
        )


def record_motion_event(engine, camera_id: str, started_at: datetime, ended_at: datetime, log_fn):
    start_utc = started_at.astimezone(timezone.utc)
    end_utc = ended_at.astimezone(timezone.utc)
    if end_utc <= start_utc:
        end_utc = start_utc + timedelta(seconds=1)
    start_iso = start_utc.isoformat().replace("+00:00", "Z")
    end_iso = end_utc.isoformat().replace("+00:00", "Z")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat().replace("+00:00", "Z")
    with engine._motion_lock:
        events = [e for e in engine._motion_events.get(camera_id, []) if e["endTime"] >= cutoff]
        events.append({"startTime": start_iso, "endTime": end_iso})
        events.sort(key=lambda item: (item["startTime"], item["endTime"]))
        engine._motion_events[camera_id] = events[-MOTION_EVENTS_MAX_PER_CAMERA:]
        save_motion_events(engine, log_fn)


def flush_active_motion(engine, camera_id: str | None, log_fn):
    now_utc = datetime.now(timezone.utc)
    with engine._motion_lock:
        if camera_id is not None:
            started = engine._active_motion.pop(camera_id, None)
            closing_items = [(camera_id, started)] if started is not None else []
        else:
            closing_items = list(engine._active_motion.items())
            engine._active_motion.clear()
    for cid, started in closing_items:
        engine.record_motion_event(cid, started, now_utc)


def query_motion_events(engine, camera_id: str, start: datetime, end: datetime):
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    now_utc = datetime.now(timezone.utc)
    results = []
    with engine._motion_lock:
        stored = list(engine._motion_events.get(camera_id, []))
        active_start = engine._active_motion.get(camera_id)
    for item in stored:
        try:
            ev_start = datetime.fromisoformat(item["startTime"].replace("Z", "+00:00")).astimezone(timezone.utc)
            ev_end = datetime.fromisoformat(item["endTime"].replace("Z", "+00:00")).astimezone(timezone.utc)
        except ValueError:
            continue
        if ev_end > start_utc and ev_start < end_utc:
            results.append(item)
    if active_start is not None and now_utc > start_utc and active_start < end_utc:
        results.append({
            "startTime": active_start.isoformat().replace("+00:00", "Z"),
            "endTime": max(now_utc, active_start + timedelta(seconds=1)).isoformat().replace("+00:00", "Z"),
        })
    return results
