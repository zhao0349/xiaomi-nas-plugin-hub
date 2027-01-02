"""Unified thread-safe Windows companion controller, scheduler, and resumable upload engine."""

from __future__ import annotations

import os
import random
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from collections.abc import Callable

from . import __version__
from .autostart import get_autostart_status, set_autostart as apply_autostart
from .cache_db import CacheDB
from .config import (
    CompanionConfigStore,
    parse_pairing_bundle,
)
from .logging_utils import close_companion_logger, read_recent_logs, redact_sensitive_text, setup_companion_logger
from .paths import CompanionPaths, LocalPathSecurityError, resolve_companion_paths, safe_open_regular_file
from .scanner import ScanInterruptedError, ScanIssue, ScannedFile, scan_authorized_directory
from .secrets_store import SecretsStore
from .tls_client import NasApiError, PinnedNasClient, RedirectDisallowedError, TlsPinMismatchError

CHUNK_SIZE_BYTES = 4 * 1024 * 1024
BATCH_FILE_LIMIT = 1000
MAX_CONCURRENT_FILE_WORKERS = 2
MAX_CHUNK_RETRIES = 3

SCHEDULE_INTERVALS_SEC: dict[str, int | None] = {
    "manual": None,
    "15m": 15 * 60,
    "1h": 3600,
    "6h": 6 * 3600,
    "24h": 24 * 3600,
}


def format_bytes_human(num_bytes: int) -> str:
    val = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{int(val)} B" if unit == "B" else f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{val:.2f} TB"


class SourceModifiedDuringSyncError(RuntimeError):
    """Raised when a local file changes while chunks are being uploaded."""


class SyncPausedOrStoppedError(RuntimeError):
    """Raised when local pause or shutdown interrupts active chunk transmission."""


class CompanionController:
    """Single shared controller coordinating CLI, GUI, tray, heartbeat, and uploads."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        base_path_prefix: str = "/apps/pcbackup",
        chunk_size_bytes: int | None = None,
        batch_file_limit: int | None = None,
        retry_delays: tuple[float, ...] = (0.5, 1.5, 3.5),
    ) -> None:
        self.paths: CompanionPaths = resolve_companion_paths(data_dir)
        self.logger = setup_companion_logger(self.paths.log_file)
        self.config_store = CompanionConfigStore(self.paths.config_file)
        self.secrets_store = SecretsStore(self.paths.secrets_file, logger=self.logger)
        self.cache_db = CacheDB(self.paths.cache_db, logger=self.logger)
        self.base_path_prefix = base_path_prefix
        if chunk_size_bytes is None:
            env_chunk = os.environ.get("PCBACKUP_COMPANION_CHUNK_BYTES", "").strip()
            chunk_size_bytes = int(env_chunk) if env_chunk.isdigit() else CHUNK_SIZE_BYTES
        if batch_file_limit is None:
            batch_file_limit = BATCH_FILE_LIMIT
        self.chunk_size_bytes = max(4096, int(chunk_size_bytes))
        self.batch_file_limit = max(1, int(batch_file_limit))
        self.retry_delays = retry_delays

        self._lock = threading.RLock()
        self._pairing_lock = threading.Lock()
        self._sync_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

        self._connection_state = "unpaired"
        self._last_error: str | None = None
        self._tls_status = "未配对"
        self._jobs: list[dict[str, Any]] = []
        self._last_heartbeat_at = 0
        self._next_due_by_job: dict[str, float] = {}
        self._pending_triggers: dict[str, bool] = {}  # job_id -> full_verify
        self._active_job_id: str | None = None
        self._active_authority: tuple[str, str] | None = None
        self._init_connection_state()

    def _init_connection_state(self) -> None:
        cfg = self.config_store.config
        if cfg.deviceId and cfg.nasUrl and cfg.certSha256:
            tok = self.secrets_store.load_token(expected_device_id=cfg.deviceId, revision=cfg.credentialRevision)
            if tok:
                self._connection_state = "ready"
                self._tls_status = f"已固定指纹 {cfg.certSha256[:12]}..."
                return
        self._connection_state = "unpaired"
        self._tls_status = "未配对"

    def add_listener(self, cb: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._listeners.append(cb)

    def _notify_listeners(self) -> None:
        snap = self.get_snapshot()
        with self._lock:
            cbs = list(self._listeners)
        for cb in cbs:
            try:
                cb(snap)
            except Exception:
                pass

    def _make_client(self, *, require_token: bool = True) -> PinnedNasClient:
        cfg = self.config_store.config
        if not cfg.nasUrl or not cfg.certSha256:
            raise NasApiError(status=401, error_code="NOT_PAIRED", message="尚未配对小米 NAS")
        tok: str | None = None
        if require_token:
            tok = self.secrets_store.load_token(expected_device_id=cfg.deviceId, revision=cfg.credentialRevision)
            if not tok:
                raise NasApiError(status=401, error_code="MISSING_COMPANION_TOKEN", message="本机凭据缺失，请重新配对")
        return PinnedNasClient(
            nas_url=cfg.nasUrl,
            cert_sha256=cfg.certSha256,
            device_token=tok,
            base_path_prefix=self.base_path_prefix,
        )

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            cfg = self.config_store.config
            sources = [
                {
                    "sourceId": s.sourceId,
                    "rootPath": s.rootPath,
                    "label": s.label,
                    "createdAt": s.createdAt,
                    "revoked": s.revoked,
                    "available": s.is_available(),
                }
                for s in cfg.authorizedSources
            ]
            return {
                "version": __version__,
                "dataDir": str(self.paths.data_dir),
                "logFile": str(self.paths.log_file),
                "connectionState": self._connection_state,
                "tlsStatus": self._tls_status,
                "lastError": self._last_error,
                "nasUrl": cfg.nasUrl,
                "certSha256": cfg.certSha256,
                "deviceId": cfg.deviceId,
                "deviceName": cfg.deviceName,
                "ownerId": cfg.ownerId,
                "lastHeartbeatAt": self._last_heartbeat_at,
                "globalLocalPaused": cfg.globalLocalPaused,
                "localPausedJobs": list(cfg.localPausedJobs),
                "filterPatterns": list(cfg.filterPatterns),
                "autostart": get_autostart_status(),
                "authorizedSources": sources,
                "jobs": [dict(j) for j in self._jobs],
                "activeJobId": self._active_job_id,
                "recentRuns": self.cache_db.list_runs(limit=15),
            }

    def pair_with_bundle(self, bundle_str: str, *, device_name: str | None = None) -> dict[str, Any]:
        with self._pairing_lock:
            return self._pair_with_bundle(bundle_str, device_name=device_name)

    def _pair_with_bundle(self, bundle_str: str, *, device_name: str | None = None) -> dict[str, Any]:
        parsed = parse_pairing_bundle(bundle_str)
        with self._lock:
            cfg = self.config_store.config
            eff_name = device_name.strip()[:80] if device_name and device_name.strip() else cfg.deviceName
            sources_meta = [s.to_heartbeat_metadata() for s in cfg.authorizedSources]

        client = PinnedNasClient(
            nas_url=parsed["nasUrl"],
            cert_sha256=parsed["certSha256"],
            base_path_prefix=self.base_path_prefix,
        )
        try:
            res = client.exchange_pairing(
                pair_code=parsed["pairCode"],
                device_name=eff_name,
                authorized_sources=sources_meta,
            )
        except TlsPinMismatchError as exc:
            with self._lock:
                self._connection_state = "tls_mismatch"
                self._tls_status = str(exc)
                self._last_error = str(exc)
            self._notify_listeners()
            raise
        except Exception as exc:
            with self._lock:
                self._last_error = redact_sensitive_text(str(exc))
            self._notify_listeners()
            raise

        device_id = str(res["deviceId"])
        device_token = str(res["deviceToken"])
        with self._lock:
            def promote() -> None:
                try:
                    self.secrets_store.promote_pending()
                except OSError as exc:
                    # Config already selects the staged token; it remains usable after restart.
                    self.logger.warning("Paired credential remains staged (%s)", type(exc).__name__)

            with self.config_store.edit(after_commit=promote) as cfg:
                self.secrets_store.protect_current(cfg.deviceId, cfg.credentialRevision)
                cfg.credentialRevision = secrets.token_hex(16)
                self.secrets_store.save_token(device_id=device_id, device_token=device_token, revision=cfg.credentialRevision)
                cfg.nasUrl = parsed["nasUrl"]
                cfg.certSha256 = parsed["certSha256"]
                cfg.deviceId = device_id
                cfg.deviceName = str(res.get("deviceName") or eff_name)
                cfg.ownerId = str(res.get("ownerId") or "")
            self._connection_state = "connected"
            self._tls_status = f"TLS 指纹验证通过 ({cfg.certSha256[:12]}...)"
            self._last_error = None
        self.logger.info("Paired successfully with %s as deviceId=%s", parsed["nasUrl"], device_id)
        try:
            self.refresh_from_nas()
        except Exception:
            pass
        self._notify_listeners()
        return self.get_snapshot()

    def unpair(self) -> dict[str, Any]:
        with self._pairing_lock:
            return self._unpair()

    def _unpair(self) -> dict[str, Any]:
        with self._lock:
            with self.config_store.edit(after_commit=self.secrets_store.clear_token) as cfg:
                cfg.credentialRevision = ""
                cfg.nasUrl = ""
                cfg.certSha256 = ""
                cfg.deviceId = ""
                cfg.ownerId = ""
            self._jobs = []
            self._connection_state = "unpaired"
            self._tls_status = "未配对"
            self._last_error = None
        self._notify_listeners()
        return self.get_snapshot()

    def authorize_directory(self, path: str | Path, *, label: str | None = None) -> dict[str, Any]:
        with self._lock:
            src = self.config_store.authorize_directory(path, label=label)
        self.logger.info("Authorized local directory %s (%s)", src.sourceId, src.label)
        try:
            if self._connection_state in ("ready", "connected", "offline"):
                self.refresh_from_nas()
        except Exception:
            pass
        self._notify_listeners()
        return {
            "sourceId": src.sourceId,
            "rootPath": src.rootPath,
            "label": src.label,
            "createdAt": src.createdAt,
            "revoked": src.revoked,
            "available": src.is_available(),
        }

    def revoke_directory(self, source_id: str) -> dict[str, Any]:
        with self._lock:
            src = self.config_store.revoke_directory(source_id)
        self.logger.info("Revoked local directory %s (%s)", src.sourceId, src.label)
        try:
            if self._connection_state in ("ready", "connected", "offline"):
                self.refresh_from_nas()
        except Exception:
            pass
        self._notify_listeners()
        return {
            "sourceId": src.sourceId,
            "rootPath": src.rootPath,
            "label": src.label,
            "revoked": src.revoked,
        }

    def set_local_paused(self, job_id: str, paused: bool) -> None:
        with self._lock:
            with self.config_store.edit() as cfg:
                cur = set(cfg.localPausedJobs)
                if paused:
                    cur.add(job_id)
                else:
                    cur.discard(job_id)
                cfg.localPausedJobs = sorted(cur)
        try:
            if self._connection_state in ("ready", "connected"):
                client = self._make_client()
                client.report_job_state(
                    job_id=job_id,
                    phase="paused" if paused else "queued",
                    local_paused=paused,
                    last_sync_at="已在 Windows 伴侣端暂停（保留断点）" if paused else "已在本机恢复等待调度",
                )
        except Exception:
            pass
        self._wake_event.set()
        self._notify_listeners()

    def set_global_paused(self, paused: bool) -> None:
        with self._lock:
            with self.config_store.edit() as cfg:
                cfg.globalLocalPaused = bool(paused)
        self._wake_event.set()
        self._notify_listeners()

    def set_filter_patterns(self, patterns: list[str]) -> None:
        cleaned = [str(p).strip()[:64] for p in patterns if str(p).strip()]
        with self._lock:
            with self.config_store.edit() as cfg:
                cfg.filterPatterns = cleaned
        self._notify_listeners()

    def set_autostart(self, enabled: bool) -> dict[str, Any]:
        res = apply_autostart(enabled)
        with self._lock:
            with self.config_store.edit() as cfg:
                cfg.autostartEnabled = bool(res.get("enabled"))
        self._notify_listeners()
        return res

    def trigger_sync(self, *, job_id: str | None = None, full_verify: bool = False) -> None:
        with self._lock:
            if job_id:
                self._pending_triggers[job_id] = bool(self._pending_triggers.get(job_id) or full_verify)
            else:
                for j in self._jobs:
                    jid = str(j.get("id") or "")
                    if jid:
                        self._pending_triggers[jid] = bool(self._pending_triggers.get(jid) or full_verify)
        self._wake_event.set()

    def refresh_from_nas(self) -> list[dict[str, Any]]:
        with self._lock:
            cfg = self.config_store.config
            if not cfg.deviceId or not cfg.nasUrl or not cfg.certSha256:
                self._connection_state = "unpaired"
                self._jobs = []
                return []
            dev_name = cfg.deviceName
            sources_meta = [s.to_heartbeat_metadata() for s in cfg.authorizedSources]

        client = self._make_client()
        try:
            res = client.heartbeat(device_name=dev_name, authorized_sources=sources_meta)
        except TlsPinMismatchError as exc:
            with self._lock:
                self._connection_state = "tls_mismatch"
                self._tls_status = str(exc)
                self._last_error = str(exc)
            self._notify_listeners()
            raise
        except NasApiError as exc:
            with self._lock:
                if exc.error_code == "DEVICE_REVOKED" or exc.status == 401:
                    self._connection_state = "revoked"
                else:
                    self._connection_state = "error"
                self._last_error = exc.message
            self._notify_listeners()
            raise
        except (OSError, RedirectDisallowedError) as exc:
            with self._lock:
                self._connection_state = "offline"
                self._last_error = str(exc)
            self._notify_listeners()
            raise

        jobs = res.get("jobs") if isinstance(res.get("jobs"), list) else []
        with self._lock:
            self._jobs = jobs
            self._last_heartbeat_at = int(res.get("serverTime") or time.time())
            self._connection_state = "connected"
            self._tls_status = f"已连接 · TLS 指纹匹配 ({self.config_store.config.certSha256[:12]}...)"
            self._last_error = None
        self._notify_listeners()
        return jobs

    def start_background(self) -> None:
        with self._lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return
            self._stop_event.clear()
            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="pcbackup-companion-worker",
                daemon=True,
            )
            self._worker_thread.start()

    def stop_background(self, *, timeout: float = 10.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        t = self._worker_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        self.cache_db.close()

    def close(self) -> None:
        self.stop_background(timeout=5.0)
        close_companion_logger(self.logger)

    def _worker_loop(self) -> None:
        last_hb = 0.0
        while not self._stop_event.is_set():
            now_mono = time.monotonic()
            with self._lock:
                paired = bool(self.config_store.config.deviceId)
            if paired and (now_mono - last_hb >= 25.0 or self._wake_event.is_set()):
                self._wake_event.clear()
                try:
                    self.run_sync_cycle(force=False)
                except Exception as exc:
                    self.logger.warning("Background cycle warning: %s", exc)
                last_hb = time.monotonic()
            elif not paired:
                self._wake_event.clear()
            self._wake_event.wait(timeout=5.0)

    def _is_job_locally_paused(self, job_id: str) -> bool:
        with self._lock:
            cfg = self.config_store.config
            return cfg.globalLocalPaused or (job_id in cfg.localPausedJobs)

    def _check_sync_allowed(self, job_id: str) -> None:
        with self._lock:
            cfg = self.config_store.config
            if self._stop_event.is_set() or cfg.globalLocalPaused or job_id in cfg.localPausedJobs:
                raise SyncPausedOrStoppedError("同步已暂停或伴侣正在退出")
            if self._active_authority is not None:
                device_id, source_id = self._active_authority
                if cfg.deviceId != device_id:
                    raise SyncPausedOrStoppedError("本机配对已变更")
                cfg.resolve_authorized_source(source_id)

    def _call_with_retry(self, fn: Callable[[], Any], *, job_id: str) -> Any:
        for attempt in range(len(self.retry_delays) + 1):
            self._check_sync_allowed(job_id)
            try:
                return fn()
            except (TlsPinMismatchError, RedirectDisallowedError):
                raise
            except NasApiError as exc:
                if exc.status in (400, 401, 403, 404, 409):
                    raise
                if attempt >= len(self.retry_delays):
                    raise
            except OSError:
                if attempt >= len(self.retry_delays):
                    raise
            delay = self.retry_delays[attempt] + random.uniform(0.0, 0.2)
            try:
                self._make_client().report_job_state(
                    job_id=job_id,
                    phase="retrying",
                    last_sync_at=f"网络波动，{delay:.1f}s 后第 {attempt + 1} 次断点重试…",
                )
            except Exception:
                pass
            if self._stop_event.wait(timeout=delay):
                raise SyncPausedOrStoppedError("程序正在退出")

    def _upload_single_file(
        self,
        *,
        client: PinnedNasClient,
        job_id: str,
        session_id: str,
        root_dir: Path,
        scanned: ScannedFile,
        start_offset: int,
        progress_cb: Callable[[int], None],
    ) -> None:
        if scanned.size == 0:
            return
        offset = max(0, int(start_offset))
        while offset < scanned.size:
            self._check_sync_allowed(job_id)
            try:
                fd, fst_before = safe_open_regular_file(root_dir, scanned.full_path)
            except (LocalPathSecurityError, OSError) as exc:
                raise SourceModifiedDuringSyncError(f"{scanned.rel_path}: {exc}") from exc
            try:
                if (
                    int(fst_before.st_size) != scanned.size
                    or int(fst_before.st_mtime_ns) != scanned.mtime_ns
                ):
                    raise SourceModifiedDuringSyncError(
                        f"{scanned.rel_path}: 本地文件在同步期间已被修改"
                    )
                os.lseek(fd, offset, os.SEEK_SET)
                chunk_bytes = os.read(fd, self.chunk_size_bytes)
                fst_after = os.fstat(fd)
            finally:
                os.close(fd)
            if (
                int(fst_after.st_size) != scanned.size
                or int(fst_after.st_mtime_ns) != scanned.mtime_ns
            ):
                raise SourceModifiedDuringSyncError(
                    f"{scanned.rel_path}: 本地文件在分片读取期间已被修改"
                )
            if not chunk_bytes:
                raise SourceModifiedDuringSyncError(f"{scanned.rel_path}: 分片读取提前结束")

            res = self._call_with_retry(
                lambda off=offset, chk=chunk_bytes: client.upload_chunk(
                    job_id=job_id,
                    session_id=session_id,
                    rel_path=scanned.rel_path,
                    offset=off,
                    chunk_bytes=chk,
                    file_sha256=scanned.sha256,
                ),
                job_id=job_id,
            )
            next_off = int(res.get("nextOffset") or (offset + len(chunk_bytes)))
            delta = max(0, next_off - offset)
            offset = next_off
            progress_cb(delta)

    def _run_batch_upload_and_commit(
        self,
        *,
        client: PinnedNasClient,
        job_id: str,
        session_id: str,
        root_dir: Path,
        upload_paths: list[str],
        scanned_map: dict[str, ScannedFile],
        initial_offsets: dict[str, int],
        total_batch_bytes: int,
        run_id: str,
        failed_paths_out: dict[str, str],
    ) -> int:
        if not upload_paths:
            self._call_with_retry(lambda: client.commit_session(job_id=job_id, session_id=session_id), job_id=job_id)
            return 0

        progress_lock = threading.Lock()
        uploaded_bytes = sum(int(initial_offsets.get(p, 0)) for p in upload_paths)
        last_report_ts = [0.0]

        def _on_bytes(delta: int) -> None:
            nonlocal uploaded_bytes
            with progress_lock:
                uploaded_bytes += delta
                now = time.monotonic()
                if now - last_report_ts[0] >= 1.5 and total_batch_bytes > 0:
                    last_report_ts[0] = now
                    pct = min(99, int((uploaded_bytes * 100) // total_batch_bytes))
                    try:
                        client.report_job_state(
                            job_id=job_id,
                            phase="transferring",
                            percent=pct,
                            transferred_bytes_text=f"{format_bytes_human(uploaded_bytes)} / {format_bytes_human(total_batch_bytes)}",
                            last_sync_at=f"正在并发分块上传 ({pct}%)…",
                            run_id=run_id,
                        )
                    except Exception:
                        pass

        with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_FILE_WORKERS) as pool:
            futs = {}
            for rel in upload_paths:
                sc = scanned_map.get(rel)
                if sc is None:
                    failed_paths_out[rel] = "待上传文件在本地已不存在"
                    continue
                futs[
                    pool.submit(
                        self._upload_single_file,
                        client=client,
                        job_id=job_id,
                        session_id=session_id,
                        root_dir=root_dir,
                        scanned=sc,
                        start_offset=int(initial_offsets.get(rel, 0)),
                        progress_cb=_on_bytes,
                    )
                ] = rel
            for fut in as_completed(futs):
                rel = futs[fut]
                try:
                    fut.result()
                except (SyncPausedOrStoppedError, LocalPathSecurityError, TlsPinMismatchError, RedirectDisallowedError):
                    raise
                except NasApiError as exc:
                    if exc.status == 401 or exc.error_code in ("DEVICE_REVOKED", "JOB_PAUSED"):
                        raise
                    failed_paths_out[rel] = exc.message
                except Exception as exc:
                    failed_paths_out[rel] = redact_sensitive_text(str(exc))

        exclude_list = sorted(failed_paths_out.keys())
        succeeded_count = len(upload_paths) - len(exclude_list)
        if succeeded_count <= 0:
            return 0

        committed_bytes = sum(
            scanned_map[rel].size
            for rel in upload_paths
            if rel not in failed_paths_out and rel in scanned_map
        )
        self._call_with_retry(
            lambda: client.report_job_state(
                job_id=job_id,
                phase="confirming",
                percent=100,
                transferred_bytes_text=f"{format_bytes_human(committed_bytes)} / {format_bytes_human(committed_bytes)}",
                last_sync_at="等待 NAS 校验 SHA-256 并原子提交落盘…",
                run_id=run_id,
            ),
            job_id=job_id,
        )
        self._call_with_retry(
            lambda: client.commit_session(
                job_id=job_id,
                session_id=session_id,
                exclude_rel_paths=exclude_list or None,
            ),
            job_id=job_id,
        )
        return succeeded_count

    def sync_single_job(self, job: dict[str, Any], *, full_verify: bool = False) -> dict[str, Any]:
        job_id = str(job["id"])
        source_id = str(job.get("sourceId") or "").strip()
        pending_cmd = job.get("pendingCommand") if isinstance(job.get("pendingCommand"), dict) else None
        cmd_id = (
            str(pending_cmd.get("id") or "")
            if pending_cmd and pending_cmd.get("status") in ("dispatched", "running") else ""
        )
        client = self._make_client()

        if self._is_job_locally_paused(job_id):
            if cmd_id and pending_cmd and pending_cmd.get("status") == "dispatched":
                try:
                    client.report_job_state(
                        job_id=job_id,
                        phase="paused",
                        local_paused=True,
                        command_ack={"id": cmd_id, "status": "rejected"},
                        last_sync_at="Windows 伴侣端已本地暂停，已拒绝远程触发",
                    )
                except Exception:
                    pass
            return {"jobId": job_id, "phase": "paused"}

        if job.get("status") == "paused":
            return {"jobId": job_id, "phase": "paused"}

        try:
            with self._lock:
                source = self.config_store.resolve_authorized_source(source_id)
                filter_pats = list(self.config_store.config.filterPatterns)
        except LocalPathSecurityError as exc:
            try:
                client.report_job_state(
                    job_id=job_id,
                    phase="failed",
                    command_ack={"id": cmd_id, "status": "rejected"} if cmd_id else None,
                    last_sync_at=f"本机目录授权未通过: {exc.message}",
                    report_summary={
                        "backedUp": 0,
                        "unchanged": 0,
                        "filtered": 0,
                        "skipped": 0,
                        "failed": 1,
                        "issues": [{"path": source_id or ".", "kind": "failed", "reason": exc.message}],
                    },
                )
            except Exception:
                pass
            return {"jobId": job_id, "phase": "failed", "error": exc.message}

        run_id = f"run-{secrets.token_hex(6)}"
        started_at = int(time.time())
        with self._lock:
            self._active_job_id = job_id
            self._active_authority = (str(job["deviceId"]), source_id)
        self._notify_listeners()

        try:
            if cmd_id:
                client.report_job_state(
                    job_id=job_id,
                    phase="scanning",
                    local_paused=False,
                    command_ack={"id": cmd_id, "status": "running"},
                    last_sync_at="正在扫描本地授权目录并计算摘要…",
                    run_id=run_id,
                )
            else:
                client.report_job_state(
                    job_id=job_id,
                    phase="scanning",
                    local_paused=False,
                    last_sync_at="正在扫描本地授权目录并计算摘要…",
                    run_id=run_id,
                )

            scan_res = scan_authorized_directory(
                source,
                cache_db=self.cache_db,
                filter_patterns=filter_pats,
                full_verify=full_verify,
                stop_event=self._stop_event,
                check_allowed=lambda: self._check_sync_allowed(job_id),
            )
            scanned_map: dict[str, ScannedFile] = {f.rel_path: f for f in scan_res.files}
            issues: list[ScanIssue] = list(scan_res.issues)
            backed_up_total = 0
            unchanged_total = 0
            failed_count = scan_res.failed_count
            skipped_count = scan_res.skipped_count
            filtered_count = scan_res.filtered_count
            handled_in_resume: set[str] = set()

            # Check server for an active resumable session first
            resumable = self._call_with_retry(lambda: client.get_resumable_session(job_id), job_id=job_id)
            if resumable is not None:
                rsid = str(resumable["sessionId"])
                if resumable.get("commitStarted"):
                    self._call_with_retry(lambda: client.commit_session(job_id=job_id, session_id=rsid), job_id=job_id)
                else:
                    up_paths = list(resumable.get("uploadPaths") or [])
                    t_man = resumable.get("targetManifest") or {}
                    can_resume = bool(up_paths) and all(
                        (rel in scanned_map)
                        and int(t_man.get(rel, {}).get("size", -1)) == scanned_map[rel].size
                        and str(t_man.get(rel, {}).get("sha256", "")) == scanned_map[rel].sha256
                        for rel in up_paths
                    )
                    if can_resume:
                        client.report_job_state(
                            job_id=job_id,
                            phase="resuming",
                            last_sync_at=f"检测到未完成断点会话 ({len(up_paths)} 个文件)，正在续传…",
                            run_id=run_id,
                        )
                        resume_failed: dict[str, str] = {}
                        cnt_res = self._run_batch_upload_and_commit(
                            client=client,
                            job_id=job_id,
                            session_id=rsid,
                            root_dir=scan_res.root_dir,
                            upload_paths=up_paths,
                            scanned_map=scanned_map,
                            initial_offsets=resumable.get("uploadedOffsets") or {},
                            total_batch_bytes=int(resumable.get("totalBytes") or 0),
                            run_id=run_id,
                            failed_paths_out=resume_failed,
                        )
                        backed_up_total += cnt_res
                        handled_in_resume.update(up_paths)
                        for rpath, reason in resume_failed.items():
                            failed_count += 1
                            issues.append(ScanIssue(path=rpath, kind="failed", reason=reason))

            remaining_files = [f for f in scan_res.files if f.rel_path not in handled_in_resume]
            if not remaining_files and not handled_in_resume:
                batches: list[list[ScannedFile]] = [[]]
            else:
                batches = [
                    remaining_files[i : i + self.batch_file_limit]
                    for i in range(0, len(remaining_files), self.batch_file_limit)
                ]

            for b_idx, batch in enumerate(batches, start=1):
                self._check_sync_allowed(job_id)
                manifest_entries = [
                    {"relPath": f.rel_path, "size": f.size, "sha256": f.sha256}
                    for f in batch
                ]
                client.report_job_state(
                    job_id=job_id,
                    phase="planning",
                    last_sync_at=f"正在向 NAS 提交第 {b_idx}/{len(batches)} 批增量清单…",
                    run_id=run_id,
                )
                plan = self._call_with_retry(
                    lambda me=manifest_entries: client.plan_batch(
                        job_id=job_id,
                        files=me,
                        run_id=run_id,
                        full_verify=full_verify,
                    ),
                    job_id=job_id,
                )
                unchanged_total += len(plan.get("unchangedPaths") or [])
                up_paths = list(plan.get("uploadPaths") or [])
                batch_failed: dict[str, str] = {}
                if up_paths:
                    cnt_b = self._run_batch_upload_and_commit(
                        client=client,
                        job_id=job_id,
                        session_id=str(plan["sessionId"]),
                        root_dir=scan_res.root_dir,
                        upload_paths=up_paths,
                        scanned_map=scanned_map,
                        initial_offsets={p: 0 for p in up_paths},
                        total_batch_bytes=int(plan.get("totalUploadBytes") or 0),
                        run_id=run_id,
                        failed_paths_out=batch_failed,
                    )
                    backed_up_total += cnt_b
                    for rpath, reason in batch_failed.items():
                        failed_count += 1
                        issues.append(ScanIssue(path=rpath, kind="failed", reason=reason))
                else:
                    self._call_with_retry(
                        lambda sid=str(plan["sessionId"]): client.commit_session(job_id=job_id, session_id=sid),
                        job_id=job_id,
                    )

            if failed_count > 0 and (backed_up_total + unchanged_total) == 0:
                final_phase = "failed"
                final_msg = f"备份失败：{failed_count} 个文件读取或上传失败"
            elif failed_count > 0 or skipped_count > 0:
                final_phase = "completed_with_warnings"
                final_msg = f"备份完成（含提醒）：新增/更新 {backed_up_total}，未变 {unchanged_total}，跳过 {skipped_count}，失败 {failed_count}"
            else:
                final_phase = "completed"
                final_msg = f"同步完成 · 新增/更新 {backed_up_total} 个文件，未变化 {unchanged_total} 个"

            summary_doc = {
                "backedUp": backed_up_total,
                "unchanged": unchanged_total,
                "filtered": filtered_count,
                "skipped": skipped_count,
                "failed": failed_count,
                "issues": [{"path": i.path, "kind": i.kind, "reason": i.reason} for i in issues[:50]],
            }
            self.cache_db.record_run(
                run_id=run_id,
                job_id=job_id,
                started_at=started_at,
                finished_at=int(time.time()),
                phase=final_phase,
                summary=summary_doc,
            )
            client.report_job_state(
                job_id=job_id,
                phase=final_phase,
                percent=100 if final_phase != "failed" else 0,
                transferred_bytes_text=f"{format_bytes_human(scan_res.total_bytes)} / {format_bytes_human(scan_res.total_bytes)}",
                last_sync_at=final_msg,
                command_ack={"id": cmd_id, "status": "rejected" if final_phase == "failed" else "completed"} if cmd_id else None,
                report_summary=summary_doc,
                run_id=run_id,
            )
            return {"jobId": job_id, "phase": final_phase, "summary": summary_doc}
        except (SyncPausedOrStoppedError, ScanInterruptedError):
            try:
                if self._is_job_locally_paused(job_id):
                    client.report_job_state(
                        job_id=job_id,
                        phase="paused",
                        local_paused=True,
                        last_sync_at="已在 Windows 伴侣端暂停（保留断点）",
                        run_id=run_id,
                    )
            except Exception:
                pass
            return {"jobId": job_id, "phase": "paused"}
        except (TlsPinMismatchError, RedirectDisallowedError) as exc:
            with self._lock:
                self._connection_state = "tls_mismatch" if isinstance(exc, TlsPinMismatchError) else "error"
                self._tls_status = str(exc)
                self._last_error = str(exc)
            self.logger.error("Sync aborted due to TLS/redirect security failure: %s", exc)
            return {"jobId": job_id, "phase": "failed", "error": str(exc)}
        except NasApiError as exc:
            with self._lock:
                if exc.error_code == "DEVICE_REVOKED" or exc.status == 401:
                    self._connection_state = "revoked"
                self._last_error = exc.message
            self.logger.error("Sync failed with NAS error (%s): %s", exc.error_code, exc.message)
            reason = f"{exc.error_code}: {exc.message}" if exc.error_code else exc.message
            summary_doc = {
                "backedUp": 0,
                "unchanged": 0,
                "filtered": 0,
                "skipped": 0,
                "failed": 1,
                "issues": [{"path": ".", "kind": "failed", "reason": reason}],
            }
            self.cache_db.record_run(
                run_id=run_id,
                job_id=job_id,
                started_at=started_at,
                finished_at=int(time.time()),
                phase="failed",
                summary=summary_doc,
            )
            skip_remote_report = exc.status == 401 or exc.error_code in ("DEVICE_REVOKED", "JOB_PAUSED")
            if not skip_remote_report:
                try:
                    client.report_job_state(
                        job_id=job_id,
                        phase="failed",
                        command_ack={"id": cmd_id, "status": "rejected"} if cmd_id else None,
                        last_sync_at=(
                            f"NAS 同步失败 ({exc.error_code}): {exc.message}"
                            if exc.error_code
                            else f"NAS 同步失败: {exc.message}"
                        ),
                        report_summary=summary_doc,
                        run_id=run_id,
                    )
                except Exception as report_exc:
                    self.logger.warning(
                        "Failed to report NAS error state for job %s: %s",
                        job_id,
                        redact_sensitive_text(str(report_exc)),
                    )
            return {"jobId": job_id, "phase": "failed", "error": exc.message, "errorCode": exc.error_code}
        except LocalPathSecurityError as exc:
            try:
                client.report_job_state(
                    job_id=job_id,
                    phase="failed",
                    command_ack={"id": cmd_id, "status": "rejected"} if cmd_id else None,
                    last_sync_at=f"本机源目录不可用或安全校验未通过: {exc.message}",
                    report_summary={
                        "backedUp": 0,
                        "unchanged": 0,
                        "filtered": 0,
                        "skipped": 0,
                        "failed": 1,
                        "issues": [{"path": ".", "kind": "failed", "reason": exc.message}],
                    },
                    run_id=run_id,
                )
            except Exception:
                pass
            return {"jobId": job_id, "phase": "failed", "error": exc.message}
        finally:
            with self._lock:
                self._active_job_id = None
                self._active_authority = None
            self._notify_listeners()

    def run_sync_cycle(
        self,
        *,
        target_job_id: str | None = None,
        full_verify: bool = False,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        if not self._sync_lock.acquire(blocking=False):
            return []
        try:
            jobs = self.refresh_from_nas()
            outcomes: list[dict[str, Any]] = []
            now_mono = time.monotonic()
            for job in jobs:
                if self._stop_event.is_set():
                    break
                jid = str(job.get("id") or "")
                if target_job_id and jid != target_job_id:
                    continue
                with self._lock:
                    trig_full = self._pending_triggers.pop(jid, None)
                pending_cmd = job.get("pendingCommand") if isinstance(job.get("pendingCommand"), dict) else None
                has_pending_cmd = bool(pending_cmd and pending_cmd.get("status") in ("dispatched", "running"))
                cmd_full = bool(has_pending_cmd and pending_cmd and pending_cmd.get("type") == "full_verify")

                sched = str(job.get("schedule") or "manual")
                interval = SCHEDULE_INTERVALS_SEC.get(sched)
                next_due = self._next_due_by_job.get(jid)
                if next_due is None and interval is not None:
                    history = self.cache_db.list_runs(job_id=jid, limit=1)
                    elapsed = max(0, time.time() - history[0]["finishedAt"]) if history else interval
                    next_due = now_mono + max(0, interval - elapsed)
                    self._next_due_by_job[jid] = next_due

                should_run = bool(
                    force
                    or (target_job_id == jid)
                    or (trig_full is not None)
                    or has_pending_cmd
                    or (interval is not None and next_due is not None and now_mono >= next_due)
                )
                if not should_run:
                    continue
                eff_full = bool(full_verify or trig_full or cmd_full)
                out = self.sync_single_job(job, full_verify=eff_full)
                outcomes.append(out)
                if interval is not None:
                    self._next_due_by_job[jid] = time.monotonic() + interval
            try:
                self.refresh_from_nas()
            except Exception:
                pass
            return outcomes
        finally:
            self._sync_lock.release()

    def get_recent_logs(self, *, max_lines: int = 200) -> list[str]:
        return read_recent_logs(self.paths.log_file, max_lines=max_lines)
