"""Xiaomi Cloud Notes & Todo (`i.mi.com/note/h5`) read-only API client and Markdown renderer.

Supports:
  - Regular notes & folders via `GET /note/full/page`
  - Private notes (`folderId == "2"`) via separate `GET /note/full/folder?folderId=2`
  - Note detail via `GET /note/note/{id}/`
  - Note attachments via `GET /file/full/v2?type=note_img&fileid=...` (KSS RC4/E2EE)
    with fallback to `GET /file/full?type=note_img&fileid=...`
  - Todos via `GET /todo/v1/user/records`
  - Text E2EE decryption using `micloud` namespace appKeys
"""

from __future__ import annotations

import hashlib
import html
import json
import mimetypes
import os
import re
import tempfile
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from collections.abc import Callable

from auth import MiCloudClient, MiCloudError
from hub.services.xiaomi_e2ee import E2eeError, decrypt_e2ee_text, decrypt_e2ee_text_with_key, unwrap_record_key
from gallery import (
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _apply_owner_mode,
    _publish_verified_file,
    download_and_decrypt_kss_file,
)
from hub.security import DataPoolSandbox
from paths import sanitize_id_segment
from structured_io import (
    iter_stream_chunks_checked,
    open_regular_read,
    format_local_ts,
    parse_optional_strict_bool,
    read_stream_bytes_checked,
    safe_bool,
    safe_int,
    sanitize_structured_name,
    strip_encrypt_info,
    write_structured_for_repair,
)

PRIVATE_NOTE_FOLDER_ID = "2"
NOTE_DEFAULT_FOLDER_LABEL = "未分类"
_NOTE_DELETED_CODES = frozenset({11004, 20001, 50050, 50202, 40400})
_TAG_STRIP_RE = re.compile(r"</?[A-Za-z][A-Za-z0-9:_-]*(?:\s[^<>]*)?/?>")
_NOTE_XML_TRIGGER_RE = re.compile(r"<(?:text|input|bullet|order|quote|img|sound|file|b|i|delete|del|s)\b", re.I)
_SMILEY_ATT_RE = re.compile(r"☺\s*([A-Za-z0-9_.\-]{8,64})")
_IMG_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "audio/mpeg": ".mp3",
    "audio/mp4": ".m4a",
    "audio/aac": ".aac",
    "audio/amr": ".amr",
    "audio/wav": ".wav",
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


def _raise_for_note_error(st: int, code: int | None, msg: str) -> None:
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if st != 200 or code not in (0, None):
        raise MiCloudError("NOTE_API_FAILED", f"{msg}（HTTP {st}, code={code}）", 502)


def _require_envelope_data(st: int, payload: Any, msg: str) -> dict[str, Any]:
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if not isinstance(payload, dict) or not payload:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{msg}（响应为空或非有效 JSON 对象）", 502)
    code, data = _unwrap_payload(payload)
    if st != 200 or ("code" in payload and code != 0) or not isinstance(data, dict):
        raise MiCloudError("NOTE_API_FAILED", f"{msg}（HTTP {st}, code={code}）", 502)
    if "code" in payload and not isinstance(payload.get("data"), dict):
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{msg}（缺少 data 对象）", 502)
    return data


def _resolve_explicit_last_page(data: dict[str, Any], label: str) -> bool:
    lp = parse_optional_strict_bool(data.get("lastPage"), field_name=f"{label} lastPage")
    hm = parse_optional_strict_bool(data.get("hasMore"), field_name=f"{label} hasMore")
    if lp is None and hm is None:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}缺少明确分页结束标志，已中止覆盖", 502)
    if lp is not None and hm is not None and lp == hm:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}分页结束标志相互矛盾，已中止覆盖", 502)
    return lp if lp is not None else (not hm)


def _list_id(raw: Any) -> str:
    return str(raw).strip() if isinstance(raw, (str, int)) and not isinstance(raw, bool) else ""


def _active_list_id(raw: Any, label: str) -> str:
    """Reject malformed active rows instead of silently publishing an incomplete list."""
    value = _list_id(raw)
    if not value:
        raise MiCloudError("PAGINATION_INCOMPLETE", f"{label}缺少有效 ID，已中止覆盖", 502)
    return value


def _parse_extra_info(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}
    return {}


def list_notes_and_folders(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
    metadata_only: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Fetch all active regular notes and folders from `/note/full/page`."""
    entries_by_id: dict[str, dict[str, Any]] = {}
    folders: dict[str, str] = {"0": NOTE_DEFAULT_FOLDER_LABEL}
    sync_tag = ""
    seen_tags: set[str] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        params: dict[str, str] = {"limit": "200", "ts": str(_millis())}
        if sync_tag:
            params["syncTag"] = sync_tag
        st, payload = client.get_json(f"/note/full/page?{urllib.parse.urlencode(params)}")
        data = _require_envelope_data(st, payload, "拉取云笔记列表失败")

        raw_folders = data.get("folders")
        if raw_folders is not None and not isinstance(raw_folders, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记文件夹字段格式异常，已中止覆盖", 502)
        for f in raw_folders or []:
            if not isinstance(f, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记文件夹包含无效条目，已中止覆盖", 502)
            if str(f.get("status") or "normal").lower() == "deleted":
                continue
            fid = _active_list_id(f.get("id") if f.get("id") is not None else f.get("folderId"), "云笔记文件夹")
            if fid != PRIVATE_NOTE_FOLDER_ID:
                folders[fid] = str(f.get("subject") or f.get("name") or f"文件夹_{fid[-4:]}")

        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记列表缺少有效 entries 数组，已中止覆盖", 502)
        for entry in raw_entries:
            if not isinstance(entry, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记列表包含无效条目，已中止覆盖", 502)
            # Private entries are outside this list's scope, even if they omit ordinary-note fields.
            if str(entry.get("folderId") or "0").strip() == PRIVATE_NOTE_FOLDER_ID:
                continue
            if str(entry.get("status") or "normal").lower() == "deleted":
                entries_by_id.pop(_list_id(entry.get("id")), None)
                continue
            nid = _active_list_id(entry.get("id"), "云笔记条目")
            entries_by_id[nid] = (
                {"id": nid, "folderId": entry.get("folderId")} if metadata_only else entry
            )

        last_page = _resolve_explicit_last_page(data, "云笔记列表")
        if last_page:
            completed = True
            break
        next_tag = str(data.get("syncTag") or "").strip()
        if not next_tag or next_tag == sync_tag or next_tag in seen_tags:
            raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记列表分页游标停滞或循环，未到达末页", 502)
        if sync_tag:
            seen_tags.add(sync_tag)
        sync_tag = next_tag

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "云笔记列表超出分页上限，未完整拉取", 502)
    return list(entries_by_id.values()), folders


def list_private_notes(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
    metadata_only: bool = False,
) -> list[dict[str, Any]]:
    """Fetch all active private notes from `/note/full/folder?folderId=2`."""
    entries_by_id: dict[str, dict[str, Any]] = {}
    last_note_id = ""
    seen_ids: set[str] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        params: dict[str, str] = {
            "folderId": PRIVATE_NOTE_FOLDER_ID,
            "limit": "50",
            "ts": str(_millis()),
        }
        if last_note_id:
            params["noteId"] = last_note_id
        st, payload = client.get_json(f"/note/full/folder?{urllib.parse.urlencode(params)}")
        data = _require_envelope_data(st, payload, "拉取私密笔记列表失败")

        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "私密笔记列表缺少有效 entries 数组，已中止覆盖", 502)
        for entry in raw_entries:
            if not isinstance(entry, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "私密笔记列表包含无效条目，已中止覆盖", 502)
            if str(entry.get("status") or "normal").lower() == "deleted":
                entries_by_id.pop(_list_id(entry.get("id")), None)
                continue
            nid = _active_list_id(entry.get("id"), "私密笔记条目")
            entries_by_id[nid] = {"id": nid} if metadata_only else entry

        last_page = _resolve_explicit_last_page(data, "私密笔记列表")
        if last_page:
            completed = True
            break
        next_last = str(data.get("lastNoteId") or "").strip()
        if not next_last or next_last == last_note_id or next_last in seen_ids:
            raise MiCloudError("PAGINATION_INCOMPLETE", "私密笔记列表分页游标停滞或循环，未到达末页", 502)
        if last_note_id:
            seen_ids.add(last_note_id)
        last_note_id = next_last

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "私密笔记列表超出分页上限，未完整拉取", 502)
    return list(entries_by_id.values())


def fetch_note_detail(client: MiCloudClient, note_id: str) -> dict[str, Any]:
    """Fetch full entry details for one note via `GET /note/note/{id}/`."""
    clean_id = str(note_id or "").strip()
    if not clean_id:
        raise ItemDeletedOnCloudError("笔记 ID 为空")
    safe_id = urllib.parse.quote(clean_id, safe="")
    st, payload = client.get_json(f"/note/note/{safe_id}/?ts={_millis()}")
    code, data = _unwrap_payload(payload)
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if code in _NOTE_DELETED_CODES:
        raise ItemDeletedOnCloudError(f"云端笔记已删除（code={code}）")
    _raise_for_note_error(st, code, "获取云笔记详情失败")
    entry = data.get("entry") if isinstance(data.get("entry"), dict) else None
    if entry is None:
        raise ItemDeletedOnCloudError("云端未返回笔记详情（可能已删除）")
    if str(entry.get("status") or "normal").lower() == "deleted":
        raise ItemDeletedOnCloudError("云端笔记已删除")
    return entry


def _serialize_sync_token(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return ""
    if isinstance(raw, dict):
        if not raw:
            return ""
        return json.dumps(raw, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    if isinstance(raw, (str, int)):
        return str(raw).strip()
    return ""


def _collect_todo_records(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
    metadata_only: bool = False,
) -> dict[str, dict[str, Any]]:
    """Use the same strict paging and ID deduplication for sync and statistics."""
    records_by_id: dict[str, dict[str, Any]] = {}
    sync_token = ""
    seen_tokens: set[str] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode({"syncToken": sync_token, "limit": "200"})
        st, payload = client.get_json(f"/todo/v1/user/records?{qs}")
        data = _require_envelope_data(st, payload, "拉取待办清单失败")

        recs = data.get("records")
        if not isinstance(recs, list):
            raise MiCloudError("PAGINATION_INCOMPLETE", "待办清单缺少有效 records 数组，已中止覆盖", 502)
        for rec in recs:
            if not isinstance(rec, dict):
                raise MiCloudError("PAGINATION_INCOMPLETE", "待办清单包含无效记录，已中止覆盖", 502)
            if str(rec.get("status") or "normal").lower() == "deleted":
                records_by_id.pop(_list_id(rec.get("id")), None)
                continue
            rid = _active_list_id(rec.get("id"), "待办记录")
            if metadata_only:
                records_by_id[rid] = {}
                continue
            cj = rec.get("contentJson")
            if not isinstance(cj, dict) or ("entity" in cj and not isinstance(cj["entity"], dict)):
                raise MiCloudError("PAGINATION_INCOMPLETE", "待办记录缺少有效正文对象，已中止覆盖", 502)
            records_by_id[rid] = rec

        last_page = _resolve_explicit_last_page(data, "待办清单")
        if last_page:
            completed = True
            break
        next_tok = _serialize_sync_token(data.get("syncToken"))
        if not next_tok or next_tok == sync_token or next_tok in seen_tokens:
            raise MiCloudError("PAGINATION_INCOMPLETE", "待办清单分页游标停滞或循环，未到达末页", 502)
        if sync_token:
            seen_tokens.add(sync_token)
        sync_token = next_tok

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "待办清单超出分页上限，未完整拉取", 502)

    return records_by_id


def list_todos(
    client: MiCloudClient,
    micloud_keys: dict[int, str],
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 200,
) -> list[dict[str, Any]]:
    """Fetch and decrypt all active Todo records from `/todo/v1/user/records`."""
    records_by_id = _collect_todo_records(client, cancel_event=cancel_event, max_pages=max_pages)
    out: list[dict[str, Any]] = []
    for rid, rec in records_by_id.items():
        cj = rec["contentJson"]
        ent = dict(cj.get("entity", cj))
        enc = ent.get("encryptInfo") if isinstance(ent.get("encryptInfo"), dict) else None
        if enc is not None and enc.get("encryptedRecordKey"):
            rkey, riv = unwrap_record_key(enc, micloud_keys)
            if ent.get("content"):
                ent["content"] = decrypt_e2ee_text_with_key(str(ent["content"]), rkey, riv)
            if ent.get("plainText"):
                ent["plainText"] = decrypt_e2ee_text_with_key(str(ent["plainText"]), rkey, riv)
        clean_ent = strip_encrypt_info(ent)
        clean_ent.setdefault("id", rid)
        out.append(clean_ent)

    out.sort(
        key=lambda x: (
            1 if safe_bool(x.get("isFinish") if x.get("isFinish") is not None else x.get("is_finish"), False) else 0,
            -safe_int(x.get("lastModifiedTime") or x.get("createTime")),
        )
    )
    return out


def summarize_notes(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Return lightweight note, folder, private note, and todo counts."""
    entries, folders = list_notes_and_folders(client, cancel_event=cancel_event, metadata_only=True)
    counts_by_folder: dict[str, int] = {}
    for entry in entries:
        fid = str(entry.get("folderId") or "0").strip() or "0"
        counts_by_folder[fid] = counts_by_folder.get(fid, 0) + 1

    folder_items = [
        {
            "folderId": fid,
            "name": name,
            "count": counts_by_folder.get(fid, 0),
        }
        for fid, name in sorted(folders.items(), key=lambda kv: (kv[0] != "0", kv[1]))
    ]

    # A failed, denied, or incomplete listing is not evidence of an empty
    # collection. Let the summary API report the error instead of caching a
    # guessed zero. These list requests never fetch note details or decrypt data.
    private_count = len(list_private_notes(client, cancel_event=cancel_event, metadata_only=True))
    todo_count = len(_collect_todo_records(client, cancel_event=cancel_event, metadata_only=True))

    return {
        "noteCount": len(entries),
        "folderCount": len(folder_items),
        "privateNoteCount": private_count,
        "todoCount": todo_count,
        "folders": folder_items,
    }


def decrypt_note_entry(entry: dict[str, Any], micloud_keys: dict[int, str]) -> dict[str, Any]:
    """Decrypt encrypted note content/snippet/subject and return a clean lossless dict."""
    out = dict(entry)
    enc = out.get("encryptInfo") if isinstance(out.get("encryptInfo"), dict) else None
    if enc is not None and enc.get("encryptedRecordKey"):
        rkey, riv = unwrap_record_key(enc, micloud_keys)
        raw_content = out.get("content")
        content_decrypted = False
        if isinstance(raw_content, str) and raw_content:
            out["content"] = decrypt_e2ee_text_with_key(raw_content, rkey, riv)
            content_decrypted = True
        raw_snippet = out.get("snippet")
        if isinstance(raw_snippet, str) and raw_snippet:
            try:
                out["snippet"] = decrypt_e2ee_text_with_key(raw_snippet, rkey, riv)
            except E2eeError:
                # Xiaomi Cloud truncates encrypted Base64 `content` into `snippet` (e.g. 512 chars),
                # dropping the AES-GCM auth tag. Reuse verified plaintext only for strict prefixes.
                if (
                    content_decrypted
                    and isinstance(raw_content, str)
                    and len(raw_snippet) < len(raw_content)
                    and raw_content.startswith(raw_snippet)
                ):
                    out["snippet"] = str(out["content"])[:200]
                else:
                    raise
        raw_subject = out.get("subject")
        if isinstance(raw_subject, str) and raw_subject:
            out["subject"] = decrypt_e2ee_text_with_key(raw_subject, rkey, riv)
    extra_parsed = _parse_extra_info(out.get("extraInfo"))
    if extra_parsed:
        out["extraInfo"] = extra_parsed
    return strip_encrypt_info(out)


def extract_note_attachments(note: dict[str, Any]) -> list[dict[str, str]]:
    """Extract normalized attachment descriptors (`fileId`, `mimeType`, `digest`) from a note."""
    setting = note.get("setting")
    data = setting.get("data") if isinstance(setting, dict) else None
    if not isinstance(data, list):
        return []
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("fileId") or item.get("fileid") or "").strip()
        if not fid or fid in seen:
            continue
        seen.add(fid)
        out.append(
            {
                "fileId": fid,
                "mimeType": str(item.get("mimeType") or "").strip().lower(),
                "digest": str(item.get("digest") or "").strip().lower(),
            }
        )
    return out


def infer_attachment_extension(mime_type: str, default_ext: str = ".bin") -> str:
    clean = str(mime_type or "").split(";", 1)[0].strip().lower()
    if clean in _IMG_MIME_EXT:
        return _IMG_MIME_EXT[clean]
    if clean:
        guessed = mimetypes.guess_extension(clean)
        if guessed:
            return guessed
    return default_ext


def derive_note_title(note: dict[str, Any]) -> str:
    extra = _parse_extra_info(note.get("extraInfo"))
    for candidate in (
        extra.get("title"),
        note.get("subject"),
        extra.get("mind_title"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip().splitlines()[0][:80]
    snippet = str(note.get("snippet") or note.get("content") or "").strip()
    plain = html.unescape(_TAG_STRIP_RE.sub("", snippet)).strip()
    if plain:
        return plain.splitlines()[0][:60]
    return f"笔记_{str(note.get('id') or 'note')[-6:]}"


def build_note_stem(note: dict[str, Any]) -> str:
    nid = str(note.get("id") or "note").strip()
    safe_nid = sanitize_id_segment(nid, default="note")
    tail = safe_nid[-6:] if len(safe_nid) >= 6 else safe_nid
    title = derive_note_title(note)
    base = sanitize_structured_name(title, nid, default_prefix="note", max_chars=56)
    return f"{base}_{tail}"


def build_disambiguated_note_stem(note: dict[str, Any], counter: int = 0) -> str:
    """Return a collision-resistant note stem derived from the full note ID SHA-256."""
    nid = str(note.get("id") or "note").strip()
    digest = hashlib.sha256(nid.encode("utf-8")).hexdigest()[:10]
    suffix = f"_{digest}" + (f"_{counter}" if counter > 0 else "")
    title = derive_note_title(note)
    base = sanitize_structured_name(title, nid, default_prefix="note", max_chars=48)
    return f"{base}{suffix}"


def _render_mind_node(node: Any, lines: list[str], depth: int = 0) -> None:
    if isinstance(node, dict):
        label = str(
            node.get("text")
            or node.get("title")
            or node.get("name")
            or node.get("label")
            or ""
        ).strip()
        if label:
            if depth == 0:
                lines.append(f"## {label}")
            else:
                lines.append(f"{'  ' * (depth - 1)}- {label}")
        children = node.get("children") or node.get("child") or node.get("subNodes") or []
        if isinstance(children, list):
            for child in children:
                _render_mind_node(child, lines, depth + 1 if label else depth)
    elif isinstance(node, list):
        for item in node:
            _render_mind_node(item, lines, depth)
    elif isinstance(node, str) and node.strip():
        lines.append(f"{'  ' * max(0, depth - 1)}- {node.strip()}")


def _format_inline_xml(elem: ET.Element, attachment_rel_map: dict[str, str], used_atts: set[str]) -> str:
    parts: list[str] = []
    if elem.text:
        parts.append(elem.text)
    for child in elem:
        tag = child.tag.lower().split("}")[-1]
        inner = _format_inline_xml(child, attachment_rel_map, used_atts)
        if tag == "b":
            parts.append(f"**{inner}**" if inner else "")
        elif tag == "i":
            parts.append(f"*{inner}*" if inner else "")
        elif tag in ("delete", "del", "s"):
            parts.append(f"~~{inner}~~" if inner else "")
        elif tag in ("img", "sound", "file"):
            fid = str(child.attrib.get("fileid") or child.attrib.get("fileId") or "").strip()
            rel = attachment_rel_map.get(fid, "")
            if rel:
                used_atts.add(fid)
                if tag == "img" or rel.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")):
                    parts.append(f"![]({rel})")
                else:
                    parts.append(f"[附件]({rel})")
            elif inner:
                parts.append(inner)
        elif tag == "input":
            checked = str(child.attrib.get("checked") or "").lower() in ("true", "1")
            parts.append("[x] " if checked else "[ ] ")
        elif tag == "bullet":
            parts.append("- ")
        elif tag == "order":
            num = str(child.attrib.get("inputNumber") or "1").strip()
            parts.append(f"{num}. ")
        else:
            parts.append(inner)
        if child.tail:
            parts.append(child.tail)
    return "".join(parts)


def _replace_smiley_attachments(text: str, attachment_rel_map: dict[str, str], used_atts: set[str]) -> str:
    def _fmt_att(rel: str) -> str:
        if rel.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")):
            return f"![]({rel})"
        return f"[附件]({rel})"

    def _sub(match: re.Match[str]) -> str:
        fid = match.group(1)
        if fid in attachment_rel_map:
            used_atts.add(fid)
            return _fmt_att(attachment_rel_map[fid])
        for key, rel in attachment_rel_map.items():
            if key.startswith(fid) or fid.startswith(key):
                used_atts.add(key)
                return _fmt_att(rel)
        return match.group(0)

    return _SMILEY_ATT_RE.sub(_sub, text)


def _escape_yaml_scalar(value: Any) -> str:
    return json.dumps(str(value or ""), ensure_ascii=False)


def note_xml_to_markdown(
    note: dict[str, Any],
    folder_name: str,
    attachment_rel_map: dict[str, str] | None = None,
    *,
    is_private: bool = False,
) -> str:
    """Render a decrypted Xiaomi Cloud Note into Markdown with YAML frontmatter."""
    att_map = dict(attachment_rel_map or {})
    used_atts: set[str] = set()
    nid = str(note.get("id") or "")
    title = derive_note_title(note)
    extra = _parse_extra_info(note.get("extraInfo"))
    note_type = str(extra.get("note_content_type") or "common")
    created_str = format_local_ts(note.get("createDate"))
    modified_str = format_local_ts(note.get("modifyDate"))

    lines = [
        "---",
        f"id: {_escape_yaml_scalar(nid)}",
        f"title: {_escape_yaml_scalar(title)}",
        f"folder: {_escape_yaml_scalar(folder_name or NOTE_DEFAULT_FOLDER_LABEL)}",
        f"created: {_escape_yaml_scalar(created_str)}",
        f"modified: {_escape_yaml_scalar(modified_str)}",
        f"type: {_escape_yaml_scalar(note_type)}",
        f"private: {'true' if is_private else 'false'}",
        "---",
        "",
        f"# {title}",
        "",
    ]

    if note_type == "mind" and extra.get("mind_content"):
        mind_raw = extra.get("mind_content")
        mind_obj: Any = None
        if isinstance(mind_raw, (dict, list)):
            mind_obj = mind_raw
        elif isinstance(mind_raw, str) and mind_raw.strip():
            try:
                mind_obj = json.loads(mind_raw)
            except ValueError:
                mind_obj = None
        if mind_obj is not None:
            _render_mind_node(mind_obj, lines, depth=0)
            lines.append("")

    raw_body = str(note.get("content") or note.get("snippet") or "")
    if raw_body.strip():
        rendered_lines: list[str] = []
        if _NOTE_XML_TRIGGER_RE.search(raw_body):
            try:
                root = ET.fromstring(f"<xm_note_root>{raw_body}</xm_note_root>")
                if root.text and root.text.strip():
                    rendered_lines.append(root.text.strip())
                for child in list(root):
                    tag = child.tag.lower().split("}")[-1]
                    indent_raw = child.attrib.get("indent") or "0"
                    indent = int(indent_raw) if str(indent_raw).isdigit() else 0
                    pad = "  " * min(indent, 6)
                    if tag == "text":
                        txt = _format_inline_xml(child, att_map, used_atts)
                        rendered_lines.append(f"{pad}{txt}")
                    elif tag == "input":
                        checked = str(child.attrib.get("checked") or "").lower() in ("true", "1")
                        txt = _format_inline_xml(child, att_map, used_atts)
                        tail = (child.tail or "").strip()
                        merged = f"{txt}{tail}".strip()
                        rendered_lines.append(f"{pad}- [{'x' if checked else ' '}] {merged}".rstrip())
                    elif tag == "bullet":
                        txt = (_format_inline_xml(child, att_map, used_atts) + (child.tail or "")).strip()
                        rendered_lines.append(f"{pad}- {txt}".rstrip())
                    elif tag == "order":
                        num = str(child.attrib.get("inputNumber") or "1").strip()
                        txt = (_format_inline_xml(child, att_map, used_atts) + (child.tail or "")).strip()
                        rendered_lines.append(f"{pad}{num}. {txt}".rstrip())
                    elif tag == "quote":
                        txt = _format_inline_xml(child, att_map, used_atts).strip()
                        rendered_lines.append(f"> {txt}")
                    else:
                        wrapper = ET.Element("xm_inline_wrap")
                        wrapper.append(child)
                        rendered_lines.append(_format_inline_xml(wrapper, att_map, used_atts))
                if not rendered_lines:
                    rendered_lines.append(html.unescape(_TAG_STRIP_RE.sub("", raw_body)))
            except ET.ParseError:
                cleaned = html.unescape(_TAG_STRIP_RE.sub("", raw_body))
                rendered_lines.extend(cleaned.splitlines())
        else:
            rendered_lines.extend(raw_body.splitlines())

        for line in rendered_lines:
            lines.append(_replace_smiley_attachments(line, att_map, used_atts))
        lines.append("")

    unused = [(fid, rel) for fid, rel in att_map.items() if fid not in used_atts]
    if unused:
        lines.append("## 附件")
        lines.append("")
        for fid, rel in unused:
            if rel.lower().endswith((".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic")):
                lines.append(f"![]({rel})")
            else:
                lines.append(f"- [附件 {fid}]({rel})")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def render_note_markdown_with_source(
    note: dict[str, Any], folder: str, links: dict[str, str], original_links: dict[str, str], *, is_private: bool,
) -> tuple[bytes, str | None]:
    """Render actual links; the source digest still describes the canonical cloud export."""
    data = note_xml_to_markdown(note, folder, links, is_private=is_private).encode("utf-8")
    if not original_links:
        return data, None
    # The attachment appendix follows descriptor order. A retained first
    # attachment must not be reinserted at the end when hashing the source.
    candidates = {**links, **original_links}
    ordered = {a["fileId"]: candidates[a["fileId"]] for a in extract_note_attachments(note)
               if a["fileId"] in candidates}
    canonical = note_xml_to_markdown(note, folder, ordered, is_private=is_private)
    return data, hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def render_todos_markdown(todos: list[dict[str, Any]]) -> str:
    """Render decrypted Xiaomi Cloud Todos grouped into pending and completed."""
    pending = [
        t
        for t in todos
        if not safe_bool(t.get("isFinish") if t.get("isFinish") is not None else t.get("is_finish"), False)
    ]
    done = [
        t
        for t in todos
        if safe_bool(t.get("isFinish") if t.get("isFinish") is not None else t.get("is_finish"), False)
    ]

    def _fmt_item(item: dict[str, Any], checked: bool) -> str:
        text = str(item.get("plainText") or item.get("content") or "").strip().replace("\n", " ")
        meta: list[str] = []
        created = format_local_ts(item.get("createTime"))
        if created:
            meta.append(f"创建 {created}")
        remind = format_local_ts(item.get("remindTime"))
        if remind:
            meta.append(f"提醒 {remind}")
        finished = format_local_ts(item.get("markFinishTime"))
        if checked and finished:
            meta.append(f"完成 {finished}")
        suffix = f"（{'，'.join(meta)}）" if meta else ""
        return f"- [{'x' if checked else ' '}] {text or '（无内容）'}{suffix}"

    lines = ["# 小米云待办清单", ""]
    lines.append(f"## 未完成（{len(pending)}）")
    lines.append("")
    if pending:
        lines.extend(_fmt_item(t, False) for t in pending)
    else:
        lines.append("暂无未完成待办。")
    lines.append("")
    lines.append(f"## 已完成（{len(done)}）")
    lines.append("")
    if done:
        lines.extend(_fmt_item(t, True) for t in done)
    else:
        lines.append("暂无已完成待办。")
    lines.append("")
    return "\n".join(lines)


def _fetch_note_attachment_kss(client: MiCloudClient, file_id: str) -> dict[str, Any]:
    qs = urllib.parse.urlencode({"type": "note_img", "fileid": file_id})
    st, payload = client.get_json(f"/file/full/v2?{qs}")
    code, data = _unwrap_payload(payload)
    if st == 401:
        raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
    if code in _NOTE_DELETED_CODES:
        raise ItemDeletedOnCloudError(f"云端笔记附件已删除（code={code}）")
    if st != 200 or code not in (0, None) or not isinstance(data.get("kss"), dict):
        raise MiCloudError("NOTE_ATTACHMENT_NO_KSS", "笔记附件未返回 KSS 下载信息", 502)
    return {
        "kss": data["kss"],
        "encryptInfo": data.get("encryptInfo") if isinstance(data.get("encryptInfo"), dict) else None,
    }


def download_note_attachment(
    client: MiCloudClient,
    *,
    file_id: str,
    mime_type: str,
    digest: str,
    micloud_keys: dict[int, str],
    sandbox: DataPoolSandbox,
    dest_dir: Path,
    dest_logical_dir: str,
    final_filename: str,
    ensure_dest_dir: Callable[[], Path] | None = None,
    speed_limit_kbps: int = 0,
    cancel_event: threading.Event | None = None,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Download a note attachment via KSS v2 first, falling back to legacy `/file/full` stream."""
    clean_id = str(file_id or "").strip()
    if not clean_id:
        raise ItemDeletedOnCloudError("笔记附件 ID 为空")
    if repair_mode in ("redownload", "overwrite") and path_allowed is not None and force_target_path is not None:
        if not path_allowed(force_target_path):
            raise MiCloudError(
                "SHARED_LEGACY_PATH_CONFLICT",
                "目标附件路径与旧账本中的其他条目共用，已拒绝就地覆盖；请选择另存副本或先运行全量同步分离文件",
                409,
            )
    try:
        return download_and_decrypt_kss_file(
            client,
            item_id=clean_id,
            expected_sha1=str(digest or "").strip().lower(),
            expected_size=0,
            date_taken_ms=0,
            app_keys=micloud_keys,
            fetch_meta_fn=lambda: _fetch_note_attachment_kss(client, clean_id),
            sandbox=sandbox,
            dest_dir=dest_dir,
            final_filename=final_filename,
            ensure_dest_dir=ensure_dest_dir,
            speed_limit_kbps=speed_limit_kbps,
            cancel_event=cancel_event,
            resume_enabled=True,
            force_target_path=force_target_path,
            repair_mode=repair_mode,
            before_commit_hook=before_commit_hook,
            path_allowed=path_allowed,
        )
    except (TaskCancelledError, ItemDeletedOnCloudError, E2eeError):
        raise
    except MiCloudError as exc:
        if exc.code in (
            "AUTH_EXPIRED", "REPAIR_TARGET_EXISTS", "REPAIR_TARGET_UNSAFE", "STAGING_DIR_UNSAFE",
            "SHARED_LEGACY_PATH_CONFLICT", "TARGET_NAME_CONFLICT", "TASK_DIR_NOT_EMPTY",
            "TASK_DIR_UNSAFE", "TASK_DIR_CONFLICT", "REBUILD_COPY_CHANGED",
        ):
            raise

    # Legacy fallback: GET /file/full?type=note_img&fileid=...
    qs = urllib.parse.urlencode({"type": "note_img", "fileid": clean_id})
    rel_url = f"/file/full?{qs}"
    try:
        resp = client.open_session_stream(rel_url, timeout=60.0, referer_path="/note/h5")
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
        if exc.code == "HTTP_NOT_FOUND":
            raise ItemDeletedOnCloudError("云端笔记附件已删除（HTTP 404）") from exc
        raise MiCloudError("NOTE_ATTACHMENT_HTTP", f"下载笔记附件失败：{exc}", 502) from exc
    try:
        status = int(getattr(resp, "status", 200))
        if status == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if status == 404:
            raise ItemDeletedOnCloudError("云端笔记附件已删除（HTTP 404）")
        if status < 200 or status >= 300:
            raise MiCloudError("NOTE_ATTACHMENT_HTTP", f"下载笔记附件失败（HTTP {status}）", 502)
        limits = dict(
            max_bytes=128 * 1024 * 1024,
            cancel_event=cancel_event,
            too_large_code="NOTE_ATTACHMENT_TOO_LARGE",
            too_large_msg="笔记附件超过 128 MiB 上限",
            incomplete_code="NOTE_ATTACHMENT_INCOMPLETE",
            incomplete_msg="笔记附件下载被截断或不完整，已拒绝保存",
        )
        if repair_mode not in ("redownload", "overwrite", "copy"):
            return stage_verified_attachment(
                sandbox, dest_logical_dir, final_filename, iter_stream_chunks_checked(resp, **limits),
                digest=digest, ensure_dest_dir=ensure_dest_dir, cancel_event=cancel_event, path_allowed=path_allowed,
            )
        raw = read_stream_bytes_checked(resp, **limits)
    finally:
        resp.close()

    if digest and hashlib.sha1(raw).hexdigest().lower() != str(digest).strip().lower():
        raise MiCloudError("NOTE_ATTACHMENT_SHA1_MISMATCH", "笔记附件 SHA-1 校验失败", 502)

    if ensure_dest_dir is not None:
        ensure_dest_dir()
    target_logical = f"{dest_logical_dir.rstrip('/')}/{final_filename}"
    return write_structured_for_repair(
        sandbox,
        target_logical,
        raw,
        item_id=clean_id,
        repair_mode=repair_mode,
        cancel_event=cancel_event,
        before_commit_hook=before_commit_hook,
        path_allowed=path_allowed,
    )


def stage_verified_attachment(sandbox, dest_dir, filename, chunks, *, digest, ensure_dest_dir, cancel_event, path_allowed=None):
    """Verify into private external-pool staging before consuming any first-use directory check."""
    staging = sandbox.ensure_pool_staging_dir("micloudbackup/note-attachments")
    fd, name = tempfile.mkstemp(dir=staging, prefix="download-")
    tmp = Path(name)
    try:
        sha = hashlib.sha1()
        size = 0
        with os.fdopen(fd, "wb") as out:
            for block in chunks:
                if size % (4 * 1024 * 1024) == 0:
                    sandbox.assert_pool_space_available(len(block))
                if out.write(block) != len(block):
                    raise MiCloudError("STRUCTURED_WRITE_INCOMPLETE", "附件暂存文件写入不完整", 500)
                size += len(block)
                sha.update(block)
        actual = sha.hexdigest()
        if digest and actual != str(digest).strip().lower():
            raise MiCloudError("NOTE_ATTACHMENT_SHA1_MISMATCH", "笔记附件 SHA-1 校验失败", 502)
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        _, target = sandbox.normalize_logical_and_host_path(f"{dest_dir.rstrip('/')}/{filename}")
        if path_allowed is not None and not path_allowed(target):
            raise MiCloudError("TARGET_NAME_CONFLICT", "目标附件路径已被保留，未写入或认领。", 409)
        if ensure_dest_dir is not None:
            ensure_dest_dir()
        sandbox.ensure_host_dir(dest_dir, validate_new_segments=False)
        matched = False
        with open_regular_read(target, unsafe_error=MiCloudError("STRUCTURED_TARGET_UNSAFE", "附件目标不是普通文件", 409)) as opened:
            if opened is not None and opened[1].st_size == size:
                prior = hashlib.sha1()
                for block in iter(lambda: opened[0].read(65536), b""):
                    if cancel_event is not None and cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    prior.update(block)
                matched = prior.hexdigest() == actual
        if not matched:
            owners = sandbox.data_owner_ids()
            _apply_owner_mode(tmp, owners, is_dir=False)
            _publish_verified_file(tmp, target, owners, cancel_event, overwrite=False)
        return {"status": "skipped_duplicate" if matched else "downloaded", "path": target,
                "bytes": 0 if matched else size, "networkBytes": size, "fileSize": size,
                "sha1": actual, "diskSha1": actual, "fileName": target.name}
    finally:
        tmp.unlink(missing_ok=True)
