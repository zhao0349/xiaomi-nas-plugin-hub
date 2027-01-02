"""Version archive preservation on job recreate, interrupted restore recovery, and transient stat EIO pruning tests."""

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


class PcBackupVersionsRecoveryTest(PcBackupBackendTestCase):
    def test_recreating_job_on_same_dir_preserves_deleted_job_index_and_blobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/SharedDir"
            host_root = pool_mount / "u10001" / "data" / "SharedDir"

            def _sync(backend: PcBackupBackend, jid: str, rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = backend.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    backend.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                backend.commit_incremental_sync(job_id=jid, session_id=sid)

            jid1 = b.create_job(
                pc_name="OldPC",
                source_path=r"D:\Old",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            _sync(b, jid1, "legacy/doc.txt", b"legacy-v1")
            _sync(b, jid1, "legacy/doc.txt", b"legacy-v2")

            versions_dir = host_root / ".xiaomi-pcbackup-versions"
            job1_idx_file = versions_dir / f"index-{jid1}.json"
            shared_idx_file = versions_dir / "index.json"
            self.assertTrue(job1_idx_file.is_file())
            self.assertTrue(shared_idx_file.is_file())
            job1_idx_before = json.loads(job1_idx_file.read_text(encoding="utf-8"))
            legacy_blob_name = job1_idx_before["files"]["legacy/doc.txt"][0]["blobName"]
            legacy_blob_path = versions_dir / legacy_blob_name
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

            # Delete job 1 and restart backend
            b.mutate_job(job_id=jid1, action="delete")
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            # Create job 2 on the SAME directory and commit only another new file (job2 has files={})
            jid2 = b2.create_job(
                pc_name="NewPC",
                source_path=r"D:\New",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            _sync(b2, jid2, "other.txt", b"other-v1")

            # Job 1's independent index, shared index mapping, and .ver blob must all remain intact
            self.assertTrue(job1_idx_file.is_file())
            self.assertEqual(json.loads(job1_idx_file.read_text(encoding="utf-8")), job1_idx_before)
            shared_after_new_file = json.loads(shared_idx_file.read_text(encoding="utf-8"))
            self.assertIn(jid1, shared_after_new_file.get("jobs", {}))
            self.assertIn("legacy/doc.txt", shared_after_new_file["jobs"][jid1]["files"])
            self.assertIn("legacy/doc.txt", shared_after_new_file["files"])
            self.assertTrue(legacy_blob_path.is_file())
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

            # Even when job 2 archives & prunes its own versions, job 1's mapping & blob are untouched
            _sync(b2, jid2, "other.txt", b"other-v2")
            _sync(b2, jid2, "other.txt", b"other-v3")
            job2_idx_file = versions_dir / f"index-{jid2}.json"
            self.assertTrue(job2_idx_file.is_file())
            self.assertEqual(json.loads(job1_idx_file.read_text(encoding="utf-8")), job1_idx_before)
            shared_after_prune = json.loads(shared_idx_file.read_text(encoding="utf-8"))
            self.assertIn(jid1, shared_after_prune["jobs"])
            self.assertIn(jid2, shared_after_prune["jobs"])
            self.assertIn("legacy/doc.txt", shared_after_prune["files"])
            self.assertIn("other.txt", shared_after_prune["files"])
            self.assertTrue(legacy_blob_path.is_file())
            self.assertEqual(legacy_blob_path.read_bytes(), b"legacy-v1")

    def test_in_place_restore_interrupted_on_manifest_oserror_recovers_pre_restore_on_restart(self) -> None:
        for max_versions in (5, 1):
            with self.subTest(max_versions=max_versions), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                (pool_mount / "u10001" / "data").mkdir(parents=True)
                state_dir = root / "state"
                b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                jid = b1.create_job(
                    pc_name="RestoreCrashPC",
                    source_path=r"D:\RestoreCrash",
                    nas_target_path="/nas/pool0/u10001/data/RestoreCrash",
                    retention_policy={"mode": "count", "maxVersions": max_versions},
                )["id"]
                host_root = pool_mount / "u10001" / "data" / "RestoreCrash"

                def _sync(data: bytes) -> None:
                    sha = hashlib.sha256(data).hexdigest()
                    plan = b1.plan_incremental_sync(
                        job_id=jid,
                        files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                        mode="batch",
                    )
                    sid = plan["sessionId"]
                    if "doc.txt" in plan["uploadPaths"]:
                        b1.upload_chunk(
                            job_id=jid,
                            session_id=sid,
                            rel_path="doc.txt",
                            offset=0,
                            chunk_bytes=data,
                            file_sha256=sha,
                        )
                    b1.commit_incremental_sync(job_id=jid, session_id=sid)

                sha_a = hashlib.sha256(b"version-A").hexdigest()
                sha_b = hashlib.sha256(b"version-B").hexdigest()
                _sync(b"version-A")
                _sync(b"version-B")

                vers_before = b1.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
                self.assertEqual(len(vers_before), 1)
                vid_a = vers_before[0]["versionId"]

                # Simulate an OSError during _persist_commit_manifest right after atomic replace
                orig_persist_manifest = b1._persist_commit_manifest

                def _fail_once(*args, **kwargs):
                    raise OSError("simulated manifest persist failure during in-place restore")

                b1._persist_commit_manifest = _fail_once  # type: ignore[method-assign]
                try:
                    with self.assertRaises(OSError):
                        b1.restore_file_version(
                            job_id=jid,
                            rel_path="doc.txt",
                            version_id=vid_a,
                            target_mode="original",
                        )
                finally:
                    b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

                # On disk: file already replaced with A, intent persisted, B.ver exists
                self.assertEqual((host_root / "doc.txt").read_bytes(), b"version-A")
                self.assertTrue(b1._restore_intent_file(jid).is_file())

                # Restart backend and retry the exact same in-place restore
                b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                retried = b2.restore_file_version(
                    job_id=jid,
                    rel_path="doc.txt",
                    version_id=vid_a,
                    target_mode="original",
                )
                self.assertTrue(retried["ok"])
                self.assertEqual((host_root / "doc.txt").read_bytes(), b"version-A")
                self.assertFalse(b2._restore_intent_file(jid).exists())

                # B.ver must be properly recorded in history (newest), with no duplicate pre_restore of A
                vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")
                self.assertEqual(vers_after["current"]["sha256"], sha_a)
                if max_versions == 1:
                    self.assertEqual(len(vers_after["versions"]), 1)
                    self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
                    self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
                    self.assertEqual(retried["job"]["versionArchiveCount"], 1)
                else:
                    self.assertEqual(len(vers_after["versions"]), 2)
                    self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
                    self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
                    self.assertEqual(vers_after["versions"][1]["sha256"], sha_a)
                    self.assertEqual(retried["job"]["versionArchiveCount"], 2)

        def _setup_interrupted_single_byte_restore(
            root: Path,
        ) -> tuple[Path, Path, Path, str, str, str, str]:
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b1.create_job(
                pc_name="RestoreBranchPC",
                source_path=r"D:\RestoreBranch",
                nas_target_path="/nas/pool0/u10001/data/RestoreBranch",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "RestoreBranch"

            def _sync(data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b1.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if "doc.txt" in plan["uploadPaths"]:
                    b1.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path="doc.txt",
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b1.commit_incremental_sync(job_id=jid, session_id=sid)

            sha_a = hashlib.sha256(b"A").hexdigest()
            sha_b = hashlib.sha256(b"B").hexdigest()
            _sync(b"A")
            _sync(b"B")
            vid_a = b1.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"][0]["versionId"]

            orig_persist_manifest = b1._persist_commit_manifest

            def _fail_once(*args, **kwargs):
                raise OSError("simulated manifest persist failure during in-place restore")

            b1._persist_commit_manifest = _fail_once  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b1.restore_file_version(
                        job_id=jid,
                        rel_path="doc.txt",
                        version_id=vid_a,
                        target_mode="original",
                    )
            finally:
                b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

            self.assertEqual((host_root / "doc.txt").read_bytes(), b"A")
            intent_doc = json.loads(b1._restore_intent_file(jid).read_text(encoding="utf-8"))
            b_blob_name = str(intent_doc["preRestore"]["blobName"])
            self.assertTrue((host_root / ".xiaomi-pcbackup-versions" / b_blob_name).is_file())
            return pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name

        with self.subTest(branch="external_edit_A_to_C_then_list_versions"), tempfile.TemporaryDirectory() as tmp:
            pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name = (
                _setup_interrupted_single_byte_restore(Path(tmp))
            )
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            # User modifies A -> C in file manager, then opens version history
            (host_root / "doc.txt").write_bytes(b"C")
            vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")

            self.assertEqual((host_root / "doc.txt").read_bytes(), b"C")
            b_blob_path = host_root / ".xiaomi-pcbackup-versions" / b_blob_name
            self.assertTrue(b_blob_path.is_file())
            self.assertEqual(b_blob_path.read_bytes(), b"B")
            self.assertEqual(len(vers_after["versions"]), 2)
            self.assertEqual(vers_after["versions"][0]["sha256"], sha_b)
            self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
            self.assertTrue(vers_after["versions"][0]["available"])
            self.assertEqual(vers_after["versions"][1]["sha256"], sha_a)
            # Manifest must NOT be written as A (remains B until next sync)
            self.assertNotEqual(b2._manifests[jid]["doc.txt"]["sha256"], sha_a)
            self.assertEqual(b2._manifests[jid]["doc.txt"]["sha256"], sha_b)
            self.assertFalse(b2._restore_intent_file(jid).exists())
            # All three indices map B under doc.txt
            srv_vers = json.loads(b2._versions_file(jid).read_text(encoding="utf-8"))
            job_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / f"index-{jid}.json").read_text(encoding="utf-8")
            )
            shared_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / "index.json").read_text(encoding="utf-8")
            )
            self.assertEqual([v["sha256"] for v in srv_vers["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx["files"]["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in shared_idx["files"]["doc.txt"]], [sha_b, sha_a])

        with self.subTest(branch="delete_job_reconciles_before_unbind"), tempfile.TemporaryDirectory() as tmp:
            pool_mount, state_dir, host_root, jid, sha_a, sha_b, b_blob_name = (
                _setup_interrupted_single_byte_restore(Path(tmp))
            )
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            b_blob_path = host_root / ".xiaomi-pcbackup-versions" / b_blob_name

            # If persisting version indices fails during delete, do NOT delete the only restore intent
            orig_persist_vers = b2._persist_versions_index_locked

            def _fail_vers(*args, **kwargs):
                raise OSError("simulated version index persist failure on delete")

            b2._persist_versions_index_locked = _fail_vers  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b2.mutate_job(job_id=jid, action="delete")
            finally:
                b2._persist_versions_index_locked = orig_persist_vers  # type: ignore[method-assign]

            self.assertEqual(len(b2.list_jobs()), 1)
            self.assertTrue(b2._restore_intent_file(jid).is_file())
            self.assertTrue(b_blob_path.is_file())

            # Retry delete after restart: reconciles inside job lock before unbind
            b3 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            res = b3.mutate_job(job_id=jid, action="delete")
            self.assertTrue(res["ok"])
            self.assertEqual(b3.list_jobs(), [])
            self.assertFalse(b3._restore_intent_file(jid).exists())
            self.assertTrue(b_blob_path.is_file())
            self.assertEqual(b_blob_path.read_bytes(), b"B")

            srv_vers = json.loads(b3._versions_file(jid).read_text(encoding="utf-8"))
            job_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / f"index-{jid}.json").read_text(encoding="utf-8")
            )
            shared_idx = json.loads(
                (host_root / ".xiaomi-pcbackup-versions" / "index.json").read_text(encoding="utf-8")
            )
            self.assertEqual([v["sha256"] for v in srv_vers["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx["files"]["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in shared_idx["files"]["doc.txt"]], [sha_b, sha_a])

    def test_prune_versions_preserves_index_and_count_on_transient_stat_eio_and_converges_on_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            target_logical = "/nas/pool0/u10001/data/PruneEio"
            host_root = pool_mount / "u10001" / "data" / "PruneEio"

            jid = b.create_job(
                pc_name="EioPC",
                source_path=r"D:\Eio",
                nas_target_path=target_logical,
                retention_policy={"mode": "count", "maxVersions": 2},
            )["id"]

            def _sync(data: bytes) -> str:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "doc.txt", "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if "doc.txt" in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path="doc.txt",
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)
                return sha

            sha_a = _sync(b"A")
            sha_b = _sync(b"B2")
            sha_c = _sync(b"C33")

            vers_before = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_before], [sha_b, sha_a])
            versions_dir = host_root / ".xiaomi-pcbackup-versions"
            new_blob_path = versions_dir / f"{vers_before[0]['versionId']}.ver"
            old_blob_path = versions_dir / f"{vers_before[1]['versionId']}.ver"
            self.assertTrue(new_blob_path.is_file())
            self.assertTrue(old_blob_path.is_file())

            # Inject transient EIO on os.lstat for the oldest expired .ver blob
            real_lstat = os.lstat
            old_blob_targets = {
                os.path.normcase(str(old_blob_path)),
                os.path.normcase(str(old_blob_path.resolve())),
            }

            def _flaky_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
                if isinstance(path, (str, os.PathLike)) and os.path.normcase(os.fspath(path)) in old_blob_targets:
                    raise OSError(errno.EIO, "transient I/O error")
                return real_lstat(path, *args, **kwargs)

            with mock.patch.object(os, "lstat", side_effect=_flaky_lstat):
                res_eio = b.update_job_retention(
                    job_id=jid,
                    retention_policy={"mode": "count", "maxVersions": 1},
                )

            # Uncertain I/O error: prunedCount must be 0, old .ver and all index mappings preserved
            self.assertEqual(res_eio["prunedCount"], 0)
            self.assertEqual(res_eio["job"]["versionArchiveCount"], 2)
            self.assertEqual(res_eio["job"]["versionArchiveBytes"], len(b"A") + len(b"B2"))
            self.assertTrue(old_blob_path.is_file())
            self.assertTrue(new_blob_path.is_file())
            vers_after_eio = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_after_eio], [sha_b, sha_a])
            srv_vers_eio = json.loads((state_dir / "manifests" / f"{jid}-versions.json").read_text(encoding="utf-8"))
            job_idx_eio = json.loads((versions_dir / f"index-{jid}.json").read_text(encoding="utf-8"))
            self.assertEqual([v["sha256"] for v in srv_vers_eio["doc.txt"]], [sha_b, sha_a])
            self.assertEqual([v["sha256"] for v in job_idx_eio["files"]["doc.txt"]], [sha_b, sha_a])

            # After I/O recovers, retry converges to 1 version and unlinks the old .ver
            res_retry = b.update_job_retention(
                job_id=jid,
                retention_policy={"mode": "count", "maxVersions": 1},
            )
            self.assertEqual(res_retry["prunedCount"], 1)
            self.assertEqual(res_retry["job"]["versionArchiveCount"], 1)
            self.assertEqual(res_retry["job"]["versionArchiveBytes"], len(b"B2"))
            self.assertFalse(old_blob_path.exists())
            self.assertTrue(new_blob_path.is_file())
            vers_converged = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_converged], [sha_b])
            srv_vers_done = json.loads((state_dir / "manifests" / f"{jid}-versions.json").read_text(encoding="utf-8"))
            job_idx_done = json.loads((versions_dir / f"index-{jid}.json").read_text(encoding="utf-8"))
            self.assertEqual([v["sha256"] for v in srv_vers_done["doc.txt"]], [sha_b])
            self.assertEqual([v["sha256"] for v in job_idx_done["files"]["doc.txt"]], [sha_b])

            # Explicit FileNotFoundError on an expired blob still removes stale mapping and counts pruned
            b.update_job_retention(job_id=jid, retention_policy={"mode": "count", "maxVersions": 2})
            _sync(b"D444")
            vers_two = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_two], [sha_c, sha_b])
            (versions_dir / f"{vers_two[1]['versionId']}.ver").unlink()
            res_missing = b.update_job_retention(
                job_id=jid,
                retention_policy={"mode": "count", "maxVersions": 1},
            )
            self.assertEqual(res_missing["prunedCount"], 1)
            self.assertEqual(res_missing["job"]["versionArchiveCount"], 1)
            vers_final = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual([v["sha256"] for v in vers_final], [sha_c])

if __name__ == "__main__":
    unittest.main()
