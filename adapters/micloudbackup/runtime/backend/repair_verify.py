"""Verification, archive baseline tracking, and repair entrypoints for MiCloudBackup."""

from __future__ import annotations

import bisect
import hashlib
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudClient, MiCloudError
from calllog import render_calllog_csv
from drive import (
    EMPTY_SHA1,
    check_drive_item_exists_on_cloud,
)
from gallery import (
    TaskCancelledError,
    _file_sha1_cancellable,
    check_item_exists_on_cloud,
)
from ledger import AccountLedger
from recorder import check_recorder_item_exists_on_cloud
from repair_executor import execute_repair_body
from sms import (
    build_sms_conversation_markdowns,
    render_sms_csv,
)
from structured_io import (
    read_existing_json_file,
    validate_existing_archive_payload,
)
from sync_common import (
    _compute_progress_percent,
    _infer_media_type,
)
from task_rules import (
    STRUCTURED_TASK_TYPES,
    _is_strict_subpath,
    _now_ts,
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
        return execute_repair_body(
            self,
            _recompute_verify_counts,
            task=task,
            client=client,
            ledger=ledger,
            gallery_keys=gallery_keys,
            album_names=album_names,
            actions=actions,
            cancel_event=cancel_event,
            stats=stats,
        )
