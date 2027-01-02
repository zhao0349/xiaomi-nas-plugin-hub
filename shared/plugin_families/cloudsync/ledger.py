"""Sharded incremental transfer ledger with journaled append and compaction."""

from __future__ import annotations

import copy
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .io_guard import TransferIoGuard
from .private_io import (
    _encode_bounded_private_json,
    _journal_has_truncated_tail,
    _ledger_shard_index,
    _ledger_shard_key,
)
from .security_bridge import (
    TRANSFER_LEDGER_COMPACT_MAX_BYTES,
    PROGRESS_PERSIST_INTERVAL_BYTES,
    TRANSFER_LEDGER_COMPACT_MAX_ENTRIES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES,
    TRANSFER_LEDGER_JOURNAL_FLUSH_SEC,
    TRANSFER_LEDGER_JOURNAL_KEY,
    TRANSFER_LEDGER_SHARD_COUNT,
)

class _ShardedTransferLedger:
    """Hash-sharded transfer ledger with batched append-only journal and periodic shard compaction."""

    def __init__(
        self,
        *,
        direction: str,
        guard: TransferIoGuard,
        upload_state_factory: Callable[[str], Path] | None,
        completed_files: dict[str, dict[str, Any]],
        partial_files: Any,
        journal_flush_entries: int = TRANSFER_LEDGER_JOURNAL_FLUSH_ENTRIES,
        journal_flush_bytes: int = TRANSFER_LEDGER_JOURNAL_FLUSH_BYTES,
        journal_flush_sec: float = TRANSFER_LEDGER_JOURNAL_FLUSH_SEC,
        compact_max_bytes: int = TRANSFER_LEDGER_COMPACT_MAX_BYTES,
        compact_max_entries: int = TRANSFER_LEDGER_COMPACT_MAX_ENTRIES,
    ) -> None:
        self.direction = direction
        self.guard = guard
        self.upload_state_factory = upload_state_factory
        self.completed_files = completed_files
        self.partial_files = partial_files
        self.journal_flush_entries = max(1, int(journal_flush_entries))
        self.journal_flush_bytes = max(256, int(journal_flush_bytes))
        self.journal_flush_sec = max(0.0, float(journal_flush_sec))
        self.compact_max_bytes = max(1024, int(compact_max_bytes))
        self.compact_max_entries = max(1, int(compact_max_entries))
        self._lock = threading.RLock()
        self._buckets: list[dict[str, dict[str, Any]]] = [{} for _ in range(TRANSFER_LEDGER_SHARD_COUNT)]
        for k, v in completed_files.items():
            self._buckets[_ledger_shard_index(k)][k] = v
        self._persisted_shards: list[int] = self._active_shards()
        self._persisted_header_written: bool = False
        self._persisted_partials_snapshot: Any = None
        self._pending_ops: list[list[Any]] = []
        self._pending_bytes: int = 0
        self._pending_transferred_bytes: int = 0
        self._last_flush_mono: float = time.monotonic()
        self._dirty_shards: set[int] = set()
        initial_journal_bytes = self.guard.get_upload_state_size(
            TRANSFER_LEDGER_JOURNAL_KEY,
            upload_state_factory=self.upload_state_factory,
        )
        self._journal_bytes: int = initial_journal_bytes
        self._journal_entries: int = 0
        self._journal_tail_verified: bool = initial_journal_bytes == 0
        if initial_journal_bytes > 0:
            # Existing uncompacted journal on disk may hold deltas for any shard.
            self._dirty_shards.update(range(TRANSFER_LEDGER_SHARD_COUNT))

    def _active_shards(self) -> list[int]:
        return [idx for idx in range(TRANSFER_LEDGER_SHARD_COUNT) if self._buckets[idx]]

    def _effective_compact_bytes(self) -> int:
        return min(self.compact_max_bytes, max(512, self.guard.max_state_bytes // 2))

    def _snapshot_partials(self) -> Any:
        if isinstance(self.partial_files, set):
            return sorted(self.partial_files)
        if isinstance(self.partial_files, dict):
            return {
                k: (dict(v) if isinstance(v, dict) else copy.deepcopy(v))
                for k, v in self.partial_files.items()
            }
        if isinstance(self.partial_files, list):
            return list(self.partial_files)
        return copy.deepcopy(self.partial_files)

    def _partial_files_changed(self) -> bool:
        if not self._persisted_header_written:
            return True
        snap = self._persisted_partials_snapshot
        pf = self.partial_files
        if isinstance(pf, set):
            if not isinstance(snap, list) or len(pf) != len(snap):
                return True
            return sorted(pf) != snap
        if isinstance(pf, dict):
            if not isinstance(snap, dict) or len(pf) != len(snap):
                return True
            if not pf:
                return False
            return pf != snap
        return pf != snap

    def _header_doc(self, *, shards: list[int] | None = None, partial_snapshot: Any = None) -> dict[str, Any]:
        resolved_partials = (
            self._snapshot_partials()
            if partial_snapshot is None
            else partial_snapshot
        )
        return {
            "version": 2,
            "direction": self.direction,
            "shards": list(self._persisted_shards if shards is None else shards),
            "partialFiles": resolved_partials,
        }

    def has_pending_changes(self) -> bool:
        with self._lock:
            return bool(self._pending_ops)

    @staticmethod
    def _estimate_op_bytes(rel_posix: str, record: dict[str, Any] | None = None) -> int:
        # Lightweight O(1) estimate avoiding per-file json.dumps while keeping byte-interval flushing accurate.
        est = len(rel_posix.encode("utf-8")) + 24
        if record is not None:
            est += len(record) * 28
            for v in record.values():
                if isinstance(v, str):
                    est += len(v)
                elif isinstance(v, list):
                    est += len(v) * 16
        return est

    def _should_auto_flush_locked(self, now_mono: float) -> bool:
        if not self._pending_ops:
            return False
        return (
            len(self._pending_ops) >= self.journal_flush_entries
            or self._pending_bytes >= self.journal_flush_bytes
            or self._pending_transferred_bytes >= PROGRESS_PERSIST_INTERVAL_BYTES
            or (now_mono - self._last_flush_mono) >= self.journal_flush_sec
        )

    def _ensure_header_persisted_locked(self) -> bool:
        if self._persisted_header_written:
            return True
        snap = self._snapshot_partials()
        hdr = self._header_doc(shards=self._persisted_shards, partial_snapshot=snap)
        if not self.guard.save_upload_state(
            "__transfer_ledger__",
            hdr,
            upload_state_factory=self.upload_state_factory,
        ):
            return False
        self._persisted_header_written = True
        self._persisted_partials_snapshot = snap
        return True

    def flush_all(self) -> bool:
        with self._lock:
            active = self._active_shards()
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=active, partial_snapshot=snap)
            for idx in active:
                _encode_bounded_private_json({"completedFiles": self._buckets[idx]}, max_bytes=self.guard.max_state_bytes)
            _encode_bounded_private_json(hdr, max_bytes=self.guard.max_state_bytes)
            for idx in active:
                if not self.guard.save_upload_state(
                    _ledger_shard_key(idx),
                    {"completedFiles": self._buckets[idx]},
                    upload_state_factory=self.upload_state_factory,
                ):
                    return False
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_shards = active
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            active_set = set(active)
            for idx in range(TRANSFER_LEDGER_SHARD_COUNT):
                if idx not in active_set:
                    self.guard.clear_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=self.upload_state_factory,
                    )
            self.guard.clear_upload_state(
                TRANSFER_LEDGER_JOURNAL_KEY,
                upload_state_factory=self.upload_state_factory,
            )
            self._pending_ops.clear()
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._dirty_shards.clear()
            self._journal_bytes = 0
            self._journal_entries = 0
            self._journal_tail_verified = True
            self._last_flush_mono = time.monotonic()
            return True

    def compact(self) -> bool:
        """Compact dirty shards into v2 snapshot files and header before clearing the journal."""
        with self._lock:
            dirty = sorted(self._dirty_shards)
            active = self._active_shards()
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=active, partial_snapshot=snap)
            # Pre-validate all dirty non-empty shards and header before modifying disk.
            for idx in dirty:
                if self._buckets[idx]:
                    _encode_bounded_private_json(
                        {"completedFiles": self._buckets[idx]},
                        max_bytes=self.guard.max_state_bytes,
                    )
            _encode_bounded_private_json(hdr, max_bytes=self.guard.max_state_bytes)

            # 1. Write all dirty non-empty shards first.
            for idx in dirty:
                if self._buckets[idx]:
                    if not self.guard.save_upload_state(
                        _ledger_shard_key(idx),
                        {"completedFiles": self._buckets[idx]},
                        upload_state_factory=self.upload_state_factory,
                    ):
                        return False
            # 2. Write v2 header referencing all active shards.
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_shards = active
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            # 3. Clear any dirty shards that became empty.
            for idx in dirty:
                if not self._buckets[idx]:
                    self.guard.clear_upload_state(
                        _ledger_shard_key(idx),
                        upload_state_factory=self.upload_state_factory,
                    )
            # 4. Only after shards and header are safely persisted, clear/truncate the journal.
            self.guard.clear_upload_state(
                TRANSFER_LEDGER_JOURNAL_KEY,
                upload_state_factory=self.upload_state_factory,
            )
            self._pending_ops.clear()
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._dirty_shards.clear()
            self._journal_bytes = 0
            self._journal_entries = 0
            self._journal_tail_verified = True
            self._last_flush_mono = time.monotonic()
            return True

    def flush(self) -> bool:
        """Flush buffered delta entries to the append-only journal and compact when bounded threshold is reached."""
        with self._lock:
            if not self._pending_ops:
                return True
            if not self._ensure_header_persisted_locked():
                return False
            if not self._journal_tail_verified:
                existing_raw = self.guard.read_upload_state_bytes(
                    TRANSFER_LEDGER_JOURNAL_KEY,
                    upload_state_factory=self.upload_state_factory,
                )
                if existing_raw is None:
                    if not self.guard.is_ledger_flush_live():
                        return False
                    self._journal_bytes = 0
                    self._journal_tail_verified = True
                else:
                    self._journal_bytes = len(existing_raw)
                    if _journal_has_truncated_tail(existing_raw):
                        # Compact recovered valid state + pending ops into v2 shards before removing the broken tail,
                        # so a truncated trailing record can never become an unrecoverable middle record on future appends.
                        return self.compact()
                    self._journal_tail_verified = True
            batch = self._pending_ops
            encoded_line = _encode_bounded_private_json(
                {"ops": batch},
                max_bytes=self.guard.max_state_bytes,
            )
            prefix_bytes = 1 if self._journal_bytes > 0 else 0
            if self._journal_bytes + prefix_bytes + len(encoded_line) > self.guard.max_state_bytes:
                return self.compact()
            try:
                new_size = self.guard.append_upload_state_bytes(
                    TRANSFER_LEDGER_JOURNAL_KEY,
                    encoded_line,
                    upload_state_factory=self.upload_state_factory,
                )
            except OSError:
                self._journal_tail_verified = False
                raise
            if new_size is None:
                return False
            self._journal_bytes = new_size
            self._journal_entries += len(batch)
            self._journal_tail_verified = True
            self._pending_ops = []
            self._pending_bytes = 0
            self._pending_transferred_bytes = 0
            self._last_flush_mono = time.monotonic()
            if (
                self._journal_bytes >= self._effective_compact_bytes()
                or self._journal_entries >= self.compact_max_entries
            ):
                return self.compact()
            return True

    def flush_header_if_changed(self) -> bool:
        with self._lock:
            if not self._partial_files_changed():
                return True
            snap = self._snapshot_partials()
            hdr = self._header_doc(shards=self._persisted_shards, partial_snapshot=snap)
            if not self.guard.save_upload_state(
                "__transfer_ledger__",
                hdr,
                upload_state_factory=self.upload_state_factory,
            ):
                return False
            self._persisted_header_written = True
            self._persisted_partials_snapshot = snap
            return True

    def record_completed(self, rel_posix: str, record: dict[str, Any]) -> bool:
        with self._lock:
            idx = _ledger_shard_index(rel_posix)
            self.completed_files[rel_posix] = record
            self._buckets[idx][rel_posix] = record
            self._dirty_shards.add(idx)
            self._pending_ops.append(["set", rel_posix, record])
            self._pending_bytes += self._estimate_op_bytes(rel_posix, record)
            rec_size = record.get("size")
            if isinstance(rec_size, int) and not isinstance(rec_size, bool) and rec_size > 0:
                self._pending_transferred_bytes += rec_size
            if self._should_auto_flush_locked(time.monotonic()):
                return self.flush()
            return True

    def remove_completed(self, rel_posix: str) -> bool:
        with self._lock:
            if rel_posix not in self.completed_files:
                return True
            idx = _ledger_shard_index(rel_posix)
            self.completed_files.pop(rel_posix, None)
            self._buckets[idx].pop(rel_posix, None)
            self._dirty_shards.add(idx)
            self._pending_ops.append(["del", rel_posix])
            self._pending_bytes += self._estimate_op_bytes(rel_posix)
            if self._should_auto_flush_locked(time.monotonic()):
                return self.flush()
            return True
