"""Contacts, SMS, and Call Log sync execution and structured file I/O for MiCloudBackup."""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError

from auth import MiCloudClient, MiCloudError
from calllog import list_calllogs, merge_calllog_records, render_calllog_csv
from contacts import (
    download_contact_avatar,
    extract_contact_avatars,
    fetch_contact_phone_map,
    fetch_contacts_initdata,
    fetch_contacts_vcard,
    inspect_contact_snapshots,
    prune_contact_snapshots,
    validate_vcard_export,
)
from drive import archive_drive_file_to_history
from gallery import (
    ItemDeletedOnCloudError,
    TaskCancelledError,
)
from ledger import AccountLedger
from paths import (
    drive_smb_name_key,
    sanitize_id_segment,
)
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
    atomic_write_bytes_file,
    open_regular_read,
    validate_existing_archive_payload,
)
from sync_common import (
    _compute_progress_percent,
)
from task_rules import _now_ts


class SyncStructuredMixin:
    """Contacts, SMS, and Call Log sync methods mixed into SyncRunner."""

    def inspect_existing_structured_file(self, host_path: Path) -> tuple[bool, str | None]:
        """Distinguish missing file from readable regular file and unreadable/unsafe existing file."""
        unsafe = MiCloudError("STRUCTURED_TARGET_UNSAFE", f"目标路径为符号链接或非普通文件，已中止覆盖：{host_path.name}", 400)
        try:
            with open_regular_read(host_path, unsafe_error=unsafe) as opened:
                if opened is None:
                    return False, None
                rf, _ = opened
                h = hashlib.sha1()
                for buf in iter(lambda: rf.read(65536), b""):
                    h.update(buf)
                return True, h.hexdigest().lower()
        except OSError as exc:
            raise MiCloudError(
                "STRUCTURED_EXISTING_UNREADABLE",
                f"读取现有本地文件失败，已中止覆盖以保护历史版本：{host_path.name}",
                500,
            ) from exc

    def structured_file_sha1(self, host_path: Path) -> str | None:
        if host_path.is_symlink() or not host_path.exists() or not host_path.is_file():
            return None
        try:
            import hashlib as _hl

            h = _hl.sha1()
            with host_path.open("rb") as rf:
                while True:
                    buf = rf.read(65536)
                    if not buf:
                        break
                    h.update(buf)
            return h.hexdigest().lower()
        except OSError:
            return None

    def write_versioned_structured_file(
        self,
        *,
        task_id: str,
        ledger: AccountLedger,
        item_id: str,
        album_id: str,
        root_logical: str,
        rel_path: str,
        is_absolute_rel: bool,
        file_name: str,
        data: bytes,
        source_sha1: str | None = None,
        media_type: str,
        mime_type: str,
        mtime_ms: int,
        archive_history: bool,
        cancel_event: threading.Event,
        stats: dict[str, int],
    ) -> bool | None:
        """True: written; False: verified equal; None: retained/blocked, never a published master."""
        import hashlib as _hl

        new_sha1 = _hl.sha1(data).hexdigest().lower()
        choice = ledger.get_rebuild_decision(task_id, item_id)
        if self.skip_retained(ledger, task_id, item_id, album_id, choice, source_sha1 or new_sha1, stats,
                               path=choice["actualPath"] if choice and choice["actualPath"] else rel_path):
            return None
        if choice:
            rel_path = choice["actualPath"]
            if rel_path.startswith("/") != is_absolute_rel or (is_absolute_rel and not rel_path.startswith(root_logical.rstrip("/") + "/")):
                raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "输出的私密状态或目录已变化，未写入原位重建副本。", 409)
            file_name = rel_path.rsplit("/", 1)[-1]
        logical_path = rel_path if is_absolute_rel else f"{root_logical.rstrip('/')}/{rel_path.lstrip('/')}"
        _, host_path = self._service.sandbox.normalize_logical_and_host_path(logical_path)
        exists, existing_sha1 = self.inspect_existing_structured_file(host_path)
        trusted_sha1 = self._service._repair_verify.managed_structured_sha1(ledger, task_id, item_id, rel_path, choice)
        protected = trusted_sha1 is not None
        is_master = item_id in ("sms:json", "calllog:json")

        def record_copy_conflict():
            ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=album_id, is_shared=False,
                file_name=file_name, error_code="REBUILD_COPY_CHANGED",
                error_message="云端副本已被本地修改或缺少落盘记录，未覆盖。请校验后选择处理方式。",
                attempts=0, item_json="{}")
            stats["failed"] += 1

        if protected and exists and existing_sha1 != trusted_sha1 and (
                existing_sha1 != new_sha1 or is_master):
            # Master bytes include existing local rows: matching regenerated bytes is not independent evidence.
            record_copy_conflict()
            return None

        unchanged = exists and existing_sha1 == new_sha1
        written_len, written_sha1 = len(data), new_sha1
        if not unchanged:
            def before_commit(target: Path) -> None:
                if protected:
                    self.check_rebuild_copy(target, trusted_sha1, cancel_event)
                if archive_history and exists:
                    hist_rel = rel_path.removeprefix(root_logical.rstrip("/") + "/") if is_absolute_rel else rel_path
                    archive_fn = self._service._op(
                        "archive_drive_file_to_history", archive_drive_file_to_history
                    )
                    archive_fn(self._service.sandbox, root_logical, target, hist_rel,
                               cancel_event=cancel_event, keep_source=True)

            try:
                _, written_len, written_sha1 = atomic_write_bytes_file(
                    self._service.sandbox, logical_path, data, cancel_event=cancel_event,
                    overwrite=not protected or exists, mtime_ms=mtime_ms,
                    before_commit_hook=before_commit if protected or (archive_history and exists) else None,
                )
            except (FileExistsError, MiCloudError) as exc:
                if not protected or (isinstance(exc, MiCloudError) and exc.code != "REBUILD_COPY_CHANGED"):
                    raise
                record_copy_conflict()
                return None
        ledger.record_synced_item(
            task_id=task_id,
            item_id=item_id,
            album_id=album_id,
            is_shared=False,
            file_name=file_name,
            rel_path=rel_path,
            size_bytes=written_len,
            sha1=source_sha1 or written_sha1,
            disk_sha1=written_sha1,
            media_type=media_type,
            mime_type=mime_type,
            date_taken_ms=mtime_ms,
        )
        if unchanged:
            stats["skipped"] += 1
            return False
        stats["downloaded"] += 1
        stats["bytes"] += written_len
        return True

    def fetch_validated_contact_bundle(
        self,
        client: MiCloudClient,
        cancel_event: threading.Event,
    ) -> tuple[bytes, bytes, list[dict[str, Any]], str]:
        """Fetch and validate contacts vCard + optional initdata before any archive overwrite."""
        initdata_ok = False
        init_contacts: list[dict[str, Any]] = []
        groups: list[dict[str, Any]] = []
        try:
            init_contacts, groups = fetch_contacts_initdata(client, cancel_event=cancel_event)
            initdata_ok = True
        except TaskCancelledError:
            raise
        except MiCloudError as exc:
            if exc.code == "AUTH_EXPIRED":
                raise
            if exc.code == "PAGINATION_INCOMPLETE":
                initdata_ok = False
        vcf_bytes = fetch_contacts_vcard(client, cancel_event=cancel_event)
        parsed_vcard = validate_vcard_export(
            vcf_bytes,
            allow_empty=(initdata_ok and len(init_contacts) == 0),
        )
        if initdata_ok and (init_contacts or not parsed_vcard):
            contacts = init_contacts
            source = "initdata"
        else:
            contacts = parsed_vcard
            source = "vcard_fallback"
            groups = []
        payload_obj = {
            "source": source,
            "contactCount": len(contacts),
            "groups": groups,
            "contacts": contacts,
        }
        json_bytes = json.dumps(payload_obj, ensure_ascii=False, indent=2).encode("utf-8")
        return vcf_bytes, json_bytes, contacts, source

    def has_prior_archive_evidence(
        self,
        task_id: str,
        ledger: AccountLedger,
        target_dir: str,
        kind: str,
    ) -> bool:
        choice = ledger.get_rebuild_decision(task_id, f"{kind}:json")
        if (choice and choice["action"] == "keep_both") or ledger.iter_synced_items(task_id):
            return True
        try:
            _, target_host = self._service.sandbox.normalize_logical_and_host_path(target_dir)
        except SecurityBoundaryError:
            return False
        if kind == "sms":
            csv_p = target_host / "sms_archive.csv"
            conv_d = target_host / "conversations"
            if csv_p.exists() or csv_p.is_symlink():
                return True
            try:
                if conv_d.is_dir() and any(conv_d.iterdir()):
                    return True
            except OSError:
                return True
        elif kind == "calllog":
            csv_p = target_host / "calllog_archive.csv"
            if csv_p.exists() or csv_p.is_symlink():
                return True
        return False


    def execute_contact_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        retention = max(0, int(task.get("contactSnapshotRetention") or 0))
        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        vcf_bytes, json_bytes, contacts, source = self.fetch_validated_contact_bundle(client, cancel_event)
        if rebuild_snapshot and source != "initdata":
            raise MiCloudError("PAGINATION_INCOMPLETE", "通讯录完整列表暂不可用，仅有 vCard 不能确认分组和头像", 409)
        self._service._prepare_pending_root_for_write(task, target_dir)

        vcf_changed = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="contact:vcf",
            album_id="contact",
            root_logical=target_dir,
            rel_path="contacts_latest.vcf",
            is_absolute_rel=False,
            file_name="contacts_latest.vcf",
            data=vcf_bytes,
            media_type="document",
            mime_type="text/vcard",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        json_changed = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="contact:json",
            album_id="contact",
            root_logical=target_dir,
            rel_path="contacts_latest.json",
            is_absolute_rel=False,
            file_name="contacts_latest.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )

        # Item 10: Only complete valid (vcf + json) pairs count as recoverable snapshots.
        snap_dir_logical = f"{target_dir}/snapshots"
        _, snap_dir_host = self._service.sandbox.normalize_logical_and_host_path(snap_dir_logical)
        def preserve_snapshot(path):
            return ledger.is_rebuild_path_retained(task_id, f"snapshots/{path.name}")
        complete_groups, incomplete_groups = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
        vcf_sha1 = hashlib.sha1(vcf_bytes).hexdigest().lower()
        json_sha1 = hashlib.sha1(json_bytes).hexdigest().lower()
        latest_complete_matches = (
            bool(complete_groups)
            and self.structured_file_sha1(complete_groups[-1][1]) == vcf_sha1
            and self.structured_file_sha1(complete_groups[-1][2]) == json_sha1
        )
        latest_complete_key = complete_groups[-1][0] if complete_groups else None
        completed_orphan = False
        if incomplete_groups:
            for (ts_part, seq_part), pair in reversed(incomplete_groups):
                orphan_key = (ts_part, seq_part)
                # Never revive an orphan older than the latest complete valid snapshot,
                # or retention pruning could immediately discard the newly created current pair.
                if latest_complete_key is not None and orphan_key < latest_complete_key:
                    continue
                stem_cand = f"contacts_{ts_part}" if seq_part == 0 else f"contacts_{ts_part}_{seq_part}"
                vcf_p = pair.get("vcf")
                json_p = pair.get("json")
                if vcf_p is not None and json_p is None and self.structured_file_sha1(vcf_p) == vcf_sha1:
                    atomic_write_bytes_file(
                        self._service.sandbox,
                        f"{snap_dir_logical}/{stem_cand}.json",
                        json_bytes,
                        cancel_event=cancel_event,
                        overwrite=False,
                    )
                    completed_orphan = True
                    break
                if json_p is not None and vcf_p is None and self.structured_file_sha1(json_p) == json_sha1:
                    atomic_write_bytes_file(
                        self._service.sandbox,
                        f"{snap_dir_logical}/{stem_cand}.vcf",
                        vcf_bytes,
                        cancel_event=cancel_event,
                        overwrite=False,
                    )
                    completed_orphan = True
                    break
        if not rebuild_snapshot and (vcf_changed or json_changed or not latest_complete_matches) and not completed_orphan:
            ts_str = datetime.fromtimestamp(_now_ts()).astimezone().strftime("%Y%m%d_%H%M%S")
            if latest_complete_key is not None and (ts_str, 0) <= latest_complete_key:
                ts_str = latest_complete_key[0]
                counter = latest_complete_key[1] + 1
                snap_stem = f"contacts_{ts_str}_{counter}"
            else:
                snap_stem = f"contacts_{ts_str}"
                counter = 1
            while (snap_dir_host / f"{snap_stem}.vcf").exists() or (snap_dir_host / f"{snap_stem}.json").exists():
                snap_stem = f"contacts_{ts_str}_{counter}"
                counter += 1
            atomic_write_bytes_file(
                self._service.sandbox,
                f"{snap_dir_logical}/{snap_stem}.vcf",
                vcf_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
            atomic_write_bytes_file(
                self._service.sandbox,
                f"{snap_dir_logical}/{snap_stem}.json",
                json_bytes,
                cancel_event=cancel_event,
                overwrite=False,
            )
        if retention > 0:
            after_complete, _ = inspect_contact_snapshots(snap_dir_host, exclude=preserve_snapshot)
            if (
                after_complete
                and self.structured_file_sha1(after_complete[-1][1]) == vcf_sha1
                and self.structured_file_sha1(after_complete[-1][2]) == json_sha1
            ):
                prune_contact_snapshots(snap_dir_host, retention, preserve=preserve_snapshot)

        # Item 14: Collision-free avatar filenames derived from full fileId SHA-256.
        avatars = extract_contact_avatars(contacts)
        if avatars:
            avatar_logical_dir = f"{target_dir}/avatars"
            existing_av_by_fid: dict[str, dict[str, Any]] = {}
            occupied_av_names: dict[str, set[str]] = collections.defaultdict(set)
            for r in ledger.iter_synced_items(task_id):
                iid = str(r.get("itemId") or "")
                if not iid.startswith("contact_avatar:"):
                    continue
                rfid = iid.split(":", 1)[1]
                existing_av_by_fid[rfid] = r
                rfname = str(r.get("fileName") or "").strip()
                if rfname:
                    occupied_av_names[drive_smb_name_key(rfname)].add(rfid)
            for idx, av in enumerate(avatars):
                if cancel_event.is_set():
                    raise TaskCancelledError("任务已停止")
                cid = av["contactId"]
                fid = av["fileId"]
                av_choice = ledger.get_rebuild_decision(task_id, f"contact_avatar:{fid}")
                if self.skip_retained(ledger, task_id, f"contact_avatar:{fid}", "contact", av_choice, "", stats):
                    continue
                prev_av = existing_av_by_fid.get(fid)
                prev_name = str(prev_av.get("fileName") or "").strip() if prev_av else ""
                if prev_name and not (occupied_av_names.get(drive_smb_name_key(prev_name), set()) - {fid}):
                    stem = Path(prev_name).stem
                else:
                    fid_hash = hashlib.sha256(fid.encode("utf-8")).hexdigest()[:12]
                    stem = f"{sanitize_id_segment(cid, default='c', max_len=32)}_{fid_hash}"
                self._service._update_progress(
                    phase="downloading",
                    currentFile=f"avatars/{stem}",
                    processed=idx,
                    totalItems=len(avatars),
                    percent=_compute_progress_percent(idx, len(avatars), allow_complete=False),
                )
                try:
                    managed_avatar = av_choice["actualPath"] if av_choice else (
                        prev_av["relPath"] if task.get("rebuildCommittedTask") and prev_name
                        and prev_av["relPath"] == f"avatars/{prev_name}" else None)
                    dl_res = download_contact_avatar(
                        client,
                        file_id=fid,
                        sandbox=self._service.sandbox,
                        dest_logical_dir=avatar_logical_dir,
                        stem=stem,
                        cancel_event=cancel_event,
                        path_allowed=lambda p, f=fid: not ledger.is_rebuild_path_retained(task_id, f"avatars/{p.name}", item_id="contact_avatar:" + f)
                            and not (occupied_av_names.get(drive_smb_name_key(p.name), set()) - {f}),
                        managed_disk_sha1=prev_av["diskSha1"] if managed_avatar and prev_av else None,
                        **(self.attachment_copy_output(managed_avatar, prev_av, self._service.sandbox.normalize_logical_and_host_path(
                            f"{target_dir}/{managed_avatar}")[1], cancel_event) if managed_avatar else {}),
                    )
                    actual_name = str(dl_res["fileName"])
                    occupied_av_names[drive_smb_name_key(actual_name)].add(fid)
                    av_item_id = f"contact_avatar:{fid}"
                    ledger.record_synced_item(
                        task_id=task_id,
                        item_id=av_item_id,
                        album_id="contact",
                        is_shared=False,
                        file_name=actual_name,
                        rel_path=f"avatars/{actual_name}",
                        size_bytes=int(dl_res["fileSize"]),
                        sha1=str(dl_res["sha1"]),
                        disk_sha1=str(dl_res["diskSha1"]),
                        media_type="image",
                        mime_type="",
                        date_taken_ms=0,
                    )
                    ledger.remove_failed_item(task_id, av_item_id)
                    if dl_res["status"] == "downloaded":
                        stats["downloaded"] += 1
                        stats["bytes"] += int(dl_res["bytes"])
                    else:
                        stats["skipped"] += 1
                except ItemDeletedOnCloudError:
                    if rebuild_snapshot:
                        raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                    ledger.remove_failed_item(task_id, f"contact_avatar:{fid}")
                    stats["skipped"] += 1
                except TaskCancelledError:
                    raise
                except MiCloudError as exc:
                    if exc.code == "AUTH_EXPIRED":
                        raise
                    stats["failed"] += 1
                    ledger.record_failed_item(
                        task_id=task_id,
                        item_id=f"contact_avatar:{fid}",
                        album_id="contact",
                        is_shared=False,
                        file_name=stem,
                        error_code=exc.code,
                        error_message=str(exc),
                        attempts=1,
                        item_json=json.dumps({"contactId": cid, "fileId": fid}, ensure_ascii=False),
                    )

        if stats["failed"] > 0:
            return "partial", f"通讯录备份完成（部分文件未更新）：共 {len(contacts)} 位联系人，更新 {stats['downloaded']}，失败 {stats['failed']}"
        return "succeeded", f"通讯录备份完成：共 {len(contacts)} 位联系人，更新 {stats['downloaded']}，跳过 {stats['skipped']}"

    def execute_sms_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        include_locked = bool(task.get("smsIncludeLocked", True))
        export_md = bool(task.get("smsExportMarkdown", True))
        export_csv = bool(task.get("smsExportCsv", True))
        lookup_contacts = bool(task.get("smsLookupContacts", True))

        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        master_rel = self._service._repair_verify.archive_rel_path(ledger, task_id, "sms")
        sms_json_logical = f"{target_dir}/{master_rel or 'sms_archive.json'}"
        self._service._prepare_pending_root_for_write(task, sms_json_logical, consume=False)
        existing_raw, archive_digest = self._service._repair_verify.read_archive_baseline(ledger, task_id, "sms", master_rel, sms_json_logical, sync_stats=stats)
        published_archive_matches = False
        if existing_raw is not None:
            existing_msgs = validate_existing_archive_payload(
                existing_raw,
                list_key="messages",
                logical_path=sms_json_logical,
            )
            # Published fingerprints describe the last written archive, not an older restored copy.
            row = ledger.get_synced_item(task_id, "sms:json") or {}
            published_archive_matches = archive_digest == (row.get("diskSha1") or row.get("sha1"))
        else:
            if not rebuild_snapshot and master_rel is not None and self.has_prior_archive_evidence(task_id, ledger, target_dir, "sms"):
                raise MiCloudError(
                    "STRUCTURED_ARCHIVE_MISSING",
                    "本地短信主归档 sms_archive.json 已缺失但仍存在历史备份记录或派生产物，已中止同步以防覆盖现有历史；"
                    "请先恢复主归档文件，或通过「完整性校验 → 补拉」显式重建",
                    409,
                )
            existing_msgs = []

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        threads = self._service._op("list_sms_threads", list_sms_threads)(
            client,
            cancel_event=cancel_event,
            retry_backoff_sec=self._service._retry_backoff_sec,
        )
        deduped_threads: list[tuple[str, str | None]] = []
        seen_tids: set[str] = set()
        current_fps: dict[str, str] = {}
        for th in threads:
            tid = str(th.get("threadId") or th.get("id") or "").strip()
            if not tid or tid in seen_tids:
                continue
            seen_tids.add(tid)
            fp = sms_thread_fingerprint(th)
            if fp is not None:
                current_fps[tid] = fp
            deduped_threads.append((tid, fp))

        cache_meta = ledger.get_sms_thread_cache_meta(task_id)
        published_skip_count = 0
        checkpoint_reuse_tids: list[str] = []
        to_fetch: list[tuple[str, str | None]] = []
        for tid, fp in deduped_threads:
            if fp is not None and tid in cache_meta:
                cached_fp, is_pub, has_msgs = cache_meta[tid]
                if cached_fp == fp and is_pub and published_archive_matches:
                    published_skip_count += 1
                    continue
                if cached_fp == fp and (not is_pub) and has_msgs:
                    checkpoint_reuse_tids.append(tid)
                    continue
            to_fetch.append((tid, fp))

        total_steps = len(deduped_threads) + (1 if include_locked else 0)
        completed_count = published_skip_count + len(checkpoint_reuse_tids)
        pending_ckpts: list[tuple[str, str, list[dict[str, Any]]]] = []
        workers = (
            4 if (isinstance(client, MiCloudClient) and getattr(client, "_http_pool", None) is not None) else 1
        )

        if to_fetch:
            self._service._update_progress(
                phase="downloading",
                currentFile=f"会话 {to_fetch[0][0][-6:]}",
                processed=completed_count,
                totalItems=max(1, total_steps),
                percent=_compute_progress_percent(completed_count, max(1, total_steps), allow_complete=False),
            )

        def _on_thread_done(tid: str, fp: str | None, msgs: list[dict[str, Any]]) -> None:
            nonlocal completed_count
            completed_count += 1
            if fp is not None:
                pending_ckpts.append((tid, fp, msgs))
                if len(pending_ckpts) >= 25:
                    ledger.save_sms_thread_checkpoints(task_id, pending_ckpts)
                    pending_ckpts.clear()
            self._service._update_progress(
                phase="downloading",
                currentFile=f"会话 {tid[-6:]}",
                processed=completed_count,
                totalItems=max(1, total_steps),
                percent=_compute_progress_percent(completed_count, max(1, total_steps), allow_complete=False),
            )

        fetched_msgs: list[dict[str, Any]] = []
        try:
            if to_fetch:
                fetched_msgs = fetch_sms_threads_messages(
                    client,
                    to_fetch,
                    micloud_keys,
                    cancel_event=cancel_event,
                    max_workers=workers,
                    retry_backoff_sec=self._service._retry_backoff_sec,
                    on_thread_done=_on_thread_done,
                )
        finally:
            if pending_ckpts:
                try:
                    ledger.save_sms_thread_checkpoints(task_id, pending_ckpts)
                except sqlite3.Error as exc:
                    self._service._log(logging.WARNING, "sms_checkpoint_save_error", task_id=task_id, exc_type=type(exc).__name__)
                pending_ckpts.clear()

        incoming: list[dict[str, Any]] = []
        if checkpoint_reuse_tids:
            try:
                incoming.extend(ledger.load_sms_thread_checkpoint_messages(task_id, checkpoint_reuse_tids))
            except ValueError as exc:
                raise MiCloudError(
                    "SMS_CHECKPOINT_INVALID",
                    "本地短信续传检查点损坏，已停止同步并保留原归档与检查点；"
                    "请先完整备份任务目录与账本，再联系维护者排查或另选空目录重建任务",
                    409,
                ) from exc
        incoming.extend(fetched_msgs)

        if include_locked:
            incoming.extend(
                list_locked_sms(
                    client,
                    micloud_keys,
                    cancel_event=cancel_event,
                    retry_backoff_sec=self._service._retry_backoff_sec,
                )
            )

        merged = merge_sms_records(existing_msgs, incoming, phone_map)
        json_bytes = json.dumps(
            {"count": len(merged), "messages": merged},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        assert_structured_json_within_limit(json_bytes, sms_json_logical)
        self._service._prepare_pending_root_for_write(task, sms_json_logical)

        master_written = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="sms:json",
            album_id="sms",
            root_logical=target_dir,
            rel_path="sms_archive.json",
            is_absolute_rel=False,
            file_name="sms_archive.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        if master_written is None:
            return ("failed" if stats["failed"] else "succeeded"), "短信主归档已保留，未更新派生文件。"
        ledger.mark_sms_threads_published(task_id, current_fps)
        if export_csv:
            csv_bytes = render_sms_csv(merged, phone_map)
            self._service._write_versioned_structured_file(
                task_id=task_id,
                ledger=ledger,
                item_id="sms:csv",
                album_id="sms",
                root_logical=target_dir,
                rel_path="sms_archive.csv",
                is_absolute_rel=False,
                file_name="sms_archive.csv",
                data=csv_bytes,
                media_type="document",
                mime_type="text/csv",
                mtime_ms=0,
                archive_history=False,
                cancel_event=cancel_event,
                stats=stats,
            )
        if export_md:
            conv_owners: dict[str, set[str]] = collections.defaultdict(set)
            conv_rows: list[tuple[str, str]] = []
            # Files left on disk after forgetting a ledger row, saving a copy,
            # or an interrupted publish are still occupied. Their ownership
            # cannot be inferred from a newly generated conversation name.
            _, conv_dir = self._service.sandbox.normalize_logical_and_host_path(f"{target_dir}/conversations")
            disk_conv_names: dict[str, set[str]] = collections.defaultdict(set)
            try:
                with os.scandir(conv_dir) as entries:
                    for ent in entries:
                        disk_conv_names[drive_smb_name_key(ent.name)].add(ent.name)
            except FileNotFoundError:
                pass
            reserved_conv_keys = set(disk_conv_names)
            for r in ledger.iter_synced_items(task_id):
                iid = str(r.get("itemId") or "")
                if not iid.startswith("sms_conv:"):
                    continue
                ck = iid.split(":", 1)[1]
                rfname = str(r.get("fileName") or "").strip()
                if not rfname:
                    continue
                rkey = drive_smb_name_key(rfname)
                reserved_conv_keys.add(rkey)
                conv_owners[rkey].add(ck)
                conv_rows.append((ck, rfname))
            existing_conv_files: dict[str, str] = {}
            for ck, rfname in conv_rows:
                rkey = drive_smb_name_key(rfname)
                # A case-/Unicode-equivalent but differently spelled on-disk
                # entry without proven ownership is not safe to overwrite.
                if len(conv_owners.get(rkey, set())) == 1 and not (disk_conv_names.get(rkey, set()) - {rfname}):
                    existing_conv_files.setdefault(ck, rfname)
            conv_entries = build_sms_conversation_markdowns(
                merged,
                phone_map,
                existing_filenames=existing_conv_files,
                reserved_smb_keys=reserved_conv_keys,
            )
            for conv_key, fname, md_text in conv_entries:
                self._service._write_versioned_structured_file(
                    task_id=task_id,
                    ledger=ledger,
                    item_id=f"sms_conv:{conv_key}",
                    album_id="sms",
                    root_logical=target_dir,
                    rel_path=f"conversations/{fname}",
                    is_absolute_rel=False,
                    file_name=fname,
                    data=md_text.encode("utf-8"),
                    media_type="document",
                    mime_type="text/markdown",
                    mtime_ms=0,
                    archive_history=False,
                    cancel_event=cancel_event,
                    stats=stats,
                )
        if stats["failed"]:
            return "partial", f"短信主归档已确认，{stats['failed']} 项导出未更新。"
        return "succeeded", f"短信备份完成：共归档 {len(merged)} 条短信（更新 {stats['downloaded']}，跳过 {stats['skipped']}）"

    def execute_calllog_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        export_csv = bool(task.get("calllogExportCsv", True))
        lookup_contacts = bool(task.get("calllogLookupContacts", True))

        self._service._task_store.safe_cleanup_stale_staging(target_dir, "", task=task)
        self._service._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        phone_map = (fetch_contact_phone_map(client, cancel_event=cancel_event, strict=rebuild_snapshot)
                     if lookup_contacts else {})
        incoming = self._service._op("list_calllogs", list_calllogs)(client, micloud_keys, cancel_event=cancel_event)
        master_rel = self._service._repair_verify.archive_rel_path(ledger, task_id, "calllog")
        cl_json_logical = f"{target_dir}/{master_rel or 'calllog_archive.json'}"
        self._service._prepare_pending_root_for_write(task, cl_json_logical, consume=False)
        existing_raw, _ = self._service._repair_verify.read_archive_baseline(ledger, task_id, "calllog", master_rel, cl_json_logical, sync_stats=stats)
        if existing_raw is not None:
            existing_rows = validate_existing_archive_payload(
                existing_raw,
                list_key="records",
                logical_path=cl_json_logical,
            )
        else:
            if master_rel is not None and self.has_prior_archive_evidence(task_id, ledger, target_dir, "calllog"):
                raise MiCloudError(
                    "STRUCTURED_ARCHIVE_MISSING",
                    "本地通话记录主归档 calllog_archive.json 已缺失但仍存在历史备份记录或派生产物，已中止同步以防覆盖现有历史；"
                    "请先恢复主归档文件，或通过「完整性校验 → 补拉」显式重建",
                    409,
                )
            existing_rows = []
        merged = merge_calllog_records(existing_rows, incoming, phone_map)
        json_bytes = json.dumps(
            {"count": len(merged), "records": merged},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        assert_structured_json_within_limit(json_bytes, cl_json_logical)
        self._service._prepare_pending_root_for_write(task, cl_json_logical)

        master_written = self._service._write_versioned_structured_file(
            task_id=task_id,
            ledger=ledger,
            item_id="calllog:json",
            album_id="calllog",
            root_logical=target_dir,
            rel_path="calllog_archive.json",
            is_absolute_rel=False,
            file_name="calllog_archive.json",
            data=json_bytes,
            media_type="document",
            mime_type="application/json",
            mtime_ms=0,
            archive_history=False,
            cancel_event=cancel_event,
            stats=stats,
        )
        if master_written is None:
            return ("failed" if stats["failed"] else "succeeded"), "通话记录主归档已保留，未更新派生文件。"
        if export_csv:
            csv_bytes = render_calllog_csv(merged, phone_map)
            self._service._write_versioned_structured_file(
                task_id=task_id,
                ledger=ledger,
                item_id="calllog:csv",
                album_id="calllog",
                root_logical=target_dir,
                rel_path="calllog_archive.csv",
                is_absolute_rel=False,
                file_name="calllog_archive.csv",
                data=csv_bytes,
                media_type="document",
                mime_type="text/csv",
                mtime_ms=0,
                archive_history=False,
                cancel_event=cancel_event,
                stats=stats,
            )
        if stats["failed"]:
            return "partial", f"通话记录主归档已确认，{stats['failed']} 项导出未更新。"
        return "succeeded", f"通话记录备份完成：共归档 {len(merged)} 条记录（更新 {stats['downloaded']}，跳过 {stats['skipped']}）"

