"""Plan, verify and publish in-place rebuilds with the task’s normal cloud source and account ledger."""
from __future__ import annotations

import logging
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any
from collections.abc import Iterable, Mapping

from xmhub_micloudbackup.ledger import RebuildLedgerScope, rebuild_scope
from xmhub_micloudbackup.paths import drive_smb_name_key
from xmhub_micloudbackup.rebuild import (
    CloudEntry, LedgerEvidence, RebuildError, RebuildPlan,
    apply_validated_root, plan_rebuild, valid_sha1,
)


@dataclass(frozen=True)
class ManifestSnapshot:
    entries: tuple[CloudEntry, ...]
    complete: bool
    item_metadata: Mapping[str, Mapping[str, Any]]
    drive_segments: tuple[tuple[str, str, str, str], ...] = ()
    gallery_cursors: tuple[tuple[str, str], ...] = ()
    drive_nodes: tuple[dict, ...] = ()
    drive_cursor: tuple[str, str] | None = None


@dataclass(frozen=True)
class _ProviderContext:
    scope: RebuildLedgerScope
    task_id: str
    snapshot: ManifestSnapshot


def snapshot_from_allocated_rows(rows: Iterable[Mapping[str, Any]], *, complete: bool,
                                 drive_segments: Iterable[tuple[str, str, str, str]] = (),
                                 gallery_cursors: Iterable[tuple[str, str]] = (),
                                 drive_nodes=(), drive_cursor=None) -> ManifestSnapshot:
    """Adapt normalized enumerator rows after the task's path allocator.

    relPath must be the allocated path (and relative to the normal task root).
    Raw cloud file names are not a source of path ownership. For structured
    outputs lacking real cloud size/SHA-1, leave those fields absent.
    """
    entries = []
    metadata = {}
    for row in rows:
        item_id = str(row.get("itemId") or row.get("id") or "")
        path = str(row.get("relPath") or "")
        kind = str(row.get("kind") or "file")
        raw_size = row.get("size")
        raw_sha = row.get("sha1")
        # Do not use the local disk size, a synthetic JSON hash, or the cloud
        # metadata revision as proof of equality with cloud file bytes.
        entries.append(CloudEntry(item_id, path, kind,
                                  raw_size if type(raw_size) is int else None,
                                  raw_sha.lower() if valid_sha1(raw_sha) else None))
        if item_id and item_id not in metadata:
            metadata[item_id] = {k: deepcopy(row[k]) for k in
                                 ("albumId", "isShared", "mediaType", "mimeType", "dateTakenMs", "parentId",
                                  "private", "ledger", "generated", "revision", "anchor", "suffix", "sourceSha1", "dependsOn")
                                 if k in row}
            if isinstance(raw_sha, str) and raw_sha and not valid_sha1(raw_sha):
                metadata[item_id]["unverifiedDigest"] = raw_sha  # A change invalidates the preview, not proof of bytes.
    return ManifestSnapshot(tuple(entries), complete is True, metadata, tuple(drive_segments), tuple(sorted(gallery_cursors)),
                            tuple(drive_nodes), drive_cursor)


def _drive_slots(segments):
    owners = {}
    for parent, node, _, segment in segments:
        slot = (parent, drive_smb_name_key(segment))
        if owners.get(slot, node) != node:
            raise RebuildError("conflicting Drive sibling reservation")
        owners[slot] = node
    return owners


def _merge_drive_segments(old, new):
    rows = {}
    for parent, node, base, segment in (*old, *new):
        identity = (parent, node, base)
        if rows.get(identity, segment) != segment:
            raise RebuildError("inconsistent Drive path reservation")
        rows[identity] = segment
    result = tuple(sorted((*identity, segment) for identity, segment in rows.items()))
    _drive_slots(result)
    return result


@dataclass(frozen=True)
class TaskPlan:
    roots: tuple[RebuildPlan, ...]
    context: _ProviderContext

    @property
    def logical_root(self):
        return self.roots[0].logical_root

    @property
    def complete(self):
        return all(p.complete for p in self.roots)

    @property
    def evidence(self):
        return any(p.evidence for p in self.roots)

    @property
    def entries(self):
        return tuple(e for p in self.roots for e in p.entries)

    def key(self, root, path):
        return path if root == self.logical_root else root + "/" + path





REBUILD_WRITE_BATCH_SIZE = 250
REBUILD_WRITE_FLUSH_INTERVAL_SEC = 1.0

from xmhub_micloudbackup.rebuild_conflicts import (  # noqa: E402
    RebuildUserError,
    TaskRebuildConflictsMixin,
    _build_retained_index,
    _close,
    _file_progress,
    _index_decision,
    _is_path_retained_by_other,
)


class TaskRebuildProvider(TaskRebuildConflictsMixin):
    def __init__(
        self,
        sandbox,
        *,
        get_ledger,
        source_factory,
        write_batch_size: int = REBUILD_WRITE_BATCH_SIZE,
        write_flush_interval_sec: float = REBUILD_WRITE_FLUSH_INTERVAL_SEC,
    ):
        self._sandbox = sandbox
        self._get_ledger = get_ledger
        self._source_factory = source_factory
        self._write_batch_size = max(1, int(write_batch_size))
        self._write_flush_interval_sec = max(0.0, float(write_flush_interval_sec))

    @staticmethod
    def _cancelled(cancel):
        if cancel is not None and cancel.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")

    def _read(self, task, cancel, own, *, book=None, progress=None, only_ids=None):
        self._cancelled(cancel)
        scope = rebuild_scope(task)
        roots = [scope.target_dir] + ([scope.private_dir] if scope.private_dir else [])
        prior = []
        evidence = {}
        book = book if book is not None else self._get_ledger(scope.account_id)
        current = list(book.iter_synced_items(str(task["id"])))
        for root in roots:
            own(root)
            rows = list(book.get_rebuild_evidence(scope, logical_root=root))
            # A stopped background run has durable rows of its own. Those are
            # equally trusted proof if the cloud identity, digest and path still match.
            for row in current:
                path = str(row["relPath"])
                if path.startswith("/"):
                    if root == scope.private_dir and path.startswith(root + "/"):
                        rows.append(dict(row, relPath=path.removeprefix(root + "/")))
                elif root == scope.target_dir:
                    rows.append(row)
            evidence[root] = tuple(LedgerEvidence(r["itemId"], r["sha1"], r["diskSha1"],
                                                   r["sizeBytes"], r["relPath"]) for r in rows)
            prior.extend(dict(r, logicalRoot=root, private=root != scope.target_dir) for r in rows)
        old = (_merge_drive_segments(book.get_rebuild_drive_segments(scope),
                                     book.list_drive_path_segments(str(task["id"]))) if scope.task_type == "drive" else ())
        args = dict(drive_segments=tuple(old), evidence=tuple(prior), cancel=cancel, progress=progress)
        # Report actual enumeration progress from the ordinary source.
        if progress is not None:
            progress(phase="scanning", processed=0, totalItems=None, percent=None)
        source = self._source_factory(deepcopy(task), **args)
        try:
            self._cancelled(cancel)
            snap = source.snapshot
            if not isinstance(snap, ManifestSnapshot):
                raise RebuildError("invalid provider manifest")
            snapshot = ManifestSnapshot(tuple(sorted(snap.entries, key=lambda e: (e.rel_path, e.item_id))),
                                        snap.complete is True, deepcopy(dict(snap.item_metadata)),
                                        _merge_drive_segments(old, snap.drive_segments), tuple(sorted(snap.gallery_cursors)),
                                        snap.drive_nodes, snap.drive_cursor)
            if scope.task_type != "drive" and snapshot.drive_segments:
                raise RebuildError("drive reservations on a non-drive manifest")
            slots = _drive_slots(snapshot.drive_segments)
            per_root = {r: [] for r in roots}
            ids = set()
            for e in snapshot.entries:
                m = snapshot.item_metadata.get(e.item_id, {})
                if e.item_id in ids or (m.get("private") and not scope.private_dir):
                    raise RebuildError("ambiguous manifest identity or root")
                ids.add(e.item_id)
                per_root[scope.private_dir if m.get("private") else scope.target_dir].append(e)
                if e.kind != "file":
                    continue
                if m.get("ledger", True) and (not isinstance(m.get("albumId"), str) or not m["albumId"]):
                    raise RebuildError("missing ledger identity")
                date = m.get("dateTakenMs", 0)
                if type(m.get("isShared", False)) is not bool or type(date) is not int or not 0 <= date <= 9_007_199_254_740_991:
                    raise RebuildError("invalid ledger metadata")
                if scope.task_type == "drive":
                    slot = (m.get("parentId"), drive_smb_name_key(e.rel_path.rsplit("/", 1)[-1]))
                    if not slot[0] or slots.get(slot) != e.item_id:
                        raise RebuildError("drive manifest lacks an allocated reservation")
            prefix = scope.target_dir + "/"
            nested = scope.private_dir.removeprefix(prefix) if scope.private_dir.startswith(prefix) else ""
            total = sum(e.kind == "file" and (only_ids is None or e.item_id in only_ids) for e in snapshot.entries)
            checking = _file_progress(progress, "rebuilding", total)
            checking()
            plans = tuple(plan_rebuild(self._sandbox, root, entries, manifest_complete=snapshot.complete,
                                       evidence=evidence[root], check_ownership=own, cancel_event=cancel,
                                       excluded_subtree=nested if root == scope.target_dir else "",
                                       only_ids=only_ids, known_local=getattr(source, "known_local", None),
                                       progress=checking)
                          for root, entries in per_root.items())
            checking()
            return book, source, TaskPlan(plans, _ProviderContext(scope, str(task["id"]), snapshot))
        except BaseException:
            _close(source)
            raise

    @staticmethod
    def _row(plan, root, snap, item):
        m = snap.item_metadata[item.item_id]
        return dict(itemId=item.item_id, albumId=m["albumId"], isShared=m.get("isShared", False),
                    fileName=item.rel_path.rsplit("/", 1)[-1], relPath=plan.key(root.logical_root, item.rel_path),
                    sizeBytes=item.size, sha1=m.get("sourceSha1") or item.cloud_sha1, diskSha1=item.disk_sha1,
                    mediaType=m.get("mediaType", ""), mimeType=m.get("mimeType", ""), dateTakenMs=m.get("dateTakenMs", 0))

    @staticmethod
    def _record_row(book, tid, row, *, pending_sidecar=""):
        book.record_synced_item(task_id=tid, item_id=row["itemId"], album_id=row["albumId"],
                                is_shared=row["isShared"], file_name=row["fileName"], rel_path=row["relPath"],
                                size_bytes=row["sizeBytes"], sha1=row["sha1"], disk_sha1=row["diskSha1"],
                                media_type=row["mediaType"], mime_type=row["mimeType"], date_taken_ms=row["dateTakenMs"],
                                pending_sidecar=pending_sidecar)

    @staticmethod
    def _group_paths(root, snap, conflicts):
        # A sidecar may not describe a primary whose conflict is unresolved.
        # A generated note referring to a deferred attachment must also wait.
        paths = {e.cloud.item_id: e for e in root.entries if e.cloud and e.cloud.item_id}
        ids = {paths_id for paths_id, e in paths.items() if e.rel_path in conflicts}
        while True:
            added = set()
            for iid, entry in paths.items():
                m = snap.item_metadata.get(iid, {})
                anchor = m.get("anchor")
                if anchor and (anchor in ids or iid in ids):
                    added.update((iid, anchor))
                if set(m.get("dependsOn", ())) & ids:
                    added.add(iid)
            if added <= ids:
                break
            ids.update(added)
        return {paths[iid].rel_path for iid in ids if iid in paths}

    @staticmethod
    def _synced_paths_by_root(book, tid, plan, *, omit_ids=()):
        by_root = {r.logical_root: {} for r in plan.roots}
        for item_id, path in book.list_synced_item_paths(tid, exclude_pending_conflicts=True):
            if item_id in omit_ids:
                continue
            if not path.startswith("/"):
                by_root[plan.logical_root][item_id] = path
                continue
            for r in plan.roots:
                if r.logical_root != plan.logical_root and path.startswith(r.logical_root + "/"):
                    by_root[r.logical_root][item_id] = path.removeprefix(r.logical_root + "/")
                    break
        return by_root

    def _execute_root(self, source, task, plan, root, *, book, cancel, check_ownership, progress,
                      stats, decisions=None, selected_ids=None, defer=(), segments=None, on_verified=None, omit_ids=(),
                      retry_sidecar="", retained_owners=None, synced_paths=None):
        snap = plan.context.snapshot
        scope = plan.context.scope
        tid = plan.context.task_id
        entries = {e.cloud.item_id: e for e in root.entries if e.cloud and e.cloud.item_id}
        slots = _drive_slots(segments or snap.drive_segments)
        buffered_segments: list[tuple[str, str, str, str]] = []
        buffered_synced: list[dict[str, Any]] = []
        buffered_sidecars: list[dict[str, Any]] = []
        last_flush = time.monotonic()

        def flush_verified():
            nonlocal last_flush
            if not (buffered_segments or buffered_synced or buffered_sidecars):
                return
            book.record_rebuild_verified_batch(
                tid,
                drive_segments=buffered_segments,
                synced_items=buffered_synced,
                sidecars=buffered_sidecars,
            )
            if synced_paths is not None:
                for row in buffered_synced:
                    rel = row["rel_path"]
                    if root.logical_root == plan.logical_root and not rel.startswith("/"):
                        synced_paths[row["item_id"]] = rel
                    elif root.logical_root != plan.logical_root and rel.startswith(root.logical_root + "/"):
                        synced_paths[row["item_id"]] = rel.removeprefix(root.logical_root + "/")
            buffered_segments.clear()
            buffered_synced.clear()
            buffered_sidecars.clear()
            last_flush = time.monotonic()

        def fetch(entry):
            return source.fetch(entry, metadata=snap.item_metadata[entry.item_id], cancel=cancel)
        def prepare(entry, path):
            source.prepare(entry, path, metadata=snap.item_metadata[entry.item_id], cancel=cancel)
        def can_copy(entry, path):
            logical = plan.key(root.logical_root, path)
            if retained_owners is not None:
                if _is_path_retained_by_other(retained_owners, book, logical, item_id=entry.item_id):
                    return False
            elif book.is_rebuild_path_retained_by_other(tid, logical, item_id=entry.item_id):
                return False
            if scope.task_type != "drive":
                return True
            return slots.get((snap.item_metadata[entry.item_id]["parentId"], drive_smb_name_key(path.rsplit("/", 1)[-1])),
                             entry.item_id) == entry.item_id
        def remember(items):
            nonlocal last_flush
            for v in items:
                m = snap.item_metadata[v.item_id]
                e = entries[v.item_id]
                logical = plan.key(root.logical_root, v.rel_path)
                claim = None
                if segments is not None and scope.task_type == "drive":
                    parent, key = m["parentId"], drive_smb_name_key(v.rel_path.rsplit("/", 1)[-1])
                    if slots.get((parent, key), v.item_id) != v.item_id:
                        raise RebuildError("Drive copy belongs to another item")
                    if (parent, key) not in slots:
                        claim = (parent, v.item_id, "\x00actual:" + key, v.rel_path.rsplit("/", 1)[-1])
                        if on_verified is not None:
                            # Reserve a resolved copy before publishing its row; a
                            # later ordinary sync must see that actual path's owner.
                            book.reserve_drive_path_segments(tid, [claim])
                        segments.add(claim)
                        slots[parent, key] = v.item_id
                row = self._row(plan, root, snap, v) if m.get("ledger", True) else None
                if on_verified is not None:
                    on_verified(v, row, logical)
                else:
                    if not (buffered_segments or buffered_synced or buffered_sidecars):
                        last_flush = time.monotonic()
                    if claim is not None:
                        buffered_segments.append(claim)
                    if row is not None:
                        buffered_synced.append({
                            "item_id": row["itemId"],
                            "album_id": row["albumId"],
                            "is_shared": row["isShared"],
                            "file_name": row["fileName"],
                            "rel_path": row["relPath"],
                            "size_bytes": row["sizeBytes"],
                            "sha1": row["sha1"],
                            "disk_sha1": row["diskSha1"],
                            "media_type": row["mediaType"],
                            "mime_type": row["mimeType"],
                            "date_taken_ms": row["dateTakenMs"],
                            "pending_sidecar": retry_sidecar,
                        })
                    else:
                        buffered_sidecars.append({
                            "item_id": v.item_id,
                            "rel_path": logical,
                            "disk_sha1": v.disk_sha1,
                            "finish_retry": bool(retry_sidecar),
                        })
                    if ((len(buffered_synced) + len(buffered_sidecars)) >= self._write_batch_size
                            or (time.monotonic() - last_flush) >= self._write_flush_interval_sec):
                        flush_verified()
                if retry_sidecar:
                    # One retry item has one outcome. Publish the primary now, but count success
                    # only after the generated companion has been verified and recorded too.
                    if row is not None:
                        if e.status != "identical":
                            stats["bytes"] += v.size
                    elif entries[m["anchor"]].status == "identical":
                        stats["skipped"] += 1
                    else:
                        stats["downloaded"] += 1
                    continue
                if e.status == "identical" and e.rel_path == v.rel_path:
                    stats["reused"] = stats.get("reused", 0) + 1
                    stats["skipped"] += 1
                else:
                    stats["downloaded"] += 1
                    stats["bytes"] += v.size
        source_bind_paths = getattr(source, "bind_paths", None)
        bind_paths = None
        if callable(source_bind_paths):
            if synced_paths is not None:
                current_paths = synced_paths
            else:
                current_paths = {}
                for item_id, path in book.list_synced_item_paths(tid, exclude_pending_conflicts=True):
                    if item_id in omit_ids:
                        continue
                    if root.logical_root == plan.logical_root and not path.startswith("/"):
                        current_paths[item_id] = path
                    elif root.logical_root != plan.logical_root and path.startswith(root.logical_root + "/"):
                        current_paths[item_id] = path.removeprefix(root.logical_root + "/")
            def bind_paths(paths):
                source_bind_paths({**current_paths, **paths}, private=root.logical_root != plan.logical_root)
        def on_failure(entry, exc):
            flush_verified()
            return self._ordinary_failure(book, source, plan, entry, stats, exc)
        root_info = {e.item_id: snap.item_metadata.get(e.item_id, {}) for e in root.manifest}
        try:
            result = apply_validated_root(
                self._sandbox, root, decisions=decisions or {}, fetch=fetch, check_ownership=check_ownership,
                record_verified=remember, cancel_event=cancel, allow_copy_destination=can_copy,
                prepare_download=prepare if callable(getattr(source, "prepare", None)) else None,
                bind_paths=bind_paths,
                dependencies={iid: m["dependsOn"] for iid, m in root_info.items() if m.get("dependsOn")},
                companions={iid: (m["anchor"], m["suffix"]) for iid, m in root_info.items() if m.get("anchor")},
                defer_paths=defer, selected_ids=selected_ids, on_progress=progress,
                on_failure=on_failure if on_verified is None else None,
            )
        except BaseException:
            try:
                flush_verified()
            except Exception:
                logging.getLogger("micloudbackup").warning("rebuild_verified_flush_failed", exc_info=True)
            raise
        flush_verified()
        return result


    def run(self, task, *, ledger, cancel, check_ownership, progress, stats, run_id):
        book, source, plan = self._read(task, cancel, check_ownership, book=ledger, progress=progress)
        try:
            if not plan.complete:
                raise RebuildUserError("云端或本地清单不完整，未执行重建", code="REBUILD_INCOMPLETE")
            snap = plan.context.snapshot
            segments = set(snap.drive_segments)
            tid = plan.context.task_id
            decisions_map = book.list_rebuild_decisions(tid)
            retained_owners = _build_retained_index(book, decisions_map)
            syncing = _file_progress(progress, "downloading", sum(e.kind == "file" for e in snap.entries), stats)
            for root in plan.roots:
                conflicts = {e.rel_path for e in root.entries if e.status in ("different", "unknown", "type_conflict")}
                unverified_missing = set()
                for e in root.entries:
                    if e.status == "unknown" and e.local is None and e.cloud and e.cloud.item_id:
                        if self._ordinary_failure(book, source, plan, e, stats):
                            unverified_missing.add(e.rel_path)
                conflicts -= unverified_missing
                for e in root.entries:
                    if not e.cloud or not e.cloud.item_id or e.rel_path in unverified_missing:
                        continue
                    choice = decisions_map.get(e.cloud.item_id)
                    if choice and choice["action"] in ("pending_conflict", "keep_local", "keep_both"):
                        conflicts.add(e.rel_path)
                ordinary_defer = self._group_paths(root, snap, unverified_missing) | unverified_missing
                defer = (self._group_paths(root, snap, conflicts) | conflicts) - unverified_missing
                pending_conflicts_batch: list[dict[str, Any]] = []
                last_conflict_flush = time.monotonic()

                def flush_conflicts():
                    nonlocal last_conflict_flush
                    if not pending_conflicts_batch:
                        return
                    book.record_rebuild_conflicts_batch(tid, pending_conflicts_batch)
                    pending_conflicts_batch.clear()
                    last_conflict_flush = time.monotonic()

                try:
                    for e in root.entries:
                        if e.rel_path not in defer or not e.cloud or not e.cloud.item_id:
                            continue
                        choice = decisions_map.get(e.cloud.item_id)
                        if not choice or choice["action"] not in ("pending_conflict", "keep_local", "keep_both"):
                            if not pending_conflicts_batch:
                                last_conflict_flush = time.monotonic()
                            rec = self._conflict_record(
                                book, plan, root, e,
                                linked=e.rel_path not in conflicts,
                                retained_owners=retained_owners,
                            )
                            pending_conflicts_batch.append(rec)
                            if e.cloud.item_id not in decisions_map:
                                new_choice = {
                                    "action": "pending_conflict",
                                    "relPath": rec["rel_path"],
                                    "actualPath": "",
                                    "cloudSha1": rec["cloud_sha1"].lower(),
                                }
                                decisions_map[e.cloud.item_id] = new_choice
                                _index_decision(retained_owners, book, e.cloud.item_id, new_choice)
                            if (len(pending_conflicts_batch) >= self._write_batch_size
                                    or (time.monotonic() - last_conflict_flush) >= self._write_flush_interval_sec):
                                flush_conflicts()
                        if not choice or choice["action"] == "pending_conflict":
                            stats["conflicts"] = stats.get("conflicts", 0) + 1
                            stats["failed"] += 1
                    flush_conflicts()
                except BaseException:
                    try:
                        flush_conflicts()
                    except Exception:
                        logging.getLogger("micloudbackup").warning("rebuild_conflict_flush_failed", exc_info=True)
                    raise
                self._execute_root(source, task, plan, root, book=book, cancel=cancel, check_ownership=check_ownership,
                                   progress=syncing, stats=stats, defer=defer | ordinary_defer, segments=segments,
                                   retained_owners=retained_owners)
            syncing()
            progress(phase="local_only", processed=0, totalItems=None, percent=None, currentFile="", **stats)
            report = self._local_only_report(book, plan, cancel=cancel, check_ownership=check_ownership)
            self._cancelled(cancel)
            for root in plan.roots:
                check_ownership(root.logical_root)
            book.commit_rebuild_manifest(tid, drive_segments=sorted(segments), gallery_cursors=snap.gallery_cursors,
                                         drive_cursor=snap.drive_cursor, drive_nodes=snap.drive_nodes if snap.drive_cursor is not None else None,
                                         scope=plan.context.scope)
            status = ("partial" if stats["downloaded"] or stats["skipped"] or stats.get("conflicts", 0) else "failed") if stats["failed"] else "succeeded"
            conflicts = stats.get("conflicts", 0)
            message = (f"重建同步完成：新增 {stats['downloaded']}，已复用 {stats.get('reused', 0)}，"
                       f"待处理冲突 {conflicts}，其他失败 {stats['failed'] - conflicts}")
            return status, message, True, report
        finally:
            _close(source)


from xmhub_micloudbackup.rebuild_conflicts import prepare_conflict_actions  # noqa: E402, F401
