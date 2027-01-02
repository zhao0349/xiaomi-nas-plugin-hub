"""Rebuild ownership checks and single gallery/recorder item sync methods."""

from __future__ import annotations



import hashlib
import json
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

from xmhub_micloudbackup.rebuild import valid_sha1

from xmhub_micloudbackup.auth import (
    MiCloudClient,
    MiCloudError,
)
from xmhub_micloudbackup.audio_meta import render_recorder_sidecar
from xmhub_micloudbackup.xmp import render_xmp_sidecar
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.gallery import (
    safe_date_taken_ms as _safe_date_taken_ms,
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _file_sha1_cancellable,
    purge_staging_parts,
)
from xmhub_micloudbackup.ledger import AccountLedger, rebuild_scope
from xmhub_micloudbackup.paths import (
    VALID_RECORDER_CATEGORIES,
    compute_recorder_rel_path,
    compute_target_rel_path,
    is_drive_disambiguated_name,
    sanitize_album_dir_name,
    sanitize_media_filename,
    validate_private_album_target,
)
from xmhub_micloudbackup.structured_io import (
    atomic_write_bytes_file,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    MAX_ITEM_ATTEMPTS,
    _compute_progress_percent,
    _task_root_paths,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceMediaSyncMixin:
    """Rebuild ownership checks and single gallery/recorder item sync methods."""

    def _make_rebuild_ownership_checker(self, task: dict[str, Any], cancel_event: threading.Event):
        task_id = str(task["id"])
        account_id = str(task["accountId"])
        task_type = str(task.get("taskType") or "gallery")
        roots = {root: self._resolve_path_keys(root) for root in _task_root_paths(task)}
        with self._lock:
            account_gen = self._session_gens.get(account_id, 0)

        def check_ownership(root: str) -> None:
            with self._lock:
                if cancel_event.is_set() or self._stop_event.is_set():
                    raise TaskCancelledError("原位重建已停止")
                current = self._tasks.get(task_id)
                if (current is None or rebuild_scope(current) != rebuild_scope(task)
                        or self._session_gens.get(account_id, 0) != account_gen
                        or root not in roots or self._resolve_path_keys(root) != roots[root]):
                    raise MiCloudError("REBUILD_CHANGED", "账号、任务或目标目录已变化，请重新运行", 409)
                self._assert_no_cross_type_dir_conflict_locked(
                    task_id=task_id, task_type=task_type, target_dir=task["targetDir"],
                    private_eff=task.get("privateEffectivePath") or "",
                )

        return check_ownership

    @staticmethod
    def _release_if_renamed_keep_local(
        ledger: AccountLedger,
        task: dict[str, Any],
        item_id: str,
        choice: dict[str, str] | None,
        target_key: str,
        *,
        allow_dir_change: bool = True,
        primary_id: str = "",
        sidecar_suffix: str = "",
    ) -> dict[str, str] | None:
        if (choice and choice["action"] == "keep_local"
                and choice["relPath"].startswith("/") == target_key.startswith("/")
                and not ledger.choice_path_matches(choice["relPath"], target_key)):
            old_rel = choice["relPath"]
            old_parent, _, old_name = old_rel.rpartition("/")
            target_parent, _, target_name = target_key.rpartition("/")
            same_parent = (
                old_parent.startswith("/") == target_parent.startswith("/")
                and (
                    (not old_parent and not target_parent)
                    or (bool(old_parent and target_parent) and ledger.choice_path_matches(old_parent, target_parent))
                )
            )
            old_base = old_name
            target_base = target_name
            if sidecar_suffix:
                sfx = sidecar_suffix.casefold()
                if old_base.casefold().endswith(sfx) and target_base.casefold().endswith(sfx):
                    old_base = old_base[: -len(sidecar_suffix)]
                    target_base = target_base[: -len(sidecar_suffix)]
            if (same_parent or not allow_dir_change) and (
                old_base.casefold() == target_base.casefold()
                or is_drive_disambiguated_name(old_base, target_base, primary_id or item_id)
            ):
                return choice
            old_logical = old_rel if old_rel.startswith("/") else f"{str(task['targetDir']).rstrip('/')}/{old_rel}"
            old_local_id = "local:" + hashlib.sha256(old_logical.encode()).hexdigest()
            ledger.release_renamed_keep_local(str(task["id"]), item_id, old_local_id=old_local_id)
            return None
        return choice

    def _reclassify_incomplete_rebuild_items(
        self,
        task: dict[str, Any],
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> set[str]:
        task_id = str(task["id"])
        incomplete_ids = ledger.list_failed_item_ids(task_id, error_code="REBUILD_SOURCE_METADATA_INCOMPLETE")
        incomplete_ids.update(ledger.list_failed_item_ids(task_id, error_code="REBUILD_SIDECAR_PENDING"))
        if not incomplete_ids:
            return set()
        return self.rebuild_provider.reclassify_incomplete_items(
            task, ledger=ledger, item_ids=incomplete_ids, cancel=cancel_event,
            check_ownership=self._make_rebuild_ownership_checker(task, cancel_event),
            progress=self._update_progress, stats=stats,
        )

    @staticmethod
    def _skip_retained(ledger, task_id, item_id, album_id, choice, digest, stats, *, path=""):
        """A user's local original is not a verified cloud download. Never adopt it by name."""
        if choice and choice["action"] == "pending_conflict":
            stats["failed"] += 1
            return True
        kept = choice and choice["action"] == "keep_local"
        if not kept and not (path and ledger.is_rebuild_path_retained(task_id, path, item_id=item_id)):
            return False
        observed = choice["cloudSha1"] if kept else ""
        if kept and not valid_sha1(digest):
            # Unknown is not evidence that a previously observed conflict went away.
            pending = ledger.has_failed_item(task_id, item_id, "REBUILD_LOCAL_RETAINED")
            stats["failed" if pending else "skipped"] += 1
            return True
        changed = valid_sha1(digest) and observed != digest.lower()
        if changed or not kept:
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id,
                is_shared=False, file_name=(choice["relPath"] if kept else path).rsplit("/", 1)[-1],
                error_code="REBUILD_LOCAL_RETAINED", error_message="此路径已选择保留本地；云端版本或归属已变化，未写入。请保留本地文件并核对备份冲突。",
                attempts=0, item_json="{}")
            stats["failed"] += 1
        else:
            ledger.remove_failed_item(task_id, item_id)
            stats["skipped"] += 1
        return True

    def _apply_sidecar_choice(self, task, ledger, item_id, album_id, choice, payload, cancel, *, primary=None, event=None, shared=False) -> bool:
        """Sidecars aren't media ledger rows; their own keep-local/copy choices still survive."""
        digest = hashlib.sha1(payload).hexdigest()
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(ledger, task["id"], item_id, album_id, choice, digest, retained):
            return not retained["failed"]
        rel = choice["actualPath"]
        logical = rel if rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{rel}"
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        try:
            exists, actual = self._inspect_existing_structured_file(host)
            if primary and (not exists or actual != digest or choice["cloudSha1"] != digest):
                _, primary_host = self._resolve_synced_item_paths(task, primary)
                if not primary_host.is_file():
                    raise MiCloudError("REBUILD_COPY_CHANGED", "主文件缺失，未更新伴随文件。", 409)
                self._check_rebuild_copy(primary_host, primary["diskSha1"], cancel)
            if exists and actual == digest:
                if choice["cloudSha1"] != digest:
                    ledger.update_generated_copy_digest(task["id"], item_id, digest)
                ledger.remove_failed_item(task["id"], item_id)
                return True
            if exists and actual != choice["cloudSha1"]:
                raise MiCloudError("REBUILD_COPY_CHANGED", "伴随文件的本地副本已被修改，未覆盖。", 409)
            atomic_write_bytes_file(self.sandbox, logical, payload, cancel_event=cancel, overwrite=exists,
                before_commit_hook=lambda path: self._check_rebuild_copy(path, choice["cloudSha1"], cancel))
            ledger.update_generated_copy_digest(task["id"], item_id, digest)
            ledger.remove_failed_item(task["id"], item_id)
            return True
        except TaskCancelledError:
            raise
        except (OSError, MiCloudError) as exc:
            ledger.record_failed_item(task_id=task["id"], item_id=item_id, album_id=album_id, is_shared=shared,
                file_name=rel.rsplit("/", 1)[-1], error_code="REBUILD_COPY_CHANGED",
                error_message=str(exc), attempts=1, item_json=json.dumps(event or {}, ensure_ascii=False))
            return False

    @staticmethod
    def _check_rebuild_copy(host, disk_sha1, cancel_event):
        if (host.is_symlink() or (host.exists() and
                (not host.is_file() or _file_sha1_cancellable(host, cancel_event) != disk_sha1))):
            raise MiCloudError("REBUILD_COPY_CHANGED", "云端副本已被本地修改，未覆盖。请重新预览原位重建。", 409)

    def _attachment_copy_output(self, rel_path, row, host, cancel):
        """Only a copy still matching this item's recorded path and bytes is writable."""
        if not rel_path:
            return {}
        disk_sha1 = row.get("diskSha1") if row and row["relPath"] == rel_path else None
        def check(path):
            self._check_rebuild_copy(path, disk_sha1, cancel)
        if not host.exists() and not host.is_symlink():
            return {"force_target_path": host, "repair_mode": "redownload"}
        check(host)
        return {"force_target_path": host, "repair_mode": "overwrite", "before_commit_hook": check}

    def _rebuild_media_output(self, task, ledger, item_id, choice, default_rel, sidecar, cancel_event):
        """Use the verified copy, including its parent, for future cloud versions."""
        if not ledger.get_rebuild_committed(task["id"]):
            return None, {}
        row = ledger.get_synced_item(task["id"], item_id)
        rel = choice["actualPath"] if choice else row["relPath"] if row else default_rel
        if rel.startswith("/") != default_rel.startswith("/"):
            raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "媒体的私密状态已变化，未写入原路径。", 409)
        parent = rel.rpartition("/")[0]
        def allowed(p):
            candidate = f"{parent}/{p.name}" if parent else p.name
            return not (ledger.is_rebuild_path_retained(task["id"], candidate, item_id=item_id) or
                        (sidecar and ledger.is_rebuild_path_retained(task["id"], candidate + sidecar, item_id="sidecar:" + item_id)))
        if not choice and not row:
            return None, {"path_allowed": allowed}
        logical = rel if rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{rel}"
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        row = row or {}

        def check_copy(path: Path) -> None:
            self._check_rebuild_copy(path, row.get("diskSha1"), cancel_event)

        check_copy(host)
        return rel, {"path_allowed": allowed, "force_target_path": host, "repair_mode": "overwrite",
                     "before_commit_hook": check_copy}

    def _make_item_progress_emitter(
        self,
        stats: dict[str, int],
        total_items: int | None,
        allow_complete: bool,
        *,
        phase: str | None = None,
        current_file: str | None = None,
        file_total: int = 0,
    ) -> Callable[..., None]:
        default_phase = phase
        default_current_file = current_file
        default_file_total = file_total

        def _emit(
            *,
            phase: str | None = None,
            current_file: str | None = None,
            bytes_val: int | None = None,
            file_bytes: int = 0,
            file_total: int | None = None,
        ) -> None:
            processed_now = stats["downloaded"] + stats["skipped"] + stats["failed"]
            effective_phase = default_phase if phase is None else phase
            effective_file = default_current_file if current_file is None else current_file
            effective_file_total = default_file_total if file_total is None else file_total
            payload: dict[str, Any] = {
                "downloaded": stats["downloaded"],
                "skipped": stats["skipped"],
                "failed": stats["failed"],
                "processed": processed_now,
                "totalItems": total_items,
                "percent": _compute_progress_percent(
                    processed_now,
                    total_items,
                    current_file_bytes=file_bytes,
                    current_file_total=effective_file_total,
                    allow_complete=allow_complete,
                ),
            }
            if effective_phase is not None:
                payload["phase"] = effective_phase
            if effective_file is not None:
                payload["currentFile"] = effective_file
            if bytes_val is not None:
                payload["bytes"] = bytes_val
            self._update_progress(**payload)

        return _emit

    def _process_single_item(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        gallery_keys: dict[int, str],
        album_names: dict[str, str],
        item: dict[str, Any],
        album_id: str,
        is_shared: bool,
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = True,
    ) -> None:
        _emit_item_progress = self._make_item_progress_emitter(stats, total_items, allow_complete)

        task_id = str(task["id"])
        item_id = str(item.get("id") or item.get("sharedGalleryId") or "").strip()
        if not item_id:
            return
        sidecar_choice = ledger.get_rebuild_decision(task_id, "sidecar:" + item_id) if task.get("xmpSidecar") else None

        choice = ledger.get_rebuild_decision(task_id, item_id)
        private = album_id == PRIVATE_ALBUM_ID
        scope_conflict = ""
        scope_hint = "若照片已移回原相册，请运行一次常规备份，而非仅重试失败项。"
        if choice and choice["action"] == "keep_both" and choice["actualPath"].startswith("/") != private:
            scope_conflict = "照片的私密状态已变化，未写入原位重建副本。请重新预览。"
        elif (sidecar_choice and sidecar_choice["action"] not in ("keep_local", "pending_conflict")
                and sidecar_choice["actualPath"].startswith("/") != private):
            scope_conflict = "照片的私密状态已变化，未写入原位重建伴随文件。请重新预览。"
        if scope_conflict:
            # Do not write either part when a pinned path no longer agrees
            # with the current scope. This conflict belongs to one item.
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id, is_shared=is_shared,
                file_name=sanitize_media_filename(str(item.get("fileName") or ""), item_id, str(item.get("mimeType") or "")),
                error_code="REBUILD_PRIVATE_SCOPE_CHANGED", error_message=scope_conflict + scope_hint,
                attempts=1, item_json=json.dumps(item, ensure_ascii=False))
            stats["failed"] += 1
            _emit_item_progress()
            return

        file_name = sanitize_media_filename(
            str(item.get("fileName") or ""),
            item_id,
            str(item.get("mimeType") or ""),
        )
        date_taken_ms = _safe_date_taken_ms(item.get("dateTaken"))
        if private:
            priv_parent_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["privateParentPath"]))
            _, target_logical, target_host = validate_private_album_target(
                self.sandbox,
                priv_parent_logical,
                str(task["privateFolderName"]),
                bool(task.get("privateHideDot", True)),
            )
            target_key = f"{target_logical}/{file_name}"
        else:
            root_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
            alb_dir = sanitize_album_dir_name(album_names.get(album_id, f"相册_{album_id[-6:]}"), album_id)
            rel_parts = compute_target_rel_path(str(task.get("dirPreset") or "album_flat"), alb_dir, file_name, date_taken_ms)
            target_key = "/".join(rel_parts)
        known_album_dir = private or album_id in album_names
        choice = self._release_if_renamed_keep_local(
            ledger, task, item_id, choice, target_key, allow_dir_change=known_album_dir, primary_id=item_id,
        )
        sidecar_choice = self._release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, target_key + ".xmp",
            allow_dir_change=known_album_dir, primary_id=item_id, sidecar_suffix=".xmp",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self._apply_sidecar_choice(task, ledger, "sidecar:" + item_id, album_id, sidecar_choice,
                render_xmp_sidecar(item, album_name=album_names.get(album_id, "")), cancel_event,
                primary=primary, event=item, shared=is_shared)
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(
            ledger, task_id, item_id, album_id, choice, item.get("sha1"), retained,
            path=choice["actualPath"] if choice and choice["actualPath"] else target_key,
        ):
            companion_ok = True
            if (choice and choice["action"] == "keep_local" and valid_sha1(item.get("sha1"))
                    and item["sha1"].lower() == choice["cloudSha1"]):
                companion_ok = publish_companion()
            stats["failed" if retained["failed"] or not companion_ok else "skipped"] += 1
            _emit_item_progress()
            return
        row = ledger.get_synced_item(task_id, item_id)
        if row and (not ledger.get_rebuild_committed(task_id) or not valid_sha1(item.get("sha1"))
                    or row["sha1"] == str(item["sha1"]).lower()):
            companion_ok = True
            if valid_sha1(item.get("sha1")) and row["sha1"] == str(item["sha1"]).lower():
                companion_ok = publish_companion(row)
                if (row["relPath"].startswith("/") == private
                        and ledger.has_failed_item(task_id, item_id, "REBUILD_PRIVATE_SCOPE_CHANGED")):
                    # The same recorded version has returned to its verified scope.
                    ledger.remove_failed_item(task_id, item_id)
            stats["skipped" if companion_ok else "failed"] += 1
            _emit_item_progress()
            return

        raw_size = item.get("size")
        item_total_bytes = (
            int(raw_size)
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _emit_item_progress(phase="downloading", current_file=file_name)

        if private:
            dest_dir = target_host
            rel_path_display = target_key
            self._prepare_pending_root_for_write(task, target_logical, consume=False)

            def _ensure_dir() -> Path:
                self._prepare_pending_root_for_write(task, target_logical)
                self.sandbox.ensure_host_dir(priv_parent_logical, validate_new_segments=True)
                _, resolved = self.sandbox.ensure_host_dir(target_logical, validate_new_segments=False)
                return resolved
        else:
            dir_parts = rel_parts[:-1]
            dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
            _, dest_dir = self.sandbox.normalize_logical_and_host_path(dest_logical)
            rel_path_display = target_key
            self._prepare_pending_root_for_write(task, dest_logical, consume=False)

            def _ensure_dir() -> Path:
                self._prepare_pending_root_for_write(task, dest_logical)
                _, resolved = self.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
                return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            in_flight_lock = threading.Lock()
            in_flight_bytes = 0

            def _on_chunk_bytes(delta: int) -> None:
                nonlocal in_flight_bytes
                with in_flight_lock:
                    in_flight_bytes += int(delta)
                    cur = in_flight_bytes
                _emit_item_progress(
                    bytes_val=stats["bytes"] + cur,
                    file_bytes=cur,
                    file_total=item_total_bytes,
                )

            try:
                copy_rel, output = self._rebuild_media_output(task, ledger, item_id, choice, rel_path_display,
                    ".xmp" if task.get("xmpSidecar") and not sidecar_choice else "", cancel_event)
                if copy_rel:
                    rel_path_display = copy_rel
                    dest_dir = output["force_target_path"].parent
                    file_name = output["force_target_path"].name
                    logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"
                    def _ensure_dir():
                        return self.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]
                res = _svc().download_and_decrypt_item(
                    client,
                    item,
                    is_shared=is_shared,
                    gallery_keys=gallery_keys,
                    sandbox=self.sandbox,
                    dest_dir=dest_dir,
                    final_filename=file_name,
                    ensure_dest_dir=_ensure_dir,
                    speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                    exif_backfill_jpeg=bool(task.get("exifBackfillJpeg", False)),
                    cancel_event=cancel_event,
                    on_bytes=_on_chunk_bytes,
                    known_disk_sha1s=known_disk_sha1s,
                    resume_enabled=True,
                    **output,
                    xmp_sidecar=bool(task.get("xmpSidecar", False)) and not sidecar_choice,
                    album_name=album_names.get(album_id, ""),
                )
                actual_name = str(res.get("fileName") or file_name)
                if actual_name != file_name and "/" in rel_path_display:
                    actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
                else:
                    actual_rel_path = actual_name if actual_name != file_name else rel_path_display
                item_media_type = "video" if str(item.get("type") or "").lower() == "video" else "image"
                item_mime_type = str(item.get("mimeType") or "").lower()
                ledger.record_synced_item(
                    task_id=task_id,
                    item_id=item_id,
                    album_id=album_id,
                    is_shared=is_shared,
                    file_name=actual_name,
                    rel_path=actual_rel_path,
                    size_bytes=int(res.get("fileSize", res["bytes"])),
                    sha1=str(res["sha1"]),
                    disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                    media_type=item_media_type,
                    mime_type=item_mime_type,
                    date_taken_ms=date_taken_ms,
                )
                companion_ok = publish_companion()
                downloaded = res["status"] == "downloaded"
                if downloaded:
                    stats["bytes"] += int(res["bytes"])
                # A media item has one outcome even when its primary bytes were saved.
                stats["failed" if not companion_ok else "downloaded" if downloaded else "skipped"] += 1
                _emit_item_progress(bytes_val=stats["bytes"])
                return
            except ItemDeletedOnCloudError:
                cleanup_logical = target_logical if album_id == PRIVATE_ALBUM_ID else dest_logical
                if not self._staging_cleanup_touches_pending_root(task, cleanup_logical):
                    purge_staging_parts(dest_dir, item_ids={item_id})
                ledger.remove_failed_item(task_id, item_id)
                stats["skipped"] += 1
                _emit_item_progress()
                return
            except (TaskCancelledError, E2eeError) as exc:
                if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                if isinstance(exc, TaskCancelledError):
                    raise
                last_exc = exc
                break
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                last_exc = exc
                if exc.code in ("STAGING_DIR_UNSAFE", "REBUILD_COPY_CHANGED", "REBUILD_PRIVATE_SCOPE_CHANGED"):
                    break
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                last_exc = exc
            _emit_item_progress(bytes_val=stats["bytes"])
            if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                cancel_event.wait(self._retry_backoff_sec * attempt)

        stats["failed"] += 1
        _emit_item_progress()
        ledger.record_failed_item(
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=is_shared,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败") + (scope_hint if getattr(last_exc, "code", "") == "REBUILD_PRIVATE_SCOPE_CHANGED" else ""),
            attempts=attempt,
            item_json=json.dumps(item, ensure_ascii=False),
        )

    def _process_single_recording(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        item: dict[str, Any],
        cancel_event: threading.Event,
        stats: dict[str, int],
        total_items: int | None = None,
        allow_complete: bool = True,
    ) -> None:
        _emit_rec_progress = self._make_item_progress_emitter(stats, total_items, allow_complete)

        task_id = str(task["id"])
        item_id = str(item.get("id") or "").strip()
        if not item_id:
            return
        sidecar_choice = ledger.get_rebuild_decision(task_id, "sidecar:" + item_id) if task.get("metadataSidecar") else None
        category = str(item.get("category") or "recorder")
        if category not in VALID_RECORDER_CATEGORIES:
            category = "recorder"
        file_name = sanitize_media_filename(
            str(item.get("fileName") or ""),
            item_id,
            str(item.get("mimeType") or ""),
        )
        recorded_at_ms = _safe_date_taken_ms(item.get("recordedAtMs"))
        rel_parts = compute_recorder_rel_path(
            str(task.get("dirPreset") or "category_ym"),
            category,
            file_name,
            recorded_at_ms,
        )
        rel_path_display = "/".join(rel_parts)
        choice = self._release_if_renamed_keep_local(
            ledger, task, item_id, ledger.get_rebuild_decision(task_id, item_id), rel_path_display,
            primary_id=item_id,
        )
        sidecar_choice = self._release_if_renamed_keep_local(
            ledger, task, "sidecar:" + item_id, sidecar_choice, rel_path_display + ".json",
            primary_id=item_id, sidecar_suffix=".json",
        )

        def publish_companion(primary=None):
            if not sidecar_choice:
                return True
            return self._apply_sidecar_choice(task, ledger, "sidecar:" + item_id, str(item.get("category") or "recorder"), sidecar_choice,
                render_recorder_sidecar(item), cancel_event, primary=primary, event=item)
        retained = {"failed": 0, "skipped": 0}
        if self._skip_retained(
            ledger, task_id, item_id, str(item.get("category") or "recorder"), choice, item.get("sha1"), retained,
            path=choice["actualPath"] if choice and choice["actualPath"] else rel_path_display,
        ):
            companion_ok = True
            if (choice and choice["action"] == "keep_local" and valid_sha1(item.get("sha1"))
                    and item["sha1"].lower() == choice["cloudSha1"]):
                companion_ok = publish_companion()
            stats["failed" if retained["failed"] or not companion_ok else "skipped"] += 1
            _emit_rec_progress()
            return
        row = ledger.get_synced_item(task_id, item_id)
        if row and (not ledger.get_rebuild_committed(task_id) or not valid_sha1(item.get("sha1"))
                    or row["sha1"] == str(item["sha1"]).lower()):
            companion_ok = True
            if valid_sha1(item.get("sha1")) and row["sha1"] == str(item["sha1"]).lower():
                companion_ok = publish_companion(row)
            stats["skipped" if companion_ok else "failed"] += 1
            _emit_rec_progress()
            return

        raw_size = item.get("size")
        item_total_bytes = (
            int(raw_size)
            if isinstance(raw_size, (int, float)) and not isinstance(raw_size, bool) and raw_size > 0
            else 0
        )
        _emit_rec_progress(phase="downloading", current_file=file_name)

        root_logical, _ = self.sandbox.normalize_logical_and_host_path(str(task["targetDir"]))
        dir_parts = rel_parts[:-1]
        dest_logical = f"{root_logical.rstrip('/')}/{'/'.join(dir_parts)}" if dir_parts else root_logical
        _, dest_dir = self.sandbox.normalize_logical_and_host_path(dest_logical)
        self._prepare_pending_root_for_write(task, dest_logical, consume=False)

        def _ensure_dir() -> Path:
            self._prepare_pending_root_for_write(task, dest_logical)
            _, resolved = self.sandbox.ensure_host_dir(dest_logical, validate_new_segments=True)
            return resolved

        known_disk_sha1s = ledger.find_known_disk_sha1s(item_id)
        last_exc: Exception | None = None
        for attempt in range(1, MAX_ITEM_ATTEMPTS + 1):
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            in_flight_lock = threading.Lock()
            in_flight_bytes = 0

            def _on_chunk_bytes(delta: int) -> None:
                nonlocal in_flight_bytes
                with in_flight_lock:
                    in_flight_bytes += int(delta)
                    cur = in_flight_bytes
                _emit_rec_progress(
                    bytes_val=stats["bytes"] + cur,
                    file_bytes=cur,
                    file_total=item_total_bytes,
                )

            try:
                copy_rel, output = self._rebuild_media_output(task, ledger, item_id, choice, rel_path_display,
                    ".json" if task.get("metadataSidecar") and not sidecar_choice else "", cancel_event)
                if copy_rel:
                    rel_path_display = copy_rel
                    dest_dir = output["force_target_path"].parent
                    file_name = output["force_target_path"].name
                    logical = copy_rel if copy_rel.startswith("/") else f"{task['targetDir'].rstrip('/')}/{copy_rel}"
                    def _ensure_dir():
                        return self.sandbox.ensure_host_dir(logical.rpartition("/")[0], validate_new_segments=False)[1]
                res = _svc().download_and_decrypt_recording(
                    client,
                    item,
                    micloud_keys=micloud_keys,
                    sandbox=self.sandbox,
                    dest_dir=dest_dir,
                    final_filename=file_name,
                    ensure_dest_dir=_ensure_dir,
                    speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                    audio_tag_backfill_mp3=bool(task.get("audioTagBackfillMp3", False)),
                    metadata_sidecar=bool(task.get("metadataSidecar", False)) and not sidecar_choice,
                    cancel_event=cancel_event,
                    on_bytes=_on_chunk_bytes,
                    known_disk_sha1s=known_disk_sha1s,
                    resume_enabled=True,
                    **output,
                )
                actual_name = str(res.get("fileName") or file_name)
                if actual_name != file_name and "/" in rel_path_display:
                    actual_rel_path = f"{rel_path_display.rsplit('/', 1)[0]}/{actual_name}"
                else:
                    actual_rel_path = actual_name if actual_name != file_name else rel_path_display
                ledger.record_synced_item(
                    task_id=task_id,
                    item_id=item_id,
                    album_id=category,
                    is_shared=False,
                    file_name=actual_name,
                    rel_path=actual_rel_path,
                    size_bytes=int(res.get("fileSize", res["bytes"])),
                    sha1=str(res["sha1"]),
                    disk_sha1=str(res.get("diskSha1") or res["sha1"]),
                    media_type="audio",
                    mime_type=str(item.get("mimeType") or ""),
                    date_taken_ms=recorded_at_ms,
                )
                companion_ok = publish_companion()
                downloaded = res["status"] == "downloaded"
                if downloaded:
                    stats["bytes"] += int(res["bytes"])
                # A media item has one outcome even when its primary bytes were saved.
                stats["failed" if not companion_ok else "downloaded" if downloaded else "skipped"] += 1
                _emit_rec_progress(bytes_val=stats["bytes"])
                return
            except ItemDeletedOnCloudError:
                if not self._staging_cleanup_touches_pending_root(task, dest_logical):
                    purge_staging_parts(dest_dir, item_ids={item_id})
                ledger.remove_failed_item(task_id, item_id)
                stats["skipped"] += 1
                _emit_rec_progress()
                return
            except (TaskCancelledError, E2eeError) as exc:
                if isinstance(exc, E2eeError) and exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                if isinstance(exc, TaskCancelledError):
                    raise
                last_exc = exc
                break
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                last_exc = exc
                if exc.code in ("STAGING_DIR_UNSAFE", "REBUILD_COPY_CHANGED", "REBUILD_PRIVATE_SCOPE_CHANGED"):
                    break
            except SecurityBoundaryError:
                raise
            except Exception as exc:
                last_exc = exc
            _emit_rec_progress(bytes_val=stats["bytes"])
            if attempt < MAX_ITEM_ATTEMPTS and self._retry_backoff_sec > 0:
                cancel_event.wait(self._retry_backoff_sec * attempt)

        stats["failed"] += 1
        _emit_rec_progress()
        ledger.record_failed_item(
            task_id=task_id,
            item_id=item_id,
            album_id=category,
            is_shared=False,
            file_name=file_name,
            error_code=getattr(last_exc, "code", "DOWNLOAD_FAILED"),
            error_message=str(last_exc or "下载失败"),
            attempts=attempt,
            item_json=json.dumps(item, ensure_ascii=False),
        )
