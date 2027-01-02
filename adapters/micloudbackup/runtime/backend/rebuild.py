"""Inspect backup destinations and publish verified files without overwriting unconfirmed data."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO

from auth import MiCloudError
from gallery import TEMP_STAGING_DIR_NAME, _apply_owner_mode, _publish_verified_file
from hub.security import (
    DataPoolSandbox, FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    RESERVED_INTERNAL_DIR_NAMES, WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES,
)
from paths import RESERVED_HIDDEN_PREFIXES, drive_disambiguated_segment, drive_smb_name_key
from rebuild_apply import (
    _bind_rebuild_module,
    _destination_path,
    _history_source,
    _stream_to_staging,
    _using_rebuild_module,
    _validate_destination,
    _verified,
    apply_validated_root as _apply_validated_root_impl,
)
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

_THIS_MODULE = sys.modules[__name__]
_bind_rebuild_module(_THIS_MODULE)


def apply_validated_root(*args, **kwargs):
    with _using_rebuild_module(_THIS_MODULE):
        return _apply_validated_root_impl(*args, **kwargs)
