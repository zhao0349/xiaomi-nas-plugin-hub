"""Structured data (notes, contacts, SMS, call log) repair helpers for MiCloudBackup."""

from __future__ import annotations

import collections
import hashlib
import json
import posixpath
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudClient, MiCloudError
from calllog import list_calllogs, merge_calllog_records, render_calllog_csv
from contacts import download_contact_avatar, fetch_contact_phone_map
from drive import archive_drive_file_to_history
from gallery import (
    ItemDeletedOnCloudError,
    _file_sha1_cancellable,
)
from ledger import AccountLedger
from notes import (
    NOTE_DEFAULT_FOLDER_LABEL,
    PRIVATE_NOTE_FOLDER_ID,
    decrypt_note_entry,
    download_note_attachment,
    extract_note_attachments,
    fetch_note_detail,
    list_notes_and_folders,
    list_todos,
    render_note_markdown_with_source,
    render_todos_markdown,
)
from paths import drive_smb_name_key
from sms import (
    build_sms_conversation_markdowns,
    fetch_sms_threads_messages,
    list_locked_sms,
    list_sms_threads,
    merge_sms_records,
    render_sms_csv,
    sms_thread_fingerprint,
)
from structured_io import (
    assert_structured_json_within_limit,
    validate_existing_archive_payload,
    write_structured_for_repair,
)
from sync_common import _classify_note_folder
from task_rules import (
    STRUCTURED_TASK_TYPES,
    _is_strict_subpath,
    _smb_path_segments_key,
)


class StructuredRepairContext:
    """Batch-fetched caches and per-item repair dispatch for note/contact/sms/calllog tasks."""

    def __init__(self, runner: Any, task: dict[str, Any], ledger: AccountLedger) -> None:
        self._runner = runner
        self._service = runner._service
        self.task = task
        self.task_id = str(task["id"])
        self.task_type = str(task.get("taskType") or "gallery")
        self.ledger = ledger
        self.path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
        self.cached_note_folders: dict[str, str] | None = None
        self.note_detail_cache: dict[str, dict[str, Any]] = {}
        self.cached_todos: list[dict[str, Any]] | None = None
        self.cached_contact_bundle: tuple[bytes, bytes] | None = None
        self.archive_existing: list[dict[str, Any]] | None = None
        self.archive_candidate: list[dict[str, Any]] | None = None
        self.archive_candidate_bytes: bytes | None = None
        self.archive_committed: list[dict[str, Any]] | None = None
        self.archive_pmap: dict[str, str] = {}
        self.archive_error: MiCloudError | None = None
        self.archive_label, self.archive_key = (
            ("短信", "messages") if self.task_type == "sms" else ("通话记录", "records")
        )
        self.archive_name = (
            runner.archive_rel_path(ledger, self.task_id, self.task_type)
            if self.task_type in ("sms", "calllog")
            else None
        )
        self.archive_item_id = f"{self.task_type}:json"

    def prepare(
        self,
        *,
        client: MiCloudClient | None,
        gallery_keys: dict[int, str],
        actions: list[dict[str, str]],
        cancel_event: threading.Event,
        stats: dict[str, int],
        repair_needed: bool,
    ) -> None:
        task = self.task
        task_id = self.task_id
        task_type = self.task_type
        ledger = self.ledger
        if task_type in STRUCTURED_TASK_TYPES:
            for srow in ledger.iter_synced_items(task_id):
                siid = str(srow.get("itemId") or "")
                try:
                    slog, _ = self._service._sync_runner.resolve_synced_item_paths(task, srow)
                except SecurityBoundaryError:
                    continue
                if "/" not in slog:
                    continue
                sp_key = _smb_path_segments_key(slog.rsplit("/", 1)[0])
                sf_key = drive_smb_name_key(Path(slog).name)
                self.path_owners[(sp_key, sf_key)].add(siid)

        if task_type not in STRUCTURED_TASK_TYPES or client is None or not repair_needed:
            return

        target_dir = str(task["targetDir"]).rstrip("/")
        if task_type == "contact" and any(
            str(e.get("itemId") or "") in ("contact:vcf", "contact:json") for e in actions
        ):
            vcf_b, j_b, _, _ = self._service._sync_runner.fetch_validated_contact_bundle(client, cancel_event)
            self.cached_contact_bundle = (vcf_b, j_b)
        elif task_type in ("sms", "calllog"):
            master_action = next(
                (str(e.get("action") or "") for e in actions if str(e.get("itemId") or "") == self.archive_item_id),
                "",
            )
            repairing_master = master_action in ("redownload", "overwrite", "copy")
            archive_logical = f"{target_dir}/{self.archive_name}" if self.archive_name else None
            try:
                existing, _ = self._runner.read_archive_baseline(
                    ledger, task_id, task_type, self.archive_name, archive_logical
                )
                if existing is not None:
                    self.archive_existing = validate_existing_archive_payload(
                        existing, list_key=self.archive_key, logical_path=archive_logical,
                    )
                elif archive_logical is not None and self._service._sync_runner.has_prior_archive_evidence(
                    task_id, ledger, target_dir, task_type
                ):
                    self.archive_error = MiCloudError(
                        "STRUCTURED_ARCHIVE_MISSING",
                        f"本地{self.archive_label}主归档 {self.archive_name} 已缺失但仍存在历史备份记录或派生产物，已拒绝用纯云端数据覆盖其他导出文件；"
                        f"请先恢复或单独重建 {self.archive_name}",
                        409,
                    )
                    if not repairing_master:
                        raise self.archive_error
            except MiCloudError as exc:
                if (
                    exc.code not in ("STRUCTURED_ARCHIVE_CORRUPT", "REBUILD_COPY_CHANGED")
                    or master_action not in ("overwrite", "copy")
                ):
                    stats["failed"] += 1
                    raise
                self.archive_error = exc
            if bool(task.get(f"{task_type}LookupContacts", True)) and (
                repairing_master
                or any(
                    str(e.get("itemId") or "") == f"{task_type}:csv"
                    or (task_type == "sms" and str(e.get("itemId") or "").startswith("sms_conv:"))
                    for e in actions
                    if str(e.get("action") or "") in ("redownload", "overwrite", "copy")
                )
            ):
                self.archive_pmap = fetch_contact_phone_map(client, cancel_event=cancel_event)
            # Only pull new cloud rows when explicitly repairing the master JSON.
            if repairing_master:
                if task_type == "sms":
                    repair_threads: list[tuple[str, str | None]] = []
                    seen_rt: set[str] = set()
                    for th in self._service._op("list_sms_threads", list_sms_threads)(
                        client,
                        cancel_event=cancel_event,
                        retry_backoff_sec=self._service._retry_backoff_sec,
                    ):
                        tid = str(th.get("threadId") or th.get("id") or "").strip()
                        if tid and tid not in seen_rt:
                            seen_rt.add(tid)
                            repair_threads.append((tid, sms_thread_fingerprint(th)))
                    repair_workers = (
                        4 if (isinstance(client, MiCloudClient) and getattr(client, "_http_pool", None) is not None) else 1
                    )
                    inc = fetch_sms_threads_messages(
                        client,
                        repair_threads,
                        gallery_keys,
                        cancel_event=cancel_event,
                        max_workers=repair_workers,
                        retry_backoff_sec=self._service._retry_backoff_sec,
                    )
                    if bool(task.get("smsIncludeLocked", True)):
                        inc.extend(
                            list_locked_sms(
                                client,
                                gallery_keys,
                                cancel_event=cancel_event,
                                retry_backoff_sec=self._service._retry_backoff_sec,
                            )
                        )
                    self.archive_candidate = merge_sms_records(self.archive_existing or [], inc, self.archive_pmap)
                else:
                    inc = self._service._op("list_calllogs", list_calllogs)(
                        client, gallery_keys, cancel_event=cancel_event
                    )
                    self.archive_candidate = merge_calllog_records(
                        self.archive_existing or [], inc, self.archive_pmap
                    )
                self.archive_candidate_bytes = json.dumps(
                    {"count": len(self.archive_candidate), self.archive_key: self.archive_candidate},
                    ensure_ascii=False, indent=2,
                ).encode("utf-8")
                assert_structured_json_within_limit(self.archive_candidate_bytes, archive_logical)
        elif task_type == "note":
            if any(str(e.get("itemId") or "").startswith("note_md:") for e in actions):
                try:
                    _, self.cached_note_folders = self._service._op(
                        "list_notes_and_folders", list_notes_and_folders
                    )(client, cancel_event=cancel_event)
                except MiCloudError as exc:
                    if exc.code == "AUTH_EXPIRED":
                        raise
                    self.cached_note_folders = {"0": NOTE_DEFAULT_FOLDER_LABEL}
            if any(str(e.get("itemId") or "").startswith("todo:") for e in actions):
                self.cached_todos = self._service._op("list_todos", list_todos)(
                    client, gallery_keys, cancel_event=cancel_event
                )

    def repair_item(
        self,
        *,
        client: MiCloudClient,
        gallery_keys: dict[int, str],
        item_id: str,
        action: str,
        row: dict[str, Any],
        alb_id: str,
        fname: str,
        logical_path: str,
        host_path: Path,
        parent_logical: str,
        ensure_fn: Callable[[], None],
        disk_sha1_stored: str,
        struct_path_allowed: Callable[[Path], bool],
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        task = self.task
        task_id = self.task_id
        task_type = self.task_type
        ledger = self.ledger
        note_detail_cache = self.note_detail_cache
        cached_note_folders = self.cached_note_folders
        cached_todos = self.cached_todos
        cached_contact_bundle = self.cached_contact_bundle
        archive_item_id = self.archive_item_id
        archive_candidate = self.archive_candidate
        archive_candidate_bytes = self.archive_candidate_bytes
        archive_label = self.archive_label
        archive_error = self.archive_error
        archive_name = self.archive_name
        archive_committed = self.archive_committed
        archive_existing = self.archive_existing
        archive_pmap = self.archive_pmap
        _struct_path_allowed = struct_path_allowed
        if task_type == "note":
            # Item 3: Re-verify current cloud classification before repairing any note/attachment.
            if item_id.startswith(("note_att:", "note_md:", "note_json:")):
                nid_chk = item_id.split(":", 2)[1]
                detail_chk = note_detail_cache.get(nid_chk)
                if detail_chk is None:
                    detail_chk = self._service._op("fetch_note_detail", fetch_note_detail)(client, nid_chk)
                    note_detail_cache[nid_chk] = detail_chk
                _, detail_is_priv = _classify_note_folder(detail_chk)
                if detail_is_priv is None:
                    raise MiCloudError(
                        "NOTE_CLASSIFICATION_UNKNOWN",
                        "无法核验该笔记当前普通/私密归属，已拒绝写入原路径",
                        409,
                    )
                row_is_priv = alb_id == PRIVATE_NOTE_FOLDER_ID
                task_priv_on = bool(task.get("includePrivateNotes", False))
                task_priv_eff = str(task.get("privateEffectivePath") or "").rstrip("/") if task_priv_on else ""
                if detail_is_priv:
                    if not task_priv_on or not task_priv_eff:
                        raise MiCloudError(
                            "NOTE_SCOPE_CHANGED",
                            "该笔记在云端已移入私密分类，但当前任务未启用私密笔记备份，已拒绝写回原目录",
                            409,
                        )
                    if not row_is_priv or not _is_strict_subpath(logical_path, task_priv_eff):
                        raise MiCloudError(
                            "NOTE_SCOPE_CHANGED",
                            "该笔记在云端已移入私密分类，原普通路径已失效，请重新同步按新范围备份",
                            409,
                        )
                elif row_is_priv:
                    raise MiCloudError(
                        "NOTE_SCOPE_CHANGED",
                        "该笔记在云端已移出私密分类，原私密路径已失效，请重新同步按新范围备份",
                        409,
                    )
            if item_id.startswith("note_att:"):
                parts = item_id.split(":", 2)
                att_fid = parts[2] if len(parts) == 3 else ""
                res = download_note_attachment(
                    client,
                    file_id=att_fid,
                    mime_type=str(row.get("mimeType") or ""),
                    digest=str(row.get("sha1") or ""),
                    micloud_keys=gallery_keys,
                    sandbox=self._service.sandbox,
                    dest_dir=host_path.parent,
                    dest_logical_dir=parent_logical,
                    final_filename=fname,
                    ensure_dest_dir=ensure_fn,
                    speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                    cancel_event=cancel_event,
                    force_target_path=host_path,
                    repair_mode=action,
                    path_allowed=_struct_path_allowed,
                )
            elif item_id.startswith("todo:") and cached_todos is not None:
                data = (
                    json.dumps({"count": len(cached_todos), "todos": cached_todos}, ensure_ascii=False, indent=2).encode("utf-8")
                    if item_id == "todo:json"
                    else render_todos_markdown(cached_todos).encode("utf-8")
                )
                res = write_structured_for_repair(
                    self._service.sandbox,
                    logical_path,
                    data,
                    item_id=item_id,
                    repair_mode=action,
                    cancel_event=cancel_event,
                    path_allowed=_struct_path_allowed,
                )
            elif item_id.startswith(("note_md:", "note_json:")):
                nid = item_id.split(":", 1)[1]
                detail = note_detail_cache[nid]
                decrypted = decrypt_note_entry(detail, gallery_keys)
                source_md_sha1 = None
                if item_id.startswith("note_json:"):
                    data = json.dumps(decrypted, ensure_ascii=False, indent=2).encode("utf-8")
                else:
                    is_priv = alb_id == PRIVATE_NOTE_FOLDER_ID
                    current_fid, _ = _classify_note_folder(decrypted)
                    f_name = "私密笔记" if is_priv else ((cached_note_folders or {}).get(current_fid) or NOTE_DEFAULT_FOLDER_LABEL)
                    note_root = (task["privateEffectivePath"] if is_priv else task["targetDir"]).rstrip("/")
                    if not _is_strict_subpath(logical_path, note_root):
                        raise MiCloudError("NOTE_SCOPE_CHANGED", "笔记正文不在当前任务目录内，未更新。", 409)
                    att_map = {}
                    original_links = {}
                    for a in extract_note_attachments(decrypted):
                        fid = a["fileId"]
                        iid = f"note_att:{nid}:{fid}"
                        choice = ledger.get_rebuild_decision(task_id, iid)
                        if choice:
                            original_links[fid] = "attachments/" + choice["relPath"].rsplit("/", 1)[-1]
                            if choice["action"] == "keep_local":
                                continue
                        att_row = ledger.get_synced_item(task_id, iid)
                        if not att_row or (att_row["albumId"] == PRIVATE_NOTE_FOLDER_ID) != is_priv:
                            raise MiCloudError("NOTE_LINKS_PENDING", "笔记附件尚未就绪，未更新正文。", 409)
                        att_logical, att_host = self._service._sync_runner.resolve_synced_item_paths(task, att_row)
                        if (not _is_strict_subpath(att_logical, note_root) or att_host.is_symlink()
                                or not att_host.is_file() or not att_row["diskSha1"]
                                or _file_sha1_cancellable(att_host, cancel_event) != att_row["diskSha1"]
                                or (a["digest"] and a["digest"] != att_row["sha1"])):
                            raise MiCloudError("NOTE_LINKS_PENDING", "笔记附件未通过校验，未更新正文。", 409)
                        link = posixpath.relpath(att_logical, parent_logical)
                        canonical = "attachments/" + att_host.name
                        if link != canonical:
                            original_links.setdefault(fid, canonical)
                        att_map[fid] = link
                    data, source_md_sha1 = render_note_markdown_with_source(
                        decrypted, f_name, att_map, original_links, is_private=is_priv)
                refresh_guard = None
                mode = action
                if action == "refresh_links":
                    # Repairing one attachment is not consent to overwrite an edited Markdown.
                    def refresh_guard(path):
                        self._service._sync_runner.check_rebuild_copy(path, disk_sha1_stored, cancel_event)
                    refresh_guard(host_path)
                    mode = ("overwrite" if host_path.exists() and hashlib.sha1(data).hexdigest() != disk_sha1_stored
                            else "redownload")
                res = write_structured_for_repair(
                    self._service.sandbox,
                    logical_path,
                    data,
                    item_id=item_id,
                    repair_mode=mode,
                    cancel_event=cancel_event,
                    mtime_ms=int(row.get("dateTakenMs") or 0),
                    before_commit_hook=refresh_guard,
                    path_allowed=_struct_path_allowed,
                )
                if source_md_sha1:
                    res["sha1"] = source_md_sha1
            else:
                raise ItemDeletedOnCloudError("不支持的笔记修复项")
        elif task_type == "contact":
            if item_id.startswith("contact_avatar:"):
                av_fid = item_id.split(":", 1)[1]
                res = download_contact_avatar(
                    client,
                    file_id=av_fid,
                    sandbox=self._service.sandbox,
                    dest_logical_dir=parent_logical,
                    stem=Path(fname).stem,
                    cancel_event=cancel_event,
                    force_target_path=host_path,
                    repair_mode=action,
                    path_allowed=_struct_path_allowed,
                )
            elif cached_contact_bundle is not None and item_id in ("contact:vcf", "contact:json"):
                data = cached_contact_bundle[0] if item_id == "contact:vcf" else cached_contact_bundle[1]
                res = write_structured_for_repair(
                    self._service.sandbox,
                    logical_path,
                    data,
                    item_id=item_id,
                    repair_mode=action,
                    cancel_event=cancel_event,
                    path_allowed=_struct_path_allowed,
                )
            else:
                raise ItemDeletedOnCloudError("未找到可用的通讯录修复数据")
        elif task_type in ("sms", "calllog"):
            before_hook: Callable[[Path], None] | None = None
            if item_id == archive_item_id:
                if archive_candidate is None or archive_candidate_bytes is None:
                    raise MiCloudError("STRUCTURED_ARCHIVE_MISSING", f"未获取可用的{archive_label}主档修复数据", 500)
                if archive_error is not None and archive_error.code in ("STRUCTURED_ARCHIVE_CORRUPT", "REBUILD_COPY_CHANGED") and action == "overwrite":
                    def _archive_old_master(hp: Path, td: str = str(task["targetDir"]).rstrip("/")) -> None:
                        if hp.exists() and not hp.is_symlink() and hp.is_file():
                            archive_drive_file_to_history(
                                self._service.sandbox, td, hp, archive_name,
                                cancel_event=cancel_event, keep_source=True,
                            )
                    before_hook = _archive_old_master
                data = archive_candidate_bytes
            else:
                # Derived repairs only use committed master data or strictly
                # validated existing JSON, never an unpersisted cloud delta.
                source = archive_committed if archive_committed is not None else archive_existing
                if source is None:
                    raise archive_error or MiCloudError(
                        "STRUCTURED_ARCHIVE_MISSING", f"本地{archive_label}主归档不可用，已拒绝生成派生产物", 409,
                    )
                if item_id == f"{task_type}:csv":
                    render_csv = render_sms_csv if task_type == "sms" else render_calllog_csv
                    data = render_csv(source, archive_pmap)
                elif task_type == "sms" and item_id.startswith("sms_conv:"):
                    conv_key = item_id.split(":", 1)[1]
                    match = next((md for k, _, md in build_sms_conversation_markdowns(source, archive_pmap) if k == conv_key), None)
                    if match is None:
                        raise ItemDeletedOnCloudError("未在本地主归档中找到对应短信会话")
                    data = match.encode("utf-8")
                else:
                    raise ItemDeletedOnCloudError(f"不支持的{archive_label}修复项")
            res = write_structured_for_repair(
                self._service.sandbox,
                logical_path,
                data,
                item_id=item_id,
                repair_mode=action,
                cancel_event=cancel_event,
                before_commit_hook=before_hook,
                path_allowed=_struct_path_allowed,
            )
        return res
