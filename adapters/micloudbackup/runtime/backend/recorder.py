"""Xiaomi Cloud Recorder (`i.mi.com/record`) API client and metadata parser.

Uses the verified SFS recorder endpoints with the existing `i.mi.com` session:
  - List: `GET /sfs/ns/recorder/dir/0/list?offset=...&limit=500&_dc=...`
  - Storage: `GET /sfs/ns/recorder/file/{id}/block/storage?ts=...`
  - E2EE decryption uses the `micloud` keybag namespace appKeys.
  - Trash (`/sfs/ns/recorder/deleted`) is NOT downloadable (`code: 50202`) and
    is intentionally excluded without calling `/recover` or `/delete`.
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any
from collections.abc import Callable

from audio_meta import backfill_mp3_id3v23_file, write_recorder_sidecar
from auth import MiCloudClient, MiCloudError
from gallery import (
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _apply_owner_mode,
    download_and_decrypt_kss_file,
)
from hub.security import DataPoolSandbox
from paths import RECORDER_CATEGORY_LABELS, VALID_RECORDER_CATEGORIES, sanitize_media_filename

RECORDER_CLOUD_DELETED_CODES = frozenset({50202, 50050})
RECORDER_TYPE_CODE_MAP = {
    0: "recorder",
    1: "phonecall",
    2: "fm",
    3: "app",
}
RECORDER_APP_LABELS = {
    1: "微信",
    2: "企业微信",
}
_BITRATE_ESTIMATE_MAP = {
    "1_mp3": 8_000,
    "0_mp3": 64_000,
    "0_amr": 24_000,
    "0_3gpp": 160_000,
    "2_mp3": 32_000,
}
_EXT_MIME_MAP = {
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "amr": "audio/amr",
    "3gpp": "audio/3gpp",
    "3gp": "audio/3gpp",
    "wav": "audio/wav",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
}
_TS14_RE = re.compile(r"^\d{14}$")
_MAX_SAFE_INT_MS = 9_007_199_254_740_991


def _millis() -> int:
    return int(time.time() * 1000)


def _safe_ms(raw: Any) -> int:
    if (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and math.isfinite(raw)
        and 0 < raw <= _MAX_SAFE_INT_MS
    ):
        return int(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if text.isdigit():
            val = int(text)
            if 0 < val <= _MAX_SAFE_INT_MS:
                return val
    return 0


def _safe_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, (int, float)):
        return int(raw) if math.isfinite(raw) else default
    text = str(raw).strip()
    if text and text.lstrip("-").isdigit():
        return int(text)
    return default


def _unwrap_recorder_payload(payload: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
    raw_code = payload.get("code")
    if isinstance(raw_code, str) and raw_code.lstrip("-").isdigit():
        code: int | None = int(raw_code)
    elif isinstance(raw_code, int) and not isinstance(raw_code, bool):
        code = raw_code
    else:
        code = None
    data = payload.get("data")
    if isinstance(data, dict):
        return code, data
    if "code" not in payload:
        return code, payload
    return code, {}


def _parse_extra_info_whitelist(raw_extra: Any) -> dict[str, Any]:
    """Extract ONLY safe semantic metadata fields from `extraInfo` (never `encryptInfo`)."""
    out = {"mark": "", "time": 0, "appType": 0, "appTypeTime": 0}
    if not raw_extra:
        return out
    obj: Any = raw_extra
    if isinstance(raw_extra, str):
        try:
            obj = json.loads(raw_extra)
        except ValueError:
            return out
    if not isinstance(obj, dict):
        return out
    mark_val = obj.get("mark")
    if isinstance(mark_val, str):
        out["mark"] = mark_val.strip()
    out["time"] = max(0, _safe_int(obj.get("time"), 0))
    out["appType"] = max(0, _safe_int(obj.get("appType"), 0))
    out["appTypeTime"] = max(0, _safe_int(obj.get("appTypeTime"), 0))
    return out


def parse_recorder_item(raw: dict[str, Any]) -> dict[str, Any]:
    """Parse a raw `/sfs/ns/recorder/dir/0/list` entry mirroring official `mo()`."""
    item_id = str(raw.get("id") or "").strip()
    ver = str(raw.get("ver") or "").strip()
    sha1 = str(raw.get("sha1") or "").strip().lower()
    size = max(0, _safe_int(raw.get("size"), 0))

    name_buf = str(raw.get("name") or "")
    upload_ms = 0
    file_ms = 0
    type_code = -1
    duration_sec = -1

    idx = name_buf.rfind("_")
    if idx > -1:
        tail = name_buf[idx + 1 :]
        if tail.isdigit():
            upload_ms = _safe_ms(tail)
        name_buf = name_buf[:idx]

    idx = name_buf.rfind("_")
    if idx > -1:
        tail = name_buf[idx + 1 :]
        if tail.isdigit():
            file_ms = _safe_ms(tail)
        name_buf = name_buf[:idx]

    idx = name_buf.rfind("_")
    if idx > -1:
        tail = name_buf[idx + 1 :]
        if tail.lstrip("-").isdigit():
            type_code = int(tail)
        name_buf = name_buf[:idx]

    last_dot = name_buf.rfind(".")
    last_us = name_buf.rfind("_")
    if last_us > -1 and last_us > last_dot:
        tail = name_buf[last_us + 1 :]
        if tail.lstrip("-").isdigit():
            duration_sec = int(tail)
        name_buf = name_buf[:last_us]
        last_dot = name_buf.rfind(".")

    if last_dot > -1:
        ext = name_buf[last_dot + 1 :].lower()
        base = name_buf[:last_dot]
    else:
        ext = ""
        base = name_buf

    if duration_sec == -1:
        bitrate = _BITRATE_ESTIMATE_MAP.get(f"{type_code}_{ext}", 64_000)
        duration_sec = int(round((8 * size) / bitrate)) if size > 0 else 0
    if duration_sec == 0 and size > 0:
        duration_sec = 1

    category = RECORDER_TYPE_CODE_MAP.get(type_code, "recorder")
    category_label = RECORDER_CATEGORY_LABELS.get(category, "普通录音")

    clean_base = base.strip()
    if type_code in (1, 2, 3) and "@" in clean_base:
        clean_base = clean_base.split("@", 1)[1].strip()

    contact_name = ""
    phone_number = ""
    if type_code in (1, 3):
        us = clean_base.rfind("_")
        if us > -1 and _TS14_RE.fullmatch(clean_base[us + 1 :]):
            head_part = clean_base[:us]
            lp = head_part.rfind("(")
            if lp > -1 and head_part.endswith(")"):
                contact_name = head_part[:lp].strip()
                phone_number = head_part[lp + 1 : -1].strip()
            else:
                phone_number = head_part.strip()

    extra = _parse_extra_info_whitelist(raw.get("extraInfo"))
    app_type = int(extra["appType"])
    app_label = RECORDER_APP_LABELS.get(app_type, "")
    recorded_at_ms = file_ms if file_ms > 0 else _safe_ms(raw.get("create_time"))
    uploaded_at_ms = upload_ms if upload_ms > 0 else _safe_ms(raw.get("modify_time"))

    mime_type = _EXT_MIME_MAP.get(ext, "application/octet-stream")
    raw_clean_filename = f"{clean_base}.{ext}" if (clean_base and ext) else (clean_base or f"recording.{ext or 'bin'}")
    safe_file_name = sanitize_media_filename(raw_clean_filename, item_id, mime_type)

    return {
        "id": item_id,
        "ver": ver,
        "sha1": sha1,
        "size": size,
        "category": category,
        "categoryLabel": category_label,
        "typeCode": type_code if type_code >= 0 else 0,
        "title": clean_base or Path(safe_file_name).stem,
        "fileName": safe_file_name,
        "extension": ext,
        "mimeType": mime_type,
        "durationSec": max(0, duration_sec),
        "recordedAtMs": recorded_at_ms,
        "uploadedAtMs": uploaded_at_ms,
        "contactName": contact_name,
        "phoneNumber": phone_number,
        "appType": app_type,
        "appLabel": app_label,
        "mark": str(extra["mark"]),
    }


def list_recordings_ex(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    limit: int = 500,
    max_pages: int = 200,
    strict_complete: bool = False,
    on_page=None,
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch and normalize active cloud recordings via offset paging with deduplication.

    Returns `(items, truncated)` where `truncated` is True when `max_pages` is exhausted
    with a full page still returned.
    """
    results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    offset = 0
    page_limit = max(1, min(int(limit), 500))
    pages = max(1, int(max_pages))
    truncated = False
    for page_idx in range(pages):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        q = urllib.parse.urlencode({"offset": str(offset), "limit": str(page_limit), "_dc": str(_millis())})
        st, payload = client.get_json(f"/sfs/ns/recorder/dir/0/list?{q}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        code, data = _unwrap_recorder_payload(payload)
        if st != 200 or code not in (0, None):
            raise MiCloudError("RECORDER_LIST_FAILED", f"获取云录音列表失败（HTTP {st}, code={code}）", 502)
        raw_list = data.get("list")
        if strict_complete and (not isinstance(raw_list, list) or
                any(not isinstance(r, dict) or type(r.get("id")) not in (str, int)
                    or not str(r["id"]).strip() for r in raw_list)):
            raise MiCloudError("REBUILD_INCOMPLETE", "录音列表不完整，未执行重建", 409)
        batch = raw_list if isinstance(raw_list, list) else []
        if not batch:
            break
        for raw_item in batch:
            if not isinstance(raw_item, dict):
                continue
            parsed = parse_recorder_item(raw_item)
            item_id = parsed["id"]
            if strict_complete and item_id in seen_ids:
                raise MiCloudError("REBUILD_INCOMPLETE", "录音分页过程中条目重复，请重新扫描", 409)
            if item_id and item_id not in seen_ids:
                seen_ids.add(item_id)
                results.append(parsed)
        if on_page:
            on_page(page_idx + 1, len(results))
        if len(batch) < page_limit:
            break
        if page_idx == pages - 1:
            truncated = True
            break
        offset += len(batch)
    return results, truncated


def list_recordings(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    limit: int = 500,
    max_pages: int = 200,
) -> list[dict[str, Any]]:
    """Fetch and normalize all active cloud recordings via offset paging."""
    items, _ = list_recordings_ex(client, cancel_event=cancel_event, limit=limit, max_pages=max_pages)
    return items


def summarize_recordings(client: MiCloudClient) -> dict[str, Any]:
    """Return total and per-category counts for recorder task configuration UI."""
    items = list_recordings(client)
    counts = {cat: 0 for cat in VALID_RECORDER_CATEGORIES}
    for it in items:
        cat = str(it.get("category") or "recorder")
        counts[cat] = counts.get(cat, 0) + 1
    return {
        "totalCount": len(items),
        "categories": [
            {
                "category": cat,
                "label": RECORDER_CATEGORY_LABELS[cat],
                "count": counts.get(cat, 0),
            }
            for cat in VALID_RECORDER_CATEGORIES
        ],
    }


def fetch_recorder_storage_meta(client: MiCloudClient, item_id: str) -> dict[str, Any]:
    """Fetch KSS block metadata and optional E2EE encryptInfo for one recording."""
    encoded_id = urllib.parse.quote(str(item_id), safe="")
    st, payload = client.get_json(f"/sfs/ns/recorder/file/{encoded_id}/block/storage?ts={_millis()}")
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    code, data = _unwrap_recorder_payload(payload)
    if code in RECORDER_CLOUD_DELETED_CODES:
        raise ItemDeletedOnCloudError("云端录音已删除")
    if st != 200 or code not in (0, None):
        raise MiCloudError("STORAGE_META_FAILED", f"获取录音分块信息失败（HTTP {st}, code={code}）", 502)
    if not isinstance(data.get("kss"), dict):
        raise MiCloudError("STORAGE_META_INVALID", "云端返回的录音 KSS 分块结构无效", 502)
    return data


def check_recorder_item_exists_on_cloud(client: MiCloudClient, item_id: str) -> bool:
    """Return True if recording exists on cloud, False on 50202/50050, or propagate MiCloudError."""
    try:
        fetch_recorder_storage_meta(client, item_id)
        return True
    except ItemDeletedOnCloudError:
        return False


def download_and_decrypt_recording(
    client: MiCloudClient,
    item: dict[str, Any],
    *,
    micloud_keys: dict[int, str],
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    final_filename: str,
    ensure_dest_dir: Callable[[], Path] | None = None,
    speed_limit_kbps: int = 0,
    audio_tag_backfill_mp3: bool = False,
    metadata_sidecar: bool = False,
    cancel_event: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
    known_disk_sha1s: set[str] | None = None,
    resume_enabled: bool = True,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Stream-download, decrypt (RC4 / E2EE `micloud` AES-256-CTR), verify, and commit one recording."""
    item_id = str(item.get("id") or "").strip()
    expected_sha1 = str(item.get("sha1") or "").strip().lower()
    expected_size = max(0, _safe_int(item.get("size"), 0))
    recorded_at_ms = _safe_ms(item.get("recordedAtMs"))
    owner_ids = sandbox.data_owner_ids()

    def _post_merge(merged_tmp: Path, staging_dir: Path, _cur_size: int, _full_sha1: str) -> tuple[bool, int, str]:
        if not audio_tag_backfill_mp3:
            return False, 0, ""
        if not final_filename.lower().endswith(".mp3"):
            return False, 0, ""
        return backfill_mp3_id3v23_file(merged_tmp, staging_dir, item)

    def _after_commit(target_path: Path, staging_dir: Path | None, only_if_missing: bool) -> None:
        if not metadata_sidecar:
            return
        if only_if_missing:
            sp = target_path.with_name(f"{target_path.name}.json")
            if sp.exists() or sp.is_symlink():
                return
        try:
            write_recorder_sidecar(
                target_path,
                item,
                staging_dir=staging_dir,
                owner_ids=owner_ids,
                apply_mode_fn=_apply_owner_mode,
            )
        except (OSError, ValueError, OverflowError):
            pass

    return download_and_decrypt_kss_file(
        client,
        item_id=item_id,
        expected_sha1=expected_sha1,
        expected_size=expected_size,
        date_taken_ms=recorded_at_ms,
        app_keys=micloud_keys,
        fetch_meta_fn=lambda: fetch_recorder_storage_meta(client, item_id),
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
        post_merge_hook=_post_merge if audio_tag_backfill_mp3 else None,
        after_commit_hook=_after_commit if metadata_sidecar else None,
        preserve_sidecar_on_commit=(repair_mode is not None),
    )
