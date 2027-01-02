"""NVR engine configuration defaults, YAML generation, and legacy SHM cleanup."""

from __future__ import annotations

import contextlib
from datetime import datetime
from functools import lru_cache
import logging
import os
from pathlib import Path
import re
import stat
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from hub.security import SecurityBoundaryError
from .alerts import normalize_alert_config
from .recording_rules import native_schedule
from .rtsp import _connect_url

ENGINE_HOST = "127.0.0.1"
ENGINE_PORT = 18125


@lru_cache(maxsize=1)
def _selectable_time_zones():
    return frozenset((available_timezones() - {"localtime", "posixrules", "Factory"}) | {"UTC"})


def _device_time_zone():
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    for path in ("/etc/timezone", "/etc/TZ"):
        with contextlib.suppress(OSError):
            candidates.append(Path(path).read_text().strip())
    with contextlib.suppress(OSError, ValueError, IndexError):
        candidates.append(str(Path("/etc/localtime").resolve()).split("/zoneinfo/", 1)[1])
    for name in candidates:
        if name:
            try:
                ZoneInfo(name)
                return name
            except (ZoneInfoNotFoundError, ValueError):
                pass
    # OpenWrt can configure libc with a POSIX constant-offset string (CST-8)
    # without an IANA symlink. Etc/GMT uses that same reversed sign convention.
    for name in candidates:
        offset = re.fullmatch(r"(?:[A-Za-z]{3,}|<[^>]+>)([+-]?)(\d{1,2})(?::00(?::00)?)?", name)
        if offset and int(offset[2]) <= 14:
            hours = int(offset[2]) * (-1 if offset[1] == "-" else 1)
            return "UTC" if hours == 0 else f"Etc/GMT{hours:+d}"
    # A copied /etc/localtime still tells libc the correct local offset. Avoid
    # silently turning this NAS's +08:00 wall clock into UTC in that case.
    offset = datetime.now().astimezone().utcoffset()
    if offset is not None and offset.total_seconds() % 3600 == 0:
        hours = -int(offset.total_seconds() / 3600)
        if abs(hours) <= 14:
            return "UTC" if hours == 0 else f"Etc/GMT{hours:+d}"
    return "UTC"


def _archive_component(channel, name):
    # Channel prefix disambiguates cameras and Windows reserved basenames.
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", name).strip(" .") or "摄像头"
    clean = clean[:48].rstrip(" .") or "摄像头"
    return f"{channel:02d}-{clean}"


def _archive_defaults(config):
    if not config.get("deviceTimeZone"):
        config["deviceTimeZone"] = _device_time_zone()
    config.setdefault("segmentSeconds", 30)
    config.setdefault("maxArchiveGb", None)
    config["alerts"] = normalize_alert_config(None, config.get("alerts"), validate_webhook=False)
    config.setdefault("nextArchiveChannel", 1)
    for row in config["cameras"].values():
        if not row.get("archiveChannel"):
            row["archiveChannel"] = config["nextArchiveChannel"]
        config["nextArchiveChannel"] = max(config["nextArchiveChannel"], row["archiveChannel"] + 1)
        directory = _archive_component(row["archiveChannel"], row["name"])
        directories = row.setdefault("archiveDirectories", [row["id"]])
        if directory not in directories:
            directories.append(directory)
        row["archiveDirectory"] = directory



def _camera_activity(live):
    online = live.get("status") == "recording"
    recording = online and live.get("is_recording") is True
    return {"online": online, "recording": recording,
            "motionListening": online and not recording and live.get("motion_listening") is True}


def _motion_setting(row):
    return row.get("motionSensitivity", "medium") if row.get("recordingMode") == "motion" else ""



def build_engine_yaml(engine, root):
    cameras = []
    for row in engine.config["cameras"].values():
        if not row["enabled"] or not row.get("encoding"):
            continue
        streams = engine._streams(row)
        cameras.append({
            "id": row["id"], "name": row["name"], "protocol": "rtsp", "encoding": row["encoding"],
            "url": _connect_url(streams["main"], userinfo=False),
            "username": streams["main"]["username"], "password": streams["main"]["password"],
            "sub_stream_url": _connect_url(streams["sub"], userinfo=True) if streams["sub"] else "",
            "audio_enabled": row["audioEnabled"], "audio_in_recordings": row["audioEnabled"],
            "recording_enabled": row["recordingEnabled"], "recording_mode": "continuous",
            "hub_motion_sensitivity": _motion_setting(row),
            **({"recording_schedule": native_schedule(row["recordingRules"])} if row.get("recordingRules") else {}),
            "segment_duration": f"{engine.config['segmentSeconds']}s",
            **({"archive_directory": row["archiveDirectory"],
                "archive_directories": row["archiveDirectories"],
                "wall_clock_segments": True} if engine.archive_layout_available else {}),
        })
    camera_retentions = [
        row["retentionDays"]
        for row in engine.config["cameras"].values()
        if isinstance(row.get("retentionDays"), int) and row["retentionDays"] >= 1
    ]
    effective_retention_days = max([engine.config["retentionDays"], *camera_retentions])
    return {
        "timezone": engine.config["deviceTimeZone"],
        "server": {"listen": f"{ENGINE_HOST}:{ENGINE_PORT}", "rtsp": {"enabled": False},
                   "discovery": {"mdns": {"enabled": False}, "udp": {"enabled": False}}},
        "storage": {"root_dir": str(root), "db_path": str(engine.child_state / engine.database_path.name)},
        "cleanup": {"retention_days": effective_retention_days,
                    "disk_threshold_percent": engine.config["diskThresholdPercent"]},
        "merge": {"enabled": False, "rolling_enabled": False},
        "auth": {"username": "nvr-internal", "password": engine.secrets["password"], "local_bypass": False},
        "api_keys": [{"name": "nvr-internal", "key": engine.secrets["key"]}],
        "ftp": {"enabled": False}, "webdav": {"enabled": False},
        "update": {"enabled": False, "auto_apply": False}, "hls": {"low_latency": False},
        "time_sync": {"sntp": {"enabled": False}, "auto": {"enabled": False}},
        "auto_discover": {"enabled": False}, "camera_onboarding": {"enabled": False},
        "credential_probe": {"enabled": False}, "p2p": {"enabled": False},
        "cameras": cameras,
    }


def find_legacy_shm_matches(engine, shm_dir: Path | None = None):
    target_dir = Path(shm_dir) if shm_dir is not None else engine._legacy_shm_dir
    try:
        if target_dir.is_symlink() or not target_dir.is_dir():
            return []
    except OSError:
        return []
    candidates = []
    seen_indexes = set()
    index_paths = [index for _, index in engine.recording_indexes()] + [engine.database_path]
    for index in index_paths:
        key = str(index)
        if key in seen_indexes:
            continue
        seen_indexes.add(key)
        try:
            if index.is_symlink():
                continue
            db_stat = os.lstat(index)
        except OSError:
            continue
        if not stat.S_ISREG(db_stat.st_mode):
            continue
        name = f"sqlite-shm-{db_stat.st_ino:x}-{db_stat.st_dev:x}"
        shm_path = target_dir / name
        try:
            shm_stat = os.lstat(shm_path)
        except OSError:
            continue
        if not stat.S_ISREG(shm_stat.st_mode):
            continue
        candidates.append((shm_path, name, shm_stat.st_size))
    return candidates


def clear_legacy_shm_files(engine, log_fn, *, shm_dir: Path | None = None):
    matches = find_legacy_shm_matches(engine, shm_dir=shm_dir)
    cleared = 0
    for shm_path, name, _ in matches:
        try:
            os.unlink(shm_path)
            cleared += 1
        except FileNotFoundError:
            continue
        except OSError as exc:
            log_fn(
                logging.WARNING,
                "nvr_legacy_shm_clear_failed",
                shm_name=name,
                errno=exc.errno,
            )
            raise SecurityBoundaryError("NVR_LEGACY_SHM_CLEAR_FAILED", "清理旧版索引残留失败，请稍后重试", 500) from None
    status = engine.legacy_shm_status(shm_dir=shm_dir)
    if cleared:
        log_fn(logging.INFO, "nvr_legacy_shm_cleared", persist=True, cleared=cleared, remaining=status["count"])
    return {"cleared": cleared, "legacyShm": status}
