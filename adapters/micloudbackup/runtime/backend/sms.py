"""Xiaomi Cloud SMS (`i.mi.com/sms/h5`) read-only API client and dual-track exporter.

Supports:
  - Conversation threads via `GET /sms/full/thread` (unwrapping `entry` objects)
  - Thread message pagination via `GET /sms/full/thread/{threadId}/pagination`
  - Favorites / locked SMS via `GET /sms/locked`
  - E2EE text decryption using `micloud` namespace appKeys
  - Append-only merge into lossless JSON + optional UTF-8 BOM CSV & per-contact Markdown
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.parse
from typing import Any

from auth import MiCloudClient, MiCloudError
from e2ee import decrypt_e2ee_text
from gallery import TaskCancelledError
from structured_io import (
    build_utf8_bom_csv,
    format_contact_display,
    format_local_ts,
    lookup_contact_name,
    safe_bool,
    safe_int,
    sanitize_structured_name,
    strip_encrypt_info,
)


def _millis() -> int:
    return int(time.time() * 1000)


def _unwrap_payload(payload: dict[str, Any]) -> tuple[int | None, dict[str, Any]]:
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


def _raise_for_sms_error(st: int, code: int | None, msg: str) -> None:
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if st != 200 or code not in (0, None):
        raise MiCloudError("SMS_API_FAILED", f"{msg}（HTTP {st}, code={code}）", 502)


def list_sms_threads(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
) -> list[dict[str, Any]]:
    """Fetch all active SMS conversation threads from `/sms/full/thread`."""
    threads_by_id: dict[str, dict[str, Any]] = {}
    sync_tag = "0"
    sync_thread_tag = "0"
    seen_cursors: set[tuple[str, str]] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "syncTag": sync_tag,
                "syncThreadTag": sync_thread_tag,
                "limit": "50",
                "readMode": "older",
                "withPhoneCall": "false",
                "_dc": str(_millis()),
            }
        )
        st, payload = client.get_json(f"/sms/full/thread?{qs}")
        code, data = _unwrap_payload(payload)
        _raise_for_sms_error(st, code, "拉取短信会话列表失败")
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        if not entries:
            completed = True
            break

        for raw_item in entries:
            if not isinstance(raw_item, dict):
                continue
            unwrapped = raw_item.get("entry") if isinstance(raw_item.get("entry"), dict) else raw_item
            tid = str(unwrapped.get("threadId") or unwrapped.get("id") or "").strip()
            if not tid:
                continue
            if str(raw_item.get("operation") or "").lower() == "delete":
                continue
            if unwrapped.get("deleted"):
                continue
            threads_by_id[tid] = strip_encrypt_info(dict(unwrapped))

        if (
            (data.get("lastPage") is not None and safe_bool(data.get("lastPage"), False))
            or safe_bool(data.get("nodata"), False)
            or (data.get("hasMore") is not None and not safe_bool(data.get("hasMore"), True))
        ):
            completed = True
            break

        explicit_more = (
            (data.get("hasMore") is not None and safe_bool(data.get("hasMore"), False))
            or (data.get("lastPage") is not None and not safe_bool(data.get("lastPage"), True))
            or (data.get("nodata") is not None and not safe_bool(data.get("nodata"), True))
        )
        wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
        next_tag = str(wm.get("syncTag") or sync_tag)
        next_thread_tag = str(wm.get("syncThreadTag") or sync_thread_tag)
        cursor_pair = (next_tag, next_thread_tag)
        if cursor_pair in seen_cursors:
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表分页游标循环，未到达末页", 502)
        if cursor_pair == (sync_tag, sync_thread_tag) or not wm:
            if explicit_more or len(entries) >= 50:
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表分页游标停滞，未到达末页", 502)
            completed = True
            break
        seen_cursors.add((sync_tag, sync_thread_tag))
        sync_tag, sync_thread_tag = cursor_pair

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表超出分页上限，未完整拉取", 502)
    return list(threads_by_id.values())


def list_thread_messages(
    client: MiCloudClient,
    thread_id: str,
    micloud_keys: dict[int, str],
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 500,
) -> list[dict[str, Any]]:
    """Fetch and decrypt all messages in one thread via `/sms/full/thread/{tid}/pagination`."""
    clean_tid = str(thread_id or "").strip()
    if not clean_tid:
        return []
    safe_tid = urllib.parse.quote(clean_tid, safe="")
    msgs_by_id: dict[str, dict[str, Any]] = {}
    sync_tag = ""
    seen_tags: set[str] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "readMode": "older",
                "limit": "50",
                "cnt": "50",
                "syncTag": sync_tag,
                "_dc": str(_millis()),
            }
        )
        st, payload = client.get_json(f"/sms/full/thread/{safe_tid}/pagination?{qs}")
        code, data = _unwrap_payload(payload)
        _raise_for_sms_error(st, code, "拉取短信会话详情失败")
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        for raw_msg in entries:
            if not isinstance(raw_msg, dict):
                continue
            if raw_msg.get("deleted") or raw_msg.get("purged"):
                continue
            msg = dict(raw_msg)
            enc = msg.get("encryptInfo") if isinstance(msg.get("encryptInfo"), dict) else None
            if enc is not None and enc.get("encryptedRecordKey") and msg.get("body"):
                msg["body"] = decrypt_e2ee_text(str(msg["body"]), enc, micloud_keys)
            clean_msg = strip_encrypt_info(msg)
            clean_msg.setdefault("threadId", clean_tid)
            mid = str(clean_msg.get("id") or "").strip() or _fallback_sms_id(clean_msg)
            clean_msg["id"] = mid
            msgs_by_id[mid] = clean_msg

        has_nodata_key = "nodata" in data and data.get("nodata") is not None
        nodata = safe_bool(data.get("nodata"), False)
        if nodata or (not has_nodata_key and not entries):
            completed = True
            break
        next_tag = str(data.get("syncTag") or "").strip()
        if not next_tag or next_tag == sync_tag or next_tag in seen_tags:
            if has_nodata_key or next_tag in seen_tags or len(entries) >= 50:
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话消息分页游标停滞或循环，未到达末页", 502)
            completed = True
            break
        if sync_tag:
            seen_tags.add(sync_tag)
        sync_tag = next_tag

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话消息超出分页上限，未完整拉取", 502)
    return list(msgs_by_id.values())


def list_locked_sms(
    client: MiCloudClient,
    micloud_keys: dict[int, str],
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
) -> list[dict[str, Any]]:
    """Fetch and decrypt favorited/locked SMS from `GET /sms/locked`."""
    msgs_by_id: dict[str, dict[str, Any]] = {}
    sync_tag = ""
    sync_sms_tag = ""
    seen_cursors: set[tuple[str, str]] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "readMode": "older",
                "limit": "50",
                "syncTag": sync_tag,
                "syncSmsTag": sync_sms_tag,
                "_dc": str(_millis()),
            }
        )
        st, payload = client.get_json(f"/sms/locked?{qs}")
        code, data = _unwrap_payload(payload)
        _raise_for_sms_error(st, code, "拉取收藏短信失败")
        entries = data.get("entries") if isinstance(data.get("entries"), list) else []
        if not entries:
            completed = True
            break
        for raw_msg in entries:
            if not isinstance(raw_msg, dict):
                continue
            if raw_msg.get("deleted") or raw_msg.get("purged"):
                continue
            msg = dict(raw_msg)
            enc = msg.get("encryptInfo") if isinstance(msg.get("encryptInfo"), dict) else None
            if enc is not None and enc.get("encryptedRecordKey") and msg.get("body"):
                msg["body"] = decrypt_e2ee_text(str(msg["body"]), enc, micloud_keys)
            clean_msg = strip_encrypt_info(msg)
            mid = str(clean_msg.get("id") or "").strip() or _fallback_sms_id(clean_msg)
            clean_msg["id"] = mid
            clean_msg["locked"] = True
            msgs_by_id[mid] = clean_msg

        if (
            (data.get("lastPage") is not None and safe_bool(data.get("lastPage"), False))
            or safe_bool(data.get("nodata"), False)
            or (data.get("hasMore") is not None and not safe_bool(data.get("hasMore"), True))
        ):
            completed = True
            break

        explicit_more = (
            (data.get("hasMore") is not None and safe_bool(data.get("hasMore"), False))
            or (data.get("lastPage") is not None and not safe_bool(data.get("lastPage"), True))
            or (data.get("nodata") is not None and not safe_bool(data.get("nodata"), True))
        )
        wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
        next_tag = str(wm.get("syncTag") or "").strip()
        next_sms_tag = str(wm.get("syncSmsTag") or "").strip()
        cursor_pair = (next_tag, next_sms_tag)
        if not next_tag or cursor_pair == (sync_tag, sync_sms_tag):
            if explicit_more or len(entries) >= 50:
                raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页游标停滞，未到达末页", 502)
            completed = True
            break
        if cursor_pair in seen_cursors:
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页游标循环，未到达末页", 502)
        if sync_tag or sync_sms_tag:
            seen_cursors.add((sync_tag, sync_sms_tag))
        sync_tag, sync_sms_tag = cursor_pair

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信超出分页上限，未完整拉取", 502)
    return list(msgs_by_id.values())


def _sms_direction(msg: dict[str, Any]) -> tuple[str, str]:
    folder = msg.get("folder")
    try:
        f_int = int(folder) if folder is not None else -1
    except (TypeError, ValueError):
        f_int = -1
    if f_int == 0:
        return "received", "收件"
    if f_int in (1, 2):
        return "sent", "发件"
    return "other", "其他"


def _sms_peer_number(msg: dict[str, Any]) -> str:
    raw = msg.get("address")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raw = msg.get("recipients")
    if isinstance(raw, (list, tuple)):
        parts = [str(item).strip() for item in raw if str(item or "").strip()]
        return ", ".join(parts)
    return str(raw or "").strip()


def _fallback_sms_id(row: dict[str, Any]) -> str:
    sig_raw = json.dumps(
        [
            safe_int(row.get("localTime") or row.get("serverTime")),
            _sms_peer_number(row),
            str(row.get("body") or ""),
            safe_int(row.get("folder"), -1),
            str(row.get("threadId") or "").strip(),
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    return f"anon:{hashlib.sha256(sig_raw).hexdigest()[:16]}"


def merge_sms_records(
    existing_msgs: list[dict[str, Any]],
    incoming_msgs: list[dict[str, Any]],
    phone_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Append-only merge keyed by message ID (never drops historical local messages)."""
    merged: dict[str, dict[str, Any]] = {}
    for row in existing_msgs:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or "").strip() or _fallback_sms_id(row)
        merged[mid] = dict(row)
    for row in incoming_msgs:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("id") or "").strip() or _fallback_sms_id(row)
        prev = merged.get(mid) or {}
        combined = dict(prev)
        combined.update(strip_encrypt_info(row))
        if prev.get("locked") and not row.get("locked"):
            combined["locked"] = True
        merged[mid] = combined

    out: list[dict[str, Any]] = []
    for item in merged.values():
        peer = _sms_peer_number(item)
        dir_code, dir_label = _sms_direction(item)
        item["direction"] = dir_code
        item["directionLabel"] = dir_label
        item["contactName"] = lookup_contact_name(peer, phone_map) if (phone_map and peer) else str(item.get("contactName") or "")
        out.append(item)

    out.sort(key=lambda m: (safe_int(m.get("localTime") or m.get("serverTime")), str(m.get("id") or "")))
    return out


def render_sms_csv(messages: list[dict[str, Any]], phone_map: dict[str, str]) -> bytes:
    headers = ["时间", "方向", "号码", "联系人", "是否收藏", "会话ID", "内容"]
    rows: list[list[Any]] = []
    for msg in messages:
        peer = _sms_peer_number(msg)
        _, dir_label = _sms_direction(msg)
        cname = lookup_contact_name(peer, phone_map) if phone_map else str(msg.get("contactName") or "")
        ts_str = format_local_ts(msg.get("localTime") or msg.get("serverTime"))
        rows.append(
            [
                ts_str,
                dir_label,
                peer,
                cname,
                "是" if msg.get("locked") else "否",
                str(msg.get("threadId") or ""),
                str(msg.get("body") or ""),
            ]
        )
    return build_utf8_bom_csv(headers, rows)


def build_sms_conversation_markdowns(
    messages: list[dict[str, Any]],
    phone_map: dict[str, str],
) -> list[tuple[str, str, str]]:
    """Return list of `(conversation_key, filename, markdown_text)` grouped by peer/thread."""
    grouped: dict[str, tuple[bool, list[dict[str, Any]]]] = {}
    for msg in messages:
        peer = _sms_peer_number(msg)
        tid = str(msg.get("threadId") or "").strip()
        if peer:
            key = peer
            is_fallback = False
        else:
            key = f"thread_{tid}" if tid else "unknown"
            is_fallback = True
        if key not in grouped:
            grouped[key] = (is_fallback, [])
        grouped[key][1].append(msg)

    out: list[tuple[str, str, str]] = []
    used_fnames: set[str] = set()
    for key in sorted(grouped.keys()):
        is_fallback, raw_items = grouped[key]
        items = sorted(
            raw_items,
            key=lambda m: (safe_int(m.get("localTime") or m.get("serverTime")), str(m.get("id") or "")),
        )
        display = (format_contact_display(key, phone_map) if phone_map else key) if not is_fallback else key
        cname = (lookup_contact_name(key, phone_map) if phone_map else "") if not is_fallback else ""
        base_label = f"{cname}_{key}" if cname else key
        stem = sanitize_structured_name(base_label, key, default_prefix="sms", max_chars=70)
        fname = f"{stem}.md"
        counter = 2
        while fname.lower() in used_fnames:
            fname = f"{stem}_{counter}.md"
            counter += 1
        used_fnames.add(fname.lower())
        lines = [f"# {display}", ""]
        for m in items:
            ts_str = format_local_ts(m.get("localTime") or m.get("serverTime"))
            _, dir_label = _sms_direction(m)
            star = " ★" if m.get("locked") else ""
            raw_body = str(m.get("body") or "").strip()
            body = raw_body.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\n  ")
            lines.append(f"- **[{ts_str}] {dir_label}{star}**：{body}")
        lines.append("")
        out.append((key, fname, "\n".join(lines)))
    return out
