"""Xiaomi Cloud Gallery API and streaming 4 MiB block download/decrypt pipeline."""

from __future__ import annotations

import concurrent.futures
import ctypes
import errno
import hashlib
import math
import os
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator

from hub.security import DataPoolSandbox

from auth import MiCloudClient, MiCloudError
from hub.services.xiaomi_crypto import Aes256CtrStream, Rc4Stream
from hub.services.xiaomi_e2ee import E2eeError, calc_block_iv, unwrap_record_key
from exif import ensure_jpeg_datetime_original
from paths import sanitize_id_segment
from xmp import write_xmp_sidecar, xmp_sidecar_path_for

SYSTEM_ALBUM_NAMES: dict[str, str] = {
    "1": "相机",
    "2": "屏幕截图",
    "1000": "私密相册",
}
PRIVATE_ALBUM_ID = "1000"
CHUNK_SIZE = 64 * 1024
TEMP_STAGING_DIR_NAME = ".xmhub-micloud-tmp"
RESUME_BLOCK_TTL_SEC = 7 * 24 * 3600
_RESUMABLE_ERROR_CODES = frozenset(
    {"BLOCK_DOWNLOAD_FAILED", "BLOCK_HTTP_ERROR", "BLOCK_SHA1_MISMATCH", "BLOCK_NO_URL"}
)


class ItemDeletedOnCloudError(RuntimeError):
    """Raised when the cloud returns code 50050 (deleted / unavailable item)."""


class TaskCancelledError(RuntimeError):
    """Raised when an active sync task is cancelled by the owner."""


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


def fetch_profile_and_quota(client: MiCloudClient) -> dict[str, Any]:
    """Fetch profile nickname and camelCase quota fields from Xiaomi Cloud."""
    nickname = ""
    quota_used: int | None = None
    quota_total: int | None = None
    quota_level = ""
    quota_status = ""

    st_p, prof = client.get_json("/status/lite/profile")
    if st_p == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if st_p == 200 and prof.get("code") == 0:
        pdata = prof.get("data") or {}
        if isinstance(pdata, dict):
            nickname = str(pdata.get("nickname") or "").strip()

    st_d, det = client.get_json("/status/lite/alldetail")
    if st_d == 200 and det.get("code") == 0:
        ddata = det.get("data") or {}
        if isinstance(ddata, dict):
            raw_used = ddata.get("used")
            raw_total = ddata.get("totalQuota")
            if isinstance(raw_used, (int, float)) and not isinstance(raw_used, bool):
                quota_used = int(raw_used)
            if isinstance(raw_total, (int, float)) and not isinstance(raw_total, bool):
                quota_total = int(raw_total)
            quota_level = str(ddata.get("level") or "")
            quota_status = str(ddata.get("quotaStatus") or "")

    return {
        "nickname": nickname,
        "quotaUsedBytes": quota_used,
        "quotaTotalBytes": quota_total,
        "quotaLevel": quota_level,
        "quotaStatus": quota_status,
    }


def item_matches_media_filter(item: dict[str, Any], media_filter: str) -> bool:
    if media_filter == "all":
        return True
    is_video = str(item.get("type") or "image").lower() == "video"
    return is_video if media_filter == "video" else not is_video


_MAX_SAFE_INT_MS = 9_007_199_254_740_991  # 2**53 - 1, exact in IEEE-754 and fits SQLite INT64


def safe_date_taken_ms(raw: Any) -> int:
    if (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and math.isfinite(raw)
        and 0 < raw <= _MAX_SAFE_INT_MS
    ):
        return int(raw)
    return 0


def _checked_gallery_page(data: Any, rows: str, last: str, *, album: bool = False) -> None:
    def valid_item(item):
        if not isinstance(item, dict):
            return False
        key = item.get("albumId") if album else item.get("id") or item.get("sharedGalleryId")
        return type(key) in (str, int) and bool(str(key).strip())

    if (not isinstance(data, dict) or not isinstance(data.get(rows), list)
            or not isinstance(data.get(last), bool) or not all(valid_item(item) for item in data[rows])):
        raise MiCloudError("REBUILD_INCOMPLETE", "云相册列表的结构不完整，未执行重建", 409)


def _fetch_album_pages(client: MiCloudClient, is_shared: bool, *, strict_complete: bool = False,
                       cancel_event: threading.Event | None = None) -> list[dict[str, Any]]:
    albums: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    page_num = 0
    for _ in range(100):
        _check_cancelled(cancel_event)
        q = urllib.parse.urlencode(
            {
                "ts": _millis(),
                "pageNum": page_num,
                "pageSize": 50,
                "isShared": "true" if is_shared else "false",
                "numOfThumbnails": 0,
            }
        )
        st, payload = client.get_json(f"/gallery/user/album/list?{q}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if st != 200 or payload.get("code") != 0:
            raise MiCloudError("ALBUM_LIST_FAILED", f"获取相册列表失败（HTTP {st}, code={payload.get('code')}）", 502)
        data = payload.get("data") or {}
        if strict_complete:
            _checked_gallery_page(data, "albums", "isLastPage", album=True)
            for album in data["albums"]:
                aid = str(album["albumId"]).strip()
                if aid in seen_ids:
                    raise MiCloudError("REBUILD_INCOMPLETE", "云相册分页过程中相册重复，请重新扫描", 409)
                seen_ids.add(aid)
        batch = data.get("albums") or []
        albums.extend(batch)
        if data.get("isLastPage", True) or (not batch and not strict_complete):
            break
        page_num += 1
    else:
        if strict_complete:
            raise MiCloudError("REBUILD_INCOMPLETE", "云相册列表超过分页上限，未执行重建", 409)
    return albums


def list_albums(client: MiCloudClient, *, strict_complete: bool = False,
                cancel_event: threading.Event | None = None) -> dict[str, Any]:
    """Return regular/shared albums explicitly excluding Private Album (1000)."""
    personal = _fetch_album_pages(client, is_shared=False, strict_complete=strict_complete, cancel_event=cancel_event)
    shared = _fetch_album_pages(client, is_shared=True, strict_complete=strict_complete, cancel_event=cancel_event)

    normal_albums: list[dict[str, Any]] = []
    private_summary: dict[str, Any] = {
        "present": False,
        "albumId": PRIVATE_ALBUM_ID,
        "name": "私密相册",
        "count": 0,
    }
    for entry in personal:
        aid = str(entry.get("albumId") or "").strip()
        if not aid:
            continue
        count = int(entry.get("mediaCount") or 0)
        name = SYSTEM_ALBUM_NAMES.get(aid) or str(entry.get("name") or f"相册_{aid[-6:]}").strip()
        if aid == PRIVATE_ALBUM_ID:
            private_summary = {
                "present": True,
                "albumId": PRIVATE_ALBUM_ID,
                "name": name or "私密相册",
                "count": count,
            }
            continue
        normal_albums.append(
            {
                "albumId": aid,
                "name": name,
                "count": count,
                "isShared": False,
                "isSystem": aid in SYSTEM_ALBUM_NAMES,
            }
        )

    for entry in shared:
        aid = str(entry.get("albumId") or "").strip()
        if not aid:
            continue
        count = int(entry.get("mediaCount") or 0)
        name = str(entry.get("name") or f"共享相册_{aid[-6:]}").strip()
        normal_albums.append(
            {
                "albumId": aid,
                "name": name,
                "count": count,
                "isShared": True,
                "isSystem": False,
            }
        )

    return {
        "albums": normal_albums,
        "privateAlbum": private_summary,
    }


def iter_all_items_batches(
    client: MiCloudClient,
    *,
    album_id: str,
    sync_tag: str = "0",
    limit: int = 100,
    cancel_event: threading.Event | None = None,
    strict_complete: bool = False,
    on_complete=None,
    fold_history: bool = False,
) -> Iterator[tuple[list[dict[str, Any]], str, bool]]:
    """Yield (items, next_sync_tag, is_last_page) from /gallery/allitems for one album."""
    cur_tag = str(sync_tag or "0")
    seen_tags: set[str] = set()
    latest = {} if fold_history else None  # A zero-cursor rebuild replay must not publish superseded entries.
    for _ in range(10000):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        seen_tags.add(cur_tag)
        q = urllib.parse.urlencode(
            {
                "ts": _millis(),
                "groupId": str(album_id),
                "tag": cur_tag,
                "limit": max(1, min(int(limit), 100)),
                "simpleResult": "false",
                "withThumbnail": "false",
            }
        )
        st, payload = client.get_json(f"/gallery/allitems?{q}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if st != 200 or payload.get("code") != 0:
            raise MiCloudError("GALLERY_LIST_FAILED", f"拉取云相册列表失败（HTTP {st}, code={payload.get('code')}）", 502)
        data = payload.get("data") or {}
        if strict_complete or fold_history:
            _checked_gallery_page(data, "content", "lastPage")
        content = data.get("content") or []
        last_page = bool(data.get("lastPage", True))
        next_tag = str(data.get("syncTag") or cur_tag)
        if latest is None:
            yield list(content), next_tag, last_page
        else:
            for item in content:
                iid = str(item.get("id") or "").strip()
                if iid:
                    latest[iid] = item
        if last_page:
            token = data.get("syncTag")
            checkpoint = str(token) if type(token) in (str, int) and str(token).strip() not in ("", "0") else None
            if latest is not None:
                if cancel_event is not None and cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                # An intermediate pagination token is not an incremental checkpoint.
                yield list(latest.values()), checkpoint or str(sync_tag or "0"), True
            if on_complete is not None and checkpoint is not None:
                on_complete(checkpoint)
            return
        if next_tag == cur_tag or next_tag in seen_tags:
            break
        cur_tag = next_tag
    if strict_complete or fold_history:
        raise MiCloudError("REBUILD_INCOMPLETE", "云相册分页未完整结束，未执行重建", 409)


def iter_shared_album_items(
    client: MiCloudClient,
    shared_album_id: str,
    *,
    limit: int = 100,
    cancel_event: threading.Event | None = None,
    strict_complete: bool = False,
) -> Iterator[list[dict[str, Any]]]:
    """Yield batches of media items from a shared album."""
    cur_tag = "0"
    seen_tags: set[str] = set()
    for _ in range(5000):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        seen_tags.add(cur_tag)
        q = urllib.parse.urlencode({"tag": cur_tag, "limit": max(1, min(int(limit), 100))})
        safe_aid = urllib.parse.quote(str(shared_album_id), safe="")
        st, payload = client.get_json(f"/gallery/share/album/{safe_aid}/images?{q}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if st != 200 or payload.get("code") != 0:
            raise MiCloudError("SHARED_ALBUM_LIST_FAILED", f"拉取共享相册失败（HTTP {st}, code={payload.get('code')}）", 502)
        data = payload.get("data") or {}
        if strict_complete:
            _checked_gallery_page(data, "content", "lastPage")
        content = data.get("content") or []
        if content:
            yield list(content)
        last_page = bool(data.get("lastPage", True))
        next_tag = str(data.get("syncTag") or cur_tag)
        if last_page:
            return
        if next_tag == cur_tag or next_tag in seen_tags:
            break
        cur_tag = next_tag
    if strict_complete:
        raise MiCloudError("REBUILD_INCOMPLETE", "云相册分页未完整结束，未执行重建", 409)


def _fetch_storage_meta(
    client: MiCloudClient,
    item: dict[str, Any],
    *,
    is_shared: bool,
    allow_type_fallback: bool = False,
) -> dict[str, Any]:
    item_id = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
    item_type = str(item.get("type") or "image").lower()
    primary_kind = "video" if item_type == "video" else "image"
    kinds = (primary_kind, "image" if primary_kind == "video" else "video") if allow_type_fallback else (primary_kind,)
    last_err: MiCloudError | None = None
    saw_deleted = False
    for idx, kind in enumerate(kinds):
        if is_shared:
            q = urllib.parse.urlencode({"sharedGalleryId": item_id, "ts": _millis()})
            path = f"/gallery/share/{kind}/storage?{q}"
        else:
            q = urllib.parse.urlencode({"id": item_id, "ts": _millis()})
            path = f"/gallery/{kind}/storage?{q}"
        st, payload = client.get_json(path)
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        code = payload.get("code")
        if code == 50050:
            saw_deleted = True
            if idx + 1 < len(kinds):
                continue
            if last_err is not None:
                raise last_err
            raise ItemDeletedOnCloudError("云端文件已删除")
        if st != 200 or (code not in (0, None)):
            last_err = MiCloudError("STORAGE_META_FAILED", f"获取媒体分块信息失败（HTTP {st}, code={code}）", 502)
            if idx + 1 < len(kinds):
                continue
            raise last_err
        data = payload.get("data") if "code" in payload else payload
        if not isinstance(data, dict) or not isinstance(data.get("kss"), dict):
            raise MiCloudError("STORAGE_META_INVALID", "云端返回的 KSS 分块结构无效", 502)
        return data
    if last_err is not None:
        raise last_err
    if saw_deleted:
        raise ItemDeletedOnCloudError("云端文件已删除")
    raise MiCloudError("STORAGE_META_FAILED", "获取媒体分块信息失败", 502)


def check_item_exists_on_cloud(
    client: MiCloudClient,
    item: dict[str, Any],
    *,
    is_shared: bool,
    allow_type_fallback: bool = False,
) -> bool:
    """Return True if item exists on cloud, False on 50050, or propagate MiCloudError."""
    try:
        _fetch_storage_meta(client, item, is_shared=is_shared, allow_type_fallback=allow_type_fallback)
        return True
    except ItemDeletedOnCloudError:
        return False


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



def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")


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
) -> None:
    def publish(src: Path) -> None:
        _check_cancelled(cancel_event)
        if overwrite:
            if target.is_symlink() or (target.exists() and not target.is_file()):
                raise MiCloudError("REPAIR_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝写入", 400)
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

    def _download_one_block(idx: int, blk: dict[str, Any], out_path: Path, dl_path: Path) -> tuple[int, int, str]:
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
                    return sz, 0, blk_expected_sha1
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
                        with _open_staging_write(dl_path) as wf:
                            while True:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise TaskCancelledError("任务已停止")
                                if abort_event.is_set():
                                    raise _BlockAbortedError("同文件其他分块已失败")
                                raw_chunk = resp.read(CHUNK_SIZE)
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
                blk_sha1 = h_blk.hexdigest().lower()
                if blk_expected_sha1 and blk_sha1 != blk_expected_sha1:
                    raise MiCloudError("BLOCK_SHA1_MISMATCH", f"第 {idx} 个分块明文 SHA-1 校验失败", 502)
                _assert_safe_staging_path(dl_path)
                _assert_safe_staging_path(out_path)
                os.replace(dl_path, out_path)
                return written, written, blk_sha1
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
        single_block_sha1 = ""
        workers = min(2, len(blocks))
        if workers == 1:
            total_bytes, network_bytes, single_block_sha1 = _download_one_block(
                0, blocks[0], block_paths[0], dl_paths[0],
            )
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [
                    pool.submit(_download_one_block, idx, blk, block_paths[idx], dl_paths[idx])
                    for idx, blk in enumerate(blocks)
                ]
                try:
                    for fut in concurrent.futures.as_completed(futs):
                        blk_total, blk_net, _ = fut.result()
                        total_bytes += blk_total
                        network_bytes += blk_net
                except BaseException:
                    abort_event.set()
                    for f in futs:
                        f.cancel()
                    raise

        if len(blocks) == 1:
            # Single-block fast path: reuse the verified block SHA-1 and rename directly.
            full_sha1 = single_block_sha1
            if clean_expected_sha1 and full_sha1 != clean_expected_sha1:
                keep_verified_parts = False
                raise MiCloudError("FILE_SHA1_MISMATCH", "整文件明文 SHA-1 校验失败", 502)
            _check_cancelled(cancel_event)
            _assert_safe_staging_path(block_paths[0])
            _assert_safe_staging_path(merged_tmp)
            os.replace(block_paths[0], merged_tmp)
        else:
            # Merge blocks sequentially and verify full-file plaintext SHA-1.
            # All .part files remain on disk during merge, so verify remaining pool space for merged_tmp.
            sandbox.assert_pool_space_available(total_bytes)
            h_full = hashlib.sha1()
            with _open_staging_write(merged_tmp) as wf:
                for bp in block_paths:
                    _assert_safe_staging_path(bp)
                    with bp.open("rb") as rf:
                        while True:
                            _check_cancelled(cancel_event)
                            buf = rf.read(CHUNK_SIZE)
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

        apply_media_timestamp(merged_tmp, clean_date_ms)
        _apply_owner_mode(merged_tmp, owner_ids, is_dir=False)

        _check_cancelled(cancel_event)
        if before_commit_hook is not None:
            before_commit_hook(final_path)
        _check_cancelled(cancel_event)
        if repair_mode == "overwrite" and force_target_path is not None:
            _publish_verified_file(merged_tmp, final_path, owner_ids, cancel_event, overwrite=True)
        else:
            # The target name was chosen before download. A concurrent SMB/App
            # write may have claimed it since then; exclusive publication is authoritative.
            for _ in range(1000):
                try:
                    _publish_verified_file(merged_tmp, final_path, owner_ids, cancel_event)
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
