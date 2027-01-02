"""Verification run and structured repair cache prefetch methods."""

from __future__ import annotations



import bisect
import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

try:
    from hub import log_utils as _mcb_log_utils
except ImportError:  # pragma: no cover - isolated tests
    _mcb_log_utils = None  # type: ignore[assignment]

try:
    from hub.notification_reporter import HubNotificationReporter as _HubNotificationReporter
except ImportError:  # pragma: no cover - isolated tests
    _HubNotificationReporter = None  # type: ignore[assignment]


from xmhub_micloudbackup.auth import (
    MiCloudClient,
    MiCloudError,
)
from xmhub_micloudbackup.calllog import merge_calllog_records
from xmhub_micloudbackup.contacts import (
    fetch_contact_phone_map,
)
from xmhub_micloudbackup.drive import (
    EMPTY_SHA1,
    check_drive_item_exists_on_cloud,
)
from xmhub_micloudbackup.gallery import (
    TaskCancelledError,
    _file_sha1_cancellable,
    check_item_exists_on_cloud,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.notes import (
    NOTE_DEFAULT_FOLDER_LABEL,
)
from xmhub_micloudbackup.recorder import (
    check_recorder_item_exists_on_cloud,
)
from xmhub_micloudbackup.sms import (
    fetch_sms_threads_messages,
    list_locked_sms,
    merge_sms_records,
    sms_thread_fingerprint,
)
from xmhub_micloudbackup.structured_io import (
    assert_structured_json_within_limit,
    read_existing_json_file,
    validate_existing_archive_payload,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    _recompute_verify_counts,
    MAX_VERIFY_CLOUD_PROBES,
    MAX_VERIFY_REPORT_ITEMS,
    STRUCTURED_TASK_TYPES,
    SUSPECTED_CORRUPT_MIN_EXPECTED_BYTES,
    SUSPECTED_CORRUPT_RATIO,
    _compute_progress_percent,
    _infer_media_type,
    _now_ts,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceVerifyMixin:
    """Verification run and structured repair cache prefetch methods."""

    def _run_verify_body(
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
        self._update_progress(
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
            self._update_progress(
                phase="verifying",
                currentFile=fname,
                processed=idx,
                totalItems=total,
                percent=_compute_progress_percent(idx, total, allow_complete=False),
            )
            try:
                logical_path, host_path = self._resolve_synced_item_paths(task, row)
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
                    self._update_progress(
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
            canonical_file = self._archive_rel_path(ledger, task_id, t_type_verify)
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
                        raw_v = read_existing_json_file(self.sandbox, can_logical,
                                                        digest_update=digest.update if digest else None)
                        if raw_v is None:
                            if self._has_prior_archive_evidence(task_id, ledger, target_dir_v, t_type_verify):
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
        self._update_progress(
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



    def _prefetch_repair_structured_caches(
        self,
        *,
        task: dict[str, Any],
        task_id: str,
        task_type: str,
        client: MiCloudClient | None,
        ledger: AccountLedger,
        gallery_keys: dict[int, bytes],
        actions: list[dict[str, Any]],
        repair_needed: bool,
        cancel_event: threading.Event,
        stats: dict[str, int],
        archive_label: str,
        archive_key: str,
        archive_name: str | None,
        archive_item_id: str,
    ) -> dict[str, Any]:
        cached_note_folders: dict[str, str] | None = None
        cached_todos: list[dict[str, Any]] | None = None
        cached_contact_bundle: tuple[bytes, bytes] | None = None
        archive_existing: list[dict[str, Any]] | None = None
        archive_candidate: list[dict[str, Any]] | None = None
        archive_candidate_bytes: bytes | None = None
        archive_pmap: dict[str, str] = {}
        archive_error: MiCloudError | None = None
        if task_type in STRUCTURED_TASK_TYPES and client is not None and repair_needed:
            target_dir = str(task["targetDir"]).rstrip("/")
            if task_type == "contact" and any(str(e.get("itemId") or "") in ("contact:vcf", "contact:json") for e in actions):
                vcf_b, j_b, _, _ = self._fetch_validated_contact_bundle(client, cancel_event)
                cached_contact_bundle = (vcf_b, j_b)
            elif task_type in ("sms", "calllog"):
                master_action = next(
                    (str(e.get("action") or "") for e in actions if str(e.get("itemId") or "") == archive_item_id),
                    "",
                )
                repairing_master = master_action in ("redownload", "overwrite", "copy")
                archive_logical = f"{target_dir}/{archive_name}" if archive_name else None
                try:
                    existing, _ = self._read_archive_baseline(ledger, task_id, task_type, archive_name, archive_logical)
                    if existing is not None:
                        archive_existing = validate_existing_archive_payload(
                            existing, list_key=archive_key, logical_path=archive_logical,
                        )
                    elif archive_logical is not None and self._has_prior_archive_evidence(task_id, ledger, target_dir, task_type):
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
                        for th in _svc().list_sms_threads(
                            client,
                            cancel_event=cancel_event,
                            retry_backoff_sec=self._retry_backoff_sec,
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
                            retry_backoff_sec=self._retry_backoff_sec,
                        )
                        if bool(task.get("smsIncludeLocked", True)):
                            inc.extend(
                                list_locked_sms(
                                    client,
                                    gallery_keys,
                                    cancel_event=cancel_event,
                                    retry_backoff_sec=self._retry_backoff_sec,
                                )
                            )
                        archive_candidate = merge_sms_records(archive_existing or [], inc, archive_pmap)
                    else:
                        inc = _svc().list_calllogs(client, gallery_keys, cancel_event=cancel_event)
                        archive_candidate = merge_calllog_records(archive_existing or [], inc, archive_pmap)
                    archive_candidate_bytes = json.dumps(
                        {"count": len(archive_candidate), archive_key: archive_candidate},
                        ensure_ascii=False, indent=2,
                    ).encode("utf-8")
                    assert_structured_json_within_limit(archive_candidate_bytes, archive_logical)
            elif task_type == "note":
                if any(str(e.get("itemId") or "").startswith("note_md:") for e in actions):
                    try:
                        _, cached_note_folders = _svc().list_notes_and_folders(client, cancel_event=cancel_event)
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED":
                            raise
                        cached_note_folders = {"0": NOTE_DEFAULT_FOLDER_LABEL}
                if any(str(e.get("itemId") or "").startswith("todo:") for e in actions):
                    cached_todos = _svc().list_todos(client, gallery_keys, cancel_event=cancel_event)


        return {
            'cached_note_folders': cached_note_folders,
            'cached_todos': cached_todos,
            'cached_contact_bundle': cached_contact_bundle,
            'archive_existing': archive_existing,
            'archive_candidate': archive_candidate,
            'archive_candidate_bytes': archive_candidate_bytes,
            'archive_pmap': archive_pmap,
            'archive_error': archive_error,
        }

    def _flush_repair_results(
        self,
        *,
        task_id: str,
        task_type: str,
        ledger: AccountLedger,
        resolved_ids: list[str],
        pruned_ids: list[str],
        deleted_local_kept_ids: list[str],
        failed_errors: dict[str, str],
        copied_canonical_notes: dict[str, str],
    ) -> None:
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

