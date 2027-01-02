"""Apply validated rebuild plans to target roots using staging and atomic publish."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import tempfile
from collections.abc import Callable
import contextvars
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

from auth import MiCloudError
from drive import _ensure_staging_dir
from gallery import TEMP_STAGING_DIR_NAME, _apply_owner_mode
from hub.security import DataPoolSandbox
from paths import drive_disambiguated_segment
from structured_io import open_regular_read

_default_r: Any = None
_active_r: contextvars.ContextVar[Any] = contextvars.ContextVar("_active_r", default=None)


class _RebuildProxy:
    def __getattr__(self, name: str) -> Any:
        mod = _active_r.get()
        if mod is None:
            mod = _default_r
        return getattr(mod, name)


_r: Any = _RebuildProxy()


def _bind_rebuild_module(mod: Any) -> None:
    global _default_r
    if _default_r is None:
        _default_r = mod


@contextmanager
def _using_rebuild_module(mod: Any):
    token = _active_r.set(mod)
    try:
        yield
    finally:
        _active_r.reset(token)


def _destination_path(
    sandbox: DataPoolSandbox,
    plan: _r.RebuildPlan,
    rel: str,
    parents: dict[str, tuple[int, ...]],
    *,
    dir_index: _r._DirSmbIndex | None = None,
) -> Path:
    path = _r._checked_path(sandbox, plan.host_root, plan.logical_root, rel)
    parts = rel.split("/")
    for n in range(len(parts)):
        parent_rel = "/".join(parts[:n])
        parent = _r._checked_path(sandbox, plan.host_root, plan.logical_root, parent_rel)
        parent_stamp = _r._stamp(parent.lstat())
        if parent_stamp[:3] != parents[parent_rel][:3]:
            raise _r.RebuildError("parent directory changed since confirmation", code="REBUILD_CHANGED")
        if dir_index is not None:
            dir_index.require_no_alias(
                parent,
                parts[n],
                stamp=parent_stamp,
                message="SMB-equivalent name appeared",
                code="REBUILD_CHANGED",
            )
        else:
            key = _r.drive_smb_name_key(parts[n])
            with os.scandir(parent) as iterator:
                aliases = [e.name for e in iterator if _r.drive_smb_name_key(e.name) == key]
            if any(alias != parts[n] for alias in aliases) or len(aliases) > 1:
                raise _r.RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
    return path


def _validate_destination(
    sandbox: DataPoolSandbox,
    plan: _r.RebuildPlan,
    rel: str,
    expected: _r.LocalEntry | None,
    parents: dict[str, tuple[int, ...]],
    *,
    cancel_event=None,
    dir_index: _r._DirSmbIndex | None = None,
) -> Path:
    path = _destination_path(sandbox, plan, rel, parents, dir_index=dir_index)
    try:
        actual = _r._stat_entry(path, rel)
    except FileNotFoundError:
        actual = None
    if (actual is None) != (expected is None) or (actual and actual.stamp != expected.stamp):
        raise _r.RebuildError("local path changed since confirmation", code="REBUILD_CHANGED")
    return path


def _verified(entry: CloudEntry, rel: str, local: _r.LocalEntry) -> _r.VerifiedItem:
    return _r.VerifiedItem(entry.item_id, rel, entry.sha1.lower(), local.sha1, local.size, local.stamp)


def _stream_to_staging(source: BinaryIO, target: BinaryIO, *, size: int, sha1: str, cancel_event=None) -> None:
    """Never read more than one chunk; independently verify both length and digest."""
    count = 0
    digest = hashlib.sha1()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise _r.RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        maximum = min(_r.STREAM_CHUNK_BYTES, size - count + 1)
        block = source.read(maximum)
        if not isinstance(block, bytes) or len(block) > maximum:
            raise _r.RebuildError("stream returned an invalid chunk")
        if not block:
            break
        count += len(block)
        if count > size:
            raise _r.RebuildError("stream exceeds expected size")
        if target.write(block) != len(block):
            raise _r.RebuildError("incomplete staging write")
        digest.update(block)
    if count != size or digest.hexdigest() != sha1.lower():
        raise _r.RebuildError("content changed or failed SHA-1/size verification")


@contextmanager
def _history_source(path: Path, original: _r.LocalEntry):
    unsafe = MiCloudError("REBUILD_UNSAFE_FILE", "重建对象不是普通文件", 400)
    with open_regular_read(path, unsafe_error=unsafe) as opened:
        if opened is None:
            raise _r.RebuildError("local file disappeared before history copy")
        stream, before = opened
        if _r._stamp(before) != original.stamp:
            raise _r.RebuildError("local file changed before history copy", code="REBUILD_CHANGED")
        yield stream
        if _r._stamp(os.fstat(stream.fileno())) != original.stamp or _r._stamp(path.lstat()) != original.stamp:
            raise _r.RebuildError("local file changed during history copy", code="REBUILD_CHANGED")


def apply_validated_root(
    sandbox: DataPoolSandbox, plan: _r.RebuildPlan, *,
    decisions: Mapping[str, str], fetch: Callable[[CloudEntry], bytes | AbstractContextManager[BinaryIO]],
    check_ownership: Callable[[str], None],
    record_verified: Callable[[tuple[_r.VerifiedItem, ...]], None],
    cancel_event=None,
    prepare_download: Callable[[CloudEntry, Path], None] | None = None,
    commit_result: Callable[[_r.RebuildResult], None] | None = None,
    allow_copy_destination: Callable[[CloudEntry, str], bool] | None = None,
    companions: Mapping[str, tuple[str, str]] | None = None,
    dependencies: Mapping[str, Iterable[str]] | None = None, bind_paths=None,
    defer_paths=(), selected_ids=None, on_progress=None, on_failure=None,
) -> _r.RebuildResult:
    """Execute the current background plan, publishing each verified item promptly."""
    if not plan.complete:
        raise _r.RebuildError("cannot apply an incomplete or ambiguous scan", code="REBUILD_INCOMPLETE")
    conflict_paths = {e.rel_path for e in plan.entries if e.status in ("different", "unknown", "type_conflict")}
    if set(decisions) - (conflict_paths | {"*"}) or any(
        choice not in ("keep_cloud", "keep_local", "keep_both") for choice in decisions.values()
    ):
        raise _r.RebuildError("invalid conflict decision")

    actions: list[tuple[_r.PlanEntry, str]] = []
    blocked: list[str] = []
    for entry in plan.entries:
        if entry.rel_path in defer_paths or entry.status == "deferred":
            actions.append((entry, "defer"))
            continue
        if selected_ids is not None and (not entry.cloud or entry.cloud.item_id not in selected_ids):
            actions.append((entry, "defer"))
            continue
        if any(entry.rel_path.startswith(parent + "/") for parent in blocked):
            if decisions.get(entry.rel_path, "keep_local") != "keep_local":
                raise _r.RebuildError("child decision conflicts with retained parent: " + entry.rel_path)
            actions.append((entry, "keep_local"))
            continue
        if entry.status in ("different", "unknown", "type_conflict"):
            choice = decisions.get(entry.rel_path, decisions.get("*"))
            if choice is None:
                raise _r.RebuildError("conflict requires an explicit decision: " + entry.rel_path)
            if entry.status in ("type_conflict", "unknown"):
                if choice != "keep_local":
                    raise _r.RebuildError("conflict requires manual resolution: " + entry.rel_path)
                if entry.status == "type_conflict":
                    blocked.append(entry.rel_path)
            actions.append((entry, choice))
        else:
            actions.append((entry, entry.status))

    # A renderer may refer to another output (e.g. a note links to an
    # attachment). Preserve an otherwise-identical original if its links
    # would change because an attachment was retained or a cloud copy was selected.
    changed_links = {e.cloud.item_id for e, action in actions if e.cloud and action in ("keep_local", "keep_both")}
    if dependencies:
        actions = [(e, "keep_both" if action == "identical" and e.cloud and
                    changed_links.intersection(dependencies.get(e.cloud.item_id, ())) else action)
                   for e, action in actions]

    # Archive requires a digest even when the original size was different.
    # Read those bytes only after an explicit keep_cloud decision, never in the background classification.
    inspected = []
    for entry, action in actions:
        if action == "keep_cloud" and entry.local and not entry.local.sha1:
            if on_progress:
                on_progress(entry.rel_path, advance=False)
            hashed, _ = _r._inspect(_r._checked_path(sandbox, plan.host_root, plan.logical_root, entry.rel_path),
                                 entry.rel_path, cancel_event=cancel_event)
            if hashed.stamp != entry.local.stamp:
                raise _r.RebuildError("local data changed before history copy", code="REBUILD_CHANGED")
            entry = replace(entry, local=hashed)
        inspected.append((entry, action))
    actions = inspected
    dir_index = _r._DirSmbIndex()
    local = {e.rel_path: e.local for e, _ in actions if e.local is not None}
    parents = {p: item.stamp for p, item in local.items() if item.kind == "directory"}
    local_keys = {dir_index.path_key(rel): rel for rel in local}
    unavailable = {dir_index.path_key(e.rel_path) for e in plan.entries if e.cloud is not None}
    verified: list[_r.VerifiedItem] = []
    retained: list[str] = []

    def remember(item):
        verified.append(item)
        record_verified((item,))

    def inspect_candidate(rel):
        entry = local.get(rel)
        if entry is not None and entry.kind == "file" and not entry.sha1:
            if on_progress:
                on_progress(rel, advance=False)
            hashed, _ = _r._inspect(_r._checked_path(sandbox, plan.host_root, plan.logical_root, rel),
                                 rel, cancel_event=cancel_event)
            if hashed.stamp != entry.stamp:
                raise _r.RebuildError("copy changed during rebuild", code="REBUILD_CHANGED")
            local[rel] = entry = hashed
        return entry

    def ensure_parent(rel: str) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise _r.RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        check_ownership(plan.logical_root)
        sandbox.ensure_pool_ready()
        _r._check_root_aliases(sandbox, plan.host_root, dir_index=dir_index)
        if "" not in parents:
            if plan.root_stamp is not None:
                parents[""] = plan.root_stamp
            else:
                if plan.host_root.exists() or plan.host_root.is_symlink():
                    raise _r.RebuildError("root appeared since scan", code="REBUILD_CHANGED")
                try:
                    sandbox.ensure_host_dir(plan.logical_root)
                finally:
                    ancestor = sandbox.data_root
                    for segment in plan.host_root.relative_to(sandbox.data_root).parts:
                        dir_index.invalidate(ancestor)
                        ancestor = ancestor / segment
                parents[""] = _r._stamp(plan.host_root.lstat())
        path_parts = rel.split("/")[:-1]
        for n in range(1, len(path_parts) + 1):
            part = "/".join(path_parts[:n])
            if part in parents:
                continue
            _validate_destination(
                sandbox, plan, part, None, parents, cancel_event=cancel_event, dir_index=dir_index,
            )
            path = _r._checked_path(sandbox, plan.host_root, plan.logical_root, part)
            try:
                sandbox.ensure_host_dir(plan.logical_root + "/" + part, validate_new_segments=False)
            finally:
                dir_index.invalidate(path.parent)
            parents[part] = _r._stamp(path.lstat())

    @contextmanager
    def stage(rel: str, source, *, size: int, sha1: str,
              expected: _r.LocalEntry | None = None, cloud_entry: CloudEntry | None = None):
        staging_dir = None
        staged = None
        try:
            with source as stream:
                ensure_parent(rel)
                target = _validate_destination(
                    sandbox, plan, rel, expected, parents, cancel_event=cancel_event, dir_index=dir_index,
                )
                owner_ids = sandbox.data_owner_ids()
                try:
                    staging_dir = _ensure_staging_dir(target.parent, owner_ids)
                finally:
                    dir_index.invalidate(target.parent)
                fd, name = tempfile.mkstemp(prefix=".xmhub-rebuild-", suffix=".drive.tmp", dir=staging_dir)
                staged = Path(name)
                with os.fdopen(fd, "wb") as output:
                    _stream_to_staging(stream, output, size=size, sha1=sha1, cancel_event=cancel_event)
                    output.flush()
            raw_stat = _r._stat_entry(staged, rel)
            if raw_stat.kind != "file" or raw_stat.size != size:
                raise _r.RebuildError("staged file failed verification")
            raw_item = _r.LocalEntry(rel, "file", size, sha1.lower(), raw_stat.stamp)
            if cloud_entry is not None and prepare_download is not None:
                prepare_download(cloud_entry, staged)
                staged_item, _ = _r._inspect(staged, rel, cancel_event=cancel_event)
            else:
                staged_item = raw_item
            _apply_owner_mode(staged, owner_ids, is_dir=False)

            def publish() -> _r.LocalEntry:
                ensure_parent(rel)
                _validate_destination(
                    sandbox, plan, rel, expected, parents, cancel_event=cancel_event, dir_index=dir_index,
                )
                before = _r._stat_entry(staged, rel)
                try:
                    _r._publish_verified_file(staged, target, owner_ids, cancel_event, overwrite=expected is not None)
                finally:
                    dir_index.invalidate(target.parent)
                written = _r._stat_entry(target, rel)
                # Rename publishes the existing verified inode; the NAS fallback
                # copies to a new inode and must still verify that copied content.
                if written.stamp[:2] == before.stamp[:2]:
                    written = _r.LocalEntry(rel, "file", written.size, staged_item.sha1, written.stamp)
                else:
                    written, _ = _r._inspect(target, rel, cancel_event=cancel_event)
                if (written.size, written.sha1) != (staged_item.size, staged_item.sha1):
                    raise _r.RebuildError("published file failed verification")
                return written

            yield publish, staged_item
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)
            if staging_dir is not None:
                try:
                    staging_dir.rmdir()
                except OSError:
                    pass
                finally:
                    dir_index.invalidate(staging_dir.parent)

    # Plan derived destinations before writing even the first unrelated file.
    # Reserve *all* required archive directories before assigning any file name.
    for entry, action in actions:
        if action == "keep_cloud":
            parts = ["_history", *entry.rel_path.split("/")[:-1]]
            for n in range(1, len(parts) + 1):
                directory = "/".join(parts[:n])
                key = dir_index.path_key(directory)
                spelling = local_keys.get(key)
                if spelling is not None and (spelling != directory or local[spelling].kind != "directory"):
                    raise _r.RebuildError("archive directory is blocked: " + directory)
                unavailable.add(key)

    companions = companions or {}
    children = {}
    for item, action in actions:
        # A companion already kept locally is outside the current copy decision.
        if action not in ("defer", "keep_local") and item.cloud and item.cloud.item_id in companions:
            parent_id, ext = companions[item.cloud.item_id]
            if not ext.startswith(".") or "/" in ext:
                raise _r.RebuildError("invalid companion suffix")
            children.setdefault(parent_id, []).append((item, ext))
    companion_copies = {}
    copies: dict[str, tuple[str, _r.LocalEntry | None]] = {}
    evidence_index = _r._evidence_index(plan.evidence)
    recheck_copies: set[str] = set()
    for entry, action in actions:
        if entry.rel_path in companion_copies or action not in ("keep_cloud", "keep_both"):
            continue
        rel, c, l = entry.rel_path, entry.cloud, entry.local
        parent, _, name = rel.rpartition("/")
        if action == "keep_cloud":
            parent = "_history" + ("/" + parent if parent else "")
            digest = content_sha = l.sha1
            size = l.size
        else:
            content_sha, size = c.sha1.lower(), c.size
            digest = hashlib.sha1((c.item_id + ":" + content_sha).encode()).hexdigest()
        for n in range(1000):
            suffix = ".rebuild-" + digest[:12] + (f"-{n}" if n else "")
            segment = drive_disambiguated_segment(name, suffix, is_folder=False)
            candidate = f"{parent}/{segment}" if parent else segment
            key = dir_index.path_key(candidate)
            if key in unavailable or (
                action == "keep_both" and allow_copy_destination is not None
                and not allow_copy_destination(c, candidate)
            ):
                continue
            linked = []
            if action == "keep_both":
                for child, ext in children.get(c.item_id, ()):
                    dest = candidate + ext
                    if allow_copy_destination is not None and not allow_copy_destination(child.cloud, dest):
                        break
                    _r._checked_path(sandbox, plan.host_root, plan.logical_root, dest)
                    k = dir_index.path_key(dest)
                    old = inspect_candidate(dest)
                    if k in unavailable or (k in local_keys and (not old or old.kind != "file" or
                            (old.size, old.sha1) != (child.cloud.size, child.cloud.sha1))):
                        break
                    linked.append((child.rel_path, dest, old))
                if len(linked) != len(children.get(c.item_id, ())):
                    continue
            existing = inspect_candidate(candidate)
            if key in local_keys:
                if existing is None or existing.kind != "file":
                    continue
                if action == "keep_both" and prepare_download is not None:
                    # A previous attempt may have published a transformed copy
                    # before its ledger transaction failed. Do not trust the
                    # name or allocate another suffix on every retry; re-create
                    # the checked representation and compare its actual bytes.
                    if ((dependencies or {}).get(c.item_id)
                            or not _r._matches(c, existing, evidence_index)):
                        recheck_copies.add(rel)
                elif (existing.size, existing.sha1) != (size, content_sha):
                    continue
            _r._checked_path(sandbox, plan.host_root, plan.logical_root, candidate)
            for child_path, dest, old in linked:
                companion_copies[child_path] = (dest, old)
                unavailable.add(dir_index.path_key(dest))
            copies[rel] = candidate, existing
            unavailable.add(key)
            break
        else:
            raise _r.RebuildError("no free rebuild copy name")

    if bind_paths:
        bind_paths({e.cloud.item_id: (copies[e.rel_path][0] if action == "keep_both" else e.rel_path)
                    for e, action in actions if e.cloud and e.cloud.kind == "file" and action not in ("keep_local", "defer")
                    and e.rel_path not in companion_copies})

    # Rendered dependents (e.g. a note linking to an attachment) are
    # published only after their referenced items.
    actions.sort(key=lambda pair: bool(pair[0].cloud and (dependencies or {}).get(pair[0].cloud.item_id)))
    failed_ids = set()
    for entry, action in actions:
        rel, c, l = entry.rel_path, entry.cloud, entry.local
        if on_progress and c and c.kind == "file" and (selected_ids is None or c.item_id in selected_ids):
            on_progress(rel)
        if c and c.item_id in companions and companions[c.item_id][0] in failed_ids:
            continue  # Normal retry for a missing primary also restores its sidecar.
        if rel in companion_copies:
            # The original sidecar belongs to the retained original. Put the
            # generated sidecar next to the chosen media copy, even on retries.
            destination, current_sidecar = companion_copies[rel]
            if l:
                retained.append(rel)
            if current_sidecar:
                ensure_parent(destination)
                _validate_destination(
                    sandbox, plan, destination, current_sidecar, parents,
                    cancel_event=cancel_event, dir_index=dir_index,
                )
                written = current_sidecar
            else:
                raw = fetch(c)
                src = io.BytesIO(raw) if isinstance(raw, bytes) else raw
                with stage(destination, src, size=c.size, sha1=c.sha1, cloud_entry=c) as (publish, _):
                    written = publish()
            remember(_verified(c, destination, written))
            continue
        if action in ("local_only", "keep_local", "defer"):
            if l is not None:
                retained.append(rel)
            continue
        if c.kind == "directory":
            if entry.status == "cloud_only":
                ensure_parent(rel)
                _validate_destination(
                    sandbox, plan, rel, None, parents, cancel_event=cancel_event, dir_index=dir_index,
                )
                path = _r._checked_path(sandbox, plan.host_root, plan.logical_root, rel)
                try:
                    sandbox.ensure_host_dir(plan.logical_root + "/" + rel, validate_new_segments=False)
                finally:
                    dir_index.invalidate(path.parent)
                parents[rel] = _r._stamp(path.lstat())
            continue
        if action == "identical":
            ensure_parent(rel)
            _validate_destination(
                sandbox, plan, rel, l, parents, cancel_event=cancel_event, dir_index=dir_index,
            )
            remember(_verified(c, rel, l))
            continue
        # Download and verify before writing history or replacing the original.
        expected = l if action == "keep_cloud" else None
        destination = rel
        if action == "keep_both":
            ensure_parent(rel)
            _validate_destination(
                sandbox, plan, rel, l, parents, cancel_event=cancel_event, dir_index=dir_index,
            )
            destination, existing = copies[rel]
            if existing is not None and rel not in recheck_copies:
                ensure_parent(destination)
                _validate_destination(
                    sandbox, plan, destination, existing, parents,
                    cancel_event=cancel_event, dir_index=dir_index,
                )
                remember(_verified(c, destination, existing))
                retained.append(rel)
                continue
            expected = existing
        # Opening a provider is deliberately after validation of its destination.
        ensure_parent(destination)
        _validate_destination(
            sandbox, plan, destination, expected, parents, cancel_event=cancel_event, dir_index=dir_index,
        )
        try:
            raw = fetch(c)
            source = io.BytesIO(raw) if isinstance(raw, bytes) else raw
            if not hasattr(source, "__enter__") or not hasattr(source, "__exit__"):
                raise _r.RebuildError("cloud provider must return a context-managed stream")
            with stage(destination, source, size=c.size, sha1=c.sha1,
                       expected=expected, cloud_entry=c) as (publish, staged_item):
                if action == "keep_cloud":
                    path = _validate_destination(
                        sandbox, plan, rel, l, parents, cancel_event=cancel_event, dir_index=dir_index,
                    )
                    archive, existing_archive = copies[rel]
                    if existing_archive is None:
                        with stage(archive, _history_source(path, l), size=l.size, sha1=l.sha1) as (save, _):
                            save()
                    else:
                        ensure_parent(archive)
                        _validate_destination(
                            sandbox, plan, archive, existing_archive, parents,
                            cancel_event=cancel_event, dir_index=dir_index,
                        )
                    retained.append(archive)
                if action == "keep_both":
                    _validate_destination(
                        sandbox, plan, rel, l, parents, cancel_event=cancel_event, dir_index=dir_index,
                    )
                    retained.append(rel)
                if rel in recheck_copies:
                    if (staged_item.size, staged_item.sha1) != (expected.size, expected.sha1):
                        raise _r.RebuildError("existing transformed copy does not match the verified output; resolve manually")
                    _validate_destination(
                        sandbox, plan, destination, expected, parents,
                        cancel_event=cancel_event, dir_index=dir_index,
                    )
                    written = expected
                else:
                    written = publish()
        except (MiCloudError, _r.RebuildError, OSError) as exc:
            if (on_failure is None or action != "cloud_only" or getattr(exc, "code", "") in
                    ("AUTH_EXPIRED", "E2EE_UNLOCK_REQUIRED", "DRIVE_PRIVACY_WITHDRAWN", "REBUILD_CANCELLED")
                    or (cancel_event is not None and cancel_event.is_set())):
                raise
            target = _r._checked_path(sandbox, plan.host_root, plan.logical_root, destination)
            if target.exists() or target.is_symlink():
                # Publication may already have affected the disk. Keep the
                # rebuild pending so a future run reclassifies actual bytes.
                raise
            if not on_failure(entry, exc):
                raise
            failed_ids.add(c.item_id)
            continue
        remember(_verified(c, destination, written))

    # Re-check every verified file before publishing any verified records.
    check_ownership(plan.logical_root)
    sandbox.ensure_pool_ready()
    if verified:
        if cancel_event is not None and cancel_event.is_set():
            raise _r.RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        _r._check_root_aliases(sandbox, plan.host_root, dir_index=dir_index, force_refresh=True)
        checked_parents: dict[str, dict[str, set[str]]] = {}
        checked_dir_aliases: set[str] = set()
        for item in verified:
            parts = item.rel_path.split("/")
            for n in range(len(parts)):
                parent_rel = "/".join(parts[:n])
                if parent_rel not in checked_parents:
                    parent = _r._checked_path(sandbox, plan.host_root, plan.logical_root, parent_rel)
                    parent_stamp = _r._stamp(parent.lstat())
                    if parent_rel not in parents or parent_stamp[:3] != parents[parent_rel][:3]:
                        raise _r.RebuildError("parent directory changed since confirmation", code="REBUILD_CHANGED")
                    checked_parents[parent_rel] = dir_index.ensure_fresh(
                        parent, stamp=parent_stamp, force_refresh=True,
                    )
                if n < len(parts) - 1:
                    child_rel = "/".join(parts[:n + 1])
                    if child_rel not in checked_dir_aliases:
                        if dir_index.has_alias(checked_parents[parent_rel], parts[n]):
                            raise _r.RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
                        checked_dir_aliases.add(child_rel)
        for item in verified:
            if cancel_event is not None and cancel_event.is_set():
                raise _r.RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
            path = _r._checked_path(sandbox, plan.host_root, plan.logical_root, item.rel_path)
            parent_rel = item.rel_path.rpartition("/")[0]
            if dir_index.has_alias(checked_parents[parent_rel], path.name):
                raise _r.RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
            actual = _r._stat_entry(path, item.rel_path)
            if actual.kind != "file" or actual.stamp != item.stamp:
                raise _r.RebuildError("verified file changed before ledger write", code="REBUILD_CHANGED")
    verified_paths = {item.rel_path for item in verified}
    result = _r.RebuildResult(tuple(verified), tuple(dict.fromkeys(p for p in retained if p not in verified_paths)))
    if cancel_event is not None and cancel_event.is_set():
        raise _r.RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
    if commit_result is not None:
        commit_result(result)
    return result
