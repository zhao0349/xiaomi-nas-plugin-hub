"""Xiaomi Cloud Gallery HTTP API helpers (profile, quota, albums, item pagination)."""

from __future__ import annotations

import math
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any

from auth import MiCloudClient, MiCloudError

SYSTEM_ALBUM_NAMES: dict[str, str] = {
    "1": "相机",
    "2": "屏幕截图",
    "1000": "私密相册",
}
PRIVATE_ALBUM_ID = "1000"


class ItemDeletedOnCloudError(RuntimeError):
    """Raised when the cloud returns code 50050 (deleted / unavailable item)."""


class TaskCancelledError(RuntimeError):
    """Raised when an active sync task is cancelled by the owner."""


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")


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
