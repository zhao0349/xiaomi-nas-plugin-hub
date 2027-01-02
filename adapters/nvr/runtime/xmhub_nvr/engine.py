"""Owner-scoped MiBeeNvr supervisor and explicit RTSP camera inputs."""

from __future__ import annotations

import contextlib
import copy
from datetime import datetime, timezone
import http.client
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit

from hub.security import (
    DataPoolSandbox, SecurityBoundaryError, atomic_write_private_json, ensure_private_dir, read_private_json,
    resolve_data_owner_identity,
)
from .alerts import DEFAULT_OFFLINE_GRACE_SECONDS, NvrAlertManager, normalize_alert_config
from .engine_config import (
    ENGINE_HOST,
    ENGINE_PORT,
    _archive_defaults,
    _camera_activity,
    _motion_setting,
    _selectable_time_zones,
    build_engine_yaml,
    clear_legacy_shm_files,
    find_legacy_shm_matches,
)
from . import onvif as _onvif
from .motion_events import (
    MOTION_EVENTS_MAX_BYTES as MOTION_EVENTS_MAX_BYTES,
    MOTION_EVENTS_MAX_PER_CAMERA as MOTION_EVENTS_MAX_PER_CAMERA,
    encode_motion_events_bounded,
    flush_active_motion,
    load_motion_events,
    query_motion_events,
    record_motion_event,
    save_motion_events,
)
from .quota import NvrQuotaPruner
from .recording_rules import changed_rules, native_schedule
from .rtsp import (
    CODECS,
    _bool,
    _concat_input,
    _int,
    _invalid,
    _masked,
    _probe_pair,
    _stream_fields,
    _text,
)
from .sqlite import NvrSqliteBridgePool, open_nvr_sqlite

try:
    from hub import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("nvr")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


STORAGE_CACHE_SECONDS = 30
LIVE_CACHE_SECONDS = 2
LIVE_STARTUP_GRACE_SECONDS = 10


class _EngineResponseError(SecurityBoundaryError):
    def __init__(self, http_status):
        super().__init__("ENGINE_API_FAILED", f"引擎返回 HTTP {http_status}", 502)
        self.http_status = http_status


class ManagedNvrEngine:
    def __init__(
        self,
        state_dir: Path,
        sandbox: DataPoolSandbox,
        binary: Path,
        *,
        notification_reporter=None,
        webhook_sender=None,
        locked_ids_provider=None,
        offline_grace_sec: float = DEFAULT_OFFLINE_GRACE_SECONDS,
    ):
        self.state_dir = ensure_private_dir(Path(state_dir))
        # systemd binds exactly this directory at a traversable path in its
        # private mount namespace. The original backup parents can remain 0700.
        self.child_state = Path(os.environ.get("NVR_ENGINE_STATE", self.state_dir))
        self.sandbox = sandbox
        self.binary = Path(binary)
        self.lock = threading.RLock()
        self.config_file = self.state_dir / "plugin-config.json"
        self.secrets_file = self.state_dir / "nvr-secrets.json"
        self.yaml_file = self.state_dir / "mibee-nvr.yaml"
        self.motion_events_file = self.state_dir / "motion-events.json"
        self.config = read_private_json(self.config_file, {
            "recordingDir": "", "knownLibraries": [], "retentionDays": 30, "diskThresholdPercent": 85,
            "maxArchiveGb": None, "desiredRunning": False, "cameras": {},
        })
        original = copy.deepcopy(self.config)
        _archive_defaults(self.config)
        if self.config != original:
            atomic_write_private_json(self.config_file, self.config)
        self.engine_version = "v0.15.0"
        self.sql_bridge_available = False
        try:
            capability = json.loads(self.binary.with_name("mibee-nvr.capabilities.json").read_text())
            self.archive_layout_available = capability.get("humanArchive") == 1
            self.sql_bridge_available = capability.get("sqlBridge") == 1
            if self.archive_layout_available:
                self.engine_version = capability.get("version", self.engine_version)
        except (OSError, ValueError, AttributeError):
            self.archive_layout_available = False
            self.sql_bridge_available = False
        self.sqlite_bridge = NvrSqliteBridgePool(self.binary, self.state_dir, self.child_state, self.sandbox)
        self._legacy_shm_dir = Path("/dev/shm")
        self._storage_lock = threading.Lock()
        self._storage_cache = None
        self._live_lock = threading.Lock()
        self._live_cache = None
        self._live_failure = None
        self._metrics_lock = threading.Lock()
        self._motion_lock = threading.Lock()
        self._motion_events = self._load_motion_events()
        self._active_motion: dict[str, datetime] = {}
        self._last_live_poll = 0.0
        self._last_quota_prune = 0.0
        self._live_poll_interval = 5.0
        self._quota_prune_interval = 60.0
        self.alert_manager = NvrAlertManager(
            self.alerts_config,
            notification_reporter=notification_reporter,
            webhook_sender=webhook_sender,
            offline_grace_sec=offline_grace_sec,
        )
        self.quota_pruner = NvrQuotaPruner(self, locked_ids_provider=locked_ids_provider)
        self.secrets = read_private_json(self.secrets_file)
        if self.secrets is None:
            self.secrets = {"key": "mbv_" + secrets.token_hex(24), "password": secrets.token_urlsafe(32),
                            "streams": {}}
            atomic_write_private_json(self.secrets_file, self.secrets)
        self.process = None
        self.started = 0.0
        self.cpu_sample = None
        self.last_error = ""
        self.failure_detail = ""
        self.log_reader = None
        self.next_attempt = 0.0
        self.retry_delay = 2
        self.shutdown = threading.Event()
        self.monitor = None

    def api_headers(self):
        return {"Authorization": "Bearer " + self.secrets["key"]}

    def api_json(self, path, *, update=None):
        if not path.startswith("/api/") or "\r" in path or "\n" in path:
            raise _invalid("无效的引擎 API 路径")
        conn = http.client.HTTPConnection(ENGINE_HOST, ENGINE_PORT, timeout=3)
        try:
            headers = self.api_headers()
            if update is None:
                conn.request("GET", path, headers=headers)
            else:
                headers["Content-Type"] = "application/json"
                conn.request("PUT", path, body=json.dumps(update).encode(), headers=headers)
            response = conn.getresponse()
            if response.status != 200:
                raise _EngineResponseError(response.status)
            data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError
            return json.loads(data)
        except (OSError, http.client.HTTPException, ValueError):
            raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "无法读取引擎响应", 503) from None
        finally:
            conn.close()

    def _row(self, camera_id):
        if not isinstance(camera_id, str) or camera_id not in self.config["cameras"]:
            raise SecurityBoundaryError("CAMERA_NOT_FOUND", "找不到指定摄像头", 404)
        return self.config["cameras"][camera_id]

    def _streams(self, row):
        return self.secrets["streams"][row["streamRef"]]

    def _public_camera(self, row, live):
        streams = self._streams(row)
        result = {key: copy.deepcopy(row[key]) for key in
                  ("id", "name", "enabled", "recordingEnabled", "audioEnabled", "probed")}
        result.update(archiveChannel=row.get("archiveChannel"),
                      archiveDirectory=row.get("archiveDirectory"),
                      archiveLayoutAvailable=self.archive_layout_available,
                      recordingMode=row.get("recordingMode", "continuous"),
                      motionSensitivity=row.get("motionSensitivity", "medium"),
                      retentionDays=row.get("retentionDays"),
                      recordingRules=copy.deepcopy(row.get("recordingRules", [])))
        for key in ("main", "sub"):
            result[key + "UrlMasked"] = _masked(streams[key])
            result["has" + key.title() + "Credentials"] = bool(streams[key].get("username"))
        result.update(_camera_activity(live))
        return result

    def camera(self, camera_id):
        with self.lock:
            return self._public_camera(self._row(camera_id), {})

    def _with_live_activity(self, camera):
        with self.lock:
            pid = self.process.pid if self.process is not None and self._alive() else None
        if pid is not None:
            live, _ = self._live_summary(pid)
            camera.update(_camera_activity(live.get(camera["id"], {})))
        return camera

    def rtsp_input(self, camera_id, quality):
        with self.lock:
            row = self._row(camera_id)
            stream = self._streams(row).get(quality)
            if not row["enabled"] or not stream:
                raise SecurityBoundaryError("STREAM_UNAVAILABLE", "摄像头或所选码流不可用", 404)
            return _concat_input(stream)

    @property
    def device_time_zone(self):
        with self.lock:
            return self.config["deviceTimeZone"]

    def recording_directories(self, camera_id):
        with self.lock:
            row = self._row(camera_id)
            return tuple(row.get("archiveDirectories", [camera_id]))

    def recording_root(self):
        with self.lock:
            library = self.config["recordingDir"]
        if not library:
            raise SecurityBoundaryError("STORAGE_NOT_CONFIGURED", "请先选择专用录像目录", 409)
        logical, root = self.sandbox.require_existing_host_dir(library)
        if logical == self.sandbox.default_logical_root:
            raise _invalid("不能将机主数据根目录用作录像库")
        return root

    @property
    def database_path(self):
        """v0.15.0 cleanup considers every row in its DB, including absolute paths."""
        with self.lock:
            library = self.config["recordingDir"]
            index = self.config["knownLibraries"].index(library) if library else 0
            return self._library_database(index)

    def _library_database(self, index):
        return self.state_dir / (f"nvr-library-{index + 1}.db" if index else "nvr.db")

    def open_sqlite(self, db_path=None, *, writable=False, tz=None, timeout_ms=15000):
        target = self.database_path if db_path is None else Path(db_path)
        return open_nvr_sqlite(self, target, writable=writable, tz=tz, timeout_ms=timeout_ms)

    def _legacy_shm_matches(self, shm_dir: Path | None = None):
        return find_legacy_shm_matches(self, shm_dir=shm_dir)

    def legacy_shm_status(self, *, shm_dir: Path | None = None):
        matches = self._legacy_shm_matches(shm_dir=shm_dir)
        return {
            "count": len(matches),
            "files": [{"name": name, "sizeBytes": size} for _, name, size in matches],
        }

    def clear_legacy_shm(self, *, shm_dir: Path | None = None):
        return clear_legacy_shm_files(self, _log, shm_dir=shm_dir)

    def recording_indexes(self):
        with self.lock:
            return [(library, self._library_database(index))
                    for index, library in enumerate(self.config["knownLibraries"])]

    def storage_time_zones(self):
        return {"timeZones": sorted(_selectable_time_zones() | {self.device_time_zone})}

    def running(self):
        with self.lock:
            return self._alive()

    def _alive(self):
        if self.process is not None:
            code = self.process.poll()
            if code is None:
                if time.monotonic() - self.started > 60:
                    self.retry_delay = 2
                return True
            self.process = None
            if self.log_reader is not None:
                self.log_reader.join(timeout=1)
            _log(
                logging.WARNING,
                "nvr_engine_unexpected_exit",
                persist=True,
                rc=code,
                detail=self.failure_detail or None,
            )
            reason = f"（{self.failure_detail}）" if self.failure_detail else ""
            self._backoff(f"MiBeeNvr 意外退出，退出码 {code}{reason}")
            self.alert_manager.notify_engine_exit(code, self.failure_detail)
        return False

    def _backoff(self, message):
        self.last_error = message
        self.next_attempt = time.monotonic() + self.retry_delay
        self.retry_delay = min(300, self.retry_delay * 2)

    def _capture_failure(self, pipe):
        # Upstream messages can contain the entire RTSP URL. Keep only known
        # failure categories, never log or return the original line.
        categories = (
            (b"address already in use", "引擎端口被占用"),
            (b"permission denied", "引擎访问所需文件或目录时被拒绝"),
            (b"unable to open database", "无法打开引擎数据库"),
            (b"no space left", "写入时存储空间不足"),
            (b"config validation", "上游配置校验失败"),
        )
        with pipe:
            for line in iter(lambda: pipe.readline(4096), b""):
                if b"level=ERROR" in line:
                    for marker, message in categories:
                        if marker in line:
                            self.failure_detail = message
                            break

    def _yaml(self, root):
        return build_engine_yaml(self, root)

    def _start(self):
        if self.shutdown.is_set():
            raise SecurityBoundaryError("ENGINE_STOPPING", "录像服务正在关闭", 503)
        if self._alive():
            return
        root = self.recording_root()
        if not self.binary.is_file():
            raise SecurityBoundaryError("ENGINE_MISSING", "缺少发行包内的 MiBeeNvr 引擎", 503)
        identity = resolve_data_owner_identity(self.sandbox.data_root)
        if os.name == "posix" and not identity:
            raise SecurityBoundaryError("DATA_POOL_OWNER_UNKNOWN", "无法解析机主身份和附加组", 409)
        if not self.child_state.is_dir() or not self.child_state.samefile(self.state_dir):
            raise SecurityBoundaryError("ENGINE_STATE_UNAVAILABLE", "引擎私有目录未挂载", 503)
        # The upstream fallback could otherwise reopen a previous library or a
        # deleted camera if the newly authorized configuration fails validation.
        self.yaml_file.with_suffix(".yaml.last-good").unlink(missing_ok=True)
        # JSON is valid YAML. Using a real encoder preserves credentials as scalar strings.
        atomic_write_private_json(self.yaml_file, self._yaml(root))
        kwargs = {}
        if identity:
            uid, gid, groups = identity
            os.chown(self.state_dir, uid, gid, follow_symlinks=False)
            os.chown(self.yaml_file, uid, gid, follow_symlinks=False)
            kwargs.update(user=uid, group=gid, extra_groups=groups, umask=0o007)
        environment = {"HOME": str(self.child_state), "NVR_DATA_DIR": str(self.child_state),
                       "GOMEMLIMIT": "384MiB", "PATH": "/usr/bin:/bin", "TZ": self.config["deviceTimeZone"]}
        if self.archive_layout_available:
            # The marked source build runs behind the Hub's complete frontend.
            # MiBee requires an explicit opt-in when its own web UI is absent.
            environment["NVR_ALLOW_EMPTY_UI"] = "1"
            # Keep the MP4 metadata check without re-decoding a closed recording in the background.
            environment["NVR_HUB_QUICK_AUDIT_ONLY"] = "1"
        try:
            self.process = subprocess.Popen(
                [str(self.binary), "-config", str(self.child_state / self.yaml_file.name)], cwd=self.child_state, shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                env=environment,
                **kwargs,
            )
        except OSError as exc:
            self.last_error = f"MiBeeNvr 启动失败 (errno {exc.errno})"
            _log(logging.ERROR, "nvr_engine_start_failed", errno=exc.errno)
            raise SecurityBoundaryError("ENGINE_START_FAILED", self.last_error, 503) from None
        self.last_error = ""
        self.failure_detail = ""
        self.log_reader = threading.Thread(target=self._capture_failure, args=(self.process.stdout,),
                                           name="nvr-engine-output", daemon=True)
        self.log_reader.start()
        self.cpu_sample = None
        self.started = time.monotonic()
        _log(
            logging.INFO,
            "nvr_engine_started",
            persist=True,
            camera_count=len(self.config.get("cameras") or {}),
        )

    def _stop(self):
        if self._alive():
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
                self.last_error = "引擎未在 20 秒内完成封口，已终止"
                _log(logging.WARNING, "nvr_engine_kill_forced")
            self.process = None
            if self.log_reader is not None:
                self.log_reader.join(timeout=1)
            _log(logging.INFO, "nvr_engine_stopped", persist=True)

    def restore(self):
        with self.lock:
            if self.monitor is None:
                self.monitor = threading.Thread(target=self._supervise, name="nvr-engine", daemon=True)
                self.monitor.start()

    def _supervise(self):
        while not self.shutdown.is_set():
            pid = None
            with self.lock:
                alive = self._alive()
                if alive and self.process is not None:
                    pid = self.process.pid
                elif self.config["desiredRunning"] and not alive and time.monotonic() >= self.next_attempt:
                    try:
                        self._start()
                        if self.process is not None:
                            pid = self.process.pid
                    except SecurityBoundaryError as exc:
                        _log(
                            logging.WARNING,
                            "nvr_engine_backoff",
                            error_code=getattr(exc, "code", None),
                            delay_sec=self.retry_delay,
                        )
                        self._backoff(exc.message)
                    except OSError as exc:
                        _log(
                            logging.WARNING,
                            "nvr_engine_backoff",
                            exc_type=type(exc).__name__,
                            errno=exc.errno,
                            delay_sec=self.retry_delay,
                        )
                        self._backoff(f"引擎恢复失败 (errno {exc.errno})")
            now = time.monotonic()
            if pid is not None and (now - self._last_live_poll) >= self._live_poll_interval:
                self._last_live_poll = now
                self._live_summary(pid)
            if pid is not None and (now - self._last_quota_prune) >= self._quota_prune_interval:
                self._last_quota_prune = now
                self.quota_pruner.prune_once()
            self.shutdown.wait(1)

    def close(self):
        self.shutdown.set()
        self._flush_active_motion()
        with self.lock:
            self._stop()
        if self.monitor is not None:
            self.monitor.join()
        self.alert_manager.close()
        self.sqlite_bridge.close()

    def set_locked_ids_provider(self, provider):
        self.quota_pruner.set_locked_ids_provider(provider)

    def invalidate_storage_cache(self):
        self._storage_cache = None

    def alerts_config(self):
        with self.lock:
            return copy.deepcopy(normalize_alert_config(None, self.config.get("alerts"), validate_webhook=False))

    def configure_alerts(self, payload):
        with self.lock:
            cfg = copy.deepcopy(self.config)
            cfg["alerts"] = normalize_alert_config(payload, cfg.get("alerts"), validate_webhook=True)
            if cfg != self.config:
                self._persist(cfg, restart=False)
            alerts = copy.deepcopy(cfg["alerts"])
        return {"alerts": alerts}

    def _load_motion_events(self):
        return load_motion_events(self, _log)

    def _encode_motion_events_bounded_locked(self) -> bytes:
        return encode_motion_events_bounded(self)

    def _save_motion_events_locked(self) -> None:
        save_motion_events(self, _log)

    def record_motion_event(self, camera_id: str, started_at: datetime, ended_at: datetime) -> None:
        record_motion_event(self, camera_id, started_at, ended_at, _log)

    def _flush_active_motion(self, camera_id: str | None = None) -> None:
        flush_active_motion(self, camera_id, _log)

    def motion_events(self, camera_id: str, start: datetime, end: datetime):
        return query_motion_events(self, camera_id, start, end)

    def _observe_live_cameras(self, live: dict[str, Any]):
        with self.lock:
            cameras = [
                (
                    cid,
                    str(row.get("name") or cid),
                    bool(row.get("enabled")),
                    row.get("recordingMode", "continuous"),
                )
                for cid, row in self.config["cameras"].items()
            ]
            started = self.started
        within_startup_grace = started > 0 and (time.monotonic() - started) < LIVE_STARTUP_GRACE_SECONDS
        now_utc = datetime.now(timezone.utc)
        for cam_id, cam_name, enabled, rec_mode in cameras:
            activity = _camera_activity(live.get(cam_id, {}))
            if not within_startup_grace or activity["online"] or not enabled:
                self.alert_manager.observe_camera_status(
                    cam_id,
                    cam_name,
                    enabled=enabled,
                    online=activity["online"],
                )
            if rec_mode == "motion" and enabled:
                if activity["recording"]:
                    started_new = False
                    with self._motion_lock:
                        if cam_id not in self._active_motion:
                            self._active_motion[cam_id] = now_utc
                            started_new = True
                    if started_new:
                        self.alert_manager.notify_motion_detected(
                            cam_id,
                            cam_name,
                            started_at=now_utc.isoformat().replace("+00:00", "Z"),
                        )
                else:
                    self._flush_active_motion(cam_id)
            else:
                self._flush_active_motion(cam_id)

    def _persist(self, config, *, restart):
        running = self._alive() and restart
        if running:
            self._stop()
        try:
            atomic_write_private_json(self.config_file, config)
            self.config = config
            self._storage_cache = None
            self._live_cache = None
            if restart and not running:
                self.yaml_file.unlink(missing_ok=True)
                self.yaml_file.with_suffix(".yaml.last-good").unlink(missing_ok=True)
        finally:
            if running:
                self._start()

    def configure_storage(self, payload):
        with self.lock:
            raw = _text(payload.get("recordingDir"), 4096)
            logical, root = self.sandbox.require_existing_host_dir(raw)
            if root == self.sandbox.data_root:
                raise _invalid("请选择专用子目录")
            cfg = copy.deepcopy(self.config)
            cfg["retentionDays"] = _int(payload.get("retentionDays"), 1, 3650)
            cfg["diskThresholdPercent"] = _int(payload.get("diskThresholdPercent"), 50, 99)
            if "maxArchiveGb" in payload:
                raw_gb = payload["maxArchiveGb"]
                if raw_gb is None or raw_gb == 0:
                    cfg["maxArchiveGb"] = None
                else:
                    cfg["maxArchiveGb"] = _int(raw_gb, 1, 100000)
            if "segmentSeconds" in payload:
                cfg["segmentSeconds"] = _int(payload["segmentSeconds"], 30, 600)
            if "deviceTimeZone" in payload:
                zone = _text(payload["deviceTimeZone"], 100)
                if not zone or (zone != cfg["deviceTimeZone"] and zone not in _selectable_time_zones()):
                    raise _invalid("请选择 NAS 支持的时区")
                cfg["deviceTimeZone"] = zone
            if logical not in cfg["knownLibraries"]:
                if any(logical.startswith(old + "/") or old.startswith(logical + "/") for old in cfg["knownLibraries"]):
                    raise _invalid("录像库不能互相嵌套")
                if any(root.iterdir()):
                    raise SecurityBoundaryError("LIBRARY_NOT_EMPTY", "新录像库须使用专用空目录", 409)
                cfg["knownLibraries"].append(logical)
            cfg["recordingDir"] = logical
            if cfg != self.config:
                self._persist(cfg, restart=True)
        return {"storage": self._storage()[0]}

    def action(self, action):
        with self.lock:
            if action not in ("start", "stop", "restart"):
                raise _invalid("无效引擎操作")
            cfg = dict(self.config, desiredRunning=action != "stop")
            # Preserve the existing process if writing the new intent fails.
            self._persist(cfg, restart=False)
            self.retry_delay = 2
            if action in ("stop", "restart"):
                self._stop()
            if action == "stop":
                self.last_error = ""
            if action != "stop":
                try:
                    self._start()
                except SecurityBoundaryError as exc:
                    self.last_error = exc.message
                    raise
        return {"engine": self.state()["engine"]}

    def _inputs(self, payload, previous, *, probe=False):
        return {key: _stream_fields(payload, key, previous.get(key, {}), probe=probe) for key in ("main", "sub")}

    def probe_camera(self, payload):
        with self.lock:
            row = self._row(payload["cameraId"]) if payload.get("cameraId") else None
            previous = self._streams(row) if row else {}
        streams = self._inputs(payload, previous, probe=True)
        return {"probed": _probe_pair(streams)}

    def saved_camera_hosts(self) -> dict[str, dict[str, str]]:
        hosts: dict[str, dict[str, str]] = {}
        with self.lock:
            for row in self.config["cameras"].values():
                streams = self._streams(row)
                main_url = (streams.get("main") or {}).get("url", "")
                if not main_url:
                    continue
                host = (urlsplit(main_url).hostname or "").strip().lower()
                if host and host not in hosts:
                    hosts[host] = {"id": row["id"], "name": row["name"]}
        return hosts

    def discover_cameras(self, payload):
        return _onvif.discover_cameras(payload, existing_hosts=self.saved_camera_hosts())

    def resolve_onvif_camera(self, payload):
        return _onvif.resolve_onvif_camera(payload)

    def _write_streams(self, streams):
        atomic_write_private_json(self.secrets_file, dict(self.secrets, streams=streams))
        self.secrets["streams"] = streams

    def _prune_streams(self):
        refs = {row["streamRef"] for row in self.config["cameras"].values()}
        streams = self.secrets["streams"]
        if refs != streams.keys():
            self._write_streams({key: streams[key] for key in refs})

    def save_camera(self, payload):
        with self.lock:
            old = self._row(payload["id"]) if payload.get("id") else {}
            previous = self._streams(old) if old else {}
        name = _text(payload.get("name", old.get("name")), 120).strip()
        if not name:
            raise _invalid("请输入摄像头名称")
        camera_id = old.get("id") or "cam-" + secrets.token_hex(8)
        row = dict(copy.deepcopy(old), id=camera_id, name=name)
        for key in ("enabled", "recordingEnabled", "audioEnabled"):
            row[key] = _bool(payload.get(key, old.get(key, True)))
        if "retentionDays" in payload:
            raw_ret = payload["retentionDays"]
            if raw_ret is None or raw_ret == "":
                row.pop("retentionDays", None)
            else:
                row["retentionDays"] = _int(raw_ret, 1, 3650)
        streams = self._inputs(payload, previous)
        changed = previous != streams
        if changed:
            row["probed"] = _probe_pair(streams)
            main = row["probed"]["main"]
            row["encoding"] = CODECS.get(main["videoCodec"])
            if not main["available"] and previous.get("main", {}).get("url") == streams["main"]["url"]:
                row["encoding"] = old.get("encoding")
        with self.lock:
            if old and self._row(camera_id) != old:
                raise SecurityBoundaryError("CAMERA_CHANGED", "探测期间配置已更改，请重试", 409)
            if changed:
                row["streamRef"] = secrets.token_hex(12)
                self._write_streams({**self.secrets["streams"], row["streamRef"]: streams})
            cfg = copy.deepcopy(self.config)
            cfg["cameras"][camera_id] = row
            _archive_defaults(cfg)
            self._persist(cfg, restart=True)
            self._prune_streams()
            camera = self._public_camera(row, {})
        _log(
            logging.INFO,
            "nvr_camera_saved",
            persist=True,
            camera_id=camera_id,
            enabled=row["enabled"],
            recording_enabled=row["recordingEnabled"],
        )
        return {"camera": self._with_live_activity(camera)}

    def reprobe_camera(self, camera_id):
        with self.lock:
            old = self._row(camera_id)
            streams = self._streams(old)
        probed = _probe_pair(streams)
        with self.lock:
            if self._row(camera_id) != old:
                raise SecurityBoundaryError("CAMERA_CHANGED", "探测期间配置已更改，请重试", 409)
            row = dict(old, probed=probed)
            encoding = CODECS.get(row["probed"]["main"]["videoCodec"])
            if not row["probed"]["main"]["available"]:
                encoding = row.get("encoding")
            changed = row.get("encoding") != encoding
            row["encoding"] = encoding
            cfg = copy.deepcopy(self.config)
            cfg["cameras"][camera_id] = row
            self._persist(cfg, restart=changed)
            camera = self._public_camera(row, {})
        return {"camera": self._with_live_activity(camera)}

    def change_recording_rule(self, payload, *, delete=False):
        with self.lock:
            row = self._row(payload.get("cameraId"))
            previous = row.get("recordingRules", [])
            updated = changed_rules(previous, payload, delete)
            cfg = copy.deepcopy(self.config)
            cfg["cameras"][row["id"]]["recordingRules"] = updated
            self._persist_camera_update(row, cfg, {"recording_schedule": native_schedule(previous)},
                                        {"recording_schedule": native_schedule(updated)})
            camera = self._public_camera(cfg["cameras"][row["id"]], {})
        return {"camera": self._with_live_activity(camera)}

    def set_recording_mode(self, payload):
        mode, sensitivity = payload.get("recordingMode"), payload.get("motionSensitivity")
        if mode not in ("continuous", "motion") or sensitivity not in ("low", "medium", "high"):
            raise _invalid("请选择有效的录像模式和灵敏度")
        with self.lock:
            row = self._row(payload.get("cameraId"))
            cfg = copy.deepcopy(self.config)
            selected = cfg["cameras"][row["id"]]
            selected.update(recordingMode=mode, motionSensitivity=sensitivity)
            self._persist_camera_update(row, cfg, {"hub_motion_sensitivity": _motion_setting(row)},
                                        {"hub_motion_sensitivity": _motion_setting(selected)})
            camera = self._public_camera(selected, {})
        return {"camera": self._with_live_activity(camera)}

    def _persist_camera_update(self, row, cfg, previous, updated):
        apply_live = previous != updated and self._alive() and row["enabled"] and row.get("encoding")
        path = "/api/cameras/" + quote(row["id"], safe="")
        if apply_live:
            self.api_json(path, update=updated)
        try:
            self._persist(cfg, restart=False)
        except OSError:
            if apply_live:
                self.api_json(path, update=previous)
            raise

    def toggle_camera(self, payload):
        with self.lock:
            old = self._row(payload.get("id"))
            row = dict(old)
            if not {"recordingEnabled", "audioEnabled"}.intersection(payload):
                raise _invalid("请选择需要更改的开关")
            previous, updated = {}, {}
            for key, fields in (("recordingEnabled", ("recording_enabled",)),
                                ("audioEnabled", ("audio_enabled", "audio_in_recordings"))):
                if key in payload:
                    row[key] = _bool(payload[key])
                    previous.update(dict.fromkeys(fields, old[key]))
                    updated.update(dict.fromkeys(fields, row[key]))
            cfg = copy.deepcopy(self.config)
            cfg["cameras"][row["id"]] = row
            self._persist_camera_update(old, cfg, previous, updated)
            camera = self._public_camera(row, {})
        return {"camera": self._with_live_activity(camera), "audioChanged": row["audioEnabled"] != old["audioEnabled"]}

    def delete_camera(self, payload):
        with self.lock:
            row = self._row(payload.get("id"))
            if payload.get("confirmDelete") is not True:
                raise _invalid("请确认删除摄像头配置并保留录像")
            cfg = copy.deepcopy(self.config)
            del cfg["cameras"][row["id"]]
            self._persist(cfg, restart=True)
            self._prune_streams()
            self._flush_active_motion(row["id"])
            self.alert_manager.forget_camera(row["id"])
            _log(logging.INFO, "nvr_camera_deleted", persist=True, camera_id=row["id"])
            return {"id": row["id"]}

    def _storage(self):
        with self.lock:
            cfg = copy.deepcopy(self.config)
            db = self.database_path
        key = (cfg["recordingDir"], cfg["retentionDays"], cfg["diskThresholdPercent"],
               cfg.get("maxArchiveGb"), cfg["deviceTimeZone"], cfg["segmentSeconds"])
        cached = self._storage_cache
        if cached and cached[0] == key and time.monotonic() - cached[1] < STORAGE_CACHE_SECONDS:
            return copy.deepcopy(cached[2])
        # A concurrent refresh never holds the engine lock. Reuse a prior
        # snapshot while it refreshes; only the first cold request must wait.
        if cached and cached[0] == key and not self._storage_lock.acquire(blocking=False):
            return copy.deepcopy(cached[2])
        if not (cached and cached[0] == key):
            self._storage_lock.acquire()
        try:
            cached = self._storage_cache
            if cached and cached[0] == key and time.monotonic() - cached[1] < STORAGE_CACHE_SECONDS:
                return copy.deepcopy(cached[2])
            ready = self.sandbox.is_pool_ready() and self.sandbox.data_root.is_dir()
            space = None
            with contextlib.suppress(OSError):
                space = shutil.disk_usage(self.sandbox.data_root) if ready else None
            count, size = (0, 0) if not db.exists() else (None, None)
            if ready and db.is_file() and cfg["recordingDir"]:
                try:
                    _, root = self.sandbox.require_existing_host_dir(cfg["recordingDir"])
                    prefix = str(root) + os.sep
                    with contextlib.closing(self.open_sqlite(db, writable=False, timeout_ms=3000)) as conn:
                        count, size = conn.execute(
                            "SELECT COUNT(*), COALESCE(SUM(file_size),0) FROM recordings "
                            "WHERE format!='hub_untracked' AND ended_at IS NOT NULL AND substr(file_path,1,?)=?",
                            (len(prefix), prefix),
                        ).fetchone()
                except (sqlite3.Error, SecurityBoundaryError, OSError) as exc:
                    _log(
                        logging.WARNING,
                        "nvr_storage_index_query_failed",
                        exc_type=type(exc).__name__,
                        error_code=getattr(exc, "code", None),
                        sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                        sqlite_errorname=getattr(exc, "sqlite_errorname", None),
                    )
            result = ({"recordingDir": cfg["recordingDir"], "poolRoot": self.sandbox.default_logical_root,
                       "poolReady": ready, "poolTotalBytes": space.total if space else None,
                       "poolFreeBytes": space.free if space else None, "recordingsBytes": size,
                       "retentionDays": cfg["retentionDays"], "diskThresholdPercent": cfg["diskThresholdPercent"],
                       "maxArchiveGb": cfg.get("maxArchiveGb"),
                       "deviceTimeZone": cfg["deviceTimeZone"], "segmentSeconds": cfg["segmentSeconds"],
                       "archiveLayoutAvailable": self.archive_layout_available,
                       "updatedAt": datetime.now(timezone.utc).isoformat(),
                       "diskThresholdNotice": "录像超过保留天数、录像空间上限或数据池达到使用阈值时，引擎会清理专用录像库内的录像。"}, count)
            self._storage_cache = (key, time.monotonic(), result)
            return copy.deepcopy(result)
        finally:
            self._storage_lock.release()

    def _live_summary(self, pid):
        with self._live_lock:
            cached = self._live_cache
            if cached and cached[0] == pid and time.monotonic() - cached[1] < LIVE_CACHE_SECONDS:
                return cached[2]
            result = ({}, False)
            if self._live_failure is not None and self._live_failure[0] != pid:
                self._live_failure = None
            if pid is not None:
                try:
                    summary = self.api_json("/api/cameras?view=summary")
                    result = ({cam["id"]: cam for cam in (summary or [])}, True)
                    self.alert_manager.notify_engine_recovered()
                    if self._live_failure is not None:
                        _log(logging.INFO, "nvr_engine_summary_recovered", persist=True)
                        self._live_failure = None
                    self._observe_live_cameras(result[0])
                except SecurityBoundaryError as exc:
                    http_status = getattr(exc, "http_status", None)
                    failure = (pid, exc.code, http_status)
                    was_reachable = cached and cached[0] == pid and cached[2][1]
                    if failure != self._live_failure and (
                            self._live_failure is not None or was_reachable
                            or time.monotonic() - self.started >= LIVE_STARTUP_GRACE_SECONDS):
                        self._live_failure = failure
                        _log(logging.WARNING, "nvr_engine_summary_failed", persist=True,
                             error_code=exc.code, http_status=http_status)
            self._live_cache = (pid, time.monotonic(), result)
            return result

    def _metrics(self, pid):
        try:
            proc = Path("/proc") / str(pid)
            fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
            rss = int(fields[21]) * os.sysconf("SC_PAGE_SIZE")
            cpu = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
            now = time.monotonic()
            previous = self.cpu_sample
            if previous is None or now - previous[0] >= 0.1:
                percent = round((cpu - previous[1]) * 100 / (now - previous[0]), 1) if previous else None
                self.cpu_sample = (now, cpu, percent)
            return rss, self.cpu_sample[2]
        except (OSError, IndexError, ValueError):
            return None, None

    def state(self):
        with self.lock:
            alive = self._alive()
            pid = self.process.pid if alive else None
            started, last_error = self.started, self.last_error
            cameras = [self._public_camera(c, {}) for c in self.config["cameras"].values()]
        # Neither slow upstream HTTP nor SQL/filesystem work can block a
        # recording_root/camera lookup or configuration snapshot.
        live, reachable = self._live_summary(pid)
        with self._metrics_lock:
            rss, cpu = self._metrics(pid) if alive else (None, None)
        storage, count = self._storage()
        for camera in cameras:
            camera.update(_camera_activity(live.get(camera["id"], {})))
        engine = {"status": ("running" if reachable else "starting") if alive else
                  ("failed" if last_error else "stopped"),
                  "pid": pid, "uptimeSec": int(time.monotonic() - started) if alive else 0,
                  "version": self.engine_version, "rssBytes": rss, "cpuPercent": cpu, "lastError": last_error,
                  "poolReady": storage["poolReady"], "storageConfigured": bool(storage["recordingDir"]),
                  "recordingCount": count, "activeCameraCount": sum(c["online"] for c in cameras)}
        return {"engine": engine, "storage": storage, "cameras": cameras,
                "alerts": self.alerts_config(),
                "deviceTimeZone": self.device_time_zone, "legacyShm": self.legacy_shm_status()}
