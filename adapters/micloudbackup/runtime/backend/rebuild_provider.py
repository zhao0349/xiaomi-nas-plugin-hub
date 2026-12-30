"""Plan, verify and publish in-place rebuilds with the task’s normal cloud source and account ledger."""
from __future__ import annotations

import hashlib
import logging
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from ledger import RebuildLedgerScope, rebuild_scope
from paths import drive_smb_name_key
from rebuild import (
    CloudEntry, LedgerEvidence, RebuildError, RebuildPlan, RebuildResult,
    apply_validated_root, plan_rebuild, recheck_verified_outputs, valid_sha1,
)


@dataclass(frozen=True)
class ManifestSnapshot:
    entries: tuple[CloudEntry, ...]
    complete: bool
    item_metadata: Mapping[str, Mapping[str, Any]]
    drive_segments: tuple[tuple[str, str, str, str], ...] = ()
    gallery_cursors: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class _ProviderContext:
    scope: RebuildLedgerScope
    task_id: str
    snapshot: ManifestSnapshot


def snapshot_from_allocated_rows(rows: Iterable[Mapping[str, Any]], *, complete: bool,
                                 drive_segments: Iterable[tuple[str, str, str, str]] = (),
                                 gallery_cursors: Iterable[tuple[str, str]] = ()) -> ManifestSnapshot:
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
    return ManifestSnapshot(tuple(entries), complete is True, metadata, tuple(drive_segments), tuple(sorted(gallery_cursors)))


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

    def linked_copies(self):
        """Decision keys of sidecars and the media files whose copies they follow."""
        links = {}
        for root in self.roots:
            paths = {e.item_id: self.key(root.logical_root, e.rel_path) for e in root.manifest}
            for iid, path in paths.items():
                anchor = self.context.snapshot.item_metadata.get(iid, {}).get("anchor")
                if anchor in paths:
                    links[path] = paths[anchor]
        return links

    def key(self, root, path):
        return path if root == self.logical_root else root + "/" + path


def _close(source):
    # Cleanup cannot invalidate an already committed task. Log the type, not
    # staging paths or untrusted cloud names.
    close = getattr(source, "close", None)
    if close:
        try:
            close()
        except OSError as exc:
            logging.getLogger("micloudbackup").warning("rebuild_staging_cleanup_failed: %s", type(exc).__name__)


class TaskRebuildProvider:
    def __init__(self, sandbox, *, get_ledger, source_factory):
        self._sandbox = sandbox
        self._get_ledger = get_ledger
        self._source_factory = source_factory

    @staticmethod
    def _cancelled(cancel):
        if cancel is not None and cancel.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")

    def _read(self, task, cancel, own):
        self._cancelled(cancel)
        scope = rebuild_scope(task)
        roots = [scope.target_dir] + ([scope.private_dir] if scope.private_dir else [])
        prior = []
        evidence = {}
        book = self._get_ledger(scope.account_id)
        for root in roots:
            own(root)
            rows = book.get_rebuild_evidence(scope, logical_root=root)
            evidence[root] = tuple(LedgerEvidence(r["itemId"], r["sha1"], r["diskSha1"],
                                                   r["sizeBytes"], r["relPath"]) for r in rows)
            prior.extend(dict(r, logicalRoot=root, private=root != scope.target_dir) for r in rows)
        old = book.get_rebuild_drive_segments(scope) if scope.task_type == "drive" else ()
        source = self._source_factory(deepcopy(task), drive_segments=tuple(old), evidence=tuple(prior), cancel=cancel)
        try:
            self._cancelled(cancel)
            snap = source.snapshot
            if not isinstance(snap, ManifestSnapshot):
                raise RebuildError("invalid provider manifest")
            snapshot = ManifestSnapshot(tuple(sorted(snap.entries, key=lambda e: (e.rel_path, e.item_id))),
                                        snap.complete is True, deepcopy(dict(snap.item_metadata)),
                                        _merge_drive_segments(old, snap.drive_segments), tuple(sorted(snap.gallery_cursors)))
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
            plans = tuple(plan_rebuild(self._sandbox, root, entries, manifest_complete=snapshot.complete,
                                       evidence=evidence[root], check_ownership=own, cancel_event=cancel,
                                       excluded_subtree=nested if root == scope.target_dir else "")
                          for root, entries in per_root.items())
            return book, source, TaskPlan(plans, _ProviderContext(scope, str(task["id"]), snapshot))
        except BaseException:
            _close(source)
            raise

    def preview(self, task, *, cancel, check_ownership):
        _, source, plan = self._read(task, cancel, check_ownership)
        _close(source)
        return plan

    def apply(self, task, plan, decisions, *, cancel, check_ownership, publish_config, commit_lock=None):
        book, source, fresh = self._read(task, cancel, check_ownership)
        try:
            if not plan.complete:
                raise RebuildError("scan incomplete", code="REBUILD_INCOMPLETE")
            if fresh != plan:
                raise RebuildError("cloud, local data or evidence changed", code="REBUILD_CHANGED")
            scope, snap = fresh.context.scope, fresh.context.snapshot
            slots = _drive_slots(snap.drive_segments)
            segments = set(snap.drive_segments)
            rows, policies, verified, retained, checked = [], [], [], [], []
            for rp in fresh.roots:
                def logical(path):
                    return fresh.key(rp.logical_root, path)

                scoped = {e.rel_path: decisions[logical(e.rel_path)] for e in rp.entries if logical(e.rel_path) in decisions}
                if "*" in decisions:
                    scoped.setdefault("*", decisions["*"])

                def fetch(entry):
                    return source.fetch(entry, metadata=snap.item_metadata[entry.item_id], cancel=cancel)

                def prepare(entry, path):
                    source.prepare(entry, path, metadata=snap.item_metadata[entry.item_id], cancel=cancel)

                def can_copy(entry, path):
                    if scope.task_type != "drive":
                        return True
                    key = (snap.item_metadata[entry.item_id]["parentId"], drive_smb_name_key(path.rsplit("/", 1)[-1]))
                    return slots.get(key, entry.item_id) == entry.item_id

                root_info = {e.item_id: snap.item_metadata.get(e.item_id, {}) for e in rp.manifest}
                private = rp.logical_root != fresh.logical_root
                res = apply_validated_root(
                    self._sandbox, rp, decisions=scoped, fetch=fetch, check_ownership=check_ownership,
                    record_verified=lambda _: None, cancel_event=cancel, allow_copy_destination=can_copy,
                    prepare_download=prepare if callable(getattr(source, "prepare", None)) else None,
                    bind_paths=(lambda paths: source.bind_paths(paths, private=private))
                               if hasattr(source, "bind_paths") else None,
                    dependencies={iid: m["dependsOn"] for iid, m in root_info.items() if m.get("dependsOn")},
                    companions={iid: (m["anchor"], m["suffix"]) for iid, m in root_info.items() if m.get("anchor")},
                )
                checked.append((rp, res.verified))
                retained.extend(map(logical, res.retained))
                by_id = {v.item_id: v for v in res.verified}
                for v in res.verified:
                    m = snap.item_metadata[v.item_id]
                    verified.append(replace(v, rel_path=logical(v.rel_path)))
                    if not m.get("ledger", True):
                        continue
                    name = v.rel_path.rsplit("/", 1)[-1]
                    if scope.task_type == "drive":
                        parent, key = m["parentId"], drive_smb_name_key(name)
                        if slots.get((parent, key), v.item_id) != v.item_id:
                            raise RebuildError("Drive copy belongs to another item")
                        if (parent, key) not in slots:
                            segments.add((parent, v.item_id, "\x00actual:" + key, name))
                            slots[parent,key] = v.item_id
                    rows.append(dict(itemId=v.item_id, albumId=m["albumId"], isShared=m.get("isShared", False),
                                     fileName=name, relPath=logical(v.rel_path), sizeBytes=v.size,
                                     sha1=m.get("sourceSha1") or v.cloud_sha1, diskSha1=v.disk_sha1,
                                     mediaType=m.get("mediaType", ""), mimeType=m.get("mimeType", ""), dateTakenMs=m.get("dateTakenMs", 0)))
                retained_here = set(res.retained)
                for e in rp.entries:
                    c = e.cloud
                    m = snap.item_metadata.get(c.item_id, {}) if c else {}
                    action = None
                    if e.status in ("unknown", "different", "type_conflict"):
                        action = scoped.get(e.rel_path, scoped.get("*"))
                    if e.status == "local_only" and e.local.kind == "file" and e.rel_path in retained_here:
                        action = "keep_local"
                    v = by_id.get(c.item_id) if c else None
                    if v and v.rel_path != e.rel_path:
                        action = "keep_both"
                    elif v and m.get("generated") and not m.get("ledger", True):
                        # Same-path companions also need a verified digest; they are not media rows.
                        action = "track_sidecar"
                    if action not in ("keep_local", "keep_both", "track_sidecar"):
                        continue
                    path = logical(e.rel_path)
                    album = m.get("albumId") or (("1000" if scope.task_type == "gallery" else "2") if private else "local")
                    iid = c.item_id if c else ""
                    if not iid:
                        iid = "local:" + hashlib.sha256((rp.logical_root + "/" + e.rel_path).encode()).hexdigest()
                    policies.append(dict(itemId=iid, albumId=album, relPath=path, action=action,
                                         cloudSha1=m.get("sourceSha1") or (c.sha1 if c else "") or "",
                                         generated=bool(m.get("generated") and not m.get("ledger", True)),
                                         actualPath=logical(v.rel_path) if v and action in ("keep_both", "track_sidecar") else ""))
            for root, outputs in checked:
                self._cancelled(cancel)
                recheck_verified_outputs(self._sandbox, root, outputs)
            result = RebuildResult(tuple(verified), tuple(retained))
            with (commit_lock if commit_lock is not None else nullcontext()):
                self._cancelled(cancel)
                for rp in fresh.roots:
                    check_ownership(rp.logical_root)
                # Never carry an old cursor forward. With no reliable cloud
                # digest, leave that album at zero so the next sync can revisit
                # the unresolved object under its retained path decision.
                unresolved = {snap.item_metadata[e.cloud.item_id].get("albumId") for root in fresh.roots
                              for e in root.entries if e.status == "unknown" and e.cloud}
                cursors = [(aid, tag) for aid, tag in snap.gallery_cursors if aid not in unresolved]
                book.commit_rebuild(str(task["id"]), synced_items=rows, drive_segments=sorted(segments),
                                    decisions=policies, gallery_cursors=cursors, before_commit=lambda: publish_config(result.retained), scope=scope)
            return result
        finally:
            _close(source)
