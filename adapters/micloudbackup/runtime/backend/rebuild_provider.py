"""Server-injected, offline-only boundary for the original-location rebuild flow.

The provider is intentionally not a Xiaomi client. An adapter must supply a complete,
already path-allocated snapshot and a verified-content stream. The normal service
does not construct such an adapter by default.
"""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, Callable, ContextManager, Iterable, Mapping, Protocol

from hub.security import DataPoolSandbox
from ledger import AccountLedger, rebuild_scope
from paths import drive_smb_name_key
from rebuild import (
    CloudEntry, LedgerEvidence, RebuildError, RebuildPlan, RebuildResult,
    apply_rebuild, plan_rebuild,
)


@dataclass(frozen=True)
class ManifestSnapshot:
    entries: tuple[CloudEntry, ...]
    complete: bool
    item_metadata: Mapping[str, Mapping[str, Any]]
    drive_segments: tuple[tuple[str, str, str, str], ...] = ()


class RebuildProvider(Protocol):
    def preview(self, task: dict[str, Any], *, cancel, check_ownership: Callable[[str], None]) -> RebuildPlan: ...

    def apply(self, task: dict[str, Any], plan: RebuildPlan, decisions: Mapping[str, str],
              *, cancel, check_ownership: Callable[[str], None], publish_config: Callable[[tuple[str, ...]], None],
              commit_lock=None) -> RebuildResult: ...


@dataclass(frozen=True)
class _ProviderContext:
    scope: object
    task_id: str
    snapshot: ManifestSnapshot


def snapshot_from_allocated_rows(rows: Iterable[Mapping[str, Any]], *, complete: bool,
                                 drive_segments: Iterable[tuple[str, str, str, str]] = ()) -> ManifestSnapshot:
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
                                  raw_sha if isinstance(raw_sha, str) else None))
        if item_id and item_id not in metadata:
            metadata[item_id] = {k: deepcopy(row[k]) for k in
                                 ("albumId", "isShared", "mediaType", "mimeType", "dateTakenMs", "parentId")
                                 if k in row}
    return ManifestSnapshot(tuple(entries), complete is True, metadata, tuple(drive_segments))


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


class OfflineRebuildProvider:
    def __init__(self, sandbox: DataPoolSandbox, *, get_ledger: Callable[[str], AccountLedger],
                 manifest: Callable[..., ManifestSnapshot],
                 fetch: Callable[..., bytes | ContextManager[BinaryIO]],
                 prepare_download: Callable[..., None] | None = None) -> None:
        self._sandbox = sandbox
        self._get_ledger = get_ledger
        self._manifest = manifest
        self._fetch = fetch
        self._prepare_download = prepare_download

    @staticmethod
    def _cancelled(cancel) -> None:
        if cancel is not None and cancel.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")

    def _read_inputs(self, task: dict[str, Any], cancel, check_ownership):
        self._cancelled(cancel)
        check_ownership(str(task["targetDir"]))
        scope = rebuild_scope(task)
        if scope.private_dir:
            raise RebuildError("multiple/private rebuild roots require separate validation")
        book = self._get_ledger(str(task["accountId"]))
        prior = book.get_rebuild_evidence(scope, logical_root=str(task["targetDir"]))
        evidence = tuple(sorted(
            (LedgerEvidence(str(row["itemId"]), str(row["sha1"]), str(row["diskSha1"]),
                            row["sizeBytes"], str(row["relPath"])) for row in prior),
            key=lambda row: (row.item_id, row.rel_path, row.cloud_sha1, row.disk_sha1, row.disk_size),
        ))
        old_segments = tuple(book.get_rebuild_drive_segments(scope)) if task["taskType"] == "drive" else ()
        snapshot = self._manifest(deepcopy(task), drive_segments=old_segments)
        self._cancelled(cancel)
        if not isinstance(snapshot, ManifestSnapshot):
            raise RebuildError("invalid provider manifest")
        snapshot = ManifestSnapshot(
            tuple(sorted(snapshot.entries, key=lambda entry: (entry.rel_path, entry.item_id))),
            snapshot.complete is True,
            deepcopy(dict(snapshot.item_metadata)),
            _merge_drive_segments(old_segments, snapshot.drive_segments),
        )
        if task["taskType"] != "drive" and snapshot.drive_segments:
            raise RebuildError("drive reservations on a non-drive manifest")
        # Validate the ledger projection before execution, not after changing files.
        reserved_slots = _drive_slots(snapshot.drive_segments)
        for entry in snapshot.entries:
            if entry.kind != "file":
                continue
            metadata = snapshot.item_metadata.get(entry.item_id)
            if (not isinstance(metadata, Mapping) or
                    not isinstance(metadata.get("albumId"), str) or not metadata["albumId"]):
                raise RebuildError("provider must supply ledger item identity metadata")
            if not isinstance(metadata.get("isShared", False), bool):
                raise RebuildError("invalid ledger shared-item flag")
            date = metadata.get("dateTakenMs", 0)
            if type(date) is not int or not 0 <= date <= 9_007_199_254_740_991:
                raise RebuildError("invalid ledger date metadata")
            if task["taskType"] == "drive":
                parent = metadata.get("parentId")
                if not isinstance(parent, str) or not parent:
                    raise RebuildError("drive manifest requires the allocated parent identity")
                slot = (parent, drive_smb_name_key(entry.rel_path.rsplit("/", 1)[-1]))
                if reserved_slots.get(slot) != entry.item_id:
                    raise RebuildError("drive manifest path lacks its allocated reservation")
        return scope, book, evidence, snapshot

    def preview(self, task: dict[str, Any], *, cancel, check_ownership) -> RebuildPlan:
        scope, _, evidence, snapshot = self._read_inputs(task, cancel, check_ownership)
        plan = plan_rebuild(self._sandbox, str(task["targetDir"]), snapshot.entries,
                            manifest_complete=snapshot.complete,
                            evidence=evidence, check_ownership=check_ownership, cancel_event=cancel)
        return replace(plan, provider_context=_ProviderContext(scope, str(task["id"]), snapshot))

    def apply(self, task: dict[str, Any], plan: RebuildPlan, decisions: Mapping[str, str],
              *, cancel, check_ownership, publish_config, commit_lock=None) -> RebuildResult:
        scope, book, evidence, snapshot = self._read_inputs(task, cancel, check_ownership)
        expected = _ProviderContext(scope, str(task["id"]), snapshot)
        if plan.provider_context != expected or plan.evidence != evidence:
            raise RebuildError("cloud metadata or rebuild evidence changed since confirmation", code="REBUILD_CHANGED")

        def fetch(entry: CloudEntry):
            self._cancelled(cancel)
            return self._fetch(deepcopy(task), entry, metadata=deepcopy(snapshot.item_metadata[entry.item_id]), cancel=cancel)

        def prepare(entry: CloudEntry, path: Path):
            self._cancelled(cancel)
            self._prepare_download(deepcopy(task), entry, path,
                                   metadata=deepcopy(snapshot.item_metadata[entry.item_id]), cancel=cancel)

        slots = _drive_slots(snapshot.drive_segments)

        def allows_copy(entry: CloudEntry, path: str) -> bool:
            if task["taskType"] != "drive":
                return True
            slot = (snapshot.item_metadata[entry.item_id]["parentId"],
                    drive_smb_name_key(path.rsplit("/", 1)[-1]))
            return slots.get(slot, entry.item_id) == entry.item_id

        def commit(result: RebuildResult):
            rows = []
            segments = set(snapshot.drive_segments)
            actual_slots = dict(slots)
            for item in result.verified:
                info = snapshot.item_metadata[item.item_id]
                name = item.rel_path.rsplit("/", 1)[-1]
                if task["taskType"] == "drive":
                    parent = info["parentId"]
                    key = drive_smb_name_key(name)
                    slot = (parent, key)
                    owner = actual_slots.get(slot)
                    if owner is None:
                        segments.add((parent, item.item_id, "\x00actual:" + key, name))
                        actual_slots[slot] = item.item_id
                    elif owner != item.item_id:
                        raise RebuildError("drive rebuild destination belongs to another item")
                rows.append({
                    "itemId": item.item_id,
                    "albumId": info["albumId"],
                    "isShared": info.get("isShared", False),
                    "fileName": name,
                    "relPath": item.rel_path,
                    "sizeBytes": item.size,
                    "sha1": item.cloud_sha1,
                    "diskSha1": item.disk_sha1,
                    "mediaType": str(info.get("mediaType") or ""),
                    "mimeType": str(info.get("mimeType") or ""),
                    "dateTakenMs": info.get("dateTakenMs", 0),
                })
            # Existing service code always acquires its own lock before the
            # ledger lock. Keep that order for config publication too.
            with (commit_lock if commit_lock is not None else nullcontext()):
                self._cancelled(cancel)
                check_ownership(plan.logical_root)
                book.commit_rebuild(
                    str(task["id"]), synced_items=rows, drive_segments=sorted(segments),
                    before_commit=lambda: publish_config(result.retained), scope=scope,
                )

        return apply_rebuild(
            self._sandbox, plan, confirmed=True, current_manifest=snapshot.entries,
            manifest_complete=snapshot.complete, decisions=decisions, fetch=fetch,
            check_ownership=check_ownership, record_verified=lambda _: None,
            cancel_event=cancel, prepare_download=prepare if self._prepare_download is not None else None,
            commit_result=commit, allow_copy_destination=allows_copy,
        )
