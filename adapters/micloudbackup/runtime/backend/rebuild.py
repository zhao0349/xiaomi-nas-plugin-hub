"""Inspect backup destinations and publish verified files without overwriting unconfirmed data."""

from __future__ import annotations

import hashlib
import io
import os
import re
import stat
import tempfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

from auth import MiCloudError
from drive import _ensure_staging_dir
from gallery import TEMP_STAGING_DIR_NAME, _apply_owner_mode, _publish_verified_file
from hub.security import (
    DataPoolSandbox, FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    RESERVED_INTERNAL_DIR_NAMES, WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES,
)
from paths import RESERVED_HIDDEN_PREFIXES, drive_disambiguated_segment, drive_smb_name_key
from structured_io import open_regular_read


STREAM_CHUNK_BYTES = 1024 * 1024


class RebuildError(RuntimeError):
    """A rebuild cannot safely proceed; re-plan or resolve the reported conflict."""

    def __init__(self, message: str, *, code: str = "REBUILD_FAILED") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CloudEntry:
    item_id: str
    rel_path: str
    kind: str = "file"
    size: int | None = None
    sha1: str | None = None


@dataclass(frozen=True)
class LedgerEvidence:
    # Caller must supply only trusted old rows from the same account and task type.
    # Deleting a task ordinarily deletes these rows. A matching item ID alone
    # is NOT evidence for a metadata-modified local file.
    item_id: str
    cloud_sha1: str
    disk_sha1: str
    disk_size: int
    rel_path: str = ""


@dataclass(frozen=True)
class LocalEntry:
    rel_path: str
    kind: str
    size: int
    sha1: str | None
    stamp: tuple[int, ...]


@dataclass(frozen=True)
class ScanIssue:
    rel_path: str
    reason: str


@dataclass(frozen=True)
class PlanEntry:
    rel_path: str
    status: str
    cloud: CloudEntry | None = None
    local: LocalEntry | None = None
    reason: str = ""


@dataclass(frozen=True)
class RebuildPlan:
    logical_root: str
    host_root: Path
    manifest: tuple[CloudEntry, ...]
    manifest_complete: bool
    evidence: tuple[LedgerEvidence, ...]
    root_stamp: tuple[int, ...] | None
    entries: tuple[PlanEntry, ...]
    issues: tuple[ScanIssue, ...]
    excluded_subtree: str = ""

    @property
    def complete(self) -> bool:
        return self.manifest_complete and not self.issues


@dataclass(frozen=True)
class VerifiedItem:
    item_id: str
    rel_path: str
    cloud_sha1: str
    disk_sha1: str
    size: int
    stamp: tuple[int, ...]


@dataclass(frozen=True)
class RebuildResult:
    verified: tuple[VerifiedItem, ...]
    retained: tuple[str, ...]


def valid_sha1(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _known_metadata(entry: CloudEntry) -> bool:
    return type(entry.size) is int and entry.size >= 0 and valid_sha1(entry.sha1)


def _parts(rel_path: str) -> tuple[str, ...]:
    if not isinstance(rel_path, str):
        raise RebuildError("invalid relative path")
    parts = tuple(rel_path.split("/"))
    for segment in parts:
        if (
            not segment or segment in (".", "..")
            or segment[0].isspace() or segment[-1].isspace() or segment.endswith(".")
            or "\\" in segment or WINDOWS_FORBIDDEN_NAME_CHARS_RE.search(segment)
            or FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE.search(segment)
            or segment.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED_DEVICE_NAMES
            or segment.casefold() in RESERVED_INTERNAL_DIR_NAMES
            or segment.casefold().startswith(RESERVED_HIDDEN_PREFIXES)
            or len(segment.encode("utf-8")) > 255
        ):
            raise RebuildError("unsafe or incompatible path segment")
    return parts


def _key(rel_path: str) -> tuple[str, ...]:
    return tuple(drive_smb_name_key(p) for p in rel_path.split("/"))


def _stamp(st: os.stat_result) -> tuple[int, ...]:
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _checked_path(sandbox: DataPoolSandbox, root: Path, logical_root: str, rel: str) -> Path:
    parts = _parts(rel) if rel else ()
    candidate = root.joinpath(*parts)
    if len(os.fsencode(candidate)) >= 4096:
        raise RebuildError("path too long")
    _, actual = sandbox.normalize_logical_and_host_path(
        logical_root + "/" + "/".join(parts) if parts else logical_root)
    if actual != candidate:
        raise RebuildError("physical path changed")
    return candidate


class _DirSmbIndex:
    """Per-run read-only directory SMB alias index scoped to one apply_validated_root call."""

    __slots__ = ("_dirs", "_keys")

    def __init__(self) -> None:
        self._dirs: dict[Path, tuple[tuple[int, ...], dict[str, set[str]]]] = {}
        self._keys: dict[str, str] = {}

    def key_of(self, name: str) -> str:
        key = self._keys.get(name)
        if key is None:
            key = drive_smb_name_key(name)
            self._keys[name] = key
        return key

    def path_key(self, rel_path: str) -> tuple[str, ...]:
        return tuple(self.key_of(p) for p in rel_path.split("/"))

    def invalidate(self, directory: Path) -> None:
        self._dirs.pop(directory, None)

    def ensure_fresh(
        self,
        directory: Path,
        *,
        stamp: tuple[int, ...] | None = None,
        force_refresh: bool = False,
    ) -> dict[str, set[str]]:
        current_stamp = _stamp(directory.lstat()) if stamp is None else stamp
        if not force_refresh:
            cached = self._dirs.get(directory)
            if cached is not None and cached[0] == current_stamp:
                return cached[1]
        self._dirs.pop(directory, None)
        names_by_key: dict[str, set[str]] = {}
        with os.scandir(directory) as iterator:
            for entry in iterator:
                names_by_key.setdefault(self.key_of(entry.name), set()).add(entry.name)
        if _stamp(directory.lstat()) == current_stamp:
            self._dirs[directory] = (current_stamp, names_by_key)
        return names_by_key

    def has_alias(self, names_by_key: dict[str, set[str]], segment: str) -> bool:
        matches = names_by_key.get(self.key_of(segment))
        return bool(matches) and any(name != segment for name in matches)

    def require_no_alias(
        self,
        directory: Path,
        segment: str,
        *,
        stamp: tuple[int, ...] | None = None,
        force_refresh: bool = False,
        message: str,
        code: str = "REBUILD_FAILED",
    ) -> None:
        names_by_key = self.ensure_fresh(directory, stamp=stamp, force_refresh=force_refresh)
        if self.has_alias(names_by_key, segment):
            raise RebuildError(message, code=code)


def _check_root_aliases(
    sandbox: DataPoolSandbox,
    root: Path,
    *,
    dir_index: _DirSmbIndex | None = None,
    force_refresh: bool = False,
) -> None:
    parent = sandbox.data_root
    for segment in root.relative_to(parent).parts:
        try:
            if dir_index is not None:
                dir_index.require_no_alias(
                    parent,
                    segment,
                    force_refresh=force_refresh,
                    message="SMB-equivalent root path has different physical spelling",
                )
            else:
                with os.scandir(parent) as entries:
                    if any(e.name != segment and drive_smb_name_key(e.name) == drive_smb_name_key(segment)
                           for e in entries):
                        raise RebuildError("SMB-equivalent root path has different physical spelling")
        except FileNotFoundError:
            if dir_index is not None:
                dir_index.invalidate(parent)
            return
        parent = parent / segment


def _stat_entry(path: Path, rel: str) -> LocalEntry:
    st = path.lstat()
    if stat.S_ISDIR(st.st_mode):
        return LocalEntry(rel, "directory", 0, None, _stamp(st))
    if not stat.S_ISREG(st.st_mode):
        raise RebuildError("not a regular file or directory")
    return LocalEntry(rel, "file", st.st_size, None, _stamp(st))


def _inspect(path: Path, rel: str, *, cancel_event=None) -> tuple[LocalEntry, None]:
    before = path.lstat()
    if stat.S_ISDIR(before.st_mode):
        return LocalEntry(rel, "directory", 0, None, _stamp(before)), None
    if not stat.S_ISREG(before.st_mode):
        raise RebuildError("not a regular file or directory")
    hasher = hashlib.sha1()
    unsafe = MiCloudError("REBUILD_UNSAFE_FILE", "重建对象不是普通文件", 400)
    with open_regular_read(path, unsafe_error=unsafe) as opened:
        if opened is None:
            raise RebuildError("file disappeared")
        stream, opened_stat = opened
        if _stamp(opened_stat) != _stamp(before):
            raise RebuildError("file changed before reading")
        size = 0
        while chunk := stream.read(STREAM_CHUNK_BYTES):
            if cancel_event is not None and cancel_event.is_set():
                raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
            hasher.update(chunk)
            size += len(chunk)
            if size > before.st_size:
                raise RebuildError("file changed while reading")
        if _stamp(os.fstat(stream.fileno())) != _stamp(before) or size != before.st_size:
            raise RebuildError("file changed while reading")
    if _stamp(path.lstat()) != _stamp(before):
        raise RebuildError("file changed after reading")
    return LocalEntry(rel, "file", size, hasher.hexdigest(), _stamp(before)), None


def _scan(sandbox: DataPoolSandbox, logical_root: str, root: Path, *, cancel_event=None, excluded_subtree="", skip_history=False
          ) -> tuple[dict[str, LocalEntry], tuple[int, ...] | None, list[ScanIssue]]:
    local: dict[str, LocalEntry] = {}
    issues: list[ScanIssue] = []
    root_stamp = None
    try:
        root_stat = root.lstat()
    except FileNotFoundError:
        return local, root_stamp, issues
    except OSError as exc:
        return local, root_stamp, [ScanIssue("", f"root inspection failed: {type(exc).__name__}")]
    if not stat.S_ISDIR(root_stat.st_mode):
        return local, root_stamp, [ScanIssue("", "root is not a directory")]
    root_stamp = _stamp(root_stat)
    pending = [("", root_stamp)]
    while pending:
        if cancel_event is not None and cancel_event.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        rel, expected = pending.pop()
        try:
            parent = _checked_path(sandbox, root, logical_root, rel)
            if _stamp(parent.lstat()) != expected:
                raise RebuildError("directory changed")
            with os.scandir(parent) as iterator:
                names = sorted(entry.name for entry in iterator)
            siblings: dict[str, str] = {}
            for name in names:
                if cancel_event is not None and cancel_event.is_set():
                    raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
                child_rel = f"{rel}/{name}" if rel else name
                key = drive_smb_name_key(name)
                if key in siblings:
                    issues.append(ScanIssue(child_rel, "SMB-equivalent sibling: " + siblings[key]))
                siblings[key] = name
                if child_rel == excluded_subtree or (skip_history and not rel and drive_smb_name_key(name) == "_history"):
                    continue  # Private destination has its own independent scan.
                try:
                    # Known downloader scratch is neither backup content nor ours to clean.
                    if name == TEMP_STAGING_DIR_NAME:
                        st = (parent / name).lstat()
                        if stat.S_ISDIR(st.st_mode) and st.st_dev == root_stamp[0]:
                            continue
                    if (re.fullmatch(r"\.xmhub-micloud-[a-z0-9_]+\.tmp", name) or
                            (child_rel.startswith("_history/") and
                             re.fullmatch(r"\.xmhub-hist-[a-z0-9_]+\.drive\.tmp", name))):
                        if stat.S_ISREG((parent / name).lstat().st_mode):
                            continue
                    child = _checked_path(sandbox, root, logical_root, child_rel)
                    item = _stat_entry(child, child_rel)
                    if item.kind == "directory":
                        if item.stamp[0] != root_stamp[0]:
                            raise RebuildError("nested filesystem is outside this scan")
                        pending.append((child_rel, item.stamp))
                    local[child_rel] = item
                except Exception as exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise
                    issues.append(ScanIssue(child_rel, f"cannot inspect: {type(exc).__name__}: {exc}"))
            if _stamp(parent.lstat()) != expected:
                raise RebuildError("directory changed while enumerating")
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise
            issues.append(ScanIssue(rel, f"cannot enumerate: {type(exc).__name__}: {exc}"))
    return local, root_stamp, issues


def _evidence_index(evidence):
    return {(r.item_id, r.rel_path, r.cloud_sha1.lower(), r.disk_sha1.lower(), r.disk_size)
            for r in evidence if valid_sha1(r.cloud_sha1) and valid_sha1(r.disk_sha1) and type(r.disk_size) is int}


def _matches(cloud: CloudEntry, local: LocalEntry, evidence: set) -> bool:
    if not _known_metadata(cloud):
        return False
    cloud_sha = cloud.sha1.lower()
    if local.size == cloud.size and local.sha1 == cloud_sha:
        return True
    return (cloud.item_id, local.rel_path, cloud_sha, local.sha1, local.size) in evidence


def _plausible_match(cloud: CloudEntry, local: LocalEntry, evidence: set) -> bool:
    if not _known_metadata(cloud):
        return False
    return local.size == cloud.size or (cloud.item_id, local.rel_path, cloud.sha1.lower(), local.size) in evidence


def plan_rebuild(
    sandbox: DataPoolSandbox, logical_root: str, manifest: Iterable[CloudEntry], *,
    manifest_complete: bool, check_ownership: Callable[[str], None],
    evidence: Iterable[LedgerEvidence] = (),
    cancel_event=None, excluded_subtree: str = "", only_ids=None, progress=None, known_local=None,
) -> RebuildPlan:
    """Inspect metadata once; read bytes only for plausible matches. Cloud paths must come from the task's existing path allocator,
    including Drive reservations, not be guessed by matching file names."""
    sandbox.ensure_pool_ready()
    logical_root, root = sandbox.normalize_logical_and_host_path(logical_root)
    check_ownership(logical_root)
    manifest = tuple(sorted(manifest, key=lambda e: (str(e.rel_path), str(e.item_id))))
    evidence = tuple(evidence)
    evidence_index = _evidence_index(evidence)
    plausible_evidence = {(iid, rel, sha, size) for iid, rel, sha, _, size in evidence_index}
    local, root_stamp, issues = _scan(sandbox, logical_root, root, cancel_event=cancel_event, excluded_subtree=excluded_subtree)
    try:
        _check_root_aliases(sandbox, root)
    except (OSError, RebuildError) as exc:
        issues.append(ScanIssue("", str(exc)))
    cloud: dict[str, CloudEntry] = {}
    keys: dict[tuple[str, ...], str] = {}
    ids: set[str] = set()
    if manifest_complete is not True:
        issues.append(ScanIssue("", "cloud manifest incomplete"))
    for entry in manifest:
        rel = entry.rel_path
        try:
            if not entry.item_id or not isinstance(entry.item_id, str) or entry.item_id in ids:
                raise RebuildError("missing or duplicate cloud item identity")
            ids.add(entry.item_id)
            parts = _parts(rel)
            if excluded_subtree:
                excl, key = _key(excluded_subtree), _key(rel)
                if key[:len(excl)] == excl or (entry.kind != "directory" and excl[:len(key)] == key):
                    raise RebuildError("cloud output overlaps the private destination")
            if len(os.fsencode(root.joinpath(*parts))) >= 4096:
                raise RebuildError("path too long")
            if drive_smb_name_key(parts[0]) == "_history":
                raise RebuildError("reserved history destination")
            if entry.kind not in ("directory", "file"):
                raise RebuildError("unknown cloud entry kind")
            if rel in cloud:
                raise RebuildError("duplicate assigned cloud path")
            cloud[rel] = entry
        except Exception as exc:
            issues.append(ScanIssue(str(rel), str(exc)))
    for rel in tuple(cloud):
        parts = rel.split("/")
        for n in range(1, len(parts)):
            parent = "/".join(parts[:n])
            if parent not in cloud:
                cloud[parent] = CloudEntry("", parent, "directory")
            elif cloud[parent].kind != "directory":
                issues.append(ScanIssue(parent, "cloud file is also a parent directory"))
    for rel in cloud:
        key = _key(rel)
        if key in keys and keys[key] != rel:
            issues.append(ScanIssue(rel, "SMB-equivalent cloud paths"))
        keys[key] = rel
    for rel in local:
        if (other := keys.get(_key(rel))) is not None and other != rel:
            issues.append(ScanIssue(rel, "SMB-equivalent path has different physical spelling"))

    # Distinguish a known matching byte stream from an ambiguous physical name.
    # An incomplete scan still reports independent unaffected entries.
    uncertain = {_key(issue.rel_path) for issue in issues if issue.rel_path}
    entries: list[PlanEntry] = []
    blockers = {
        rel for rel in local.keys() & cloud.keys() if local[rel].kind != cloud[rel].kind
    }
    for rel in sorted(local.keys() | cloud.keys()):
        c, l = cloud.get(rel), local.get(rel)
        if cancel_event is not None and cancel_event.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        if progress and c and c.kind == "file" and (only_ids is None or c.item_id in only_ids):
            progress(rel)
        key = _key(rel)
        if any(key[:n] in uncertain for n in range(1, len(key) + 1)):
            status, reason = "unknown", "physical path could not be verified"
        elif any(rel.startswith(p + "/") for p in blockers):
            status, reason = "type_conflict", "parent has a file/directory conflict"
        elif c is None:
            status, reason = "local_only", ""
        elif rel in blockers:
            status, reason = "type_conflict", "file/directory conflict"
        elif c.kind == "file" and not _known_metadata(c):
            status, reason = "unknown", "cloud file lacks a valid size or SHA-1"
        elif l is None:
            status, reason = "cloud_only", ""
        elif l.kind == "directory":
            status, reason = "identical", ""
        elif only_ids is not None and c.item_id not in only_ids:
            status, reason = "deferred", ""
        elif _plausible_match(c, l, plausible_evidence):
            try:
                hashed = (known_local or {}).get(logical_root + "/" + rel)
                if hashed is None or hashed.stamp != l.stamp:
                    hashed, _ = _inspect(_checked_path(sandbox, root, logical_root, rel), rel,
                                         cancel_event=cancel_event)
                else:
                    hashed = replace(hashed, rel_path=rel)
                if hashed.stamp != l.stamp:
                    raise RebuildError("file changed during rebuild")
                l = hashed
                status, reason = ("identical", "") if _matches(c, l, evidence_index) else ("different", "content mismatch")
            except (OSError, RebuildError, MiCloudError) as exc:
                if cancel_event is not None and cancel_event.is_set():
                    raise
                status, reason = "unknown", "local data could not be verified"
                issues.append(ScanIssue(rel, f"cannot verify: {type(exc).__name__}"))
        else:
            status, reason = "different", "size mismatch"
        entries.append(PlanEntry(rel, status, c, l, reason))
    return RebuildPlan(logical_root, root, manifest, manifest_complete is True, evidence,
                       root_stamp, tuple(entries), tuple(issues), excluded_subtree)


def _destination_path(
    sandbox: DataPoolSandbox,
    plan: RebuildPlan,
    rel: str,
    parents: dict[str, tuple[int, ...]],
    *,
    dir_index: _DirSmbIndex | None = None,
) -> Path:
    path = _checked_path(sandbox, plan.host_root, plan.logical_root, rel)
    parts = rel.split("/")
    for n in range(len(parts)):
        parent_rel = "/".join(parts[:n])
        parent = _checked_path(sandbox, plan.host_root, plan.logical_root, parent_rel)
        parent_stamp = _stamp(parent.lstat())
        if parent_stamp[:3] != parents[parent_rel][:3]:
            raise RebuildError("parent directory changed since confirmation", code="REBUILD_CHANGED")
        if dir_index is not None:
            dir_index.require_no_alias(
                parent,
                parts[n],
                stamp=parent_stamp,
                message="SMB-equivalent name appeared",
                code="REBUILD_CHANGED",
            )
        else:
            key = drive_smb_name_key(parts[n])
            with os.scandir(parent) as iterator:
                aliases = [e.name for e in iterator if drive_smb_name_key(e.name) == key]
            if any(alias != parts[n] for alias in aliases) or len(aliases) > 1:
                raise RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
    return path


def _validate_destination(
    sandbox: DataPoolSandbox,
    plan: RebuildPlan,
    rel: str,
    expected: LocalEntry | None,
    parents: dict[str, tuple[int, ...]],
    *,
    cancel_event=None,
    dir_index: _DirSmbIndex | None = None,
) -> Path:
    path = _destination_path(sandbox, plan, rel, parents, dir_index=dir_index)
    try:
        actual = _stat_entry(path, rel)
    except FileNotFoundError:
        actual = None
    if (actual is None) != (expected is None) or (actual and actual.stamp != expected.stamp):
        raise RebuildError("local path changed since confirmation", code="REBUILD_CHANGED")
    return path


def _verified(entry: CloudEntry, rel: str, local: LocalEntry) -> VerifiedItem:
    return VerifiedItem(entry.item_id, rel, entry.sha1.lower(), local.sha1, local.size, local.stamp)


def recheck_verified_outputs(sandbox, plan, items):
    """Detect replacement of an earlier root while a later root was being processed."""
    for item in items:
        path = _checked_path(sandbox, plan.host_root, plan.logical_root, item.rel_path)
        if _stamp(path.lstat()) != item.stamp:
            raise RebuildError("verified output changed before ledger commit", code="REBUILD_CHANGED")


def _stream_to_staging(source: BinaryIO, target: BinaryIO, *, size: int, sha1: str, cancel_event=None) -> None:
    """Never read more than one chunk; independently verify both length and digest."""
    count = 0
    digest = hashlib.sha1()
    while True:
        if cancel_event is not None and cancel_event.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        maximum = min(STREAM_CHUNK_BYTES, size - count + 1)
        block = source.read(maximum)
        if not isinstance(block, bytes) or len(block) > maximum:
            raise RebuildError("stream returned an invalid chunk")
        if not block:
            break
        count += len(block)
        if count > size:
            raise RebuildError("stream exceeds expected size")
        if target.write(block) != len(block):
            raise RebuildError("incomplete staging write")
        digest.update(block)
    if count != size or digest.hexdigest() != sha1.lower():
        raise RebuildError("content changed or failed SHA-1/size verification")


@contextmanager
def _history_source(path: Path, original: LocalEntry):
    unsafe = MiCloudError("REBUILD_UNSAFE_FILE", "重建对象不是普通文件", 400)
    with open_regular_read(path, unsafe_error=unsafe) as opened:
        if opened is None:
            raise RebuildError("local file disappeared before history copy")
        stream, before = opened
        if _stamp(before) != original.stamp:
            raise RebuildError("local file changed before history copy", code="REBUILD_CHANGED")
        yield stream
        if _stamp(os.fstat(stream.fileno())) != original.stamp or _stamp(path.lstat()) != original.stamp:
            raise RebuildError("local file changed during history copy", code="REBUILD_CHANGED")


@dataclass(frozen=True)
class DirectStageSource:
    """Download directly into the rebuild staging path and return verified (fileSize, sha1)."""
    download: Callable[[Path], tuple[int, str] | None]


def apply_validated_root(
    sandbox: DataPoolSandbox, plan: RebuildPlan, *,
    decisions: Mapping[str, str], fetch: Callable[[CloudEntry], bytes | AbstractContextManager[BinaryIO] | DirectStageSource],
    check_ownership: Callable[[str], None],
    record_verified: Callable[[tuple[VerifiedItem, ...]], None],
    cancel_event=None,
    prepare_download: Callable[[CloudEntry, Path], bool | None] | None = None,
    commit_result: Callable[[RebuildResult], None] | None = None,
    allow_copy_destination: Callable[[CloudEntry, str], bool] | None = None,
    companions: Mapping[str, tuple[str, str]] | None = None,
    dependencies: Mapping[str, Iterable[str]] | None = None, bind_paths=None,
    defer_paths=(), selected_ids=None, on_progress=None, on_failure=None,
) -> RebuildResult:
    """Execute the current background plan, publishing each verified item promptly."""
    if not plan.complete:
        raise RebuildError("cannot apply an incomplete or ambiguous scan", code="REBUILD_INCOMPLETE")
    conflict_paths = {e.rel_path for e in plan.entries if e.status in ("different", "unknown", "type_conflict")}
    if set(decisions) - (conflict_paths | {"*"}) or any(
        choice not in ("keep_cloud", "keep_local", "keep_both") for choice in decisions.values()
    ):
        raise RebuildError("invalid conflict decision")

    actions: list[tuple[PlanEntry, str]] = []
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
                raise RebuildError("child decision conflicts with retained parent: " + entry.rel_path)
            actions.append((entry, "keep_local"))
            continue
        if entry.status in ("different", "unknown", "type_conflict"):
            choice = decisions.get(entry.rel_path, decisions.get("*"))
            if choice is None:
                raise RebuildError("conflict requires an explicit decision: " + entry.rel_path)
            if entry.status in ("type_conflict", "unknown"):
                if choice != "keep_local":
                    raise RebuildError("conflict requires manual resolution: " + entry.rel_path)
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
            hashed, _ = _inspect(_checked_path(sandbox, plan.host_root, plan.logical_root, entry.rel_path),
                                 entry.rel_path, cancel_event=cancel_event)
            if hashed.stamp != entry.local.stamp:
                raise RebuildError("local data changed before history copy", code="REBUILD_CHANGED")
            entry = replace(entry, local=hashed)
        inspected.append((entry, action))
    actions = inspected
    dir_index = _DirSmbIndex()
    local = {e.rel_path: e.local for e, _ in actions if e.local is not None}
    parents = {p: item.stamp for p, item in local.items() if item.kind == "directory"}
    local_keys = {dir_index.path_key(rel): rel for rel in local}
    unavailable = {dir_index.path_key(e.rel_path) for e in plan.entries if e.cloud is not None}
    verified: list[VerifiedItem] = []
    retained: list[str] = []

    def remember(item):
        verified.append(item)
        record_verified((item,))

    def inspect_candidate(rel):
        entry = local.get(rel)
        if entry is not None and entry.kind == "file" and not entry.sha1:
            if on_progress:
                on_progress(rel, advance=False)
            hashed, _ = _inspect(_checked_path(sandbox, plan.host_root, plan.logical_root, rel),
                                 rel, cancel_event=cancel_event)
            if hashed.stamp != entry.stamp:
                raise RebuildError("copy changed during rebuild", code="REBUILD_CHANGED")
            local[rel] = entry = hashed
        return entry

    def ensure_parent(rel: str) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        check_ownership(plan.logical_root)
        sandbox.ensure_pool_ready()
        _check_root_aliases(sandbox, plan.host_root, dir_index=dir_index)
        if "" not in parents:
            if plan.root_stamp is not None:
                parents[""] = plan.root_stamp
            else:
                if plan.host_root.exists() or plan.host_root.is_symlink():
                    raise RebuildError("root appeared since scan", code="REBUILD_CHANGED")
                try:
                    sandbox.ensure_host_dir(plan.logical_root)
                finally:
                    ancestor = sandbox.data_root
                    for segment in plan.host_root.relative_to(sandbox.data_root).parts:
                        dir_index.invalidate(ancestor)
                        ancestor = ancestor / segment
                parents[""] = _stamp(plan.host_root.lstat())
        path_parts = rel.split("/")[:-1]
        for n in range(1, len(path_parts) + 1):
            part = "/".join(path_parts[:n])
            if part in parents:
                continue
            _validate_destination(
                sandbox, plan, part, None, parents, cancel_event=cancel_event, dir_index=dir_index,
            )
            path = _checked_path(sandbox, plan.host_root, plan.logical_root, part)
            try:
                sandbox.ensure_host_dir(plan.logical_root + "/" + part, validate_new_segments=False)
            finally:
                dir_index.invalidate(path.parent)
            parents[part] = _stamp(path.lstat())

    @contextmanager
    def stage(rel: str, source, *, size: int, sha1: str,
              expected: LocalEntry | None = None, cloud_entry: CloudEntry | None = None):
        staging_dir = None
        staged = None
        try:
            if isinstance(source, DirectStageSource):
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
                os.close(fd)
                staged = Path(name)
                if cancel_event is not None and cancel_event.is_set():
                    raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
                result = source.download(staged)
                if result is None:
                    raw_stat, _ = _inspect(staged, rel, cancel_event=cancel_event)
                    if raw_stat.kind != "file" or raw_stat.size != size or raw_stat.sha1 != sha1.lower():
                        raise RebuildError("content changed or failed SHA-1/size verification")
                else:
                    if not isinstance(result, tuple) or len(result) != 2:
                        raise RebuildError("direct staging returned an invalid result")
                    file_size, file_sha1 = result
                    if (
                        type(file_size) is not int
                        or file_size != size
                        or not isinstance(file_sha1, str)
                        or file_sha1.lower() != sha1.lower()
                    ):
                        raise RebuildError("content changed or failed SHA-1/size verification")
                    raw_stat = _stat_entry(staged, rel)
                    if raw_stat.kind != "file" or raw_stat.size != size:
                        raise RebuildError("staged file failed verification")
            else:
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
                raw_stat = _stat_entry(staged, rel)
                if raw_stat.kind != "file" or raw_stat.size != size:
                    raise RebuildError("staged file failed verification")
            raw_item = LocalEntry(rel, "file", size, sha1.lower(), raw_stat.stamp)
            if cloud_entry is not None and prepare_download is not None:
                modified = prepare_download(cloud_entry, staged)
                if modified is False:
                    prepared_stat = _stat_entry(staged, rel)
                    if (
                        prepared_stat.kind != "file"
                        or prepared_stat.size != raw_item.size
                        or prepared_stat.stamp[:2] != raw_stat.stamp[:2]
                    ):
                        raise RebuildError("staged file changed unexpectedly during prepare")
                    staged_item = LocalEntry(rel, "file", raw_item.size, raw_item.sha1, prepared_stat.stamp)
                else:
                    staged_item, _ = _inspect(staged, rel, cancel_event=cancel_event)
            else:
                staged_item = raw_item
            _apply_owner_mode(staged, owner_ids, is_dir=False)

            def publish() -> LocalEntry:
                ensure_parent(rel)
                _validate_destination(
                    sandbox, plan, rel, expected, parents, cancel_event=cancel_event, dir_index=dir_index,
                )
                before = _stat_entry(staged, rel)
                try:
                    _publish_verified_file(staged, target, owner_ids, cancel_event, overwrite=expected is not None)
                finally:
                    dir_index.invalidate(target.parent)
                written = _stat_entry(target, rel)
                # Rename publishes the existing verified inode; the NAS fallback
                # copies to a new inode and must still verify that copied content.
                if written.stamp[:2] == before.stamp[:2]:
                    written = LocalEntry(rel, "file", written.size, staged_item.sha1, written.stamp)
                else:
                    written, _ = _inspect(target, rel, cancel_event=cancel_event)
                if (written.size, written.sha1) != (staged_item.size, staged_item.sha1):
                    raise RebuildError("published file failed verification")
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
                    raise RebuildError("archive directory is blocked: " + directory)
                unavailable.add(key)

    companions = companions or {}
    children = {}
    for item, action in actions:
        # A companion already kept locally is outside the current copy decision.
        if action not in ("defer", "keep_local") and item.cloud and item.cloud.item_id in companions:
            parent_id, ext = companions[item.cloud.item_id]
            if not ext.startswith(".") or "/" in ext:
                raise RebuildError("invalid companion suffix")
            children.setdefault(parent_id, []).append((item, ext))
    companion_copies = {}
    copies: dict[str, tuple[str, LocalEntry | None]] = {}
    evidence_index = _evidence_index(plan.evidence)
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
                    _checked_path(sandbox, plan.host_root, plan.logical_root, dest)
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
                            or not _matches(c, existing, evidence_index)):
                        recheck_copies.add(rel)
                elif (existing.size, existing.sha1) != (size, content_sha):
                    continue
            _checked_path(sandbox, plan.host_root, plan.logical_root, candidate)
            for child_path, dest, old in linked:
                companion_copies[child_path] = (dest, old)
                unavailable.add(dir_index.path_key(dest))
            copies[rel] = candidate, existing
            unavailable.add(key)
            break
        else:
            raise RebuildError("no free rebuild copy name")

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
                path = _checked_path(sandbox, plan.host_root, plan.logical_root, rel)
                try:
                    sandbox.ensure_host_dir(plan.logical_root + "/" + rel, validate_new_segments=False)
                finally:
                    dir_index.invalidate(path.parent)
                parents[rel] = _stamp(path.lstat())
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
            if not isinstance(source, DirectStageSource) and (
                not hasattr(source, "__enter__") or not hasattr(source, "__exit__")
            ):
                raise RebuildError("cloud provider must return a context-managed stream")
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
                        raise RebuildError("existing transformed copy does not match the verified output; resolve manually")
                    _validate_destination(
                        sandbox, plan, destination, expected, parents,
                        cancel_event=cancel_event, dir_index=dir_index,
                    )
                    written = expected
                else:
                    written = publish()
        except (MiCloudError, RebuildError, OSError) as exc:
            if (on_failure is None or action != "cloud_only" or getattr(exc, "code", "") in
                    ("AUTH_EXPIRED", "E2EE_UNLOCK_REQUIRED", "DRIVE_PRIVACY_WITHDRAWN", "REBUILD_CANCELLED")
                    or (cancel_event is not None and cancel_event.is_set())):
                raise
            target = _checked_path(sandbox, plan.host_root, plan.logical_root, destination)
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
            raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
        _check_root_aliases(sandbox, plan.host_root, dir_index=dir_index, force_refresh=True)
        checked_parents: dict[str, dict[str, set[str]]] = {}
        checked_dir_aliases: set[str] = set()
        for item in verified:
            parts = item.rel_path.split("/")
            for n in range(len(parts)):
                parent_rel = "/".join(parts[:n])
                if parent_rel not in checked_parents:
                    parent = _checked_path(sandbox, plan.host_root, plan.logical_root, parent_rel)
                    parent_stamp = _stamp(parent.lstat())
                    if parent_rel not in parents or parent_stamp[:3] != parents[parent_rel][:3]:
                        raise RebuildError("parent directory changed since confirmation", code="REBUILD_CHANGED")
                    checked_parents[parent_rel] = dir_index.ensure_fresh(
                        parent, stamp=parent_stamp, force_refresh=True,
                    )
                if n < len(parts) - 1:
                    child_rel = "/".join(parts[:n + 1])
                    if child_rel not in checked_dir_aliases:
                        if dir_index.has_alias(checked_parents[parent_rel], parts[n]):
                            raise RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
                        checked_dir_aliases.add(child_rel)
        for item in verified:
            if cancel_event is not None and cancel_event.is_set():
                raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
            path = _checked_path(sandbox, plan.host_root, plan.logical_root, item.rel_path)
            parent_rel = item.rel_path.rpartition("/")[0]
            if dir_index.has_alias(checked_parents[parent_rel], path.name):
                raise RebuildError("SMB-equivalent name appeared", code="REBUILD_CHANGED")
            actual = _stat_entry(path, item.rel_path)
            if actual.kind != "file" or actual.stamp != item.stamp:
                raise RebuildError("verified file changed before ledger write", code="REBUILD_CHANGED")
    verified_paths = {item.rel_path for item in verified}
    result = RebuildResult(tuple(verified), tuple(dict.fromkeys(p for p in retained if p not in verified_paths)))
    if cancel_event is not None and cancel_event.is_set():
        raise RebuildError("rebuild cancelled", code="REBUILD_CANCELLED")
    if commit_result is not None:
        commit_result(result)
    return result
