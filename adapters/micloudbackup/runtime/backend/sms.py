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
from paths import drive_smb_name_key
from structured_io import (
    build_utf8_bom_csv,
    format_contact_display,
    format_local_ts,
    lookup_contact_name,
    parse_optional_strict_bool,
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


def _require_sms_data(st: int, payload: Any, msg: str) -> dict[str, Any]:
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if not isinstance(payload, dict) or not payload:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{msg}（响应为空或非有效 JSON 对象）", 502)
    code, data = _unwrap_payload(payload)
    if st != 200 or ("code" in payload and code != 0) or not isinstance(data, dict):
        raise MiCloudError("SMS_API_FAILED", f"{msg}（HTTP {st}, code={code}）", 502)
    if "code" in payload and not isinstance(payload.get("data"), dict):
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{msg}（缺少 data 对象）", 502)
    return data


def _sms_pagination_signals(data: dict[str, Any], label: str) -> tuple[bool, bool]:
    """Return `(explicit_end, explicit_more)` from optional pagination flags."""
    lp = parse_optional_strict_bool(data.get("lastPage"), field_name=f"{label} lastPage")
    nd = parse_optional_strict_bool(data.get("nodata"), field_name=f"{label} nodata")
    hm = parse_optional_strict_bool(data.get("hasMore"), field_name=f"{label} hasMore")
    explicit_end = (lp is True) or (nd is True) or (hm is False)
    explicit_more = (lp is False) or (nd is False) or (hm is True)
    if explicit_end and explicit_more:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}分页结束标志相互矛盾，已中止覆盖", 502)
    return explicit_end, explicit_more


def _list_id(value: Any) -> str:
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ""


def _message_id(value: Any) -> str:
    # Missing or blank IDs are legitimate inputs to the anonymous fallback;
    # an object, array or other malformed explicit identifier is not.
    if value is not None and not (isinstance(value, (str, int)) and not isinstance(value, bool)):
        raise MiCloudError("PAGINATION_INCOMPLETE", "短信消息包含无效 ID，已中止覆盖", 502)
    return _list_id(value)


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
        data = _require_sms_data(st, payload, "拉取短信会话列表失败")
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表缺少有效 entries 数组，已中止覆盖", 502)
        explicit_end, explicit_more = _sms_pagination_signals(data, "短信会话列表")

        for raw_item in entries:
            if not isinstance(raw_item, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表包含无效条目，已中止覆盖", 502)
            unwrapped = raw_item.get("entry") if isinstance(raw_item.get("entry"), dict) else raw_item
            tid = _list_id(unwrapped.get("threadId")) or _list_id(unwrapped.get("id"))
            if str(raw_item.get("operation") or "").lower() == "delete" or unwrapped.get("deleted"):
                if tid:
                    threads_by_id.pop(tid, None)
                continue
            if not tid:
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话缺少有效 ID，已中止覆盖", 502)
            # Keep the normalized ID usable by the service even when the API
            # supplies a numeric ID or only the alternate `id` field.
            clean_thread = strip_encrypt_info(dict(unwrapped))
            clean_thread["threadId"] = tid
            threads_by_id[tid] = clean_thread

        if explicit_end:
            completed = True
            break

        wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
        next_tag = str(wm.get("syncTag") or sync_tag)
        next_thread_tag = str(wm.get("syncThreadTag") or sync_thread_tag)
        cursor_pair = (next_tag, next_thread_tag)
        advanced = bool(wm) and cursor_pair != (sync_tag, sync_thread_tag)
        # A progressing watermark itself is a continuation signal, even when
        # the server has returned no entries and omitted the explicit flags.
        if not entries and not explicit_more and not advanced:
            completed = True
            break
        if cursor_pair in seen_cursors:
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表分页游标循环，未到达末页", 502)
        if not advanced:
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话列表分页游标停滞，未到达末页", 502)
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
        data = _require_sms_data(st, payload, "拉取短信会话详情失败")
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话消息缺少有效 entries 数组，已中止覆盖", 502)
        explicit_end, explicit_more = _sms_pagination_signals(data, "短信会话消息")
        for raw_msg in entries:
            if not isinstance(raw_msg, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信消息列表包含无效条目，已中止覆盖", 502)
            if raw_msg.get("deleted") or raw_msg.get("purged"):
                mid = _list_id(raw_msg.get("id"))
                if mid:
                    msgs_by_id.pop(mid, None)
                continue
            mid = _message_id(raw_msg.get("id"))
            msg = dict(raw_msg)
            enc = msg.get("encryptInfo") if isinstance(msg.get("encryptInfo"), dict) else None
            if enc is not None and enc.get("encryptedRecordKey") and msg.get("body"):
                msg["body"] = decrypt_e2ee_text(str(msg["body"]), enc, micloud_keys)
            clean_msg = strip_encrypt_info(msg)
            if not str(clean_msg.get("threadId") or "").strip():
                clean_msg["threadId"] = clean_tid
            mid = mid or _fallback_sms_id(clean_msg)
            clean_msg["id"] = mid
            msgs_by_id[mid] = clean_msg

        if explicit_end:
            completed = True
            break
        next_tag = str(data.get("syncTag") or "").strip()
        advanced = bool(next_tag) and next_tag != sync_tag
        if not entries and not explicit_more and not advanced:
            completed = True
            break
        if not advanced or next_tag in seen_tags:
            raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话消息分页游标停滞或循环，未到达末页", 502)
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
        data = _require_sms_data(st, payload, "拉取收藏短信失败")
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信缺少有效 entries 数组，已中止覆盖", 502)
        explicit_end, explicit_more = _sms_pagination_signals(data, "收藏短信")
        for raw_msg in entries:
            if not isinstance(raw_msg, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信消息列表包含无效条目，已中止覆盖", 502)
            if raw_msg.get("deleted") or raw_msg.get("purged"):
                mid = _list_id(raw_msg.get("id"))
                if mid:
                    msgs_by_id.pop(mid, None)
                continue
            mid = _message_id(raw_msg.get("id"))
            msg = dict(raw_msg)
            enc = msg.get("encryptInfo") if isinstance(msg.get("encryptInfo"), dict) else None
            if enc is not None and enc.get("encryptedRecordKey") and msg.get("body"):
                msg["body"] = decrypt_e2ee_text(str(msg["body"]), enc, micloud_keys)
            clean_msg = strip_encrypt_info(msg)
            mid = mid or _fallback_sms_id(clean_msg)
            clean_msg["id"] = mid
            clean_msg["locked"] = True
            msgs_by_id[mid] = clean_msg

        if explicit_end:
            completed = True
            break

        wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
        next_tag = str(wm.get("syncTag") or "").strip()
        raw_sms_tag = wm.get("syncSmsTag")
        # A missing/null secondary component is not a new cursor value. Keep
        # the last observed value instead of sending a truncated cursor.
        next_sms_tag = sync_sms_tag if raw_sms_tag is None else str(raw_sms_tag).strip()
        if sync_sms_tag and raw_sms_tag is not None and not next_sms_tag:
            # A nonterminal response must not clear a component we already
            # hold. Reject it before considering the empty-page sentinel.
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页次游标被清空，未到达末页", 502)
        cursor_pair = (next_tag, next_sms_tag)
        advanced = bool(next_tag) and cursor_pair != (sync_tag, sync_sms_tag)
        # Keep the existing requirement for an explicit, nonempty primary
        # syncTag. A changed secondary tag alone cannot establish a valid
        # next cursor; fail rather than claim completeness.
        partial_advance = not next_tag and next_sms_tag != sync_sms_tag
        if not entries and not explicit_more and not advanced and not partial_advance:
            completed = True
            break
        if not advanced:
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页游标停滞或无效，未到达末页", 502)
        if cursor_pair in seen_cursors:
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页游标循环，未到达末页", 502)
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


def _sms_thread_id(row: dict[str, Any]) -> str:
    return str(row.get("threadId") or "").strip()


def _sms_anon_signature(row: dict[str, Any], thread_id: str | None) -> str:
    fields = [
        safe_int(row.get("localTime") or row.get("serverTime")),
        _sms_peer_number(row),
        str(row.get("body") or ""),
        safe_int(row.get("folder"), -1),
    ]
    if thread_id is not None:
        fields.append(thread_id)
    sig_raw = json.dumps(fields, ensure_ascii=False).encode("utf-8")
    return f"anon:{hashlib.sha256(sig_raw).hexdigest()[:16]}"


def _fallback_sms_id(row: dict[str, Any]) -> str:
    # A known thread is part of a message's identity, not an optional display field.
    return _sms_anon_signature(row, _sms_thread_id(row))


def _is_anonymous_sms(row: dict[str, Any]) -> bool:
    mid = str(row.get("id") or "").strip()
    # Earlier archives may have stored an anonymous fingerprint without a thread
    # (both the former four-field format and an explicitly empty thread ID).
    return not mid or (mid.startswith("anon:") and mid in (
        _fallback_sms_id(row),
        _sms_anon_signature(row, None),
        _sms_anon_signature(row, ""),
    ))


def merge_sms_records(
    existing_msgs: list[dict[str, Any]],
    incoming_msgs: list[dict[str, Any]],
    phone_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Append-only merge keyed by message ID (never drops distinct historical local messages)."""
    # The locked endpoint may omit threadId. Only associate such an anonymous
    # record with another thread when the base fingerprint identifies exactly one
    # known thread across the complete local + incoming archive. An ambiguous
    # threadless record stays independent rather than overwriting/locking one of
    # several distinct messages. Re-key old anonymous formats consistently so
    # reading historical rows and fetching the new format does not duplicate them.
    known_threads: dict[str, set[str]] = {}
    for rows in (existing_msgs, incoming_msgs):
        for row in rows:
            if isinstance(row, dict) and _is_anonymous_sms(row):
                tid = _sms_thread_id(row)
                if tid:
                    known_threads.setdefault(_sms_anon_signature(row, None), set()).add(tid)

    merged: dict[str, dict[str, Any]] = {}
    for is_incoming, rows in ((False, existing_msgs), (True, incoming_msgs)):
        for row in rows:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("id") or "").strip()
            tid = _sms_thread_id(row)
            anonymous = _is_anonymous_sms(row)
            if anonymous:
                if not tid:
                    candidates = known_threads.get(_sms_anon_signature(row, None), set())
                    if len(candidates) == 1:
                        tid = next(iter(candidates))
                mid = _sms_anon_signature(row, tid)
            prev = merged.get(mid) or {}
            combined = dict(prev)
            combined.update(strip_encrypt_info(row) if is_incoming else row)
            if anonymous:
                combined["id"] = mid
                if tid:
                    combined["threadId"] = tid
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
    *,
    existing_filenames: dict[str, str] | None = None,
    reserved_smb_keys: set[str] | None = None,
) -> list[tuple[str, str, str]]:
    """Return list of `(conversation_key, filename, markdown_text)` grouped by peer/thread.

    Preserves existing exclusive ledger filenames and never allows a newly sorted
    conversation to preempt any previously claimed SMB-equivalent filename.
    """
    by_identity: dict[tuple[bool, str], list[dict[str, Any]]] = {}
    for msg in messages:
        peer = _sms_peer_number(msg)
        tid = _sms_thread_id(msg)
        label = peer if peer else (f"thread_{tid}" if tid else "unknown")
        by_identity.setdefault((not bool(peer), label), []).append(msg)

    grouped: dict[str, tuple[bool, str, list[dict[str, Any]]]] = {}
    for (is_fallback, label), items in by_identity.items():
        if (not is_fallback, label) in by_identity:
            # A legacy collision key does not establish ownership of an old
            # Markdown file. Keep that old name reserved and give both distinct
            # identities independent keys. The leading space is internal: real
            # peers are stripped and fallback labels have fixed prefixes, so
            # neither a later literal peer nor another fallback can take it.
            kind = "fallback" if is_fallback else "peer"
            key = f" {kind}:{label}"
        else:
            key = label
        grouped[key] = (is_fallback, label, items)

    # Phase 1: reserve all historical SMB-equivalent filenames (including shared legacy paths)
    # and pin every exclusive existing conversation key to its prior filename.
    existing_map = dict(existing_filenames or {})
    used_smb_keys: set[str] = {drive_smb_name_key(k) for k in (reserved_smb_keys or set()) if k}
    assigned: dict[str, str] = {}
    for key in sorted(grouped.keys()):
        prev_fname = str(existing_map.get(key) or "").strip()
        if prev_fname:
            assigned[key] = prev_fname
            used_smb_keys.add(drive_smb_name_key(prev_fname))
    for prev_fname in existing_map.values():
        clean_prev = str(prev_fname or "").strip()
        if clean_prev:
            used_smb_keys.add(drive_smb_name_key(clean_prev))

    # Phase 2: deterministically allocate filenames for new conversations without preempting
    # any reserved/existing SMB key.
    for key in sorted(grouped.keys()):
        if key in assigned:
            continue
        is_fallback, label, _ = grouped[key]
        cname = (lookup_contact_name(label, phone_map) if phone_map else "") if not is_fallback else ""
        base_label = f"{cname}_{label}" if cname else label
        stem = sanitize_structured_name(base_label, key, default_prefix="sms", max_chars=70)
        cand = f"{stem}.md"
        if drive_smb_name_key(cand) not in used_smb_keys:
            assigned[key] = cand
            used_smb_keys.add(drive_smb_name_key(cand))
            continue
        token = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
        counter = 0
        while True:
            suffix = f"_{token}" if counter == 0 else f"_{token}_{counter}"
            cand = f"{stem}{suffix}.md"
            if drive_smb_name_key(cand) not in used_smb_keys:
                assigned[key] = cand
                used_smb_keys.add(drive_smb_name_key(cand))
                break
            counter += 1

    out: list[tuple[str, str, str]] = []
    for key in sorted(grouped.keys()):
        is_fallback, label, raw_items = grouped[key]
        items = sorted(
            raw_items,
            key=lambda m: (safe_int(m.get("localTime") or m.get("serverTime")), str(m.get("id") or "")),
        )
        display = (format_contact_display(label, phone_map) if phone_map else label) if not is_fallback else label
        fname = assigned[key]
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
