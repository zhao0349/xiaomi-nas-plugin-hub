"""Repair job execution loop and media/drive/sidecar repair for MiCloudBackup."""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError
from hub.services.xiaomi_e2ee import E2eeError

from auth import MiCloudClient, MiCloudError
from drive import (
    download_drive_file,
)
from gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _file_sha1_cancellable,
    download_and_decrypt_item,
    purge_staging_parts,
)
from ledger import AccountLedger
from notes import PRIVATE_NOTE_FOLDER_ID
from paths import (
    RECORDER_CATEGORY_LABELS,
    VALID_RECORDER_CATEGORIES,
    drive_smb_name_key,
    validate_private_album_target,
)
from rebuild import valid_sha1
from rebuild_media import repair_sidecar_payload
from recorder import (
    download_and_decrypt_recording,
    list_recordings,
)
from repair_structured import StructuredRepairContext
from structured_io import write_structured_for_repair
from sync_common import (
    _DrivePathClaims,
    _compute_progress_percent,
    _drive_rel_key,
    _drive_segment_map,
    _infer_media_type,
    _shared_drive_paths,
    classify_item_exception,
)
from task_rules import (
    STRUCTURED_TASK_TYPES,
    _smb_path_segments_key,
)


def execute_repair_body(
    runner: Any,
    recompute_verify_counts: Callable[..., dict[str, Any]],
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
    self = runner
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
    structured_ctx = StructuredRepairContext(self, task, ledger)
    structured_path_owners = structured_ctx.path_owners
    archive_item_id = structured_ctx.archive_item_id
    copied_canonical_notes: dict[str, str] = {}
    structured_ctx.prepare(
        client=client,
        gallery_keys=gallery_keys,
        actions=actions,
        cancel_event=cancel_event,
        stats=stats,
        repair_needed=repair_needed,
    )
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
                can_file = structured_ctx.archive_name
                td_r = str(task.get("targetDir") or "").rstrip("/")
                if can_file and td_r and (
                    self._service._sync_runner.has_prior_archive_evidence(task_id, ledger, td_r, task_type)
                    or (structured_ctx.archive_error is not None and structured_ctx.archive_error.code == "STRUCTURED_ARCHIVE_CORRUPT")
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
                elif task_type in STRUCTURED_TASK_TYPES:
                    res = structured_ctx.repair_item(
                        client=client,
                        gallery_keys=gallery_keys,
                        item_id=item_id,
                        action=action,
                        row=row,
                        alb_id=alb_id,
                        fname=fname,
                        logical_path=logical_path,
                        host_path=host_path,
                        parent_logical=parent_logical,
                        ensure_fn=ensure_fn,
                        disk_sha1_stored=disk_sha1_stored,
                        struct_path_allowed=_struct_path_allowed,
                        cancel_event=cancel_event,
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
                    structured_ctx.archive_committed = structured_ctx.archive_candidate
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
                        recompute_verify_counts(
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
    if structured_ctx.archive_committed is not None and ledger.get_rebuild_committed(task_id):
        stale = self.mark_stale_archive_exports(ledger, task, task_type, structured_ctx.archive_committed, structured_ctx.archive_pmap)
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
