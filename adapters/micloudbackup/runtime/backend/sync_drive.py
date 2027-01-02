"""MiCloud Drive item processing and sync execution for MiCloudBackup."""

from __future__ import annotations

import collections
import json
import logging
import threading
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudClient, MiCloudError
from drive import (
    DRIVE_ROOT_FOLDER_ID,
    DRIVE_SYNC_CURSOR_KEY,
    EMPTY_SHA1,
    MAX_DRIVE_TREE_DEPTH,
    allocate_drive_path_segments,
    archive_drive_file_to_history,
    download_drive_file,
    drive_node_definitely_unavailable,
    drive_parent_id,
    relocate_or_copy_drive_file,
    resolve_drive_tree_rel_path,
    sync_drive_records_ex,
)
from gallery import (
    TaskCancelledError,
    _choose_final_path,
    _file_sha1_cancellable,
    purge_staging_parts,
    safe_date_taken_ms as _safe_date_taken_ms,
)
from ledger import AccountLedger
from paths import (
    DRIVE_HISTORY_DIR_NAME,
    VALID_DRIVE_SYNC_MODES,
    is_drive_disambiguated_name,
)
from sync_common import (
    _DrivePathClaims,
    _compute_progress_percent,
    _drive_rel_key,
    _drive_segment_map,
    _shared_drive_paths,
    format_run_summary,
    make_item_progress_emitter,
    run_item_with_retry,
)
from task_rules import (
    _failed_item_in_scope,
    _is_preserved_rebuild_failure_row,
)


class SyncDriveMixin:
    """MiCloud Drive sync methods mixed into SyncRunner."""

    def process_single_drive_file(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        item: dict[str, Any],
        rel_segs: tuple[str, ...],
        top_folder_id: str,
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = False,
        shared_previous_paths: set[tuple[str, ...]] | None = None,
        path_claims: _DrivePathClaims | None = None,
        folder_ids: Collection[str] = (),
        preloaded_synced_rows: Mapping[str, dict[str, Any]] | None = None,
        has_rebuild_choices: bool | None = None,
    ) -> None:
        task_id = str(task["id"])
        file_id = str(item.get("id") or "").strip()
        if not file_id or not rel_segs:
            return
        sync_mode = str(task.get("driveSyncMode") or "smart").strip()
        if sync_mode not in VALID_DRIVE_SYNC_MODES:
            sync_mode = "smart"
        sha1 = str(item.get("sha1") or "").strip().lower()
        size = max(0, int(item.get("size") or 0))
        if size == 0 and not sha1:
            sha1 = EMPTY_SHA1
        target_key = "/".join(rel_segs)
        if has_rebuild_choices is False:
            choice = None
        else:
            choice = self.release_if_renamed_keep_local(
                ledger, task, file_id, ledger.get_rebuild_decision(task_id, file_id), target_key,
            )
            if self.skip_retained(
                ledger, task_id, file_id, top_folder_id or DRIVE_ROOT_FOLDER_ID, choice, sha1, stats,
                path=choice["actualPath"] if choice and choice["actualPath"] else target_key,
            ):
                return
        if choice:
            rel_segs = tuple(choice["actualPath"].split("/"))
        modify_time_ms = _safe_date_taken_ms(item.get("modifyTimeMs") or item.get("modifyTime"))
        rel_path_display = "/".join(rel_segs)
        file_name = rel_segs[-1]
        task_target_dir = str(task["targetDir"]).rstrip("/")
        target_logical = f"{task_target_dir}/{rel_path_display}"
        self._service._prepare_pending_root_for_write(task, target_logical, consume=False)
        parent_logical = target_logical.rsplit("/", 1)[0]

        _emit_drive_progress = make_item_progress_emitter(
            self._service._update_progress,
            stats,
            total_items=total_items,
            allow_complete=allow_complete,
            default_phase="downloading",
            default_current_file=rel_path_display,
            default_file_total=size,
        )

        def _regular_sha1_matches(path: Path, accepted: set[str]) -> bool:
            if not accepted or path.is_symlink() or not path.exists() or not path.is_file():
                return False
            try:
                return _file_sha1_cancellable(path, cancel_event) in accepted
            except TaskCancelledError:
                raise
            except OSError:
                return False

        if preloaded_synced_rows is not None:
            prev_row = preloaded_synced_rows.get(file_id)
        else:
            prev_row = ledger.get_synced_item(task_id, file_id)
        prev_shared = bool(prev_row and shared_previous_paths and
                           _drive_rel_key(str(prev_row["relPath"])) in shared_previous_paths)
        target_host: Path | None = None
        if prev_row is not None:
            prev_rel = str(prev_row.get("relPath") or "").strip()
            prev_sha1 = str(prev_row.get("sha1") or "").strip().lower()
            prev_disk_sha1 = str(prev_row.get("diskSha1") or prev_sha1).strip().lower()
            prev_accepted = {s for s in (prev_sha1, prev_disk_sha1) if s}
            same_content = (prev_sha1 == sha1 and bool(sha1)) or (
                not sha1 and not prev_sha1 and int(prev_row.get("sizeBytes") or 0) == size
            )
            if same_content and prev_rel == rel_path_display and not prev_row.get("cloudDeleted"):
                if not prev_shared:
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_logical)
                if _regular_sha1_matches(target_host, prev_accepted):
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return

        if target_host is None:
            _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_logical)
        dest_dir = target_host.parent

        prefix = _drive_rel_key(rel_path_display)[:-1]
        # A rebuilt copy stays in its confirmed directory after a cloud move.
        # Its basename must never consult or claim a slot in the new parent.
        parent_id = (path_claims.parent_for_prefix(prefix, folder_ids)
                     if choice and path_claims is not None else drive_parent_id(item))

        def _allowed(path: Path) -> bool:
            rel = "/".join((*rel_segs[:-1], path.name))
            return ((has_rebuild_choices is False or not ledger.is_rebuild_path_retained(task_id, rel, item_id=file_id))
                    and (not choice or rel == choice["actualPath"])
                    and (path_claims is None or path_claims.allows(parent_id, file_id, prefix, path)))

        def _record(**kwargs: Any) -> None:
            if path_claims is not None:
                path_claims.remember(parent_id, file_id, str(kwargs["rel_path"]))
            ledger.record_synced_item(**kwargs)

        def _ensure_dir() -> Path:
            self._service._prepare_pending_root_for_write(task, parent_logical)
            _, resolved = self._service.sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
            return resolved

        if prev_row is not None:

            prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, prev_host = self.resolve_synced_item_paths(task, prev_row)
                except SecurityBoundaryError:
                    prev_host = None

            # Case B: Same content, moved or renamed on cloud.
            if same_content and prev_rel != rel_path_display:
                target_accepted = {s for s in (sha1, prev_disk_sha1) if s}
                if _allowed(target_host) and _regular_sha1_matches(target_host, target_accepted):
                    if (
                        sync_mode in ("smart", "strict")
                        and not prev_shared
                        and prev_host is not None
                        and prev_host != target_host
                        and _regular_sha1_matches(prev_host, prev_accepted)
                    ):
                        try:
                            prev_host.unlink(missing_ok=True)
                        except OSError:
                            pass
                    _record(
                        task_id=task_id,
                        item_id=file_id,
                        album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                        is_shared=False,
                        file_name=file_name,
                        rel_path=rel_path_display,
                        size_bytes=size,
                        sha1=sha1 or prev_sha1,
                        disk_sha1=prev_disk_sha1 or sha1,
                        media_type="file",
                        mime_type="",
                        date_taken_ms=modify_time_ms,
                    )
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                if prev_host is not None and _regular_sha1_matches(prev_host, prev_accepted):
                    try:
                        dest_logical = target_logical
                        dest_name = file_name
                        dest_rel = rel_path_display
                        if target_host.exists() or target_host.is_symlink() or not _allowed(target_host):
                            chosen_p, already_match, _, _ = _choose_final_path(
                                dest_dir,
                                file_name,
                                file_id,
                                sha1,
                                extra_accepted_sha1s=prev_accepted,
                                path_allowed=_allowed,
                            )
                            dest_name = chosen_p.name
                            dest_rel = (
                                f"{rel_path_display.rsplit('/', 1)[0]}/{dest_name}"
                                if "/" in rel_path_display
                                else dest_name
                            )
                            dest_logical = f"{task_target_dir}/{dest_rel}"
                            if already_match:
                                if sync_mode in ("smart", "strict") and not prev_shared and prev_host != chosen_p:
                                    prev_host.unlink(missing_ok=True)
                                _record(
                                    task_id=task_id,
                                    item_id=file_id,
                                    album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                                    is_shared=False,
                                    file_name=dest_name,
                                    rel_path=dest_rel,
                                    size_bytes=size,
                                    sha1=sha1 or prev_sha1,
                                    disk_sha1=prev_disk_sha1 or sha1,
                                    media_type="file",
                                    mime_type="",
                                    date_taken_ms=modify_time_ms,
                                )
                                stats["skipped"] += 1
                                _emit_drive_progress()
                                return
                        self._service._prepare_pending_root_for_write(task, dest_logical)
                        relocate_or_copy_drive_file(
                            self._service.sandbox,
                            prev_host,
                            dest_logical,
                            keep_source=(sync_mode == "append_only" or prev_shared),
                            overwrite_dst=False,
                            cancel_event=cancel_event,
                        )
                        _record(
                            task_id=task_id,
                            item_id=file_id,
                            album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                            is_shared=False,
                            file_name=dest_name,
                            rel_path=dest_rel,
                            size_bytes=size,
                            sha1=sha1 or prev_sha1,
                            disk_sha1=prev_disk_sha1 or sha1,
                            media_type="file",
                            mime_type="",
                            date_taken_ms=modify_time_ms,
                        )
                        stats["skipped"] += 1
                        _emit_drive_progress()
                        return
                    except TaskCancelledError:
                        raise
                    except Exception as exc:
                        self._service._log(
                            logging.WARNING,
                            "drive_relocate_fallback_download",
                            task_id=task_id,
                            file_id=file_id,
                            exc_type=type(exc).__name__,
                        )

        # Case C / D: Content modified or new file.
        is_content_update = prev_row is not None and (
            (str(prev_row.get("sha1") or "").strip().lower() != sha1)
            if (sha1 or str(prev_row.get("sha1") or "").strip())
            else (int(prev_row.get("sizeBytes") or 0) != size)
        )
        force_target: Path | None = None
        repair_mode: str | None = None
        before_commit_hook: Callable[[Path], None] | None = None
        before_replace_hook: Callable[[Path], None] | None = None
        pending_archive: dict[str, Path | None] = {"path": None, "live_path": None}
        post_commit_prev_host: Path | None = None
        post_commit_prev_rel = ""
        post_commit_prev_accepted: set[str] = set()

        def _same_regular_file_bytes(
            path_a: Path,
            path_b: Path,
            *,
            check_cancel: threading.Event | None = None,
        ) -> bool:
            if (
                path_a.is_symlink()
                or path_b.is_symlink()
                or not path_a.is_file()
                or not path_b.is_file()
            ):
                return False
            try:
                if path_a.stat().st_size != path_b.stat().st_size:
                    return False
                return (
                    _file_sha1_cancellable(path_a, check_cancel)
                    == _file_sha1_cancellable(path_b, check_cancel)
                )
            except TaskCancelledError:
                raise
            except OSError:
                return False

        def _rollback_uncommitted_archive() -> None:
            archived_path = pending_archive["path"]
            live_path = pending_archive["live_path"]
            if archived_path is None or live_path is None:
                return
            if not _same_regular_file_bytes(live_path, archived_path, check_cancel=None):
                return
            try:
                archived_path.unlink(missing_ok=True)
            except OSError:
                return
            pending_archive["path"] = None
            pending_archive["live_path"] = None
            try:
                _, hist_root_host = self._service.sandbox.normalize_logical_and_host_path(
                    f"{task_target_dir.rstrip('/')}/{DRIVE_HISTORY_DIR_NAME}"
                )
                cur = archived_path.parent
                while cur != cur.parent:
                    if cur.is_symlink() or not cur.is_dir():
                        break
                    cur.rmdir()
                    if cur == hist_root_host:
                        break
                    cur = cur.parent
            except (SecurityBoundaryError, OSError):
                pass
        if is_content_update and prev_row is not None:
            prev_rel = str(prev_row.get("relPath") or "").strip()
            prev_sha1 = str(prev_row.get("sha1") or "").strip().lower()
            prev_disk_sha1 = str(prev_row.get("diskSha1") or prev_sha1).strip().lower()
            prev_accepted = {s for s in (prev_sha1, prev_disk_sha1) if s}
            resolved_prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, resolved_prev_host = self.resolve_synced_item_paths(task, prev_row)
                except SecurityBoundaryError:
                    resolved_prev_host = None
            target_exists = target_host.exists() or target_host.is_symlink()
            in_place_path: Path | None = None
            in_place_rel = ""
            if prev_rel == rel_path_display:
                in_place_path = target_host
                in_place_rel = rel_path_display
            elif (
                target_exists
                and resolved_prev_host is not None
                and resolved_prev_host.parent == target_host.parent
                and is_drive_disambiguated_name(resolved_prev_host.name, file_name, file_id)
            ):
                in_place_path = resolved_prev_host
                in_place_rel = prev_rel

            if in_place_path is not None and not prev_shared and _allowed(in_place_path):
                if sync_mode in ("smart", "append_only"):
                    def _archive_before_commit(
                        final_path: Path,
                        *,
                        _in_place_rel: str = in_place_rel,
                    ) -> None:
                        # Archive only AFTER the new cloud version is downloaded and SHA-1 verified.
                        if final_path.exists() and not final_path.is_symlink() and final_path.is_file():
                            prev_archived = pending_archive["path"]
                            if (
                                prev_archived is not None
                                and pending_archive["live_path"] == final_path
                                and _same_regular_file_bytes(
                                    final_path, prev_archived, check_cancel=cancel_event
                                )
                            ):
                                return
                            archive_fn = self._service._op(
                                "archive_drive_file_to_history", archive_drive_file_to_history
                            )
                            archived = archive_fn(
                                self._service.sandbox,
                                task_target_dir,
                                final_path,
                                _in_place_rel,
                                cancel_event=cancel_event,
                                keep_source=True,
                            )
                            pending_archive["path"] = archived
                            pending_archive["live_path"] = final_path

                    def _verify_live_matches_archive(final_path: Path) -> None:
                        archived_path = pending_archive["path"]
                        live_path = pending_archive["live_path"]
                        if archived_path is None:
                            if final_path.exists() or final_path.is_symlink():
                                raise MiCloudError(
                                    "REPAIR_TARGET_EXISTS",
                                    "同步期间本地文件已变更，已保留当前本地文件，请稍后重试",
                                    409,
                                )
                            return
                        if (
                            live_path != final_path
                            or not _same_regular_file_bytes(
                                final_path, archived_path, check_cancel=cancel_event
                            )
                        ):
                            raise MiCloudError(
                                "REPAIR_TARGET_EXISTS",
                                "同步期间本地文件已变更，已保留当前本地文件与历史归档，请稍后重试",
                                409,
                            )

                    before_commit_hook = _archive_before_commit
                    before_replace_hook = _verify_live_matches_archive
                    force_target = in_place_path
                    repair_mode = "overwrite"
                else:
                    force_target = in_place_path
                    repair_mode = "overwrite"
            else:
                # Path changed (rename/move) with modified content: let _choose_final_path pick
                # target or a disambiguated path without ever overwriting an unrelated/retained file.
                post_commit_prev_host = resolved_prev_host
                post_commit_prev_rel = prev_rel
                post_commit_prev_accepted = prev_accepted

        if choice and force_target is not None:
            # Check the bytes about to be replaced, after downloading and before archiving/publishing.
            archive = before_commit_hook

            def _guard_rebuild_copy(final_path: Path) -> None:
                self.check_rebuild_copy(final_path, prev_disk_sha1, cancel_event)
                if archive is not None:
                    archive(final_path)

            before_commit_hook = _guard_rebuild_copy

        known_disk_sha1s = set() if is_content_update else ledger.find_known_disk_sha1s(file_id)
        committed = False

        def _attempt_drive(_attempt: int, _on_chunk_bytes: Callable[[int], None]) -> None:
            nonlocal committed
            res = download_drive_file(
                client,
                file_id=file_id,
                expected_sha1=sha1,
                expected_size=size,
                modify_time_ms=modify_time_ms,
                micloud_keys=micloud_keys,
                sandbox=self._service.sandbox,
                dest_dir=dest_dir,
                final_filename=file_name,
                ensure_dest_dir=_ensure_dir,
                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                cancel_event=cancel_event,
                on_bytes=_on_chunk_bytes,
                known_disk_sha1s=set() if is_content_update else known_disk_sha1s,
                force_target_path=force_target,
                repair_mode=repair_mode,
                before_commit_hook=before_commit_hook,
                before_replace_hook=before_replace_hook,
                path_allowed=_allowed,
            )
            committed = True
            actual_name = str(res.get("fileName") or file_name)
            if actual_name != file_name and "/" in rel_path_display:
                actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
            else:
                actual_rel_path = actual_name if actual_name != file_name else rel_path_display
            actual_host_path = Path(res["path"])
            if (
                post_commit_prev_host is not None
                and not prev_shared
                and post_commit_prev_host != actual_host_path
                and _regular_sha1_matches(post_commit_prev_host, post_commit_prev_accepted)
            ):
                if sync_mode == "smart":
                    try:
                        archive_fn = self._service._op(
                            "archive_drive_file_to_history", archive_drive_file_to_history
                        )
                        archive_fn(
                            self._service.sandbox,
                            task_target_dir,
                            post_commit_prev_host,
                            post_commit_prev_rel,
                            cancel_event=cancel_event,
                        )
                    except (MiCloudError, SecurityBoundaryError, FileNotFoundError, OSError) as exc:
                        self._service._log(
                            logging.WARNING,
                            "drive_prev_archive_failed",
                            task_id=task_id,
                            file_id=file_id,
                            exc_type=type(exc).__name__,
                        )
                elif sync_mode == "strict":
                    try:
                        post_commit_prev_host.unlink(missing_ok=True)
                    except OSError:
                        pass
            _record(
                task_id=task_id,
                item_id=file_id,
                album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                is_shared=False,
                file_name=actual_name,
                rel_path=actual_rel_path,
                size_bytes=int(res.get("fileSize", res["bytes"])),
                sha1=str(res["sha1"]),
                disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                media_type="file",
                mime_type="",
                date_taken_ms=modify_time_ms,
            )
            if res["status"] == "downloaded":
                stats["downloaded"] += 1
                stats["bytes"] += int(res["bytes"])
            else:
                stats["skipped"] += 1
            _emit_drive_progress(bytes_val=stats["bytes"])

        def _on_drive_deleted() -> None:
            if not self._service._task_store.staging_cleanup_touches_pending_root(task, parent_logical):
                purge_staging_parts(dest_dir, item_ids={file_id})

        payload_with_rel = dict(item)
        payload_with_rel["_relSegs"] = list(rel_segs)
        payload_with_rel["_topFolderId"] = top_folder_id
        try:
            run_item_with_retry(
                attempt_fn=_attempt_drive,
                cancel_event=cancel_event,
                retry_backoff_sec=self._service._retry_backoff_sec,
                emit_progress=_emit_drive_progress,
                stats=stats,
                ledger=ledger,
                task_id=task_id,
                item_id=file_id,
                album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
                is_shared=False,
                file_name=file_name,
                item_json=json.dumps(payload_with_rel, ensure_ascii=False),
                file_total=size,
                throttle_sec=0.25,
                emit_before_attempt=True,
                on_deleted=_on_drive_deleted,
                fatal_micloud_codes=("AUTH_EXPIRED", "DRIVE_PRIVACY_WITHDRAWN"),
                non_retryable_micloud_codes=(
                    "STAGING_DIR_UNSAFE",
                    "REPAIR_TARGET_EXISTS",
                    "DRIVE_TARGET_UNSAFE",
                    "REBUILD_COPY_CHANGED",
                ),
            )
        finally:
            if not committed:
                _rollback_uncommitted_archive()


    def execute_drive_job(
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
        micloud_keys = self._service._micloud_key_map(account_id)
        if mode == "repair":
            actions = list(extra_data.get("actions") or [])
            status, message = self._service._run_repair_body(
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
            handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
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
            self._service._update_progress(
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
                self._service._process_single_drive_file(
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
            status, message = format_run_summary(stats, mode="retry_failed")
        else:
            self._service._task_store.safe_cleanup_stale_staging(str(task.get("targetDir") or ""), "", task=task)
            self._service._update_progress(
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
                self._service._update_progress(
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
                self._service._update_progress(
                    phase="downloading" if total_items > 0 else "scanning",
                    processed=0,
                    totalItems=total_items,
                    percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
                )
                handled_incomplete = self.reclassify_incomplete_rebuild_items(task, ledger, cancel_event, stats)
                for node, rel_segs, top_fid in eligible_files:
                    if cancel_event.is_set():
                        raise TaskCancelledError("任务已停止")
                    if str(node.get("id") or "") in handled_incomplete:
                        continue
                    self._service._process_single_drive_file(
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
                status, message = format_run_summary(stats, done_verb="新增")
        return status, message
