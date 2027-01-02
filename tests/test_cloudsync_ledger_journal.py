"""R5 CloudSync tests: incremental transfer ledger journal replay, compaction, crash safety, and pause checkpoints."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest import mock
from unittest.mock import patch

from hub.deploy import _deploy_lock
from hub.security import SecurityBoundaryError, atomic_write_private_bytes
from shared.plugin_families.cloudsync import (
    backend_transfer as cs_backend_transfer,
    CloudProviderError,
    CloudSyncBackend,
    RealHttpCloudProviderGateway,
    TransferIoGuard,
    backend_core as cs_backend_core,
    backend_history as cs_backend_history,
    bidirectional as cs_bidirectional,
    http_server as cs_http_server,
    io_guard as cs_io_guard,
    ledger as cs_ledger,
    private_io as cs_private_io,
    transfer_fs as cs_transfer_fs,
    transfer_http as cs_transfer_http,
    run_cloudsync_cli,
)
from shared.plugin_families.cloudsync.filters import _parse_provider_int, normalize_cloud_remote_path
from shared.plugin_families.cloudsync.transfer_http import (
    _HttpHttpsOnlyRedirectHandler,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    CloudSyncHTTPServer,
    AliyunDriveOpenTransferAdapter,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _build_oss_v1_url_and_headers,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    xmhub_115sync_adapter,
    xmhub_115sync_upload,
    xmhub_alipan_adapter,
    xmhub_alipan_upload,
)


class CloudSyncLedgerJournalTest(unittest.TestCase):
    def test_save_upload_state_single_pass_json_and_no_per_file_shard_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()

            # Regression: save_upload_state must encode JSON exactly once per call
            real_dumps = json.dumps
            dumps_calls = 0

            def counting_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            with mock.patch.object(cs_private_io.json, "dumps", side_effect=counting_dumps):
                self.assertTrue(guard.save_upload_state("single-pass", {"a": 1, "b": "ok"}, upload_state_factory=fac))
            self.assertEqual(dumps_calls, 1)

            # Regression: record_completed must not rewrite shard files or deepcopy partial_files per file
            led_dir = root / "no-rewrite"
            led_dir.mkdir()
            lfac = lambda k: led_dir / f"{k}.upload-session.json"
            completed: dict[str, dict[str, Any]] = {}
            partials: dict[str, dict[str, Any]] = {"in-flight.bin": {"fileId": "f0", "size": 128, "sha1": "0" * 40}}
            ledger = cs_ledger._ShardedTransferLedger(
                direction="download",
                guard=guard,
                upload_state_factory=lfac,
                completed_files=completed,
                partial_files=partials,
            )
            shard_saves = 0
            real_save = guard.save_upload_state

            def spy_save(session_key: str, payload: dict[str, Any], *, upload_state_factory: Any) -> bool:
                nonlocal shard_saves
                if session_key.startswith("__transfer_ledger_s"):
                    shard_saves += 1
                return real_save(session_key, payload, upload_state_factory=upload_state_factory)

            deepcopy_calls = 0
            real_deepcopy = copy.deepcopy

            def spy_deepcopy(obj: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal deepcopy_calls
                deepcopy_calls += 1
                return real_deepcopy(obj, *args, **kwargs)

            with (
                mock.patch.object(guard, "save_upload_state", side_effect=spy_save),
                mock.patch.object(copy, "deepcopy", side_effect=spy_deepcopy),
            ):
                for i in range(200):
                    self.assertTrue(
                        ledger.record_completed(
                            f"dir/file_{i:04d}.jpg",
                            {"size": 1024, "sha1": "A" * 40},
                        )
                    )
                self.assertTrue(ledger.flush())

            self.assertEqual(shard_saves, 0, "record_completed must buffer and journal instead of rewriting shards per file")
            self.assertEqual(deepcopy_calls, 0, "record_completed must not call copy.deepcopy(partial_files) per file")
            replayed = guard.read_transfer_ledger(upload_state_factory=lfac)
            self.assertEqual(len(replayed["completedFiles"]), 200)
            self.assertEqual(replayed["completedFiles"]["dir/file_0199.jpg"]["size"], 1024)

    def test_ledger_journal_replay_truncated_tail_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            with self.subTest("v2_snapshot_plus_set_del_and_truncated_trailing_line"):
                v2_dir = root / "v2-replay"
                v2_dir.mkdir()
                fac = lambda k: v2_dir / f"{k}.upload-session.json"
                base = {
                    "keep.jpg": {"size": 10, "sha1": "1" * 40},
                    "remove.jpg": {"size": 20, "sha1": "2" * 40},
                    "update.jpg": {"size": 30, "sha1": "3" * 40},
                }
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "upload", "completedFiles": base, "partialFiles": []},
                        upload_state_factory=fac,
                    )
                )
                completed = {k: dict(v) for k, v in base.items()}
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                )
                self.assertTrue(ledger.remove_completed("remove.jpg"))
                self.assertTrue(ledger.record_completed("update.jpg", {"size": 35, "sha1": "4" * 40}))
                self.assertTrue(ledger.record_completed("added.jpg", {"size": 40, "sha1": "5" * 40}))
                self.assertTrue(ledger.flush())

                journal_path = fac(cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY)
                self.assertTrue(journal_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(journal_path.stat().st_mode), 0o600)

                # Simulate an unclean shutdown leaving a truncated trailing JSON line
                with open(journal_path, "ab") as jfh:
                    jfh.write(b'{"ops":[["set","partial_crash.jpg",{"size":99')

                loaded = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(loaded["version"], 2)
                self.assertEqual(
                    loaded["completedFiles"],
                    {
                        "keep.jpg": {"size": 10, "sha1": "1" * 40},
                        "update.jpg": {"size": 35, "sha1": "4" * 40},
                        "added.jpg": {"size": 40, "sha1": "5" * 40},
                    },
                )

                # clear_transfer_ledger must remove header, journal, and all shard files
                guard.clear_transfer_ledger(upload_state_factory=fac)
                self.assertFalse(journal_path.exists())
                self.assertEqual(list(v2_dir.glob("*.upload-session.json")), [])

            with self.subTest("v1_snapshot_plus_journal_replay"):
                v1_dir = root / "v1-replay"
                v1_dir.mkdir()
                fac1 = lambda k: v1_dir / f"{k}.upload-session.json"
                v1_doc = {
                    "direction": "upload",
                    "completedFiles": {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "drop.jpg": {"size": 12, "sha1": "B" * 40},
                    },
                    "partialFiles": [],
                }
                self.assertTrue(guard.save_upload_state("__transfer_ledger__", v1_doc, upload_state_factory=fac1))
                journal_bytes = (
                    json.dumps({"op": "del", "k": "drop.jpg"}) + "\n"
                    + json.dumps({"op": "set", "k": "new.jpg", "v": {"size": 13, "sha1": "C" * 40}}) + "\n"
                ).encode("utf-8")
                self.assertIsNotNone(
                    guard.append_upload_state_bytes(
                        cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY,
                        journal_bytes,
                        upload_state_factory=fac1,
                    )
                )
                loaded_v1 = guard.read_transfer_ledger(upload_state_factory=fac1)
                self.assertEqual(loaded_v1["version"], 1)
                self.assertEqual(
                    loaded_v1["completedFiles"],
                    {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "new.jpg": {"size": 13, "sha1": "C" * 40},
                    },
                )

    def test_ledger_journal_compaction_crash_safety_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            with self.subTest("compaction_bounds_journal_and_survives_crash_before_truncation"):
                c_dir = root / "compact-crash"
                c_dir.mkdir()
                fac = lambda k: c_dir / f"{k}.upload-session.json"
                guard = TransferIoGuard()
                completed: dict[str, dict[str, Any]] = {}
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                journal_path = fac(cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY)

                # Record 20 entries: flushed to journal (2 batches), not yet compacted
                for i in range(20):
                    self.assertTrue(ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40}))
                self.assertTrue(journal_path.is_file())
                self.assertLess(journal_path.stat().st_size, 64 * 1024)

                # Simulate crash right before journal truncation during compaction
                real_clear = guard.clear_upload_state
                cleared_journal = False

                def crash_on_journal_clear(session_key: str, *, upload_state_factory: Any) -> None:
                    nonlocal cleared_journal
                    if session_key == cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY:
                        cleared_journal = True
                        raise OSError("simulated power loss before journal truncation")
                    real_clear(session_key, upload_state_factory=upload_state_factory)

                with mock.patch.object(guard, "clear_upload_state", side_effect=crash_on_journal_clear):
                    with self.assertRaises(OSError):
                        for i in range(20, 30):
                            ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40})
                self.assertTrue(cleared_journal)
                # Both updated shards and un-truncated journal exist on disk; replay must preserve all 30 entries
                self.assertTrue(journal_path.is_file())
                recovered = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(len(recovered["completedFiles"]), 30)
                for i in range(30):
                    self.assertEqual(recovered["completedFiles"][f"f_{i:03d}.bin"]["size"], 100 + i)

                # Resume from recovered state and finish compaction cleanly
                resumed = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=dict(recovered["completedFiles"]),
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                self.assertTrue(resumed.compact())
                self.assertFalse(journal_path.exists())
                after_compact = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(after_compact["completedFiles"], recovered["completedFiles"])

            with self.subTest("enforces_max_state_bytes_file_too_large"):
                cap_dir = root / "cap-dir"
                cap_dir.mkdir()
                sfac = lambda k: cap_dir / f"{k}.json"
                small_guard = TransferIoGuard(max_state_bytes=4096)
                with self.assertRaises(SecurityBoundaryError) as ctx_big:
                    small_guard.append_upload_state_bytes(
                        cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY,
                        b"x" * 4097,
                        upload_state_factory=sfac,
                    )
                self.assertEqual(ctx_big.exception.code, "FILE_TOO_LARGE")

    def test_ledger_journal_10k_benchmark_write_reduction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()
            completed: dict[str, dict[str, Any]] = {}
            ledger = cs_ledger._ShardedTransferLedger(
                direction="upload",
                guard=guard,
                upload_state_factory=fac,
                completed_files=completed,
                partial_files=set(),
            )

            total_written_bytes = 0
            real_atomic_write = cs_private_io.atomic_write_private_bytes
            real_append = cs_private_io._append_bounded_private_bytes
            real_dumps = json.dumps
            dumps_calls = 0

            def spy_atomic_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                real_atomic_write(path, payload, mode=mode)

            def spy_append(path: Path, payload: bytes, *, max_bytes: int, mode: int = 0o600) -> int:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                return real_append(path, payload, max_bytes=max_bytes, mode=mode)

            def spy_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            n_files = 10_000
            sha1_val = "E" * 40
            # Compute baseline quadratic write volume (rewriting the full shard JSON on every file)
            shard_counts = [0] * cs_io_guard.TRANSFER_LEDGER_SHARD_COUNT
            baseline_quadratic_bytes = 0
            sample_entry_bytes = len(
                json.dumps(
                    {"DCIM/2026-12/Album_000/IMG_000000.JPG": {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"}},
                    separators=(",", ":"),
                ).encode("utf-8")
            )

            with (
                mock.patch.object(cs_private_io, "atomic_write_private_bytes", side_effect=spy_atomic_write),
                mock.patch.object(cs_io_guard, "_append_bounded_private_bytes", side_effect=spy_append),
                mock.patch.object(cs_private_io.json, "dumps", side_effect=spy_dumps),
            ):
                for i in range(n_files):
                    rel = f"DCIM/2026-12/Album_{i // 100:03d}/IMG_{i:06d}.JPG"
                    s_idx = cs_io_guard._ledger_shard_index(rel)
                    shard_counts[s_idx] += 1
                    baseline_quadratic_bytes += shard_counts[s_idx] * sample_entry_bytes
                    self.assertTrue(
                        ledger.record_completed(
                            rel,
                            {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"},
                        )
                    )
                self.assertTrue(ledger.flush())

            reduction_ratio = 1.0 - (total_written_bytes / max(1, baseline_quadratic_bytes))
            self.assertGreater(
                reduction_ratio,
                0.90,
                f"Expected >90% disk write reduction, got {reduction_ratio:.2%} ({total_written_bytes} vs {baseline_quadratic_bytes})",
            )
            # Linear batch writes: ~157 journal batches + a few compactions << 2 * n_files (20,000)
            self.assertLess(dumps_calls, n_files // 10, f"Expected linear batch json.dumps calls, got {dumps_calls}")

            replayed = guard.read_transfer_ledger(upload_state_factory=fac)
            self.assertEqual(len(replayed["completedFiles"]), n_files)
            self.assertEqual(replayed["completedFiles"]["DCIM/2026-12/Album_099/IMG_009999.JPG"]["size"], 4096)

    def test_ledger_journal_truncated_tail_recover_append_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            for variant_name, broken_tail in (
                ("truncated_tail_without_newline", b'{"ops":[["set","partial_crash.bin",{"size":99'),
                ("truncated_tail_with_newline", b'{"ops":[["set","partial_crash.bin",{"size":99\n'),
            ):
                with self.subTest(variant_name):
                    vdir = root / variant_name
                    vdir.mkdir()
                    fac = lambda k, d=vdir: d / f"{k}.upload-session.json"

                    # Step 1: Write A and flush to journal
                    ledger1 = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files={},
                        partial_files=set(),
                    )
                    self.assertTrue(ledger1.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                    self.assertTrue(ledger1.flush())

                    journal_path = fac(cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY)
                    self.assertTrue(journal_path.is_file())
                    with open(journal_path, "ab") as jfh:
                        jfh.write(broken_tail)

                    # Step 2: Restart #1 recovers A safely despite truncated trailing line
                    recovered_1 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(list(recovered_1["completedFiles"].keys()), ["a.bin"])
                    self.assertEqual(recovered_1["completedFiles"]["a.bin"]["size"], 1)

                    # Step 3: Append B and flush after recovery
                    ledger2 = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files=dict(recovered_1["completedFiles"]),
                        partial_files=set(),
                    )
                    self.assertTrue(ledger2.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                    self.assertTrue(ledger2.flush())

                    # Step 4: Restart #2 must succeed and return both A and B (no CORRUPTED_STATE_JSON)
                    recovered_2 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(
                        recovered_2["completedFiles"],
                        {
                            "a.bin": {"size": 1, "sha1": "1" * 40},
                            "b.bin": {"size": 2, "sha1": "2" * 40},
                        },
                    )

            with self.subTest("middle_record_corruption_still_rejected"):
                mdir = root / "corrupt-middle"
                mdir.mkdir()
                mfac = lambda k: mdir / f"{k}.upload-session.json"
                jpath = mfac(cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY)
                jpath.write_bytes(
                    b'{"ops":[["set","a.bin",{"size":1}]]}\n'
                    b'{"ops":[["set","corrupted_middle\n'
                    b'{"ops":[["set","c.bin",{"size":3}]]}\n'
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_mid:
                    guard.read_transfer_ledger(upload_state_factory=mfac)
                self.assertEqual(ctx_mid.exception.code, "CORRUPTED_STATE_JSON")

    def test_manual_pause_checkpoint_never_leads_persisted_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool"
            data_root = pool_mount / "u10001" / "data" / "sync-src"
            data_root.mkdir(parents=True)
            (data_root / "a.bin").write_bytes(b"a")
            (data_root / "b.bin").write_bytes(b"b")

            def _read_task_ledger(backend: CloudSyncBackend, account_id: str, task_id: str) -> dict[str, Any]:
                acct_slug = backend._account_storage_slug(account_id)
                partials_dir = backend.state_dir / "accounts" / acct_slug / "partials"
                fac = lambda k: partials_dir / f"{task_id}-{k}.upload-session.json"
                return TransferIoGuard().read_transfer_ledger(upload_state_factory=fac)

            tc = self

            with self.subTest("coordinated_pause_flushes_pending_batch_b_before_fencing"):
                st_dir = root / "pause-ok-state"
                b_reported = threading.Event()
                release_worker = threading.Event()

                class CoordinatedPauseGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_ledger._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with guard.bind_transfer_ledger(ledger):
                            # Complete A, flush A, report 1 byte
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            # Complete B (buffered in memory, not yet flushed) and advance progress to 2 bytes
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            b_reported.set()
                            release_worker.wait(timeout=3.0)
                        return {"aborted": True, "offsetBytes": 2}

                gw = CoordinatedPauseGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-pause-ok")
                    created = backend.create_task(
                        name="PauseSyncOK",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(b_reported.wait(timeout=3.0))
                    paused = backend.mutate_task(task_id=tid, action="pause")
                    release_worker.set()

                    self.assertEqual(paused["task"]["status"], "paused")
                    self.assertEqual(paused["task"]["lastRunText"], "已手动暂停 · 断点已保存")
                    self.assertEqual(paused["task"]["checkpointOffsetBytes"], 2)

                    persisted_ledger = _read_task_ledger(backend, "acct-pause-ok", tid)
                    ledger_bytes = sum(int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values())
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin", "b.bin"})
                    self.assertEqual(ledger_bytes, paused["task"]["checkpointOffsetBytes"])
                finally:
                    release_worker.set()
                    backend.close()

            with self.subTest("unconfirmed_flush_failure_rolls_back_checkpoint_and_honest_status"):
                st_dir = root / "pause-fail-state"
                b_reported = threading.Event()
                release_worker = threading.Event()

                class FailFlushPauseGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_ledger._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with guard.bind_transfer_ledger(ledger):
                            # Complete A, flush A, report 1 byte (confirmed)
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            # Complete B (buffered, not flushed) and report 2 bytes (unconfirmed)
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            b_reported.set()
                            release_worker.wait(timeout=3.0)
                        return {"aborted": True, "offsetBytes": 2}

                gw = FailFlushPauseGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-pause-fail")
                    created = backend.create_task(
                        name="PauseSyncFail",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(b_reported.wait(timeout=3.0))

                    # Inject an append I/O failure during pause so B cannot be persisted to the ledger
                    with mock.patch.object(
                        cs_backend_transfer,
                        "_append_bounded_private_bytes",
                        side_effect=OSError("simulated disk full during pause"),
                    ):
                        paused = backend.mutate_task(task_id=tid, action="pause")
                    release_worker.set()

                    self.assertEqual(paused["task"]["status"], "paused")
                    self.assertEqual(paused["task"]["checkpointOffsetBytes"], 1)
                    self.assertNotIn("断点已保存", paused["task"]["lastRunText"])

                    persisted_ledger = _read_task_ledger(backend, "acct-pause-fail", tid)
                    ledger_bytes = sum(int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values())
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, paused["task"]["checkpointOffsetBytes"])
                finally:
                    release_worker.set()
                    backend.close()

    def test_ledger_journal_same_process_partial_write_enospc_retry_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()
            real_os_write = os.write

            with self.subTest("after_saved_a_partial_write_b_enospc_same_process_retry"):
                vdir = root / "partial-b"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                self.assertTrue(ledger.flush())
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                write_calls = {"n": 0}

                def _partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_private_io.os, "write", side_effect=_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertFalse(ledger._journal_tail_verified)

                # Same-process retry after space recovers must inspect disk tail and compact cleanly
                self.assertTrue(ledger.flush())

                # Reopening the ledger must succeed with both A and B (no CORRUPTED_STATE_JSON)
                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {
                        "a.bin": {"size": 1, "sha1": "1" * 40},
                        "b.bin": {"size": 2, "sha1": "2" * 40},
                    },
                )

            with self.subTest("first_write_partial_enospc_with_zero_cached_bytes"):
                vdir = root / "partial-first"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_ledger._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                # Persist v2 header first so the os.write patch targets the very first journal append
                self.assertTrue(ledger._ensure_header_persisted_locked())
                write_calls = {"n": 0}

                def _first_partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_private_io.os, "write", side_effect=_first_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertFalse(ledger._journal_tail_verified)
                self.assertEqual(fac(cs_io_guard.TRANSFER_LEDGER_JOURNAL_KEY).stat().st_size, 8)

                # Same-process retry must NOT rely on cached _journal_bytes > 0; must read actual file and recover
                self.assertTrue(ledger.flush())

                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {"a.bin": {"size": 1, "sha1": "1" * 40}},
                )
