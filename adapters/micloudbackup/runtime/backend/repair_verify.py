"""Verification, archive baseline tracking, and repair workflows for MiCloudBackup."""

from __future__ import annotations

import bisect
import collections
import hashlib
import json
import os
import posixpath
import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudClient, MiCloudError
from calllog import list_calllogs, merge_calllog_records, render_calllog_csv
from contacts import download_contact_avatar, fetch_contact_phone_map
from drive import (
    DRIVE_ROOT_FOLDER_ID,
    EMPTY_SHA1,
    archive_drive_file_to_history,
    check_drive_item_exists_on_cloud,
    download_drive_file,
    drive_node_definitely_unavailable,
    drive_parent_id,
)
from hub.services.xiaomi_e2ee import E2eeError
from gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _file_sha1_cancellable,
    check_item_exists_on_cloud,
    download_and_decrypt_item,
    purge_staging_parts,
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
    list_private_notes,
    list_todos,
    render_note_markdown_with_source,
    render_todos_markdown,
)
from paths import (
    RECORDER_CATEGORY_LABELS,
    VALID_RECORDER_CATEGORIES,
    drive_smb_name_key,
    sanitize_album_dir_name,
    validate_private_album_target,
)
from rebuild import valid_sha1
from rebuild_media import repair_sidecar_payload
from recorder import (
    check_recorder_item_exists_on_cloud,
    download_and_decrypt_recording,
    list_recordings,
)
from sms import (
    build_sms_conversation_markdowns,
    fetch_sms_threads_messages,
    list_locked_sms,
    list_sms_threads,
    list_thread_messages,
    merge_sms_records,
    render_sms_csv,
    sms_thread_fingerprint,
)
from structured_io import (
    assert_structured_json_within_limit,
    open_regular_read,
    read_existing_json_file,
    validate_existing_archive_payload,
    write_structured_for_repair,
)
from sync_runner import (
    _DrivePathClaims,
    _classify_note_folder,
    _compute_progress_percent,
    _drive_rel_key,
    _drive_segment_map,
    _infer_media_type,
    _shared_drive_paths,
    classify_item_exception,
)
from task_store import (
    STRUCTURED_TASK_TYPES,
    _is_strict_subpath,
    _now_ts,
    _smb_path_segments_key,
)

VALID_VERIFY_MODES = ("quick", "deep")
VALID_REPAIR_ACTIONS = ("redownload", "overwrite", "copy", "forget")
SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES = 64 * 1024
SUSPECTED_CORRUPT_RATIO = 0.5
MAX_VERIFY_REPORT_ITEMS = 2000
MAX_REPAIR_ACTIONS = 2000
MAX_VERIFY_CLOUD_PROBES = 50


def _recompute_verify_counts(
    report: dict[str, Any],
    items: list[dict[str, Any]],
    *,
    resolved_items: list[dict[str, Any]] | None = None,
    pruned_items: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    resolved = list(resolved_items or [])
    pruned = list(pruned_items or [])
    total_checked = max(0, int(report.get("totalChecked") or 0) - len(pruned))
    pruned_deleted = int(report.get("prunedDeletedCount") or 0) + len(pruned)
    updated = dict(report)
    updated["items"] = items
    updated["totalChecked"] = total_checked
    updated["prunedDeletedCount"] = pruned_deleted
    if report.get("truncated"):
        removed_all = resolved + pruned
        rem_missing = sum(1 for it in removed_all if it.get("status") == "missing")
        rem_mismatch = sum(1 for it in removed_all if it.get("status") in ("size_mismatch", "sha1_mismatch"))
        rem_suspected = sum(1 for it in removed_all if it.get("suspectedCorrupted"))
        rem_unreadable = sum(1 for it in removed_all if it.get("status") == "unreadable")
        missing = max(0, int(report.get("missingCount") or 0) - rem_missing)
        mismatch = max(0, int(report.get("mismatchCount") or 0) - rem_mismatch)
        suspected = max(0, int(report.get("suspectedCorruptedCount") or 0) - rem_suspected)
        unreadable = max(0, int(report.get("unreadableCount") or 0) - rem_unreadable)
        ok_count = int(report.get("okCount") or 0) + len(resolved)
        if total_checked > 0:
            ok_count = min(total_checked, ok_count)
        else:
            ok_count = 0
    else:
        missing = sum(1 for it in items if it.get("status") == "missing")
        mismatch = sum(1 for it in items if it.get("status") in ("size_mismatch", "sha1_mismatch"))
        suspected = sum(1 for it in items if it.get("suspectedCorrupted"))
        unreadable = sum(1 for it in items if it.get("status") == "unreadable")
        ok_count = max(0, total_checked - missing - mismatch - unreadable)
    updated["missingCount"] = missing
    updated["mismatchCount"] = mismatch
    updated["suspectedCorruptedCount"] = suspected
    updated["unreadableCount"] = unreadable
    updated["okCount"] = ok_count
    return updated



class RepairVerifyRunner:
    """Collaborator owning local archive verification, baseline inspection, and repair."""

    def __init__(self, service: Any) -> None:
        self._service = service

    def reserve_repair_root_locked(self, *, task_id: str, logical_root: str) -> None:
        """Keep a repair's actual destination reserved until its job finishes."""
        root_logical, _ = self._service.sandbox.normalize_logical_and_host_path(logical_root)
        conflict = self._service._task_store.find_cross_type_dir_conflict_locked(
            task_id=task_id, task_type="", target_dir=root_logical, private_eff="",
        )
        if conflict is not None:
            raise MiCloudError(
                "TASK_DIR_CONFLICT",
                f"历史备份路径已被任务「{conflict.get('name') or conflict.get('id')}」占用，已拒绝补拉覆盖（请先拆分冲突目录）",
                409,
            )
        # save_task and cleanup take self._service._lock before the queue lock. Hold the
        # same locks across validation and registration so no task can acquire
        # a historical destination before the in-flight repair publishes there.
        with self._service._queue_cond:
            active = self._service._active_job
            if active is None or str(active.get("taskId") or "") != task_id:
                return
            roots = tuple(active.get("activeRoots") or ())
            if any(
                not self._service._task_store.logical_paths_differ(root, root_logical)
                or _is_strict_subpath(root_logical, root)
                for root in roots
            ):
                return
            active["activeRoots"] = (*roots, root_logical)

    @staticmethod
    def archive_rel_path(ledger, task_id, kind):
        # Never read a retained original as the baseline for a generated master archive.
        name = f"{kind}_archive.json"
        choice = ledger.get_rebuild_decision(task_id, f"{kind}:json")
        if choice and choice["action"] == "pending_conflict":
            return None
        if choice and choice["action"] == "keep_both":
            name = choice["actualPath"]
        if ledger.is_rebuild_path_retained(task_id, name, item_id=f"{kind}:json"):
            return None
        return name

    @staticmethod
    def managed_structured_sha1(ledger, task_id, item_id, rel, choice):
        """None means unmanaged; an empty digest is a claimed copy without evidence."""
        if not choice and not ledger.get_rebuild_committed(task_id):
            return None
        row = ledger.get_synced_item(task_id, item_id)
        if row and row["relPath"] == rel:
            return row["diskSha1"] or ""
        if choice and not row and item_id in ("sms:json", "calllog:json"):
            return choice["cloudSha1"]  # survives an explicit forget of a managed master copy
        return "" if choice else None

    def read_archive_baseline(self, ledger, task_id, kind, rel, logical, *, sync_stats=None):
        """Check the exact bytes we parsed, before they can contribute records to an export."""
        if rel is None:
            return None, None
        h = hashlib.sha1()
        raw = read_existing_json_file(self._service.sandbox, logical, digest_update=h.update)
        if raw is None:
            return None, None
        item_id = f"{kind}:json"
        digest = h.hexdigest()
        choice = ledger.get_rebuild_decision(task_id, item_id)
        expected = self.managed_structured_sha1(ledger, task_id, item_id, rel, choice)
        if expected is not None and digest != expected:
            message = f"本地主归档 {rel} 与上次确认的内容不符，未用于生成导出。请先校验并修复主归档。"
            if sync_stats is not None:
                ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=kind, is_shared=False,
                    file_name=Path(rel).name, error_code="REBUILD_COPY_CHANGED", error_message=message, attempts=0, item_json="{}")
                sync_stats["failed"] += 1
            raise MiCloudError("REBUILD_COPY_CHANGED", message, 409)
        return raw, digest

    @staticmethod
    def mark_stale_archive_exports(ledger, task, kind, records, phone_map):
        # Repair permission is per file. Surface outdated siblings without writing them.
        tid = task["id"]
        rows = {r["itemId"]: r for r in ledger.iter_synced_items(tid)}
        candidates = {}
        csv_id = f"{kind}:csv"
        if csv_id in rows and task.get(f"{kind}ExportCsv", True):
            render = render_sms_csv if kind == "sms" else render_calllog_csv
            candidates[csv_id] = hashlib.sha1(render(records, phone_map)).hexdigest()
        if kind == "sms" and task.get("smsExportMarkdown", True) and any(i.startswith("sms_conv:") for i in rows):
            for k, _, md in build_sms_conversation_markdowns(records, phone_map):
                candidates["sms_conv:" + k] = hashlib.sha1(md.encode("utf-8")).hexdigest()
        pending = ledger.list_failed_item_ids(tid, error_code="ARCHIVE_EXPORT_STALE")
        count = 0
        for item_id, digest in candidates.items():
            row = rows.get(item_id)
            if row is None or ledger.is_rebuild_path_retained(tid, row["relPath"], item_id=item_id):
                continue
            if digest != row["diskSha1"]:
                ledger.record_failed_item(task_id=tid, item_id=item_id, album_id=kind, is_shared=False,
                    file_name=row["fileName"], error_code="ARCHIVE_EXPORT_STALE",
                    error_message="主归档已恢复，该导出仍是旧版本。请运行普通同步或单独补拉。", attempts=0, item_json="{}")
                count += 1
            elif item_id in pending:
                ledger.remove_failed_item(tid, item_id)
        return count

    def run_verify_body(
        self,
        *,
        task: dict[str, Any],
        ledger: AccountLedger,
        verify_mode: str,
        cancel_event: threading.Event,
        stats: dict[str, int],
        client_getter: Callable[[], MiCloudClient] | None = None,
        account_auth_expired: bool = False,
        on_auth_expired: Callable[[str], None] | None = None,
        max_cloud_probes: int = MAX_VERIFY_CLOUD_PROBES,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        rows = ledger.iter_synced_items(task_id)
        if task.get("xmpSidecar") or task.get("metadataSidecar"):
            rows.extend(ledger.iter_rebuild_sidecars(task_id))
        total = len(rows)
        self._service._update_progress(
            phase="verifying",
            currentFile="",
            processed=0,
            totalItems=total,
            percent=0.0 if total > 0 else 100.0,
        )
        ok_count = 0
        missing_count = 0
        mismatch_count = 0
        suspected_count = 0
        unreadable_count = 0
        issues: list[dict[str, Any]] = []
        pruned_deleted_ids: list[str] = []
        missing_probe_rows: list[dict[str, Any]] = []
        truncated = False

        def _append_issue(entry: dict[str, Any]) -> None:
            nonlocal truncated
            if len(issues) < MAX_VERIFY_REPORT_ITEMS:
                issues.append(entry)
            else:
                truncated = True

        stale_exports = (ledger.list_failed_item_ids(task_id, error_code="ARCHIVE_EXPORT_STALE")
                         if task.get("taskType") in ("sms", "calllog") else set())

        for idx, row in enumerate(rows):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            fname = str(row.get("fileName") or "")
            rel_path = str(row.get("relPath") or "")
            expected_size = int(row.get("sizeBytes") or 0)
            expected_sha1 = str(row.get("diskSha1") or row.get("sha1") or "").lower()
            self._service._update_progress(
                phase="verifying",
                currentFile=fname,
                processed=idx,
                totalItems=total,
                percent=_compute_progress_percent(idx, total, allow_complete=False),
            )
            try:
                logical_path, host_path = self._service._sync_runner.resolve_synced_item_paths(task, row)
            except SecurityBoundaryError as exc:
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": rel_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": str(exc),
                    }
                )
                continue

            if host_path.is_symlink():
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": "目标是符号链接，已拒绝读取",
                    }
                )
                continue

            try:
                st = os.lstat(host_path)
            except FileNotFoundError:
                if row.get("cloudDeleted"):
                    pruned_deleted_ids.append(str(row["itemId"]))
                    continue
                missing_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "missing",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip" if row.get("unboundSidecar") else "redownload",
                        **({"error": "缺少已确认的主文件版本，请先重新同步或重建。"} if row.get("unboundSidecar") else {}),
                    }
                )
                if not row.get("generatedSidecar"):
                    missing_probe_rows.append(row)
                continue
            except OSError as exc:
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": f"读取失败：{exc.strerror or type(exc).__name__}",
                    }
                )
                continue

            import stat as _stat

            if not _stat.S_ISREG(st.st_mode):
                unreadable_count += 1
                stats["failed"] += 1
                _append_issue(
                    {
                        "itemId": str(row["itemId"]),
                        "albumId": str(row["albumId"]),
                        "isShared": bool(row["isShared"]),
                        "fileName": fname,
                        "relPath": rel_path,
                        "logicalPath": logical_path,
                        "status": "unreadable",
                        "expectedSize": expected_size,
                        "actualSize": None,
                        "suspectedCorrupted": False,
                        "defaultAction": "skip",
                        "error": "目标不是普通文件",
                    }
                )
                continue

            actual_size = int(st.st_size)
            issue_status = "ok"
            if verify_mode == "deep" and expected_sha1:
                try:
                    actual_sha1 = _file_sha1_cancellable(host_path, cancel_event)
                except TaskCancelledError:
                    raise
                except OSError as exc:
                    unreadable_count += 1
                    stats["failed"] += 1
                    _append_issue(
                        {
                            "itemId": str(row["itemId"]),
                            "albumId": str(row["albumId"]),
                            "isShared": bool(row["isShared"]),
                            "fileName": fname,
                            "relPath": rel_path,
                            "logicalPath": logical_path,
                            "status": "unreadable",
                            "expectedSize": expected_size,
                            "actualSize": actual_size,
                            "suspectedCorrupted": False,
                            "defaultAction": "skip",
                            "error": f"读取失败：{exc.strerror or type(exc).__name__}",
                        }
                    )
                    continue
                if actual_sha1 != expected_sha1:
                    issue_status = "sha1_mismatch"
                elif (expected_size > 0 or expected_sha1 == EMPTY_SHA1) and actual_size != expected_size:
                    issue_status = "size_mismatch"
            else:
                if (expected_size > 0 or expected_sha1 == EMPTY_SHA1) and actual_size != expected_size:
                    issue_status = "size_mismatch"

            if issue_status == "ok" and row["itemId"] in stale_exports:
                # The recorded projection predates the restored master, despite unchanged local bytes.
                issue_status = "sha1_mismatch"
            if issue_status == "ok":
                ok_count += 1
                stats["skipped"] += 1
            else:
                suspected = bool(
                    expected_size >= SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES
                    and (actual_size == 0 or actual_size < expected_size * SUSPECTED_CORRUPT_RATIO)
                )
                mismatch_count += 1
                if suspected:
                    suspected_count += 1
                stats["failed"] += 1
                issue_entry: dict[str, Any] = {
                    "itemId": str(row["itemId"]),
                    "albumId": str(row["albumId"]),
                    "isShared": bool(row["isShared"]),
                    "fileName": fname,
                    "relPath": rel_path,
                    "logicalPath": logical_path,
                    "status": issue_status,
                    "expectedSize": expected_size,
                    "actualSize": actual_size,
                    "suspectedCorrupted": suspected,
                    "defaultAction": "skip" if row.get("cloudDeleted") else ("overwrite" if suspected else "skip"),
                }
                if row["itemId"] in stale_exports:
                    issue_entry["error"] = "主归档已恢复，本导出的内容与主归档不一致。请运行同步或单独补拉。"
                if row.get("cloudDeleted"):
                    issue_entry["cloudDeleted"] = True
                    issue_entry["error"] = "云端文件已删除，无法补拉；本地文件已保留"
                _append_issue(issue_entry)

        # Online cloud probe for locally missing items (fail-open on network/auth errors).
        if (
            missing_probe_rows
            and client_getter is not None
            and not account_auth_expired
            and max_cloud_probes > 0
            and str(task.get("taskType") or "gallery") not in STRUCTURED_TASK_TYPES
        ):
            probe_client: MiCloudClient | None = None
            try:
                probe_client = client_getter()
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED" and on_auth_expired is not None:
                    on_auth_expired(str(exc))
                probe_client = None
            if probe_client is not None:
                probed_deleted_set: set[str] = set()
                # Resume after the last successful probe, including after a service
                # restart; a failed probe remains eligible at the next check.
                missing_probe_rows.sort(key=lambda row: str(row["itemId"]))
                ids = [str(row["itemId"]) for row in missing_probe_rows]
                start = bisect.bisect_right(ids, ledger.get_verify_probe_cursor(task_id))
                rotated = missing_probe_rows[start:] + missing_probe_rows[:start]
                last_probed = ""
                for prow in rotated[:max_cloud_probes]:
                    if cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    pfname = str(prow.get("fileName") or "")
                    piid = str(prow["itemId"])
                    pis_shared = bool(prow["isShared"])
                    pmedia_type, pallow_fallback = _infer_media_type(str(prow.get("mediaType") or ""), pfname)
                    self._service._update_progress(
                        phase="verifying",
                        currentFile=f"核验云端状态：{pfname}",
                        processed=total,
                        totalItems=total,
                        percent=_compute_progress_percent(total, total, allow_complete=False),
                    )
                    item_payload = {
                        "id": piid,
                        "sharedGalleryId": piid if pis_shared else None,
                        "type": pmedia_type,
                    }
                    try:
                        t_type = str(task.get("taskType") or "gallery")
                        if t_type == "recorder":
                            exists = check_recorder_item_exists_on_cloud(probe_client, piid)
                        elif t_type == "drive":
                            exists = check_drive_item_exists_on_cloud(probe_client, piid)
                        else:
                            exists = check_item_exists_on_cloud(
                                probe_client,
                                item_payload,
                                is_shared=pis_shared,
                                allow_type_fallback=pallow_fallback,
                            )
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED" and on_auth_expired is not None:
                            on_auth_expired(str(exc))
                        break
                    last_probed = piid
                    if not exists:
                        probed_deleted_set.add(piid)
                if last_probed:
                    ledger.set_verify_probe_cursor(task_id, last_probed)
                if probed_deleted_set:
                    issues = [it for it in issues if str(it.get("itemId") or "") not in probed_deleted_set]
                    missing_count = max(0, missing_count - len(probed_deleted_set))
                    stats["failed"] = max(0, stats["failed"] - len(probed_deleted_set))
                    pruned_deleted_ids.extend(sorted(probed_deleted_set))

        if pruned_deleted_ids:
            ledger.delete_synced_items(task_id, pruned_deleted_ids)

        # An initialized task's fixed master archive remains a recovery
        # target even when "forget" removed its ledger row. Do not turn an
        # unrelated file under a new/migrated, still-pending root into an owned
        # repair target.
        t_type_verify = str(task.get("taskType") or "gallery")
        if t_type_verify in ("sms", "calllog") and not task.get("targetDirPendingEmptyCheck"):
            canonical_id = f"{t_type_verify}:json"
            canonical_file = self.archive_rel_path(ledger, task_id, t_type_verify)
            if canonical_file is not None and canonical_id not in {str(r.get("itemId") or "") for r in rows}:
                target_dir_v = str(task.get("targetDir") or "").rstrip("/")
                if target_dir_v:
                    can_logical = f"{target_dir_v}/{canonical_file}"
                    issue_status_v = ""
                    issue_error_v = ""
                    default_action_v = "skip"
                    try:
                        choice = ledger.get_rebuild_decision(task_id, canonical_id)
                        digest = hashlib.sha1() if choice else None
                        raw_v = read_existing_json_file(self._service.sandbox, can_logical,
                                                        digest_update=digest.update if digest else None)
                        if raw_v is None:
                            if self._service._sync_runner.has_prior_archive_evidence(task_id, ledger, target_dir_v, t_type_verify):
                                issue_status_v = "missing"
                                default_action_v = "redownload"
                                issue_error_v = f"主归档 {canonical_file} 缺失但仍存在历史备份记录或派生产物，请通过「补拉」显式从云端重建"
                        else:
                            validate_existing_archive_payload(
                                raw_v,
                                list_key="messages" if t_type_verify == "sms" else "records",
                                logical_path=can_logical,
                            )
                            if choice and digest.hexdigest() != choice["cloudSha1"]:
                                # A valid JSON file is not necessarily the verified, managed copy.
                                issue_status_v = "sha1_mismatch"
                                default_action_v = "copy"
                                issue_error_v = "缺少上次写入记录，主归档副本与最近一次确认写入的摘要不一致，请确认如何处理。"
                    except MiCloudError as exc:
                        if exc.code == "STRUCTURED_ARCHIVE_CORRUPT":
                            # No expected digest remains after forget; schema
                            # validation, rather than a fabricated digest, proves
                            # this is not a usable master archive.
                            issue_status_v = "sha1_mismatch"
                            default_action_v = "copy"
                        else:
                            issue_status_v = "unreadable"
                        issue_error_v = str(exc)
                    except SecurityBoundaryError as exc:
                        issue_status_v = "unreadable"
                        issue_error_v = str(exc)
                    if issue_status_v:
                        total += 1
                        if issue_status_v == "missing":
                            missing_count += 1
                        elif issue_status_v == "unreadable":
                            unreadable_count += 1
                        else:
                            mismatch_count += 1
                        stats["failed"] += 1
                        _append_issue(
                            {
                                "itemId": canonical_id,
                                "albumId": t_type_verify,
                                "isShared": False,
                                "fileName": Path(canonical_file).name,
                                "relPath": canonical_file,
                                "logicalPath": can_logical,
                                "status": issue_status_v,
                                "expectedSize": 0,
                                "actualSize": None,
                                "suspectedCorrupted": False,
                                "defaultAction": default_action_v,
                                "error": issue_error_v,
                            }
                        )

        effective_total = max(0, total - len(pruned_deleted_ids))
        self._service._update_progress(
            phase="verifying",
            currentFile="",
            processed=total,
            totalItems=total,
            percent=100.0,
        )
        report = {
            "taskId": task_id,
            "mode": verify_mode,
            "status": "succeeded",
            "checkedAt": _now_ts(),
            "totalChecked": effective_total,
            "okCount": ok_count,
            "missingCount": missing_count,
            "mismatchCount": mismatch_count,
            "suspectedCorruptedCount": suspected_count,
            "unreadableCount": unreadable_count,
            "prunedDeletedCount": len(pruned_deleted_ids),
            "truncated": truncated,
            "items": issues,
        }
        ledger.save_verify_report(task_id, report)
        mode_label = "深度校验" if verify_mode == "deep" else "快速校验"
        anomaly = missing_count + mismatch_count + unreadable_count
        pruned_note = (
            f"（已自动清理 {len(pruned_deleted_ids)} 条云端与本地均已删除的记录）"
            if pruned_deleted_ids
            else ""
        )
        if anomaly == 0:
            return "succeeded", f"{mode_label}完成：共 {effective_total} 项，全部正常{pruned_note}"
        return (
            "partial",
            f"{mode_label}发现 {anomaly} 项异常：缺失 {missing_count}，不匹配 {mismatch_count}（疑似损坏 {suspected_count}），无法读取 {unreadable_count}{pruned_note}",
        )

    def run_repair_body(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient | None,
        ledger: AccountLedger,
        gallery_keys: dict[int, str],
        album_names: dict[str, str],
        actions: list[dict[str, str]],
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        task_type = str(task.get("taskType") or "gallery")
        if task_type == "note":
            selected = {e["itemId"] for e in actions}
            parents = {f"note_md:{e['itemId'].split(':', 2)[1]}" for e in actions
                       if e["itemId"].startswith("note_att:") and e["action"] in ("overwrite", "redownload")}
            # Explicit Markdown choices win, including forget/copy. Only refresh an already-managed
            # document for which normal sync explicitly deferred publication due to its attachments.
            actions = sorted(actions, key=lambda e: e["itemId"].startswith("note_md:")) + [
                {"itemId": iid, "action": "refresh_links"} for iid in sorted(parents - selected)
                if ledger.has_failed_item(task_id, iid, "NOTE_LINKS_PENDING") and ledger.get_synced_item(task_id, iid)]
        total = len(actions)
        drive_rows = ledger.iter_synced_items(task_id) if task_type == "drive" else []
        shared_drive_paths = _shared_drive_paths(drive_rows)
        drive_claims = None
        if task_type == "drive":
            cached_nodes = ledger.list_drive_nodes(task_id)
            folder_ids = {str(n["id"]) for n in cached_nodes if n.get("type") == "folder"}
            reservations = ledger.list_drive_path_segments(task_id)
            if cached_nodes and not reservations:
                _drive_segment_map(ledger, task_id, cached_nodes, drive_rows)
            drive_claims = _DrivePathClaims(ledger, task_id, drive_rows,
                                           persist_reservations=bool(cached_nodes or reservations))
        self._service._update_progress(
            phase="repairing",
            currentFile="",
            processed=0,
            totalItems=total,
            percent=0.0 if total > 0 else 100.0,
        )
        resolved_ids: set[str] = set()
        pruned_ids: set[str] = set()
        deleted_local_kept_ids: set[str] = set()
        failed_errors: dict[str, str] = {}

        cloud_rec_map: dict[str, dict[str, Any]] = {}
        repair_needed = any(str(e.get("action") or "") in ("redownload", "overwrite", "copy") for e in actions)
        if task_type == "recorder" and client is not None and repair_needed:
            try:
                cloud_recs = list_recordings(client, cancel_event=cancel_event)
                cloud_rec_map = {str(r["id"]): r for r in cloud_recs if r.get("id")}
            except TaskCancelledError:
                raise
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                cloud_rec_map = {}
            except Exception:
                cloud_rec_map = {}

        # An explicit sidecar action addresses that file only. When both are selected, restore the
        # media first; a primary-only repair may fill a missing companion, never overwrite an edit.
        media_sides = ({r["itemId"]: r for r in ledger.iter_rebuild_sidecars(task_id)}
                       if task_type in ("gallery", "recorder") and (task.get("xmpSidecar") or task.get("metadataSidecar")) else {})
        explicit_ids = {e["itemId"] for e in actions}
        requested_media = {sid.removeprefix("sidecar:") for sid in media_sides
                           if sid in explicit_ids or sid.removeprefix("sidecar:") in explicit_ids}
        if media_sides:
            actions = sorted(actions, key=lambda e: e["itemId"] in media_sides)
        album_cache = {}

        def repair_side(sid, action):
            side = media_sides[sid]
            primary_id = sid.removeprefix("sidecar:")
            primary = ledger.get_synced_item(task_id, primary_id)
            if primary is None:
                kept = ledger.get_rebuild_decision(task_id, primary_id)
                if not kept or kept["action"] != "keep_local" or not valid_sha1(kept["cloudSha1"]):
                    raise MiCloudError("REBUILD_SIDECAR_BOUND", "缺少已确认的主文件版本，请先重新同步或重建。", 409)
                # Local bytes deliberately differ: only use the confirmed cloud digest, never adopt this original.
                primary = dict(itemId=primary_id, relPath=kept["relPath"], sha1=kept["cloudSha1"])
            if action == "forget":
                raise MiCloudError("REBUILD_SIDECAR_BOUND", "伴随文件跟随主文件，请保留其归属并重新校验。", 409)
            logical, host = self._service._sync_runner.resolve_synced_item_paths(task, side)
            primary_logical, primary_host = self._service._sync_runner.resolve_synced_item_paths(task, primary)
            if primary_logical.rpartition("/")[0] != logical.rpartition("/")[0]:
                raise MiCloudError("REBUILD_COPY_MOVED", "伴随文件与主文件不在同一目录，未写入。", 409)
            if "diskSha1" in primary and (not primary_host.is_file() or primary_host.is_symlink()
                    or _file_sha1_cancellable(primary_host, cancel_event) != primary["diskSha1"]):
                raise MiCloudError("REBUILD_COPY_CHANGED", "请先恢复与账本一致的主文件，再补拉伴随文件。", 409)
            self._service._prepare_pending_root_for_write(task, logical)
            with self._service._lock:
                self.reserve_repair_root_locked(task_id=task_id, logical_root=logical.rpartition("/")[0])
            data = repair_sidecar_payload(client, task, primary, side["diskSha1"], cloud_rec_map, album_names,
                                          album_cache, requested_media, cancel_event)
            def allowed(candidate):
                path = str(Path(side["relPath"]).with_name(candidate.name))
                return not ledger.is_rebuild_path_retained(task_id, path, item_id=sid)
            res = write_structured_for_repair(self._service.sandbox, logical, data, item_id=sid, repair_mode=action,
                                              cancel_event=cancel_event, path_allowed=allowed)
            if action == "copy":
                copied_canonical_notes[sid] = f"已另存伴随文件至 {res['fileName']}，原文件仍需核对。"
            else:
                resolved_ids.add(sid)
                ledger.remove_failed_item(task_id, sid)
            return res

        # Sort canonical SMS/calllog master archive ahead of sibling derived exports
        # so derived repairs only ever see newly merged cloud records after master commit.
        if task_type in ("sms", "calllog"):
            canonical_sort_id = f"{task_type}:json"
            actions = sorted(actions, key=lambda e: 0 if str(e.get("itemId") or "") == canonical_sort_id else 1)
            if (
                task.get("targetDirPendingEmptyCheck")
                and ledger.get_synced_item(task_id, canonical_sort_id) is None
                and any(
                    str(e.get("itemId") or "") == canonical_sort_id
                    and str(e.get("action") or "") in ("redownload", "overwrite", "copy")
                    for e in actions
                )
            ):
                # A synthetic master recovery is only meaningful for a root
                # already accepted by normal synchronization. Do not read or
                # adopt an unaccepted local archive through a direct repair API.
                can_logical = f"{str(task['targetDir']).rstrip('/')}/{task_type}_archive.json"
                self._service._prepare_pending_root_for_write(task, can_logical, consume=False)
                raise MiCloudError("TASK_NOT_INITIALIZED", "目标目录尚未建立主归档，请先执行正常备份", 409)

        # Reviewer A #13: Track legacy shared SMB-equivalent paths across ALL structured items.
        structured_path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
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
                structured_path_owners[(sp_key, sf_key)].add(siid)

        # Batch-fetched caches for structured repair tasks (avoid repeated full pulls per item).
        cached_note_folders: dict[str, str] | None = None
        note_detail_cache: dict[str, dict[str, Any]] = {}
        cached_todos: list[dict[str, Any]] | None = None
        cached_contact_bundle: tuple[bytes, bytes] | None = None
        # SMS and calllog have the same master/derived repair contract. Keep
        # their cloud fetch/render differences, but use one set of batch states.
        archive_existing: list[dict[str, Any]] | None = None
        archive_candidate: list[dict[str, Any]] | None = None
        archive_candidate_bytes: bytes | None = None
        archive_committed: list[dict[str, Any]] | None = None
        archive_pmap: dict[str, str] = {}
        archive_error: MiCloudError | None = None
        archive_label, archive_key = ("短信", "messages") if task_type == "sms" else ("通话记录", "records")
        archive_name = self.archive_rel_path(ledger, task_id, task_type) if task_type in ("sms", "calllog") else None
        archive_item_id = f"{task_type}:json"
        copied_canonical_notes: dict[str, str] = {}
        if task_type in STRUCTURED_TASK_TYPES and client is not None and repair_needed:
            target_dir = str(task["targetDir"]).rstrip("/")
            if task_type == "contact" and any(str(e.get("itemId") or "") in ("contact:vcf", "contact:json") for e in actions):
                vcf_b, j_b, _, _ = self._service._sync_runner.fetch_validated_contact_bundle(client, cancel_event)
                cached_contact_bundle = (vcf_b, j_b)
            elif task_type in ("sms", "calllog"):
                master_action = next(
                    (str(e.get("action") or "") for e in actions if str(e.get("itemId") or "") == archive_item_id),
                    "",
                )
                repairing_master = master_action in ("redownload", "overwrite", "copy")
                archive_logical = f"{target_dir}/{archive_name}" if archive_name else None
                try:
                    existing, _ = self.read_archive_baseline(ledger, task_id, task_type, archive_name, archive_logical)
                    if existing is not None:
                        archive_existing = validate_existing_archive_payload(
                            existing, list_key=archive_key, logical_path=archive_logical,
                        )
                    elif archive_logical is not None and self._service._sync_runner.has_prior_archive_evidence(task_id, ledger, target_dir, task_type):
                        archive_error = MiCloudError(
                            "STRUCTURED_ARCHIVE_MISSING",
                            f"本地{archive_label}主归档 {archive_name} 已缺失但仍存在历史备份记录或派生产物，已拒绝用纯云端数据覆盖其他导出文件；"
                            f"请先恢复或单独重建 {archive_name}",
                            409,
                        )
                        if not repairing_master:
                            raise archive_error
                except MiCloudError as exc:
                    if exc.code not in ("STRUCTURED_ARCHIVE_CORRUPT", "REBUILD_COPY_CHANGED") or master_action not in ("overwrite", "copy"):
                        stats["failed"] += 1
                        raise
                    archive_error = exc
                if bool(task.get(f"{task_type}LookupContacts", True)) and (
                    repairing_master
                    or any(
                        str(e.get("itemId") or "") == f"{task_type}:csv"
                        or (task_type == "sms" and str(e.get("itemId") or "").startswith("sms_conv:"))
                        for e in actions
                        if str(e.get("action") or "") in ("redownload", "overwrite", "copy")
                    )
                ):
                    archive_pmap = fetch_contact_phone_map(client, cancel_event=cancel_event)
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
                        archive_candidate = merge_sms_records(archive_existing or [], inc, archive_pmap)
                    else:
                        inc = self._service._op("list_calllogs", list_calllogs)(client, gallery_keys, cancel_event=cancel_event)
                        archive_candidate = merge_calllog_records(archive_existing or [], inc, archive_pmap)
                    archive_candidate_bytes = json.dumps(
                        {"count": len(archive_candidate), archive_key: archive_candidate},
                        ensure_ascii=False, indent=2,
                    ).encode("utf-8")
                    assert_structured_json_within_limit(archive_candidate_bytes, archive_logical)
            elif task_type == "note":
                if any(str(e.get("itemId") or "").startswith("note_md:") for e in actions):
                    try:
                        _, cached_note_folders = self._service._op("list_notes_and_folders", list_notes_and_folders)(client, cancel_event=cancel_event)
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED":
                            raise
                        cached_note_folders = {"0": NOTE_DEFAULT_FOLDER_LABEL}
                if any(str(e.get("itemId") or "").startswith("todo:") for e in actions):
                    cached_todos = self._service._op("list_todos", list_todos)(client, gallery_keys, cancel_event=cancel_event)

        try:
            for idx, entry in enumerate(actions):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                item_id = str(entry["itemId"])
                action = str(entry["action"])
                if ledger.is_rebuild_conflict_pending(task_id, item_id):
                    failed_errors[item_id] = "请在重建冲突列表中处理该项"
                    stats["failed"] += 1
                    continue
                if item_id in media_sides:
                    try:
                        result = repair_side(item_id, action)
                        stats["downloaded" if result["status"] == "downloaded" else "skipped"] += 1
                        stats["bytes"] += result["bytes"]
                    except TaskCancelledError:
                        raise
                    except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                        if getattr(exc, "code", "") == "AUTH_EXPIRED":
                            raise
                        failed_errors[item_id] = str(exc)[:300]
                        stats["failed"] += 1
                    continue
                if action == "refresh_links" and not any(
                    iid.startswith("note_att:" + item_id.split(":", 1)[1] + ":") for iid in resolved_ids
                ):
                    continue  # An unsuccessful repair never authorizes publishing a new document.
                if action == "forget":
                    ledger.delete_synced_items(task_id, [item_id])
                    if task_type == "sms" and item_id == "sms:json":
                        ledger.clear_sms_thread_cache(task_id)
                    pruned_ids.add(item_id)
                    stats["skipped"] += 1
                    continue
                row = ledger.get_synced_item(task_id, item_id)
                if (
                    row is None
                    and task_type in ("sms", "calllog")
                    and item_id == f"{task_type}:json"
                    and not task.get("targetDirPendingEmptyCheck")
                ):
                    # Reviewer A #12: Allow explicit recovery of missing canonical master archive
                    # even after `forget` or CSV-only import when prior archive evidence exists.
                    can_file = archive_name
                    td_r = str(task.get("targetDir") or "").rstrip("/")
                    if can_file and td_r and (
                        self._service._sync_runner.has_prior_archive_evidence(task_id, ledger, td_r, task_type)
                        or (archive_error is not None and archive_error.code == "STRUCTURED_ARCHIVE_CORRUPT")
                    ):
                        row = {
                            "taskId": task_id,
                            "itemId": item_id,
                            "albumId": task_type,
                            "isShared": False,
                            "fileName": Path(can_file).name,
                            "relPath": can_file,
                            "sizeBytes": 0,
                            "sha1": "",
                            "diskSha1": "",
                            "mediaType": "document",
                            "mimeType": "application/json",
                            "dateTakenMs": 0,
                            "cloudDeleted": False,
                            "syncedAt": 0,
                        }
                if row is None:
                    stats["skipped"] += 1
                    continue
                if ledger.is_rebuild_path_retained(task_id, str(row["relPath"])):
                    stats["failed"] += 1
                    failed_errors[item_id] = "原位重建时已保留此本地路径，不会覆盖"
                    continue
                if task_type == "drive" and _drive_rel_key(str(row["relPath"])) in shared_drive_paths:
                    stats["failed"] += 1
                    failed_errors[item_id] = "旧账本中多个云盘文件共用此路径，请先运行一次正常备份以分离文件"
                    continue
                if client is None:
                    stats["failed"] += 1
                    failed_errors[item_id] = "账号客户端不可用，无法执行补拉"
                    continue
                fname = str(row["fileName"])
                alb_id = str(row["albumId"])
                is_shared = bool(row["isShared"])
                media_type, allow_fallback = _infer_media_type(str(row.get("mediaType") or ""), fname)
                disk_sha1_stored = str(row.get("diskSha1") or "").strip().lower()
                known_disk_sha1s = {disk_sha1_stored} if disk_sha1_stored else set()
                item_payload = {
                    "id": item_id,
                    "sharedGalleryId": item_id if is_shared else None,
                    "type": media_type,
                    "mimeType": str(row.get("mimeType") or ""),
                    "fileName": fname,
                    "size": int(row.get("sizeBytes") or 0),
                    "sha1": str(row.get("sha1") or ""),
                    "dateTaken": int(row.get("dateTakenMs") or 0),
                }
                self._service._update_progress(
                    phase="repairing",
                    currentFile=fname,
                    processed=idx,
                    totalItems=total,
                    percent=_compute_progress_percent(idx, total, allow_complete=False),
                )
                try:
                    logical_path, host_path = self._service._sync_runner.resolve_synced_item_paths(task, row)
                    parent_logical = (
                        logical_path.rsplit("/", 1)[0]
                        if "/" in logical_path
                        else self._service.sandbox.default_logical_root
                    )
                    repair_root = parent_logical
                    if alb_id == PRIVATE_ALBUM_ID or (task_type == "note" and alb_id == PRIVATE_NOTE_FOLDER_ID):
                        is_priv_note_att = (
                            task_type == "note"
                            and alb_id == PRIVATE_NOTE_FOLDER_ID
                            and item_id.startswith("note_att:")
                            and parent_logical.endswith("/attachments")
                        )
                        private_root = parent_logical.rsplit("/", 1)[0] if is_priv_note_att else parent_logical
                        if "/" not in private_root:
                            raise SecurityBoundaryError("PRIVATE_PARENT_INVALID", "历史私密相册路径无效", 400)
                        parent_of_private, leaf_name = private_root.rsplit("/", 1)
                        if not parent_of_private or not leaf_name:
                            raise SecurityBoundaryError("PRIVATE_PARENT_INVALID", "历史私密相册路径无效", 400)
                        hide_dot = leaf_name.startswith(".")
                        raw_name = leaf_name[1:] if hide_dot else leaf_name
                        priv_parent_logical, _ = self._service.sandbox.normalize_logical_and_host_path(parent_of_private)
                        _, target_logical, _ = validate_private_album_target(
                            self._service.sandbox,
                            priv_parent_logical,
                            raw_name,
                            hide_dot,
                        )

                        repair_root = target_logical

                        def _ensure_dir_priv(
                            pp: str = priv_parent_logical,
                            tl: str = target_logical,
                            pl: str = parent_logical,
                            is_att: bool = is_priv_note_att,
                        ) -> Path:
                            self._service.sandbox.ensure_host_dir(pp, validate_new_segments=True)
                            _, resolved = self._service.sandbox.ensure_host_dir(tl, validate_new_segments=False)
                            if is_att:
                                _, resolved = self._service.sandbox.ensure_host_dir(pl, validate_new_segments=False)
                            return resolved

                        ensure_fn = _ensure_dir_priv
                    else:
                        def _ensure_dir_norm(pl: str = parent_logical) -> Path:
                            # Drive's sanitized paths allow ordinary hidden
                            # directories. Match normal Drive sync, while the
                            # sandbox still enforces the owner data boundary.
                            _, resolved = self._service.sandbox.ensure_host_dir(
                                pl, validate_new_segments=(task_type != "drive"))
                            return resolved

                        ensure_fn = _ensure_dir_norm

                    # Validate and reserve historical destinations before any
                    # mkdir, download, or sibling-copy write.
                    with self._service._lock:
                        self.reserve_repair_root_locked(
                            task_id=task_id,
                            logical_root=repair_root,
                        )
                except (SecurityBoundaryError, MiCloudError) as exc:
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                    continue

                # Multiple notes can legitimately reference the same downloaded attachment.
                # Permit in-place repair only for rows that agree on the exact physical target,
                # attachment identity and both expected digests/size; an SMB-key collision alone
                # (or a different attachment with coincidentally identical bytes) is not enough.
                compatible_note_att_owners: set[str] = set()
                note_att_sha1 = str(row.get("sha1") or "").strip().lower()
                note_att_size = int(row.get("sizeBytes") or 0)
                if (
                    task_type == "note"
                    and action in ("redownload", "overwrite")
                    and item_id.startswith("note_att:")
                    and re.fullmatch(r"[0-9a-f]{40}", note_att_sha1)
                    and disk_sha1_stored == note_att_sha1
                ):
                    att_parts = item_id.split(":", 2)
                    if len(att_parts) == 3 and att_parts[2]:
                        owner_key = (_smb_path_segments_key(parent_logical), drive_smb_name_key(host_path.name))
                        for owner_id in structured_path_owners.get(owner_key, set()) - {item_id}:
                            parts = owner_id.split(":", 2)
                            if len(parts) != 3 or parts[0] != "note_att" or parts[2] != att_parts[2]:
                                continue
                            owner_row = ledger.get_synced_item(task_id, owner_id)
                            if owner_row is None or (
                                str(owner_row.get("albumId") or "") != alb_id
                                or str(owner_row.get("sha1") or "").strip().lower() != note_att_sha1
                                or str(owner_row.get("diskSha1") or "").strip().lower() != note_att_sha1
                                or int(owner_row.get("sizeBytes") or 0) != note_att_size
                            ):
                                continue
                            try:
                                owner_logical, owner_host = self._service._sync_runner.resolve_synced_item_paths(task, owner_row)
                            except SecurityBoundaryError:
                                continue
                            if owner_logical == logical_path and owner_host == host_path:
                                compatible_note_att_owners.add(owner_id)

                def _struct_path_allowed(cand_path: Path, iid: str = item_id, pl: str = parent_logical) -> bool:
                    parent_rel = str(row["relPath"]).rpartition("/")[0]
                    rel = f"{parent_rel}/{cand_path.name}" if parent_rel else cand_path.name
                    if ledger.is_rebuild_path_retained(task_id, rel, item_id=iid):
                        return False
                    pk = _smb_path_segments_key(pl)
                    fk = drive_smb_name_key(cand_path.name)
                    owners = structured_path_owners.get((pk, fk), set())
                    allowed = {iid}
                    if cand_path == host_path:
                        allowed.update(compatible_note_att_owners)
                    return not (owners - allowed)

                try:
                    self._service._prepare_pending_root_for_write(task, logical_path)
                    rec_item: dict[str, Any] = {}
                    if task_type == "recorder":
                        cloud_rec = cloud_rec_map.get(item_id)
                        if cloud_rec is not None:
                            rec_item = dict(cloud_rec)
                            if not rec_item.get("sha1") and row.get("sha1"):
                                rec_item["sha1"] = str(row.get("sha1") or "")
                            if not rec_item.get("recordedAtMs") and row.get("dateTakenMs"):
                                rec_item["recordedAtMs"] = int(row.get("dateTakenMs") or 0)
                        else:
                            rec_cat = alb_id if alb_id in VALID_RECORDER_CATEGORIES else "recorder"
                            rec_ext = Path(fname).suffix.lstrip(".").lower()
                            rec_item = {
                                "id": item_id,
                                "category": rec_cat,
                                "categoryLabel": RECORDER_CATEGORY_LABELS.get(rec_cat, "普通录音"),
                                "typeCode": {"recorder": 0, "phonecall": 1, "fm": 2, "app": 3}.get(rec_cat, 0),
                                "title": Path(fname).stem,
                                "fileName": fname,
                                "extension": rec_ext,
                                "mimeType": str(row.get("mimeType") or ""),
                                "size": int(row.get("sizeBytes") or 0),
                                "sha1": str(row.get("sha1") or ""),
                                "recordedAtMs": int(row.get("dateTakenMs") or 0),
                            }
                        res = self._service._op("download_and_decrypt_recording", download_and_decrypt_recording)(
                            client,
                            rec_item,
                            micloud_keys=gallery_keys,
                            sandbox=self._service.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            audio_tag_backfill_mp3=bool(task.get("audioTagBackfillMp3", False)),
                            metadata_sidecar=bool(task.get("metadataSidecar", False))
                                and not ledger.get_rebuild_decision(task_id, "sidecar:" + item_id)
                                and not ledger.is_rebuild_path_retained(task_id, str(row["relPath"]) + ".json"),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            resume_enabled=True,
                            force_target_path=host_path,
                            repair_mode=action,
                        )
                    elif task_type == "drive":
                        drive_prefix = _drive_rel_key(str(row["relPath"]))[:-1]
                        # Repair targets the historical ledger path, not the
                        # node's current cloud parent after a rename or move.
                        drive_parent = drive_claims.parent_for_prefix(drive_prefix, folder_ids) if drive_claims else None
                        # In a pure legacy batch, earlier repairs can add
                        # transient claims without establishing a directory map.
                        if drive_claims is not None and drive_claims.persist_reservations and drive_parent is None:
                            raise MiCloudError("TARGET_NAME_CONFLICT", "无法确认云盘旧路径归属，请先正常同步再补拉", 409)

                        def _allowed_repair(path: Path) -> bool:
                            rel = "/".join((*str(row["relPath"]).split("/")[:-1], path.name))
                            return (not ledger.is_rebuild_path_retained(task_id, rel, item_id=item_id)
                                    and (drive_claims is None or drive_claims.allows(drive_parent, item_id, drive_prefix, path)))

                        res = download_drive_file(
                            client,
                            file_id=item_id,
                            expected_sha1=str(row.get("sha1") or ""),
                            expected_size=int(row.get("sizeBytes") or 0),
                            modify_time_ms=int(row.get("dateTakenMs") or 0),
                            micloud_keys=gallery_keys,
                            sandbox=self._service.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            force_target_path=host_path,
                            repair_mode=action,
                            path_allowed=_allowed_repair,
                        )
                    elif task_type == "note":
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
                    else:
                        res = self._service._op("download_and_decrypt_item", download_and_decrypt_item)(
                            client,
                            item_payload,
                            is_shared=is_shared,
                            gallery_keys=gallery_keys,
                            sandbox=self._service.sandbox,
                            dest_dir=host_path.parent,
                            final_filename=fname,
                            ensure_dest_dir=ensure_fn,
                            speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                            exif_backfill_jpeg=bool(task.get("exifBackfillJpeg", False)),
                            cancel_event=cancel_event,
                            known_disk_sha1s=known_disk_sha1s,
                            resume_enabled=True,
                            xmp_sidecar=bool(task.get("xmpSidecar", False))
                                and not ledger.get_rebuild_decision(task_id, "sidecar:" + item_id)
                                and not ledger.is_rebuild_path_retained(task_id, str(row["relPath"]) + ".xmp"),
                            album_name=album_names.get(alb_id, ""),
                            force_target_path=host_path,
                            repair_mode=action,
                            allow_type_fallback=allow_fallback,
                        )
                    keep_canonical_anomaly = (
                        action == "copy"
                        and (
                            bool(ledger.get_rebuild_decision(task_id, item_id)) or ("sidecar:" + item_id in media_sides)
                            or (task_type in ("sms", "calllog") and item_id in ("sms:json", "sms:csv", "calllog:json", "calllog:csv"))
                            or (task_type == "note" and (item_id.startswith("note_att:") or item_id in ("todo:json", "todo:md")))
                            or (task_type == "contact" and item_id in ("contact:vcf", "contact:json"))
                        )
                    )
                    if keep_canonical_anomaly:
                        # Keep the ledger pointing at the canonical path AND keep the anomaly
                        # visible in verify reports because the original file (and any note MD link)
                        # remains untouched.
                        copy_name = str(res.get("fileName") or fname)
                        if task_type == "note" and item_id.startswith("note_att:"):
                            copied_canonical_notes[item_id] = (
                                f"已另存云端副本至 {copy_name}，原附件仍异常（正文 Markdown 仍引用原文件；如需替换请选择覆盖）"
                            )
                        else:
                            copied_canonical_notes[item_id] = (
                                f"已另存云端副本至 {copy_name}，原主归档仍异常（如需替换请选择覆盖，或选择移除记录）"
                            )
                        if res["status"] == "downloaded":
                            stats["downloaded"] += 1
                            stats["bytes"] += int(res["bytes"])
                        else:
                            stats["skipped"] += 1
                        continue
                    actual_name = str(res.get("fileName") or fname)
                    old_rel = str(row.get("relPath") or fname)
                    if actual_name != fname and "/" in old_rel:
                        new_rel = f"{old_rel.rsplit('/', 1)[0]}/{actual_name}"
                    else:
                        new_rel = actual_name if actual_name != fname else old_rel
                    if task_type == "drive" and drive_claims is not None:
                        drive_claims.remember(drive_parent, item_id, new_rel)
                    ledger.record_synced_item(
                        task_id=task_id,
                        item_id=item_id,
                        album_id=alb_id,
                        is_shared=is_shared,
                        file_name=actual_name,
                        rel_path=new_rel,
                        size_bytes=int(res.get("fileSize", res["bytes"])),
                        sha1=str(res["sha1"]),
                        disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                        media_type=(
                            "audio"
                            if task_type == "recorder"
                            else (
                                "file"
                                if task_type == "drive"
                                else (
                                    str(row.get("mediaType") or "document")
                                    if task_type in STRUCTURED_TASK_TYPES
                                    else media_type
                                )
                            )
                        ),
                        mime_type=(
                            str(rec_item.get("mimeType") or row.get("mimeType") or "")
                            if task_type == "recorder"
                            else str(row.get("mimeType") or "")
                        ),
                        date_taken_ms=(
                            int(rec_item.get("recordedAtMs") or row.get("dateTakenMs") or 0)
                            if task_type == "recorder"
                            else int(row.get("dateTakenMs") or 0)
                        ),
                    )
                    if item_id == archive_item_id and action in ("redownload", "overwrite"):
                        archive_committed = archive_candidate
                        if task_type == "sms":
                            ledger.clear_sms_thread_cache(task_id)
                    resolved_ids.add(item_id)
                    sid = "sidecar:" + item_id
                    if sid in media_sides and sid not in explicit_ids and action != "copy":
                        _, side_host = self._service._sync_runner.resolve_synced_item_paths(task, media_sides[sid])
                        if not side_host.exists() and not side_host.is_symlink():
                            try:
                                repair_side(sid, "redownload")
                            except TaskCancelledError:
                                raise
                            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                                if getattr(exc, "code", "") == "AUTH_EXPIRED":
                                    raise
                                failed_errors[sid] = str(exc)[:300]
                                stats["failed"] += 1
                    # A verified restoration of the shared physical attachment also
                    # fixes the other rows that assert precisely the same file identity.
                    if (
                        compatible_note_att_owners
                        and actual_name == fname
                        and Path(res.get("path") or "") == host_path
                        and int(res.get("fileSize", res["bytes"])) == note_att_size
                        and str(res.get("diskSha1") or res["sha1"]).strip().lower() == note_att_sha1
                    ):
                        resolved_ids.update(compatible_note_att_owners)
                    if res["status"] == "downloaded":
                        stats["downloaded"] += 1
                        stats["bytes"] += int(res["bytes"])
                    else:
                        stats["skipped"] += 1
                except ItemDeletedOnCloudError:
                    purge_staging_parts(host_path.parent, item_ids={item_id})
                    local_exists = host_path.exists() or host_path.is_symlink()
                    if not local_exists:
                        ledger.delete_synced_items(task_id, [item_id])
                        pruned_ids.add(item_id)
                    else:
                        ledger.mark_items_cloud_deleted(task_id, [item_id], deleted=True)
                        deleted_local_kept_ids.add(item_id)
                    stats["skipped"] += 1
                except Exception as exc:
                    if classify_item_exception(exc) == "raise":
                        raise
                    stats["failed"] += 1
                    if isinstance(exc, (E2eeError, MiCloudError)):
                        failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                    else:
                        failed_errors[item_id] = f"补拉失败：{exc}"[:300]
        finally:
            if resolved_ids or pruned_ids or deleted_local_kept_ids or failed_errors or copied_canonical_notes:
                try:
                    existing_report = ledger.get_verify_report(task_id, include_items=True)
                    if existing_report is not None:
                        new_items: list[dict[str, Any]] = []
                        resolved_items: list[dict[str, Any]] = []
                        pruned_items: list[dict[str, Any]] = []
                        for it in existing_report.get("items") or []:
                            iid = str(it.get("itemId") or "")
                            if iid in resolved_ids:
                                resolved_items.append(it)
                                continue
                            if iid in pruned_ids:
                                pruned_items.append(it)
                                continue
                            if iid in deleted_local_kept_ids:
                                item_copy = dict(it)
                                item_copy["cloudDeleted"] = True
                                item_copy["defaultAction"] = "skip"
                                item_copy["error"] = (
                                    "云端录音已删除（50202），无法补拉；本地文件已保留"
                                    if task_type == "recorder"
                                    else (
                                        "云端文件已删除或不可用，无法补拉；本地文件已保留"
                                        if task_type == "drive"
                                        else "云端文件已删除（50050），无法补拉；本地文件已保留"
                                    )
                                )
                                new_items.append(item_copy)
                                continue
                            if iid in copied_canonical_notes:
                                item_copy = dict(it)
                                item_copy["error"] = copied_canonical_notes[iid][:300]
                                new_items.append(item_copy)
                                continue
                            if iid in failed_errors:
                                item_copy = dict(it)
                                item_copy["error"] = failed_errors[iid][:300]
                                new_items.append(item_copy)
                                continue
                            new_items.append(it)
                        ledger.save_verify_report(
                            task_id,
                            _recompute_verify_counts(
                                existing_report,
                                new_items,
                                resolved_items=resolved_items,
                                pruned_items=pruned_items,
                            ),
                        )
                except sqlite3.Error:
                    pass

        self._service._update_progress(
            phase="repairing",
            currentFile="",
            processed=total,
            totalItems=total,
            percent=100.0,
        )
        msg = f"异常补拉完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
        notes: list[str] = []
        if archive_committed is not None and ledger.get_rebuild_committed(task_id):
            stale = self.mark_stale_archive_exports(ledger, task, task_type, archive_committed, archive_pmap)
            if stale:
                notes.append(f"{stale} 项导出需要重新同步或补拉")
        if copied_canonical_notes:
            notes.append(f"已另存副本并保留原异常项 {len(copied_canonical_notes)} 项")
        if pruned_ids:
            notes.append(f"已清理失效记录 {len(pruned_ids)} 项")
        if deleted_local_kept_ids:
            notes.append(f"云端已删除但保留本地文件 {len(deleted_local_kept_ids)} 项")
        if notes:
            msg += f"（{'，'.join(notes)}）"
        if stats["failed"] > 0:
            st_out = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
            return st_out, msg
        return "succeeded", msg
