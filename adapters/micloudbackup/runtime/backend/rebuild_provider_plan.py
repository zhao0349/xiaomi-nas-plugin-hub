"""Manifest snapshot, task plan, and conflict action preparation for in-place rebuilds."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from ledger import RebuildLedgerScope
from paths import drive_smb_name_key
from rebuild import CloudEntry, RebuildError, RebuildPlan, valid_sha1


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


def _file_progress(update, phase, total, stats=None):
    """Report completed items before starting the named file, across both roots."""
    processed = 0
    def report(path="", *, advance=True):
        nonlocal processed
        if update:
            update(phase=phase, processed=processed, totalItems=total,
                   percent=processed * 100 // total if total else None,
                   currentFile=path.rsplit("/", 1)[-1], **(stats or {}))
        if path and advance:
            processed += 1
    return report


def _close(source):
    # Cleanup cannot invalidate an already committed task. Log the type, not
    # staging paths or untrusted cloud names.
    close = getattr(source, "close", None)
    if close:
        try:
            close()
        except OSError as exc:
            logging.getLogger("micloudbackup").warning("rebuild_staging_cleanup_failed: %s", type(exc).__name__)


class RebuildUserError(RebuildError):
    """A fixed, user-facing message that contains no file paths or provider details."""


REBUILD_WRITE_BATCH_SIZE = 250
# Checked after each completed item; a single item's own processing time is not bounded by this interval.
REBUILD_WRITE_FLUSH_INTERVAL_SEC = 1.0


def _index_decision(retained_owners: dict[str, set[str]], book, item_id: str, choice: Mapping[str, str]) -> None:
    action = choice.get("action", "")
    rel_path = choice.get("relPath", "")
    actual_path = choice.get("actualPath", "")
    if action != "track_sidecar" and rel_path:
        retained_owners.setdefault(book._choice_path_key(rel_path), set()).add(item_id)
    if actual_path:
        retained_owners.setdefault(book._choice_path_key(actual_path), set()).add(item_id)


def _build_retained_index(book, decisions_map: Mapping[str, Mapping[str, str]]) -> dict[str, set[str]]:
    retained_owners: dict[str, set[str]] = {}
    for item_id, choice in decisions_map.items():
        _index_decision(retained_owners, book, item_id, choice)
    return retained_owners


def _is_path_retained_by_other(
    retained_owners: Mapping[str, set[str]], book, path: str, *, item_id: str,
) -> bool:
    key = book._choice_path_key(path)
    prefixes = [key[:i] for i, c in enumerate(key) if c == "/" and i] + [key]
    return any(
        any(owner != item_id for owner in retained_owners.get(prefix, ()))
        for prefix in prefixes
    )


def prepare_conflict_actions(pending, selected):
    """Apply the same persisted family rules before enqueue and again before writing."""
    requested = dict(selected)
    paired = set()
    # A media file and its generated companion are one output family. An
    # explicit decision on either must be consistent with the other's
    # pending decision; otherwise a copied companion would detach from media.
    for iid, row in pending.items():
        anchor = row.get("anchorItemId")
        if not anchor or anchor not in pending:
            continue
        action = requested.get(iid) or requested.get(anchor)
        if not action:
            continue
        if ((iid in requested and requested[iid] != action) or
                (anchor in requested and requested[anchor] != action) or
                action not in row["allowedDecisions"] or action not in pending[anchor]["allowedDecisions"]):
            raise RebuildUserError("主文件和伴随文件的冲突处理方式须一致", code="REBUILD_CHANGED")
        requested[iid] = requested[anchor] = action
        paired.update((iid, anchor))
    # Keep-local protects even a missing or previously identical output.
    # A missing original can still have a local owner. Only use the original
    # name when it is writable and the output isn't part of a paired copy.
    for iid, action in tuple(requested.items()):
        if action == "keep_both" and iid not in paired and "keep_cloud" in pending[iid]["allowedDecisions"]:
            info = json.loads(pending[iid]["itemJson"])
            if info.get("status") == "cloud_only":
                requested[iid] = "keep_cloud"
    for iid, action in requested.items():
        if action != "keep_local" and any(dep in pending and dep not in requested
                                          for dep in pending[iid].get("dependsOnItemIds", ())):
            raise RebuildUserError("请先处理关联的附件冲突", code="REBUILD_CHANGED")
    return requested
