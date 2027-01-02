"""Repair action execution methods for MiCloudBackupService."""

from __future__ import annotations



import collections
import hashlib
import json
import posixpath
import re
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
from xmhub_micloudbackup.rebuild_media import repair_sidecar_payload

from xmhub_micloudbackup.auth import (
    MiCloudClient,
    MiCloudError,
)
from xmhub_micloudbackup.calllog import render_calllog_csv
from xmhub_micloudbackup.contacts import (
    download_contact_avatar,
)
from xmhub_micloudbackup.drive import (
    download_drive_file,
)
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.gallery import (
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
    _file_sha1_cancellable,
    purge_staging_parts,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.notes import (
    NOTE_DEFAULT_FOLDER_LABEL,
    PRIVATE_NOTE_FOLDER_ID,
    decrypt_note_entry,
    download_note_attachment,
    extract_note_attachments,
    render_note_markdown_with_source,
    render_todos_markdown,
)
from xmhub_micloudbackup.paths import (
    RECORDER_CATEGORY_LABELS,
    VALID_RECORDER_CATEGORIES,
    drive_smb_name_key,
    validate_private_album_target,
)
from xmhub_micloudbackup.recorder import (
    list_recordings,
)
from xmhub_micloudbackup.sms import (
    build_sms_conversation_markdowns,
    render_sms_csv,
)
from xmhub_micloudbackup.structured_io import (
    write_structured_for_repair,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    STRUCTURED_TASK_TYPES,
    _DrivePathClaims,
    _classify_note_folder,
    _compute_progress_percent,
    _drive_rel_key,
    _drive_segment_map,
    _infer_media_type,
    _is_strict_subpath,
    _shared_drive_paths,
    _smb_path_segments_key,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceRepairMixin:
    """Repair action execution methods for MiCloudBackupService."""

    def _run_repair_body(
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
        self._update_progress(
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
            logical, host = self._resolve_synced_item_paths(task, side)
            primary_logical, primary_host = self._resolve_synced_item_paths(task, primary)
            if primary_logical.rpartition("/")[0] != logical.rpartition("/")[0]:
                raise MiCloudError("REBUILD_COPY_MOVED", "伴随文件与主文件不在同一目录，未写入。", 409)
            if "diskSha1" in primary and (not primary_host.is_file() or primary_host.is_symlink()
                    or _file_sha1_cancellable(primary_host, cancel_event) != primary["diskSha1"]):
                raise MiCloudError("REBUILD_COPY_CHANGED", "请先恢复与账本一致的主文件，再补拉伴随文件。", 409)
            self._prepare_pending_root_for_write(task, logical)
            with self._lock:
                self._reserve_repair_root_locked(task_id=task_id, logical_root=logical.rpartition("/")[0])
            data = repair_sidecar_payload(client, task, primary, side["diskSha1"], cloud_rec_map, album_names,
                                          album_cache, requested_media, cancel_event)
            def allowed(candidate):
                path = str(Path(side["relPath"]).with_name(candidate.name))
                return not ledger.is_rebuild_path_retained(task_id, path, item_id=sid)
            res = write_structured_for_repair(self.sandbox, logical, data, item_id=sid, repair_mode=action,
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
                self._prepare_pending_root_for_write(task, can_logical, consume=False)
                raise MiCloudError("TASK_NOT_INITIALIZED", "目标目录尚未建立主归档，请先执行正常备份", 409)

        # Reviewer A #13: Track legacy shared SMB-equivalent paths across ALL structured items.
        structured_path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
        if task_type in STRUCTURED_TASK_TYPES:
            for srow in ledger.iter_synced_items(task_id):
                siid = str(srow.get("itemId") or "")
                try:
                    slog, _ = self._resolve_synced_item_paths(task, srow)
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
        archive_name = self._archive_rel_path(ledger, task_id, task_type) if task_type in ("sms", "calllog") else None
        archive_item_id = f"{task_type}:json"
        copied_canonical_notes: dict[str, str] = {}

        _prefetched = self._prefetch_repair_structured_caches(
            task=task,
            task_id=task_id,
            task_type=task_type,
            client=client,
            ledger=ledger,
            gallery_keys=gallery_keys,
            actions=actions,
            repair_needed=repair_needed,
            cancel_event=cancel_event,
            stats=stats,
            archive_label=archive_label,
            archive_key=archive_key,
            archive_name=archive_name,
            archive_item_id=archive_item_id,
        )
        cached_note_folders = _prefetched["cached_note_folders"]
        cached_todos = _prefetched["cached_todos"]
        cached_contact_bundle = _prefetched["cached_contact_bundle"]
        archive_existing = _prefetched["archive_existing"]
        archive_candidate = _prefetched["archive_candidate"]
        archive_candidate_bytes = _prefetched["archive_candidate_bytes"]
        archive_pmap = _prefetched["archive_pmap"]
        archive_error = _prefetched["archive_error"]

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
                        self._has_prior_archive_evidence(task_id, ledger, td_r, task_type)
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
                self._update_progress(
                    phase="repairing",
                    currentFile=fname,
                    processed=idx,
                    totalItems=total,
                    percent=_compute_progress_percent(idx, total, allow_complete=False),
                )
                try:
                    logical_path, host_path = self._resolve_synced_item_paths(task, row)
                    parent_logical = (
                        logical_path.rsplit("/", 1)[0]
                        if "/" in logical_path
                        else self.sandbox.default_logical_root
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
                        priv_parent_logical, _ = self.sandbox.normalize_logical_and_host_path(parent_of_private)
                        _, target_logical, _ = validate_private_album_target(
                            self.sandbox,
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
                            self.sandbox.ensure_host_dir(pp, validate_new_segments=True)
                            _, resolved = self.sandbox.ensure_host_dir(tl, validate_new_segments=False)
                            if is_att:
                                _, resolved = self.sandbox.ensure_host_dir(pl, validate_new_segments=False)
                            return resolved

                        ensure_fn = _ensure_dir_priv
                    else:
                        def _ensure_dir_norm(pl: str = parent_logical) -> Path:
                            # Drive's sanitized paths allow ordinary hidden
                            # directories. Match normal Drive sync, while the
                            # sandbox still enforces the owner data boundary.
                            _, resolved = self.sandbox.ensure_host_dir(
                                pl, validate_new_segments=(task_type != "drive"))
                            return resolved

                        ensure_fn = _ensure_dir_norm

                    # Validate and reserve historical destinations before any
                    # mkdir, download, or sibling-copy write.
                    with self._lock:
                        self._reserve_repair_root_locked(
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
                                owner_logical, owner_host = self._resolve_synced_item_paths(task, owner_row)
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
                    self._prepare_pending_root_for_write(task, logical_path)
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
                        res = _svc().download_and_decrypt_recording(
                            client,
                            rec_item,
                            micloud_keys=gallery_keys,
                            sandbox=self.sandbox,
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
                            sandbox=self.sandbox,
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
                                detail_chk = _svc().fetch_note_detail(client, nid_chk)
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
                                sandbox=self.sandbox,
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
                                self.sandbox,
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
                                    att_logical, att_host = self._resolve_synced_item_paths(task, att_row)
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
                                    self._check_rebuild_copy(path, disk_sha1_stored, cancel_event)
                                refresh_guard(host_path)
                                mode = ("overwrite" if host_path.exists() and hashlib.sha1(data).hexdigest() != disk_sha1_stored
                                        else "redownload")
                            res = write_structured_for_repair(
                                self.sandbox,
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
                                sandbox=self.sandbox,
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
                                self.sandbox,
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
                                        _svc().archive_drive_file_to_history(
                                            self.sandbox, td, hp, archive_name,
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
                            self.sandbox,
                            logical_path,
                            data,
                            item_id=item_id,
                            repair_mode=action,
                            cancel_event=cancel_event,
                            before_commit_hook=before_hook,
                            path_allowed=_struct_path_allowed,
                        )
                    else:
                        res = _svc().download_and_decrypt_item(
                            client,
                            item_payload,
                            is_shared=is_shared,
                            gallery_keys=gallery_keys,
                            sandbox=self.sandbox,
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
                        _, side_host = self._resolve_synced_item_paths(task, media_sides[sid])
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
                except (TaskCancelledError, SecurityBoundaryError):
                    raise
                except E2eeError as exc:
                    if exc.code == "E2EE_UNLOCK_REQUIRED":
                        raise
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                except MiCloudError as exc:
                    if exc.code == "AUTH_EXPIRED":
                        raise
                    stats["failed"] += 1
                    failed_errors[item_id] = f"{exc}（{exc.code}）"[:300]
                except Exception as exc:
                    stats["failed"] += 1
                    failed_errors[item_id] = f"补拉失败：{exc}"[:300]
        finally:
            self._flush_repair_results(
                task_id=task_id,
                task_type=task_type,
                ledger=ledger,
                resolved_ids=resolved_ids,
                pruned_ids=pruned_ids,
                deleted_local_kept_ids=deleted_local_kept_ids,
                failed_errors=failed_errors,
                copied_canonical_notes=copied_canonical_notes,
            )
        self._update_progress(
            phase="repairing",
            currentFile="",
            processed=total,
            totalItems=total,
            percent=100.0,
        )
        msg = f"异常补拉完成：成功 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
        notes: list[str] = []

        if archive_committed is not None and ledger.get_rebuild_committed(task_id):
            stale = self._mark_stale_archive_exports(ledger, task, task_type, archive_committed, archive_pmap)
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
