"""File identity verification, atomic download publishing, and TransferIoGuard."""

from __future__ import annotations

from shared.plugin_runtime.private_io import atomic_write_private_bytes, ensure_private_dir, read_regular_file_bytes

import contextlib
import errno
import logging
import re
import time
import hashlib
import os
import stat
import threading
from collections.abc import Callable, Iterator
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from .ledger import _ShardedTransferLedger

from shared.plugin_runtime.errors import SecurityBoundaryError
from .policy import (
    MAX_UPLOAD_STATE_JSON_BYTES,
    TRANSFER_LEDGER_JOURNAL_KEY,
    TRANSFER_LEDGER_SHARD_COUNT,
    _append_bounded_private_bytes,
    _cs_log,
    _encode_bounded_private_json,
    _ledger_shard_index,
    _ledger_shard_key,
    _normalize_conflict_policy,
    _read_bounded_private_json,
    _replay_transfer_ledger_journal,
    TRANSFER_CHUNK_BYTES,
    CloudProviderError,
    _BandwidthPacer,
    _default_task_filters,
    _match_exclusion_reason,
    _normalize_task_filters,
)


def _open_regular_file_rb(file_path: Path) -> BinaryIO:
    if file_path.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(file_path, flags)
    except OSError as exc:
        if exc.errno == getattr(errno, "ELOOP", -1):
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "拒绝读取符号链接文件") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NON_REGULAR_FILE", "目标不是常规文件")
        return os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise


_SHA1_HEX_RE = re.compile(r"^[0-9A-Fa-f]{40}$")


def _file_identity(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _file_identity_fields(st: os.stat_result) -> dict[str, int]:
    st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns = _file_identity(st)
    return {
        "st_dev": int(st_dev),
        "st_ino": int(st_ino),
        "st_size": int(st_size),
        "st_mtime_ns": int(st_mtime_ns),
        "st_ctime_ns": int(st_ctime_ns),
    }


def _record_matches_file_identity(record: dict[str, Any], st: os.stat_result) -> bool:
    st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns = _file_identity(st)
    for key, want in (
        ("st_dev", int(st_dev)),
        ("st_ino", int(st_ino)),
        ("st_size", int(st_size)),
        ("st_mtime_ns", int(st_mtime_ns)),
        ("st_ctime_ns", int(st_ctime_ns)),
    ):
        val = record.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val != want:
            return False
    return True


def _valid_sha1_upper(raw: Any) -> str:
    text = str(raw or "").strip()
    return text.upper() if _SHA1_HEX_RE.fullmatch(text) else ""


def _confirm_remote_upload_entry(
    dir_idx: dict[str, Any],
    done_rec: dict[str, Any],
    leaf_name: str,
    file_size: int,
    expected_sha1: str,
) -> bool:
    saved_fid = str(done_rec.get("remoteFileId") or "").strip()
    if saved_fid:
        matched_by_id = dir_idx["by_fid"].get(saved_fid)
        return (
            isinstance(matched_by_id, dict)
            and matched_by_id["size"] == file_size
            and (not matched_by_id["sha1"] or matched_by_id["sha1"] == expected_sha1)
        )
    for r_item in dir_idx["by_name"].get(leaf_name, ()):
        if (
            r_item["size"] == file_size
            and (not r_item["sha1"] or r_item["sha1"] == expected_sha1)
        ):
            return True
    return False


def _require_same_file(st: os.stat_result, expected: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode) or _file_identity(st) != _file_identity(expected):
        raise CloudProviderError("local_file_changed", "本地文件在同步期间发生变化，请稍后重试")


def _require_same_file_path(file_path: Path, expected: os.stat_result) -> None:
    try:
        current_st = os.lstat(file_path)
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise CloudProviderError("local_file_changed", "本地文件在同步期间发生变化，请稍后重试") from exc
    _require_same_file(current_st, expected)


def _verify_part(
    part: BinaryIO, expected_size: int, expected_sha1_lower: str, is_live: Callable[[], bool]
) -> os.stat_result | None:
    initial = os.fstat(part.fileno())
    hasher = hashlib.sha1()
    verified_len = 0
    while True:
        if not is_live():
            return None
        buf = part.read(TRANSFER_CHUNK_BYTES)
        if not buf:
            break
        hasher.update(buf)
        verified_len += len(buf)
    _require_same_file(os.fstat(part.fileno()), initial)
    if verified_len != expected_size:
        raise CloudProviderError("network_error", f"下载文件大小不完整 ({verified_len}/{expected_size} B)，已保留断点供后续重试")
    if expected_sha1_lower and hasher.hexdigest().lower() != expected_sha1_lower:
        raise CloudProviderError("network_error", "下载文件 SHA-1 完整性校验不一致")
    return initial


def _publish_download(
    part: BinaryIO, part_path: Path, dest_file: Path, verified: os.stat_result,
    owner_ids: tuple[int, int] | None, *, provider_id: str = "",
) -> None:
    fd = part.fileno()
    _require_same_file(os.fstat(fd), verified)
    _require_same_file(os.lstat(part_path), verified)
    if dest_file.is_symlink():
        raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "目标文件被替换为非法符号链接")
    # Verify and publish while the part is still private; only the complete file
    # acquires the owner's public download mode. Own chmod/chown no longer alter
    # ctime before the last integrity check.
    os.fsync(fd)
    _require_same_file(os.lstat(part_path), verified)
    os.replace(part_path, dest_file)
    try:
        if owner_ids is not None:
            os.fchown(fd, *owner_ids)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o644)
        else:
            os.chmod(dest_file, 0o644)
    except OSError as exc:
        # The complete bytes are in place, but the final access mode is not
        # established. Do not report completion; retain the transfer ledger so
        # the ordinary retry path revalidates and publishes with correct access.
        raise SecurityBoundaryError(
            "DOWNLOAD_PUBLISHED_PERMISSIONS_FAILED",
            "完整下载文件已发布，但权限设置失败，请检查数据池权限后重试",
            int(HTTPStatus.CONFLICT),
        ) from exc
    if os.name == "posix":
        # The rename has already committed. A filesystem that cannot sync
        # directories must not make the caller treat it as an uncommitted part.
        try:
            dfd = os.open(dest_file.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            _cs_log(provider_id, logging.WARNING, "download_directory_sync_failed",
                    exc_type=type(exc).__name__, errno=exc.errno)

class TransferIoGuard:
    """Coordinates local partial-artifact file descriptors and upload-session writes with session epochs.

    Standalone gateway calls fall back to this permissive base implementation; `CloudSyncBackend`
    supplies an epoch-locked subclass so `logout_active_account(wipe_local_data=True)` and task
    deletion never race an open `.part` file handle or recreate `.part` / `.upload-session.json`
    artifacts after an account has been fenced off.
    """

    def __init__(
        self,
        *,
        max_state_bytes: int = MAX_UPLOAD_STATE_JSON_BYTES,
        filters: dict[str, Any] | None = None,
        upload_limit_kbps: int = 0,
        download_limit_kbps: int = 0,
        conflict_policy: str = "conflict_copy",
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_state_bytes = max(4096, int(max_state_bytes))
        self.filters: dict[str, Any] = _normalize_task_filters(filters) if filters is not None else _default_task_filters()
        self._upload_pacer = _BandwidthPacer(upload_limit_kbps)
        self._download_pacer = _BandwidthPacer(download_limit_kbps)
        self.conflict_policy: str = _normalize_conflict_policy(conflict_policy)
        self.wall_clock = wall_clock
        self._active_ledger: _ShardedTransferLedger | None = None
        self._ledger_ref_lock = threading.Lock()
        self._allow_pausing_flush_local = threading.local()
        self._last_ledger_flush_failed = False

    def match_exclusion(self, rel_posix: str, file_size: int) -> str | None:
        return _match_exclusion_reason(rel_posix, file_size, self.filters)

    def recommended_chunk_bytes(self, direction: str) -> int:
        if direction == "upload":
            return self._upload_pacer.recommended_chunk_bytes()
        if direction == "download":
            return self._download_pacer.recommended_chunk_bytes()
        return TRANSFER_CHUNK_BYTES

    def pace_upload(self, num_bytes: int) -> None:
        self._upload_pacer.pace(num_bytes, is_live=self.is_live)

    def pace_download(self, num_bytes: int) -> None:
        self._download_pacer.pace(num_bytes, is_live=self.is_live)

    def record_transfer_event(
        self,
        *,
        path: str,
        direction: str,
        status: str,
        bytes_count: int,
        reason: str = "",
    ) -> None:
        """Record a per-file transfer history entry (no-op for standalone callers)."""

    def read_baseline_ledger(
        self,
        *,
        cloud_path: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Read bidirectional sync baseline snapshot ledger."""
        return {}

    def save_baseline_ledger(
        self,
        files_map: dict[str, dict[str, Any]],
        *,
        cloud_path: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        """Persist bidirectional sync baseline snapshot ledger."""
        return self.is_live()

    def clear_baseline_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        """Clear bidirectional sync baseline snapshot ledger."""

    def is_ledger_flush_live(self) -> bool:
        return self.is_live()

    def has_pending_ledger_changes(self) -> bool:
        with self._ledger_ref_lock:
            ledger = self._active_ledger
        if ledger is None:
            return False
        return ledger.has_pending_changes()

    def has_unflushed_ledger_failure(self) -> bool:
        with self._ledger_ref_lock:
            return self._last_ledger_flush_failed

    @contextlib.contextmanager
    def bind_transfer_ledger(self, ledger: _ShardedTransferLedger) -> Iterator[None]:
        with self._ledger_ref_lock:
            prev = self._active_ledger
            self._active_ledger = ledger
            self._last_ledger_flush_failed = False
        try:
            yield
        finally:
            flush_ok = True
            try:
                if ledger.has_pending_changes():
                    flush_ok = self.flush_active_ledger(allow_pausing=True)
            except Exception:
                flush_ok = False
            with self._ledger_ref_lock:
                if not flush_ok or ledger.has_pending_changes():
                    self._last_ledger_flush_failed = True
                self._active_ledger = prev

    def flush_active_ledger(self, *, allow_pausing: bool = False) -> bool:
        with self._ledger_ref_lock:
            ledger = self._active_ledger
        if ledger is None:
            return not self.has_unflushed_ledger_failure()
        prev_allow = bool(getattr(self._allow_pausing_flush_local, "active", False))
        if allow_pausing:
            self._allow_pausing_flush_local.active = True
        try:
            ok = bool(ledger.flush()) and not ledger.has_pending_changes()
            if ok:
                with self._ledger_ref_lock:
                    self._last_ledger_flush_failed = False
            return ok
        except Exception:
            with self._ledger_ref_lock:
                self._last_ledger_flush_failed = True
            raise
        finally:
            if allow_pausing:
                self._allow_pausing_flush_local.active = prev_allow

    def upload_read(self):
        """Standalone transfers don't need account/task quiescence tracking."""
        return contextlib.nullcontext()

    def ensure_download_space(self, needed_bytes: int) -> None:
        """Production checks its data pool; standalone callers may supply their own policy."""

    def is_live(self) -> bool:
        return True

    @contextlib.contextmanager
    def open_part_writer(
        self,
        part_path: Path,
        dest_file: Path,
        *,
        save_root: Path,
        rel_posix: str,
    ) -> Iterator[BinaryIO | None]:
        if not self.is_live():
            yield None
            return
        missing_root: list[Path] = []
        curr_root = save_root
        while not curr_root.exists() and not curr_root.is_symlink():
            missing_root.append(curr_root)
            if curr_root.parent == curr_root:
                break
            curr_root = curr_root.parent
        for new_dir in reversed(missing_root):
            new_dir.mkdir(mode=0o755, exist_ok=True)
            try:
                os.chmod(new_dir, 0o755)
            except OSError:
                pass
        from .files import _prepare_safe_dest_path
        _prepare_safe_dest_path(save_root, rel_posix, create_dirs=True)
        if part_path.is_symlink():
            raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件包含非法符号链接")
        open_flags = (
            os.O_RDWR
            | os.O_CREAT
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(part_path, open_flags, 0o600)
        try:
            st_fd = os.fstat(fd)
            if not stat.S_ISREG(st_fd.st_mode):
                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "断点分片文件必须为常规文件")
            if hasattr(os, "fchmod") and stat.S_IMODE(st_fd.st_mode) != 0o600:
                os.fchmod(fd, 0o600)
            pfh = os.fdopen(fd, "r+b")
        except Exception:
            os.close(fd)
            raise
        with pfh:
            yield pfh

    def verify_and_commit_part(
        self,
        part_path: Path,
        dest_file: Path,
        *,
        expected_size: int,
        expected_sha1_lower: str,
    ) -> bool:
        if not self.is_live():
            return False
        with _open_regular_file_rb(part_path) as part:
            verified = _verify_part(part, expected_size, expected_sha1_lower, self.is_live)
            if verified is None or not self.is_live():
                return False
            _publish_download(part, part_path, dest_file, verified, None)
            return True

    def read_upload_state(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> dict[str, Any] | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        sess_file = upload_state_factory(session_key)
        loaded = _read_bounded_private_json(sess_file, default=None, max_bytes=self.max_state_bytes)
        return loaded if isinstance(loaded, dict) else None

    def save_upload_state(
        self,
        session_key: str,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> bool:
        if not self.is_live():
            return False
        encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
        if upload_state_factory is not None:
            sess_file = upload_state_factory(session_key)
            atomic_write_private_bytes(sess_file, encoded, mode=0o600)
        return True

    def read_upload_state_bytes(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> bytes | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        sess_file = upload_state_factory(session_key)
        if not sess_file.exists() and not sess_file.is_symlink():
            return None
        return read_regular_file_bytes(sess_file, max_bytes=self.max_state_bytes)

    def get_upload_state_size(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> int:
        if not self.is_live() or upload_state_factory is None:
            return 0
        sess_file = upload_state_factory(session_key)
        try:
            st = os.lstat(sess_file)
            return int(st.st_size) if stat.S_ISREG(st.st_mode) else 0
        except FileNotFoundError:
            return 0

    def append_upload_state_bytes(
        self,
        session_key: str,
        data: bytes,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> int | None:
        if not self.is_live():
            return None
        if len(data) > self.max_state_bytes:
            raise SecurityBoundaryError(
                "FILE_TOO_LARGE",
                "云同步状态元数据序列化体积超出安全读写上限",
                int(HTTPStatus.BAD_REQUEST),
            )
        if upload_state_factory is None:
            return len(data)
        sess_file = upload_state_factory(session_key)
        return _append_bounded_private_bytes(sess_file, data, max_bytes=self.max_state_bytes, mode=0o600)

    def clear_upload_state(
        self,
        session_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None,
    ) -> None:
        if not self.is_live() or upload_state_factory is None:
            return
        sess_file = upload_state_factory(session_key)
        sess_file.unlink(missing_ok=True)

    def read_transfer_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, Any]:
        header = self.read_upload_state("__transfer_ledger__", upload_state_factory=upload_state_factory)
        journal_raw = self.read_upload_state_bytes(
            TRANSFER_LEDGER_JOURNAL_KEY,
            upload_state_factory=upload_state_factory,
        )
        if not isinstance(header, dict) or not header:
            if not journal_raw:
                return {}
            merged_journal_only: dict[str, dict[str, Any]] = {}
            _replay_transfer_ledger_journal(journal_raw, merged_journal_only)
            if not merged_journal_only:
                return {}
            return {
                "version": 2,
                "direction": "",
                "completedFiles": merged_journal_only,
            }
        if header.get("version") == 2 and isinstance(header.get("shards"), list):
            merged_completed: dict[str, dict[str, Any]] = {}
            for raw_idx in header.get("shards", []):
                try:
                    idx = int(raw_idx)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < TRANSFER_LEDGER_SHARD_COUNT:
                    shard_doc = self.read_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=upload_state_factory,
                    )
                    if isinstance(shard_doc, dict) and isinstance(shard_doc.get("completedFiles"), dict):
                        for k, v in shard_doc["completedFiles"].items():
                            if isinstance(k, str) and isinstance(v, dict):
                                merged_completed[k] = dict(v)
            if journal_raw:
                _replay_transfer_ledger_journal(journal_raw, merged_completed)
            out: dict[str, Any] = {
                "version": 2,
                "direction": str(header.get("direction") or ""),
                "completedFiles": merged_completed,
            }
            if "partialFiles" in header:
                out["partialFiles"] = header["partialFiles"]
            return out
        v1_out = {**header, "version": 1}
        if journal_raw:
            raw_v1_completed = header.get("completedFiles") if isinstance(header.get("completedFiles"), dict) else {}
            merged_v1: dict[str, dict[str, Any]] = {
                k: dict(v)
                for k, v in raw_v1_completed.items()
                if isinstance(k, str) and isinstance(v, dict)
            }
            _replay_transfer_ledger_journal(journal_raw, merged_v1)
            v1_out["completedFiles"] = merged_v1
        return v1_out

    def save_transfer_ledger(
        self,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        raw_completed = payload.get("completedFiles") if isinstance(payload.get("completedFiles"), dict) else {}
        buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in raw_completed.items():
            if isinstance(k, str) and isinstance(v, dict):
                buckets[_ledger_shard_index(k)][k] = dict(v)
        active_shards = [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if buckets[idx]]
        header_doc: dict[str, Any] = {
            "version": 2,
            "direction": str(payload.get("direction") or ""),
            "shards": active_shards,
        }
        if "partialFiles" in payload:
            header_doc["partialFiles"] = payload["partialFiles"]

        # Pre-validate all shard & header payloads against `self.max_state_bytes` before writing any file
        for idx in active_shards:
            _encode_bounded_private_json({"completedFiles": buckets[idx]}, max_bytes=self.max_state_bytes)
        _encode_bounded_private_json(header_doc, max_bytes=self.max_state_bytes)

        for idx in active_shards:
            if not self.save_upload_state(
                _ledger_shard_key(idx),
                {"completedFiles": buckets[idx]},
                upload_state_factory=upload_state_factory,
            ):
                return False
        if not self.save_upload_state(
            "__transfer_ledger__",
            header_doc,
            upload_state_factory=upload_state_factory,
        ):
            return False
        active_set = set(active_shards)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            if idx not in active_set:
                self.clear_upload_state(_ledger_shard_key(idx), upload_state_factory=upload_state_factory)
        self.clear_upload_state(TRANSFER_LEDGER_JOURNAL_KEY, upload_state_factory=upload_state_factory)
        return True

    def clear_transfer_ledger(
        self,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        self.clear_upload_state("__transfer_ledger__", upload_state_factory=upload_state_factory)
        self.clear_upload_state(TRANSFER_LEDGER_JOURNAL_KEY, upload_state_factory=upload_state_factory)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            self.clear_upload_state(_ledger_shard_key(idx), upload_state_factory=upload_state_factory)

    def _read_manifest_doc(
        self,
        manifest_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, Any] | None:
        if not self.is_live() or upload_state_factory is None:
            return None
        probe = upload_state_factory("__manifest_probe__")
        m_file = probe.parent / ".committed_manifests" / f"{manifest_key}.manifest.json"
        loaded = _read_bounded_private_json(m_file, default=None, max_bytes=self.max_state_bytes)
        return loaded if isinstance(loaded, dict) else None

    def _save_manifest_doc(
        self,
        manifest_key: str,
        payload: dict[str, Any],
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        if not self.is_live():
            return False
        encoded = _encode_bounded_private_json(payload, max_bytes=self.max_state_bytes)
        if upload_state_factory is not None:
            probe = upload_state_factory("__manifest_probe__")
            m_dir = ensure_private_dir(probe.parent / ".committed_manifests", mode=0o700)
            atomic_write_private_bytes(m_dir / f"{manifest_key}.manifest.json", encoded, mode=0o600)
        return True

    def _clear_manifest_doc(
        self,
        manifest_key: str,
        *,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> None:
        if not self.is_live() or upload_state_factory is None:
            return
        probe = upload_state_factory("__manifest_probe__")
        (probe.parent / ".committed_manifests" / f"{manifest_key}.manifest.json").unlink(missing_ok=True)

    def _find_legacy_manifest_scopes(
        self,
        *,
        norm_cloud: str,
        target_root_id: str,
        exclude_scope: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> list[tuple[str, dict[str, Any]]]:
        if not self.is_live() or upload_state_factory is None or not target_root_id:
            return []
        probe = upload_state_factory("__manifest_probe__")
        m_dir = probe.parent / ".committed_manifests"
        if m_dir.is_symlink() or not m_dir.is_dir():
            return []
        matches: list[tuple[str, dict[str, Any]]] = []
        for header_path in sorted(m_dir.glob("*-header.manifest.json")):
            stem = header_path.name
            if not stem.endswith("-header.manifest.json"):
                continue
            scope = stem.removesuffix("-header.manifest.json")
            if not re.fullmatch(r"[0-9a-f]{16}", scope) or scope == exclude_scope:
                continue
            doc = self._read_manifest_doc(f"{scope}-header", upload_state_factory=upload_state_factory)
            if (
                isinstance(doc, dict)
                and doc.get("cloudPath") == norm_cloud
                and doc.get("targetRootId") == target_root_id
            ):
                matches.append((scope, doc))
        return matches

    def read_committed_upload_manifest(
        self,
        *,
        cloud_path: str,
        target_root_id: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> dict[str, dict[str, Any]]:
        norm_cloud = (cloud_path or "/").rstrip("/") or "/"
        scope_digest = hashlib.sha256(norm_cloud.encode("utf-8")).hexdigest()[:16]
        active_scope = scope_digest
        header = self._read_manifest_doc(f"{scope_digest}-header", upload_state_factory=upload_state_factory)
        if (
            not isinstance(header, dict)
            or header.get("cloudPath") != norm_cloud
            or not target_root_id
            or header.get("targetRootId") != target_root_id
        ):
            legacy = self._find_legacy_manifest_scopes(
                norm_cloud=norm_cloud,
                target_root_id=target_root_id,
                exclude_scope=scope_digest,
                upload_state_factory=upload_state_factory,
            )
            if not legacy:
                return {}
            active_scope, header = legacy[0]
        merged: dict[str, dict[str, Any]] = {}
        for raw_idx in header.get("shards") or []:
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if 0 <= idx < TRANSFER_LEDGER_SHARD_COUNT:
                shard_doc = self._read_manifest_doc(
                    f"{active_scope}-s{idx:02x}",
                    upload_state_factory=upload_state_factory,
                )
                if isinstance(shard_doc, dict) and isinstance(shard_doc.get("completedFiles"), dict):
                    for k, v in shard_doc["completedFiles"].items():
                        if isinstance(k, str) and isinstance(v, dict):
                            merged[k] = dict(v)
        return merged

    def save_committed_upload_manifest(
        self,
        completed_files: dict[str, dict[str, Any]],
        *,
        cloud_path: str,
        target_root_id: str,
        upload_state_factory: Callable[[str], Path] | None = None,
    ) -> bool:
        norm_cloud = (cloud_path or "/").rstrip("/") or "/"
        scope_digest = hashlib.sha256(norm_cloud.encode("utf-8")).hexdigest()[:16]
        buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in (completed_files or {}).items():
            if isinstance(k, str) and isinstance(v, dict):
                buckets[_ledger_shard_index(k)][k] = dict(v)
        active_shards = [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if buckets[idx]]
        header_doc: dict[str, Any] = {
            "version": 2,
            "cloudPath": norm_cloud,
            "targetRootId": target_root_id,
            "shards": active_shards,
        }
        for idx in active_shards:
            _encode_bounded_private_json({"completedFiles": buckets[idx]}, max_bytes=self.max_state_bytes)
        _encode_bounded_private_json(header_doc, max_bytes=self.max_state_bytes)
        for idx in active_shards:
            if not self._save_manifest_doc(
                f"{scope_digest}-s{idx:02x}",
                {"completedFiles": buckets[idx]},
                upload_state_factory=upload_state_factory,
            ):
                return False
        if not self._save_manifest_doc(
            f"{scope_digest}-header",
            header_doc,
            upload_state_factory=upload_state_factory,
        ):
            return False
        active_set = set(active_shards)
        for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
            if idx not in active_set:
                self._clear_manifest_doc(
                    f"{scope_digest}-s{idx:02x}",
                    upload_state_factory=upload_state_factory,
                )
        for legacy_scope, _ in self._find_legacy_manifest_scopes(
            norm_cloud=norm_cloud,
            target_root_id=target_root_id,
            exclude_scope=scope_digest,
            upload_state_factory=upload_state_factory,
        ):
            self._clear_manifest_doc(f"{legacy_scope}-header", upload_state_factory=upload_state_factory)
            for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
                self._clear_manifest_doc(f"{legacy_scope}-s{idx:02x}", upload_state_factory=upload_state_factory)
        return True
