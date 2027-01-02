"""Build a structured manifest from the production exporters, never from the destination.

JSON, Markdown, CSV and vCards have no Xiaomi file digest. Comparing the actual
export bytes (including downloaded attachments) is meaningful; hashing a listing
or an old copy of the user's archive is not. For an attachment with a current
cloud SHA-1, a matching local byte stream avoids a second cloud download. Never import timestamped history.
"""
from __future__ import annotations

import json
import posixpath
from copy import deepcopy
from pathlib import Path
import os
import hashlib
import re
import threading
from tempfile import TemporaryDirectory

from hub.security import DataPoolSandbox
from xmhub_micloudbackup.ledger import AccountLedger
from xmhub_micloudbackup.paths import drive_disambiguated_segment, drive_smb_name_key
from xmhub_micloudbackup.notes import note_xml_to_markdown, stage_verified_attachment
from xmhub_micloudbackup.rebuild import LocalEntry, RebuildError, _checked_path, _stamp
from xmhub_micloudbackup.auth import MiCloudError
from xmhub_micloudbackup.structured_io import MAX_STRUCTURED_JSON_BYTES, open_regular_read
from xmhub_micloudbackup.rebuild_provider import snapshot_from_allocated_rows


class _RenderLedger(AccountLedger):
    """Old names may reserve an output name, but are not evidence of a current output."""

    def __init__(self, path):
        super().__init__(path)
        self.emitted = set()
        self.attachment_names = {}
        self.attachment_owners = {}

    def record_synced_item(self, **row):
        super().record_synced_item(**row)
        self.emitted.add(row["item_id"])

    def reserve_names(self, task_id, evidence):
        for row in evidence:
            if row["itemId"].startswith("note_att:"):
                # Reserve only the name, never old attachment contents. Legacy
                # notes may share one physical file: just one keeps its plain name.
                parent, _, name = row["relPath"].rpartition("/")
                directory = row["logicalRoot"].rstrip("/") + "/" + parent
                key = drive_smb_name_key(directory), drive_smb_name_key(name)
                if self.attachment_owners.setdefault(key, row["itemId"]) == row["itemId"]:
                    self.attachment_names[(key[0], row["itemId"])] = name
                continue
            # Only these allocators look up old output names. In particular never
            # seed aggregate archives, SMS checkpoints, or old attachment content.
            if not row["itemId"].startswith(("note_md:", "note_json:", "contact_avatar:", "sms_conv:")):
                continue
            path = row["relPath"]
            if row.get("private"):
                path = row["logicalRoot"].rstrip("/") + "/" + path
            super().record_synced_item(
                task_id=task_id, item_id=row["itemId"], album_id=row["albumId"],
                is_shared=row["isShared"], file_name=row["fileName"], rel_path=path,
                size_bytes=row["sizeBytes"], sha1=row["sha1"], disk_sha1=row["diskSha1"],
                date_taken_ms=row["dateTakenMs"],
            )

    def allocate_attachment(self, directory, item_id, preferred):
        # Only rebuild needs one manifest path per item; ordinary backup keeps
        # its compatible legacy aliases and reuses committed per-item paths.
        directory = drive_smb_name_key(directory)
        name = self.attachment_names.get((directory, item_id), preferred)
        tag = hashlib.sha256(item_id.encode()).hexdigest()[:8]
        for n in range(1000):
            candidate = (name if n == 0 else drive_disambiguated_segment(
                preferred, "_" + tag + (f"-{n}" if n > 1 else ""), is_folder=False))
            if self.attachment_owners.setdefault((directory, drive_smb_name_key(candidate)), item_id) == item_id:
                return candidate
        raise RebuildError("笔记附件重名过多，无法分配独立路径")


class _StructuredSource:
    def __init__(self, staging, rows, files, links):
        self.staging = staging
        self.files = files
        self.links = links
        self.bound = {}
        self.snapshot = snapshot_from_allocated_rows(sorted(rows, key=lambda r: (r["relPath"], r["itemId"])), complete=True)

    def fetch(self, entry, *, metadata, cancel):
        if cancel is not None and cancel.is_set():
            raise RebuildError("重建已取消", code="REBUILD_CANCELLED")
        return self.files[entry.item_id].open("rb")

    def bind_paths(self, mapping, *, private):
        self.bound[private] = mapping

    def prepare(self, entry, path, *, metadata, cancel):
        # Re-render from authenticated content; never text-replace link-looking
        # snippets in the user's note body. The JSON candidate belongs to this
        # enumeration, not to the NAS destination being reconciled.
        if entry.item_id not in self.links:
            return
        nid, folder, private, original = self.links[entry.item_id]
        mapping = self.bound.get(private, {})
        parent = posixpath.dirname(mapping.get(entry.item_id, entry.rel_path))
        paths = {fid: posixpath.relpath(mapping[f"note_att:{nid}:{fid}"], parent or ".")
                 for fid in original if f"note_att:{nid}:{fid}" in mapping}
        if paths == original:
            return
        if cancel is not None and cancel.is_set():
            raise RebuildError("重建已取消", code="REBUILD_CANCELLED")
        source = self.files[f"note_json:{nid}"]
        if source.stat().st_size > MAX_STRUCTURED_JSON_BYTES:
            raise RebuildError("笔记过大，无法安全生成附件链接")
        with source.open(encoding="utf-8") as f:
            note = json.load(f)
        path.write_bytes(note_xml_to_markdown(note, folder, paths, is_private=private).encode("utf-8"))

    def close(self):
        self.staging.cleanup()


def _matching_attachment(service, staged_sandbox, task, cancel, known_local, descriptor, folder, name, create):
    # A live note descriptor may supply a real plaintext digest but no size.
    # Only that current digest (never an old SQLite row) can authorize reuse.
    expected = str(descriptor.get("digest") or "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}", expected):
        return None
    logical = folder.rstrip("/") + "/" + name
    for key in ("privateEffectivePath", "targetDir"):
        root = (task.get(key) or "").rstrip("/")
        if root and logical.startswith(root + "/"):
            break
    else:
        raise RebuildError("附件不属于本次重建目录")
    _, real_root = service.sandbox.normalize_logical_and_host_path(root)
    source = _checked_path(service.sandbox, real_root, root, logical[len(root) + 1:])
    try:
        with open_regular_read(source, unsafe_error=RebuildError("本地附件不是普通文件")) as opened:
            if opened is None:
                return None
            stream, before = opened
            def chunks():
                for block in iter(lambda: stream.read(65536), b""):
                    if cancel.is_set():
                        raise RebuildError("重建已取消", code="REBUILD_CANCELLED")
                    yield block
            # The private staging copy validates SHA-1 as it streams. No
            # prehash or second read of the actual user file is needed.
            result = stage_verified_attachment(staged_sandbox, folder, name, chunks(), digest=expected,
                                               ensure_dest_dir=create, cancel_event=cancel)
            if (_stamp(source.lstat()) == _stamp(before) == _stamp(os.fstat(stream.fileno()))
                    and result["fileSize"] == before.st_size):
                known_local[logical] = LocalEntry(logical, "file", before.st_size, expected, _stamp(before))
            return result
    except MiCloudError as exc:
        if exc.code == "NOTE_ATTACHMENT_SHA1_MISMATCH":
            return None
        raise
    except (OSError, RebuildError):
        if cancel.is_set():
            raise
        return None


def build_source(service, task, *, drive_segments, evidence, cancel, progress=None):
    """Render one complete, privately staged candidate tree on the external pool."""
    kind = task["taskType"]
    if kind not in ("note", "contact", "sms", "calllog"):
        raise RebuildError("不支持的结构化任务类型")
    cancel = cancel if cancel is not None else threading.Event()
    if cancel.is_set():
        raise RebuildError("重建已取消", code="REBUILD_CANCELLED")
    account = task["accountId"]
    client = service._get_client(account)
    parent = service.sandbox.ensure_pool_staging_dir("micloudbackup/rebuild")
    staging = TemporaryDirectory(prefix="export-", dir=parent)
    try:
        base = Path(staging.name)
        sandbox = DataPoolSandbox(base, service.sandbox.owner_id, require_ready=True)
        sandbox.data_root.mkdir(parents=True)
        # The ordinary exporters see the exact same logical roots/names, but a
        # different filesystem, ledger and service state. No schedulers, session
        # persistence, notification, or scanning the real user tree for candidates.
        renderer = type(service)(base / "state", sandbox, start_scheduler=False, start_realtime=False,
                                 retry_backoff_sec=service._retry_backoff_sec)
        try:
            if progress:
                renderer._update_progress = lambda **kw: progress(
                    phase="scanning", processed=kw.get("processed", 0), totalItems=kw.get("totalItems"), percent=None)
            known_local = {}
            book = _RenderLedger(base / "render.sqlite3")
            try:
                args = deepcopy(task)
                args["targetDirPendingEmptyCheck"] = args["privateDirPendingEmptyCheck"] = False
                task_id = str(args["id"])
                book.reserve_names(task_id, evidence)
                stats = {"downloaded": 0, "skipped": 0, "failed": 0, "bytes": 0}
                options = {} if kind == "contact" else {"micloud_keys": service._micloud_key_map(account)}
                links = {}
                if kind == "note":
                    def capture(nid, folder, private, paths):
                        links[f"note_md:{nid}"] = (nid, folder, private, dict(paths))
                    options["capture_links"] = capture
                    options["allocate_attachment"] = book.allocate_attachment
                    options["matched_attachment"] = lambda *a: _matching_attachment(service, sandbox, args, cancel, known_local, *a)
                status, _ = getattr(renderer, f"_execute_{kind}_sync")(
                    task=args, client=client, ledger=book, cancel_event=cancel, stats=stats,
                    rebuild_snapshot=True, **options,
                )
                if status != "succeeded" or stats["failed"]:
                    raise RebuildError("云端归档或附件获取不完整，请重试重建")
                if cancel.is_set():
                    raise RebuildError("重建已取消", code="REBUILD_CANCELLED")
                rows, files = [], {}
                for row in book.iter_synced_items(task_id):
                    item_id = row["itemId"]
                    if item_id not in book.emitted:
                        continue
                    logical, host = renderer._resolve_synced_item_paths(args, row)
                    private = kind == "note" and row["albumId"] == "2" and row["relPath"].startswith("/")
                    logical_root = args["privateEffectivePath"] if private else args["targetDir"]
                    path = Path(logical).relative_to(logical_root).as_posix()
                    # diskSha1 here is observed on a freshly fetched/rendered artifact
                    # (never the destination); sha1 on an attachment may refer to a
                    # different wire representation used by the ordinary sync ledger.
                    rows.append({**row, "relPath": path, "private": private, "generated": True,
                                 "sourceSha1": row["sha1"], "sha1": row["diskSha1"], "size": host.stat().st_size})
                    if item_id in links:
                        nid, _, _, paths = links[item_id]
                        rows[-1]["dependsOn"] = tuple(f"note_att:{nid}:{fid}" for fid in paths)
                    files[item_id] = host
                # Markdown may change solely because a confirmed attachment
                # copy now has a different local name. Its underlying note JSON
                # identifies the note content independently of those links.
                by_id = {row["itemId"]: row for row in rows}
                for iid, (nid, _, _, _) in links.items():
                    md = by_id.get(iid)
                    note = by_id.get(f"note_json:{nid}")
                    if md is not None and note is not None:
                        md["revision"] = note["sha1"]
                result = _StructuredSource(staging, rows, files, links)
                result.known_local = known_local
                return result
            finally:
                book.close()
        finally:
            renderer.close()
    except BaseException:
        staging.cleanup()
        raise
