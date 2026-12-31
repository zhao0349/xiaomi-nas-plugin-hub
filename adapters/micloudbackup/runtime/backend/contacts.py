"""Xiaomi Cloud Contacts (`i.mi.com/contact/h5`) read-only API client and snapshot helpers.

Supports:
  - Structured JSON sync via `GET /contacts/initdata?syncTag=0&syncIgnoreTag=0&limit=400`
  - Standard vCard 3.0 export via `GET /contacts/export`
  - Pure-stdlib vCard line-unfolding parser (fallback when initdata is unavailable)
  - Avatar download via `GET /file/full?type=ico&fileid=...`
  - Versioned snapshots with configurable retention (`0` = unlimited)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import quopri
import re
import stat as _stat
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any
from collections.abc import Callable

from auth import MiCloudClient, MiCloudError
from gallery import ItemDeletedOnCloudError, TaskCancelledError
from hub.security import DataPoolSandbox
from structured_io import (
    atomic_write_bytes_file,
    normalize_phone_keys,
    parse_optional_strict_bool,
    read_stream_bytes_checked,
    strip_encrypt_info,
    validate_image_bytes,
    write_structured_for_repair,
)

_SNAPSHOT_NAME_RE = re.compile(r"^contacts_(\d{8}_\d{6})(?:_(\d+))?\.(vcf|json)$")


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


def fetch_contacts_initdata(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    max_pages: int = 100,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch structured contacts & groups using official initial `syncTag=0&syncIgnoreTag=0`."""
    contacts_by_id: dict[str, dict[str, Any]] = {}
    groups_by_id: dict[str, dict[str, Any]] = {}
    sync_tag = "0"
    sync_ignore_tag = "0"
    seen_cursors: set[tuple[str, str]] = set()
    completed = False

    for _ in range(max(1, int(max_pages))):
        if cancel_event is not None and cancel_event.is_set():
            raise TaskCancelledError("任务已停止")
        qs = urllib.parse.urlencode(
            {
                "syncTag": sync_tag,
                "limit": "400",
                "syncIgnoreTag": sync_ignore_tag,
                "_dc": str(_millis()),
            }
        )
        st, payload = client.get_json(f"/contacts/initdata?{qs}")
        if st == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if not isinstance(payload, dict) or not payload:
            raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应为空或非有效 JSON", 502)
        code, data = _unwrap_payload(payload)
        if st != 200 or ("code" in payload and code != 0) or not isinstance(data, dict):
            raise MiCloudError("CONTACT_INITDATA_FAILED", f"拉取通讯录结构化数据失败（HTTP {st}, code={code}）", 502)
        if "code" in payload and not isinstance(payload.get("data"), dict):
            raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应缺少 data 对象", 502)

        if "content" not in data or not isinstance(data.get("content"), (dict, list)):
            raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应缺少有效 content 集合", 502)
        raw_content = data.get("content")
        if isinstance(raw_content, dict):
            for cid, item in raw_content.items():
                if not isinstance(item, dict) or not str(cid).strip():
                    raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效联系人记录", 502)
                if str(item.get("status") or "normal").lower() == "deleted":
                    contacts_by_id.pop(str(cid), None)
                    continue
                clean = strip_encrypt_info(dict(item))
                clean.setdefault("id", str(cid))
                contacts_by_id[str(cid)] = clean
        elif isinstance(raw_content, list):
            for item in raw_content:
                if not isinstance(item, dict):
                    raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效联系人记录", 502)
                raw_id = item.get("id")
                if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                    raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效联系人 ID", 502)
                cid = str(raw_id).strip()
                if not cid:
                    raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效联系人 ID", 502)
                if str(item.get("status") or "normal").lower() == "deleted":
                    contacts_by_id.pop(cid, None)
                    continue
                contacts_by_id[cid] = strip_encrypt_info(dict(item))

        raw_groups = data.get("group")
        if raw_groups is None or raw_groups == [] or raw_groups == {}:
            raw_groups = data.get("groups")
        if raw_groups is None or raw_groups == {}:
            raw_groups = []
        if isinstance(raw_groups, dict):
            group_entries = raw_groups.items()
        elif isinstance(raw_groups, list):
            group_entries = ((None, grp) for grp in raw_groups)
        else:
            raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效分组集合", 502)
        for map_gid, grp in group_entries:
            if not isinstance(grp, dict):
                raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效分组记录", 502)
            raw_gid = map_gid if map_gid is not None else grp.get("id")
            if isinstance(raw_gid, bool) or not isinstance(raw_gid, (str, int)):
                raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效分组 ID", 502)
            gid = str(raw_gid).strip()
            if not gid:
                raise MiCloudError("CONTACT_INITDATA_FAILED", "通讯录结构化响应含无效分组 ID", 502)
            if str(grp.get("status") or "normal").lower() == "deleted":
                groups_by_id.pop(gid, None)
                continue
            clean_group = strip_encrypt_info(dict(grp))
            clean_group.setdefault("id", gid)
            groups_by_id[gid] = clean_group

        lp = parse_optional_strict_bool(data.get("lastPage"), field_name="通讯录 lastPage")
        hm = parse_optional_strict_bool(data.get("hasMore"), field_name="通讯录 hasMore")
        if lp is None and hm is None:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录结构化响应缺少明确分页结束标志", 502)
        if lp is not None and hm is not None and lp == hm:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录结构化响应分页标志相互矛盾", 502)
        last_page = lp if lp is not None else (not hm)
        if last_page:
            completed = True
            break
        next_tag = str(data.get("syncTag") or sync_tag)
        next_ignore = str(data.get("syncIgnoreTag") or sync_ignore_tag)
        cursor_pair = (next_tag, next_ignore)
        if cursor_pair == (sync_tag, sync_ignore_tag) or cursor_pair in seen_cursors:
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录分页游标停滞或循环，未到达末页", 502)
        seen_cursors.add((sync_tag, sync_ignore_tag))
        sync_tag, sync_ignore_tag = cursor_pair

    if not completed:
        raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录分页超过上限，未完整拉取", 502)
    return list(contacts_by_id.values()), list(groups_by_id.values())


def fetch_contacts_vcard(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Download standard vCard 3.0 bytes from `GET /contacts/export`."""
    try:
        resp = client.open_session_stream("/contacts/export", timeout=60.0, referer_path="/contact/h5")
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
        raise MiCloudError("CONTACT_EXPORT_FAILED", f"导出通讯录 vCard 失败：{exc}", 502) from exc
    try:
        status = int(getattr(resp, "status", 200))
        if status == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if status < 200 or status >= 300:
            raise MiCloudError("CONTACT_EXPORT_FAILED", f"导出通讯录 vCard 失败（HTTP {status}）", 502)
        return read_stream_bytes_checked(
            resp,
            max_bytes=32 * 1024 * 1024,
            cancel_event=cancel_event,
            too_large_code="CONTACT_EXPORT_TOO_LARGE",
            too_large_msg="通讯录导出文件超过 32 MiB 上限",
            incomplete_code="CONTACT_EXPORT_INCOMPLETE",
            incomplete_msg="通讯录 vCard 传输被截断或不完整，已拒绝覆盖本地备份",
        )
    finally:
        resp.close()


_VCARD_UNESCAPE_RE = re.compile(r"\\([nN,;\\])")
_VCARD_GROUP_PREFIX_RE = re.compile(r"^[^.]+\.")


def _unfold_vcard_lines(text: str) -> list[str]:
    raw_lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for line in raw_lines:
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        elif (
            out
            and ":" in out[-1]
            and "QUOTED-PRINTABLE" in out[-1].split(":", 1)[0].upper()
            and out[-1].endswith("=")
            and not line.strip().upper().startswith(("END:VCARD", "BEGIN:VCARD"))
        ):
            out[-1] = out[-1][:-1] + line
        else:
            out.append(line)
    return out


def _unescape_vcard_val(val: str) -> str:
    return _VCARD_UNESCAPE_RE.sub(
        lambda m: "\n" if m.group(1) in ("n", "N") else m.group(1),
        val,
    )


def _split_unescaped_semicolons(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            buf.append(ch)
            escaped = True
        elif ch == ";":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    parts.append("".join(buf))
    return parts


def _decode_vcard_raw_value(val_part: str, encoding: str, charset: str) -> str:
    enc = encoding.upper()
    cs = charset.strip() or "utf-8"
    if enc == "QUOTED-PRINTABLE":
        try:
            encoded_src = val_part.encode(cs, errors="ignore")
        except LookupError:
            encoded_src = val_part.encode("utf-8", errors="ignore")
        raw_bytes = quopri.decodestring(encoded_src)
        try:
            return raw_bytes.decode(cs, errors="replace")
        except LookupError:
            return raw_bytes.decode("utf-8", errors="replace")
    if enc in ("BASE64", "B"):
        try:
            raw_bytes = base64.b64decode(re.sub(r"\s+", "", val_part))
            return raw_bytes.decode(cs, errors="replace")
        except Exception:
            return val_part
    return val_part


def validate_vcard_export(vcf_bytes: bytes, *, allow_empty: bool = False) -> list[dict[str, Any]]:
    """Validate that exported bytes are well-formed vCard data (never HTML/error/truncated)."""
    if not isinstance(vcf_bytes, (bytes, bytearray)):
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 响应格式无效，已拒绝覆盖本地备份", 502)
    raw = bytes(vcf_bytes)
    if b"\x00" in raw:
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 内容包含非法二进制字节，已拒绝覆盖本地备份", 502)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    if not raw.strip():
        if allow_empty:
            return []
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录导出为空且未经结构化接口确认，已拒绝覆盖本地备份", 502)
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard UTF-8 编码异常，已拒绝覆盖本地备份", 502) from exc

    lines = _unfold_vcard_lines(text)
    in_card = False
    card_count = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        upper = stripped.upper()
        if upper == "BEGIN:VCARD":
            if in_card:
                raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 卡片边界异常（嵌套 BEGIN），已拒绝覆盖本地备份", 502)
            in_card = True
            continue
        if upper == "END:VCARD":
            if not in_card:
                raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 卡片边界异常（缺少 BEGIN），已拒绝覆盖本地备份", 502)
            in_card = False
            card_count += 1
            continue
        if not in_card:
            raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录导出返回了非 vCard 内容（可能为错误页或维护页），已拒绝覆盖本地备份", 502)
    if in_card:
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 导出被截断（缺少 END:VCARD），已拒绝覆盖本地备份", 502)
    if card_count == 0:
        if allow_empty:
            return []
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录导出未包含有效联系人卡片，已拒绝覆盖本地备份", 502)
    parsed = parse_vcard_contacts(raw)
    if len(parsed) != card_count:
        raise MiCloudError("CONTACT_VCARD_INVALID", "通讯录 vCard 卡片解析计数不一致，已拒绝覆盖本地备份", 502)
    return parsed


def parse_vcard_contacts(vcf_bytes: bytes) -> list[dict[str, Any]]:
    """Parse standard vCard 2.1/3.0 entries into structured contact dicts."""
    raw = bytes(vcf_bytes)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    text = raw.decode("utf-8", errors="replace")
    lines = _unfold_vcard_lines(text)
    contacts: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    idx = 0
    for line in lines:
        upper = line.strip().upper()
        if upper == "BEGIN:VCARD":
            idx += 1
            cur = {
                "id": f"vcard_{idx}",
                "displayName": "",
                "phoneNumbers": [],
                "emails": [],
                "organizations": [],
                "note": "",
            }
            continue
        if upper == "END:VCARD":
            if cur is not None:
                if not cur["displayName"] and cur["phoneNumbers"]:
                    cur["displayName"] = cur["phoneNumbers"][0]["value"]
                contacts.append(cur)
                cur = None
            continue
        if cur is None or ":" not in line:
            continue
        key_part, val_part = line.split(":", 1)
        key_tokens = [t.strip() for t in key_part.split(";") if t.strip()]
        if not key_tokens:
            continue
        prop = _VCARD_GROUP_PREFIX_RE.sub("", key_tokens[0]).upper()
        types: list[str] = []
        encoding = ""
        charset = "utf-8"
        for tok in key_tokens[1:]:
            if "=" in tok:
                k, v = tok.split("=", 1)
                ku = k.strip().upper()
                vu = v.strip()
                if ku == "TYPE":
                    for item in vu.split(","):
                        clean_t = item.strip().upper()
                        if clean_t:
                            types.append(clean_t)
                elif ku == "ENCODING":
                    encoding = vu.upper()
                elif ku == "CHARSET":
                    charset = vu
            else:
                tu = tok.upper()
                if tu in ("QUOTED-PRINTABLE", "BASE64", "B"):
                    encoding = tu
                else:
                    types.append(tu)
        ptype = ",".join(dict.fromkeys(types)) or "OTHER"
        decoded_raw = _decode_vcard_raw_value(val_part.strip(), encoding, charset)

        if prop == "FN":
            val = _unescape_vcard_val(decoded_raw)
            if val:
                cur["displayName"] = val
        elif prop == "N" and not cur["displayName"]:
            parts = [_unescape_vcard_val(p).strip() for p in _split_unescaped_semicolons(decoded_raw)]
            non_empty = [p for p in parts if p]
            if non_empty:
                cur["displayName"] = " ".join(non_empty[:2])
        elif prop == "UID":
            val = _unescape_vcard_val(decoded_raw)
            if val:
                cur["id"] = val
        elif prop == "TEL":
            val = _unescape_vcard_val(decoded_raw)
            if val:
                cur["phoneNumbers"].append({"value": val, "type": ptype})
        elif prop == "EMAIL":
            val = _unescape_vcard_val(decoded_raw)
            if val:
                cur["emails"].append({"value": val, "type": ptype})
        elif prop == "ORG":
            parts = [_unescape_vcard_val(p).strip() for p in _split_unescaped_semicolons(decoded_raw)]
            non_empty = [p for p in parts if p]
            if non_empty:
                cur["organizations"].append({"value": " / ".join(non_empty)})
        elif prop == "NOTE":
            val = _unescape_vcard_val(decoded_raw)
            if val:
                cur["note"] = val
    return contacts


def build_phone_name_map(contacts: list[dict[str, Any]]) -> dict[str, str]:
    """Build normalized phone-number -> displayName lookup map from structured contacts."""
    phone_map: dict[str, str] = {}
    for item in contacts:
        if not isinstance(item, dict):
            continue
        content = item.get("content") if isinstance(item.get("content"), dict) else item
        name = str(
            content.get("displayName")
            or content.get("name")
            or ""
        ).strip()
        if not name:
            names = content.get("names")
            if isinstance(names, list) and names and isinstance(names[0], dict):
                name = str(names[0].get("displayName") or "").strip()
        if not name:
            continue
        phones = content.get("phoneNumbers") or content.get("phones") or []
        if not isinstance(phones, list):
            continue
        for p in phones:
            raw_num = str(p.get("value") or p.get("number") or "") if isinstance(p, dict) else str(p or "")
            for key in normalize_phone_keys(raw_num):
                phone_map.setdefault(key, name)
    return phone_map


def extract_contact_avatars(contacts: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Extract `(contactId, fileId)` avatar entries from initdata contacts."""
    avatars: list[dict[str, str]] = []
    seen_fids: set[str] = set()
    for item in contacts:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id") or "contact").strip()
        content = item.get("content") if isinstance(item.get("content"), dict) else item
        photos = content.get("photo") or content.get("photos") or content.get("images") or []
        if not isinstance(photos, list):
            continue
        chosen_fid = ""
        for p in photos:
            if isinstance(p, dict) and str(p.get("type") or "").lower() == "photo" and p.get("value"):
                chosen_fid = str(p["value"]).strip()
                break
        if not chosen_fid:
            for p in photos:
                if isinstance(p, dict) and p.get("value"):
                    chosen_fid = str(p["value"]).strip()
                    break
        if chosen_fid and chosen_fid not in seen_fids:
            seen_fids.add(chosen_fid)
            avatars.append({"contactId": cid, "fileId": chosen_fid})
    return avatars


def fetch_contact_phone_map(
    client: MiCloudClient,
    *,
    cancel_event: threading.Event | None = None,
    strict: bool = False,
) -> dict[str, str]:
    """Fail-open helper returning `{normalized_phone: name}` for SMS/CallLog exports."""
    if strict:
        contacts, _ = fetch_contacts_initdata(client, cancel_event=cancel_event)
        return build_phone_name_map(contacts)

    try:
        contacts, _ = fetch_contacts_initdata(client, cancel_event=cancel_event, max_pages=30)
        if contacts:
            return build_phone_name_map(contacts)
    except TaskCancelledError:
        raise
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
    except Exception:
        pass

    try:
        vcf = fetch_contacts_vcard(client, cancel_event=cancel_event)
        if vcf:
            return build_phone_name_map(validate_vcard_export(vcf, allow_empty=False))
    except TaskCancelledError:
        raise
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
    except Exception:
        pass
    return {}


def download_contact_avatar(
    client: MiCloudClient,
    *,
    file_id: str,
    sandbox: DataPoolSandbox,
    dest_logical_dir: str,
    stem: str,
    cancel_event: threading.Event | None = None,
    force_target_path: Path | None = None,
    repair_mode: str | None = None,
    path_allowed: Callable[[Path], bool] | None = None,
    before_commit_hook: Callable[[Path], None] | None = None,
    managed_disk_sha1: str | None = None,
) -> dict[str, Any]:
    """Download one contact avatar via `GET /file/full?type=ico&fileid=...`."""
    clean_id = str(file_id or "").strip()
    if not clean_id:
        raise ItemDeletedOnCloudError("联系人头像 ID 为空")
    qs = urllib.parse.urlencode({"type": "ico", "fileid": clean_id})
    try:
        resp = client.open_session_stream(f"/file/full?{qs}", timeout=45.0, referer_path="/contact/h5")
    except MiCloudError as exc:
        if exc.code == "AUTH_EXPIRED":
            raise
        if exc.code == "HTTP_NOT_FOUND":
            raise ItemDeletedOnCloudError("联系人头像在云端已不存在") from exc
        raise MiCloudError("CONTACT_AVATAR_FAILED", f"下载联系人头像失败：{exc}", 502) from exc
    try:
        status = int(getattr(resp, "status", 200))
        if status == 401:
            raise MiCloudError("AUTH_EXPIRED", "小米账号登录凭据已失效，请重新登录", 401)
        if status == 404:
            raise ItemDeletedOnCloudError("联系人头像在云端已不存在")
        if status < 200 or status >= 300:
            raise MiCloudError("CONTACT_AVATAR_FAILED", f"下载联系人头像失败（HTTP {status}）", 502)
        raw = read_stream_bytes_checked(
            resp,
            max_bytes=16 * 1024 * 1024,
            cancel_event=cancel_event,
            too_large_code="CONTACT_AVATAR_TOO_LARGE",
            too_large_msg="联系人头像超过 16 MiB 上限",
            incomplete_code="CONTACT_AVATAR_INCOMPLETE",
            incomplete_msg="联系人头像下载被截断或不完整，已拒绝覆盖本地文件",
        )
    finally:
        resp.close()

    if not raw:
        raise ItemDeletedOnCloudError("联系人头像内容为空")
    ext = validate_image_bytes(raw)
    filename = force_target_path.name if force_target_path is not None else f"{stem}{ext}"
    target_logical = f"{dest_logical_dir.rstrip('/')}/{filename}"
    if repair_mode in ("redownload", "overwrite", "copy"):
        if (repair_mode == "overwrite" and before_commit_hook and force_target_path is not None
                and managed_disk_sha1 == hashlib.sha1(raw).hexdigest()):
            # Unchanged cloud bytes do not justify rewriting (or adopting) an edited local avatar.
            before_commit_hook(force_target_path)
            repair_mode = "redownload"
        return write_structured_for_repair(
            sandbox,
            target_logical,
            raw,
            item_id=file_id,
            repair_mode=repair_mode,
            cancel_event=cancel_event,
            before_commit_hook=before_commit_hook,
            path_allowed=path_allowed,
        )
    raw_sha1 = hashlib.sha1(raw).hexdigest()
    chosen_logical = target_logical
    chosen_name = filename
    _, target_host = sandbox.normalize_logical_and_host_path(chosen_logical)
    if path_allowed is not None:
        counter = 0
        while True:
            cand_name = filename if counter == 0 else f"{Path(filename).stem}_{counter}{Path(filename).suffix}"
            cand_logical = f"{dest_logical_dir.rstrip('/')}/{cand_name}"
            _, cand_host = sandbox.normalize_logical_and_host_path(cand_logical)
            if path_allowed(cand_host):
                if cand_host.exists() and not cand_host.is_symlink() and cand_host.is_file():
                    try:
                        if hashlib.sha1(cand_host.read_bytes()).hexdigest() == raw_sha1:
                            return {
                                "status": "skipped_duplicate",
                                "path": cand_host,
                                "bytes": 0,
                                "fileSize": len(raw),
                                "sha1": raw_sha1,
                                "diskSha1": raw_sha1,
                                "fileName": cand_host.name,
                            }
                    except OSError:
                        pass
                chosen_logical = cand_logical
                chosen_name = cand_name
                target_host = cand_host
                break
            counter += 1
            if counter > 1000:
                raise MiCloudError("CONTACT_AVATAR_CONFLICT", "联系人头像文件名冲突过多", 409)
    elif target_host.exists() and not target_host.is_symlink() and target_host.is_file():
        try:
            if hashlib.sha1(target_host.read_bytes()).hexdigest() == raw_sha1:
                return {
                    "status": "skipped_duplicate",
                    "path": target_host,
                    "bytes": 0,
                    "fileSize": len(raw),
                    "sha1": raw_sha1,
                    "diskSha1": raw_sha1,
                    "fileName": target_host.name,
                }
        except OSError:
            pass
    _ = chosen_name
    written_path, size, sha = atomic_write_bytes_file(
        sandbox,
        chosen_logical,
        raw,
        cancel_event=cancel_event,
        overwrite=True,
    )
    return {
        "status": "downloaded",
        "path": written_path,
        "bytes": size,
        "fileSize": size,
        "sha1": sha,
        "diskSha1": sha,
        "fileName": written_path.name,
    }


def _is_valid_snapshot_pair(vcf_path: Path, json_path: Path) -> bool:
    try:
        j_obj = json.loads(json_path.read_bytes().decode("utf-8"))
        if not isinstance(j_obj, dict) or not isinstance(j_obj.get("contacts"), list):
            return False
        vcf_bytes = vcf_path.read_bytes()
        validate_vcard_export(vcf_bytes, allow_empty=(len(j_obj["contacts"]) == 0))
        return True
    except (OSError, UnicodeDecodeError, ValueError, MiCloudError):
        return False


def inspect_contact_snapshots(
    snapshots_dir: Path, *, exclude: Callable[[Path], bool] | None = None,
) -> tuple[
    list[tuple[tuple[str, int], Path, Path]],
    list[tuple[tuple[str, int], dict[str, Path]]],
]:
    """Return `(complete_valid_groups, incomplete_or_invalid_groups)` sorted ascending by `(ts, seq)`."""
    if snapshots_dir.is_symlink() or not snapshots_dir.is_dir():
        return [], []
    groups: dict[tuple[str, int], dict[str, Path]] = {}
    try:
        entries = list(os.scandir(snapshots_dir))
    except OSError:
        return [], []
    for entry in entries:
        m = _SNAPSHOT_NAME_RE.match(entry.name)
        if not m:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if _stat.S_ISLNK(st.st_mode) or not _stat.S_ISREG(st.st_mode):
                continue
        except OSError:
            continue
        group_key = (m.group(1), int(m.group(2) or 0))
        groups.setdefault(group_key, {})[m.group(3)] = Path(entry.path)

    complete: list[tuple[tuple[str, int], Path, Path]] = []
    incomplete: list[tuple[tuple[str, int], dict[str, Path]]] = []
    for key in sorted(groups.keys()):
        pair = groups[key]
        if exclude and any(exclude(p) for p in pair.values()):
            continue  # Never read or prune retained foreign files, even with snapshot-shaped names.
        vcf_p = pair.get("vcf")
        json_p = pair.get("json")
        if vcf_p is not None and json_p is not None and _is_valid_snapshot_pair(vcf_p, json_p):
            complete.append((key, vcf_p, json_p))
        else:
            incomplete.append((key, pair))
    return complete, incomplete


def prune_contact_snapshots(snapshots_dir: Path, retention: int, *, preserve: Callable[[Path], bool] | None = None) -> int:
    """Keep at most `retention` complete valid snapshot pairs (`0` means unlimited)."""
    keep = int(retention or 0)
    if keep <= 0:
        return 0
    complete, incomplete = inspect_contact_snapshots(snapshots_dir, exclude=preserve)
    if len(complete) <= keep:
        return 0
    to_remove_complete = complete[: len(complete) - keep]
    oldest_kept_key = complete[len(complete) - keep][0]
    removed = 0
    for _, vcf_p, json_p in to_remove_complete:
        for p in (vcf_p, json_p):
            try:
                p.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
    for key, pair in incomplete:
        if key < oldest_kept_key:
            for p in pair.values():
                try:
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    continue
    return removed
