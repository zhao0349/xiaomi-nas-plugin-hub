"""Xiaomi Cloud Drive (`i.mi.com/drive/h5`) API client and safe file helpers.

Uses the verified official Drive v2 endpoints with the existing `i.mi.com` session:
  - Root children: `GET /drive/v2/user/folders/children?parentId=0&pageNo=...&limit=100`
  - Incremental/full tree sync: `GET /drive/v2/user/records/sync?limit=200&syncToken=...`
  - Download ticket: `GET /drive/v2/user/files/download?ids=["<id>"]`
  - E2EE decryption uses the `micloud` keybag namespace appKeys.

Cloud read-only guarantee:
  - Only sends HTTP GET requests; never calls delete/rename/move/create/commit.
  - Non-normal `privacyStatus` nodes (private folders/files) are filtered out.
"""

from __future__ import annotations

import collections
import hashlib
import json
import math
import os
import stat as _stat
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from auth import MiCloudClient, MiCloudError
from gallery import (
    ItemDeletedOnCloudError,
    TEMP_STAGING_DIR_NAME,
    TaskCancelledError,
    _apply_owner_mode,
    _choose_final_path,
    _copy_file_cancellable,
    _file_sha1,
    _publish_verified_file,
    download_and_decrypt_kss_file,
)
from hub.security import DataPoolSandbox
from paths import (
    build_drive_history_rel_path,
    drive_disambiguated_segment,
    drive_smb_name_key,
    is_drive_disambiguated_name,
    sanitize_drive_filename,
    sanitize_drive_segment,
)

DRIVE_ROOT_FOLDER_ID = "0"
DRIVE_SYNC_CURSOR_KEY = "__drive_sync__"
DRIVE_CLOUD_DELETED_CODES = frozenset({11004, 20001, 50050, 50202})
DRIVE_PRIVACY_WITHDRAWN_CODE = 53003
EMPTY_SHA1 = "da39a3ee5e6b4b0d3255bfef95601890afd80709"
MAX_DRIVE_TREE_DEPTH = 64
_MAX_SAFE_INT_MS = 9_007_199_254_740_991


def _safe_int(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool) or raw is None:
        return default
    if isinstance(raw, (int, float)):
        return int(raw) if math.isfinite(raw) else default
    text = str(raw).strip()
    if text and text.lstrip("-").isdigit():
        return int(text)
    return default


def _safe_ms(raw: Any) -> int:
    val = _safe_int(raw, 0)
    if 0 < val <= _MAX_SAFE_INT_MS:
        return val
    return 0


def _unwrap_drive_payload(payload: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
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


def _raise_for_drive_error(st: int, code: int | None, context_msg: str) -> None:
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if code == DRIVE_PRIVACY_WITHDRAWN_CODE:
        raise MiCloudError(
            "DRIVE_PRIVACY_WITHDRAWN",
            "当前账号已撤回小米云盘隐私授权，无法访问云盘数据",
            403,
        )
    if st != 200 or code not in (0, None):
        raise MiCloudError("DRIVE_API_FAILED", f"{context_msg}（HTTP {st}, code={code}）", 502)


def _is_normal_active_node(node: dict[str, Any]) -> bool:
    status = str(node.get("status") or "normal").strip().lower()
    if status != "normal":
        return False
    privacy = str(node.get("privacyStatus") or "").strip().upper()
    if privacy and privacy != "NORMAL":
        return False
    return True


def _normalize_drive_record(raw: dict[str, Any]) -> dict[str, Any]:
    nid = str(raw.get("id") if raw.get("id") is not None else raw.get("cloudId") or "").strip()
    parent_raw = raw.get("parentId") if raw.get("parentId") is not None else raw.get("parentCloudId")
    parent_id = str(parent_raw if parent_raw is not None else DRIVE_ROOT_FOLDER_ID).strip() or DRIVE_ROOT_FOLDER_ID
    ntype = str(raw.get("type") or "file").strip().lower()
    if ntype not in ("file", "folder"):
        ntype = "file"
    privacy = str(raw.get("privacyStatus") or "NORMAL").strip().upper() or "NORMAL"
    status = str(raw.get("status") or "normal").strip().lower() or "normal"
    size = max(0, _safe_int(raw.get("size"), 0))
    sha1 = str(raw.get("sha1") or "").strip().lower()
    if ntype == "file" and size == 0 and not sha1:
        sha1 = EMPTY_SHA1
    return {
        "id": nid,
        "parentId": parent_id,
        "type": ntype,
        "name": str(raw.get("name") or ""),
        "status": status,
        "privacyStatus": privacy,
        "size": size,
        "sha1": sha1,
        "createTimeMs": _safe_ms(raw.get("createTime")),
        "modifyTimeMs": _safe_ms(raw.get("modifyTime")),
        "revision": str(raw.get("revision") or ""),
    }


def list_drive_root_summary(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 50,
    limit: int = 100,
) -> dict[str, Any]:
    """Fetch top-level folders and root file count from `/drive/v2/user/folders/children`."""
    folders: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    root_file_count = 0
    page_limit = max(1, min(int(limit), 200))
    pages = max(1, int(max_pages))
    for page_no in range(1, pages + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "parentId": DRIVE_ROOT_FOLDER_ID,
                "pageNo": str(page_no),
                "limit": str(page_limit),
            }
        )
        st, payload = client.get_json(f"/drive/v2/user/folders/children?{qs}")
        code, data = _unwrap_drive_payload(payload)
        _raise_for_drive_error(st, code, "获取云盘根目录列表失败")
        if "records" in data and isinstance(data["records"], list):
            batch = data["records"]
        elif isinstance(data.get("list"), list):
            batch = data["list"]
        else:
            batch = []
        if not batch:
            break
        for raw_item in batch:
            if not isinstance(raw_item, dict):
                continue
            norm = _normalize_drive_record(raw_item)
            nid = norm["id"]
            if not nid or nid in seen_ids:
                continue
            seen_ids.add(nid)
            if not _is_normal_active_node(norm):
                continue
            if norm["type"] == "folder":
                folders.append(
                    {
                        "folderId": nid,
                        "name": norm["name"] or f"文件夹_{nid[-6:]}",
                        "modifyTime": int(norm["modifyTimeMs"] // 1000) if norm["modifyTimeMs"] > 0 else 0,
                    }
                )
            else:
                root_file_count += 1
        if not bool(data.get("hasMore")):
            break

    return {
        "folders": folders,
        "rootFileCount": root_file_count,
        "totalRootCount": len(folders) + root_file_count,
    }


def sync_drive_records_ex(
    client: MiCloudClient,
    *,
    sync_token: str = "",
    cancel_event: threading.Event | None = None,
    limit: int = 200,
    max_pages: int = 500,
    require_full_metadata: bool = False,
    reject_ambiguous_empty: bool = False,
    on_page=None,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Pull incremental or full Drive records, keeping the latest state per node ID."""
    merged: dict[str, dict[str, Any]] = {}
    cur_token = str(sync_token or "")
    seen_tokens: set[str] = {cur_token} if cur_token else set()
    page_limit = max(1, min(int(limit), 200))
    pages = max(1, int(max_pages))
    truncated = False

    for page_idx in range(pages):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode({"limit": str(page_limit), "syncToken": cur_token})
        st, payload = client.get_json(f"/drive/v2/user/records/sync?{qs}")
        code, data = _unwrap_drive_payload(payload)
        _raise_for_drive_error(st, code, "同步云盘变更记录失败")
        raw_list = data.get("list")
        if not isinstance(raw_list, list):
            truncated = True
        batch = raw_list if isinstance(raw_list, list) else []
        for raw_item in batch:
            if not isinstance(raw_item, dict):
                truncated = True
                continue
            norm = _normalize_drive_record(raw_item)
            if require_full_metadata or reject_ambiguous_empty:
                # Missing size is not evidence that an existing drive file is empty.
                raw_size = raw_item.get("size")
                if norm["type"] == "file" and not (
                    (type(raw_size) is int and raw_size >= 0) or
                    (isinstance(raw_size, str) and raw_size.isascii() and raw_size.isdecimal())
                ):
                    norm["size"] = None
                    norm["sha1"] = str(raw_item.get("sha1") or "").strip().lower()
                if (require_full_metadata and str(raw_item.get("type") or "").lower() not in ("file", "folder")
                        and _is_normal_active_node(norm)):
                    truncated = True
            if norm["id"]:
                merged[norm["id"]] = norm
            else:
                truncated = True
        if on_page:
            on_page(page_idx + 1, len(merged))
        if require_full_metadata and (type(data.get("hasMore")) not in (int, bool)
                                      or data["hasMore"] not in (False, True)):
            truncated = True
        next_token = str(data.get("syncToken") or cur_token)
        has_more = bool(data.get("hasMore"))
        if not has_more:
            cur_token = next_token
            break
        if not next_token or next_token in seen_tokens:
            cur_token = next_token or cur_token
            truncated = True
            break
        if page_idx == pages - 1:
            cur_token = next_token
            truncated = True
            break
        seen_tokens.add(next_token)
        cur_token = next_token

    if reject_ambiguous_empty and any(
        node["type"] == "file" and _is_normal_active_node(node) and
        node["size"] is None and not node["sha1"] for node in merged.values()
    ):
        raise MiCloudError("DRIVE_CONTENT_METADATA_INCOMPLETE",
                           "云盘清单未提供文件大小或摘要，无法确认文件为空。本次未写入文件或更新同步进度，请稍后重试。", 502)
    return list(merged.values()), cur_token, truncated


def drive_parent_id(node: dict[str, Any]) -> str:
    return str(node.get("parentId") if node.get("parentId") is not None else DRIVE_ROOT_FOLDER_ID).strip() or DRIVE_ROOT_FOLDER_ID


def _drive_base_segment(node: dict[str, Any]) -> str:
    sanitizer = sanitize_drive_segment if node.get("type") == "folder" else sanitize_drive_filename
    return sanitizer(str(node.get("name") or ""), str(node["id"]),
                     is_root_child=(drive_parent_id(node) == DRIVE_ROOT_FOLDER_ID))


def allocate_drive_path_segments(
    nodes: list[dict[str, Any]],
    reservations: list[tuple[str, str, str, str]] | None = None,
    legacy_rows: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], list[tuple[str, str, str, str]]]:
    """Assign one readable segment per node in a shared file/folder sibling namespace.

    Reservations survive rename, deletion and full tree refresh: retained backups
    must never be confused with a different node that later takes the same name.
    """
    assigned = {}
    occupied = {}
    for parent, nid, base, segment in sorted(reservations or []):
        slot = (parent, drive_smb_name_key(segment))
        if slot in occupied and occupied[slot] != nid:
            continue
        occupied[slot] = nid
        assigned[(parent, nid, base)] = segment
    result: dict[str, str] = {}
    new_rows: list[tuple[str, str, str, str]] = []

    def available(parent: str, nid: str, segment: str) -> bool:
        return occupied.get((parent, drive_smb_name_key(segment)), nid) == nid

    def reserve(parent: str, nid: str, base: str, segment: str) -> None:
        key = (parent, nid, base)
        if key not in assigned and available(parent, nid, segment):
            assigned[key] = segment
            occupied[(parent, drive_smb_name_key(segment))] = nid
            new_rows.append((*key, segment))

    active = {str(n["id"]): n for n in nodes if n.get("id") and
              n.get("type") in ("file", "folder") and _is_normal_active_node(n)}
    folders = {nid: n for nid, n in active.items() if n["type"] == "folder"}
    # On upgrade, prefer paths already confirmed in the old synced_items ledger.
    # A colliding old path can only be claimed once; other nodes get new names.
    if not reservations and legacy_rows:
        def legacy_parts(row: dict[str, Any]) -> list[str]:
            parts = str(row.get("relPath") or "").split("/")
            if any(not p or p in (".", "..") or "\\" in p for p in parts):
                return []
            return parts

        def legacy_key(row: dict[str, Any]) -> tuple[str, ...]:
            return tuple(drive_smb_name_key(p) for p in legacy_parts(row))

        # A deleted or now-private item may still claim the old path in the
        # ledger. Do not let a live item reuse that path during migration.
        legacy_counts = collections.Counter(legacy_key(r) for r in legacy_rows)
        # A descendant in the old ledger is evidence of a historical
        # directory, even if a root/sibling file has an SMB-equivalent name.
        # Preserve that directory before considering historical file leaves.
        directory_keys = {key[:depth] for key in legacy_counts for depth in range(1, len(key))}
        retained_keys = {legacy_key(r) for r in legacy_rows if legacy_counts[legacy_key(r)] > 1
                         and (str(r["itemId"]) not in active or r.get("cloudDeleted"))}

        for row in sorted(legacy_rows, key=lambda r: str(r["itemId"])):
            nid = str(row["itemId"])
            parts = legacy_parts(row)
            node = active.get(nid)
            if node is None or not parts:
                continue
            raw, _ = resolve_drive_tree_rel_path(node, folders, {})
            if raw is None or len(raw) != len(parts) or (
                tuple(drive_smb_name_key(p) for p in parts[:-1]) !=
                tuple(drive_smb_name_key(p) for p in raw[:-1])
            ):
                continue
            chain = [node]
            while drive_parent_id(chain[-1]) != DRIVE_ROOT_FOLDER_ID:
                chain.append(folders[drive_parent_id(chain[-1])])
            for entry, segment in zip(reversed(chain), parts):
                parent = drive_parent_id(entry)
                eid = str(entry["id"])
                base = _drive_base_segment(entry)
                # Recognize the old collision suffix, not an arbitrary former
                # name after an interrupted cloud rename.
                if entry["type"] == "file":
                    if legacy_key(row) in retained_keys or legacy_key(row) in directory_keys:
                        continue
                    if drive_smb_name_key(segment) != drive_smb_name_key(base) and not (
                        is_drive_disambiguated_name(segment, base, eid)
                        and sanitize_drive_filename(segment, eid, is_root_child=(parent == DRIVE_ROOT_FOLDER_ID)) == segment
                    ):
                        continue
                key = drive_smb_name_key(base)
                if not available(parent, eid, segment):
                    # A conflicting ancestor does not establish this branch's
                    # physical ownership; do not adopt its descendants.
                    break
                if (parent, eid, key) not in assigned:
                    reserve(parent, eid, key, segment)

        # Deleted nodes may have vanished from the old cache. Keep their
        # retained paths reserved too, including unknown historical directories.
        # The first unclaimed directory is sufficient to protect its subtree.
        for row in sorted(legacy_rows, key=lambda r: (legacy_key(r) not in retained_keys,
                                                     str(r["itemId"]) in active, str(r["itemId"]))):
            parent = DRIVE_ROOT_FOLDER_ID
            parts = legacy_parts(row)
            nid = str(row["itemId"])
            expected = []
            cur = active.get(nid)
            while cur is not None and drive_parent_id(cur) != DRIVE_ROOT_FOLDER_ID:
                pid = drive_parent_id(cur)
                if pid in expected or len(expected) >= MAX_DRIVE_TREE_DEPTH:
                    expected = []
                    break
                expected.append(pid)
                cur = folders.get(pid)
            expected.reverse()
            ambiguous = False
            for idx, segment in enumerate(parts):
                key = drive_smb_name_key(segment)
                owner = occupied.get((parent, key))
                if idx == len(parts) - 1:
                    if owner is None and legacy_key(row) not in directory_keys:
                        retained_id = nid
                        if nid in active and (legacy_key(row) in retained_keys or ambiguous or
                                              parent != drive_parent_id(active[nid])):
                            retained_id = "\x00legacy:leaf:" + hashlib.sha256(str(row["relPath"]).encode("utf-8")).hexdigest()
                        reserve(parent, retained_id, key, segment)
                    break
                if owner in folders:
                    if nid in active and (idx >= len(expected) or expected[idx] != owner):
                        ambiguous = True
                    parent = owner
                    continue
                if owner is None:
                    # A missing parent has no reliably recoverable cloud ID.
                    historical_id = "\x00legacy:dir:" + hashlib.sha256("/".join(parts[:idx + 1]).encode("utf-8")).hexdigest()
                    reserve(parent, historical_id, key, segment)
                break

    # First honor persisted mappings, then give every available literal name
    # precedence over synthesized suffixes (including names that look suffixed).
    pending = []
    for nid, node in sorted(active.items(), key=lambda item: (item[1]["type"] != "folder", item[0])):
        parent = drive_parent_id(node)
        base = _drive_base_segment(node)
        key = drive_smb_name_key(base)
        existing = assigned.get((parent, nid, key))
        if existing is not None:
            result[nid] = existing
        elif available(parent, nid, base):
            reserve(parent, nid, key, base)
            result[nid] = base
        else:
            pending.append((nid, node, parent, base, key))
    for nid, node, parent, base, key in pending:
        token = hashlib.sha256(nid.encode("utf-8")).hexdigest()[:12]
        counter = 0
        while True:
            suffix = f"_{token}" + (f"_{counter}" if counter else "")
            segment = drive_disambiguated_segment(base, suffix, is_folder=(node["type"] == "folder"))
            if available(parent, nid, segment):
                break
            counter += 1
        reserve(parent, nid, key, segment)
        result[nid] = segment
    return result, new_rows


def drive_node_definitely_unavailable(node: dict[str, Any], node_map: dict[str, dict[str, Any]]) -> bool:
    """Missing ancestry is inconclusive; explicit invalid or cyclic chains are not."""
    if node.get("type") != "file" or not _is_normal_active_node(node):
        return True
    visited = {str(node["id"])}
    parent = drive_parent_id(node)
    for _ in range(MAX_DRIVE_TREE_DEPTH):
        if parent == DRIVE_ROOT_FOLDER_ID:
            return False
        if parent in visited:
            return True
        visited.add(parent)
        ancestor = node_map.get(parent)
        if ancestor is None:
            return False
        if ancestor.get("type") != "folder" or not _is_normal_active_node(ancestor):
            return True
        parent = drive_parent_id(ancestor)
    return True


def resolve_drive_tree_rel_path(
    node: dict[str, Any],
    folder_map: dict[str, dict[str, Any]],
    segment_map: dict[str, str] | None = None,
    *, include_folders: bool = False,
) -> tuple[tuple[str, ...] | None, str]:
    """Resolve `(rel_segments, top_folder_id)` for a public, active Drive file or requested folder.

    Returns `(None, "")` when the file is deleted, non-normal privacy, orphaned,
    cyclic, or deeper than `MAX_DRIVE_TREE_DEPTH`.
    """
    node_type = str(node.get("type") or "").lower()
    if node_type != "file" and not (include_folders and node_type == "folder"):
        return None, ""
    if not _is_normal_active_node(node):
        return None, ""

    file_id = str(node.get("id") or "").strip()
    parent_id = str(node.get("parentId") if node.get("parentId") is not None else DRIVE_ROOT_FOLDER_ID).strip() or DRIVE_ROOT_FOLDER_ID
    if not file_id:
        return None, ""

    if segment_map is None:
        segment_map, _ = allocate_drive_path_segments([*folder_map.values(), node])

    if parent_id == DRIVE_ROOT_FOLDER_ID:
        fname = segment_map.get(file_id, _drive_base_segment(node))
        return (fname,), file_id if node_type == "folder" else ""

    ancestors: list[dict[str, Any]] = []
    visited: set[str] = {file_id}
    cur_pid = parent_id
    for _ in range(MAX_DRIVE_TREE_DEPTH):
        if cur_pid == DRIVE_ROOT_FOLDER_ID:
            break
        if cur_pid in visited:
            return None, ""
        visited.add(cur_pid)
        folder = folder_map.get(cur_pid)
        if folder is None or str(folder.get("type") or "").lower() != "folder":
            return None, ""
        if not _is_normal_active_node(folder):
            return None, ""
        ancestors.append(folder)
        cur_pid = str(folder.get("parentId") if folder.get("parentId") is not None else DRIVE_ROOT_FOLDER_ID).strip() or DRIVE_ROOT_FOLDER_ID
    else:
        return None, ""

    ancestors.reverse()
    top_folder_id = str(ancestors[0]["id"])
    segs: list[str] = []
    for folder in ancestors:
        segs.append(segment_map.get(str(folder["id"]), _drive_base_segment(folder)))
    segs.append(segment_map.get(file_id, _drive_base_segment(node)))
    return tuple(segs), top_folder_id


def fetch_drive_download_meta(client: MiCloudClient, file_id: str) -> dict[str, Any]:
    """Fetch KSS blocks and optional E2EE encryptInfo for a single Drive file."""
    clean_id = str(file_id or "").strip()
    if not clean_id:
        raise ItemDeletedOnCloudError("云盘文件 ID 为空")
    qs = urllib.parse.urlencode({"ids": json.dumps([clean_id])})
    st, payload = client.get_json(f"/drive/v2/user/files/download?{qs}")
    code, data = _unwrap_drive_payload(payload)
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if code == DRIVE_PRIVACY_WITHDRAWN_CODE:
        raise MiCloudError(
            "DRIVE_PRIVACY_WITHDRAWN",
            "当前账号已撤回小米云盘隐私授权，无法访问云盘数据",
            403,
        )
    if code in DRIVE_CLOUD_DELETED_CODES:
        raise ItemDeletedOnCloudError(f"云端文件已删除或不可用（code={code}）")
    if st != 200 or code not in (0, None):
        raise MiCloudError("DRIVE_DOWNLOAD_META_FAILED", f"获取云盘文件下载信息失败（HTTP {st}, code={code}）", 502)
    downloads = data.get("downLoads")
    if not isinstance(downloads, list) or not downloads:
        raise ItemDeletedOnCloudError("云端未返回该文件的下载信息（可能已删除）")
    dl0 = downloads[0] if isinstance(downloads[0], dict) else {}
    kss = dl0.get("kss")
    if not isinstance(kss, dict):
        raise MiCloudError("DRIVE_STORAGE_INVALID", "云盘下载信息缺少 kss 数据", 502)
    return {
        "kss": kss,
        "encryptInfo": dl0.get("encryptInfo") if isinstance(dl0.get("encryptInfo"), dict) else None,
    }


def check_drive_item_exists_on_cloud(client: MiCloudClient, file_id: str) -> bool:
    """Return False only on explicit cloud-deleted signals; fail-open on transient errors."""
    try:
        fetch_drive_download_meta(client, file_id)
        return True
    except ItemDeletedOnCloudError:
        return False
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
        return True
    except Exception:
        return True


def _assert_regular_file_if_exists(path: Path) -> bool:
    """Return True if path exists and is a regular non-symlink file; raise if symlink/dir."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
        raise MiCloudError("DRIVE_TARGET_UNSAFE", "目标路径不是普通文件，已拒绝操作", 400)
    return True


def _ensure_staging_dir(dest_dir: Path, owner_ids: tuple[int, int] | None) -> Path:
    staging_dir = dest_dir / TEMP_STAGING_DIR_NAME
    if staging_dir.is_symlink() or (staging_dir.exists() and not staging_dir.is_dir()):
        raise MiCloudError("STAGING_DIR_UNSAFE", "暂存目录为符号链接或非目录，已拒绝写入", 400)
    staging_dir.mkdir(parents=True, exist_ok=True)
    if staging_dir.is_symlink() or not staging_dir.is_dir():
        raise MiCloudError("STAGING_DIR_UNSAFE", "暂存目录为符号链接或非目录，已拒绝写入", 400)
    _apply_owner_mode(staging_dir, owner_ids, is_dir=True)
    return staging_dir


def _apply_mtime(path: Path, ts_ms: int) -> None:
    if ts_ms > 0:
        try:
            sec = float(ts_ms) / 1000.0
            os.utime(path, (sec, sec))
        except (OSError, OverflowError, ValueError):
            pass


def _commit_zero_byte_drive_file(
    *,
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    final_filename: str,
    file_id: str,
    expected_sha1: str,
    modify_time_ms: int,
    ensure_dest_dir: Callable[[], Path] | None = None,
    cancel_event: threading.Event | None = None,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
    before_replace_hook: Callable[[Path], None] | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")
    if repair_mode in ("overwrite", "redownload") and force_target_path is not None and path_allowed is not None:
        if not path_allowed(force_target_path):
            raise MiCloudError("TARGET_NAME_CONFLICT", "目标文件名已被其他云盘节点占用，已保留原文件", 409)
    owner_ids = sandbox.data_owner_ids()
    eff_sha1 = expected_sha1.lower() if expected_sha1 else EMPTY_SHA1

    if repair_mode == "redownload" and force_target_path is not None:
        if _assert_regular_file_if_exists(force_target_path):
            if _file_sha1(force_target_path) == EMPTY_SHA1:
                return {
                    "status": "skipped_duplicate",
                    "path": force_target_path,
                    "bytes": 0,
                    "networkBytes": 0,
                    "reusedBlocks": 0,
                    "fileSize": 0,
                    "sha1": eff_sha1,
                    "diskSha1": EMPTY_SHA1,
                    "fileName": force_target_path.name,
                }
            if before_commit_hook is None:
                raise MiCloudError(
                    "REPAIR_TARGET_EXISTS",
                    "目标文件已存在且内容不一致，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                    409,
                )
    elif repair_mode not in ("overwrite", "copy") and not dest_dir.is_symlink() and dest_dir.is_dir():
        matched_path, already_exists, matched_sha1, matched_size = _choose_final_path(
            dest_dir,
            final_filename,
            file_id,
            EMPTY_SHA1,
            path_allowed=path_allowed,
        )
        if already_exists and matched_size == 0:
            return {
                "status": "skipped_duplicate",
                "path": matched_path,
                "bytes": 0,
                "networkBytes": 0,
                "reusedBlocks": 0,
                "fileSize": 0,
                "sha1": eff_sha1,
                "diskSha1": matched_sha1 or EMPTY_SHA1,
                "fileName": matched_path.name,
            }

    if ensure_dest_dir is not None:
        dest_dir = ensure_dest_dir()
    else:
        dest_dir.mkdir(parents=True, exist_ok=True)
        _apply_owner_mode(dest_dir, owner_ids, is_dir=True)

    if repair_mode == "overwrite" and force_target_path is not None:
        _assert_regular_file_if_exists(force_target_path)
        final_path = force_target_path
    elif repair_mode == "redownload" and force_target_path is not None:
        if _assert_regular_file_if_exists(force_target_path) and before_commit_hook is None:
            raise MiCloudError(
                "REPAIR_TARGET_EXISTS",
                "目标文件已存在且内容不一致，已拒绝静默覆盖，请重新校验后选择覆盖或另存副本",
                409,
            )
        final_path = force_target_path
    elif repair_mode == "copy" and force_target_path is not None:
        final_path, _, _, _ = _choose_final_path(dest_dir, force_target_path.name, file_id, "", path_allowed=path_allowed)
    else:
        final_path, _, _, _ = _choose_final_path(dest_dir, final_filename, file_id, EMPTY_SHA1, path_allowed=path_allowed)

    staging_dir = _ensure_staging_dir(dest_dir, owner_ids)
    fd, tmp_name = tempfile.mkstemp(prefix=".xmhub-drive-empty-", suffix=".drive.tmp", dir=staging_dir)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        _apply_mtime(tmp_path, modify_time_ms)
        _apply_owner_mode(tmp_path, owner_ids, is_dir=False)
        if before_commit_hook is not None:
            before_commit_hook(final_path)
        _publish_verified_file(
            tmp_path,
            final_path,
            owner_ids,
            cancel_event,
            overwrite=(repair_mode == "overwrite"),
            before_replace_hook=before_replace_hook if repair_mode == "overwrite" else None,
        )
    finally:
        tmp_path.unlink(missing_ok=True)
        try:
            if staging_dir.is_dir() and not any(staging_dir.iterdir()):
                staging_dir.rmdir()
        except OSError:
            pass

    return {
        "status": "downloaded",
        "path": final_path,
        "bytes": 0,
        "networkBytes": 0,
        "reusedBlocks": 0,
        "fileSize": 0,
        "sha1": eff_sha1,
        "diskSha1": EMPTY_SHA1,
        "fileName": final_path.name,
    }


def download_drive_file(
    client: MiCloudClient,
    *,
    file_id: str,
    expected_sha1: str,
    expected_size: int,
    modify_time_ms: int,
    micloud_keys: dict[int, str],
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    final_filename: str,
    ensure_dest_dir: Callable[[], Path] | None = None,
    speed_limit_kbps: int = 0,
    cancel_event: threading.Event | None = None,
    on_bytes: Callable[[int], None] | None = None,
    resume_enabled: bool = True,
    known_disk_sha1s: set[str] | None = None,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
    before_replace_hook: Callable[[Path], None] | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Download, decrypt (E2EE/RC4), SHA-1 verify, and atomically publish a Drive file."""
    clean_size = max(0, int(expected_size or 0))
    clean_sha1 = str(expected_sha1 or "").strip().lower()
    if clean_size == 0 and clean_sha1 in ("", EMPTY_SHA1):
        return _commit_zero_byte_drive_file(
            sandbox=sandbox,
            dest_dir=dest_dir,
            final_filename=final_filename,
            file_id=file_id,
            expected_sha1=clean_sha1,
            modify_time_ms=modify_time_ms,
            ensure_dest_dir=ensure_dest_dir,
            cancel_event=cancel_event,
            force_target_path=force_target_path,
            repair_mode=repair_mode,
            before_commit_hook=before_commit_hook,
            before_replace_hook=before_replace_hook,
            path_allowed=path_allowed,
        )
    return download_and_decrypt_kss_file(
        client,
        item_id=file_id,
        expected_sha1=clean_sha1,
        expected_size=clean_size,
        date_taken_ms=int(modify_time_ms or 0),
        app_keys=micloud_keys,
        fetch_meta_fn=lambda: fetch_drive_download_meta(client, file_id),
        sandbox=sandbox,
        dest_dir=dest_dir,
        final_filename=final_filename,
        ensure_dest_dir=ensure_dest_dir,
        speed_limit_kbps=speed_limit_kbps,
        cancel_event=cancel_event,
        on_bytes=on_bytes,
        known_disk_sha1s=known_disk_sha1s,
        resume_enabled=resume_enabled,
        force_target_path=force_target_path,
        repair_mode=repair_mode,
        before_commit_hook=before_commit_hook,
        before_replace_hook=before_replace_hook,
        path_allowed=path_allowed,
    )


def archive_drive_file_to_history(
    sandbox: DataPoolSandbox,
    task_target_dir: str,
    src_host_path: Path,
    orig_rel_path: str,
    cancel_event: threading.Event | None = None,
    *,
    ts_sec: int | None = None,
    keep_source: bool = False,
) -> Path:
    """Safely archive an older local file into `<targetDir>/_history/...` without overwriting.

    When `keep_source=True`, copies `src_host_path` into a staging temp file inside the
    history directory and publishes it non-destructively so the original file remains
    intact until the caller atomically replaces it.
    """
    if not _assert_regular_file_if_exists(src_host_path):
        raise FileNotFoundError(str(src_host_path))
    base_segs = build_drive_history_rel_path(orig_rel_path, ts_sec=ts_sec)
    parent_logical = f"{task_target_dir.rstrip('/')}/{'/'.join(base_segs[:-1])}"
    parent_norm_logical, parent_host = sandbox.normalize_logical_and_host_path(parent_logical)
    sandbox.ensure_host_dir(parent_norm_logical, validate_new_segments=False)
    fname = base_segs[-1]
    dot = fname.rfind(".")
    stem, ext = (fname[:dot], fname[dot:]) if dot > 0 else (fname, "")

    chosen_logical = f"{parent_norm_logical.rstrip('/')}/{fname}"
    _, dst_host = sandbox.normalize_logical_and_host_path(chosen_logical)
    counter = 1
    while dst_host.exists() or dst_host.is_symlink():
        cand_name = f"{stem}_{counter}{ext}"
        chosen_logical = f"{parent_norm_logical.rstrip('/')}/{cand_name}"
        _, dst_host = sandbox.normalize_logical_and_host_path(chosen_logical)
        counter += 1
        if counter > 1000:
            raise MiCloudError("DRIVE_HISTORY_COLLISION", "历史归档目录同名文件过多", 500)

    owner_ids = sandbox.data_owner_ids()
    if keep_source:
        fd, tmp_name = tempfile.mkstemp(prefix=".xmhub-hist-", suffix=".drive.tmp", dir=parent_host)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            _copy_file_cancellable(src_host_path, tmp_path, cancel_event)
            try:
                st = src_host_path.stat()
                os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
            except (OSError, OverflowError, ValueError):
                pass
            _apply_owner_mode(tmp_path, owner_ids, is_dir=False)
            _publish_verified_file(tmp_path, dst_host, owner_ids, cancel_event, overwrite=False)
        finally:
            tmp_path.unlink(missing_ok=True)
        return dst_host

    _publish_verified_file(src_host_path, dst_host, owner_ids, cancel_event, overwrite=False)
    if src_host_path.exists() and not src_host_path.is_symlink() and dst_host.is_file():
        src_host_path.unlink(missing_ok=True)
    return dst_host


def relocate_or_copy_drive_file(
    sandbox: DataPoolSandbox,
    src_host_path: Path,
    dst_logical_path: str,
    *,
    keep_source: bool,
    overwrite_dst: bool = False,
    cancel_event: threading.Event | None = None,
) -> Path:
    """Move or copy an unchanged local Drive file safely within the DataPoolSandbox."""
    if not _assert_regular_file_if_exists(src_host_path):
        raise FileNotFoundError(str(src_host_path))
    norm_logical, dst_host = sandbox.normalize_logical_and_host_path(dst_logical_path)
    if src_host_path == dst_host:
        return dst_host
    parent_logical = norm_logical.rsplit("/", 1)[0]
    sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
    owner_ids = sandbox.data_owner_ids()

    if keep_source:
        staging_dir = _ensure_staging_dir(dst_host.parent, owner_ids)
        fd, tmp_name = tempfile.mkstemp(prefix=".xmhub-drive-copy-", suffix=".drive.tmp", dir=staging_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            _copy_file_cancellable(src_host_path, tmp_path, cancel_event)
            try:
                st = src_host_path.stat()
                os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
            except (OSError, OverflowError, ValueError):
                pass
            _apply_owner_mode(tmp_path, owner_ids, is_dir=False)
            _publish_verified_file(tmp_path, dst_host, owner_ids, cancel_event, overwrite=overwrite_dst)
        finally:
            tmp_path.unlink(missing_ok=True)
            try:
                if staging_dir.is_dir() and not any(staging_dir.iterdir()):
                    staging_dir.rmdir()
            except OSError:
                pass
    else:
        _publish_verified_file(src_host_path, dst_host, owner_ids, cancel_event, overwrite=overwrite_dst)
        if src_host_path.exists() and not src_host_path.is_symlink() and dst_host.is_file():
            src_host_path.unlink(missing_ok=True)
    return dst_host
