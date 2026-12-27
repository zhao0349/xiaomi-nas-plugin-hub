"""Offline original-location rebuild planner; not connected to task creation or cloud APIs."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from auth import MiCloudError
from gallery import TEMP_STAGING_DIR_NAME
from hub.security import (
    DataPoolSandbox, FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE,
    RESERVED_INTERNAL_DIR_NAMES, WINDOWS_FORBIDDEN_NAME_CHARS_RE,
    WINDOWS_RESERVED_DEVICE_NAMES,
)
from paths import RESERVED_HIDDEN_PREFIXES, drive_disambiguated_segment, drive_smb_name_key
from structured_io import atomic_write_bytes_file, open_regular_read


class RebuildError(RuntimeError):
    """A rebuild cannot safely proceed; re-plan or resolve the reported conflict."""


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


@dataclass(frozen=True)
class RebuildResult:
    verified: tuple[VerifiedItem, ...]
    retained: tuple[str, ...]


def _valid_sha1(value: str | None) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value) is not None


def _known_metadata(entry: CloudEntry) -> bool:
    return type(entry.size) is int and entry.size >= 0 and _valid_sha1(entry.sha1)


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


def _check_root_aliases(sandbox: DataPoolSandbox, root: Path) -> None:
    parent = sandbox.data_root
    for segment in root.relative_to(parent).parts:
        try:
            with os.scandir(parent) as entries:
                if any(e.name != segment and drive_smb_name_key(e.name) == drive_smb_name_key(segment)
                       for e in entries):
                    raise RebuildError("SMB-equivalent root path has different physical spelling")
        except FileNotFoundError:
            return
        parent = parent / segment


def _inspect(path: Path, rel: str, *, capture_for: LocalEntry | None = None) -> tuple[LocalEntry, bytes | None]:
    before = path.lstat()
    if capture_for is not None and _stamp(before) != capture_for.stamp:
        raise RebuildError("local file changed before history copy")
    if stat.S_ISDIR(before.st_mode):
        return LocalEntry(rel, "directory", 0, None, _stamp(before)), None
    if not stat.S_ISREG(before.st_mode):
        raise RebuildError("not a regular file or directory")
    hasher = hashlib.sha1()
    content = bytearray() if capture_for is not None else None
    unsafe = MiCloudError("REBUILD_UNSAFE_FILE", "重建对象不是普通文件", 400)
    with open_regular_read(path, unsafe_error=unsafe) as opened:
        if opened is None:
            raise RebuildError("file disappeared")
        stream, opened_stat = opened
        if _stamp(opened_stat) != _stamp(before):
            raise RebuildError("file changed before reading")
        size = 0
        while chunk := stream.read(1024 * 1024):
            hasher.update(chunk)
            size += len(chunk)
            if content is not None:
                if size > before.st_size:
                    raise RebuildError("file changed while reading")
                content.extend(chunk)
        if _stamp(os.fstat(stream.fileno())) != _stamp(before) or size != before.st_size:
            raise RebuildError("file changed while reading")
    if _stamp(path.lstat()) != _stamp(before):
        raise RebuildError("file changed after reading")
    return LocalEntry(rel, "file", size, hasher.hexdigest(), _stamp(before)), (
        bytes(content) if content is not None else None)


def _scan(sandbox: DataPoolSandbox, logical_root: str, root: Path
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
        rel, expected = pending.pop()
        try:
            parent = _checked_path(sandbox, root, logical_root, rel)
            if _stamp(parent.lstat()) != expected:
                raise RebuildError("directory changed")
            with os.scandir(parent) as iterator:
                names = sorted(entry.name for entry in iterator)
            siblings: dict[str, str] = {}
            for name in names:
                child_rel = f"{rel}/{name}" if rel else name
                key = drive_smb_name_key(name)
                if key in siblings:
                    issues.append(ScanIssue(child_rel, "SMB-equivalent sibling: " + siblings[key]))
                siblings[key] = name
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
                    item, _ = _inspect(child, child_rel)
                    if item.kind == "directory":
                        if item.stamp[0] != root_stamp[0]:
                            raise RebuildError("nested filesystem is outside this scan")
                        pending.append((child_rel, item.stamp))
                    local[child_rel] = item
                except Exception as exc:
                    issues.append(ScanIssue(child_rel, f"cannot inspect: {type(exc).__name__}: {exc}"))
            if _stamp(parent.lstat()) != expected:
                raise RebuildError("directory changed while enumerating")
        except Exception as exc:
            issues.append(ScanIssue(rel, f"cannot enumerate: {type(exc).__name__}: {exc}"))
    return local, root_stamp, issues


def _matches(cloud: CloudEntry, local: LocalEntry, evidence: tuple[LedgerEvidence, ...]) -> bool:
    if not _known_metadata(cloud):
        return False
    cloud_sha = cloud.sha1.lower()
    if local.size == cloud.size and local.sha1 == cloud_sha:
        return True
    return any(
        row.item_id == cloud.item_id and _valid_sha1(row.cloud_sha1)
        and row.cloud_sha1.lower() == cloud_sha and _valid_sha1(row.disk_sha1)
        and row.disk_sha1.lower() == local.sha1 and type(row.disk_size) is int
        and row.disk_size == local.size
        for row in evidence
    )


def plan_rebuild(
    sandbox: DataPoolSandbox, logical_root: str, manifest: Iterable[CloudEntry], *,
    manifest_complete: bool, check_ownership: Callable[[str], None],
    evidence: Iterable[LedgerEvidence] = (),
) -> RebuildPlan:
    """Only reads disk. Cloud paths must come from the task's existing path allocator,
    including Drive reservations, not be guessed by matching file names."""
    sandbox.ensure_pool_ready()
    logical_root, root = sandbox.normalize_logical_and_host_path(logical_root)
    check_ownership(logical_root)
    manifest = tuple(sorted(manifest, key=lambda e: (str(e.rel_path), str(e.item_id))))
    evidence = tuple(evidence)
    local, root_stamp, issues = _scan(sandbox, logical_root, root)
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
        elif l.kind == "directory" or _matches(c, l, evidence):
            status, reason = "identical", ""
        else:
            status, reason = "different", "content mismatch"
        entries.append(PlanEntry(rel, status, c, l, reason))
    return RebuildPlan(logical_root, root, manifest, manifest_complete is True, evidence,
                       root_stamp, tuple(entries), tuple(issues))


def _destination_path(sandbox: DataPoolSandbox, plan: RebuildPlan, rel: str,
                      parents: dict[str, tuple[int, ...]]) -> Path:
    path = _checked_path(sandbox, plan.host_root, plan.logical_root, rel)
    parts = rel.split("/")
    for n in range(len(parts)):
        parent_rel = "/".join(parts[:n])
        parent = _checked_path(sandbox, plan.host_root, plan.logical_root, parent_rel)
        if _stamp(parent.lstat())[:3] != parents[parent_rel][:3]:
            raise RebuildError("parent directory changed since confirmation")
        key = drive_smb_name_key(parts[n])
        with os.scandir(parent) as iterator:
            aliases = [e.name for e in iterator if drive_smb_name_key(e.name) == key]
        if any(alias != parts[n] for alias in aliases) or len(aliases) > 1:
            raise RebuildError("SMB-equivalent name appeared")
    return path


def _validate_destination(sandbox: DataPoolSandbox, plan: RebuildPlan, rel: str,
                          expected: LocalEntry | None, parents: dict[str, tuple[int, ...]]) -> Path:
    path = _destination_path(sandbox, plan, rel, parents)
    try:
        actual, _ = _inspect(path, rel)
    except FileNotFoundError:
        actual = None
    if actual != expected:
        raise RebuildError("local path changed since confirmation")
    return path


def _verified(entry: CloudEntry, rel: str, local: LocalEntry) -> VerifiedItem:
    return VerifiedItem(entry.item_id, rel, entry.sha1.lower(), local.sha1, local.size)


def apply_rebuild(
    sandbox: DataPoolSandbox, plan: RebuildPlan, *, confirmed: bool,
    current_manifest: Iterable[CloudEntry], manifest_complete: bool,
    decisions: Mapping[str, str], fetch: Callable[[CloudEntry], bytes],
    check_ownership: Callable[[str], None],
    record_verified: Callable[[tuple[VerifiedItem, ...]], None],
) -> RebuildResult:
    """Apply a confirmed plan offline. Caller must hold exclusive task/root ownership
    through this call and atomically persist the final verified batch (no cursor advance).
    The bytes provider is a synthetic fixture interface, not a production downloader."""
    if confirmed is not True:
        raise RebuildError("explicit confirmation required")
    if not plan.complete:
        raise RebuildError("cannot apply an incomplete or ambiguous scan")
    current = plan_rebuild(sandbox, plan.logical_root, current_manifest,
                           manifest_complete=manifest_complete,
                           check_ownership=check_ownership, evidence=plan.evidence)
    if current != plan:
        raise RebuildError("local scan or cloud manifest changed since confirmation")

    conflict_paths = {e.rel_path for e in plan.entries if e.status in ("different", "unknown", "type_conflict")}
    if set(decisions) - (conflict_paths | {"*"}) or any(
        choice not in ("keep_cloud", "keep_local", "keep_both") for choice in decisions.values()
    ):
        raise RebuildError("invalid conflict decision")

    actions: list[tuple[PlanEntry, str]] = []
    blocked: list[str] = []
    for entry in plan.entries:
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
                if choice != "keep_local" or entry.local is None:
                    raise RebuildError("conflict requires manual resolution: " + entry.rel_path)
                if entry.status == "type_conflict":
                    blocked.append(entry.rel_path)
            actions.append((entry, choice))
        else:
            actions.append((entry, entry.status))

    # No disk or ledger writes occur before the complete scan and decision validation.
    local = {e.rel_path: e.local for e in plan.entries if e.local is not None}
    parents = {p: item.stamp for p, item in local.items() if item.kind == "directory"}
    local_keys = {_key(rel): rel for rel in local}
    unavailable = {_key(e.rel_path) for e in plan.entries if e.cloud is not None}
    verified: list[VerifiedItem] = []
    retained: list[str] = []

    def ensure_parent(rel: str) -> None:
        check_ownership(plan.logical_root)
        sandbox.ensure_pool_ready()
        _check_root_aliases(sandbox, plan.host_root)
        if "" not in parents:
            if plan.root_stamp is not None:
                parents[""] = plan.root_stamp
            else:
                if plan.host_root.exists() or plan.host_root.is_symlink():
                    raise RebuildError("root appeared since scan")
                sandbox.ensure_host_dir(plan.logical_root)
                parents[""] = _stamp(plan.host_root.lstat())
        path_parts = rel.split("/")[:-1]
        for n in range(1, len(path_parts) + 1):
            part = "/".join(path_parts[:n])
            if part in parents:
                continue
            _validate_destination(sandbox, plan, part, None, parents)
            path = _checked_path(sandbox, plan.host_root, plan.logical_root, part)
            sandbox.ensure_host_dir(plan.logical_root + "/" + part, validate_new_segments=False)
            parents[part] = _stamp(path.lstat())

    def write(rel: str, data: bytes, expected: LocalEntry | None = None) -> LocalEntry:
        ensure_parent(rel)
        def recheck(_path: Path) -> None:
            check_ownership(plan.logical_root)
            sandbox.ensure_pool_ready()
            _check_root_aliases(sandbox, plan.host_root)
            _validate_destination(sandbox, plan, rel, expected, parents)
        recheck(plan.host_root)
        host, _, _ = atomic_write_bytes_file(
            sandbox, plan.logical_root + "/" + rel, data,
            overwrite=expected is not None, before_commit_hook=recheck)
        written, _ = _inspect(host, rel)
        if written.size != len(data) or written.sha1 != hashlib.sha1(data).hexdigest():
            raise RebuildError("published file failed verification")
        return written

    # Plan derived destinations before writing even the first unrelated file.
    # Reserve *all* required archive directories before assigning any file name.
    for entry, action in actions:
        if action == "keep_cloud":
            parts = ["_history", *entry.rel_path.split("/")[:-1]]
            for n in range(1, len(parts) + 1):
                directory = "/".join(parts[:n])
                key = _key(directory)
                spelling = local_keys.get(key)
                if spelling is not None and (spelling != directory or local[spelling].kind != "directory"):
                    raise RebuildError("archive directory is blocked: " + directory)
                unavailable.add(key)

    copies: dict[str, tuple[str, LocalEntry | None]] = {}
    for entry, action in actions:
        if action not in ("keep_cloud", "keep_both"):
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
            key = _key(candidate)
            if key in unavailable:
                continue
            existing = local.get(candidate)
            if key in local_keys and not (existing and existing.kind == "file" and
                                          (existing.size, existing.sha1) == (size, content_sha)):
                continue
            _checked_path(sandbox, plan.host_root, plan.logical_root, candidate)
            copies[rel] = candidate, existing
            unavailable.add(key)
            break
        else:
            raise RebuildError("no free rebuild copy name")

    for entry, action in actions:
        rel, c, l = entry.rel_path, entry.cloud, entry.local
        if action in ("local_only", "keep_local"):
            if l is not None:
                retained.append(rel)
            continue
        if c.kind == "directory":
            if entry.status == "cloud_only":
                ensure_parent(rel)
                _validate_destination(sandbox, plan, rel, None, parents)
                path = _checked_path(sandbox, plan.host_root, plan.logical_root, rel)
                sandbox.ensure_host_dir(plan.logical_root + "/" + rel, validate_new_segments=False)
                parents[rel] = _stamp(path.lstat())
            continue
        if action == "identical":
            ensure_parent(rel)
            _validate_destination(sandbox, plan, rel, l, parents)
            verified.append(_verified(c, rel, l))
            continue
        # Fetch and check the entire candidate before saving history or replacing data.
        data = fetch(c)
        if not isinstance(data, bytes) or len(data) != c.size or hashlib.sha1(data).hexdigest() != c.sha1.lower():
            raise RebuildError("cloud content changed or failed SHA-1/size verification: " + rel)
        if action == "keep_cloud":
            ensure_parent(rel)
            path = _destination_path(sandbox, plan, rel, parents)
            try:
                actual, original = _inspect(path, rel, capture_for=l)
            except FileNotFoundError:
                actual, original = None, None
            if actual != l:
                raise RebuildError("local file changed before history copy")
            archive, existing_archive = copies[rel]
            if existing_archive is None:
                write(archive, original)
            else:
                ensure_parent(archive)
                _validate_destination(sandbox, plan, archive, existing_archive, parents)
            retained.append(archive)
        if action == "keep_both":
            ensure_parent(rel)
            _validate_destination(sandbox, plan, rel, l, parents)
            copy_path, existing_copy = copies[rel]
            if existing_copy is None:
                written = write(copy_path, data)
            else:
                ensure_parent(copy_path)
                _validate_destination(sandbox, plan, copy_path, existing_copy, parents)
                written = existing_copy
            verified.append(_verified(c, copy_path, written))
            retained.append(rel)
        else:
            written = write(rel, data, l if action == "keep_cloud" else None)
            verified.append(_verified(c, rel, written))

    # Re-check every verified file before publishing any verified records.
    check_ownership(plan.logical_root)
    sandbox.ensure_pool_ready()
    for item in verified:
        ensure_parent(item.rel_path)
        path = _destination_path(sandbox, plan, item.rel_path, parents)
        actual, _ = _inspect(path, item.rel_path)
        if actual.kind != "file" or (actual.sha1, actual.size) != (item.disk_sha1, item.size):
            raise RebuildError("verified file changed before ledger write")
    verified_paths = {item.rel_path for item in verified}
    result = RebuildResult(tuple(verified), tuple(dict.fromkeys(p for p in retained if p not in verified_paths)))
    if result.verified:
        record_verified(result.verified)
    return result
