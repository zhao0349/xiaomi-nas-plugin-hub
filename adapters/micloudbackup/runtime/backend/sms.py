"""Xiaomi Cloud SMS (`i.mi.com/sms/h5`) read-only API client and dual-track exporter.

Supports:
  - Conversation threads via `GET /sms/full/thread` (unwrapping `entry` objects)
  - Thread message pagination via `GET /sms/full/thread/{threadId}/pagination`
  - Favorites / locked SMS via `GET /sms/locked`
  - E2EE text decryption using `micloud` namespace appKeys
  - Append-only merge into lossless JSON + optional UTF-8 BOM CSV & per-contact Markdown
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import threading
import time
import urllib.parse
from typing import Any
from collections.abc import Callable, Iterator

from auth import MiCloudClient, MiCloudError
from hub.services.xiaomi_e2ee import decrypt_e2ee_text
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


# The three SMS endpoints share pagination rules but use different cursor
# formats. Each cursor reader returns the current cursor for no progress and
# rejects invalid continuation signals before the empty-page decision.
_Cursor = tuple[str, ...]


def _thread_cursor(data: dict[str, Any], current: _Cursor) -> _Cursor:
    wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
    return str(wm.get("syncTag") or current[0]), str(wm.get("syncThreadTag") or current[1])


def _message_cursor(data: dict[str, Any], current: _Cursor) -> _Cursor:
    return (str(data.get("syncTag") or "").strip() or current[0],)


def _locked_cursor(data: dict[str, Any], current: _Cursor) -> _Cursor:
    wm = data.get("watermark") if isinstance(data.get("watermark"), dict) else {}
    primary = str(wm.get("syncTag") or "").strip()
    raw_secondary = wm.get("syncSmsTag")
    secondary = current[1] if raw_secondary is None else str(raw_secondary).strip()
    if current[1] and not secondary:
        raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页次游标被清空，未到达末页", 502)
    if not primary:
        # A secondary change without an explicit primary token cannot advance.
        if secondary != current[1]:
            raise MiCloudError("PAGINATION_INCOMPLETE", "收藏短信分页游标无效，未到达末页", 502)
        return current
    return primary, secondary


_TRANSIENT_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


def sms_thread_fingerprint(thread: dict[str, Any]) -> str | None:
    """Return a canonical change-detection fingerprint for a thread, or None if metadata is incomplete."""
    if not isinstance(thread, dict):
        return None
    tag = str(thread.get("tag") or "").strip()
    raw_total = thread.get("total")
    raw_local_time = thread.get("localTime")
    raw_last_update = thread.get("lastUpdateTime")
    latest_id = str(thread.get("id") or "").strip()
    has_total = isinstance(raw_total, int) and not isinstance(raw_total, bool)
    has_local_time = isinstance(raw_local_time, int) and not isinstance(raw_local_time, bool)
    if not tag or not (has_total or has_local_time or latest_id):
        return None
    return json.dumps(
        {
            "tag": tag,
            "total": raw_total if has_total else None,
            "localTime": raw_local_time if has_local_time else None,
            "lastUpdateTime": (
                raw_last_update if isinstance(raw_last_update, int) and not isinstance(raw_last_update, bool) else None
            ),
            "id": latest_id or None,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


class _SmsThrottle:
    """Shared 429 cooldown coordinator across concurrent SMS fetch workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cooldown_until = 0.0

    def note_rate_limit(self, delay_sec: float) -> None:
        if delay_sec <= 0:
            return
        until = time.monotonic() + delay_sec
        with self._lock:
            if until > self._cooldown_until:
                self._cooldown_until = until

    def wait_if_cooled_down(self, cancel_event: Any | None) -> None:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            with self._lock:
                remaining = self._cooldown_until - time.monotonic()
            if remaining <= 0:
                return
            if cancel_event is not None:
                if cancel_event.wait(min(remaining, 0.5)):
                    raise TaskCancelledError("任务已停止")
            else:
                time.sleep(min(remaining, 0.5))


class _CombinedCancelEvent:
    """Event-like view that triggers when either caller cancellation or sibling abort fires."""

    def __init__(self, primary: threading.Event | None, abort: threading.Event) -> None:
        self._primary = primary
        self._abort = abort

    def is_set(self) -> bool:
        return self._abort.is_set() or (self._primary is not None and self._primary.is_set())

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.is_set()
            step = min(remaining, 0.05)
            if self._abort.wait(step):
                return True


def _get_json_with_retry(
    client: MiCloudClient,
    path_and_query: str,
    *,
    cancel_event: Any | None = None,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
    throttle: _SmsThrottle | None = None,
) -> tuple[int, Any]:
    retries = max(0, int(max_retries))
    base_backoff = max(0.0, float(retry_backoff_sec))
    for attempt in range(retries + 1):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        if throttle is not None:
            throttle.wait_if_cooled_down(cancel_event)
        try:
            st, payload = client.get_json(path_and_query)
        except MiCloudError as exc:
            if exc.code != "NETWORK_ERROR" or attempt >= retries:
                raise
            delay = min(8.0, base_backoff * (2 ** attempt))
        else:
            if st not in _TRANSIENT_HTTP_STATUSES or attempt >= retries:
                return st, payload
            delay = min(8.0, base_backoff * (2 ** attempt))
            if st == 429 and throttle is not None and delay > 0:
                throttle.note_rate_limit(delay)
        if delay > 0:
            if cancel_event is not None:
                if cancel_event.wait(delay):
                    raise TaskCancelledError("任务已停止")
            else:
                time.sleep(delay)
    raise MiCloudError("NETWORK_ERROR", "连接小米云服务失败", 502)


def _sms_pages(
    client: MiCloudClient,
    path: str,
    params: dict[str, str],
    cursor_keys: tuple[str, ...],
    read_cursor: Callable[[dict[str, Any], _Cursor], _Cursor],
    label: str,
    error_msg: str,
    cancel_event: Any | None,
    max_pages: int,
    *,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
    throttle: _SmsThrottle | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Yield validated pages; an advancing empty page is not an end marker."""
    cursor = tuple(params[key] for key in cursor_keys)
    seen = {cursor}
    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        query = urllib.parse.urlencode({**params, **dict(zip(cursor_keys, cursor)), "_dc": str(_millis())})
        st, payload = _get_json_with_retry(
            client,
            f"{path}?{query}",
            cancel_event=cancel_event,
            max_retries=max_retries,
            retry_backoff_sec=retry_backoff_sec,
            throttle=throttle,
        )
        data = _require_sms_data(st, payload, error_msg)
        entries = data.get("entries")
        if not isinstance(entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}缺少有效 entries 数组，已中止覆盖", 502)
        explicit_end, explicit_more = _sms_pagination_signals(data, label)
        if any(not isinstance(entry, dict) for entry in entries):
            raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}包含无效条目，已中止覆盖", 502)
        yield entries

        if explicit_end:
            return
        next_cursor = read_cursor(data, cursor)
        if next_cursor == cursor and not entries and not explicit_more:
            return
        if next_cursor in seen:
            raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}分页游标停滞或循环，未到达末页", 502)
        seen.add(next_cursor)
        cursor = next_cursor

    raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}超出分页上限，未完整拉取", 502)


def list_sms_threads(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
) -> list[dict[str, Any]]:
    """Fetch all active SMS conversation threads from `/sms/full/thread`."""
    threads_by_id: dict[str, dict[str, Any]] = {}
    pages = _sms_pages(
        client, "/sms/full/thread",
        {"syncTag": "0", "syncThreadTag": "0", "limit": "50", "readMode": "older", "withPhoneCall": "false"},
        ("syncTag", "syncThreadTag"), _thread_cursor,
        "短信会话列表", "拉取短信会话列表失败", cancel_event, max_pages,
        max_retries=max_retries,
        retry_backoff_sec=retry_backoff_sec,
    )
    for entries in pages:
        for raw_item in entries:
            unwrapped = raw_item.get("entry") if isinstance(raw_item.get("entry"), dict) else raw_item
            tid = _list_id(unwrapped.get("threadId")) or _list_id(unwrapped.get("id"))
            if str(raw_item.get("operation") or "").lower() == "delete" or unwrapped.get("deleted"):
                if tid:
                    threads_by_id.pop(tid, None)
                continue
            if not tid:
                raise MiCloudError("PAGINATION_INCOMPLETE", "短信会话缺少有效 ID，已中止覆盖", 502)
            clean_thread = strip_encrypt_info(dict(unwrapped))
            clean_thread["threadId"] = tid
            threads_by_id[tid] = clean_thread
    return list(threads_by_id.values())


def _collect_sms_messages(
    pages: Iterator[list[dict[str, Any]]],
    micloud_keys: dict[int, str],
    *,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    """Normalize thread messages or favorites; tombstones affect this fetch only."""
    msgs_by_id: dict[str, dict[str, Any]] = {}
    for entries in pages:
        for raw_msg in entries:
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
            if thread_id is not None and not _sms_thread_id(clean_msg):
                clean_msg["threadId"] = thread_id
            mid = mid or _fallback_sms_id(clean_msg)
            clean_msg["id"] = mid
            if thread_id is None:
                clean_msg["locked"] = True
            msgs_by_id[mid] = clean_msg
    return list(msgs_by_id.values())


def list_thread_messages(
    client: MiCloudClient,
    thread_id: str,
    micloud_keys: dict[int, str],
    *,
    cancel_event: Any | None = None,
    max_pages: int = 500,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
    throttle: _SmsThrottle | None = None,
) -> list[dict[str, Any]]:
    """Fetch and decrypt all messages in one thread via `/sms/full/thread/{tid}/pagination`."""
    clean_tid = str(thread_id or "").strip()
    if not clean_tid:
        return []
    safe_tid = urllib.parse.quote(clean_tid, safe="")
    pages = _sms_pages(
        client, f"/sms/full/thread/{safe_tid}/pagination",
        {"readMode": "older", "limit": "50", "cnt": "50", "syncTag": ""},
        ("syncTag",), _message_cursor,
        "短信会话消息", "拉取短信会话详情失败", cancel_event, max_pages,
        max_retries=max_retries,
        retry_backoff_sec=retry_backoff_sec,
        throttle=throttle,
    )
    return _collect_sms_messages(pages, micloud_keys, thread_id=clean_tid)


def fetch_sms_threads_messages(
    client: MiCloudClient,
    threads: list[tuple[str, str | None]],
    micloud_keys: dict[int, str],
    *,
    cancel_event: threading.Event | None = None,
    max_workers: int = 1,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
    on_thread_done: Callable[[str, str | None, list[dict[str, Any]]], None] | None = None,
) -> list[dict[str, Any]]:
    """Fetch multiple SMS threads sequentially or with bounded concurrency and shared 429 throttling."""
    if not threads:
        return []
    eff_workers = max(1, min(4, int(max_workers)))
    throttle = _SmsThrottle()
    collected: list[dict[str, Any]] = []

    if eff_workers == 1 or len(threads) <= 1:
        for tid, fp in threads:
            if cancel_event is not None and cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            msgs = list_thread_messages(
                client,
                tid,
                micloud_keys,
                cancel_event=cancel_event,
                max_retries=max_retries,
                retry_backoff_sec=retry_backoff_sec,
                throttle=throttle,
            )
            collected.extend(msgs)
            if on_thread_done is not None:
                on_thread_done(tid, fp, msgs)
        return collected

    abort_event = threading.Event()
    combined_cancel = _CombinedCancelEvent(cancel_event, abort_event)
    max_in_flight = eff_workers * 2
    pending_iter = iter(threads)
    in_flight: dict[concurrent.futures.Future[list[dict[str, Any]]], tuple[str, str | None]] = {}
    first_error: BaseException | None = None

    with concurrent.futures.ThreadPoolExecutor(max_workers=eff_workers, thread_name_prefix="sms-fetch") as pool:
        def _submit_next() -> bool:
            try:
                tid, fp = next(pending_iter)
            except StopIteration:
                return False
            fut = pool.submit(
                list_thread_messages,
                client,
                tid,
                micloud_keys,
                cancel_event=combined_cancel,
                max_retries=max_retries,
                retry_backoff_sec=retry_backoff_sec,
                throttle=throttle,
            )
            in_flight[fut] = (tid, fp)
            return True

        for _ in range(max_in_flight):
            if not _submit_next():
                break

        while in_flight:
            done, _ = concurrent.futures.wait(
                in_flight.keys(),
                return_when=concurrent.futures.FIRST_COMPLETED,
            )
            for fut in done:
                tid, fp = in_flight.pop(fut)
                if fut.cancelled():
                    continue
                try:
                    msgs = fut.result()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                    abort_event.set()
                    for other in list(in_flight.keys()):
                        other.cancel()
                    continue
                if first_error is None:
                    collected.extend(msgs)
                    if on_thread_done is not None:
                        on_thread_done(tid, fp, msgs)
                    if combined_cancel.is_set():
                        abort_event.set()
                        for other in list(in_flight.keys()):
                            other.cancel()
                    else:
                        _submit_next()

    if first_error is not None:
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止") from first_error
        raise first_error
    if cancel_event is not None and cancel_event.is_set():
        raise TaskCancelledError("任务已停止")
    return collected


def list_locked_sms(
    client: MiCloudClient,
    micloud_keys: dict[int, str],
    *,
    cancel_event: Any | None = None,
    max_pages: int = 200,
    max_retries: int = 3,
    retry_backoff_sec: float = 1.0,
    throttle: _SmsThrottle | None = None,
) -> list[dict[str, Any]]:
    """Fetch and decrypt favorited/locked SMS from `GET /sms/locked`."""
    pages = _sms_pages(
        client, "/sms/locked",
        {"readMode": "older", "limit": "50", "syncTag": "", "syncSmsTag": ""},
        ("syncTag", "syncSmsTag"), _locked_cursor,
        "收藏短信", "拉取收藏短信失败", cancel_event, max_pages,
        max_retries=max_retries,
        retry_backoff_sec=retry_backoff_sec,
        throttle=throttle,
    )
    return _collect_sms_messages(pages, micloud_keys)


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
    # Only join a threadless anonymous row to a unique matching known thread.
    # Preserve ambiguous rows, distinct known threads and legacy fingerprint aliases.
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

    # Reserve every historical key before allocating a single new filename.
    # Existing exclusive owners retain their filename; unclaimed labels use a
    # deterministic suffix and never take an SMB-equivalent reserved name.
    existing = {key: str(fname or "").strip() for key, fname in (existing_filenames or {}).items()}
    used = {drive_smb_name_key(k) for k in (reserved_smb_keys or set()) if k}
    used.update(drive_smb_name_key(fname) for fname in existing.values() if fname)

    out: list[tuple[str, str, str]] = []
    for key in sorted(grouped):
        is_fallback, label, raw_items = grouped[key]
        fname = existing.get(key, "")
        if not fname:
            cname = lookup_contact_name(label, phone_map) if phone_map and not is_fallback else ""
            base_label = f"{cname}_{label}" if cname else label
            stem = sanitize_structured_name(base_label, key, default_prefix="sms", max_chars=70)
            fname = f"{stem}.md"
            if drive_smb_name_key(fname) in used:
                token = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
                fname = f"{stem}_{token}.md"
                counter = 1
                while drive_smb_name_key(fname) in used:
                    fname = f"{stem}_{token}_{counter}.md"
                    counter += 1
            used.add(drive_smb_name_key(fname))
        items = sorted(
            raw_items,
            key=lambda m: (safe_int(m.get("localTime") or m.get("serverTime")), str(m.get("id") or "")),
        )
        display = (format_contact_display(label, phone_map) if phone_map else label) if not is_fallback else label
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
