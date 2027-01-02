"""Pending command TTL reconciliation, failed report attribution, heartbeat lock order, and endpoint resume handoff tests."""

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


class PcBackupCommandsReportsTest(PcBackupBackendTestCase):
    def test_failed_report_cleans_uncommitted_session_and_preserves_commit_started(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                require_pool_ready=True,
                require_pool_mount=False,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-Clean",
                source_id="src-c",
                source_path=r"C:\Docs",
            )
            target_logical = "/nas/pool0/u10001/data/FailedCleanup"
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-c",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "FailedCleanup"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # 1) Uncommitted session (commitStarted=False) is cleared and staging reclaimed on phase="failed".
            payload = b"uncommitted-staging-data"
            sha = hashlib.sha256(payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-fail-1",
                auth_device_id=dev_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="a.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )
            self.assertTrue((stg_root / sid).is_dir())
            self.assertTrue(b._session_plan_file(sid).is_file())

            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="批量上传失败",
                run_id="run-fail-1",
            )
            job_raw = b._find_job_locked(jid)
            self.assertIsNone(job_raw.get("activeSessionId"))
            self.assertNotIn(sid, b._sessions)
            self.assertFalse((stg_root / sid).exists())
            self.assertFalse(b._session_plan_file(sid).exists())
            self.assertIsNone(b.get_resumable_session(job_id=jid, auth_device_id=dev_id)["session"])

            # 2) Session with commitStarted=True MUST NOT be cleared or purged on phase="failed".
            plan2 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-fail-2",
                auth_device_id=dev_id,
            )
            sid2 = plan2["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid2,
                rel_path="b.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )
            with b._lock:
                b._sessions[sid2]["commitStarted"] = True
                b._write_commit_journal_json(b._session_commit_file(sid2), {"commitStarted": True})
            self.assertTrue(b._session_commit_file(sid2).is_file())

            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="提交阶段断连",
                run_id="run-fail-2",
            )
            self.assertEqual(b._find_job_locked(jid).get("activeSessionId"), sid2)
            self.assertIn(sid2, b._sessions)
            self.assertTrue(b._session_commit_file(sid2).is_file())
            self.assertTrue((stg_root / sid2).is_dir())

    def test_stale_pending_command_ttl_reconciliation_and_keepalive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            now = [10_000.0]
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                wall_clock=lambda: now[0],
                require_pool_ready=True,
                require_pool_mount=False,
                command_idle_ttl_sec=60,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-Ttl",
                source_id="src-t",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/TtlSync",
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "TtlSync"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # 1) Dispatched command expires after idle TTL when no transfer is active.
            trig = b.mutate_job(job_id=jid, action="trigger")["job"]
            self.assertEqual(trig["pendingCommand"]["status"], "dispatched")

            now[0] += 30.0
            mid_jobs = b.list_jobs()
            self.assertEqual(mid_jobs[0]["pendingCommand"]["status"], "dispatched")

            now[0] += 31.0  # total 61s > 60s TTL
            expired_jobs = b.list_jobs_for_device(dev_id)
            self.assertEqual(expired_jobs[0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(expired_jobs[0]["status"], "failed")
            self.assertEqual(expired_jobs[0]["phase"], "failed")

            # 2) Progress heartbeats (updatedAt) and active transfer activity keep running command alive.
            trig2 = b.mutate_job(job_id=jid, action="trigger")["job"]
            cmd2_id = trig2["pendingCommand"]["id"]
            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="scanning",
                command_ack={"id": cmd2_id, "status": "running"},
                run_id="run-ttl-2",
            )
            payload = b"ttl-keepalive-data"
            sha = hashlib.sha256(payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "k.bin", "size": len(payload), "sha256": sha}],
                mode="batch",
                run_id="run-ttl-2",
                auth_device_id=dev_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="k.bin",
                offset=0,
                chunk_bytes=payload,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=dev_id,
            )

            # Advance 45s and send a progress heartbeat without command_ack -> refreshes updatedAt.
            now[0] += 45.0
            b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="transferring",
                percent=50,
                run_id="run-ttl-2",
            )
            # Advance another 45s (90s since start, 45s since heartbeat) -> still alive!
            now[0] += 45.0
            alive_jobs = b.list_jobs()
            self.assertEqual(alive_jobs[0]["pendingCommand"]["status"], "running")
            self.assertEqual(alive_jobs[0]["status"], "transferring")

            # Active transfer call for this job prevents expiration even past TTL.
            now[0] += 30.0  # 75s since heartbeat > 60s TTL
            with b._transfer_guard_lock:
                b._active_transfer_calls_by_job[jid] = 1
            try:
                still_alive = b.list_jobs()
                self.assertEqual(still_alive[0]["pendingCommand"]["status"], "running")
            finally:
                with b._transfer_guard_lock:
                    b._active_transfer_calls_by_job.pop(jid, None)

            # Once active transfer ends and idle TTL is exceeded, reconcile rejects command,
            # marks stalled job failed, and releases uncommitted session + staging.
            reconciled = b.list_jobs()
            self.assertEqual(reconciled[0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(reconciled[0]["status"], "failed")
            self.assertEqual(reconciled[0]["phase"], "failed")
            self.assertIsNone(b._find_job_locked(jid).get("activeSessionId"))
            self.assertNotIn(sid, b._sessions)
            self.assertFalse((stg_root / sid).exists())

            # 3) Activity on another job (job B) MUST NOT extend job A's command TTL.
            jid_b = b.create_job(
                device_id=dev_id,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/TtlSyncB",
                schedule="manual",
            )["id"]
            trig_a = b.mutate_job(job_id=jid, action="trigger")["job"]
            self.assertEqual(trig_a["pendingCommand"]["status"], "dispatched")

            now[0] += 61.0  # past 60s TTL for job A
            payload_b = b"job-b-plan-payload"
            sha_b = hashlib.sha256(payload_b).hexdigest()
            b.plan_incremental_sync(
                job_id=jid_b,
                files=[{"relPath": "b.bin", "size": len(payload_b), "sha256": sha_b}],
                mode="batch",
                run_id="run-job-b",
                auth_device_id=dev_id,
            )

            jobs_by_id = {j["id"]: j for j in b.list_jobs()}
            self.assertEqual(jobs_by_id[jid]["pendingCommand"]["status"], "rejected")
            self.assertEqual(jobs_by_id[jid]["status"], "failed")
            self.assertEqual(jobs_by_id[jid_b]["status"], "transferring")

    def test_stale_failed_report_does_not_clear_newer_resumable_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                require_pool_ready=True,
                require_pool_mount=False,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-StaleRun",
                source_id="src-sr",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-sr",
                nas_target_path="/nas/pool0/u10001/data/StaleRunSync",
                schedule="manual",
            )["id"]
            host_target = pool / "u10001" / "data" / "StaleRunSync"

            full_payload = b"ABCD"
            full_sha = hashlib.sha256(full_payload).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "resume.bin", "size": len(full_payload), "sha256": full_sha}],
                mode="full",
                run_id="run-new",
                auth_device_id=dev_id,
            )
            sid_new = plan["sessionId"]
            # Upload first 1 byte for run-new.
            b.upload_chunk(
                job_id=jid,
                session_id=sid_new,
                rel_path="resume.bin",
                offset=0,
                chunk_bytes=full_payload[:1],
                chunk_sha256=hashlib.sha256(full_payload[:1]).hexdigest(),
                auth_device_id=dev_id,
            )

            # Late failed report from run-old arrives -> must not alter run-new state or clear activeSessionId.
            resp = b.report_job_state(
                job_id=jid,
                auth_device_id=dev_id,
                phase="failed",
                last_sync_at="旧轮次迟到失败报告",
                run_id="run-old",
            )
            self.assertTrue(resp.get("ignored"))
            job_raw = b._find_job_locked(jid)
            self.assertEqual(job_raw.get("activeSessionId"), sid_new)
            self.assertEqual(job_raw.get("runId"), "run-new")
            self.assertEqual(job_raw.get("status"), "transferring")

            resumable = b.get_resumable_session(job_id=jid, auth_device_id=dev_id)["session"]
            self.assertIsNotNone(resumable)
            self.assertEqual(resumable["sessionId"], sid_new)
            self.assertEqual(resumable["uploadedOffsets"].get("resume.bin"), 1)

            # New session can continue uploading from offset 1 and commit cleanly.
            b.upload_chunk(
                job_id=jid,
                session_id=sid_new,
                rel_path="resume.bin",
                offset=1,
                chunk_bytes=full_payload[1:],
                chunk_sha256=hashlib.sha256(full_payload[1:]).hexdigest(),
                file_sha256=full_sha,
                auth_device_id=dev_id,
            )
            committed = b.commit_incremental_sync(job_id=jid, session_id=sid_new, auth_device_id=dev_id)
            self.assertEqual(committed["manifestGeneration"], 1)
            self.assertEqual((host_target / "resume.bin").read_bytes(), full_payload)

    def test_companion_heartbeat_reconcile_respects_lock_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            now = [20_000.0]
            b = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                wall_clock=lambda: now[0],
                require_pool_ready=True,
                require_pool_mount=False,
                command_idle_ttl_sec=60,
            )
            dev_id = self._pair_test_device(
                b,
                label="PC-LockOrder",
                source_id="src-lo",
                source_path=r"C:\Docs",
            )
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-lo",
                nas_target_path="/nas/pool0/u10001/data/LockOrderSync",
                schedule="manual",
            )["id"]
            b.mutate_job(job_id=jid, action="trigger")
            now[0] += 61.0  # expire command

            orig_job_lock = b._job_lock
            lock_held_before_job_lock: list[bool] = []

            @contextlib.contextmanager
            def _spy_job_lock(target_jid: str):
                # Probe from a second thread whether the calling thread currently holds b._lock.
                probe_acquired = [False]

                def _probe() -> None:
                    if b._lock.acquire(blocking=False):
                        probe_acquired[0] = True
                        b._lock.release()

                t = threading.Thread(target=_probe)
                t.start()
                t.join(timeout=2.0)
                lock_held_before_job_lock.append(not probe_acquired[0])
                with orig_job_lock(target_jid):
                    yield

            with mock.patch.object(b, "_job_lock", side_effect=_spy_job_lock):
                hb = b.companion_heartbeat(device_id=dev_id)

            self.assertTrue(hb["ok"])
            self.assertEqual(len(hb["jobs"]), 1)
            self.assertEqual(hb["jobs"][0]["pendingCommand"]["status"], "rejected")
            self.assertEqual(hb["jobs"][0]["status"], "failed")
            self.assertEqual(lock_held_before_job_lock, [False])

    def test_endpoint_resume_handoff_failed_report_attribution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, _b, base, _get_h, comp_hdrs, jid, _target = self._start_paired_http_server(
                Path(tmp), target_name="ResumeHandoffAttr"
            )
            try:
                payload = b"ABCD"
                sha = hashlib.sha256(payload).hexdigest()
                # run-A creates the session and uploads byte 0 (1 byte).
                st_p, plan_a = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-A",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_p, plan_a["ok"]), (200, True))
                sid_a = plan_a["sessionId"]
                st_c, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid_a,
                        "relPath": "resume.bin",
                        "offset": 0,
                        "dataBase64": base64.b64encode(payload[:1]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[:1]).hexdigest(),
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c, 200)

                # run-B takes over the same session in companion's real sequence: scanning -> resuming.
                st_s, _ = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "scanning", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual(st_s, 200)
                st_r, _ = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "resuming", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual(st_r, 200)

                # Late failed report from run-A must be ignored; session remains resumable at offset 1.
                st_fa, doc_fa = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-A", "lastSyncAt": "A 迟到失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fa, 200)
                self.assertTrue(doc_fa.get("ignored"))
                self.assertEqual(doc_fa["job"]["phase"], "resuming")
                self.assertEqual(doc_fa["job"]["runId"], "run-B")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess:
                    sess_doc = json.loads(r_sess.read().decode("utf-8"))
                self.assertIsNotNone(sess_doc["session"])
                self.assertEqual(sess_doc["session"]["sessionId"], sid_a)
                self.assertEqual(sess_doc["session"]["uploadedOffsets"].get("resume.bin"), 1)

                # Failed report from current runner run-B must be accepted and clear uncommitted session.
                st_fb, doc_fb = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-B", "lastSyncAt": "B 续传失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fb, 200)
                self.assertFalse(doc_fb.get("ignored", False))
                self.assertEqual(doc_fb["job"]["status"], "failed")
                self.assertEqual(doc_fb["job"]["phase"], "failed")
                self.assertEqual(doc_fb["job"]["runId"], "run-B")
                self.assertFalse(doc_fb["job"]["serverConfirmedCompleted"])
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess2:
                    sess_doc2 = json.loads(r_sess2.read().decode("utf-8"))
                self.assertIsNone(sess_doc2["session"])

                # Legacy compatibility: failed report without runId is still accepted and cleans uncommitted session.
                st_pc, plan_c = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-C",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_pc, plan_c["ok"]), (200, True))
                st_fn, doc_fn = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "lastSyncAt": "无 runId 兼容失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_fn, 200)
                self.assertFalse(doc_fn.get("ignored", False))
                self.assertEqual(doc_fn["job"]["status"], "failed")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/session?jobId={jid}", headers=comp_hdrs),
                    timeout=5,
                ) as r_sess3:
                    sess_doc3 = json.loads(r_sess3.read().decode("utf-8"))
                self.assertIsNone(sess_doc3["session"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_endpoint_late_failed_report_after_resumed_commit_preserves_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            srv, _b, base, _get_h, comp_hdrs, jid, host_target = self._start_paired_http_server(
                Path(tmp), target_name="PostCommitLateFail"
            )
            try:
                payload = b"ABCD"
                sha = hashlib.sha256(payload).hexdigest()
                # run-A creates session and uploads byte 0.
                st_p, plan_a = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {
                        "jobId": jid,
                        "files": [{"relPath": "resume.bin", "size": len(payload), "sha256": sha}],
                        "mode": "full",
                        "runId": "run-A",
                    },
                    comp_hdrs,
                )
                self.assertEqual((st_p, plan_a["ok"]), (200, True))
                sid = plan_a["sessionId"]
                st_c1, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid,
                        "relPath": "resume.bin",
                        "offset": 0,
                        "dataBase64": base64.b64encode(payload[:1]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[:1]).hexdigest(),
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c1, 200)

                # run-B resumes, uploads remaining 3 bytes, commits, and reports completed.
                self.assertEqual(
                    _http_post_json(
                        f"{base}/api/companion/job-state",
                        {"jobId": jid, "phase": "scanning", "runId": "run-B"},
                        comp_hdrs,
                    )[0],
                    200,
                )
                self.assertEqual(
                    _http_post_json(
                        f"{base}/api/companion/job-state",
                        {"jobId": jid, "phase": "resuming", "runId": "run-B"},
                        comp_hdrs,
                    )[0],
                    200,
                )
                st_c2, _ = _http_post_json(
                    f"{base}/api/jobs/chunk",
                    {
                        "jobId": jid,
                        "sessionId": sid,
                        "relPath": "resume.bin",
                        "offset": 1,
                        "dataBase64": base64.b64encode(payload[1:]).decode("ascii"),
                        "chunkSha256": hashlib.sha256(payload[1:]).hexdigest(),
                        "fileSha256": sha,
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_c2, 200)
                st_cm, cm_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid},
                    comp_hdrs,
                )
                self.assertEqual((st_cm, cm_doc["ok"]), (200, True))
                self.assertEqual(cm_doc["job"]["status"], "completed")
                self.assertTrue(cm_doc["job"]["serverConfirmedCompleted"])

                st_done, done_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "completed", "runId": "run-B"},
                    comp_hdrs,
                )
                self.assertEqual((st_done, done_doc["job"]["status"]), (200, "completed"))
                self.assertTrue(done_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual((host_target / "resume.bin").read_bytes(), payload)

                # Late completed_with_warnings report from run-A must be ignored and must not flip runId or confirmed state.
                st_warn, warn_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {
                        "jobId": jid,
                        "phase": "completed_with_warnings",
                        "runId": "run-A",
                        "lastSyncAt": "A 提交后迟到部分完成",
                        "reportSummary": {"backedUp": 1, "failed": 1},
                    },
                    comp_hdrs,
                )
                self.assertEqual(st_warn, 200)
                self.assertTrue(warn_doc.get("ignored"))
                self.assertEqual(warn_doc["job"]["status"], "completed")
                self.assertEqual(warn_doc["job"]["phase"], "completed")
                self.assertTrue(warn_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual(warn_doc["job"]["runId"], "run-B")

                # Subsequent late failed report from run-A must still be ignored and must not alter confirmed completed state.
                st_late, late_doc = _http_post_json(
                    f"{base}/api/companion/job-state",
                    {"jobId": jid, "phase": "failed", "runId": "run-A", "lastSyncAt": "A 提交后迟到失败"},
                    comp_hdrs,
                )
                self.assertEqual(st_late, 200)
                self.assertTrue(late_doc.get("ignored"))
                self.assertEqual(late_doc["job"]["status"], "completed")
                self.assertEqual(late_doc["job"]["phase"], "completed")
                self.assertTrue(late_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual(late_doc["job"]["runId"], "run-B")

                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/companion/jobs", headers=comp_hdrs),
                    timeout=5,
                ) as r_jobs:
                    jobs_doc = json.loads(r_jobs.read().decode("utf-8"))
                self.assertEqual(len(jobs_doc["jobs"]), 1)
                self.assertEqual(jobs_doc["jobs"][0]["status"], "completed")
                self.assertTrue(jobs_doc["jobs"][0]["serverConfirmedCompleted"])
                self.assertEqual(jobs_doc["jobs"][0]["runId"], "run-B")
                self.assertEqual((host_target / "resume.bin").read_bytes(), payload)
            finally:
                srv.shutdown()
                srv.server_close()

if __name__ == "__main__":
    unittest.main()
