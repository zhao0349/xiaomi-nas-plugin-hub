"""Structured archive helpers and Xiaomi Notes/Todo sync execution."""

from __future__ import annotations



import collections
import hashlib
import json
import os
import posixpath
import stat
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
from xmhub_micloudbackup.calllog import render_calllog_csv
from shared.plugin_families.xiaomi_account.e2ee import E2eeError
from xmhub_micloudbackup.gallery import (
    safe_date_taken_ms as _safe_date_taken_ms,
    PRIVATE_ALBUM_ID,
    ItemDeletedOnCloudError,
    TaskCancelledError,
)
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.notes import (
    NOTE_DEFAULT_FOLDER_LABEL,
    PRIVATE_NOTE_FOLDER_ID,
    build_disambiguated_note_stem,
    build_note_stem,
    decrypt_note_entry,
    download_note_attachment,
    extract_note_attachments,
    infer_attachment_extension,
    render_note_markdown_with_source,
    render_todos_markdown,
)
from xmhub_micloudbackup.paths import (
    DRIVE_HISTORY_DIR_NAME,
    drive_disambiguated_segment,
    drive_smb_name_key,
    sanitize_id_segment,
)
from xmhub_micloudbackup.sms import (
    build_sms_conversation_markdowns,
    render_sms_csv,
)
from xmhub_micloudbackup.structured_io import (
    atomic_write_bytes_file,
    open_regular_read,
    read_existing_json_file,
    sanitize_structured_name,
)






import sys


from xmhub_micloudbackup.service_helpers import (
    _classify_note_folder,
    _compute_progress_percent,
    _is_strict_subpath,
    _smb_path_segments_key,
)


def _svc() -> Any:
    return sys.modules["xmhub_micloudbackup.service"]


class ServiceNotesSyncMixin:
    """Structured archive helpers and Xiaomi Notes/Todo sync execution."""

    def _resolve_synced_item_paths(self, task: dict[str, Any], row: dict[str, Any]) -> tuple[str, Path]:
        rel = str(row.get("relPath") or "").strip()
        if str(row.get("albumId") or "") in (PRIVATE_ALBUM_ID, PRIVATE_NOTE_FOLDER_ID) and rel.startswith("/"):
            logical = rel
        elif rel.startswith("/"):
            logical = rel
        else:
            logical = f"{str(task['targetDir']).rstrip('/')}/{rel.lstrip('/')}"
        return self.sandbox.normalize_logical_and_host_path(logical)

    def _inspect_existing_structured_file(self, host_path: Path) -> tuple[bool, str | None]:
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

    def _structured_file_sha1(self, host_path: Path) -> str | None:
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

    @staticmethod
    def _archive_rel_path(ledger, task_id, kind):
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
    def _managed_structured_sha1(ledger, task_id, item_id, rel, choice):
        """None means unmanaged; an empty digest is a claimed copy without evidence."""
        if not choice and not ledger.get_rebuild_committed(task_id):
            return None
        row = ledger.get_synced_item(task_id, item_id)
        if row and row["relPath"] == rel:
            return row["diskSha1"] or ""
        if choice and not row and item_id in ("sms:json", "calllog:json"):
            return choice["cloudSha1"]  # survives an explicit forget of a managed master copy
        return "" if choice else None

    def _read_archive_baseline(self, ledger, task_id, kind, rel, logical, *, sync_stats=None):
        """Check the exact bytes we parsed, before they can contribute records to an export."""
        if rel is None:
            return None, None
        h = hashlib.sha1()
        raw = read_existing_json_file(self.sandbox, logical, digest_update=h.update)
        if raw is None:
            return None, None
        item_id = f"{kind}:json"
        digest = h.hexdigest()
        choice = ledger.get_rebuild_decision(task_id, item_id)
        expected = self._managed_structured_sha1(ledger, task_id, item_id, rel, choice)
        if expected is not None and digest != expected:
            message = f"本地主归档 {rel} 与上次确认的内容不符，未用于生成导出。请先校验并修复主归档。"
            if sync_stats is not None:
                ledger.record_failed_item(task_id=task_id, item_id=item_id, album_id=kind, is_shared=False,
                    file_name=Path(rel).name, error_code="REBUILD_COPY_CHANGED", error_message=message, attempts=0, item_json="{}")
                sync_stats["failed"] += 1
            raise MiCloudError("REBUILD_COPY_CHANGED", message, 409)
        return raw, digest

    @staticmethod
    def _mark_stale_archive_exports(ledger, task, kind, records, phone_map):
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

    def _write_versioned_structured_file(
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
        if self._skip_retained(ledger, task_id, item_id, album_id, choice, source_sha1 or new_sha1, stats,
                               path=choice["actualPath"] if choice and choice["actualPath"] else rel_path):
            return None
        if choice:
            rel_path = choice["actualPath"]
            if rel_path.startswith("/") != is_absolute_rel or (is_absolute_rel and not rel_path.startswith(root_logical.rstrip("/") + "/")):
                raise MiCloudError("REBUILD_PRIVATE_SCOPE_CHANGED", "输出的私密状态或目录已变化，未写入原位重建副本。", 409)
            file_name = rel_path.rsplit("/", 1)[-1]
        logical_path = rel_path if is_absolute_rel else f"{root_logical.rstrip('/')}/{rel_path.lstrip('/')}"
        _, host_path = self.sandbox.normalize_logical_and_host_path(logical_path)
        exists, existing_sha1 = self._inspect_existing_structured_file(host_path)
        trusted_sha1 = self._managed_structured_sha1(ledger, task_id, item_id, rel_path, choice)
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
                    self._check_rebuild_copy(target, trusted_sha1, cancel_event)
                if archive_history and exists:
                    hist_rel = rel_path.removeprefix(root_logical.rstrip("/") + "/") if is_absolute_rel else rel_path
                    _svc().archive_drive_file_to_history(self.sandbox, root_logical, target, hist_rel,
                                                  cancel_event=cancel_event, keep_source=True)

            try:
                _, written_len, written_sha1 = atomic_write_bytes_file(
                    self.sandbox, logical_path, data, cancel_event=cancel_event,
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

    def _has_prior_archive_evidence(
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
            _, target_host = self.sandbox.normalize_logical_and_host_path(target_dir)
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

    def _reuse_note_attachment(
        self,
        task: dict[str, Any],
        row: dict[str, Any],
        att: dict[str, str],
        att_logical_dir: str,
        *,
        default_filename: str,
        item_id: str,
        mtime_ms: int,
        cancel_event: threading.Event,
        path_allowed: Callable[[Path], bool],
    ) -> tuple[str, int | None, str | None] | None:
        """Return a reusable name and, if moved, the materialized size and digest."""
        old_logical, old_host = self._resolve_synced_item_paths(task, row)
        expected_size = int(row.get("sizeBytes") or 0)
        expected_sha1 = str(row.get("sha1") or "").strip().lower()
        digest = att["digest"]
        if digest and expected_sha1 != digest:
            return None
        if old_logical.rsplit("/", 1)[0] == att_logical_dir:
            st = os.lstat(old_host)
            if stat.S_ISREG(st.st_mode) and (expected_size <= 0 or st.st_size == expected_size):
                return str(row["fileName"]), None, None
            return None

        # Materialize a moved or case-renamed attachment only from verified bytes.
        with open_regular_read(
            old_host, unsafe_error=MiCloudError("STRUCTURED_TARGET_UNSAFE", "历史笔记附件不是普通文件", 409),
        ) as opened:
            if opened is None:
                return None
            stream, st = opened
            if expected_size > 0 and st.st_size != expected_size:
                return None
            src_bytes = stream.read()
        actual_sha1 = hashlib.sha1(src_bytes).hexdigest().lower()
        if (expected_sha1 and actual_sha1 != expected_sha1) or (digest and actual_sha1 != digest):
            return None

        name = str(row.get("fileName") or default_filename)
        logical = f"{att_logical_dir}/{name}"
        _, host = self.sandbox.normalize_logical_and_host_path(logical)
        if not path_allowed(host):
            return None
        try:
            same_file = host.exists() and not host.is_symlink() and os.path.samefile(old_host, host)
        except OSError:
            same_file = False
        if same_file or self._structured_file_sha1(host) == actual_sha1:
            return name, len(src_bytes), actual_sha1
        if host.exists() or host.is_symlink():
            p = Path(name)
            name = f"{p.stem}_{hashlib.sha256(item_id.encode('utf-8')).hexdigest()[:8]}{p.suffix}"
            logical = f"{att_logical_dir}/{name}"
            if not path_allowed(host.with_name(name)):
                return None
        self._prepare_pending_root_for_write(task, logical)
        _, size, sha1 = atomic_write_bytes_file(
            self.sandbox, logical, src_bytes, cancel_event=cancel_event, overwrite=False, mtime_ms=mtime_ms,
        )
        return name, size, sha1

    def _execute_note_sync(
        self,
        *,
        task: dict[str, Any],
        client: MiCloudClient,
        ledger: AccountLedger,
        micloud_keys: dict[int, str],
        cancel_event: threading.Event,
        stats: dict[str, int],
        rebuild_snapshot: bool = False,
        capture_links: Callable[..., None] | None = None,
        matched_attachment: Callable[..., Any] | None = None,
        allocate_attachment: Callable[[str, str, str], str] | None = None,
    ) -> tuple[str, str]:
        task_id = str(task["id"])
        target_dir = str(task["targetDir"]).rstrip("/")
        include_todo = bool(task.get("includeTodo", True))
        archive_history = bool(task.get("noteArchiveHistory", True))
        include_private = bool(task.get("includePrivateNotes", False))
        private_eff = str(task.get("privateEffectivePath") or "").rstrip("/") if include_private else ""
        if include_private and private_eff:
            self._validate_intra_task_private_root(
                task_type="note",
                target_dir=target_dir,
                private_effective_path=private_eff,
            )

        self._safe_cleanup_stale_staging(target_dir, private_eff, task=task)
        self._update_progress(phase="scanning", processed=0, totalItems=None, percent=None)

        reg_entries, folders = _svc().list_notes_and_folders(client, cancel_event=cancel_event)
        priv_entries = _svc().list_private_notes(client, cancel_event=cancel_event) if (include_private and private_eff) else []

        # Deduplicate note IDs so a note appearing in both lists is processed once as private.
        work_items: list[tuple[dict[str, Any], bool]] = []
        seen_note_ids: set[str] = set()
        for entries, private_hint in ((priv_entries, True), (reg_entries, False)):
            for e in entries:
                nid = str(e.get("id") or "").strip()
                if nid and nid not in seen_note_ids:
                    seen_note_ids.add(nid)
                    work_items.append((e, private_hint))

        if rebuild_snapshot:
            # Pagination order is not part of the cloud snapshot. Allocate the
            # plain attachment name to the same note at preview and confirmation.
            work_items.sort(key=lambda item: str(item[0]["id"]))

        # Item 4 + Historical Private Root Isolation:
        # Reserve internal names, active private root, historical configured private roots,
        # and any existing ledger private-note directory sitting under target_dir.
        reserved_folder_keys = {
            drive_smb_name_key(DRIVE_HISTORY_DIR_NAME),
            drive_smb_name_key("todos"),
        }
        tgt_l, tgt_h = self._resolve_path_keys(target_dir)

        def _reserve_private_root_if_nested(priv_path: str) -> None:
            if not priv_path:
                return
            pl, ph = self._resolve_path_keys(priv_path)
            if tgt_l and len(pl) > len(tgt_l) and pl[: len(tgt_l)] == tgt_l:
                reserved_folder_keys.add(pl[len(tgt_l)])
            if tgt_h and len(ph) > len(tgt_h) and ph[: len(tgt_h)] == tgt_h:
                reserved_folder_keys.add(ph[len(tgt_h)])

        if include_private and private_eff:
            _reserve_private_root_if_nested(private_eff)
        for hist_root in task.get("historicalPrivateRoots") or []:
            _reserve_private_root_if_nested(str(hist_root or "").strip())
        # Resolve the ledger once for both historical private root reservations
        # and paired MD/JSON ownership. Keep all claims before choosing a stem.
        note_path_owners: dict[tuple[tuple[str, ...], str], set[str]] = collections.defaultdict(set)
        stem_candidates: list[tuple[str, tuple[str, ...], str, str]] = []
        existing_note_stems: dict[tuple[str, tuple[str, ...]], str] = {}
        for row in ledger.iter_synced_items(task_id):
            iid = str(row.get("itemId") or "")
            private_row = str(row.get("albumId") or "") == PRIVATE_NOTE_FOLDER_ID
            note_document = iid.startswith(("note_md:", "note_json:"))
            if not private_row and not note_document:
                continue
            try:
                row_logical, _ = self._resolve_synced_item_paths(task, row)
            except SecurityBoundaryError:
                continue
            parent_dir = row_logical.rsplit("/", 1)[0]
            if private_row:
                private_root = parent_dir
                if iid.startswith("note_att:") and parent_dir.endswith("/attachments"):
                    private_root = parent_dir.rsplit("/", 1)[0]
                _reserve_private_root_if_nested(private_root)
            if note_document:
                owner_nid = iid.split(":", 1)[1]
                parent_key = _smb_path_segments_key(parent_dir)
                name = Path(row_logical).name
                file_key = drive_smb_name_key(name)
                note_path_owners[(parent_key, file_key)].add(owner_nid)
                # A copied Markdown is a single output, not a rename of the whole MD/JSON pair.
                choice = ledger.get_rebuild_decision(task_id, iid)
                if choice and choice["actualPath"]:
                    name = Path(choice["relPath"]).name
                    file_key = drive_smb_name_key(name)
                    note_path_owners[(parent_key, file_key)].add(owner_nid)
                stem_candidates.append((owner_nid, parent_key, file_key, Path(name).stem))
        for owner_nid, parent_key, file_key, stem_candidate in stem_candidates:
            if stem_candidate and len(note_path_owners[(parent_key, file_key)]) == 1:
                existing_note_stems.setdefault((owner_nid, parent_key), stem_candidate)

        all_folder_ids = sorted(
            {str(fid).strip() for fid in folders.keys() if str(fid).strip() and str(fid).strip() != PRIVATE_NOTE_FOLDER_ID}
            | {
                str(e.get("folderId") or "0").strip() or "0"
                for e in reg_entries
                if str(e.get("folderId") or "0").strip() != PRIVATE_NOTE_FOLDER_ID
            }
        )
        raw_base_by_fid: dict[str, str] = {}
        base_key_counts: collections.Counter[str] = collections.Counter()
        for fid in all_folder_ids:
            fname_raw = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
            base_seg = sanitize_structured_name(
                fname_raw,
                fid,
                default_prefix="folder",
                max_chars=50,
                reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
            )
            raw_base_by_fid[fid] = base_seg
            base_key_counts[drive_smb_name_key(base_seg)] += 1

        folder_dir_map: dict[str, str] = {}
        occupied_folder_keys: dict[str, str] = {}

        def _resolve_regular_folder_dir(fid: str) -> str:
            if fid in folder_dir_map:
                return folder_dir_map[fid]
            fname_raw = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
            base_seg = raw_base_by_fid.get(fid) or sanitize_structured_name(
                fname_raw,
                fid,
                default_prefix="folder",
                max_chars=50,
                reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
            )
            bkey = drive_smb_name_key(base_seg)
            if (
                base_key_counts.get(bkey, 0) <= 1
                and bkey not in reserved_folder_keys
                and bkey not in occupied_folder_keys
            ):
                folder_dir_map[fid] = base_seg
                occupied_folder_keys[bkey] = fid
                return base_seg
            token = hashlib.sha256(fid.encode("utf-8")).hexdigest()[:8]
            counter = 0
            while True:
                suffix = f"_{token}" + (f"_{counter}" if counter > 0 else "")
                cand = sanitize_structured_name(
                    drive_disambiguated_segment(base_seg, suffix, is_folder=True),
                    fid,
                    default_prefix="folder",
                    max_chars=80,
                    reserved_names=frozenset({DRIVE_HISTORY_DIR_NAME, "todos"}),
                )
                ckey = drive_smb_name_key(cand)
                if ckey not in reserved_folder_keys and ckey not in occupied_folder_keys:
                    folder_dir_map[fid] = cand
                    occupied_folder_keys[ckey] = fid
                    return cand
                counter += 1

        for fid in all_folder_ids:
            _resolve_regular_folder_dir(fid)

        def _allocate_note_stem(dir_logical: str, nid: str, decrypted_note: dict[str, Any]) -> str:
            dir_key = _smb_path_segments_key(dir_logical)

            def _try_claim_pair(st: str) -> bool:
                keys = [(dir_key, drive_smb_name_key(f"{st}{ext}")) for ext in (".md", ".json")]
                # A legacy shared filename always has another owner and cannot be reused.
                if any(note_path_owners.get(key, set()) - {nid} for key in keys):
                    return False
                for key in keys:
                    note_path_owners[key].add(nid)
                return True

            reused = existing_note_stems.get((nid, dir_key))
            if reused and _try_claim_pair(reused):
                return reused
            preferred = build_note_stem(decrypted_note)
            if _try_claim_pair(preferred):
                return preferred
            for counter in range(0, 1000):
                cand = build_disambiguated_note_stem(decrypted_note, counter=counter)
                if _try_claim_pair(cand):
                    return cand
            raise MiCloudError("NOTE_NAME_CONFLICT", "笔记文件名冲突过多，已中止覆盖", 409)

        def _record_note_failure(
            nid: str, fid: str, private: bool, code: str, message: str, file_name: str | None = None,
        ) -> None:
            stats["failed"] += 1
            ledger.record_failed_item(
                task_id=task_id,
                item_id=f"note:{nid}",
                album_id=PRIVATE_NOTE_FOLDER_ID if private else fid,
                is_shared=False,
                file_name=file_name or f"note_{nid}",
                error_code=code,
                error_message=message,
                attempts=1,
                item_json=json.dumps({"id": nid, "isPrivate": private}, ensure_ascii=False),
            )

        total_items = len(work_items) + (1 if include_todo else 0)
        self._update_progress(
            phase="downloading",
            processed=0,
            totalItems=total_items,
            percent=_compute_progress_percent(0, total_items, allow_complete=(total_items == 0)),
        )

        processed = 0
        for summary_entry, hint_is_private in work_items:
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            nid = str(summary_entry.get("id") or "").strip()
            if not nid:
                processed += 1
                continue
            try:
                detail = _svc().fetch_note_detail(client, nid)
            except ItemDeletedOnCloudError:
                if rebuild_snapshot:
                    raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                ledger.remove_failed_item(task_id, f"note:{nid}")
                stats["skipped"] += 1
                processed += 1
                continue
            except (TaskCancelledError, E2eeError):
                raise
            except MiCloudError as exc:
                if exc.code == "AUTH_EXPIRED":
                    raise
                _record_note_failure(nid, str(summary_entry.get("folderId") or "0"), hint_is_private, exc.code, str(exc))
                processed += 1
                continue

            try:
                decrypted = decrypt_note_entry(detail, micloud_keys)
            except E2eeError as exc:
                if exc.code == "E2EE_UNLOCK_REQUIRED":
                    raise
                _record_note_failure(nid, str(summary_entry.get("folderId") or "0"), hint_is_private, exc.code, str(exc))
                processed += 1
                continue

            # Item 3: Trust detail classification before publishing anywhere.
            detail_fid, detail_is_priv = _classify_note_folder(decrypted)
            if detail_is_priv is None:
                _record_note_failure(
                    nid, str(summary_entry.get("folderId") or "0"), hint_is_private,
                    "NOTE_CLASSIFICATION_UNKNOWN", "云端笔记详情缺少 folderId，无法确认普通或私密归属，已拒绝写入",
                )
                processed += 1
                continue

            is_private = bool(detail_is_priv)
            if is_private and (not include_private or not private_eff):
                # Reclassified as private while private notes are disabled: skip without
                # writing to regular directory or deleting historical regular backups.
                stats["skipped"] += 1
                processed += 1
                continue

            fid = detail_fid
            if is_private:
                folder_name = "私密笔记"
                base_logical_dir = private_eff
                root_for_history = private_eff
                rel_prefix = ""
            else:
                folder_name = folders.get(fid) or NOTE_DEFAULT_FOLDER_LABEL
                safe_folder = _resolve_regular_folder_dir(fid)
                base_logical_dir = f"{target_dir}/{safe_folder}"
                root_for_history = target_dir
                rel_prefix = safe_folder

            try:
                stem = _allocate_note_stem(base_logical_dir, nid, decrypted)
            except MiCloudError as exc:
                _record_note_failure(nid, fid, is_private, exc.code, str(exc))
                processed += 1
                continue

            self._prepare_pending_root_for_write(task, base_logical_dir, consume=False)
            mtime_ms = _safe_date_taken_ms(decrypted.get("modifyDate") or decrypted.get("createDate"))
            self._update_progress(
                phase="downloading",
                currentFile=f"{stem}.md",
                processed=processed,
                totalItems=total_items,
                percent=_compute_progress_percent(processed, total_items, allow_complete=False),
            )

            attachment_failed = False
            attachments = extract_note_attachments(decrypted)
            att_rel_map: dict[str, str] = {}
            original_attachment_links: dict[str, str] = {}
            if attachments:
                att_logical_dir = f"{base_logical_dir}/attachments"
                _, att_host_dir = self.sandbox.normalize_logical_and_host_path(att_logical_dir)

                def _ensure_att_dir(pl: str = att_logical_dir) -> Path:
                    self._prepare_pending_root_for_write(task, pl)
                    _, resolved = self.sandbox.ensure_host_dir(pl, validate_new_segments=False)
                    return resolved

                for att in attachments:
                    att_id = att["fileId"]
                    ext = infer_attachment_extension(att["mimeType"], ".bin")
                    att_fname = f"{sanitize_id_segment(att_id, default='att')}{ext}"
                    att_item_id = f"note_att:{nid}:{att_id}"
                    choice = ledger.get_rebuild_decision(task_id, att_item_id)
                    att_parent = att_logical_dir if is_private else f"{rel_prefix}/attachments"
                    if choice:
                        original_attachment_links[att_id] = "attachments/" + choice["relPath"].rsplit("/", 1)[-1]
                    if self._skip_retained(ledger, task_id, att_item_id, PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                                           choice, att.get("digest"), stats):
                        # Do not link a foreign or outdated local binary as verified evidence of a note.
                        continue
                    if choice:
                        saved_parent, _, att_fname = choice["actualPath"].rpartition("/")
                    existing_att = ledger.get_synced_item(task_id, att_item_id)
                    if allocate_attachment is not None:
                        att_fname = allocate_attachment(att_logical_dir, att_item_id, att_fname)
                    elif existing_att and not choice:
                        # If a claimed copy goes missing, redownload to that same
                        # leaf, not a sibling note's canonical attachment.
                        parent, _, leaf = existing_att["relPath"].rpartition("/")
                        if parent == att_parent:
                            att_fname = leaf
                    def attachment_allowed(path, parent=att_parent, iid=att_item_id):
                        return not ledger.is_rebuild_path_retained(task_id, f"{parent}/{path.name}", item_id=iid)

                    try:
                        if choice and saved_parent != att_parent:
                            raise MiCloudError("REBUILD_COPY_MOVED", "笔记目录已变化，原位重建副本未被覆盖。", 409)
                        att_path = f"{att_parent}/{att_fname}"
                        protect = choice or (task.get("rebuildCommittedTask") and existing_att and existing_att["relPath"] == att_path)
                        copy_output = self._attachment_copy_output(att_path if protect else None, existing_att,
                                                                   att_host_dir / att_fname, cancel_event)
                        if (existing_att is not None and (not choice or existing_att["relPath"] == choice["actualPath"])
                                and not ledger.is_rebuild_path_retained(task_id, str(existing_att["relPath"]), item_id=att_item_id)):
                            try:
                                reused = self._reuse_note_attachment(
                                    task, existing_att, att, att_logical_dir,
                                    default_filename=att_fname, item_id=att_item_id,
                                    mtime_ms=mtime_ms, cancel_event=cancel_event, path_allowed=attachment_allowed,
                                )
                                if reused is not None:
                                    written_name, written_size, written_sha1 = reused
                                    if written_size is not None:
                                        stored_rel = (
                                            f"{att_logical_dir}/{written_name}"
                                            if is_private else f"{rel_prefix}/attachments/{written_name}"
                                        )
                                        ledger.record_synced_item(
                                            task_id=task_id,
                                            item_id=att_item_id,
                                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                                            is_shared=False,
                                            file_name=written_name,
                                            rel_path=stored_rel,
                                            size_bytes=written_size,
                                            sha1=str(written_sha1),
                                            disk_sha1=str(written_sha1),
                                            media_type="attachment",
                                            mime_type=att["mimeType"],
                                            date_taken_ms=mtime_ms,
                                        )
                                    att_rel_map[att_id] = f"attachments/{written_name}"
                                    ledger.remove_failed_item(task_id, att_item_id)
                                    stats["skipped"] += 1
                                    continue
                            except (SecurityBoundaryError, MiCloudError, OSError):
                                pass
                        dl_res = (matched_attachment(att, att_logical_dir, att_fname, _ensure_att_dir)
                                  if matched_attachment else None)
                        if dl_res is None:
                            dl_res = download_note_attachment(
                                client,
                                file_id=att_id,
                                mime_type=att["mimeType"],
                                digest=att["digest"],
                                micloud_keys=micloud_keys,
                                sandbox=self.sandbox,
                                dest_dir=att_host_dir,
                                dest_logical_dir=att_logical_dir,
                                final_filename=att_fname,
                                path_allowed=attachment_allowed,
                                **copy_output,
                                ensure_dest_dir=_ensure_att_dir,
                                speed_limit_kbps=int(task.get("speedLimitKBps") or 0),
                                cancel_event=cancel_event,
                            )
                        actual_att_name = str(dl_res.get("fileName") or att_fname)
                        att_rel_map[att_id] = f"attachments/{actual_att_name}"
                        stored_att_rel = (
                            f"{att_logical_dir}/{actual_att_name}"
                            if is_private
                            else f"{rel_prefix}/attachments/{actual_att_name}"
                        )
                        ledger.record_synced_item(
                            task_id=task_id,
                            item_id=att_item_id,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                            is_shared=False,
                            file_name=actual_att_name,
                            rel_path=stored_att_rel,
                            size_bytes=int(dl_res.get("fileSize", dl_res["bytes"])),
                            sha1=str(dl_res["sha1"]),
                            disk_sha1=str(dl_res.get("diskSha1") or dl_res["sha1"]),
                            media_type="attachment",
                            mime_type=att["mimeType"],
                            date_taken_ms=mtime_ms,
                        )
                        ledger.remove_failed_item(task_id, att_item_id)
                        if dl_res["status"] == "downloaded":
                            stats["downloaded"] += 1
                            stats["bytes"] += int(dl_res["bytes"])
                        else:
                            stats["skipped"] += 1
                    except ItemDeletedOnCloudError:
                        if rebuild_snapshot:
                            raise MiCloudError("REBUILD_CHANGED", "云端条目在枚举期间已变更，请重新预检", 409)
                        ledger.remove_failed_item(task_id, att_item_id)
                        stats["skipped"] += 1
                    except (TaskCancelledError, E2eeError):
                        raise
                    except MiCloudError as exc:
                        if exc.code == "AUTH_EXPIRED":
                            raise
                        attachment_failed = True
                        stats["failed"] += 1
                        ledger.record_failed_item(
                            task_id=task_id,
                            item_id=att_item_id,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                            is_shared=False,
                            file_name=att_fname,
                            error_code=exc.code,
                            error_message=str(exc),
                            attempts=1,
                            item_json=json.dumps({"noteId": nid, "fileId": att_id, "isPrivate": is_private}, ensure_ascii=False),
                        )

            if capture_links is not None and att_rel_map:
                capture_links(nid, folder_name, is_private, att_rel_map)
            # The document may remain pinned in its old folder after the cloud note moves.
            md_iid = f"note_md:{nid}"
            md_choice = ledger.get_rebuild_decision(task_id, md_iid)
            if md_choice and md_choice["action"] == "keep_both":
                pinned = md_choice["actualPath"]
                if pinned.startswith("/") == is_private and (not is_private or _is_strict_subpath(pinned, private_eff)):
                    folder = posixpath.dirname(pinned)
                    current = base_logical_dir if is_private else rel_prefix
                    if folder != current:
                        for key, link in att_rel_map.items():
                            original_attachment_links.setdefault(key, link)
                        att_rel_map = {key: posixpath.relpath(f"{current}/{link}", folder or ".")
                                       for key, link in att_rel_map.items()}
            md_bytes, source_md_sha1 = render_note_markdown_with_source(
                decrypted, folder_name, att_rel_map, original_attachment_links, is_private=is_private)
            json_bytes = json.dumps(decrypted, ensure_ascii=False, indent=2).encode("utf-8")
            document_dir = base_logical_dir if is_private else rel_prefix

            # Final defense-in-depth check that neither path belongs to another note ID.
            dir_key_check = _smb_path_segments_key(base_logical_dir)
            for ext_chk in (".md", ".json"):
                other_owners = note_path_owners.get((dir_key_check, drive_smb_name_key(f"{stem}{ext_chk}")), set()) - {nid}
                if other_owners:
                    raise MiCloudError("NOTE_NAME_CONFLICT", "笔记目标路径已被其他笔记占用，已中止覆盖", 409)

            self._prepare_pending_root_for_write(task, base_logical_dir)
            try:
                for ext, data, mime in (("md", md_bytes, "text/markdown"), ("json", json_bytes, "application/json")):
                    if ext == "md" and attachment_failed:
                        # The last complete Markdown remains authoritative until all its links can be published.
                        ledger.record_failed_item(task_id=task_id, item_id=md_iid,
                            album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid, is_shared=False,
                            file_name=f"{stem}.md", error_code="NOTE_LINKS_PENDING",
                            error_message="附件未就绪，已保留原笔记正文；修复附件或重新同步后更新。", attempts=0, item_json="{}")
                        continue
                    self._write_versioned_structured_file(
                        task_id=task_id, ledger=ledger, item_id=f"note_{ext}:{nid}",
                        album_id=PRIVATE_NOTE_FOLDER_ID if is_private else fid,
                        root_logical=root_for_history, rel_path=f"{document_dir}/{stem}.{ext}",
                        is_absolute_rel=is_private, file_name=f"{stem}.{ext}", data=data,
                        source_sha1=source_md_sha1 if ext == "md" else None,
                        media_type="document", mime_type=mime, mtime_ms=mtime_ms,
                        archive_history=archive_history, cancel_event=cancel_event, stats=stats,
                    )
                ledger.remove_failed_item(task_id, f"note:{nid}")
            except TaskCancelledError:
                raise
            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                if isinstance(exc, MiCloudError) and exc.code == "AUTH_EXPIRED":
                    raise
                _record_note_failure(nid, fid, is_private, getattr(exc, "code", "NOTE_WRITE_FAILED"), str(exc), f"{stem}.md")
            processed += 1

        if include_todo:
            if cancel_event.is_set():
                raise TaskCancelledError("任务已停止")
            self._update_progress(
                phase="downloading",
                currentFile="todos.md",
                processed=processed,
                totalItems=total_items,
                percent=_compute_progress_percent(processed, total_items, allow_complete=False),
            )
            todos = _svc().list_todos(client, micloud_keys, cancel_event=cancel_event)
            todo_json = json.dumps({"count": len(todos), "todos": todos}, ensure_ascii=False, indent=2).encode("utf-8")
            todo_md = render_todos_markdown(todos).encode("utf-8")
            self._prepare_pending_root_for_write(task, f"{target_dir}/todos")
            try:
                for ext, data, mime in (("json", todo_json, "application/json"), ("md", todo_md, "text/markdown")):
                    self._write_versioned_structured_file(
                        task_id=task_id, ledger=ledger, item_id=f"todo:{ext}", album_id="todo",
                        root_logical=target_dir, rel_path=f"todos/todos.{ext}", is_absolute_rel=False,
                        file_name=f"todos.{ext}", data=data, media_type="document", mime_type=mime,
                        mtime_ms=0, archive_history=archive_history, cancel_event=cancel_event, stats=stats,
                    )
            except TaskCancelledError:
                raise
            except (MiCloudError, SecurityBoundaryError, OSError) as exc:
                if isinstance(exc, MiCloudError) and exc.code == "AUTH_EXPIRED":
                    raise
                stats["failed"] += 1
                ledger.record_failed_item(
                    task_id=task_id,
                    item_id="todo:json",
                    album_id="todo",
                    is_shared=False,
                    file_name="todos.json",
                    error_code=getattr(exc, "code", "TODO_WRITE_FAILED"),
                    error_message=str(exc),
                    attempts=1,
                    item_json=json.dumps({"id": "todo"}, ensure_ascii=False),
                )

        if stats["failed"] > 0:
            st = "failed" if (stats["downloaded"] == 0 and stats["skipped"] == 0) else "partial"
            label = "备份失败" if st == "failed" else "备份完成（部分失败）"
            return st, f"{label}：更新 {stats['downloaded']}，跳过 {stats['skipped']}，失败 {stats['failed']}"
        return "succeeded", f"备份完成：更新 {stats['downloaded']}，跳过 {stats['skipped']}"
