"""Windows PC Backup companion live TLS E2E sync, CLI, partial commit, and NAS error handling tests."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from companion.pcbackup import scanner
from companion.pcbackup.cli import main as companion_cli_main
from companion.pcbackup.config import parse_pairing_bundle
from companion.pcbackup.engine import CompanionController
from companion.pcbackup.tls_client import NasApiError, PinnedNasClient
from hub.native_entry import page_request
from tests._pcbackup_tls import start_live_tls_nas


class PcBackupCompanionSyncE2ETest(unittest.TestCase):
    def test_live_tls_e2e_sync_resume_modification_isolation_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "Win11"}, auth)
                self.assertEqual(pair_doc["certSha256"], nas["cert_fp"])
                bundle = pair_doc["pairingBundle"]
                pair_code = parse_pairing_bundle(bundle)["pairCode"]

                src_a = work / "pc-source-a"
                (src_a / "sub dir").mkdir(parents=True)
                (src_a / "empty.txt").write_bytes(b"")
                big_a = secrets.token_bytes(25 * 1024 + 137)
                (src_a / "sub dir" / "video.bin").write_bytes(big_a)
                (src_a / ".gitignore").write_text("*.log\n", encoding="utf-8")
                (src_a / "temp.tmp").write_text("ignore", encoding="utf-8")
                (src_a / "keep_dot_del.del").write_text("del", encoding="utf-8")

                ctrl = CompanionController(data_dir=work / "comp-a", chunk_size_bytes=8192, batch_file_limit=5, retry_delays=(0.05,))
                try:
                    snap = ctrl.pair_with_bundle(bundle, device_name="PC-Alpha")
                    dev_a_id = snap["deviceId"]
                    raw_dev_token = ctrl.secrets_store.load_token(expected_device_id=dev_a_id) or ""
                    self.assertTrue(raw_dev_token)

                    # Replaying single-use bundle MUST fail
                    ctrl_replay = CompanionController(data_dir=work / "comp-replay")
                    try:
                        with self.assertRaises(NasApiError) as ctx_rep:
                            ctrl_replay.pair_with_bundle(bundle, device_name="Replay")
                        self.assertEqual(ctx_rep.exception.status, 401)
                    finally:
                        ctrl_replay.close()

                    auth_src = ctrl.authorize_directory(src_a, label="StudioA")
                    sid_a = auth_src["sourceId"]
                    ctrl.refresh_from_nas()

                    job = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": dev_a_id, "sourceId": sid_a, "nasTargetPath": "/nas/pool0/u10001/data/PcAlphaSync", "schedule": "6h"},
                        auth,
                    )["job"]
                    jid = job["id"]

                    # Log out admin web session completely; companion bearer sync MUST work independently
                    nas["admin_logout"](auth)

                    # A companion bearer can sync through LAN HTTPS only on its allowed routes.
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        nas["https_open"](urllib.request.Request(
                            nas["hub_base"] + "/apps/pcbackup/api/status",
                            headers={"Authorization": f"Bearer {raw_dev_token}"},
                        ), timeout=5)
                    self.assertEqual(denied.exception.code, 403)
                    denied.exception.close()
                    inst = nas["installer"]
                    status, _, _ = page_request(
                        {"USER": "u10001", "REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": f"Bearer {raw_dev_token}",
                         "REQUEST_URI": "/plugin/10001/pluginhub/apps/pcbackup/api/companion/jobs"},
                        io.BytesIO(), nas["access"], inst.state_dir, nas_root=inst.root, companion_auth_mode=True,
                    )
                    self.assertEqual(status, 403)

                    res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(len(res1), 1)
                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")  # .del was skipped with explicit issue
                    nas_target = nas["pool_mount"] / "u10001" / "data" / "PcAlphaSync"
                    self.assertEqual((nas_target / "empty.txt").read_bytes(), b"")
                    self.assertEqual((nas_target / "sub dir" / "video.bin").read_bytes(), big_a)
                    self.assertEqual((nas_target / ".gitignore").read_text(encoding="utf-8"), "*.log\n")
                    self.assertFalse((nas_target / "temp.tmp").exists())
                    self.assertFalse((nas_target / "keep_dot_del.del").exists())

                    # Incremental 2nd run: all unchanged
                    res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["summary"]["backedUp"], 0)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 3)

                    # Non-destructive guarantee: delete locally on PC -> NAS backup stays intact!
                    (src_a / "empty.txt").unlink()
                    res3 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(res3[0]["phase"], ("completed", "completed_with_warnings"))
                    self.assertTrue((nas_target / "empty.txt").is_file())

                    # Interrupted upload -> resume via GET /api/jobs/session (never re-uploading offset 0)
                    resumable_bytes = secrets.token_bytes(24 * 1024 + 55)
                    res_sha = hashlib.sha256(resumable_bytes).hexdigest()
                    (src_a / "resume.bin").write_bytes(resumable_bytes)
                    cl = ctrl._make_client()
                    pl = cl.plan_batch(job_id=jid, files=[{"relPath": "resume.bin", "size": len(resumable_bytes), "sha256": res_sha}], run_id="run-partial1")
                    cl.upload_chunk(job_id=jid, session_id=pl["sessionId"], rel_path="resume.bin", offset=0, chunk_bytes=resumable_bytes[:8192], file_sha256=res_sha)

                    seen_offsets: list[tuple[str, int]] = []
                    orig_up = nas["backend"].upload_chunk

                    def _spy_upload(*a: Any, **kw: Any) -> dict[str, Any]:
                        seen_offsets.append((str(kw.get("rel_path")), int(kw.get("offset", -1))))
                        return orig_up(*a, **kw)

                    with mock.patch.object(nas["backend"], "upload_chunk", side_effect=_spy_upload):
                        res4 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertIn(("resume.bin", 8192), seen_offsets)
                    self.assertNotIn(("resume.bin", 0), seen_offsets)
                    self.assertEqual((nas_target / "resume.bin").read_bytes(), resumable_bytes)
                    self.assertEqual(res4[0]["summary"]["backedUp"], 1)

                    # Mid-upload source modification guard (no cross-version splicing; sibling succeeds)
                    (src_a / "mutating.bin").write_bytes(b"A" * 20480)
                    (src_a / "sibling.bin").write_bytes(b"S" * 1024)
                    orig_client_up = PinnedNasClient.upload_chunk
                    mutated_once = [False]

                    def _mutate_after_first(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        out = orig_client_up(self_c, **kw)
                        if kw.get("rel_path") == "mutating.bin" and kw.get("offset") == 0 and not mutated_once[0]:
                            mutated_once[0] = True
                            (src_a / "mutating.bin").write_bytes(b"B" * 20480)
                        return out

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _mutate_after_first):
                        res5 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertGreaterEqual(res5[0]["summary"]["failed"], 1)
                    self.assertEqual((nas_target / "sibling.bin").read_bytes(), b"S" * 1024)
                    self.assertFalse((nas_target / "mutating.bin").exists())
                    # Remove mutating file or settle next run cleanly
                    (src_a / "mutating.bin").unlink()

                    # Multi-batch test: 12 files across 3 batches (batch_file_limit=5) + 2 workers
                    for idx in range(12):
                        (src_a / f"batch_{idx:02d}.txt").write_text(f"batch-payload-{idx}", encoding="utf-8")
                    res6 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res6[0]["summary"]["backedUp"], 12)
                    self.assertTrue((nas_target / "batch_11.txt").is_file())

                    # Local pause rejects remote Hub Web trigger
                    auth2 = nas["admin_login"]()
                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth2)
                    ctrl.set_local_paused(jid, True)
                    res_p = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_p[0]["phase"], "paused")
                    ctrl.set_local_paused(jid, False)

                    # Cross-device isolation (Device B cannot access Device A's job)
                    pair_b = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "WinB"}, auth2)
                    ctrl_b = CompanionController(data_dir=work / "comp-b")
                    try:
                        ctrl_b.pair_with_bundle(pair_b["pairingBundle"], device_name="PC-Beta")
                        with self.assertRaises(NasApiError) as ctx_b:
                            ctrl_b._make_client().get_resumable_session(jid)
                        self.assertEqual(ctx_b.exception.status, 403)
                    finally:
                        ctrl_b.close()

                    # A separate CLI process revokes the source during a real multi-chunk upload.
                    (src_a / "revoked.bin").write_bytes(b"R" * (3 * ctrl.chunk_size_bytes))
                    sent_offsets = []

                    def revoke_after_chunk(client: PinnedNasClient, **kwargs: Any) -> dict[str, Any]:
                        result = orig_client_up(client, **kwargs)
                        if kwargs["rel_path"] == "revoked.bin":
                            sent_offsets.append(kwargs["offset"])
                            if kwargs["offset"] == 0:
                                subprocess.run(
                                    [sys.executable, "-m", "companion.pcbackup", "--data-dir", str(work / "comp-a"),
                                     "revoke-dir", "--source-id", sid_a],
                                    check=True, capture_output=True, timeout=30,
                                )
                        return result

                    with mock.patch.object(PinnedNasClient, "upload_chunk", revoke_after_chunk):
                        interrupted = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(interrupted[0]["phase"], "failed")
                    self.assertEqual(sent_offsets, [0])
                    self.assertFalse((nas_target / "revoked.bin").exists())
                    res_rev_src = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_rev_src[0]["phase"], "failed")
                    self.assertTrue((nas_target / "batch_00.txt").is_file())

                    # Revoking Device A on Hub rejects subsequent calls (401 DEVICE_REVOKED), NAS files preserved
                    nas["admin_post"]("/api/companion/devices/revoke", {"deviceId": dev_a_id}, auth2)
                    with self.assertRaises(NasApiError) as ctx_dev:
                        ctrl.refresh_from_nas()
                    self.assertEqual(ctx_dev.exception.error_code, "DEVICE_REVOKED")
                    self.assertTrue((nas_target / "resume.bin").read_bytes() == resumable_bytes)

                    # Secret redaction in companion.log
                    log_text = ctrl.paths.log_file.read_text(encoding="utf-8") if ctrl.paths.log_file.is_file() else ""
                    self.assertNotIn(raw_dev_token, log_text)
                    self.assertNotIn(pair_code, log_text)
                finally:
                    ctrl.close()

    def test_cli_local_directory_and_job_commands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cli_dir = Path(tmp) / "cli-comp"
            source = Path(tmp) / "cli-src"
            source.mkdir()

            def run(*args: str) -> dict[str, Any]:
                with contextlib.redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(companion_cli_main(["--data-dir", str(cli_dir), *args, "--json"]), 0)
                return json.loads(output.getvalue())

            run("authorize-dir", "--path", str(source))
            listed = run("list-dirs")["authorizedSources"]
            self.assertEqual([item["rootPath"] for item in listed], [str(source.resolve())])
            run("pause", "--job-id", "pc-job-1")
            self.assertEqual(run("status")["localPausedJobs"], ["pc-job-1"])
            run("resume", "--job-id", "pc-job-1")
            self.assertEqual(run("status")["localPausedJobs"], [])
            self.assertEqual(run("unpair")["connectionState"], "unpaired")

    def test_batch_partial_commit_avoids_reuploading_healthy_files(self) -> None:
        from companion.pcbackup import engine as companion_engine

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "PartialPC"}, auth)
                src = work / "pc-partial"
                src.mkdir(parents=True)
                healthy_one = secrets.token_bytes(20 * 1024)  # 3 chunks @ 8 KiB
                healthy_two = secrets.token_bytes(10 * 1024)  # 2 chunks @ 8 KiB
                locked_pst = secrets.token_bytes(12 * 1024)
                (src / "healthy_one.bin").write_bytes(healthy_one)
                (src / "healthy_two.bin").write_bytes(healthy_two)
                (src / "locked_pst.bin").write_bytes(locked_pst)

                ctrl = CompanionController(data_dir=work / "comp-partial", chunk_size_bytes=8192, batch_file_limit=10, retry_delays=(0.02,))
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinPartial")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": snap["deviceId"], "sourceId": sid, "nasTargetPath": "/nas/pool0/u10001/data/PartialBatchSync", "schedule": "6h"},
                        auth,
                    )["job"]["id"]

                    from companion.pcbackup import sync_worker as companion_sync_worker

                    upload_counts: dict[str, int] = {}
                    orig_client_up = PinnedNasClient.upload_chunk
                    orig_open = companion_sync_worker.safe_open_regular_file

                    def _spy_upload(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        rel = str(kw.get("rel_path") or "")
                        upload_counts[rel] = upload_counts.get(rel, 0) + 1
                        return orig_client_up(self_c, **kw)

                    def _locked_open(root_dir: Path, target: Path) -> tuple[int, os.stat_result]:
                        if target.name == "locked_pst.bin":
                            raise PermissionError("模拟 Outlook/OneDrive 文件占用锁定")
                        return orig_open(root_dir, target)

                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        with mock.patch.object(companion_sync_worker, "safe_open_regular_file", _locked_open):
                            res1 = ctrl.run_sync_cycle(target_job_id=jid, force=True)

                    self.assertEqual(res1[0]["phase"], "completed_with_warnings")
                    self.assertEqual(res1[0]["summary"]["backedUp"], 2)
                    self.assertEqual(res1[0]["summary"]["failed"], 1)
                    # Healthy files MUST be uploaded exactly once (no offset-0 re-upload!)
                    self.assertEqual(upload_counts.get("healthy_one.bin"), 3)
                    self.assertEqual(upload_counts.get("healthy_two.bin"), 2)
                    self.assertEqual(upload_counts.get("locked_pst.bin", 0), 0)

                    nas_dir = nas["pool_mount"] / "u10001" / "data" / "PartialBatchSync"
                    self.assertEqual((nas_dir / "healthy_one.bin").read_bytes(), healthy_one)
                    self.assertEqual((nas_dir / "healthy_two.bin").read_bytes(), healthy_two)
                    self.assertFalse((nas_dir / "locked_pst.bin").exists())

                    # Second run after releasing the lock uploads ONLY locked_pst.bin
                    upload_counts.clear()
                    with mock.patch.object(PinnedNasClient, "upload_chunk", _spy_upload):
                        res2 = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res2[0]["phase"], "completed")
                    self.assertEqual(res2[0]["summary"]["backedUp"], 1)
                    self.assertEqual(res2[0]["summary"]["unchanged"], 2)
                    self.assertEqual(upload_counts.get("healthy_one.bin", 0), 0)
                    self.assertEqual(upload_counts.get("healthy_two.bin", 0), 0)
                    self.assertEqual(upload_counts.get("locked_pst.bin"), 2)
                    self.assertEqual((nas_dir / "locked_pst.bin").read_bytes(), locked_pst)

                    # On restart after the interval, a new file is backed up without a manual trigger.
                    ctrl.close()
                    ctrl = CompanionController(data_dir=work / "comp-partial")
                    (src / "after-restart.txt").write_bytes(b"after restart")
                    with mock.patch.object(companion_engine, "time", wraps=time) as clock:
                        clock.time.return_value = time.time() + 6 * 3600 + 1
                        self.assertEqual(ctrl.run_sync_cycle()[0]["phase"], "completed")
                    self.assertEqual((nas_dir / "after-restart.txt").read_bytes(), b"after restart")
                finally:
                    ctrl.close()

    def test_nas_api_errors_report_failure_record_history_and_stop_retry_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with start_live_tls_nas(work) as nas:
                auth = nas["admin_login"]()
                pair_doc = nas["admin_post"]("/api/companion/pairings", {"nasUrl": nas["hub_base"], "label": "ErrPC"}, auth)
                src = work / "pc-err"
                src.mkdir(parents=True)
                (src / "conflict.txt").write_text("payload", encoding="utf-8")

                ctrl = CompanionController(
                    data_dir=work / "comp-err",
                    chunk_size_bytes=8192,
                    batch_file_limit=10,
                    retry_delays=(0.01,),
                )
                try:
                    snap = ctrl.pair_with_bundle(pair_doc["pairingBundle"], device_name="WinErr")
                    sid = ctrl.authorize_directory(src, label="Docs")["sourceId"]
                    ctrl.refresh_from_nas()
                    target_logical = "/nas/pool0/u10001/data/ErrSync"
                    jid = nas["admin_post"](
                        "/api/jobs",
                        {"deviceId": snap["deviceId"], "sourceId": sid, "nasTargetPath": target_logical, "schedule": "manual"},
                        auth,
                    )["job"]["id"]

                    # Initial successful sync establishes baseline run count = 1.
                    first = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(first[0]["phase"], "completed")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 1)

                    # 1) Permanent 4xx (PATH_TYPE_CONFLICT) on triggered job reports failed,
                    # rejects pendingCommand, records local history, and does not re-run on next poll.
                    nas_dir = nas["pool_mount"] / "u10001" / "data" / "ErrSync"
                    (nas_dir / "conflict.txt").unlink()
                    (nas_dir / "conflict.txt").mkdir()
                    (src / "conflict.txt").write_text("payload-updated", encoding="utf-8")

                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth)
                    cycle1 = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(len(cycle1), 1)
                    self.assertEqual(cycle1[0]["phase"], "failed")
                    self.assertEqual(cycle1[0]["errorCode"], "PATH_TYPE_CONFLICT")

                    nas_job = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    self.assertEqual(nas_job["status"], "failed")
                    self.assertEqual(nas_job["phase"], "failed")
                    self.assertEqual(nas_job["pendingCommand"]["status"], "rejected")
                    self.assertEqual(nas_job["reportSummary"]["failed"], 1)

                    runs = ctrl.cache_db.list_runs(job_id=jid, limit=20)
                    self.assertEqual(len(runs), 2)
                    failed_runs = [r for r in runs if r["phase"] == "failed"]
                    self.assertEqual(len(failed_runs), 1)
                    self.assertIn("PATH_TYPE_CONFLICT", failed_runs[0]["summary"]["issues"][0]["reason"])

                    # Next scheduled poll with force=False must NOT re-execute the rejected command.
                    cycle2 = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(cycle2, [])

                    # Restore NAS path before testing 5xx and secondary report failure.
                    (nas_dir / "conflict.txt").rmdir()

                    # 2) Retry-exhausted 5xx reports failure and rejects pendingCommand.
                    nas["admin_post"]("/api/jobs/action", {"jobId": jid, "action": "trigger"}, auth)
                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=500, error_code="INTERNAL_ERROR", message="NAS 临时异常"),
                    ):
                        res_5xx = ctrl.run_sync_cycle(force=False)
                    self.assertEqual(len(res_5xx), 1)
                    self.assertEqual(res_5xx[0]["phase"], "failed")
                    self.assertEqual(res_5xx[0]["errorCode"], "INTERNAL_ERROR")
                    nas_job_5xx = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    self.assertEqual(nas_job_5xx["status"], "failed")
                    self.assertEqual(nas_job_5xx["pendingCommand"]["status"], "rejected")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 3)
                    self.assertEqual(ctrl.run_sync_cycle(force=False), [])

                    # 3) Secondary failure while reporting terminal error must not mask original error or skip cache_db.
                    orig_report = PinnedNasClient.report_job_state

                    def _fail_on_failed_report(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        if kw.get("phase") == "failed":
                            raise OSError("network dropped during error report")
                        return orig_report(self_c, **kw)

                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=507, error_code="INSUFFICIENT_STORAGE", message="磁盘空间不足"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _fail_on_failed_report):
                            res_sec = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_sec[0]["phase"], "failed")
                    self.assertEqual(res_sec[0]["errorCode"], "INSUFFICIENT_STORAGE")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 4)

                    # 4) JOB_PAUSED skips report_job_state(phase="failed") while recording locally.
                    report_phases: list[str] = []

                    def _spy_report(self_c: PinnedNasClient, **kw: Any) -> dict[str, Any]:
                        report_phases.append(str(kw.get("phase") or ""))
                        return orig_report(self_c, **kw)

                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=409, error_code="JOB_PAUSED", message="任务已在 NAS 暂停"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _spy_report):
                            res_paused = ctrl.run_sync_cycle(target_job_id=jid, force=True)
                    self.assertEqual(res_paused[0]["errorCode"], "JOB_PAUSED")
                    self.assertNotIn("failed", report_phases)
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 5)

                    # 5) DEVICE_REVOKED (401) sets connection_state="revoked", records local failure, skips report_job_state.
                    report_phases.clear()
                    job_snap = next(j for j in nas["backend"].list_jobs() if j["id"] == jid)
                    with mock.patch.object(
                        PinnedNasClient,
                        "plan_batch",
                        side_effect=NasApiError(status=401, error_code="DEVICE_REVOKED", message="设备已吊销"),
                    ):
                        with mock.patch.object(PinnedNasClient, "report_job_state", _spy_report):
                            res_rev = ctrl.sync_single_job(job_snap)
                    self.assertEqual(res_rev["errorCode"], "DEVICE_REVOKED")
                    self.assertNotIn("failed", report_phases)
                    self.assertEqual(ctrl.get_snapshot()["connectionState"], "revoked")
                    self.assertEqual(len(ctrl.cache_db.list_runs(job_id=jid, limit=20)), 6)
                finally:
                    ctrl.close()

if __name__ == "__main__":
    unittest.main()
