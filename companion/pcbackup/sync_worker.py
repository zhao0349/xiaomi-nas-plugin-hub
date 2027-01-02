"""Chunked upload, retry, and concurrent batch commit worker for the Windows companion."""

from __future__ import annotations

import os
import random
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from .logging_utils import redact_sensitive_text
from .paths import LocalPathSecurityError, safe_open_regular_file
from .scanner import ScannedFile
from .tls_client import NasApiError, PinnedNasClient, RedirectDisallowedError, TlsPinMismatchError

MAX_CONCURRENT_FILE_WORKERS = 2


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


class ChunkSyncWorker:
    """Executes retry-wrapped NAS calls, chunked file uploads, and batch commits."""

    def __init__(
        self,
        *,
        check_sync_allowed: Callable[[str], None],
        make_client: Callable[[], PinnedNasClient],
        stop_event: threading.Event,
        get_retry_delays: Callable[[], tuple[float, ...]],
        get_chunk_size_bytes: Callable[[], int],
    ) -> None:
        self._check_sync_allowed = check_sync_allowed
        self._make_client = make_client
        self._stop_event = stop_event
        self._get_retry_delays = get_retry_delays
        self._get_chunk_size_bytes = get_chunk_size_bytes

    def call_with_retry(self, fn: Callable[[], Any], *, job_id: str) -> Any:
        retry_delays = self._get_retry_delays()
        for attempt in range(len(retry_delays) + 1):
            self._check_sync_allowed(job_id)
            try:
                return fn()
            except (TlsPinMismatchError, RedirectDisallowedError):
                raise
            except NasApiError as exc:
                if exc.status in (400, 401, 403, 404, 409):
                    raise
                if attempt >= len(retry_delays):
                    raise
            except OSError:
                if attempt >= len(retry_delays):
                    raise
            delay = retry_delays[attempt] + random.uniform(0.0, 0.2)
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

    def upload_single_file(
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
        chunk_size_bytes = self._get_chunk_size_bytes()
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
                chunk_bytes = os.read(fd, chunk_size_bytes)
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

            res = self.call_with_retry(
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

    def run_batch_upload_and_commit(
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
            self.call_with_retry(lambda: client.commit_session(job_id=job_id, session_id=session_id), job_id=job_id)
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
                        self.upload_single_file,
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
        self.call_with_retry(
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
        self.call_with_retry(
            lambda: client.commit_session(
                job_id=job_id,
                session_id=session_id,
                exclude_rel_paths=exclude_list or None,
            ),
            job_id=job_id,
        )
        return succeeded_count
