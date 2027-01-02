"""MiCloud Drive item and task execution methods."""

from __future__ import annotations



import json
import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping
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
from xmhub_micloudbackup.drive import (
    DRIVE_ROOT_FOLDER_ID,
    EMPTY_SHA1,
    download_drive_file,
    drive_parent_id,
    relocate_or_copy_drive_file,
)
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.gallery import (
    safe_date_taken_ms as _safe_date_taken_ms,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _choose_final_path,
    _file_sha1_cancellable,
    purge_staging_parts,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.paths import (
    DRIVE_HISTORY_DIR_NAME,
    VALID_DRIVE_SYNC_MODES,
    is_drive_disambiguated_name,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    MAX_ITEM_ATTEMPTS,
    _DrivePathClaims,
    _drive_rel_key,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceDriveSyncMixin:
    """MiCloud Drive item and task execution methods."""

    def _process_single_drive_file(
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
            choice = self._release_if_renamed_keep_local(
                ledger, task, file_id, ledger.get_rebuild_decision(task_id, file_id), target_key,
            )
            if self._skip_retained(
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
        self._prepare_pending_root_for_write(task, target_logical, consume=False)
        parent_logical = target_logical.rsplit("/", 1)[0]

        _emit_drive_progress = self._make_item_progress_emitter(
            stats,
            total_items,
            allow_complete,
            phase="downloading",
            current_file=rel_path_display,
            file_total=size,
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
                _, target_host = self.sandbox.normalize_logical_and_host_path(target_logical)
                if _regular_sha1_matches(target_host, prev_accepted):
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return

        if target_host is None:
            _, target_host = self.sandbox.normalize_logical_and_host_path(target_logical)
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
            self._prepare_pending_root_for_write(task, parent_logical)
            _, resolved = self.sandbox.ensure_host_dir(parent_logical, validate_new_segments=False)
            return resolved

        if prev_row is not None:
            prev_host: Path | None = None
            if prev_rel and prev_rel != rel_path_display:
                try:
                    _, prev_host = self._resolve_synced_item_paths(task, prev_row)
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
                        self._prepare_pending_root_for_write(task, dest_logical)
                        relocate_or_copy_drive_file(
                            self.sandbox,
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
                        self._log(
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
                _, hist_root_host = self.sandbox.normalize_logical_and_host_path(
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
                    _, resolved_prev_host = self._resolve_synced_item_paths(task, prev_row)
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
                            archived = _svc().archive_drive_file_to_history(
                                self.sandbox,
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
                self._check_rebuild_copy(final_path, prev_disk_sha1, cancel_event)
                if archive is not None:
                    archive(final_path)

            before_commit_hook = _guard_rebuild_copy

        known_disk_sha1s = set() if is_content_update else ledger.find_known_disk_sha1s(file_id)

        base_bytes = stats["bytes"]
        file_bytes_acc = 0
        progress_lock = threading.Lock()
        last_emit = 0.0

        def _on_chunk_bytes(delta: int) -> None:
            nonlocal file_bytes_acc, last_emit
            with progress_lock:
                file_bytes_acc += int(delta)
                now_m = time.monotonic()
                if now_m - last_emit < 0.25:
                    return
                last_emit = now_m
                cur_fb = file_bytes_acc
            _emit_drive_progress(file_bytes=cur_fb, bytes_val=base_bytes + cur_fb)

        last_exc: Exception | None = None
        committed = False
        try:
            for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                file_bytes_acc = 0
                last_emit = 0.0
                _emit_drive_progress(bytes_val=stats["bytes"])
                try:
                    res = download_drive_file(
                        client,
                        file_id=file_id,
                        expected_sha1=sha1,
                        expected_size=size,
                        modify_time_ms=modify_time_ms,
                        micloud_keys=micloud_keys,
                        sandbox=self.sandbox,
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
                                _svc().archive_drive_file_to_history(
                                    self.sandbox,
                                    task_target_dir,
                                    post_commit_prev_host,
                                    post_commit_prev_rel,
                                    cancel_event=cancel_event,
                                )
                            except (MiCloudError, SecurityBoundaryError, FileNotFoundError, OSError) as exc:
                                self._log(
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
                    return
                except ItemDeletedOnCloudError:
                    if not self._staging_cleanup_touches_pending_root(task, parent_logical):
                        purge_staging_parts(dest_dir, item_ids={file_id})
                    ledger.remove_failed_item(task_id, file_id)
                    stats["skipped"] += 1
                    _emit_drive_progress()
                    return
                except (TaskCancelledError, E2eeError) as exc:
                    if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                        raise
                    if isinstance(exc, TaskCancelledError):
                        raise
                    last_exc = exc
                    break
                except MiCloudError as exc:
                    if exc.code in ("AUTH_EXPIRED", "DRIVE_PRIVACY_WITHDRAWN"):
                        raise
                    last_exc = exc
                    if exc.code in ("STAGING_DIR_UNSAFE", "REPAIR_TARGET_EXISTS", "DRIVE_TARGET_UNSAFE", "REBUILD_COPY_CHANGED"):
                        break
                except SecurityBoundaryError:
                    raise
                except Exception as exc:
                    last_exc = exc
                _emit_drive_progress(bytes_val=stats["bytes"])
                if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                    cancel_event.wait(self._retry_backoff_sec * attempt)
        finally:
            if not committed:
                _rollback_uncommitted_archive()

        stats["failed"] += 1
        _emit_drive_progress()
        payload_with_rel = dict(item)
        payload_with_rel["_relSegs"] = list(rel_segs)
        payload_with_rel["_topFolderId"] = top_folder_id
        ledger.record_failed_item(
            task_id=task_id,
            item_id=file_id,
            album_id=top_folder_id or DRIVE_ROOT_FOLDER_ID,
            is_shared=False,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败"),
            attempts=attempt,
            item_json=json.dumps(payload_with_rel, ensure_ascii=False),
        )
