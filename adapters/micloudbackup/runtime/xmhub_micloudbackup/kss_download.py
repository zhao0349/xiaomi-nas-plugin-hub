"""KSS block download, rate limiting, and RC4/AES-256-CTR stream decryption."""

from __future__ import annotations

import concurrent.futures
import hashlib
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import DataPoolSandbox
from shared.plugin_families.xiaomi_account.crypto import Aes256CtrStream, Rc4Stream
from shared.plugin_families.xiaomi_account.e2ee import E2eeError, calc_block_iv, unwrap_record_key
from xmhub_micloudbackup.auth import MiCloudClient, MiCloudError
from xmhub_micloudbackup.gallery_staging import (
    _chunk_size,
    TEMP_STAGING_DIR_NAME,
    _choose_copy_path,
    _choose_final_path,
    _file_sha1,
    _publish_verified_file,
    TaskCancelledError,
    _apply_owner_mode,
    _assert_safe_staging_path,
    _check_cancelled,
    _file_sha1_cancellable,
    _open_staging_write,
    _remove_dir_if_empty,
)
from xmhub_micloudbackup.paths import sanitize_id_segment

KSS_BLOCK_SIZE = 4 * 1024 * 1024
_RESUMABLE_ERROR_CODES = frozenset(
    {"BLOCK_DOWNLOAD_FAILED", "BLOCK_HTTP_ERROR", "BLOCK_SHA1_MISMATCH", "BLOCK_NO_URL"}
)


def _gmod() -> Any:
    return sys.modules.get("xmhub_micloudbackup.gallery")


class _BlockAbortedError(RuntimeError):
    """Internal signal to abort sibling block downloads after another block fails."""


class _RateLimiter:
    """Thread-safe token bucket limiter for KB/s download throttling."""

    def __init__(self, kbps: int) -> None:
        self._bps = max(0, int(kbps)) * 1024
        self._lock = threading.Lock()
        self._tokens = float(self._bps)
        self._last = time.monotonic()

    def consume(
        self,
        n_bytes: int,
        cancel_event: threading.Event | None = None,
        abort_event: threading.Event | None = None,
    ) -> None:
        if self._bps <= 0 or n_bytes <= 0:
            return
        remaining = float(n_bytes)
        while remaining > 0:
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            if abort_event is not None and abort_event.is_set():
                raise _BlockAbortedError("同文件其他分块已失败")
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(float(self._bps), self._tokens + elapsed * self._bps)
                if self._tokens >= remaining:
                    self._tokens -= remaining
                    return
                deficit = remaining - self._tokens
                self._tokens = 0.0
                sleep_sec = min(0.5, deficit / self._bps)
                remaining = deficit
            if cancel_event is not None and abort_event is not None:
                step = min(0.2, sleep_sec)
                deadline = time.monotonic() + sleep_sec
                while True:
                    if cancel_event.wait(step):
                        raise TaskCancelledError("任务已停止")
                    if abort_event.is_set():
                        raise _BlockAbortedError("同文件其他分块已失败")
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    step = min(0.2, left)
            elif cancel_event is not None:
                cancel_event.wait(sleep_sec)
            elif abort_event is not None:
                abort_event.wait(sleep_sec)
            else:
                time.sleep(sleep_sec)


def _millis() -> int:
    return int(time.time() * 1000)



def _expand_block_download_urls(urls: list[Any]) -> list[str]:
    """Prefer HTTPS on Xiaomi CDN block URLs while keeping original HTTP as fallback."""
    expanded: list[str] = []
    seen: set[str] = set()
    for raw in urls:
        url = str(raw)
        if not url:
            continue
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower().rstrip(".")
            port = parsed.port
        except ValueError:
            parsed = None
            host = ""
            port = None
        is_xiaomi = (
            host == "mi.com"
            or host.endswith(".mi.com")
            or host == "xiaomi.com"
            or host.endswith(".xiaomi.com")
        )
        if parsed is not None and parsed.scheme == "http" and port is None and is_xiaomi:
            https_url = urllib.parse.urlunsplit(("https", parsed.netloc, parsed.path, parsed.query, parsed.fragment))
            if https_url not in seen:
                seen.add(https_url)
                expanded.append(https_url)
        if url not in seen:
            seen.add(url)
            expanded.append(url)
    return expanded



def download_and_decrypt_kss_file(
    client: MiCloudClient,
    *,
    item_id: str,
    expected_sha1: str,
    expected_size: int,
    date_taken_ms: int,
    app_keys: dict[int, str],
    fetch_meta_fn: Callable[[], dict[str, Any]],
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    final_filename: str,
    ensure_dest_dir: Callable[[], Path] | None = None,
    speed_limit_kbps: int = 0,
    cancel_event: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
    known_disk_sha1s: set[str] | None = None,
    resume_enabled: bool = True,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    post_merge_hook: Callable[[Path, Path, int, str], tuple[bool, int, str]] | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
    before_replace_hook: Callable[[Path], None] | None = None,
    after_commit_hook: Callable[[Path, Path | None, bool], None] | None = None,
    preserve_sidecar_on_commit: bool = False,
    path_allowed: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Shared KSS block downloader: resume, RC4/E2EE decrypt, SHA-1 verify, atomic no-overwrite commit."""
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")

    if repair_mode in ("overwrite", "redownload") and force_target_path is not None and path_allowed is not None:
        if not path_allowed(force_target_path):
            raise MiCloudError("TARGET_NAME_CONFLICT", "目标文件名已被其他云盘节点占用，已保留原文件", 409)

    clean_item_id = str(item_id or "").strip()
    clean_expected_sha1 = str(expected_sha1 or "").strip().lower()
    clean_expected_size = int(expected_size or 0)
    clean_date_ms = int(date_taken_ms or 0)
    owner_ids = sandbox.data_owner_ids()

    def _run_sidecar(target_path: Path, *, staging: Path | None = None, only_if_missing: bool = False) -> None:
        if after_commit_hook is not None:
            after_commit_hook(target_path, staging, only_if_missing)

    skip_pre_dedup = repair_mode in ("overwrite", "copy") and force_target_path is not None

    # Local-first dedup before cloud /storage request, space check, or lazy mkdir.
    accepted_sha1s = {
        s.lower()
        for s in (({clean_expected_sha1} if clean_expected_sha1 else set()) | set(known_disk_sha1s or ()))
        if s
    }
    if repair_mode == "redownload" and force_target_path is not None:
        if force_target_path.is_symlink() or (force_target_path.exists() and not force_target_path.is_file()):
            raise MiCloudError("REPAIR_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝写入", 400)
        if force_target_path.is_file():
            if accepted_sha1s:
                try:
                    actual = _file_sha1(force_target_path)
                    if actual in accepted_sha1s:
                        _run_sidecar(force_target_path, only_if_missing=True)
                        return {
                            "status": "skipped_duplicate",
                            "path": force_target_path,
                            "bytes": 0,
                            "networkBytes": 0,
                            "reusedBlocks": 0,
                            "fileSize": int(force_target_path.stat().st_size),
                            "sha1": clean_expected_sha1 or actual,
                            "diskSha1": actual,
                            "fileName": force_target_path.name,
                        }
                except OSError:
                    pass
            if before_commit_hook is None:
                raise MiCloudError(
                    "REPAIR_TARGET_EXISTS",
                    "目标文件已存在且内容不一致，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                    409,
                )
    elif not skip_pre_dedup and accepted_sha1s and not dest_dir.is_symlink() and dest_dir.is_dir():
        matched_path, already_exists, matched_sha1, matched_size = _choose_final_path(
            dest_dir,
            final_filename,
            clean_item_id,
            clean_expected_sha1,
            extra_accepted_sha1s=known_disk_sha1s,
            path_allowed=path_allowed,
        )
        if already_exists:
            _run_sidecar(matched_path, only_if_missing=True)
            return {
                "status": "skipped_duplicate",
                "path": matched_path,
                "bytes": 0,
                "networkBytes": 0,
                "reusedBlocks": 0,
                "fileSize": matched_size,
                "sha1": clean_expected_sha1 or matched_sha1,
                "diskSha1": matched_sha1,
                "fileName": matched_path.name,
            }

    sandbox.assert_pool_space_available(clean_expected_size)
    meta = fetch_meta_fn()
    kss = meta["kss"]
    blocks = kss.get("blocks") or []
    if not blocks:
        raise MiCloudError("STORAGE_NO_BLOCKS", "媒体文件缺少分块列表", 502)

    secure_key_hex = str(kss.get("secure_key") or "").strip()
    secure_key = bytes.fromhex(secure_key_hex) if secure_key_hex else b""
    encrypt_info = meta.get("encryptInfo")
    record_key: bytes | None = None
    record_iv: bytes | None = None
    if isinstance(encrypt_info, dict) and encrypt_info.get("encryptedRecordKey"):
        record_key, record_iv = unwrap_record_key(encrypt_info, app_keys)

    # Create destination and hidden staging dir lazily on actual file write via sandbox when provided.
    if ensure_dest_dir is not None:
        dest_dir = ensure_dest_dir()
    else:
        dest_dir.mkdir(parents=True, exist_ok=True)
        _apply_owner_mode(dest_dir, owner_ids, is_dir=True)

    if repair_mode == "overwrite" and force_target_path is not None:
        if force_target_path.is_symlink() or (force_target_path.exists() and not force_target_path.is_file()):
            raise MiCloudError("REPAIR_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝写入", 400)
        final_path = force_target_path
    elif repair_mode == "redownload" and force_target_path is not None:
        if force_target_path.is_symlink() or (force_target_path.exists() and not force_target_path.is_file()):
            raise MiCloudError("REPAIR_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝写入", 400)
        if force_target_path.exists() and before_commit_hook is None:
            raise MiCloudError(
                "REPAIR_TARGET_EXISTS",
                "目标文件已存在且内容不一致，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                409,
            )
        final_path = force_target_path
    elif repair_mode == "copy" and force_target_path is not None:
        final_path = _choose_copy_path(force_target_path, clean_item_id, path_allowed=path_allowed)
    else:
        final_path, already_exists, matched_sha1, matched_size = _choose_final_path(
            dest_dir,
            final_filename,
            clean_item_id,
            clean_expected_sha1,
            extra_accepted_sha1s=known_disk_sha1s,
            path_allowed=path_allowed,
        )
        if already_exists:
            _run_sidecar(final_path, only_if_missing=True)
            return {
                "status": "skipped_duplicate",
                "path": final_path,
                "bytes": 0,
                "networkBytes": 0,
                "reusedBlocks": 0,
                "fileSize": matched_size,
                "sha1": clean_expected_sha1 or matched_sha1,
                "diskSha1": matched_sha1,
                "fileName": final_path.name,
            }

    staging_dir = dest_dir / TEMP_STAGING_DIR_NAME
    if staging_dir.is_symlink() or (staging_dir.exists() and not staging_dir.is_dir()):
        raise MiCloudError("STAGING_DIR_UNSAFE", "暂存目录为符号链接或非目录，已拒绝写入", 400)
    staging_dir.mkdir(parents=True, exist_ok=True)
    if staging_dir.is_symlink() or not staging_dir.is_dir():
        raise MiCloudError("STAGING_DIR_UNSAFE", "暂存目录为符号链接或非目录，已拒绝写入", 400)
    _apply_owner_mode(staging_dir, owner_ids, is_dir=True)

    limiter = _RateLimiter(speed_limit_kbps)
    safe_tmp_id = sanitize_id_segment(clean_item_id, default="item")
    use_block_resume = bool(resume_enabled and len(blocks) >= 2)
    block_paths: list[Path] = [staging_dir / f"{safe_tmp_id}.b{idx}.part" for idx in range(len(blocks))]
    dl_paths: list[Path] = [staging_dir / f"{safe_tmp_id}.b{idx}.downloading" for idx in range(len(blocks))]
    merged_tmp = staging_dir / f"{safe_tmp_id}.merged.tmp"
    abort_event = threading.Event()
    reused_blocks_lock = threading.Lock()
    reused_blocks = 0
    keep_verified_parts = False

    def _download_one_block(idx: int, blk: dict[str, Any], out_path: Path, dl_path: Path) -> tuple[int, int]:
        nonlocal reused_blocks
        _assert_safe_staging_path(out_path)
        _assert_safe_staging_path(dl_path)
        urls = blk.get("urls") or []
        if not urls:
            raise MiCloudError("BLOCK_NO_URL", f"第 {idx} 个分块缺少下载地址", 502)
        blk_expected_sha1 = str(blk.get("sha1") or "").strip().lower()

        # Reuse an already verified multi-block part file when its plaintext SHA-1 still matches.
        if use_block_resume and blk_expected_sha1 and not out_path.is_symlink() and out_path.is_file():
            try:
                if _file_sha1_cancellable(out_path, cancel_event) == blk_expected_sha1:
                    sz = int(out_path.stat().st_size)
                    try:
                        os.utime(out_path, None)
                    except OSError:
                        pass
                    with reused_blocks_lock:
                        reused_blocks += 1
                    if on_bytes is not None and sz > 0:
                        on_bytes(sz)
                    return sz, 0
                out_path.unlink(missing_ok=True)
            except TaskCancelledError:
                raise
            except OSError:
                try:
                    out_path.unlink(missing_ok=True)
                except OSError:
                    pass

        last_err: Exception | None = None
        for url in _expand_block_download_urls(urls):
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            if abort_event.is_set():
                raise _BlockAbortedError("同文件其他分块已失败")
            try:
                rc4 = Rc4Stream(secure_key) if secure_key else None
                aes = (
                    Aes256CtrStream(record_key, calc_block_iv(record_iv, idx))
                    if (record_key and record_iv)
                    else None
                )
                h_blk = hashlib.sha1()
                written = 0
                try:
                    resp = client.open_download_stream(str(url), timeout=90.0)
                    try:
                        status = getattr(resp, "status", 200)
                        if status < 200 or status >= 300:
                            raise MiCloudError("BLOCK_HTTP_ERROR", f"分块下载 HTTP {status}", 502)
                        with (getattr(_gmod(), '_open_staging_write', _open_staging_write))(dl_path) as wf:
                            while True:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise TaskCancelledError("任务已停止")
                                if abort_event.is_set():
                                    raise _BlockAbortedError("同文件其他分块已失败")
                                raw_chunk = resp.read(_chunk_size())
                                if not raw_chunk:
                                    break
                                limiter.consume(len(raw_chunk), cancel_event, abort_event)
                                data = rc4.update(raw_chunk) if rc4 else raw_chunk
                                if aes is not None:
                                    data = aes.update(data)
                                if data:
                                    h_blk.update(data)
                                    wf.write(data)
                                    written += len(data)
                                    if on_bytes is not None:
                                        on_bytes(len(data))
                            tail = rc4.finalize() if rc4 else b""
                            if aes is not None:
                                tail = aes.update(tail) + aes.finalize()
                            if tail:
                                h_blk.update(tail)
                                wf.write(tail)
                                written += len(tail)
                                if on_bytes is not None:
                                    on_bytes(len(tail))
                    finally:
                        resp.close()
                finally:
                    if aes is not None:
                        aes.close()
                if blk_expected_sha1 and h_blk.hexdigest().lower() != blk_expected_sha1:
                    raise MiCloudError("BLOCK_SHA1_MISMATCH", f"第 {idx} 个分块明文 SHA-1 校验失败", 502)
                _assert_safe_staging_path(dl_path)
                _assert_safe_staging_path(out_path)
                os.replace(dl_path, out_path)
                return written, written
            except (TaskCancelledError, E2eeError, _BlockAbortedError):
                try:
                    if not dl_path.is_symlink() and dl_path.exists():
                        dl_path.unlink()
                except OSError:
                    pass
                raise
            except MiCloudError as exc:
                if exc.code == "STAGING_DIR_UNSAFE":
                    raise
                try:
                    if not dl_path.is_symlink() and dl_path.exists():
                        dl_path.unlink()
                except OSError:
                    pass
                last_err = exc
                continue
            except Exception as exc:
                try:
                    if not dl_path.is_symlink() and dl_path.exists():
                        dl_path.unlink()
                except OSError:
                    pass
                last_err = exc
                continue
        raise MiCloudError("BLOCK_DOWNLOAD_FAILED", f"第 {idx} 个分块下载失败：{last_err}", 502)

    try:
        total_bytes = 0
        network_bytes = 0
        workers = min(2, len(blocks))
        if workers == 1:
            total_bytes, network_bytes = _download_one_block(0, blocks[0], block_paths[0], dl_paths[0])
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(_download_one_block, idx, blk, block_paths[idx], dl_paths[idx])
                    for idx, blk in enumerate(blocks)
                ]
                try:
                    for fut in concurrent.futures.as_completed(futs):
                        blk_total, blk_net = fut.result()
                        total_bytes += blk_total
                        network_bytes += blk_net
                except BaseException:
                    abort_event.set()
                    for f in futs:
                        f.cancel()
                    raise

        # Merge blocks sequentially and verify full-file plaintext SHA-1
        h_full = hashlib.sha1()
        with (getattr(_gmod(), '_open_staging_write', _open_staging_write))(merged_tmp) as wf:
            for bp in block_paths:
                _assert_safe_staging_path(bp)
                with bp.open("rb") as rf:
                    while True:
                        _check_cancelled(cancel_event)
                        buf = rf.read(_chunk_size())
                        if not buf:
                            break
                        h_full.update(buf)
                        wf.write(buf)
        full_sha1 = h_full.hexdigest().lower()
        if clean_expected_sha1 and full_sha1 != clean_expected_sha1:
            keep_verified_parts = False
            raise MiCloudError("FILE_SHA1_MISMATCH", "整文件明文 SHA-1 校验失败", 502)

        bytes_modified = False
        disk_sha1 = full_sha1
        if post_merge_hook is not None:
            modified, new_size, new_sha1 = post_merge_hook(merged_tmp, staging_dir, total_bytes, full_sha1)
            if modified:
                bytes_modified = True
                total_bytes = int(new_size)
                disk_sha1 = str(new_sha1).lower()

        (_gmod().apply_media_timestamp if _gmod() is not None else (lambda *a, **kw: None))(merged_tmp, clean_date_ms)
        _apply_owner_mode(merged_tmp, owner_ids, is_dir=False)

        _check_cancelled(cancel_event)
        if before_commit_hook is not None:
            before_commit_hook(final_path)
        _check_cancelled(cancel_event)
        publish_fn = getattr(_gmod(), "_publish_verified_file", _publish_verified_file)
        if repair_mode == "overwrite" and force_target_path is not None:
            publish_fn(
                merged_tmp,
                final_path,
                owner_ids,
                cancel_event,
                overwrite=True,
                before_replace_hook=before_replace_hook,
            )
        else:
            # The target name was chosen before download. A concurrent SMB/App
            # write may have claimed it since then; exclusive publication is authoritative.
            for _ in range(1000):
                try:
                    publish_fn(merged_tmp, final_path, owner_ids, cancel_event)
                    break
                except FileExistsError:
                    if repair_mode == "redownload":
                        raise MiCloudError(
                            "REPAIR_TARGET_EXISTS",
                            "目标文件已存在，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                            409,
                        )
                    if repair_mode == "copy" and force_target_path is not None:
                        alternate = _choose_copy_path(force_target_path, clean_item_id, path_allowed=path_allowed)
                    else:
                        alternate, identical, _, _ = _choose_final_path(
                            dest_dir, final_filename, clean_item_id, disk_sha1, path_allowed=path_allowed,
                        )
                        if identical:
                            final_path = alternate
                            break
                    if alternate == final_path:
                        raise MiCloudError("TARGET_NAME_CONFLICT", "没有可用的文件名，已保留原文件", 409)
                    final_path = alternate
            else:
                raise MiCloudError("TARGET_NAME_CONFLICT", "没有可用的文件名，已保留原文件", 409)

        _run_sidecar(final_path, staging=staging_dir, only_if_missing=preserve_sidecar_on_commit)

        return {
            "status": "downloaded",
            "path": final_path,
            "bytes": network_bytes,
            "networkBytes": network_bytes,
            "reusedBlocks": reused_blocks,
            "fileSize": total_bytes,
            "sha1": full_sha1,
            "diskSha1": disk_sha1,
            "fileName": final_path.name,
            "bytesModified": bytes_modified,
        }
    except TaskCancelledError:
        if use_block_resume:
            keep_verified_parts = True
        raise
    except OSError:
        if use_block_resume:
            keep_verified_parts = True
        raise
    except MiCloudError as exc:
        if use_block_resume and exc.code in _RESUMABLE_ERROR_CODES:
            keep_verified_parts = True
        raise
    finally:
        for dl_file in dl_paths:
            try:
                if not dl_file.is_symlink() and dl_file.exists():
                    dl_file.unlink()
            except OSError:
                pass
        try:
            if not merged_tmp.is_symlink() and merged_tmp.exists():
                merged_tmp.unlink()
        except OSError:
            pass
        if not keep_verified_parts:
            for tmp_file in block_paths:
                try:
                    if not tmp_file.is_symlink() and tmp_file.exists():
                        tmp_file.unlink()
                except OSError:
                    pass
        _remove_dir_if_empty(staging_dir)
