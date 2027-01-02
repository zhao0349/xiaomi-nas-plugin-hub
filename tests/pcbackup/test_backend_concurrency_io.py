"""Non-blocking reads/auth/heartbeat, concurrent distinct-job uploads, heavy I/O semaphore, and same-job serialization tests."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import tracemalloc
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

from adapters.pcbackup.runtime import xmhub_pcbackup
from adapters.pcbackup.runtime.xmhub_pcbackup import (
    PcBackupBackend,
    PcBackupHTTPServer,
    _resolve_companion_release_manifest_path,
    sync_fs,
    validate_backup_rel_path,
)
from hub import native_entry
from hub.security import DEFAULT_CSP, SecurityBoundaryError, atomic_write_private_json
from tests._helpers import start_test_server
from tests.pcbackup._helpers import (
    _NO_PROXY_OPEN,
    PcBackupBackendTestCase,
    _bootstrap_http_tokens,
    _http_post_json,
    _list_regular_files_excluding_staging,
)


class PcBackupConcurrencyIoTest(PcBackupBackendTestCase):
    def test_reads_auth_heartbeat_nonblocking_during_commit_and_upload_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest = pool_mount / "u10001" / "data" / "nonblocking"
            dest.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            ticket = b.create_pairing(
                nas_url="https://127.0.0.1:18443",
                cert_sha256=hashlib.sha256(b"test-cert-nb").hexdigest(),
                label="Laptop-A",
            )
            bundle_b64 = ticket["pairingBundle"].split(":", 1)[1]
            bundle = json.loads(
                base64.urlsafe_b64decode(bundle_b64 + "=" * (-len(bundle_b64) % 4)).decode("utf-8")
            )
            paired = b.exchange_pairing(
                pair_code=bundle["pairCode"],
                device_name="Laptop-A",
                client_version="1.2.0",
                authorized_sources=[{"sourceId": "src-docs", "displayName": "Docs", "displayPath": r"D:\Docs"}],
            )
            device_id = paired["deviceId"]
            token = paired["deviceToken"]

            job = b.create_job(
                device_id=device_id,
                source_id="src-docs",
                nas_target_path="/nas/pool0/u10001/data/nonblocking",
            )
            jid = job["id"]

            payload_v1 = b"commit-nonblocking-payload-" * 2048
            sha_v1 = hashlib.sha256(payload_v1).hexdigest()
            plan1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(payload_v1), "sha256": sha_v1}],
                mode="full",
                run_id="run-nb-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=plan1["sessionId"],
                rel_path="doc.bin",
                offset=0,
                chunk_bytes=payload_v1,
                chunk_sha256=sha_v1,
                file_sha256=sha_v1,
            )

            # 1) Block commit_incremental_sync inside _stream_verify_part_file
            commit_entered = threading.Event()
            commit_release = threading.Event()
            commit_errors: list[BaseException] = []
            commit_results: list[dict[str, Any]] = []
            orig_stream_verify = PcBackupBackend._stream_verify_part_file

            def _slow_stream_verify(part_path: Path, expected_size: int) -> str:
                commit_entered.set()
                self.assertTrue(commit_release.wait(timeout=5.0), "commit test timed out waiting for release")
                return orig_stream_verify(part_path, expected_size)

            def _run_commit() -> None:
                try:
                    commit_results.append(
                        b.commit_incremental_sync(job_id=jid, session_id=plan1["sessionId"])
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    commit_errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_stream_verify)):
                t_commit = threading.Thread(target=_run_commit)
                t_commit.start()
                try:
                    self.assertTrue(commit_entered.wait(timeout=5.0), "commit never entered _stream_verify_part_file")
                    t0 = time.monotonic()
                    jobs = b.list_jobs()
                    dev_jobs = b.list_jobs_for_device(device_id)
                    devices = b.list_devices()
                    authed = b.authenticate_device_token(token)
                    hb = b.companion_heartbeat(device_id=device_id, client_version="1.2.0")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0

                    self.assertLess(elapsed_ms, 50.0, f"reads/auth/heartbeat took {elapsed_ms:.2f}ms during commit I/O")
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(len(dev_jobs), 1)
                    self.assertEqual(len(devices), 1)
                    self.assertEqual(authed["deviceId"], device_id)
                    self.assertEqual(hb["deviceId"], device_id)
                finally:
                    commit_release.set()
                    t_commit.join(timeout=5.0)
            self.assertEqual(commit_errors, [])
            self.assertEqual(len(commit_results), 1)
            self.assertEqual(commit_results[0]["manifestGeneration"], 1)

            # 2) Block upload_chunk inside os.fsync
            payload_v2 = b"upload-nonblocking-payload-" * 2048
            sha_v2 = hashlib.sha256(payload_v2).hexdigest()
            plan2 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(payload_v2), "sha256": sha_v2}],
                mode="full",
                run_id="run-nb-2",
            )
            upload_entered = threading.Event()
            upload_release = threading.Event()
            upload_errors: list[BaseException] = []
            upload_results: list[dict[str, Any]] = []
            orig_fsync = os.fsync
            upload_tid: list[int] = []

            def _slow_upload_fsync(fd: int) -> None:
                if upload_tid and threading.get_ident() == upload_tid[0] and not upload_entered.is_set():
                    upload_entered.set()
                    self.assertTrue(upload_release.wait(timeout=5.0), "upload test timed out waiting for release")
                orig_fsync(fd)

            def _run_upload() -> None:
                upload_tid.append(threading.get_ident())
                try:
                    upload_results.append(
                        b.upload_chunk(
                            job_id=jid,
                            session_id=plan2["sessionId"],
                            rel_path="doc.bin",
                            offset=0,
                            chunk_bytes=payload_v2,
                            chunk_sha256=sha_v2,
                            file_sha256=sha_v2,
                        )
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    upload_errors.append(exc)

            with mock.patch("os.fsync", side_effect=_slow_upload_fsync):
                t_up = threading.Thread(target=_run_upload)
                t_up.start()
                try:
                    self.assertTrue(upload_entered.wait(timeout=5.0), "upload_chunk never entered os.fsync")
                    t0 = time.monotonic()
                    jobs = b.list_jobs()
                    dev_jobs = b.list_jobs_for_device(device_id)
                    devices = b.list_devices()
                    authed = b.authenticate_device_token(token)
                    hb = b.companion_heartbeat(device_id=device_id, client_version="1.2.0")
                    elapsed_ms = (time.monotonic() - t0) * 1000.0

                    self.assertLess(elapsed_ms, 50.0, f"reads/auth/heartbeat took {elapsed_ms:.2f}ms during upload I/O")
                    self.assertEqual(len(jobs), 1)
                    self.assertEqual(len(dev_jobs), 1)
                    self.assertEqual(len(devices), 1)
                    self.assertEqual(authed["deviceId"], device_id)
                    self.assertEqual(hb["deviceId"], device_id)
                finally:
                    upload_release.set()
                    t_up.join(timeout=5.0)
            self.assertEqual(upload_errors, [])
            self.assertEqual(len(upload_results), 1)
            self.assertEqual(upload_results[0]["nextOffset"], len(payload_v2))

    def test_two_distinct_jobs_upload_chunks_concurrently_without_global_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest1 = pool_mount / "u10001" / "data" / "pc1"
            dest2 = pool_mount / "u10001" / "data" / "pc2"
            dest1.mkdir(parents=True)
            dest2.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            j1 = b.create_job(pc_name="PC-1", source_path="D:/PC1", nas_target_path="/nas/pool0/u10001/data/pc1")["id"]
            j2 = b.create_job(pc_name="PC-2", source_path="D:/PC2", nas_target_path="/nas/pool0/u10001/data/pc2")["id"]

            chunk1 = b"A" * 16384
            chunk2 = b"B" * 16384
            sha1 = hashlib.sha256(chunk1).hexdigest()
            sha2 = hashlib.sha256(chunk2).hexdigest()

            p1 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "a.bin", "size": len(chunk1), "sha256": sha1}],
                mode="full",
                run_id="run-par-1",
            )
            p2 = b.plan_incremental_sync(
                job_id=j2,
                files=[{"relPath": "b.bin", "size": len(chunk2), "sha256": sha2}],
                mode="full",
                run_id="run-par-2",
            )

            barrier = threading.Barrier(2, timeout=5.0)
            orig_write = os.write
            errors: list[BaseException] = []

            def _barrier_write(fd: int, data: bytes) -> int:
                if data == chunk1 or data == chunk2:
                    barrier.wait()
                return orig_write(fd, data)

            def _upload(jid: str, sid: str, rel: str, data: bytes, sha: str) -> None:
                try:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        chunk_sha256=sha,
                        file_sha256=sha,
                    )
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    errors.append(exc)

            with mock.patch("os.write", side_effect=_barrier_write):
                t1 = threading.Thread(target=_upload, args=(j1, p1["sessionId"], "a.bin", chunk1, sha1))
                t2 = threading.Thread(target=_upload, args=(j2, p2["sessionId"], "b.bin", chunk2, sha2))
                t1.start()
                t2.start()
                t1.join(timeout=6.0)
                t2.join(timeout=6.0)

            self.assertEqual(errors, [], f"Concurrent uploads serialized or failed: {errors}")
            c1 = b.commit_incremental_sync(job_id=j1, session_id=p1["sessionId"])
            c2 = b.commit_incremental_sync(job_id=j2, session_id=p2["sessionId"])
            self.assertEqual(c1["manifestGeneration"], 1)
            self.assertEqual(c2["manifestGeneration"], 1)
            self.assertEqual((dest1 / "a.bin").read_bytes(), chunk1)
            self.assertEqual((dest2 / "b.bin").read_bytes(), chunk2)

    def test_heavy_io_semaphore_bounds_concurrent_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            b = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                max_concurrent_heavy_io=2,
            )

            jobs_and_sessions: list[tuple[str, str, Path, bytes]] = []
            for idx in range(3):
                dest = pool_mount / "u10001" / "data" / f"sem-{idx}"
                dest.mkdir(parents=True)
                jid = b.create_job(
                    pc_name=f"Sem-{idx}",
                    source_path=f"D:/S{idx}",
                    nas_target_path=f"/nas/pool0/u10001/data/sem-{idx}",
                )["id"]
                data = f"sem-payload-{idx}-".encode("utf-8") * 512
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f.bin", "size": len(data), "sha256": sha}],
                    mode="full",
                    run_id=f"run-sem-{idx}",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=plan["sessionId"],
                    rel_path="f.bin",
                    offset=0,
                    chunk_bytes=data,
                    chunk_sha256=sha,
                    file_sha256=sha,
                )
                jobs_and_sessions.append((jid, plan["sessionId"], dest, data))

            counter_lock = threading.Lock()
            active = 0
            max_active = 0
            two_active = threading.Event()
            release_commits = threading.Event()
            errors: list[BaseException] = []
            orig_stream_verify = PcBackupBackend._stream_verify_part_file

            def _tracked_verify(part_path: Path, expected_size: int) -> str:
                nonlocal active, max_active
                with counter_lock:
                    active += 1
                    if active > max_active:
                        max_active = active
                    if active == 2:
                        two_active.set()
                try:
                    self.assertTrue(release_commits.wait(timeout=5.0))
                    return orig_stream_verify(part_path, expected_size)
                finally:
                    with counter_lock:
                        active -= 1

            def _do_commit(jid: str, sid: str) -> None:
                try:
                    res = b.commit_incremental_sync(job_id=jid, session_id=sid)
                    self.assertEqual(res["manifestGeneration"], 1)
                except BaseException as exc:  # pragma: no cover - captured for assertion
                    errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_tracked_verify)):
                threads = [
                    threading.Thread(target=_do_commit, args=(jid, sid))
                    for jid, sid, _, _ in jobs_and_sessions
                ]
                for t in threads:
                    t.start()
                try:
                    self.assertTrue(two_active.wait(timeout=5.0), "expected 2 commits to enter semaphore concurrently")
                    time.sleep(0.05)
                    with counter_lock:
                        self.assertEqual(active, 2)
                        self.assertEqual(max_active, 2)
                    # Dashboard reads remain unblocked even when all heavy-IO permits are saturated
                    t0 = time.monotonic()
                    self.assertEqual(len(b.list_jobs()), 3)
                    self.assertLess((time.monotonic() - t0) * 1000.0, 50.0)
                finally:
                    release_commits.set()
                    for t in threads:
                        t.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(max_active, 2)
            for _, _, dest, data in jobs_and_sessions:
                self.assertEqual((dest / "f.bin").read_bytes(), data)

    def test_same_job_races_serialized_pause_delete_duplicate_upload_and_commit_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            pool_mount = root / "nas" / "pool0"
            dest1 = pool_mount / "u10001" / "data" / "race1"
            dest2 = pool_mount / "u10001" / "data" / "race2"
            dest1.mkdir(parents=True)
            dest2.mkdir(parents=True)
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            j1 = b.create_job(pc_name="Race-1", source_path="D:/R1", nas_target_path="/nas/pool0/u10001/data/race1")["id"]
            j2 = b.create_job(pc_name="Race-2", source_path="D:/R2", nas_target_path="/nas/pool0/u10001/data/race2")["id"]

            # 1) Same-job pause racing with upload_chunk is serialized; unrelated j2 pause is NOT blocked
            data1 = b"race-pause-chunk-" * 1024
            sha1 = hashlib.sha256(data1).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "f.bin", "size": len(data1), "sha256": sha1}],
                mode="full",
                run_id="run-race-pause",
            )
            up_entered = threading.Event()
            up_release = threading.Event()
            pause_done = threading.Event()
            up_tid: list[int] = []
            race_errors: list[BaseException] = []
            orig_fsync = os.fsync

            def _slow_fsync_once(fd: int) -> None:
                if up_tid and threading.get_ident() == up_tid[0] and not up_entered.is_set():
                    up_entered.set()
                    self.assertTrue(up_release.wait(timeout=5.0))
                orig_fsync(fd)

            def _run_up() -> None:
                up_tid.append(threading.get_ident())
                try:
                    b.upload_chunk(
                        job_id=j1,
                        session_id=p1["sessionId"],
                        rel_path="f.bin",
                        offset=0,
                        chunk_bytes=data1,
                        chunk_sha256=sha1,
                        file_sha256=sha1,
                    )
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            def _run_pause() -> None:
                try:
                    b.mutate_job(job_id=j1, action="pause")
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)
                finally:
                    pause_done.set()

            with mock.patch("os.fsync", side_effect=_slow_fsync_once):
                t_up = threading.Thread(target=_run_up)
                t_pause = threading.Thread(target=_run_pause)
                t_up.start()
                try:
                    self.assertTrue(up_entered.wait(timeout=5.0))
                    t_pause.start()
                    self.assertFalse(pause_done.wait(timeout=0.05), "same-job pause must wait for upload_chunk")
                    # Unrelated job pause must succeed immediately
                    j2_paused = b.mutate_job(job_id=j2, action="pause")
                    self.assertEqual(j2_paused["job"]["status"], "paused")
                finally:
                    up_release.set()
                    t_up.join(timeout=5.0)
                    t_pause.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            with self.assertRaises(SecurityBoundaryError) as ctx:
                b.upload_chunk(
                    job_id=j1,
                    session_id=p1["sessionId"],
                    rel_path="f.bin",
                    offset=0,
                    chunk_bytes=data1,
                    chunk_sha256=sha1,
                    file_sha256=sha1,
                )
            self.assertEqual(ctx.exception.code, "JOB_PAUSED")

            # Resume j1 and test duplicate concurrent upload_chunk on same job
            b.mutate_job(job_id=j1, action="resume")
            data2 = b"race-dup-chunk-" * 1024
            sha2 = hashlib.sha256(data2).hexdigest()
            p2 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "dup.bin", "size": len(data2), "sha256": sha2}],
                mode="full",
                run_id="run-race-dup",
            )
            dup_entered = threading.Event()
            dup_release = threading.Event()
            dup_results: list[dict[str, Any]] = []
            dup_lock = threading.Lock()
            dup_first_tid: list[int] = []

            def _slow_dup_fsync(fd: int) -> None:
                with dup_lock:
                    is_first = not dup_first_tid
                    if is_first:
                        dup_first_tid.append(threading.get_ident())
                if is_first:
                    dup_entered.set()
                    self.assertTrue(dup_release.wait(timeout=5.0))
                orig_fsync(fd)

            def _run_dup() -> None:
                try:
                    res = b.upload_chunk(
                        job_id=j1,
                        session_id=p2["sessionId"],
                        rel_path="dup.bin",
                        offset=0,
                        chunk_bytes=data2,
                        chunk_sha256=sha2,
                        file_sha256=sha2,
                    )
                    with dup_lock:
                        dup_results.append(res)
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            with mock.patch("os.fsync", side_effect=_slow_dup_fsync):
                t_d1 = threading.Thread(target=_run_dup)
                t_d2 = threading.Thread(target=_run_dup)
                t_d1.start()
                try:
                    self.assertTrue(dup_entered.wait(timeout=5.0))
                    t_d2.start()
                    time.sleep(0.05)
                finally:
                    dup_release.set()
                    t_d1.join(timeout=5.0)
                    t_d2.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(dup_results), 2)
            self.assertEqual(sorted(bool(r.get("idempotentReplay")) for r in dup_results), [False, True])
            self.assertTrue(all(r["nextOffset"] == len(data2) for r in dup_results))

            # 3) Concurrent retry commit_incremental_sync on same job
            c_entered = threading.Event()
            c_release = threading.Event()
            c_results: list[dict[str, Any]] = []
            c_lock = threading.Lock()
            orig_verify = PcBackupBackend._stream_verify_part_file

            def _slow_verify_once(part_path: Path, expected_size: int) -> str:
                if not c_entered.is_set():
                    c_entered.set()
                    self.assertTrue(c_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit_retry() -> None:
                try:
                    res = b.commit_incremental_sync(job_id=j1, session_id=p2["sessionId"])
                    with c_lock:
                        c_results.append(res)
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify_once)):
                t_c1 = threading.Thread(target=_run_commit_retry)
                t_c2 = threading.Thread(target=_run_commit_retry)
                t_c1.start()
                try:
                    self.assertTrue(c_entered.wait(timeout=5.0))
                    t_c2.start()
                    time.sleep(0.05)
                finally:
                    c_release.set()
                    t_c1.join(timeout=5.0)
                    t_c2.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(c_results), 2)
            self.assertEqual(sorted(bool(r.get("idempotentReplay")) for r in c_results), [False, True])
            self.assertTrue(all(r["manifestGeneration"] == 1 for r in c_results))
            self.assertEqual((dest1 / "dup.bin").read_bytes(), data2)

            # 4) Same-job delete racing with active commit_incremental_sync is serialized
            data3 = b"race-delete-chunk-" * 1024
            sha3 = hashlib.sha256(data3).hexdigest()
            p3 = b.plan_incremental_sync(
                job_id=j1,
                files=[{"relPath": "del.bin", "size": len(data3), "sha256": sha3}],
                mode="full",
                run_id="run-race-del",
            )
            b.upload_chunk(
                job_id=j1,
                session_id=p3["sessionId"],
                rel_path="del.bin",
                offset=0,
                chunk_bytes=data3,
                chunk_sha256=sha3,
                file_sha256=sha3,
            )
            del_entered = threading.Event()
            del_release = threading.Event()
            del_done = threading.Event()
            del_commit_res: list[dict[str, Any]] = []

            def _slow_verify_del(part_path: Path, expected_size: int) -> str:
                del_entered.set()
                self.assertTrue(del_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit_for_del() -> None:
                try:
                    del_commit_res.append(b.commit_incremental_sync(job_id=j1, session_id=p3["sessionId"]))
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)

            def _run_delete() -> None:
                try:
                    b.mutate_job(job_id=j1, action="delete")
                except BaseException as exc:  # pragma: no cover
                    race_errors.append(exc)
                finally:
                    del_done.set()

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify_del)):
                t_cd = threading.Thread(target=_run_commit_for_del)
                t_del = threading.Thread(target=_run_delete)
                t_cd.start()
                try:
                    self.assertTrue(del_entered.wait(timeout=5.0))
                    t_del.start()
                    self.assertFalse(del_done.wait(timeout=0.05), "same-job delete must wait for active commit")
                finally:
                    del_release.set()
                    t_cd.join(timeout=5.0)
                    t_del.join(timeout=5.0)

            self.assertEqual(race_errors, [])
            self.assertEqual(len(del_commit_res), 1)
            self.assertEqual(del_commit_res[0]["manifestGeneration"], 2)
            self.assertEqual([j["id"] for j in b.list_jobs()], [j2])

if __name__ == "__main__":
    unittest.main()
