"""CloudSync manual pause, error pause, and close checkpoint fencing tests."""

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
from shared.plugin_families.cloudsync import (
    backend as cs_backend,
    bidirectional as cs_bidir,
    files as cs_files,
    http_server as cs_http,
    io_guard as cs_io,
    ledger as cs_ledger,
    policy as cs_policy,
    transfer_engine as cs_engine,
    transport as cs_transport,
)
from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from shared.plugin_families.cloudsync.http_server import CloudSyncHTTPServer, run_cloudsync_cli
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    CloudProviderError,
    _parse_provider_int,
    normalize_cloud_remote_path,
)
from shared.plugin_families.cloudsync.transport import (
    _HttpHttpsOnlyRedirectHandler,
    _build_oss_v1_url_and_headers,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    AliyunDriveOpenTransferAdapter,
    MemTransferIoGuard,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    make_real_gateway,
    validate_115_api_envelope,
    validate_alipan_api_payload,
)


class CloudSyncCheckpointPauseTest(unittest.TestCase):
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
                        cs_engine,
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


    def test_error_pause_checkpoint_rolls_back_on_unflushed_ledger_failure(self) -> None:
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

            def _wait_task_paused(backend: CloudSyncBackend, task_id: str, timeout: float = 3.0) -> dict[str, Any]:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    state = backend.get_status()
                    task = next((t for t in state["tasks"] if t["id"] == task_id), None)
                    if task is not None and task.get("status") == "paused":
                        return task
                    time.sleep(0.02)
                self.fail("task did not transition to paused within timeout")

            tc = self

            with self.subTest("append_failure_and_exit_flush_failure_roll_back_to_confirmed_a"):
                st_dir = root / "err-pause-fail-state"
                real_append = cs_policy._append_bounded_private_bytes
                fail_append = {"on": False}

                def _maybe_fail_append(*args: Any, **kwargs: Any) -> int:
                    if fail_append["on"]:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_append(*args, **kwargs)

                class AutoFlushFailGw(StubCloudGateway):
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
                        with mock.patch.object(
                            cs_engine,
                            "_append_bounded_private_bytes",
                            side_effect=_maybe_fail_append,
                        ):
                            with guard.bind_transfer_ledger(ledger):
                                # Complete A, flush A, report confirmed 1 byte
                                tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                                tc.assertTrue(ledger.flush())
                                tc.assertTrue(progress_cb(50, 1, False))
                                # Complete B (buffered) and advance progress to 2 bytes (unconfirmed)
                                tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                                tc.assertTrue(ledger.has_pending_changes())
                                tc.assertTrue(progress_cb(80, 2, False))
                                # Both auto-save flush and bind_transfer_ledger exit flush fail with ENOSPC
                                fail_append["on"] = True
                                ledger.flush()
                        return {"aborted": False, "offsetBytes": 2}

                gw = AutoFlushFailGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-fail")
                    created = backend.create_task(
                        name="ErrPauseFail",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 1)
                    self.assertEqual(paused_task["percent"], 50)
                    self.assertNotIn("已保存断点", paused_task["lastRunText"])
                    self.assertNotIn("断点已保存", paused_task["lastRunText"])
                    self.assertIn("No space left on device", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-fail"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 1)
                    self.assertEqual(ckpt["percent"], 50)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-fail", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, 1)
                finally:
                    backend.close()

            with self.subTest("normal_error_with_successful_exit_flush_keeps_both_at_2"):
                st_dir = root / "err-pause-ok-state"

                class NormalErrorFlushOkGw(StubCloudGateway):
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
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            raise CloudProviderError("network_unreachable", "模拟网络波动")
                        return {"aborted": False, "offsetBytes": 2}

                gw = NormalErrorFlushOkGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-ok")
                    created = backend.create_task(
                        name="ErrPauseOK",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 2)
                    self.assertEqual(paused_task["percent"], 80)
                    self.assertIn("同步中断已保存断点", paused_task["lastRunText"])
                    self.assertIn("模拟网络波动", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-ok"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 2)
                    self.assertEqual(ckpt["percent"], 80)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-ok", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin", "b.bin"})
                    self.assertEqual(ledger_bytes, 2)
                finally:
                    backend.close()

            with self.subTest("unexpected_exception_with_unflushed_ledger_rolls_back_to_1"):
                st_dir = root / "err-pause-crash-state"
                real_append = cs_policy._append_bounded_private_bytes
                fail_append = {"on": False}

                def _maybe_fail_append_crash(*args: Any, **kwargs: Any) -> int:
                    if fail_append["on"]:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_append(*args, **kwargs)

                class UnexpectedCrashFailFlushGw(StubCloudGateway):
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
                        with mock.patch.object(
                            cs_engine,
                            "_append_bounded_private_bytes",
                            side_effect=_maybe_fail_append_crash,
                        ):
                            with guard.bind_transfer_ledger(ledger):
                                tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                                tc.assertTrue(ledger.flush())
                                tc.assertTrue(progress_cb(50, 1, False))
                                tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                                tc.assertTrue(ledger.has_pending_changes())
                                tc.assertTrue(progress_cb(80, 2, False))
                                fail_append["on"] = True
                                raise RuntimeError("simulated unexpected worker error")
                        return {"aborted": False, "offsetBytes": 2}

                gw = UnexpectedCrashFailFlushGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-crash")
                    created = backend.create_task(
                        name="ErrPauseCrash",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 1)
                    self.assertEqual(paused_task["percent"], 50)
                    self.assertNotIn("已保存断点", paused_task["lastRunText"])
                    self.assertNotIn("断点已保存", paused_task["lastRunText"])
                    self.assertIn("RuntimeError", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-crash"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 1)
                    self.assertEqual(ckpt["percent"], 50)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-crash", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, 1)
                finally:
                    backend.close()


    def test_close_flushes_pending_ledger_after_stop_and_rolls_back_on_flush_failure(self):
        for scenario in ("flush_succeeds", "flush_fails_no_prior_ckpt", "flush_fails_with_confirmed_ckpt"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                pool = root / "pool"
                (pool / "u10001/data/upload").mkdir(parents=True)
                gateway = StubCloudGateway()
                args = dict(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=True,
                )
                ready = threading.Event()
                release = threading.Event()

                def execute(**kw):
                    guard, factory = kw["io_guard"], kw["upload_state_factory"]
                    ledger = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=factory,
                        completed_files={},
                        partial_files=set(),
                    )
                    with guard.bind_transfer_ledger(ledger):
                        if scenario == "flush_fails_with_confirmed_ckpt":
                            ledger.record_completed("confirmed.bin", {"size": 200})
                            self.assertTrue(ledger.flush())
                            self.assertTrue(kw["progress_callback"](20, 200, False))
                        ledger.record_completed("pending.bin", {"size": 300})
                        self.assertTrue(kw["progress_callback"](50, 500, False))
                        ready.set()
                        release.wait(timeout=5.0)
                    return {"completed": False}

                gateway.execute_resumable_sync = execute
                backend = CloudSyncBackend(**args)
                try:
                    _connect_stub(backend, gateway, account_id="demo")
                    task = backend.create_task(
                        name="Upload",
                        direction="upload",
                        schedule="manual",
                        nas_path="/nas/pool0/u10001/data/upload",
                        cloud_path="/Album",
                    )
                    tid = task["id"]
                    work = backend._account_work_dir("demo")
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(ready.wait(timeout=5.0))

                    if scenario.startswith("flush_fails"):
                        with backend._lock:
                            backend._state["accounts"]["demo"]["tokenPersistPending"] = True

                        def close_with_release():
                            with patch.object(
                                cs_engine,
                                "_append_bounded_private_bytes",
                                side_effect=OSError(errno.EIO, "synthetic shutdown flush failure"),
                            ):
                                backend.close()

                        closer = threading.Thread(target=close_with_release)
                    else:
                        closer = threading.Thread(target=backend.close)

                    closer.start()
                    deadline = time.monotonic() + 5.0
                    while not backend._stop_event.is_set() and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertTrue(backend._stop_event.is_set())
                    release.set()
                    closer.join(timeout=5.0)
                    self.assertFalse(closer.is_alive())
                finally:
                    release.set()
                    backend.close()

                def path(key):
                    return work / "partials" / f"{tid}-{key}.upload-session.json"

                persisted_ledger = TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
                with contextlib.closing(CloudSyncBackend(**{**args, "start_workers": False})) as reopened:
                    restored_task = reopened.get_status()["tasks"][0]
                    self.assertEqual(restored_task["status"], "paused")
                    if scenario == "flush_succeeds":
                        self.assertEqual(persisted_ledger["completedFiles"], {"pending.bin": {"size": 300}})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 500)
                        self.assertEqual(restored_task["percent"], 50)
                    elif scenario == "flush_fails_no_prior_ckpt":
                        self.assertEqual(persisted_ledger["completedFiles"], {})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 0)
                        self.assertEqual(restored_task["percent"], 0)
                    else:
                        self.assertEqual(persisted_ledger["completedFiles"], {"confirmed.bin": {"size": 200}})
                        self.assertEqual(restored_task["checkpointOffsetBytes"], 200)
                        self.assertEqual(restored_task["percent"], 20)


    def test_shutdown_pausing_flush_still_enforces_fencing_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            pool = root / "pool"
            (pool / "u10001/data/upload").mkdir(parents=True)
            gateway = StubCloudGateway()
            with contextlib.closing(
                CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=False,
                )
            ) as backend:
                _connect_stub(backend, gateway, account_id="demo")
                task = backend.create_task(
                    name="Upload",
                    direction="upload",
                    schedule="manual",
                    nas_path="/nas/pool0/u10001/data/upload",
                    cloud_path="/Album",
                )
                tid = task["id"]
                with backend._lock:
                    epoch = int(backend._state["sessionEpoch"])
                    acct = backend._state["accounts"]["demo"]
                    cur_task = acct["tasks"][0]
                    cur_task["status"] = "transferring"
                    run_seq = int(cur_task.get("runSeq", 0))

                    backend._stop_event.set()
                    self.assertTrue(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))

                    acct["schedulerFrozen"] = True
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))
                    acct["schedulerFrozen"] = False

                    acct["cleanupPendingArtifacts"] = True
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))
                    acct["cleanupPendingArtifacts"] = False

                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch + 1, "demo", tid, run_seq))
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq + 1))

                    backend._state["activeAccountId"] = None
                    self.assertFalse(backend._is_job_pausing_flush_allowed_locked(epoch, "demo", tid, run_seq))


    def test_close_join_timeout_persists_only_confirmed_checkpoint(self):
        for scenario in ("flush_succeeds", "no_prior_ckpt", "with_confirmed_ckpt"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                pool = root / "pool"
                (pool / "u10001/data/upload").mkdir(parents=True)
                gateway = StubCloudGateway()
                args = dict(
                    provider_id="115sync",
                    state_dir=root / "state",
                    pool_mount=pool,
                    gateway=gateway,
                    start_workers=True,
                )
                ready = threading.Event()
                release = threading.Event()

                def execute(**kw):
                    guard, factory = kw["io_guard"], kw["upload_state_factory"]
                    ledger = cs_ledger._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=factory,
                        completed_files={},
                        partial_files=set(),
                    )
                    with guard.bind_transfer_ledger(ledger):
                        if scenario in ("flush_succeeds", "with_confirmed_ckpt"):
                            ledger.record_completed("confirmed.bin", {"size": 200})
                            self.assertTrue(ledger.flush())
                            self.assertTrue(kw["progress_callback"](20, 200, False))
                        ledger.record_completed("pending.bin", {"size": 300})
                        self.assertTrue(kw["progress_callback"](50, 500, False))
                        ready.set()
                        release.wait(timeout=10.0)
                    return {"completed": False}

                gateway.execute_resumable_sync = execute
                backend = CloudSyncBackend(**args)
                try:
                    _connect_stub(backend, gateway, account_id="demo")
                    task = backend.create_task(
                        name="Upload",
                        direction="upload",
                        schedule="manual",
                        nas_path="/nas/pool0/u10001/data/upload",
                        cloud_path="/Album",
                    )
                    tid = task["id"]
                    work = backend._account_work_dir("demo")
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(ready.wait(timeout=5.0))

                    if scenario == "flush_succeeds":
                        backend.close()
                    else:
                        with backend._lock:
                            backend._state["accounts"]["demo"]["tokenPersistPending"] = True

                        with patch.object(
                            cs_engine,
                            "_append_bounded_private_bytes",
                            side_effect=OSError(errno.EIO, "synthetic shutdown flush failure"),
                        ):
                            backend.close()

                    self.assertIsNotNone(backend._worker_thread)
                    self.assertTrue(backend._worker_thread.is_alive())

                    def path(key):
                        return work / "partials" / f"{tid}-{key}.upload-session.json"

                    persisted_ledger = TransferIoGuard().read_transfer_ledger(upload_state_factory=path)
                    with contextlib.closing(CloudSyncBackend(**{**args, "start_workers": False})) as reopened:
                        restored_task = reopened.get_status()["tasks"][0]
                        self.assertEqual(restored_task["status"], "paused")
                        if scenario == "flush_succeeds":
                            self.assertEqual(
                                persisted_ledger["completedFiles"],
                                {"confirmed.bin": {"size": 200}, "pending.bin": {"size": 300}},
                            )
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 500)
                            self.assertEqual(restored_task["percent"], 50)
                        elif scenario == "no_prior_ckpt":
                            self.assertEqual(persisted_ledger["completedFiles"], {})
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 0)
                            self.assertEqual(restored_task["percent"], 0)
                        else:
                            self.assertEqual(persisted_ledger["completedFiles"], {"confirmed.bin": {"size": 200}})
                            self.assertEqual(restored_task["checkpointOffsetBytes"], 200)
                            self.assertEqual(restored_task["percent"], 20)
                finally:
                    release.set()
                    if backend._worker_thread is not None and backend._worker_thread.is_alive():
                        backend._worker_thread.join(timeout=5.0)
                    backend.close()


if __name__ == "__main__":
    unittest.main()
