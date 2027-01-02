"""Xiaomi Cloud Gallery API and streaming 4 MiB block download/decrypt pipeline."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import math
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auth import MiCloudClient, MiCloudError
from exif import ensure_jpeg_datetime_original
from gallery_api import (
    ItemDeletedOnCloudError,
    PRIVATE_ALBUM_ID,
    SYSTEM_ALBUM_NAMES,
    TaskCancelledError,
    _check_cancelled,
    _checked_gallery_page,
    _fetch_album_pages,
    _fetch_storage_meta,
    _millis,
    check_item_exists_on_cloud,
    fetch_profile_and_quota,
    item_matches_media_filter,
    iter_all_items_batches,
    iter_shared_album_items,
    list_albums,
    safe_date_taken_ms,
)
from gallery_kss import _bind_gallery_module, download_and_decrypt_kss_file as _kss_download
from hub.security import DataPoolSandbox
from paths import sanitize_id_segment
from xmp import write_xmp_sidecar, xmp_sidecar_path_for

CHUNK_SIZE = 64 * 1024
TEMP_STAGING_DIR_NAME = ".xmhub-micloud-tmp"
RESUME_BLOCK_TTL_SEC = 7 * 24 * 3600
_RESUMABLE_ERROR_CODES = frozenset(
    {"BLOCK_DOWNLOAD_FAILED", "BLOCK_HTTP_ERROR", "BLOCK_SHA1_MISMATCH", "BLOCK_NO_URL"}
)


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

def _file_sha1_cancellable(path: Path, cancel_event: threading.Event | None = None) -> str:
    """Compute SHA-1 hex digest in chunks, aborting promptly when cancelled."""
    h = hashlib.sha1()
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            chunk = fh.read(CHUNK_SIZE)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _file_sha1(path: Path) -> str:
    return _file_sha1_cancellable(path, None)


def _remove_dir_if_empty(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


def cleanup_stale_staging_dirs(
    root_dir: Path,
    *,
    max_age_sec: float = RESUME_BLOCK_TTL_SEC,
    now_ts: float | None = None,
) -> int:
    """Remove stale resume parts (> TTL) and leftover merge/temp files without creating dirs or following symlinks."""
    if root_dir.is_symlink() or not root_dir.is_dir():
        return 0
    now = time.time() if now_ts is None else float(now_ts)
    cutoff = now - max(0.0, float(max_age_sec))
    removed = 0
    for dirpath, dirnames, _filenames in os.walk(root_dir, followlinks=False):
        if TEMP_STAGING_DIR_NAME in dirnames:
            dirnames.remove(TEMP_STAGING_DIR_NAME)
            staging = Path(dirpath) / TEMP_STAGING_DIR_NAME
            if staging.is_symlink() or not staging.is_dir():
                continue
            try:
                entries = list(os.scandir(staging))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    if name.endswith((".merged.tmp", ".downloading", ".xmp.tmp", ".json.tmp", ".id3.tmp", ".drive.tmp")):
                        os.unlink(entry.path)
                        removed += 1
                    elif name.endswith(".part"):
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime < cutoff:
                            os.unlink(entry.path)
                            removed += 1
                except OSError:
                    continue
            _remove_dir_if_empty(staging)
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
    return removed


def purge_staging_parts(
    root_dir: Path,
    *,
    item_ids: set[str] | None = None,
    include_active_tmp: bool | None = None,
) -> int:
    """Delete staging temp/part files (all, or matching specific item_ids) without creating dirs or following symlinks."""
    if root_dir.is_symlink() or not root_dir.is_dir():
        return 0
    if include_active_tmp is None:
        include_active_tmp = item_ids is None
    allowed_suffixes = (
        (".part", ".downloading", ".merged.tmp", ".xmp.tmp", ".json.tmp", ".id3.tmp", ".drive.tmp")
        if include_active_tmp
        else (".part",)
    )
    prefixes: tuple[str, ...] | None = None
    if item_ids is not None:
        cleaned = [f"{sanitize_id_segment(iid, default='item')}." for iid in item_ids if str(iid or "").strip()]
        if not cleaned:
            return 0
        prefixes = tuple(cleaned)
    removed = 0
    for dirpath, dirnames, _filenames in os.walk(root_dir, followlinks=False):
        if TEMP_STAGING_DIR_NAME in dirnames:
            dirnames.remove(TEMP_STAGING_DIR_NAME)
            staging = Path(dirpath) / TEMP_STAGING_DIR_NAME
            if staging.is_symlink() or not staging.is_dir():
                continue
            try:
                entries = list(os.scandir(staging))
            except OSError:
                continue
            for entry in entries:
                name = entry.name
                if not name.endswith(allowed_suffixes):
                    continue
                if prefixes is not None and not name.startswith(prefixes):
                    continue
                try:
                    if not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
            _remove_dir_if_empty(staging)
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
    return removed


def _choose_copy_path(
    target_path: Path, item_id: str, *, path_allowed: Callable[[Path], bool] | None = None,
) -> Path:
    """Pick a sibling cloud-copy filename without touching `target_path`."""
    safe_iid = sanitize_id_segment(item_id, default="item")
    suffix = f"_cloud_{safe_iid[-6:]}" if len(safe_iid) >= 6 else f"_cloud_{safe_iid}"
    name = target_path.name
    dot = name.rfind(".")
    if 0 < dot:
        stem, ext = name[:dot], name[dot:]
    else:
        stem, ext = name, ""
    candidate = target_path.parent / f"{stem}{suffix}{ext}"
    if (path_allowed is None or path_allowed(candidate)) and not candidate.exists() and not candidate.is_symlink():
        return candidate
    for counter in range(1, 1000):
        numbered = target_path.parent / f"{stem}{suffix}_{counter}{ext}"
        if (path_allowed is None or path_allowed(numbered)) and not numbered.exists() and not numbered.is_symlink():
            return numbered
    fallback = target_path.parent / f"{safe_iid}_cloud_{name}"
    if path_allowed is not None and not path_allowed(fallback):
        raise MiCloudError("TARGET_NAME_CONFLICT", "没有可用的文件名，已保留原文件", 409)
    return fallback


def _apply_owner_mode(path: Path, owner_ids: tuple[int, int] | None, *, is_dir: bool = False) -> None:
    if os.name != "posix" or owner_ids is None or path.is_symlink():
        return
    try:
        os.chmod(path, 0o770 if is_dir else 0o660)
        if os.geteuid() == 0:
            os.chown(path, owner_ids[0], owner_ids[1])
    except OSError:
        pass


def _assert_safe_staging_path(path: Path) -> None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise MiCloudError("STAGING_DIR_UNSAFE", "暂存文件路径为符号链接或非普通文件，已拒绝写入", 400)


def _open_staging_write(path: Path):
    _assert_safe_staging_path(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    try:
        fd = os.open(os.fspath(path), flags, 0o660)
    except OSError as exc:
        if path.is_symlink() or exc.errno == errno.ELOOP:
            raise MiCloudError("STAGING_DIR_UNSAFE", "暂存文件路径为符号链接，已拒绝写入", 400) from exc
        raise
    return os.fdopen(fd, "wb")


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


def media_collision_name(desired_name: str, item_id: str, counter: int = 0) -> str:
    """Readable sibling name used by both incremental sync and rebuild."""
    safe_id = sanitize_id_segment(item_id, default="item")
    dot = desired_name.rfind(".")
    stem, ext = (desired_name[:dot], desired_name[dot:]) if dot > 0 else (desired_name, "")
    return f"{stem}_{safe_id[-6:]}{('_' + str(counter)) if counter else ''}{ext}"


def _choose_final_path(
    dest_dir: Path,
    desired_name: str,
    item_id: str,
    expected_sha1: str,
    *,
    extra_accepted_sha1s: set[str] | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
) -> tuple[Path, bool, str, int]:
    """Return (target_path, already_identical, matched_sha1, matched_size)."""
    accepted_sha1s = {
        s.lower()
        for s in (({expected_sha1} if expected_sha1 else set()) | set(extra_accepted_sha1s or ()))
        if s
    }

    def _allowed(p: Path) -> bool:
        return path_allowed is None or path_allowed(p)

    def _match_existing(p: Path) -> tuple[bool, str, int]:
        if not _allowed(p) or not accepted_sha1s or p.is_symlink() or not p.exists() or not p.is_file():
            return False, "", 0
        try:
            actual = _file_sha1(p)
            if actual in accepted_sha1s:
                return True, actual, int(p.stat().st_size)
        except OSError:
            pass
        return False, "", 0

    candidate = dest_dir / desired_name
    matched, matched_sha1, matched_size = _match_existing(candidate)
    if matched:
        return candidate, True, matched_sha1, matched_size

    alt = dest_dir / media_collision_name(desired_name, item_id)
    matched, matched_sha1, matched_size = _match_existing(alt)
    if matched:
        return alt, True, matched_sha1, matched_size

    first_free_numbered: Path | None = None
    counter = 1
    while counter < 1000:
        numbered = dest_dir / media_collision_name(desired_name, item_id, counter)
        if not _allowed(numbered):
            counter += 1
            continue
        if numbered.exists() or numbered.is_symlink():
            matched, matched_sha1, matched_size = _match_existing(numbered)
            if matched:
                return numbered, True, matched_sha1, matched_size
            counter += 1
            continue
        first_free_numbered = numbered
        break

    if _allowed(candidate) and not candidate.exists() and not candidate.is_symlink():
        return candidate, False, "", 0
    if _allowed(alt) and not alt.exists() and not alt.is_symlink():
        return alt, False, "", 0
    if first_free_numbered is not None:
        return first_free_numbered, False, "", 0
    fallback = dest_dir / f"{sanitize_id_segment(item_id, default='item')}_{desired_name}"
    if not _allowed(fallback):
        raise MiCloudError("TARGET_NAME_CONFLICT", "没有可用的文件名，已保留原文件", 409)
    return fallback, False, "", 0



def _rename_noreplace(source: Path, target: Path) -> None:
    """Publish atomically without replacing an occupied name (same semantics as NVR export)."""
    if os.name == "nt":
        os.rename(source, target)  # Windows rename refuses existing destinations.
        return
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is not None:
        # AT_FDCWD=-100, RENAME_NOREPLACE=1.
        if renameat2(-100, os.fsencode(source), -100, os.fsencode(target), 1) == 0:
            return
        err = ctypes.get_errno()
        if err not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
            raise OSError(err, os.strerror(err), target)
    # Hard-link creation is also atomic and refuses an occupied name. If the
    # filesystem supports neither operation, fail rather than expose a partial file.
    os.link(source, target, follow_symlinks=False)


def _copy_file_cancellable(
    source: Path, target: Path, cancel_event: threading.Event | None,
) -> None:
    """Copy into the caller's temporary file, checking stop requests per chunk."""
    _check_cancelled(cancel_event)
    with source.open("rb") as reader, _open_staging_write(target) as writer:
        while True:
            _check_cancelled(cancel_event)
            chunk = reader.read(CHUNK_SIZE)
            _check_cancelled(cancel_event)
            if not chunk:
                break
            writer.write(chunk)


def _publish_verified_file(
    source: Path, target: Path, owner_ids: tuple[int, int] | None,
    cancel_event: threading.Event | None, *, overwrite: bool = False,
    before_replace_hook: Callable[[Path], None] | None = None,
) -> None:
    def publish(src: Path) -> None:
        _check_cancelled(cancel_event)
        if overwrite:
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise MiCloudError("REPAIR_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝写入", 400)
            if before_replace_hook is not None:
                before_replace_hook(target)
                _check_cancelled(cancel_event)
            os.replace(src, target)
        else:
            _rename_noreplace(src, target)

    try:
        publish(source)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    # fuse.cfs may refuse cross-directory rename. Copy into a hidden sibling,
    # never into the existing target; a failed copy or replace leaves it intact.
    fd, tmp_name = tempfile.mkstemp(prefix=".xmhub-micloud-", suffix=".tmp", dir=target.parent)
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        _copy_file_cancellable(source, tmp, cancel_event)
        _check_cancelled(cancel_event)
        try:
            st = source.stat()
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
        except (OSError, OverflowError, ValueError):
            # Preserve timestamps when supported; verified media remains usable otherwise.
            pass
        _apply_owner_mode(tmp, owner_ids, is_dir=False)
        publish(tmp)
    finally:
        tmp.unlink(missing_ok=True)

def apply_media_timestamp(path: Path, date_ms: int) -> None:
    if date_ms > 0:
        ts = date_ms / 1000.0
        try:
            os.utime(path, (ts, ts))
        except (OSError, OverflowError, ValueError):
            pass


def backfill_gallery_jpeg(path: Path, filename: str, mime_type: str, date_ms: int,
                          size: int) -> tuple[bool, int, str]:
    is_jpeg = mime_type == "image/jpeg" or filename.lower().endswith((".jpg", ".jpeg"))
    if not (is_jpeg and date_ms > 0 and size <= 64 * 1024 * 1024):
        return False, 0, ""
    patched, modified = ensure_jpeg_datetime_original(path.read_bytes(), date_ms)
    if not modified:
        return False, 0, ""
    path.write_bytes(patched)
    return True, len(patched), hashlib.sha1(patched).hexdigest().lower()


def download_and_decrypt_item(
    client: MiCloudClient,
    item: dict[str, Any],
    *,
    is_shared: bool,
    gallery_keys: dict[int, str],
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    final_filename: str,
    ensure_dest_dir: Callable[[], Path] | None = None,
    speed_limit_kbps: int = 0,
    exif_backfill_jpeg: bool = False,
    cancel_event: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
    known_disk_sha1s: set[str] | None = None,
    resume_enabled: bool = True,
    xmp_sidecar: bool = False,
    album_name: str = "",
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    allow_type_fallback: bool = False,
    path_allowed: Callable[[Path], bool] | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Stream-download, decrypt (RC4 / E2EE AES-256-CTR), verify SHA-1, and atomically commit."""
    item_id = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
    expected_sha1 = str(item.get("sha1") or "").strip().lower()
    expected_size = int(item.get("size") or 0)
    date_taken_raw = item.get("dateTaken")
    date_taken_ms = 0
    if (
        isinstance(date_taken_raw, (int, float))
        and not isinstance(date_taken_raw, bool)
        and math.isfinite(date_taken_raw)
        and date_taken_raw > 0
    ):
        try:
            date_taken_ms = int(date_taken_raw)
        except (OverflowError, ValueError):
            date_taken_ms = 0
    mime_type = str(item.get("mimeType") or "").lower()
    owner_ids = sandbox.data_owner_ids()

    def _exif_hook(merged_tmp: Path, _staging_dir: Path, cur_size: int, _full_sha1: str) -> tuple[bool, int, str]:
        return backfill_gallery_jpeg(merged_tmp, final_filename, mime_type, date_taken_ms, cur_size)

    def _xmp_hook(media_path: Path, staging: Path | None, only_if_missing: bool) -> None:
        if not xmp_sidecar:
            return
        if only_if_missing and (xmp_sidecar_path_for(media_path).exists() or xmp_sidecar_path_for(media_path).is_symlink()):
            return
        try:
            write_xmp_sidecar(
                media_path,
                item,
                album_name=album_name,
                staging_dir=staging,
                owner_ids=owner_ids,
                apply_mode_fn=_apply_owner_mode,
            )
        except (OSError, ValueError, OverflowError):
            pass

    preserve_existing_xmp = repair_mode is not None or (not item.get("exifInfo") and not item.get("geoInfo"))
    res = download_and_decrypt_kss_file(
        client,
        item_id=item_id,
        expected_sha1=expected_sha1,
        expected_size=expected_size,
        date_taken_ms=date_taken_ms,
        app_keys=gallery_keys,
        fetch_meta_fn=lambda: _fetch_storage_meta(
            client, item, is_shared=is_shared, allow_type_fallback=allow_type_fallback
        ),
        sandbox=sandbox,
        dest_dir=dest_dir,
        final_filename=final_filename,
        ensure_dest_dir=ensure_dest_dir,
        speed_limit_kbps=speed_limit_kbps,
        cancel_event=cancel_event,
        on_bytes=on_bytes,
        known_disk_sha1s=known_disk_sha1s,
        resume_enabled=resume_enabled,
        path_allowed=path_allowed,
        before_commit_hook=before_commit_hook,
        force_target_path=force_target_path,
        repair_mode=repair_mode,
        post_merge_hook=_exif_hook if exif_backfill_jpeg else None,
        after_commit_hook=_xmp_hook if xmp_sidecar else None,
        preserve_sidecar_on_commit=preserve_existing_xmp,
    )
    if res["status"] == "downloaded":
        res["exifModified"] = bool(res.get("bytesModified", False))
    return res

_THIS_MODULE = sys.modules[__name__]
_bind_gallery_module(_THIS_MODULE)


def download_and_decrypt_kss_file(*args: Any, **kwargs: Any) -> tuple[Path, str, int]:
    return _kss_download(*args, _gallery_mod=_THIS_MODULE, **kwargs)
