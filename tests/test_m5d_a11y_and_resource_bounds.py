"""M5d extreme-scenario NAS hardware overhead & resource-bound verification tests.

Target hardware constraints (Xiaomi NAS RP05, firmware 1.0.9.464):
- CPU: 4-core ARM Cortex-A55 (shared with miot_central, Nginx, Samba, UPS daemon)
- Memory: ~3.73 GiB physical RAM with 0 swap (unbounded threads/buffers risk hard OOM)
- Built-in Flash: `/data` eMMC (must NEVER stage user upload payloads or suffer per-chunk write amplification)
- External Data Pool: `/nas/pool0/<owner>/data` (protect standby spin-down on read-only polls & keep free-space reserve)
- Network/Subprocess IO: bound concurrent `rclone` transfers, `docker pull`, and `smartctl`/`docker` single-flight
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from hub.security import (
    DataPoolSandbox,
    LanAuthManager,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
)
from hub.services.cloudsync_service import CloudSyncBackend
from hub.services.dockerctl_service import DockerCtlBackend, _default_cmd_runner
from hub.services.download_service import DownloadBackend
from hub.services.pcbackup_service import PcBackupBackend
from hub.services.webdav_service import WebdavBackend, _default_rclone_runner


def _load_devicemanager_module() -> Any:
    dm_path = (
        Path(__file__).resolve().parent.parent
        / "adapters"
        / "devicemanager"
        / "runtime"
        / "server.py"
    )
    spec = importlib.util.spec_from_file_location("m5d_dm_runtime_server", dm_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _SlowGateHandler(ZeroTrustPluginRequestHandler):
    gate_entered = threading.Event()
    release_gate = threading.Event()
    active_count = 0
    count_lock = threading.Lock()

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/hold":
            with self.count_lock:
                _SlowGateHandler.active_count += 1
                if _SlowGateHandler.active_count >= 2:
                    self.gate_entered.set()
            self.release_gate.wait(timeout=5.0)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        super().handle_api_get(base_prefix, sub_path, query)


class M5dHardwareResourceBoundsTest(unittest.TestCase):
    def test_pcbackup_stages_on_pool_never_data_flash_and_throttles_checkpoint_rewrites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_flash_state = root / "data-emmc" / "pcbackup-state"
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            fake_now = [1_700_000_000.0]

            backend = PcBackupBackend(
                state_dir=data_flash_state,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: fake_now[0],
            )
            # Staging root MUST live inside `/nas/pool0/.xiaomi-plugin-hub-staging/u10001/pcbackup`, NEVER `/data`
            self.assertTrue(
                str(backend.staging_root.resolve()).startswith(
                    str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())
                )
            )
            self.assertFalse((data_flash_state / "staging").exists())

            job = backend.create_job(
                pc_name="Workstation",
                source_path=r"D:\VideoRaw",
                nas_target_path="/nas/pool0/u10001/data/FamilyVideo",
                schedule="manual",
            )
            job_id = job["id"]

            # 64 chunks * 64 KiB = 4 MiB file
            chunk_data = b"x" * 65536
            num_chunks = 64
            file_size = len(chunk_data) * num_chunks
            h = hashlib.sha256()
            for _ in range(num_chunks):
                h.update(chunk_data)
            expected_sha = h.hexdigest()

            plan = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "clips/4k-stream.mov", "size": file_size, "sha256": expected_sha}],
            )
            sess_id = plan["sessionId"]

            flash_json_writes = [0]
            orig_write_json = PcBackupBackend._write_bounded_json

            def counted_write_json(path: Path, payload: Any) -> None:
                if str(path.resolve()).startswith(str(data_flash_state.resolve())):
                    flash_json_writes[0] += 1
                orig_write_json(path, payload)

            stream_copy_calls = [0]
            orig_stream_replace = PcBackupBackend._stream_atomic_replace

            def spy_stream_replace(*args: Any, **kwargs: Any) -> None:
                stream_copy_calls[0] += 1
                return orig_stream_replace(*args, **kwargs)

            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=counted_write_json),
                mock.patch.object(PcBackupBackend, "_stream_atomic_replace", side_effect=spy_stream_replace),
            ):
                for idx in range(num_chunks):
                    backend.upload_chunk(
                        job_id=job_id,
                        session_id=sess_id,
                        rel_path="clips/4k-stream.mov",
                        offset=idx * len(chunk_data),
                        chunk_bytes=chunk_data,
                    )
                    # Verify zero `.part` files ever exist on `/data` eMMC during upload!
                    self.assertEqual(list(data_flash_state.rglob("*.part")), [])

                # Without throttling, 64 chunks caused 128 JSON rewrites on `/data` eMMC.
                # With 16 MiB / 5s checkpoint coalescing, only first-chunk + EOF flush (<= 6 JSON writes total)!
                self.assertLessEqual(flash_json_writes[0], 6)

                tracemalloc.start()
                try:
                    cm = backend.commit_incremental_sync(job_id=job_id, session_id=sess_id)
                    _, peak_ram = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()

            self.assertTrue(cm["job"]["serverConfirmedCompleted"])
            # Same-FS O(1) `os.replace` promotes verified `.part` directly without stream-copying 4 MiB again!
            self.assertEqual(stream_copy_calls[0], 0)
            self.assertLess(peak_ram, 512 * 1024)
            final_file = pool_mount / "u10001" / "data" / "FamilyVideo" / "clips" / "4k-stream.mov"
            self.assertEqual(final_file.stat().st_size, file_size)

    def test_interrupted_same_fs_commit_is_retryable_across_transient_failure_and_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            job = backend.create_job(
                pc_name="Retry-PC",
                source_path=r"D:\Docs",
                nas_target_path="/nas/pool0/u10001/data/WorkArchive",
            )
            job_id = job["id"]
            a_bytes = b"alpha-content-for-retryable-promotion"
            b_bytes = b"bravo-content-failing-once-then-succeeding"
            plan = backend.plan_incremental_sync(
                job_id=job_id,
                files=[
                    {"relPath": "a.txt", "size": len(a_bytes), "sha256": hashlib.sha256(a_bytes).hexdigest()},
                    {"relPath": "b.txt", "size": len(b_bytes), "sha256": hashlib.sha256(b_bytes).hexdigest()},
                ],
            )
            sess_id = plan["sessionId"]
            backend.upload_chunk(job_id=job_id, session_id=sess_id, rel_path="a.txt", offset=0, chunk_bytes=a_bytes)
            backend.upload_chunk(job_id=job_id, session_id=sess_id, rel_path="b.txt", offset=0, chunk_bytes=b_bytes)

            orig_replace = os.replace
            fail_b_once = [True]

            def flaky_replace(src: Any, dst: Any) -> None:
                if fail_b_once[0] and str(dst).endswith("b.txt"):
                    fail_b_once[0] = False
                    raise OSError(errno.EIO, "transient I/O error replacing b.txt")
                orig_replace(src, dst)

            with mock.patch("hub.services.pcbackup_service.os.replace", side_effect=flaky_replace):
                with self.assertRaises(OSError):
                    backend.commit_incremental_sync(job_id=job_id, session_id=sess_id)

            # `a.txt` was already promoted to dest_file while `b.txt` remains staged;
            # reload backend from disk and retry the exact same session -> MUST succeed cleanly!
            reloaded = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            res = reloaded.commit_incremental_sync(job_id=job_id, session_id=sess_id)
            self.assertTrue(res["job"]["serverConfirmedCompleted"])
            target_dir = pool_mount / "u10001" / "data" / "WorkArchive"
            self.assertEqual((target_dir / "a.txt").read_bytes(), a_bytes)
            self.assertEqual((target_dir / "b.txt").read_bytes(), b_bytes)

    def test_checkpoint_and_pause_strictly_fsync_part_data_before_persisting_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            fake_now = [1_700_000_000.0]
            backend = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: fake_now[0],
            )
            job = backend.create_job(
                pc_name="Order-PC",
                source_path=r"D:\Media",
                nas_target_path="/nas/pool0/u10001/data/Documents",
            )
            job_id = job["id"]
            payload = b"m" * (192 * 1024)  # 192 KiB (3 * 64 KiB chunks)
            plan = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "doc.bin", "size": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}],
            )
            sess_id = plan["sessionId"]

            events: list[tuple[str, int]] = []
            orig_os_open = os.open
            orig_os_close = os.close
            orig_os_fsync = os.fsync
            orig_write_json = PcBackupBackend._write_bounded_json
            fd_to_path: dict[int, Path] = {}

            def tracked_open(path: Any, flags: int, mode: int = 0o777, **kw: Any) -> int:
                fd = orig_os_open(path, flags, mode, **kw)
                fd_to_path[fd] = Path(path)
                return fd

            def tracked_close(fd: int) -> None:
                fd_to_path.pop(fd, None)
                orig_os_close(fd)

            def tracked_fsync(fd: int) -> None:
                orig_os_fsync(fd)
                p = fd_to_path.get(fd)
                if p is not None and p.suffix == ".part":
                    events.append(("fsync_part", int(p.stat().st_size)))

            def tracked_write_json(path: Path, doc: Any) -> None:
                if path.name.endswith("-offsets.json") and isinstance(doc, dict):
                    events.append(("persist_offsets", int(doc.get("doc.bin", 0))))
                orig_write_json(path, doc)

            with (
                mock.patch("os.open", side_effect=tracked_open),
                mock.patch("os.close", side_effect=tracked_close),
                mock.patch("os.fsync", side_effect=tracked_fsync),
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=tracked_write_json),
            ):
                # 1. First 64 KiB chunk flushes checkpoint -> `.part` fsync MUST precede `offsets.json` persist!
                backend.upload_chunk(
                    job_id=job_id,
                    session_id=sess_id,
                    rel_path="doc.bin",
                    offset=0,
                    chunk_bytes=payload[:65536],
                )
                # 2. Second 64 KiB chunk (128 KiB < 192 KiB EOF, < 16 MiB, < 5s) stays coalesced in memory
                backend.upload_chunk(
                    job_id=job_id,
                    session_id=sess_id,
                    rel_path="doc.bin",
                    offset=65536,
                    chunk_bytes=payload[65536:131072],
                )
                self.assertEqual(
                    events,
                    [("fsync_part", 65536), ("persist_offsets", 65536)],
                )
                # 3. Pausing mid-file MUST fsync dirty 128 KiB `.part` BEFORE writing 128 KiB `offsets.json`!
                backend.mutate_job(job_id=job_id, action="pause")

            self.assertEqual(
                events,
                [
                    ("fsync_part", 65536),
                    ("persist_offsets", 65536),
                    ("fsync_part", 131072),
                    ("persist_offsets", 131072),
                ],
            )

    def test_cloudsync_stages_non_inline_partials_on_pool_and_coalesces_progress_flushes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_flash_state = root / "data-emmc" / "115-state"
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            fake_now = [1_700_000_000.0]

            class MinimalGateway:
                def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
                    return {"qrCodeToken": "qr-1", "qrUrl": "https://115.com/qr/1", "expiresInSec": 300}

                def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
                    return {
                        "status": "authorized",
                        "accountId": "uid-100",
                        "accountName": "NASOwner",
                        "quotaUsedText": "1 GB",
                        "quotaTotalText": "5 TB",
                        "accessToken": "tok-100",
                        "refreshToken": "ref-100",
                    }

                def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, Any]:
                    return {"ok": True}

                def execute_resumable_sync(self, **kwargs: Any) -> dict[str, Any]:
                    return {"completed": True, "transferredBytes": 0}

            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=data_flash_state,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=MinimalGateway(),
                wall_clock=lambda: fake_now[0],
                start_workers=False,
            )
            backend.verify_and_save_app_id("115-app-01")
            backend.poll_qr_session()
            epoch = int(backend._state["sessionEpoch"])
            task = backend.create_task(
                name="离线归档拉取",
                direction="download",
                nas_path="/nas/pool0/u10001/data/MediaLibrary",
                cloud_path="/Archive",
            )

            # Even with `in_nas_dir=False`, partial payload MUST land on `/nas/pool0/.xiaomi-plugin-hub-staging`, NEVER `/data`!
            part_path = backend.create_tracked_partial_artifact(
                task_id=task["id"],
                filename="large.iso",
                content=b"partial-iso-payload",
                in_nas_dir=False,
            )
            self.assertTrue(
                str(part_path.resolve()).startswith(
                    str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())
                )
            )
            self.assertEqual(list(data_flash_state.rglob("*.part")), [])

            persist_calls = [0]
            orig_persist = backend._persist_locked

            def counted_persist() -> None:
                persist_calls[0] += 1
                orig_persist()

            with mock.patch.object(backend, "_persist_locked", side_effect=counted_persist):
                # Simulate 80 rapid 64 KiB progress ticks (~5 MiB, < 16 MiB threshold, < 5s)
                for step in range(1, 81):
                    ok = backend.update_worker_progress(
                        worker_epoch=epoch,
                        account_id="uid-100",
                        task_id=task["id"],
                        percent=min(95, step),
                        offset_bytes=step * 65536,
                    )
                    self.assertTrue(ok)

            # In-memory state reflects latest 80th tick immediately, while `/data` flash persisted <= 2 times!
            cur_tasks = backend.get_status()["tasks"]
            self.assertEqual(cur_tasks[0]["checkpointOffsetBytes"], 80 * 65536)
            self.assertLessEqual(persist_calls[0], 2)

            # Level-2 wipe logout cleans up pool-staged partial artifacts cleanly
            out = backend.logout_active_account(
                wipe_local_data=True,
                expected_account_id="uid-100",
                expected_session_epoch=epoch,
            )
            self.assertEqual(out["reconciliationStatus"], "confirmed_logged_out")
            self.assertFalse(part_path.exists())

    def test_pool_free_space_reserve_blocks_disk_exhaustion_with_507(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            # Simulate 100 GiB pool with only 128 MiB free while 256 MiB reserve is enforced
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                free_space_reader=lambda _p: (100 * 1024**3, 128 * 1024 * 1024),
                min_free_reserve_bytes=256 * 1024 * 1024,
            )
            job = backend.create_job(
                pc_name="PC",
                source_path=r"C:\Data",
                nas_target_path="/nas/pool0/u10001/data/Documents",
            )
            with self.assertRaises(SecurityBoundaryError) as ctx:
                backend.plan_incremental_sync(
                    job_id=job["id"],
                    files=[{"relPath": "big.bin", "size": 1024, "sha256": "a" * 64}],
                )
            self.assertEqual(ctx.exception.code, "INSUFFICIENT_POOL_STORAGE")
            self.assertEqual(ctx.exception.status, int(HTTPStatus.INSUFFICIENT_STORAGE))

    def test_ensure_staging_dir_preserves_existing_owner_root_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            owner_root = pool_mount / "u10001"
            (owner_root / "data").mkdir(parents=True)
            os.chmod(pool_mount, 0o750)
            os.chmod(owner_root, 0o700)

            chmod_targets: list[Path] = []
            orig_chmod = os.chmod

            def tracked_chmod(p: Any, mode: int, *args: Any, **kwargs: Any) -> None:
                chmod_targets.append(Path(p).resolve())
                orig_chmod(p, mode, *args, **kwargs)

            with mock.patch("hub.security.os.chmod", side_effect=tracked_chmod):
                backend = PcBackupBackend(
                    state_dir=root / "state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                )
                staging_sub = backend.sandbox.ensure_staging_dir("115sync/acct/partials")

            # Existing `pool_mount` and `owner_root` MUST NEVER be chmod-widened!
            self.assertNotIn(pool_mount.resolve(), chmod_targets)
            self.assertNotIn(owner_root.resolve(), chmod_targets)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(os.lstat(owner_root).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(pool_mount).st_mode), 0o750)
                self.assertEqual(
                    stat.S_IMODE(os.lstat(pool_mount / ".xiaomi-plugin-hub-staging").st_mode),
                    0o700,
                )
                self.assertEqual(
                    stat.S_IMODE(os.lstat(pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").st_mode),
                    0o700,
                )
                self.assertEqual(stat.S_IMODE(os.lstat(staging_sub).st_mode), 0o700)

    def test_zero_swap_bounded_http_concurrency_returns_503_under_saturation(self) -> None:
        _SlowGateHandler.gate_entered.clear()
        _SlowGateHandler.release_gate.clear()
        _SlowGateHandler.active_count = 0

        with tempfile.TemporaryDirectory() as tmp:
            srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _SlowGateHandler,
                plugin_id="m5dgate",
                ui_key="m5dgate",
                cookie_name="m5d_cookie",
                session_header_name="X-M5d-Session",
                state_dir=Path(tmp) / "state",
                dev=True,
                max_concurrent_requests=2,
                request_timeout_sec=3.0,
                slot_acquire_timeout_sec=0.15,
            )
            port = srv.server_address[1]
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                def call_hold() -> int:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request("GET", "/api/hold")
                        resp = conn.getresponse()
                        resp.read()
                        return resp.status
                    finally:
                        conn.close()

                statuses: list[int] = []
                workers = [
                    threading.Thread(target=lambda: statuses.append(call_hold()), daemon=True)
                    for _ in range(2)
                ]
                for w in workers:
                    w.start()
                self.assertTrue(_SlowGateHandler.gate_entered.wait(timeout=3.0))

                # 3rd concurrent connection exceeds `max_concurrent_requests=2` -> fast 503 SERVER_BUSY!
                conn3 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn3.request("GET", "/healthz")
                    resp3 = conn3.getresponse()
                    body3 = json.loads(resp3.read().decode("utf-8"))
                    self.assertEqual(resp3.status, 503)
                    self.assertEqual(body3["errorCode"], "SERVER_BUSY")
                finally:
                    conn3.close()

                _SlowGateHandler.release_gate.set()
                for w in workers:
                    w.join(timeout=3.0)
                self.assertEqual(statuses, [200, 200])

                # Once slots release, server immediately serves requests normally again
                conn4 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn4.request("GET", "/healthz")
                    resp4 = conn4.getresponse()
                    resp4.read()
                    self.assertEqual(resp4.status, 200)
                finally:
                    conn4.close()
            finally:
                _SlowGateHandler.release_gate.set()
                srv.shutdown()
                srv.server_close()

    def test_docker_logs_subprocess_runner_caps_multi_megabyte_single_line_output_in_ram(self) -> None:
        # Spawn a real Python child writing 3 MiB without newlines to stdout; runner caps at 128 KiB!
        code = "import sys; sys.stdout.write('A' * (3 * 1024 * 1024 - 8) + 'TAILMARK'); sys.stdout.flush()"
        tracemalloc.start()
        try:
            rc, out, err = _default_cmd_runner(
                [sys.executable, "-c", code],
                10.0,
                max_stdout_bytes=128 * 1024,
                max_stderr_bytes=32 * 1024,
            )
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertLessEqual(len(out.encode("utf-8")), 128 * 1024)
        self.assertTrue(out.endswith("TAILMARK"))
        # Peak Python heap stays far below the 3 MiB child stream
        self.assertLess(peak_bytes, 1024 * 1024)

    def test_readonly_status_and_directory_listing_never_write_to_pool_and_cap_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unmounted_or_idle_pool = root / "nas" / "pool0"

            sandbox = DataPoolSandbox(pool_mount=unmounted_or_idle_pool, owner_id="u10001")
            dirs = sandbox.list_directories("/nas/pool0/u10001/data")
            self.assertEqual(dirs, [])
            # Zero `mkdir` writes occurred on the idle external pool during read-only listing!
            self.assertFalse(unmounted_or_idle_pool.exists())

            wd = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=unmounted_or_idle_pool,
                owner_id="u10001",
                auto_start_scheduler=False,
            )
            try:
                wd.get_status()
            finally:
                wd.close()
            self.assertFalse(unmounted_or_idle_pool.exists())

            dl = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-state",
                pool_mount=unmounted_or_idle_pool,
                owner_id="u10001",
            )
            dl.get_status()
            self.assertFalse(unmounted_or_idle_pool.exists())

            # Now populate 120 subdirectories + hidden `.xiaomi-plugin-hub-staging` and verify `max_entries=25` cap
            (unmounted_or_idle_pool / "u10001" / "data").mkdir(parents=True)
            sandbox.ensure_staging_dir("pcbackup")
            photos_dir = unmounted_or_idle_pool / "u10001" / "data" / "Photos"
            for i in range(120):
                (photos_dir / f"album-{i:04d}").mkdir(parents=True, exist_ok=True)
            capped = sandbox.list_directories("/nas/pool0/u10001/data/Photos", max_entries=25)
            album_entries = [d for d in capped if d.startswith("/nas/pool0/u10001/data/Photos/album-")]
            self.assertEqual(len(album_entries), 25)
            self.assertFalse(any(".xiaomi-plugin-hub-staging" in d for d in capped))

    def test_devicemanager_single_flight_and_docker_10s_payload_cache_prevent_stampede(self) -> None:
        dm = _load_devicemanager_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now_bt = [500.0]
            call_counts = {"lsblk": 0, "smartctl": 0, "docker_ps": 0, "docker_stats": 0, "docker_ver": 0}
            count_lock = threading.Lock()

            def slow_cmd_runner(cmd: list[str], _timeout: float = 5.0) -> tuple[int, str, str]:
                time.sleep(0.05)
                with count_lock:
                    if cmd[0] == "lsblk":
                        call_counts["lsblk"] += 1
                        return (
                            0,
                            json.dumps(
                                {
                                    "blockdevices": [
                                        {"name": "sda", "type": "disk", "size": 4000000000000, "model": "WD", "serial": "S1", "rota": True}
                                    ]
                                }
                            ),
                            "",
                        )
                    if "smartctl" in cmd[0]:
                        call_counts["smartctl"] += 1
                        return 2, json.dumps({"power_mode": "STANDBY"}), ""
                    if cmd[1:3] == ["ps", "-a"]:
                        call_counts["docker_ps"] += 1
                        return (
                            0,
                            json.dumps(
                                {
                                    "ID": "abc123456789",
                                    "Names": "miot_central",
                                    "Image": "miot:1.0",
                                    "State": "running",
                                    "Status": "Up 1d",
                                }
                            )
                            + "\n",
                            "",
                        )
                    if cmd[1] == "stats":
                        call_counts["docker_stats"] += 1
                        return (
                            0,
                            json.dumps(
                                {
                                    "Name": "miot_central",
                                    "CPUPerc": "1.2%",
                                    "MemPerc": "2.0%",
                                    "MemUsage": "80MiB / 3.73GiB",
                                }
                            )
                            + "\n",
                            "",
                        )
                    if cmd[1] == "version":
                        call_counts["docker_ver"] += 1
                        return 0, "26.1.4\n", ""
                return 0, "", ""

            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-state",
                proc_root=root / "proc",
                sys_root=root / "sys",
                cmd_runner=slow_cmd_runner,
                clock=lambda: now_bt[0],
                wall_clock=lambda: 1_700_000_000.0 + now_bt[0],
                boot_id_reader=lambda: "boot-1",
            )

            # 6 concurrent callers hit cold `get_details()` at the exact same instant
            results: list[dict[str, Any]] = []
            threads = [
                threading.Thread(target=lambda: results.append(backend.get_details()), daemon=True)
                for _ in range(6)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)

            self.assertEqual(len(results), 6)
            # Single-flight locks coalesce all 6 concurrent requests into ONE subprocess batch!
            self.assertEqual(call_counts, {"lsblk": 1, "smartctl": 1, "docker_ps": 1, "docker_stats": 1, "docker_ver": 1})

            # Subsequent call 4s later (< 10s Docker TTL, < 300s Drive TTL) spawns ZERO subprocesses!
            now_bt[0] += 4.0
            backend.get_details()
            self.assertEqual(call_counts, {"lsblk": 1, "smartctl": 1, "docker_ps": 1, "docker_stats": 1, "docker_ver": 1})

    def test_pbkdf2_cpu_concurrency_cap_and_network_transfer_single_flight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "nas" / "pool0" / "u10001" / "data" / "Documents").mkdir(parents=True)
            # 1. Verify LanAuthManager caps concurrent PBKDF2 executions to <= 2 cores
            auth = LanAuthManager(auth_file=root / "lan-auth.json", bootstrap_secret="boot-secret")
            auth.set_custom_password(current_secret="boot-secret", new_password="StrongPassword#2026")

            active_hashes = 0
            peak_hashes = 0
            hash_lock = threading.Lock()
            orig_pbkdf2 = hashlib.pbkdf2_hmac

            def tracked_pbkdf2(*args: Any, **kwargs: Any) -> bytes:
                nonlocal active_hashes, peak_hashes
                with hash_lock:
                    active_hashes += 1
                    peak_hashes = max(peak_hashes, active_hashes)
                try:
                    time.sleep(0.04)
                    return orig_pbkdf2(*args, **kwargs)
                finally:
                    with hash_lock:
                        active_hashes -= 1

            with mock.patch("hub.security.hashlib.pbkdf2_hmac", side_effect=tracked_pbkdf2):
                login_threads = [
                    threading.Thread(
                        target=lambda: auth.authenticate_login("StrongPassword#2026"),
                        daemon=True,
                    )
                    for _ in range(6)
                ]
                for lt in login_threads:
                    lt.start()
                for lt in login_threads:
                    lt.join(timeout=5.0)

            self.assertLessEqual(peak_hashes, LanAuthManager.MAX_CONCURRENT_PBKDF2)

            # 2a. Verify _default_rclone_runner injects bounded copy flags (--transfers=2, --checkers=4, --buffer-size=4M)
            spawned_cmds: list[list[str]] = []

            class _FakeCopyProc:
                stdout = None
                stderr = None
                returncode = 0

                def __init__(self, cmd: list[str], **_kw: Any) -> None:
                    self.args = list(cmd)
                    spawned_cmds.append(list(cmd))

                def __enter__(self) -> "_FakeCopyProc":
                    return self

                def __exit__(self, *_exc: Any) -> None:
                    pass

                def communicate(self, *_args: Any, **_kw: Any) -> tuple[str, str]:
                    return "obscured-pw\n", ""

                def poll(self) -> int:
                    return 0

                def wait(self, timeout: float | None = None) -> int:
                    return 0

                def terminate(self) -> None:
                    pass

                def kill(self) -> None:
                    pass

            with mock.patch("hub.services.webdav_service.subprocess.Popen", side_effect=_FakeCopyProc):
                rc_copy, _, _ = _default_rclone_runner(
                    "/usr/bin/rclone",
                    ["copy", "--links=false", "/src", "remote:/dst"],
                    dav_url="https://dav.example.com/box",
                    username="u",
                    password="p",
                )
            self.assertEqual(rc_copy, 0)
            copy_cmds = [c for c in spawned_cmds if "copy" in c]
            self.assertEqual(len(copy_cmds), 1)
            self.assertIn("--transfers=2", copy_cmds[0])
            self.assertIn("--checkers=4", copy_cmds[0])
            self.assertIn("--buffer-size=4M", copy_cmds[0])

            # 2b. Verify WebDAV per-task single-flight guard (`409 TASK_ALREADY_RUNNING`)
            rclone_entered = threading.Event()
            rclone_release = threading.Event()

            def gated_rclone(_bin: str, _args: list[str], **_kw: Any) -> tuple[int, str, str]:
                rclone_entered.set()
                rclone_release.wait(timeout=5.0)
                return 0, "", ""

            wd = WebdavBackend(
                state_dir=root / "wd2-state",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                rclone_runner=gated_rclone,
                auto_start_scheduler=False,
            )
            try:
                with mock.patch(
                    "hub.services.webdav_service.socket.getaddrinfo",
                    return_value=[(2, 1, 6, "", ("93.184.216.34", 443))],
                ):
                    conn = wd.upsert_connection(name="BackupDAV", url="https://dav.example.com/box", username="u", password="p")
                    task = wd.create_task(
                        name="SyncDocs",
                        direction="upload",
                        connection_id=conn["id"],
                        nas_path="/nas/pool0/u10001/data/Documents",
                        remote_path="/Docs",
                    )
                    t_sync = threading.Thread(
                        target=lambda: wd.run_or_delete_task(task_id=task["id"], action="run_now"),
                        daemon=True,
                    )
                    t_sync.start()
                    self.assertTrue(rclone_entered.wait(timeout=3.0))

                    with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                        wd.run_or_delete_task(task_id=task["id"], action="run_now")
                    self.assertEqual(ctx_dup.exception.code, "TASK_ALREADY_RUNNING")

                    rclone_release.set()
                    t_sync.join(timeout=3.0)
            finally:
                wd.close()

            # 3. Verify DockerCtlBackend single-flight image pull guard (`429 PULL_IN_PROGRESS`)
            pull_entered = threading.Event()
            pull_release = threading.Event()

            def gated_docker(argv: list[str], _timeout: float = 30.0) -> tuple[int, str, str]:
                if argv[1] == "pull":
                    pull_entered.set()
                    pull_release.wait(timeout=5.0)
                    return 0, "", ""
                return 0, "", ""

            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                compose_dir=root / "dk-compose",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                cmd_runner=gated_docker,
            )
            t_pull = threading.Thread(
                target=lambda: dk.pull_image(image_ref="vaultwarden/server:1.32.0"),
                daemon=True,
            )
            t_pull.start()
            self.assertTrue(pull_entered.wait(timeout=3.0))

            with self.assertRaises(SecurityBoundaryError) as ctx_pull:
                dk.pull_image(image_ref="jellyfin/jellyfin:10.9.11")
            self.assertEqual(ctx_pull.exception.code, "PULL_IN_PROGRESS")

            pull_release.set()
            t_pull.join(timeout=3.0)

    def test_walkthrough_inner_probe_selectors_and_strict_inner_checks_gate(self) -> None:
        walkthrough_path = (
            Path(__file__).resolve().parent.parent / "scripts" / "m5d_visual_walkthrough.py"
        )
        spec = importlib.util.spec_from_file_location("m5d_visual_walkthrough", walkthrough_path)
        assert spec is not None and spec.loader is not None
        vw_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(vw_mod)

        probe_js = str(vw_mod.AUDIT_PROBE_JS)
        self.assertIn(".hg-wheel-lens", probe_js)
        self.assertIn(".hg-wheel-row.is-center", probe_js)
        self.assertIn(".hg-chart-recessed-well", probe_js)
        self.assertNotIn(".hg-wheel-center-lens", probe_js)
        self.assertNotIn(".hg-wheel-item.is-selected", probe_js)

        valid_dm_inner = {
            "upsToggle": {
                "trackWidth": 48.0,
                "trackHeight": 28.0,
                "thumbFitsTrack": True,
            },
            "chartWell": {
                "width": 960,
                "height": 220,
                "svgFitsHorizontally": True,
                "readoutFitsHorizontally": True,
            },
        }
        valid_captures = [
            {
                "name": "02_pc_app_search_inner_clear_light",
                "audit": {
                    "innerChecks": {
                        "searchClearInside": {
                            "withinHorizontalBounds": True,
                            "withinVerticalBounds": True,
                            "centerDeltaY": 0.0,
                        }
                    }
                },
            },
            {"name": "05_pc_app_shadow_dm_normal_light", "audit": {"innerChecks": valid_dm_inner}},
            {"name": "06_pc_app_shadow_dm_ups_emergency_dark", "audit": {"innerChecks": valid_dm_inner}},
            {"name": "08_mobile_app_390_dm_ups_dark", "audit": {"innerChecks": valid_dm_inner}},
            {
                "name": "15_desktop_chromium_cloudsync_qr_dark",
                "audit": {"innerChecks": {"qrFrameBg": "rgb(255, 255, 255)"}},
            },
            {
                "name": "17_mobile_chromium_wheel_picker_light",
                "audit": {
                    "innerChecks": {
                        "wheelLensAlignment": {
                            "rowCount": 5,
                            "lensHeight": 40.0,
                            "itemHeight": 40.0,
                            "lensInsideViewport": True,
                            "deltaY": 0.0,
                        }
                    }
                },
            },
        ]
        self.assertEqual(vw_mod.validate_expected_inner_checks(valid_captures), [])

        # Missing `wheelLensAlignment` (empty `{}` innerChecks) MUST fail strict gate
        missing_wheel = [
            (
                {"name": "17_mobile_chromium_wheel_picker_light", "audit": {"innerChecks": {}}}
                if c["name"] == "17_mobile_chromium_wheel_picker_light"
                else c
            )
            for c in valid_captures
        ]
        failures_missing = vw_mod.validate_expected_inner_checks(missing_wheel)
        self.assertTrue(
            any("missing wheelLensAlignment probe" in msg for msg in failures_missing),
            failures_missing,
        )

        # Misaligned wheel lens (`deltaY > 2.0`) MUST also fail strict gate
        misaligned_wheel = [
            (
                {
                    "name": "17_mobile_chromium_wheel_picker_light",
                    "audit": {
                        "innerChecks": {
                            "wheelLensAlignment": {
                                "rowCount": 5,
                                "lensHeight": 40.0,
                                "itemHeight": 40.0,
                                "lensInsideViewport": True,
                                "deltaY": 6.5,
                            }
                        }
                    },
                }
                if c["name"] == "17_mobile_chromium_wheel_picker_light"
                else c
            )
            for c in valid_captures
        ]
        failures_misaligned = vw_mod.validate_expected_inner_checks(misaligned_wheel)
        self.assertTrue(
            any("deltaY" in msg for msg in failures_misaligned),
            failures_misaligned,
        )


if __name__ == "__main__":
    unittest.main()
