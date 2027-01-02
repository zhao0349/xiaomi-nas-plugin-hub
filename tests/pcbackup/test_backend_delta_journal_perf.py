"""50k-entry zero-change, sparse-change delta journal compaction, and lazy conflict scan tests."""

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


class PcBackupDeltaJournalPerfTest(PcBackupBackendTestCase):
    def test_zero_change_50k_batches_skip_manifest_tombstone_writes_and_prefix_scans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            b = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Bench-Zero", source_id="src-0", source_path="D:\\Work")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-0",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/ZeroChange50K",
                schedule="manual",
            )["id"]

            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k: dict[str, dict[str, Any]] = {
                f"d{idx // 500}/f_{idx:05d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [100_000 + idx, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for idx in range(50_000)
            }
            b._manifests[jid] = entries_50k
            b._write_bounded_json(b._manifest_file(jid), entries_50k)

            manifest_path = b._manifest_file(jid)
            delta_path = b._manifest_delta_file(jid)
            tombstones_path = b._tombstones_file(jid)

            manifest_writes = 0
            tombstone_writes = 0
            delta_writes = 0
            orig_write = PcBackupBackend._write_bounded_json
            orig_append = PcBackupBackend._append_manifest_delta_bytes

            def _counting_write(path: Path, payload: Any) -> None:
                nonlocal manifest_writes, tombstone_writes
                if path == manifest_path:
                    manifest_writes += 1
                elif path == tombstones_path:
                    tombstone_writes += 1
                orig_write(path, payload)

            def _counting_append(path: Path, payload: bytes, confirmed_size: int) -> int:
                nonlocal delta_writes
                if path == delta_path:
                    delta_writes += 1
                return orig_append(path, payload, confirmed_size)

            orig_conflict = PcBackupBackend._ensure_no_foreign_path_type_conflict
            conflict_posix_calls = 0

            def _spy_conflict(root_dir: Path, **kwargs: Any) -> None:
                nonlocal conflict_posix_calls
                real_ppp = sync_fs.PurePosixPath

                def _counting_ppp(*args: Any, **kw: Any) -> Any:
                    nonlocal conflict_posix_calls
                    conflict_posix_calls += 1
                    return real_ppp(*args, **kw)

                with mock.patch.object(sync_fs, "PurePosixPath", side_effect=_counting_ppp):
                    orig_conflict(root_dir, **kwargs)

            def _fast_verify(
                _root_dir: Path,
                _rel_posix: str,
                _expected_size: int,
                _expected_sha256: str,
                saved_stat: Any = None,
                full_verify: bool = False,
            ) -> list[int] | None:
                return list(saved_stat) if isinstance(saved_stat, list) else None

            all_items = list(entries_50k.items())
            run_id = "run-zero-50k"
            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=_counting_write),
                mock.patch.object(PcBackupBackend, "_append_manifest_delta_bytes", side_effect=_counting_append),
                mock.patch.object(PcBackupBackend, "_ensure_no_foreign_path_type_conflict", side_effect=_spy_conflict),
                mock.patch.object(PcBackupBackend, "_verify_target_regular_file", side_effect=_fast_verify),
            ):
                for batch_idx in range(50):
                    batch_slice = all_items[batch_idx * 1000 : (batch_idx + 1) * 1000]
                    files_req = [
                        {"relPath": rel, "size": meta["size"], "sha256": meta["sha256"]}
                        for rel, meta in batch_slice
                    ]
                    plan = b.plan_incremental_sync(
                        job_id=jid,
                        files=files_req,
                        auth_device_id=dev_id,
                        mode="batch",
                        run_id=run_id,
                    )
                    self.assertEqual(plan["uploadPaths"], [])
                    b.commit_incremental_sync(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        auth_device_id=dev_id,
                    )

                b.report_job_state(
                    job_id=jid,
                    auth_device_id=dev_id,
                    phase="completed",
                    run_id=run_id,
                )

            self.assertEqual(manifest_writes, 0)
            self.assertEqual(tombstone_writes, 0)
            self.assertEqual(delta_writes, 0)
            self.assertEqual(conflict_posix_calls, 0)
            self.assertFalse(delta_path.exists())

    def test_sparse_change_50k_batches_delta_journal_and_terminal_compaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            b = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Bench-Sparse", source_id="src-s", source_path="D:\\Work")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-s",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/Sparse50K",
                schedule="manual",
            )["id"]

            empty_sha = hashlib.sha256(b"").hexdigest()
            entries_50k: dict[str, dict[str, Any]] = {
                f"d{idx // 500}/f_{idx:05d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [200_000 + idx, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for idx in range(50_000)
            }
            b._manifests[jid] = entries_50k
            b._write_bounded_json(b._manifest_file(jid), entries_50k)

            manifest_path = b._manifest_file(jid)
            delta_path = b._manifest_delta_file(jid)
            tombstones_path = b._tombstones_file(jid)
            base_manifest_size = manifest_path.stat().st_size
            self.assertGreater(base_manifest_size, 4 * 1024 * 1024)

            manifest_writes = 0
            tombstone_writes = 0
            delta_write_bytes = 0
            delta_appends = 0
            orig_write = PcBackupBackend._write_bounded_json
            orig_append = PcBackupBackend._append_manifest_delta_bytes
            orig_verify = PcBackupBackend._verify_target_regular_file

            def _counting_write(path: Path, payload: Any) -> None:
                nonlocal manifest_writes, tombstone_writes
                if path == manifest_path:
                    manifest_writes += 1
                elif path == tombstones_path:
                    tombstone_writes += 1
                orig_write(path, payload)

            def _counting_append(path: Path, payload: bytes, confirmed_size: int) -> int:
                nonlocal delta_write_bytes, delta_appends
                if path == delta_path:
                    delta_appends += 1
                    delta_write_bytes += len(payload)
                return orig_append(path, payload, confirmed_size)

            changed_rels: set[str] = set()

            def _hybrid_verify(
                root_dir: Path,
                rel_posix: str,
                expected_size: int,
                expected_sha256: str,
                saved_stat: Any = None,
                full_verify: bool = False,
            ) -> list[int] | None:
                if rel_posix in changed_rels:
                    return orig_verify(
                        root_dir,
                        rel_posix,
                        expected_size,
                        expected_sha256,
                        saved_stat,
                        full_verify=full_verify,
                    )
                return list(saved_stat) if isinstance(saved_stat, list) else None

            all_keys = list(entries_50k.keys())
            run_id = "run-sparse-50k"
            with (
                mock.patch.object(PcBackupBackend, "_write_bounded_json", side_effect=_counting_write),
                mock.patch.object(PcBackupBackend, "_append_manifest_delta_bytes", side_effect=_counting_append),
                mock.patch.object(PcBackupBackend, "_verify_target_regular_file", side_effect=_hybrid_verify),
            ):
                for batch_idx in range(50):
                    batch_keys = all_keys[batch_idx * 1000 : (batch_idx + 1) * 1000]
                    changed_rel = batch_keys[0]
                    changed_rels.add(changed_rel)
                    new_data = f"updated-batch-{batch_idx:02d}".encode("utf-8")
                    new_sha = hashlib.sha256(new_data).hexdigest()

                    files_req = [
                        {"relPath": changed_rel, "size": len(new_data), "sha256": new_sha}
                    ] + [
                        {"relPath": rel, "size": 0, "sha256": empty_sha}
                        for rel in batch_keys[1:]
                    ]
                    plan = b.plan_incremental_sync(
                        job_id=jid,
                        files=files_req,
                        auth_device_id=dev_id,
                        mode="batch",
                        run_id=run_id,
                    )
                    self.assertEqual(plan["uploadPaths"], [changed_rel])
                    b.upload_chunk(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        rel_path=changed_rel,
                        offset=0,
                        chunk_bytes=new_data,
                        file_sha256=new_sha,
                        auth_device_id=dev_id,
                    )
                    b.commit_incremental_sync(
                        job_id=jid,
                        session_id=plan["sessionId"],
                        auth_device_id=dev_id,
                    )

                # Before terminal report: zero full-manifest rewrites, 50 small delta appends!
                self.assertEqual(manifest_writes, 0)
                self.assertEqual(tombstone_writes, 0)
                self.assertEqual(delta_appends, 50)
                self.assertLess(delta_write_bytes, 32 * 1024)
                self.assertTrue(delta_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(os.lstat(delta_path).st_mode), 0o600)

                # Terminal run phase compacts manifest once and deletes delta file
                b.report_job_state(
                    job_id=jid,
                    auth_device_id=dev_id,
                    phase="completed",
                    run_id=run_id,
                )
                self.assertEqual(manifest_writes, 1)
                self.assertFalse(delta_path.exists())

            # Reload from disk and confirm all 50 sparse updates survived compaction
            b_reloaded = PcBackupBackend(state_dir=root / "state", pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(len(b_reloaded._manifests[jid]), 50_000)
            for batch_idx in range(50):
                rel = all_keys[batch_idx * 1000]
                expected_sha = hashlib.sha256(f"updated-batch-{batch_idx:02d}".encode("utf-8")).hexdigest()
                self.assertEqual(b_reloaded._manifests[jid][rel]["sha256"], expected_sha)

            # Threshold-triggered mid-run compaction & full-mode delta cleanup
            b_small = PcBackupBackend(state_dir=root / "state-small", pool_mount=pool_mount, owner_id="u10001")
            b_small.MANIFEST_DELTA_MAX_ENTRIES = 2
            dev_s = self._pair_test_device(b_small, label="Thresh", source_id="src-t", source_path="D:\\T")
            jid_s = b_small.create_job(
                device_id=dev_s,
                source_id="src-t",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/ThreshJob",
                schedule="manual",
            )["id"]
            for i in range(3):
                data = f"file-{i}".encode("utf-8")
                sha = hashlib.sha256(data).hexdigest()
                pl = b_small.plan_incremental_sync(
                    job_id=jid_s,
                    files=[{"relPath": f"f{i}.txt", "size": len(data), "sha256": sha}],
                    auth_device_id=dev_s,
                    mode="batch",
                    run_id="run-thresh",
                )
                b_small.upload_chunk(
                    job_id=jid_s,
                    session_id=pl["sessionId"],
                    rel_path=f"f{i}.txt",
                    offset=0,
                    chunk_bytes=data,
                    file_sha256=sha,
                    auth_device_id=dev_s,
                )
                b_small.commit_incremental_sync(job_id=jid_s, session_id=pl["sessionId"], auth_device_id=dev_s)
                if i < 2:
                    self.assertTrue(b_small._manifest_delta_file(jid_s).exists())
                else:
                    # 3rd entry exceeds MANIFEST_DELTA_MAX_ENTRIES=2 -> compacts & removes delta
                    self.assertFalse(b_small._manifest_delta_file(jid_s).exists())
                    self.assertTrue(b_small._manifest_file(jid_s).exists())

            # Full mode commit clears any existing delta file
            data_extra = b"extra"
            sha_extra = hashlib.sha256(data_extra).hexdigest()
            pl_b = b_small.plan_incremental_sync(
                job_id=jid_s,
                files=[{"relPath": "extra.txt", "size": len(data_extra), "sha256": sha_extra}],
                auth_device_id=dev_s,
                mode="batch",
                run_id="run-full-clear",
            )
            b_small.upload_chunk(
                job_id=jid_s,
                session_id=pl_b["sessionId"],
                rel_path="extra.txt",
                offset=0,
                chunk_bytes=data_extra,
                file_sha256=sha_extra,
                auth_device_id=dev_s,
            )
            b_small.commit_incremental_sync(job_id=jid_s, session_id=pl_b["sessionId"], auth_device_id=dev_s)
            self.assertTrue(b_small._manifest_delta_file(jid_s).exists())

            pl_full = b_small.plan_incremental_sync(
                job_id=jid_s,
                files=[{"relPath": "extra.txt", "size": len(data_extra), "sha256": sha_extra}],
                auth_device_id=dev_s,
                mode="full",
                run_id="run-full-clear",
            )
            b_small.commit_incremental_sync(job_id=jid_s, session_id=pl_full["sessionId"], auth_device_id=dev_s)
            self.assertFalse(b_small._manifest_delta_file(jid_s).exists())
            self.assertEqual(set(b_small._manifests[jid_s]), {"extra.txt"})

    def test_lazy_conflict_scan_semantics_and_zero_prefix_builds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            committed_manifest: dict[str, dict[str, Any]] = {
                f"tracked_dir/sub_{i // 50}/f_{i:04d}.txt": {"size": 1, "sha256": "a" * 64}
                for i in range(2_000)
            }
            real_ppp = sync_fs.PurePosixPath

            def _run_and_count(upload_paths: list[str]) -> int:
                calls = 0

                def _counting_ppp(*args: Any, **kw: Any) -> Any:
                    nonlocal calls
                    calls += 1
                    return real_ppp(*args, **kw)

                with mock.patch.object(sync_fs, "PurePosixPath", side_effect=_counting_ppp):
                    PcBackupBackend._ensure_no_foreign_path_type_conflict(
                        root,
                        upload_paths=upload_paths,
                        deleted_set=set(),
                        committed_manifest=committed_manifest,
                        file_tombstones={},
                        dir_tombstones={},
                    )
                return calls

            # 1. Empty upload_paths returns immediately with 0 PurePosixPath calls
            self.assertEqual(_run_and_count([]), 0)

            # 2. Normal file uploads (non-existent or tracked regular file) never scan committed_manifest
            existing_tracked = root / "tracked_dir" / "sub_0" / "f_0000.txt"
            existing_tracked.parent.mkdir(parents=True, exist_ok=True)
            existing_tracked.write_bytes(b"x")
            self.assertEqual(_run_and_count(["brand_new.txt", "tracked_dir/sub_0/f_0000.txt"]), 2)

            # 3. Foreign regular file raises PATH_TYPE_CONFLICT without scanning committed_manifest
            (root / "foreign.txt").write_bytes(b"foreign")
            calls_foreign_file = 0

            def _count_ff(*args: Any, **kw: Any) -> Any:
                nonlocal calls_foreign_file
                calls_foreign_file += 1
                return real_ppp(*args, **kw)

            with (
                mock.patch.object(sync_fs, "PurePosixPath", side_effect=_count_ff),
                self.assertRaises(SecurityBoundaryError) as ctx_ff,
            ):
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["foreign.txt"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_ff.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual(calls_foreign_file, 1)

            # 4. Foreign directory raises PATH_TYPE_CONFLICT (lazily builds tracked_dirs)
            (root / "foreign_dir").mkdir()
            with self.assertRaises(SecurityBoundaryError) as ctx_fd:
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["foreign_dir"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_fd.exception.code, "PATH_TYPE_CONFLICT")

            # 5. Tracked directory with only committed files allows Dir -> File transition
            self.assertGreater(_run_and_count(["tracked_dir"]), 2_000)

            # 6. Tracked directory containing a foreign file raises PATH_TYPE_CONFLICT
            (root / "tracked_dir" / "sub_0" / "intruder.txt").write_bytes(b"nope")
            with self.assertRaises(SecurityBoundaryError) as ctx_td:
                PcBackupBackend._ensure_no_foreign_path_type_conflict(
                    root,
                    upload_paths=["tracked_dir"],
                    deleted_set=set(),
                    committed_manifest=committed_manifest,
                    file_tombstones={},
                    dir_tombstones={},
                )
            self.assertEqual(ctx_td.exception.code, "PATH_TYPE_CONFLICT")

if __name__ == "__main__":
    unittest.main()
