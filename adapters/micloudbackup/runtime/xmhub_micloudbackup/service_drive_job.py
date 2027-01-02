"""MiCloud Drive task execution mixin."""

from __future__ import annotations



import collections
import threading
from typing import Any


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
from xmhub_micloudbackup.drive import (
    DRIVE_ROOT_FOLDER_ID,
    DRIVE_SYNC_CURSOR_KEY,
    MAX_DRIVE_TREE_DEPTH,
    allocate_drive_path_segments,
    drive_node_definitely_unavailable,
    drive_parent_id,
    resolve_drive_tree_rel_path,
    sync_drive_records_ex,
)
from xmhub_micloudbackup.gallery import (
    TaskCancelledError,
)
from xmhub_micloudbackup.ledger import AccountLedger






import sys


from xmhub_micloudbackup.service_helpers import (
    _DrivePathClaims,
    _compute_progress_percent,
    _drive_rel_key,
    _drive_segment_map,
    _failed_item_in_scope,
    _is_preserved_rebuild_failure_row,
    _shared_drive_paths,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceDriveJobMixin:
    """MiCloud Drive task execution mixin."""

    def _execute_drive_job(
        self,
        *,
        task: dict[str, Any],
        task_id: str,
        account_id: str,
        mode: str,
        extra_data: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> tuple[str, str]:
        status = "succeeded"
        message = ""
        micloud_keys = self._micloud_key_map(account_id)
        if mode == "repair":
            actions = list(extra_data.get("actions") or [])
            status, message = self._run_repair_body(
                task=task,
                client=client,
                ledger=ledger,
                gallery_keys=micloud_keys,
                album_names={},
                actions=actions,
                cancel_event=cancel_event,
                stats=stats,
            )
        elif mode == "retry_failed":
            old_rows = ledger.iter_synced_items(task_id)
            shared_previous_paths = _shared_drive_paths(old_rows)
            handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
            raw_failed_rows = [
                r for r in ledger.list_failed_items(task_id, include_payload=True, limit=500, include_conflicts=False)
                if str(r["itemId"]) not in handled_incomplete
            ]
            all_nodes = ledger.list_drive_nodes(task_id)
            folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
            node_map = {str(n["id"]): n for n in all_nodes}
            segment_map = _drive_segment_map(ledger, task_id, all_nodes, old_rows) if all_nodes else {}
            path_claims = _DrivePathClaims(ledger, task_id, old_rows)
            eligible_rows: list[tuple[dict[str, Any], dict[str, Any] | None, tuple[str, ...] | None, str, bool]] = []
            for row in raw_failed_rows:
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                item = node_map.get(str(row["itemId"]))
                if _is_preserved_rebuild_failure_row(row, drive_item_missing=(item is None)):
                    eligible_rows.append((row, item, None, "", True))
                    continue
                if item is None:
                    eligible_rows.append((row, None, None, "", False))
                    continue
                rel_segs, top_fid = resolve_drive_tree_rel_path(item, folder_map, segment_map)
                if rel_segs and not _failed_item_in_scope(task, row, drive_top_folder_id=top_fid):
                    ledger.remove_failed_item(task_id, str(row["itemId"]))
                    continue
                eligible_rows.append((row, item, rel_segs, top_fid, False))
            total_items = len(eligible_rows) + len(handled_incomplete)
            self._update_progress(
                phase="downloading" if total_items > 0 else "preparing",
                processed=len(handled_incomplete),
                totalItems=total_items,
                percent=0.0 if eligible_rows else 100.0,
            )
            for row, item, rel_segs, top_fid, is_retained in eligible_rows:
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                if is_retained:
                    stats["failed"] += 1  # Keep unresolved conflicts; retry known copies via normal checks.
                    continue
                if item is None:
                    stats["skipped"] += 1
                    continue
                if not rel_segs:
                    if drive_node_definitely_unavailable(item, node_map):
                        ledger.remove_failed_item(task_id, str(row["itemId"]))
                    stats["skipped"] += 1
                    continue
                self._process_single_drive_file(
                    task=task,
                    client=client,
                    ledger=ledger,
                    micloud_keys=micloud_keys,
                    item=item,
                    rel_segs=rel_segs,
                    top_folder_id=top_fid,
                    cancel_event=cancel_event,
                    stats=stats,
                    total_items=total_items,
                    shared_previous_paths=shared_previous_paths,
                    path_claims=path_claims,
                    folder_ids=folder_map.keys(),
                )
            if stats["failed"] > 0:
                status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
            message = f"失败项重试完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，仍失败 {stats['failed']}"
        else:
            self._safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
            self._update_progress(
                phase="scanning",
                processed=0,
                totalItems=None,
                percent=None,
            )
            cur_token = ledger.get_cursor(task_id, DRIVE_SYNC_CURSOR_KEY)
            if cur_token == "0":
                cur_token = ""
            reconcile_token = ledger.get_drive_local_reconcile_token(task_id)
            has_segments = ledger.has_drive_path_segments(task_id)
            old_rows: list[dict[str, Any]] | None = None
            if not has_segments:
                old_rows = ledger.iter_synced_items(task_id)
                if old_rows:
                    old_nodes = ledger.list_drive_nodes(task_id)
                    if old_nodes:
                        _drive_segment_map(ledger, task_id, old_nodes, old_rows)
                        has_segments = ledger.has_drive_path_segments(task_id)
                        reconcile_token = ledger.get_drive_local_reconcile_token(task_id)
            needs_local_reconcile = bool(reconcile_token)
            rebuilt = ledger.get_rebuild_committed(task_id)
            try:
                changes, next_token, truncated = sync_drive_records_ex(
                    client, sync_token=cur_token, cancel_event=cancel_event,
                    reject_ambiguous_empty=rebuilt,
                )
            except MiCloudError as exc:
                if not cur_token or exc.code != "DRIVE_CONTENT_METADATA_INCOMPLETE":
                    raise
                # A rename-only delta may omit content metadata. Get a fresh inventory
                # before modifying the node cache, the ledger, or the retained copy.
                changes, next_token, truncated = sync_drive_records_ex(
                    client, cancel_event=cancel_event, require_full_metadata=True, reject_ambiguous_empty=True,
                )
                if truncated:
                    raise exc
                cur_token = ""

            if (
                cur_token
                and not truncated
                and not changes
                and has_segments
                and not needs_local_reconcile
                and ledger.count_failed(task_id) == 0
            ):
                if not cancel_event.is_set() and next_token != cur_token:
                    ledger.set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, next_token)
                self._update_progress(
                    phase="scanning",
                    processed=0,
                    totalItems=0,
                    percent=100.0,
                )
                message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"
            else:
                drive_scope = str(task.get("driveScope") or "all")
                selected_fids = {
                    str(fid).strip() for fid in (task.get("selectedDriveFolderIds") or []) if str(fid).strip()
                }
                include_root = bool(task.get("includeDriveRootFiles", drive_scope == "all"))
                deleted_ids: list[str] = []
                active_ids: list[str] = []
                eligible_files: list[tuple[dict[str, Any], tuple[str, ...], str]] = []
                has_rebuild_choices = ledger.has_rebuild_choices(task_id)

                if cur_token and has_segments and not needs_local_reconcile:
                    changed_ids = {
                        str(n.get("id") or "").strip()
                        for n in changes
                        if isinstance(n, dict) and str(n.get("id") or "").strip()
                    }
                    pre_folder_ids = {
                        str(n["id"])
                        for n in ledger.get_drive_nodes_by_ids(task_id, changed_ids)
                        if n.get("type") == "folder"
                    } if changed_ids else set()
                    if changes:
                        ledger.upsert_drive_nodes(task_id, changes)
                    synced_paths = ledger.list_synced_item_paths(task_id)
                    path_owners: dict[tuple[str, ...], list[str]] = collections.defaultdict(list)
                    for iid, rel in synced_paths:
                        path_owners[_drive_rel_key(rel)].append(iid)
                    shared_previous_paths = {k for k, iids in path_owners.items() if len(iids) > 1}
                    shared_item_ids = {iid for iids in path_owners.values() if len(iids) > 1 for iid in iids}

                    node_map: dict[str, dict[str, Any]] = {
                        str(n["id"]): n for n in ledger.get_drive_nodes_by_ids(task_id, changed_ids)
                    }
                    changed_folder_ids = pre_folder_ids | {
                        nid for nid, n in node_map.items() if n.get("type") == "folder"
                    }
                    if changed_folder_ids:
                        for desc in ledger.list_drive_node_descendants(task_id, changed_folder_ids):
                            node_map[str(desc["id"])] = desc
                    failed_ids = ledger.list_failed_item_ids(task_id)
                    extra_ids = (failed_ids | shared_item_ids) - node_map.keys()
                    if extra_ids:
                        for extra_node in ledger.get_drive_nodes_by_ids(task_id, extra_ids):
                            node_map[str(extra_node["id"])] = extra_node

                    folder_map: dict[str, dict[str, Any]] = {
                        nid: n for nid, n in node_map.items() if n.get("type") == "folder"
                    }
                    seen_parents: set[str] = set(folder_map.keys()) | {DRIVE_ROOT_FOLDER_ID}
                    pending_parents = {
                        drive_parent_id(n) for n in node_map.values()
                    } - seen_parents
                    for _ in range(MAX_DRIVE_TREE_DEPTH):
                        if not pending_parents:
                            break
                        fetched_parents = ledger.get_drive_nodes_by_ids(task_id, pending_parents)
                        seen_parents.update(pending_parents)
                        next_parents: set[str] = set()
                        for fn in fetched_parents:
                            fn_id = str(fn["id"])
                            if fn.get("type") == "folder":
                                folder_map[fn_id] = fn
                                pid = drive_parent_id(fn)
                                if pid not in seen_parents:
                                    next_parents.add(pid)
                        pending_parents = next_parents

                    relevant_nodes_map = {**node_map, **folder_map}
                    relevant_nodes = list(relevant_nodes_map.values())
                    affected_parent_ids = {drive_parent_id(n) for n in relevant_nodes}
                    scoped_reservations = ledger.list_drive_path_segments(
                        task_id, parent_ids=affected_parent_ids,
                    )
                    segment_map, new_seg_rows = allocate_drive_path_segments(
                        relevant_nodes, scoped_reservations, None,
                    )
                    if new_seg_rows:
                        ledger.reserve_drive_path_segments(task_id, new_seg_rows)
                        scoped_reservations.extend(new_seg_rows)
                    path_claims = _DrivePathClaims(
                        ledger,
                        task_id,
                        preloaded_segments=scoped_reservations,
                        loaded_parents=affected_parent_ids,
                        physical_owners=path_owners,
                    )

                    for node in node_map.values():
                        if node.get("type") != "file":
                            continue
                        nid = str(node.get("id") or "")
                        rel_segs, top_fid = resolve_drive_tree_rel_path(node, folder_map, segment_map)
                        if rel_segs is None:
                            deleted_ids.append(nid)
                            continue
                        active_ids.append(nid)
                        if drive_scope == "selected":
                            if not top_fid:
                                if not include_root:
                                    continue
                            elif top_fid not in selected_fids:
                                continue
                        eligible_files.append((node, rel_segs, top_fid))

                    if deleted_ids:
                        ledger.mark_items_cloud_deleted(task_id, deleted_ids, deleted=True)
                    if active_ids:
                        ledger.mark_items_cloud_deleted(task_id, active_ids, deleted=False)
                    preloaded_synced_rows = ledger.get_synced_items_by_ids(
                        task_id, [str(n.get("id") or "") for n, _, _ in eligible_files],
                    )
                else:
                    if old_rows is None:
                        old_rows = ledger.iter_synced_items(task_id)
                    shared_previous_paths = _shared_drive_paths(old_rows)
                    if not cur_token and not truncated:
                        ledger.replace_drive_nodes(task_id, changes)
                    elif changes:
                        ledger.upsert_drive_nodes(task_id, changes)
                    all_nodes = ledger.list_drive_nodes(task_id)
                    folder_map = {str(n["id"]): n for n in all_nodes if n.get("type") == "folder"}
                    existing_segments = ledger.list_drive_path_segments(task_id)
                    segment_map, new_seg_rows = allocate_drive_path_segments(
                        all_nodes, existing_segments, old_rows,
                    )
                    if new_seg_rows:
                        ledger.reserve_drive_path_segments(task_id, new_seg_rows)
                        existing_segments.extend(new_seg_rows)
                    path_claims = _DrivePathClaims(
                        ledger, task_id, old_rows, preloaded_segments=existing_segments,
                    )

                    for node in all_nodes:
                        if node.get("type") != "file":
                            continue
                        nid = str(node.get("id") or "")
                        rel_segs, top_fid = resolve_drive_tree_rel_path(node, folder_map, segment_map)
                        if rel_segs is None:
                            deleted_ids.append(nid)
                            continue
                        active_ids.append(nid)
                        if drive_scope == "selected":
                            if not top_fid:
                                if not include_root:
                                    continue
                            elif top_fid not in selected_fids:
                                continue
                        eligible_files.append((node, rel_segs, top_fid))

                    if not cur_token and not truncated:
                        ledger.mark_unlisted_items_cloud_deleted(task_id, active_ids)
                        # Only a complete full snapshot proves that a
                        # missing failure record is no longer eligible.
                        for iid in ledger.list_failed_item_ids(task_id) - set(active_ids):
                            ledger.remove_failed_item(task_id, iid)
                    elif deleted_ids:
                        ledger.mark_items_cloud_deleted(task_id, deleted_ids, deleted=True)
                    if active_ids:
                        ledger.mark_items_cloud_deleted(task_id, active_ids, deleted=False)
                    active_id_set = set(active_ids)
                    preloaded_synced_rows = {}
                    for row in old_rows:
                        iid = str(row["itemId"])
                        if iid in active_id_set and row.get("cloudDeleted"):
                            row = dict(row, cloudDeleted=False)
                        preloaded_synced_rows[iid] = row

                eligible_files.sort(key=lambda tup: "/".join(tup[1]))
                total_items = len(eligible_files)
                self._update_progress(
                    phase="downloading" if total_items > 0 else "scanning",
                    processed=0,
                    totalItems=total_items,
                    percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                )
                handled_incomplete = self._reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                for node, rel_segs, top_fid in eligible_files:
                    if cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    if str(node.get("id") or "") in handled_incomplete:
                        continue
                    self._process_single_drive_file(
                        task=task,
                        client=client,
                        ledger=ledger,
                        micloud_keys=micloud_keys,
                        item=node,
                        rel_segs=rel_segs,
                        top_folder_id=top_fid,
                        cancel_event=cancel_event,
                        stats=stats,
                        total_items=total_items,
                        allow_complete=(not truncated),
                        shared_previous_paths=shared_previous_paths,
                        path_claims=path_claims,
                        folder_ids=folder_map.keys(),
                        preloaded_synced_rows=preloaded_synced_rows,
                        has_rebuild_choices=has_rebuild_choices,
                    )
                if not cancel_event.is_set() and (not cur_token or next_token != cur_token):
                    ledger.set_cursor(task_id, DRIVE_SYNC_CURSOR_KEY, next_token)
                if not cancel_event.is_set() and not truncated and reconcile_token:
                    ledger.consume_drive_local_reconcile(task_id, reconcile_token)
                if stats["failed"] > 0:
                    status = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
                    label = "备份失败" if status == "failed" else "备份完成（部分失败）"
                    message = f"{label}：新增 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
                else:
                    message = f"备份完成：新增 {stats['downloaded']}，跳过 {stats['skipped']}"

        return status, message
