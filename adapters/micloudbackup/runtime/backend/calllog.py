"""Xiaomi Cloud Call Logs (`GET /phonecall/full`) read-only API client and exporter.

Completely decoupled from SMS REST APIs. Decrypts phone numbers via `micloud`
namespace appKeys and performs append-only merges into lossless JSON + optional CSV.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.parse
from typing import Any

from auth import MiCloudClient, MiCloudError
from hub.services.xiaomi_e2ee import decrypt_e2ee_text
from gallery import TaskCancelledError
from structured_io import (
    build_utf8_bom_csv,
    format_duration_hms,
    format_local_ts,
    lookup_contact_name,
    parse_optional_strict_bool,
    safe_int,
    strip_encrypt_info,
)

CALL_TYPE_LABELS: dict[str, str] = {
    "incoming": "来电",
    "outgoing": "去电",
    "missed": "未接",
    "rejected": "拒接",
    "blocked": "拦截",
    "voicemail": "语音信箱",
}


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


def list_calllogs(
    client: MiCloudClient,
    micloud_keys: dict[int, str],
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 500,
) -> list[dict[str, Any]]:
    """Fetch and decrypt all active call log entries from `/phonecall/full`."""
    entries_by_id: dict[str, dict[str, Any]] = {}
    sync_tag = ""
    seen_tags: set[str] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "_dc": str(_millis()),
                "isDeletedView": "false",
                "readMode": "older",
                "limit": "0",
                "syncTag": sync_tag,
            }
        )
        st, payload = client.get_json(f"/phonecall/full?{qs}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if not isinstance(payload, dict) or not payload:
            raise MiCloudError("PAGINATION_INCOMPLETE", "拉取通话记录响应为空或非有效 JSON 对象", 502)
        code, data = _unwrap_payload(payload)
        if st != 200 or ("code" in payload and code != 0) or not isinstance(data, dict):
            raise MiCloudError("CALLLOG_API_FAILED", f"拉取通话记录失败（HTTP {st}, code={code}）", 502)
        if "code" in payload and not isinstance(payload.get("data"), dict):
            raise MiCloudError("PAGINATION_INCOMPLETE", "拉取通话记录缺少 data 对象", 502)

        entries = data.get("entries")
        if not isinstance(entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录缺少有效 entries 数组，已中止覆盖", 502)
        for raw_entry in entries:
            if not isinstance(raw_entry, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录包含无效条目，已中止覆盖", 502)
            raw_id = raw_entry.get("id")
            valid_id = isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
            eid = str(raw_id).strip() if valid_id else ""
            if str(raw_entry.get("status") or "normal").lower() == "deleted":
                if eid:
                    entries_by_id.pop(eid, None)
                continue
            if raw_id is not None and not valid_id:
                raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录包含无效 ID，已中止覆盖", 502)
            item = dict(raw_entry)
            enc = item.get("encryptInfo") if isinstance(item.get("encryptInfo"), dict) else None
            if enc is not None and enc.get("encryptedRecordKey") and item.get("number"):
                item["number"] = decrypt_e2ee_text(str(item["number"]), enc, micloud_keys)
            clean_item = strip_encrypt_info(item)
            eid = eid or _fallback_calllog_id(clean_item)
            clean_item["id"] = eid
            entries_by_id[eid] = clean_item

        lp = parse_optional_strict_bool(data.get("lastPage"), field_name="通话记录 lastPage")
        hm = parse_optional_strict_bool(data.get("hasMore"), field_name="通话记录 hasMore")
        if lp is None and hm is None:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录缺少明确分页结束标志，已中止覆盖", 502)
        if lp is not None and hm is not None and lp == hm:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录分页结束标志相互矛盾，已中止覆盖", 502)
        last_page = lp if lp is not None else (not hm)
        if last_page:
            completed = True
            break
        next_tag = str(data.get("syncTag") or "").strip()
        if not next_tag or next_tag == sync_tag or next_tag in seen_tags:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录分页游标停滞或循环，未到达末页", 502)
        if sync_tag:
            seen_tags.add(sync_tag)
        sync_tag = next_tag

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "通话记录超出分页上限，未完整拉取", 502)
    return list(entries_by_id.values())


def _fallback_calllog_id(row: dict[str, Any]) -> str:
    sig_raw = json.dumps(
        [
            safe_int(row.get("date")),
            str(row.get("number") or "").strip(),
            str(row.get("type") or "").strip().lower(),
            safe_int(row.get("duration")),
        ],
        ensure_ascii=False,
    ).encode("utf-8")
    return f"anon:{hashlib.sha256(sig_raw).hexdigest()[:16]}"


def merge_calllog_records(
    existing_rows: list[dict[str, Any]],
    incoming_rows: list[dict[str, Any]],
    phone_map: dict[str, str],
) -> list[dict[str, Any]]:
    """Append-only merge keyed by calllog entry ID, sorted newest first."""
    merged: dict[str, dict[str, Any]] = {}
    for row in existing_rows:
        if not isinstance(row, dict):
            continue
        eid = str(row.get("id") or "").strip() or _fallback_calllog_id(row)
        merged[eid] = dict(row)
    for row in incoming_rows:
        if not isinstance(row, dict):
            continue
        eid = str(row.get("id") or "").strip() or _fallback_calllog_id(row)
        combined = dict(merged.get(eid) or {})
        combined.update(strip_encrypt_info(row))
        merged[eid] = combined

    out: list[dict[str, Any]] = []
    for item in merged.values():
        num = str(item.get("number") or "").strip()
        ctype = str(item.get("type") or "").strip().lower()
        item["typeLabel"] = CALL_TYPE_LABELS.get(ctype, ctype or "未知")
        item["contactName"] = lookup_contact_name(num, phone_map) if phone_map else str(item.get("contactName") or "")
        out.append(item)

    out.sort(key=lambda r: (-safe_int(r.get("date")), str(r.get("id") or "")))
    return out


def render_calllog_csv(records: list[dict[str, Any]], phone_map: dict[str, str]) -> bytes:
    headers = ["通话时间", "类型", "号码", "联系人", "时长(秒)", "格式化时长", "卡槽/通道", "标记"]
    rows: list[list[Any]] = []
    for item in records:
        num = str(item.get("number") or "").strip()
        ctype = str(item.get("type") or "").strip().lower()
        dur = max(0, safe_int(item.get("duration")))
        cname = lookup_contact_name(num, phone_map) if phone_map else str(item.get("contactName") or "")
        rows.append(
            [
                format_local_ts(item.get("date")),
                CALL_TYPE_LABELS.get(ctype, ctype or "未知"),
                num,
                cname,
                dur,
                format_duration_hms(dur),
                str(item.get("channel") if item.get("channel") is not None else ""),
                str(item.get("tag") or ""),
            ]
        )
    return build_utf8_bom_csv(headers, rows)
