"""Batched 50k sync, owner identity, dir-to-file ownership, zero-byte commits, partial commits, and full-verify tests."""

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


class PcBackupBatchesZeroByteTest(PcBackupBackendTestCase):
    def test_batched_non_destructive_sync_50k_manifest_and_session_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(pc_name="ScalePC", source_path=r"D:\Big", nas_target_path="/nas/pool0/u10001/data/ScaleDest")["id"]
            dest = pool_mount / "u10001/data/ScaleDest"

            # Batch 1 & Batch 2 merge cleanly without deleting batch 1 files!
            f1, f2 = b"file-one-bytes", b"file-two-bytes"
            h1, h2 = hashlib.sha256(f1).hexdigest(), hashlib.sha256(f2).hexdigest()
            p1 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "b1/one.txt", "size": len(f1), "sha256": h1}], mode="batch", run_id="run-001")
            self.assertEqual(p1["deletedPaths"], [])
            b.upload_chunk(job_id=jid, session_id=p1["sessionId"], rel_path="b1/one.txt", offset=0, chunk_bytes=f1, chunk_sha256=h1, file_sha256=h1)
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            p2 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "b2/two.txt", "size": len(f2), "sha256": h2}], mode="batch", run_id="run-001")
            self.assertEqual(p2["deletedPaths"], [])
            b.upload_chunk(job_id=jid, session_id=p2["sessionId"], rel_path="b2/two.txt", offset=0, chunk_bytes=f2, chunk_sha256=h2, file_sha256=h2)
            b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"])
            self.assertEqual(((dest / "b1/one.txt").read_bytes(), (dest / "b2/two.txt").read_bytes()), (f1, f2))
            self.assertFalse((dest / "b1/one.txt.del").exists())

            # Mid-file resume + idempotent chunk replay + conflict rejection + file version guard
            big_payload = b"0123456789ABCDEF" * 2048
            big_sha = hashlib.sha256(big_payload).hexdigest()
            p3 = b.plan_incremental_sync(job_id=jid, files=[{"relPath": "big/resumable.bin", "size": len(big_payload), "sha256": big_sha}], mode="batch", run_id="run-002")
            s3 = p3["sessionId"]
            half = len(big_payload) // 2
            b.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=big_payload[:half], file_sha256=big_sha)

            # Simulate restart
            b_restarted = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            sess_res = b_restarted.get_resumable_session(job_id=jid)["session"]
            self.assertIsNotNone(sess_res)
            self.assertEqual(sess_res["uploadedOffsets"]["big/resumable.bin"], half)

            # Idempotent replay of exact first half succeeds; corrupted replay fails 409 CHUNK_CONFLICT
            rep = b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=big_payload[:half], file_sha256=big_sha)
            self.assertTrue(rep["idempotentReplay"])
            with self.assertRaises(SecurityBoundaryError) as ctx_conf:
                b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=0, chunk_bytes=b"Z" * half, file_sha256=big_sha)
            self.assertEqual(ctx_conf.exception.code, "CHUNK_CONFLICT")
            with self.assertRaises(SecurityBoundaryError) as ctx_ver:
                b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=half, chunk_bytes=big_payload[half:], file_sha256="f" * 64)
            self.assertEqual(ctx_ver.exception.code, "FILE_VERSION_CONFLICT")

            b_restarted.upload_chunk(job_id=jid, session_id=s3, rel_path="big/resumable.bin", offset=half, chunk_bytes=big_payload[half:], file_sha256=big_sha)
            b_restarted.commit_incremental_sync(job_id=jid, session_id=s3)
            self.assertEqual((dest / "big/resumable.bin").read_bytes(), big_payload)

            # 50,000-entry manifest scalability check (persists & reloads cleanly)
            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k = {f"d{idx // 500}/f_{idx:05d}.txt": {"size": 0, "sha256": empty_sha} for idx in range(50_000)}
            b_restarted._manifests[jid] = entries_50k
            b_restarted._write_bounded_json(b_restarted._manifest_file(jid), entries_50k)
            b_50k = PcBackupBackend(state_dir=root / "batch-st", pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(len(b_50k._manifests[jid]), 50_000)

    def test_new_backup_paths_apply_existing_owner_identity_without_touching_old_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            already=root/"existing"
            already.mkdir()
            digest = hashlib.sha256(b"").hexdigest()
            if os.name == "posix":
                with mock.patch("os.fchown") as fchown:
                    dest=PcBackupBackend._verify_safe_subpath(root,"existing/new/file",owner_ids=(1234,5678))
                    fchown.assert_called_once()
                    self.assertEqual(fchown.call_args.args[1:],(1234,5678))
                    fchown.reset_mock()
                    PcBackupBackend._stream_atomic_replace(None,dest,0,digest,owner_ids=(1234,5678))
                    fchown.assert_called_once()
                    self.assertEqual(fchown.call_args.args[1:],(1234,5678))
            else:
                # The Windows test backend uses the commit path without POSIX owner IDs.
                dest=PcBackupBackend._verify_safe_subpath(root,"existing/new/file")
                PcBackupBackend._stream_atomic_replace(None,dest,0,digest)
            self.assertEqual(dest, already / "new" / "file")
            self.assertEqual(dest.read_bytes(), b"")

    def test_batch_dir_to_file_removes_old_descendant_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state", pool_mount=pool, owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            for rel,data in (("folder/old.bin", b"old"), ("folder", b"new")):
                plan = b.plan_incremental_sync(job_id=jid, files=[{"relPath":rel,"size":len(data),"sha256":hashlib.sha256(data).hexdigest()}], mode="batch")
                b.upload_chunk(job_id=jid,session_id=plan["sessionId"],rel_path=rel,offset=0,chunk_bytes=data)
                b.commit_incremental_sync(job_id=jid,session_id=plan["sessionId"])
            self.assertEqual(set(b._manifests[jid]), {"folder"})
            self.assertEqual((pool/"u10001/data/Backup/folder").read_bytes(), b"new")

    def test_resumable_unmounted_pool_does_not_erase_offsets_and_replan_cleans_parts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            data = b"part"
            files = [{"relPath":"one","size":8,"sha256":hashlib.sha256(b"partpart").hexdigest()}]
            sid = b.plan_incremental_sync(job_id=jid,files=files)["sessionId"]
            b.upload_chunk(job_id=jid,session_id=sid,rel_path="one",offset=0,chunk_bytes=data)
            with mock.patch.object(b.sandbox,"is_pool_ready",return_value=False):
                with self.assertRaises(SecurityBoundaryError):
                    b.get_resumable_session(job_id=jid)
            self.assertEqual(b.get_resumable_session(job_id=jid)["session"]["uploadedOffsets"], {"one":4})
            old = pool/"u10001/data/Backup/.xiaomi-pcbackup-staging"/sid
            self.assertTrue(old.exists())
            b.plan_incremental_sync(job_id=jid,files=files)
            self.assertFalse(old.exists())

    def test_zero_byte_only_commit_can_reconcile_interruption_after_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid = b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            sid = b.plan_incremental_sync(job_id=jid,files=[{"relPath":"empty","size":0,"sha256":hashlib.sha256(b"").hexdigest()}])["sessionId"]
            original = os.replace
            def interrupted(src,dest,*args,**kwargs):
                result = original(src,dest,*args,**kwargs)
                if Path(dest).name=="empty":
                    raise KeyboardInterrupt()
                return result
            with mock.patch("os.replace",side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    b.commit_incremental_sync(job_id=jid,session_id=sid)
            recovered = PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            self.assertTrue(recovered.commit_incremental_sync(job_id=jid,session_id=sid)["ok"])
            self.assertEqual((pool/"u10001/data/Backup/empty").read_bytes(),b"")

    def test_zero_byte_copy_fallback_reconciles_only_recorded_file_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            pool=root/"pool"
            (pool/"u10001/data").mkdir(parents=True)
            b=PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            jid=b.create_job(pc_name="PC",source_path=r"C:\Data",nas_target_path="/nas/pool0/u10001/data/Backup")["id"]
            sid=b.plan_incremental_sync(job_id=jid,files=[{"relPath":"empty","size":0,"sha256":hashlib.sha256(b"").hexdigest()}])["sessionId"]
            original=os.replace
            def interrupted(src,dest,*args,**kwargs):
                if Path(dest).name=="empty" and Path(src).suffix==".part":
                    raise OSError(errno.EXDEV,"synthetic cross-directory restriction")
                value=original(src,dest,*args,**kwargs)
                if Path(dest).name=="empty":
                    raise KeyboardInterrupt()
                return value
            with mock.patch("os.replace",side_effect=interrupted):
                with self.assertRaises(KeyboardInterrupt):
                    b.commit_incremental_sync(job_id=jid,session_id=sid)
            recovered=PcBackupBackend(state_dir=root/"state",pool_mount=pool,owner_id="u10001")
            self.assertTrue(recovered.commit_incremental_sync(job_id=jid,session_id=sid)["ok"])

    def test_batch_partial_commit_exclude_rel_paths_and_full_mode_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            b = PcBackupBackend(state_dir=root / "pc-st", pool_mount=pool_mount, owner_id="u10001")
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=b,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            start_test_server(srv)
            try:
                base, _get_h, post_h = _bootstrap_http_tokens(srv.server_address[1])
                jid = b.create_job(pc_name="PartialPC", source_path=r"D:\Work", nas_target_path="/nas/pool0/u10001/data/PartialDest")["id"]
                dest = pool_mount / "u10001/data/PartialDest"

                # Commit prev.txt first so we verify excluded modified files preserve prior NAS copy + manifest
                prev_v1 = b"prev-committed-v1"
                prev_v1_sha = hashlib.sha256(prev_v1).hexdigest()
                p_init = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "prev.txt", "size": len(prev_v1), "sha256": prev_v1_sha}],
                    mode="batch",
                    run_id="run-init",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p_init["sessionId"],
                    rel_path="prev.txt",
                    offset=0,
                    chunk_bytes=prev_v1,
                    chunk_sha256=prev_v1_sha,
                    file_sha256=prev_v1_sha,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p_init["sessionId"])

                healthy_bytes = b"healthy-new-file-content"
                healthy_sha = hashlib.sha256(healthy_bytes).hexdigest()
                locked_bytes = b"locked-never-uploaded"
                locked_sha = hashlib.sha256(locked_bytes).hexdigest()
                prev_v2 = b"prev-v2-failed-midway"
                prev_v2_sha = hashlib.sha256(prev_v2).hexdigest()

                p_batch = b.plan_incremental_sync(
                    job_id=jid,
                    files=[
                        {"relPath": "healthy.txt", "size": len(healthy_bytes), "sha256": healthy_sha},
                        {"relPath": "locked.txt", "size": len(locked_bytes), "sha256": locked_sha},
                        {"relPath": "prev.txt", "size": len(prev_v2), "sha256": prev_v2_sha},
                    ],
                    mode="batch",
                    run_id="run-partial",
                )
                sid_batch = p_batch["sessionId"]
                b.upload_chunk(
                    job_id=jid,
                    session_id=sid_batch,
                    rel_path="healthy.txt",
                    offset=0,
                    chunk_bytes=healthy_bytes,
                    chunk_sha256=healthy_sha,
                    file_sha256=healthy_sha,
                )
                # Leave a partial .part for locked.txt to verify session cleanup removes excluded .part too
                b.upload_chunk(
                    job_id=jid,
                    session_id=sid_batch,
                    rel_path="locked.txt",
                    offset=0,
                    chunk_bytes=locked_bytes[:5],
                    file_sha256=locked_sha,
                )

                # Non-member path in excludeRelPaths MUST fail 400
                st_bad_member, bad_member_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid_batch, "excludeRelPaths": ["unknown.txt"]},
                    post_h,
                )
                self.assertEqual((st_bad_member, bad_member_doc["errorCode"]), (400, "INVALID_EXCLUDE_PATHS"))

                # Partial commit excluding locked.txt + prev.txt commits healthy.txt cleanly
                st_ok, ok_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": sid_batch, "excludeRelPaths": ["locked.txt", "prev.txt"]},
                    post_h,
                )
                self.assertEqual((st_ok, ok_doc["ok"]), (200, True))
                self.assertEqual(ok_doc["job"]["phase"], "completed_with_warnings")
                self.assertFalse(ok_doc["job"]["serverConfirmedCompleted"])
                self.assertEqual((dest / "healthy.txt").read_bytes(), healthy_bytes)
                self.assertFalse((dest / "locked.txt").exists())
                self.assertEqual((dest / "prev.txt").read_bytes(), prev_v1)
                self.assertIn("healthy.txt", b._manifests[jid])
                self.assertNotIn("locked.txt", b._manifests[jid])
                self.assertEqual(b._manifests[jid]["prev.txt"]["sha256"], prev_v1_sha)
                staging_dir = dest / ".xiaomi-pcbackup-staging" / sid_batch
                self.assertFalse(staging_dir.exists())

                # Full mode carrying excludeRelPaths MUST return 400
                p_full = b.plan_incremental_sync(
                    job_id=jid,
                    files=[
                        {"relPath": "healthy.txt", "size": len(healthy_bytes), "sha256": healthy_sha},
                        {"relPath": "prev.txt", "size": len(prev_v1), "sha256": prev_v1_sha},
                        {"relPath": "full_only.txt", "size": len(locked_bytes), "sha256": locked_sha},
                    ],
                    mode="full",
                    run_id="run-full",
                )
                st_full_ex, full_ex_doc = _http_post_json(
                    f"{base}/api/jobs/commit",
                    {"jobId": jid, "sessionId": p_full["sessionId"], "excludeRelPaths": ["full_only.txt"]},
                    post_h,
                )
                self.assertEqual((st_full_ex, full_ex_doc["errorCode"]), (400, "INVALID_COMMIT_OPTIONS"))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_plan_full_verify_validation_and_corrupted_large_file_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(backend, label="VerifyPC", source_id="src-v", source_path=r"D:\Verify")
            jid = backend.create_job(
                device_id=dev_id,
                source_id="src-v",
                nas_target_path="/nas/pool0/u10001/data/FullVerifyTarget",
                schedule="manual",
            )["id"]

            original_bytes = b"V" * (128 * 1024)
            original_sha = hashlib.sha256(original_bytes).hexdigest()
            manifest_entry = {"relPath": "large.bin", "size": len(original_bytes), "sha256": original_sha}

            init_plan = backend.plan_incremental_sync(
                job_id=jid,
                files=[manifest_entry],
                mode="batch",
                run_id="run-init",
                auth_device_id=dev_id,
            )
            backend.upload_chunk(
                job_id=jid,
                session_id=init_plan["sessionId"],
                rel_path="large.bin",
                offset=0,
                chunk_bytes=original_bytes,
                chunk_sha256=original_sha,
                file_sha256=original_sha,
                auth_device_id=dev_id,
            )
            backend.commit_incremental_sync(
                job_id=jid,
                session_id=init_plan["sessionId"],
                auth_device_id=dev_id,
            )

            nas_file = pool_mount / "u10001" / "data" / "FullVerifyTarget" / "large.bin"
            corrupted_bytes = b"X" * 4096 + original_bytes[4096:]
            with nas_file.open("r+b") as fh:
                fh.write(corrupted_bytes)
            aged_ns = time.time_ns() - 5_000_000_000
            os.utime(nas_file, ns=(aged_ns, aged_ns))
            st_after = os.lstat(nas_file)
            backend._manifests[jid]["large.bin"]["nasStat"] = [
                int(st_after.st_ino),
                int(st_after.st_mtime_ns),
                int(getattr(st_after, "st_ctime_ns", st_after.st_mtime_ns)),
            ]

            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            start_test_server(srv)
            try:
                base, _get_headers, headers = _bootstrap_http_tokens(srv.server_address[1])

                # Default (omitted fullVerify) keeps the stat shortcut for files > 64 KiB.
                st_default, plan_default = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-default"},
                    headers,
                )
                self.assertEqual(st_default, 200)
                self.assertEqual(plan_default["unchangedPaths"], ["large.bin"])
                self.assertEqual(plan_default["uploadPaths"], [])

                # Explicit fullVerify=False also keeps the stat shortcut.
                st_false, plan_false = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-false", "fullVerify": False},
                    headers,
                )
                self.assertEqual(st_false, 200)
                self.assertEqual(plan_false["unchangedPaths"], ["large.bin"])
                self.assertEqual(plan_false["uploadPaths"], [])

                # Non-boolean fullVerify values are rejected with HTTP 400.
                for bad_val in ("true", 1, None, ["true"]):
                    st_bad, err_bad = _http_post_json(
                        f"{base}/api/jobs/plan",
                        {"jobId": jid, "files": [manifest_entry], "mode": "batch", "fullVerify": bad_val},
                        headers,
                    )
                    self.assertEqual(st_bad, 400, f"expected 400 for fullVerify={bad_val!r}")
                    self.assertEqual(err_bad.get("errorCode"), "INVALID_FIELD_TYPE")

                # fullVerify=True bypasses the stat shortcut, hashes disk bytes, and queues corrupted file.
                st_full, plan_full = _http_post_json(
                    f"{base}/api/jobs/plan",
                    {"jobId": jid, "files": [manifest_entry], "mode": "batch", "runId": "run-full", "fullVerify": True},
                    headers,
                )
                self.assertEqual(st_full, 200)
                self.assertEqual(plan_full["unchangedPaths"], [])
                self.assertEqual(plan_full["uploadPaths"], ["large.bin"])
                self.assertEqual(plan_full["job"]["modifiedFiles"], 1)
            finally:
                srv.shutdown()
                srv.server_close()

if __name__ == "__main__":
    unittest.main()
