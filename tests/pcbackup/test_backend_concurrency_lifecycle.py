"""Staging parent safety during list/delete/recreate and device revocation serialization with inflight commits."""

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


class PcBackupConcurrencyLifecycleTest(PcBackupBackendTestCase):
    def test_list_jobs_does_not_remove_active_staging_parent_during_first_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/FirstUploadRace"
            jid = b.create_job(
                pc_name="RacePC",
                source_path=r"C:\Race",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            host_target = pool_mount / "u10001" / "data" / "FirstUploadRace"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            # Case 1: Empty staging parent created just before session subdir creation; list_jobs runs in between.
            data1 = b"first-upload-payload"
            sha1 = hashlib.sha256(data1).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "first.bin", "size": len(data1), "sha256": sha1}],
                mode="full",
                run_id="run-first-upload-1",
            )
            orig_ensure_root = PcBackupBackend._ensure_target_staging_root
            list_calls = 0

            def _ensure_root_then_list(host_target_root: Path) -> Path:
                nonlocal list_calls
                created = orig_ensure_root(host_target_root)
                list_calls += 1
                b.list_jobs()
                return created

            with mock.patch.object(PcBackupBackend, "_ensure_target_staging_root", staticmethod(_ensure_root_then_list)):
                b.upload_chunk(
                    job_id=jid,
                    session_id=p1["sessionId"],
                    rel_path="first.bin",
                    offset=0,
                    chunk_bytes=data1,
                    chunk_sha256=sha1,
                    file_sha256=sha1,
                )
            self.assertEqual(list_calls, 1)
            c1 = b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])
            self.assertEqual(c1["manifestGeneration"], 1)
            self.assertEqual((host_target / "first.bin").read_bytes(), data1)
            self.assertFalse(stg_root.exists())

            # Case 2: Both orphan sibling subdir and pendingStagingCleanup target the same parent;
            # list_jobs cleans abandoned subdirs but must not remove the parent directory mid-upload.
            data2 = b"second-upload-payload"
            sha2 = hashlib.sha256(data2).hexdigest()
            p2 = b.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "first.bin", "size": len(data1), "sha256": sha1},
                    {"relPath": "second.bin", "size": len(data2), "sha256": sha2},
                ],
                mode="full",
                run_id="run-first-upload-2",
            )
            orphan_sid = "sync-orphan00000001"
            pending_sid = "sync-pending0000002"
            (stg_root / orphan_sid).mkdir(parents=True, exist_ok=True)
            (stg_root / pending_sid).mkdir(parents=True, exist_ok=True)
            with b._lock:
                b._state["pendingStagingCleanup"] = [pending_sid]
                b._state["pendingStagingTargets"] = {pending_sid: target_logical}
                b._persist_locked()

            with mock.patch.object(PcBackupBackend, "_ensure_target_staging_root", staticmethod(_ensure_root_then_list)):
                b.upload_chunk(
                    job_id=jid,
                    session_id=p2["sessionId"],
                    rel_path="second.bin",
                    offset=0,
                    chunk_bytes=data2,
                    chunk_sha256=sha2,
                    file_sha256=sha2,
                )
            self.assertEqual(list_calls, 2)
            self.assertFalse((stg_root / orphan_sid).exists())
            self.assertFalse((stg_root / pending_sid).exists())
            self.assertEqual(b._state.get("pendingStagingCleanup"), [])
            c2 = b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual(c2["manifestGeneration"], 2)
            self.assertEqual((host_target / "second.bin").read_bytes(), data2)
            self.assertFalse(stg_root.exists())

    def test_failed_revoke_preserves_another_devices_terminal_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            kwargs = dict(state_dir=root / "state", pool_mount=pool, owner_id="u10001")
            b = PcBackupBackend(**kwargs)
            dev_a, dev_b = [
                self._pair_test_device(b, label=name, source_id="src-docs", source_path=r"D:\Docs")
                for name in ("Alpha", "Beta")
            ]
            target = "/nas/pool0/u10001/data/"
            b.create_job(device_id=dev_a, source_id="src-docs", nas_target_path=target + "Alpha")
            jid = b.create_job(device_id=dev_b, source_id="src-docs", nas_target_path=target + "Beta")["id"]
            plan = b.plan_incremental_sync(job_id=jid, mode="batch", files=[
                {"relPath": "empty.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
            ])
            b.commit_incremental_sync(job_id=jid, session_id=plan["sessionId"])

            entered, release = threading.Event(), threading.Event()
            write = b._write_bounded_json

            def delay_snapshot(path, data):
                if path == b._manifest_file(jid):
                    entered.set()
                    self.assertTrue(release.wait(5))
                return write(path, data)

            with mock.patch.object(b, "_write_bounded_json", side_effect=delay_snapshot), ThreadPoolExecutor(1) as worker:
                report = worker.submit(b.report_job_state, job_id=jid, auth_device_id=dev_b,
                                       phase="completed_with_warnings", report_summary={"backedUp": 1, "skipped": 1})
                try:
                    self.assertTrue(entered.wait(5))
                    with mock.patch.object(b, "_persist_locked", side_effect=OSError(errno.EIO, "disk")), self.assertRaises(OSError):
                        b.revoke_device(device_id=dev_a)
                finally:
                    release.set()
                self.assertEqual(report.result()["job"]["status"], "completed_with_warnings")
            for backend in (b, PcBackupBackend(**kwargs)):
                job = backend.list_jobs_for_device(dev_b)[0]
                self.assertEqual((job["status"], job["reportSummary"]["skipped"]), ("completed_with_warnings", 1))

    def test_revoke_device_serializes_with_inflight_commit_preserving_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            ticket = b.create_pairing(
                nas_url="https://127.0.0.1:18443",
                cert_sha256=hashlib.sha256(b"test-cert-revoke").hexdigest(),
                label="RevokePC",
            )
            bundle_b64 = ticket["pairingBundle"].split(":", 1)[1]
            bundle = json.loads(
                base64.urlsafe_b64decode(bundle_b64 + "=" * (-len(bundle_b64) % 4)).decode("utf-8")
            )
            paired = b.exchange_pairing(
                pair_code=bundle["pairCode"],
                device_name="RevokePC",
                client_version="1.2.0",
                authorized_sources=[{"sourceId": "src-1", "displayName": "Docs", "displayPath": r"C:\Docs"}],
            )
            device_id = paired["deviceId"]
            jid = b.create_job(
                device_id=device_id,
                source_id="src-1",
                nas_target_path="/nas/pool0/u10001/data/RevokeDocs",
                schedule="manual",
            )["id"]
            host_target = pool_mount / "u10001" / "data" / "RevokeDocs"
            data = b"committed-before-revoke-payload"
            sha = hashlib.sha256(data).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "doc.bin", "size": len(data), "sha256": sha}],
                mode="full",
                run_id="run-revoke-race",
                auth_device_id=device_id,
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=jid,
                session_id=sid,
                rel_path="doc.bin",
                offset=0,
                chunk_bytes=data,
                chunk_sha256=sha,
                file_sha256=sha,
                auth_device_id=device_id,
            )

            orig_verify = PcBackupBackend._stream_verify_part_file
            commit_entered = threading.Event()
            commit_release = threading.Event()
            revoke_done = threading.Event()
            commit_results: list[dict[str, Any]] = []
            revoke_results: list[dict[str, Any]] = []
            errors: list[BaseException] = []

            def _slow_verify(part_path: Path, expected_size: int) -> str:
                commit_entered.set()
                self.assertTrue(commit_release.wait(timeout=5.0))
                return orig_verify(part_path, expected_size)

            def _run_commit() -> None:
                try:
                    commit_results.append(
                        b.commit_incremental_sync(
                            job_id=jid,
                            session_id=sid,
                            auth_device_id=device_id,
                        )
                    )
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)

            def _run_revoke() -> None:
                try:
                    revoke_results.append(b.revoke_device(device_id=device_id))
                except BaseException as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    revoke_done.set()

            with mock.patch.object(PcBackupBackend, "_stream_verify_part_file", staticmethod(_slow_verify)):
                t_commit = threading.Thread(target=_run_commit)
                t_revoke = threading.Thread(target=_run_revoke)
                t_commit.start()
                try:
                    self.assertTrue(commit_entered.wait(timeout=5.0))
                    t_revoke.start()
                    self.assertFalse(
                        revoke_done.wait(timeout=0.08),
                        "revoke_device must wait for in-flight commit on the same device's job",
                    )
                    # Unrelated reads must stay responsive while revoke_device waits on the job lock
                    self.assertEqual(len(b.list_jobs()), 1)
                    self.assertEqual(len(b.list_devices()), 1)
                finally:
                    commit_release.set()
                    t_commit.join(timeout=5.0)
                    t_revoke.join(timeout=5.0)

            self.assertEqual(errors, [])
            self.assertEqual(len(commit_results), 1)
            self.assertEqual(commit_results[0]["manifestGeneration"], 1)
            self.assertEqual(len(revoke_results), 1)
            self.assertTrue(revoke_results[0]["device"]["revoked"])

            # Verify NAS files, persisted manifest, in-memory manifest, and job generation are all consistent
            self.assertEqual((host_target / "doc.bin").read_bytes(), data)
            self.assertFalse((host_target / ".xiaomi-pcbackup-staging").exists())
            disk_manifest = json.loads(b._manifest_file(jid).read_text(encoding="utf-8"))
            self.assertIn("doc.bin", disk_manifest)
            self.assertEqual(disk_manifest["doc.bin"]["sha256"], sha)
            self.assertEqual(b._manifests[jid]["doc.bin"]["sha256"], sha)
            jobs = b.list_jobs()
            self.assertEqual(jobs[0]["manifestGeneration"], 1)
            self.assertEqual(jobs[0]["status"], "completed")
            self.assertTrue(jobs[0]["deviceRevoked"])
            self.assertIsNone(b._state["jobs"][0].get("activeSessionId"))

            with self.assertRaises(SecurityBoundaryError) as ctx_rev:
                b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.bin", "size": len(data), "sha256": sha}],
                    auth_device_id=device_id,
                )
            self.assertEqual(ctx_rev.exception.code, "DEVICE_REVOKED")

    def test_delete_job_cleanup_does_not_remove_shared_staging_parent_during_recreate_first_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "st", pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/SharedRecreateTarget"
            host_target = pool_mount / "u10001" / "data" / "SharedRecreateTarget"
            stg_root = host_target / ".xiaomi-pcbackup-staging"

            old_jid = b.create_job(
                pc_name="PC-Old",
                source_path=r"C:\OldDocs",
                nas_target_path=target_logical,
                schedule="manual",
            )["id"]
            old_data = b"uncommitted-old-job-chunk"
            old_sha = hashlib.sha256(old_data).hexdigest()
            old_plan = b.plan_incremental_sync(
                job_id=old_jid,
                files=[{"relPath": "old.bin", "size": len(old_data), "sha256": old_sha}],
                mode="full",
                run_id="run-old-uncommitted",
            )
            old_sid = old_plan["sessionId"]
            b.upload_chunk(
                job_id=old_jid,
                session_id=old_sid,
                rel_path="old.bin",
                offset=0,
                chunk_bytes=old_data,
                chunk_sha256=old_sha,
                file_sha256=old_sha,
            )
            self.assertTrue((stg_root / old_sid).is_dir())

            orig_purge = b._purge_session_disk_artifacts
            orig_ensure_root = PcBackupBackend._ensure_target_staging_root
            delete_in_cleanup = threading.Event()
            allow_old_cleanup = threading.Event()
            delete_finished = threading.Event()
            delete_errors: list[BaseException] = []

            def _gated_purge(
                session_id: str,
                target_logical_arg: str | None,
                *,
                remove_empty_parent: bool = True,
            ) -> bool:
                if session_id == old_sid:
                    delete_in_cleanup.set()
                    self.assertTrue(allow_old_cleanup.wait(timeout=5.0))
                return orig_purge(
                    session_id,
                    target_logical_arg,
                    remove_empty_parent=remove_empty_parent,
                )

            def _ensure_root_then_finish_old_delete(host_target_root: Path) -> Path:
                created = orig_ensure_root(host_target_root)
                allow_old_cleanup.set()
                self.assertTrue(delete_finished.wait(timeout=5.0))
                return created

            def _run_delete() -> None:
                try:
                    b.mutate_job(job_id=old_jid, action="delete")
                except BaseException as exc:  # pragma: no cover
                    delete_errors.append(exc)
                finally:
                    delete_finished.set()

            with mock.patch.object(b, "_purge_session_disk_artifacts", side_effect=_gated_purge):
                t_delete = threading.Thread(target=_run_delete)
                t_delete.start()
                try:
                    self.assertTrue(delete_in_cleanup.wait(timeout=5.0))

                    new_jid = b.create_job(
                        pc_name="PC-New",
                        source_path=r"C:\NewDocs",
                        nas_target_path=target_logical,
                        schedule="manual",
                    )["id"]
                    new_data = b"fresh-recreated-job-payload"
                    new_sha = hashlib.sha256(new_data).hexdigest()
                    new_plan = b.plan_incremental_sync(
                        job_id=new_jid,
                        files=[{"relPath": "new.bin", "size": len(new_data), "sha256": new_sha}],
                        mode="full",
                        run_id="run-new-first-upload",
                    )
                    new_sid = new_plan["sessionId"]

                    with mock.patch.object(
                        PcBackupBackend,
                        "_ensure_target_staging_root",
                        staticmethod(_ensure_root_then_finish_old_delete),
                    ):
                        b.upload_chunk(
                            job_id=new_jid,
                            session_id=new_sid,
                            rel_path="new.bin",
                            offset=0,
                            chunk_bytes=new_data,
                            chunk_sha256=new_sha,
                            file_sha256=new_sha,
                        )
                finally:
                    allow_old_cleanup.set()
                    t_delete.join(timeout=5.0)

            self.assertEqual(delete_errors, [])
            self.assertFalse((stg_root / old_sid).exists())
            self.assertTrue((stg_root / new_sid).is_dir())

            committed = b.commit_incremental_sync(job_id=new_jid, session_id=new_sid)
            self.assertEqual(committed["manifestGeneration"], 1)
            self.assertEqual((host_target / "new.bin").read_bytes(), new_data)
            self.assertFalse((host_target / "old.bin").exists())
            # Normal commit cleanup still removes the now-empty staging parent directory.
            self.assertFalse(stg_root.exists())

if __name__ == "__main__":
    unittest.main()
