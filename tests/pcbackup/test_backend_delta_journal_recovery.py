"""Delta journal crash recovery, staleness, merged manifest cap, newline repair, and capacity retry tests."""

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


class PcBackupDeltaJournalRecoveryTest(PcBackupBackendTestCase):
    def test_delta_journal_crash_recovery_and_truncated_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Crash-PC", source_id="src-c", source_path="D:\\C")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-c",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CrashRecover",
                schedule="manual",
            )["id"]

            # Seed a base manifest via full-mode commit
            base_data = b"base-v1"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-base",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)
            self.assertTrue(b._manifest_file(jid).is_file())
            self.assertFalse(b._manifest_delta_file(jid).exists())

            # Commit two batches without terminal report_job_state -> persisted in delta file
            for rel, payload in (("b1.txt", b"batch-one"), ("b2.txt", b"batch-two")):
                sha = hashlib.sha256(payload).hexdigest()
                pl = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(payload), "sha256": sha}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id="run-crash",
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=pl["sessionId"],
                    rel_path=rel,
                    offset=0,
                    chunk_bytes=payload,
                    file_sha256=sha,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=pl["sessionId"], auth_device_id=dev_id)

            delta_path = b._manifest_delta_file(jid)
            self.assertTrue(delta_path.is_file())
            self.assertEqual(len(delta_path.read_bytes().splitlines()), 2)

            # A same-process retry must never append past a short, unconfirmed JSONL row.
            base_file = pool_mount / "u10001/data/PC-Backup/CrashRecover/base.txt"
            st = base_file.stat()
            os.utime(base_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
            refresh = b.plan_incremental_sync(
                job_id=jid, mode="batch",
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
            )
            self.assertEqual(refresh["uploadPaths"], [])
            real_write = os.write

            def short_write(fd, data):
                if os.path.samestat(os.fstat(fd), delta_path.stat()):
                    if data.startswith(b"{"):
                        return real_write(fd, data[:9])
                    raise OSError(errno.ENOSPC, "delta full")
                return real_write(fd, data)

            with mock.patch.object(os, "write", side_effect=short_write), self.assertRaises(OSError):
                b.commit_incremental_sync(job_id=jid, session_id=refresh["sessionId"])
            b.commit_incremental_sync(job_id=jid, session_id=refresh["sessionId"])

            # 1. Clean restart before compaction recovers both delta batches
            b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_restarted._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            self.assertEqual(b_restarted._manifests[jid]["base.txt"]["nasStat"][1], base_file.stat().st_mtime_ns)
            self.assertEqual(b_restarted._manifests[jid]["b1.txt"]["sha256"], hashlib.sha256(b"batch-one").hexdigest())
            self.assertEqual(b_restarted._manifests[jid]["b2.txt"]["sha256"], hashlib.sha256(b"batch-two").hexdigest())

            # 2. Simulate power loss mid-append leaving a truncated trailing JSONL line
            with open(delta_path, "ab") as fh:
                fh.write(b'{"v":1,"set":{"truncated.txt":{"size":42,"sha256":"dead')

            b_recovered = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_recovered._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            self.assertNotIn("truncated.txt", b_recovered._manifests[jid])
            self.assertFalse(delta_path.exists())

            # Subsequent batch commit works cleanly after truncated-tail recovery
            b3_data = b"batch-three"
            b3_sha = hashlib.sha256(b3_data).hexdigest()
            pl3 = b_recovered.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b3.txt", "size": len(b3_data), "sha256": b3_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-after-recover",
            )
            b_recovered.upload_chunk(
                job_id=jid,
                session_id=pl3["sessionId"],
                rel_path="b3.txt",
                offset=0,
                chunk_bytes=b3_data,
                file_sha256=b3_sha,
                auth_device_id=dev_id,
            )
            b_recovered.commit_incremental_sync(job_id=jid, session_id=pl3["sessionId"], auth_device_id=dev_id)
            self.assertIn("b3.txt", b_recovered._manifests[jid])
            self.assertTrue(delta_path.is_file())

            # 3. Mid-file corruption (not trailing) must fail closed with CORRUPTED_STATE_JSON
            delta_path.write_bytes(b'{"corrupt-mid-line\n{"v":1,"set":{"ok.txt":{"size":1,"sha256":"' + b"0" * 64 + b'"}}}\n')
            with self.assertRaises(SecurityBoundaryError) as ctx_corrupt:
                PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(ctx_corrupt.exception.code, "CORRUPTED_STATE_JSON")

    def test_delta_journal_survives_state_dir_copy_restore_and_handles_staleness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-orig"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Copy-PC", source_id="src-cp", source_path="D:\\CP")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cp",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CopyRestore",
                schedule="manual",
            )["id"]

            # 1. Full commit writes snapshot; batch commit appends uncompacted delta
            base_data = b"base-content"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-cp-0",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)

            b1_data = b"batch-after-base"
            b1_sha = hashlib.sha256(b1_data).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cp-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="b1.txt",
                offset=0,
                chunk_bytes=b1_data,
                file_sha256=b1_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)
            self.assertTrue(b._manifest_delta_file(jid).is_file())

            # 2. Byte-for-byte copy of state_dir changes inode on POSIX; both entries must load & delta stays intact
            restored_state_dir = root / "state-restored"
            shutil.copytree(state_dir, restored_state_dir)
            if os.name != "nt":
                self.assertNotEqual(
                    os.lstat(state_dir / "manifests" / f"{jid}.json").st_ino,
                    os.lstat(restored_state_dir / "manifests" / f"{jid}.json").st_ino,
                )

            b_restored = PcBackupBackend(state_dir=restored_state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_restored._manifests[jid]), {"base.txt", "b1.txt"})
            self.assertEqual(b_restored._manifests[jid]["b1.txt"]["sha256"], b1_sha)
            self.assertTrue(b_restored._manifest_delta_file(jid).is_file())

            # Next plan against restored state sees both files as unchanged (no PATH_TYPE_CONFLICT)
            p_check = b_restored.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "base.txt", "size": len(base_data), "sha256": base_sha},
                    {"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cp-2",
            )
            self.assertEqual(p_check["uploadPaths"], [])

            # 3. If base snapshot is missing (staleness unconfirmed), do not discard delta journal
            missing_snap_dir = root / "state-missing-snap"
            shutil.copytree(state_dir, missing_snap_dir)
            (missing_snap_dir / "manifests" / f"{jid}.json").unlink()
            b_missing_snap = PcBackupBackend(state_dir=missing_snap_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertIn("b1.txt", b_missing_snap._manifests[jid])
            self.assertTrue(b_missing_snap._manifest_delta_file(jid).is_file())

            # 4. If snapshot was replaced by a newer snapshot (crash before delta unlink), confirmed stale delta is cleaned
            stale_dir = root / "state-stale-delta"
            shutil.copytree(state_dir, stale_dir)
            newer_snapshot = {
                "base.txt": b_restored._manifests[jid]["base.txt"],
                "b1.txt": b_restored._manifests[jid]["b1.txt"],
                "newer.txt": {"size": 1, "sha256": "f" * 64},
            }
            PcBackupBackend._write_bounded_json(stale_dir / "manifests" / f"{jid}.json", newer_snapshot)
            b_stale = PcBackupBackend(state_dir=stale_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_stale._manifests[jid]), {"base.txt", "b1.txt", "newer.txt"})
            self.assertFalse(b_stale._manifest_delta_file(jid).exists())

    def test_delta_journal_enforces_merged_manifest_limit_and_compacts_before_terminal_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-cap"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="Cap-PC", source_id="src-cap", source_path="D:\\Cap")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cap",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CapLimit",
                schedule="manual",
            )["id"]

            # Seed base manifest (~40 entries, ~6.4 KiB)
            empty_sha = hashlib.sha256(b"").hexdigest()
            base_manifest: dict[str, dict[str, Any]] = {
                f"seed_{i:02d}.txt": {
                    "size": 0,
                    "sha256": empty_sha,
                    "nasStat": [10_000 + i, 1_700_000_000_000_000_000, 1_700_000_000_000_000_000],
                }
                for i in range(40)
            }
            b._manifests[jid] = dict(base_manifest)
            b._write_bounded_json(b._manifest_file(jid), base_manifest)
            base_bytes = b._manifest_file(jid).stat().st_size

            # Allow 1 additional 1-byte file (~155 B), reject the 2nd before confirming the batch
            scaled_limit = base_bytes + 220
            run_id = "run-cap-limit"
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", scaled_limit):
                b.report_job_state(job_id=jid, auth_device_id=dev_id, phase="scanning", run_id=run_id)

                # Batch 1 fits within scaled_limit
                d1 = b"a"
                s1 = hashlib.sha256(d1).hexdigest()
                p1 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f1.txt", "size": 1, "sha256": s1}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p1["sessionId"],
                    rel_path="f1.txt",
                    offset=0,
                    chunk_bytes=d1,
                    file_sha256=s1,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)
                self.assertIn("f1.txt", b._manifests[jid])
                # Verify incremental accounting matches exact compact JSON encoding byte-for-byte
                exact_len = len(
                    (json.dumps(b._manifests[jid], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                )
                self.assertEqual(b._manifest_encoded_meta[jid], (len(b._manifests[jid]), exact_len))

                # Batch 2 pushes merged manifest over scaled_limit -> rejected BEFORE confirming batch
                d2 = b"b"
                s2 = hashlib.sha256(d2).hexdigest()
                p2 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f2.txt", "size": 1, "sha256": s2}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p2["sessionId"],
                    rel_path="f2.txt",
                    offset=0,
                    chunk_bytes=d2,
                    file_sha256=s2,
                    auth_device_id=dev_id,
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                    b.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx_cap.exception.code, "MANIFEST_TOO_LARGE")
                self.assertNotIn("f2.txt", b._manifests[jid])

                # Job must NOT be marked completed in memory or on disk after restart
                job_now = next(j for j in b._state["jobs"] if j["id"] == jid)
                self.assertNotEqual(job_now["status"], "completed")
                self.assertFalse(job_now["serverConfirmedCompleted"])

                b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                job_restarted = next(j for j in b_restarted._state["jobs"] if j["id"] == jid)
                self.assertNotEqual(job_restarted["status"], "completed")
                self.assertFalse(job_restarted["serverConfirmedCompleted"])

            # Terminal report_job_state must compact BEFORE persisting terminal status/reportSummary
            b2 = PcBackupBackend(state_dir=root / "state-term", pool_mount=pool_mount, owner_id="u10001")
            dev2 = self._pair_test_device(b2, label="Term-PC", source_id="src-term", source_path="D:\\Term")
            jid2 = b2.create_job(
                device_id=dev2,
                source_id="src-term",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/TermCompact",
                schedule="manual",
            )["id"]
            d_t = b"x"
            s_t = hashlib.sha256(d_t).hexdigest()
            pt = b2.plan_incremental_sync(
                job_id=jid2,
                files=[{"relPath": "t.txt", "size": 1, "sha256": s_t}],
                auth_device_id=dev2,
                mode="batch",
                run_id="run-term",
            )
            b2.upload_chunk(
                job_id=jid2,
                session_id=pt["sessionId"],
                rel_path="t.txt",
                offset=0,
                chunk_bytes=d_t,
                file_sha256=s_t,
                auth_device_id=dev2,
            )
            b2.commit_incremental_sync(job_id=jid2, session_id=pt["sessionId"], auth_device_id=dev2)
            # Transition to confirming so persisted status on disk is NOT completed
            b2.report_job_state(job_id=jid2, auth_device_id=dev2, phase="confirming", run_id="run-term")
            self.assertEqual(next(j for j in b2._state["jobs"] if j["id"] == jid2)["status"], "confirming")

            with (
                mock.patch.object(
                    b2,
                    "_compact_manifest_locked",
                    side_effect=SecurityBoundaryError("MANIFEST_TOO_LARGE", "boom", 400),
                ),
                self.assertRaises(SecurityBoundaryError) as ctx_term,
            ):
                b2.report_job_state(
                    job_id=jid2,
                    auth_device_id=dev2,
                    phase="completed",
                    run_id="run-term",
                    report_summary={"backedUp": 1, "unchanged": 0, "filtered": 0, "skipped": 0, "failed": 0},
                )
            self.assertEqual(ctx_term.exception.code, "MANIFEST_TOO_LARGE")
            # Persisted state must still be confirming (NOT completed) after restart
            b2_restarted = PcBackupBackend(state_dir=root / "state-term", pool_mount=pool_mount, owner_id="u10001")
            j2_restarted = next(j for j in b2_restarted._state["jobs"] if j["id"] == jid2)
            self.assertEqual(j2_restarted["status"], "confirming")
            self.assertIsNone(j2_restarted.get("reportSummary"))

    def test_delta_journal_missing_trailing_newline_repairs_before_next_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-nl"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="NL-PC", source_id="src-nl", source_path="D:\\NL")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-nl",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/MissingNewline",
                schedule="manual",
            )["id"]

            # Seed base.txt via full commit
            base_data = b"base"
            base_sha = hashlib.sha256(base_data).hexdigest()
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "base.txt", "size": len(base_data), "sha256": base_sha}],
                auth_device_id=dev_id,
                mode="full",
                run_id="run-nl-0",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p0["sessionId"],
                rel_path="base.txt",
                offset=0,
                chunk_bytes=base_data,
                file_sha256=base_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)

            # Batch 1 appends a complete JSON record; strip ONLY the trailing '\n'
            b1_data = b"batch-1"
            b1_sha = hashlib.sha256(b1_data).hexdigest()
            p1 = b.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-1",
            )
            b.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="b1.txt",
                offset=0,
                chunk_bytes=b1_data,
                file_sha256=b1_sha,
                auth_device_id=dev_id,
            )
            b.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"], auth_device_id=dev_id)

            delta_path = b._manifest_delta_file(jid)
            raw_delta = delta_path.read_bytes()
            self.assertTrue(raw_delta.endswith(b"\n"))
            delta_path.write_bytes(raw_delta[:-1])

            # Restart 1: replays complete record and compacts/repairs line boundary
            b_r1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_r1._manifests[jid]), {"base.txt", "b1.txt"})
            self.assertFalse(delta_path.exists())

            # Batch 2 commits cleanly after Restart 1
            b2_data = b"batch-2"
            b2_sha = hashlib.sha256(b2_data).hexdigest()
            p2 = b_r1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "b2.txt", "size": len(b2_data), "sha256": b2_sha}],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-2",
            )
            b_r1.upload_chunk(
                job_id=jid,
                session_id=p2["sessionId"],
                rel_path="b2.txt",
                offset=0,
                chunk_bytes=b2_data,
                file_sha256=b2_sha,
                auth_device_id=dev_id,
            )
            b_r1.commit_incremental_sync(job_id=jid, session_id=p2["sessionId"], auth_device_id=dev_id)
            self.assertTrue(delta_path.is_file())

            # Restart 2: all 3 files survive without line concatenation or PATH_TYPE_CONFLICT
            b_r2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(set(b_r2._manifests[jid]), {"base.txt", "b1.txt", "b2.txt"})
            p_verify = b_r2.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "base.txt", "size": len(base_data), "sha256": base_sha},
                    {"relPath": "b1.txt", "size": len(b1_data), "sha256": b1_sha},
                    {"relPath": "b2.txt", "size": len(b2_data), "sha256": b2_sha},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-nl-3",
            )
            self.assertEqual(p_verify["uploadPaths"], [])

    def test_delta_journal_capacity_retry_same_session_and_restart_preserves_unconfirmed_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True, exist_ok=True)
            state_dir = root / "state-cap-retry"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            dev_id = self._pair_test_device(b, label="CapRetry-PC", source_id="src-cap-retry", source_path="D:\\CapRetry")
            jid = b.create_job(
                device_id=dev_id,
                source_id="src-cap-retry",
                nas_target_path="/nas/pool0/u10001/data/PC-Backup/CapRetry",
                schedule="manual",
            )["id"]

            # Seed 40 real files via full commit
            seed_files: list[dict[str, Any]] = []
            seed_payload = b"0"
            seed_sha = hashlib.sha256(seed_payload).hexdigest()
            for i in range(40):
                seed_files.append({"relPath": f"seed_{i:02d}.txt", "size": 1, "sha256": seed_sha})
            p0 = b.plan_incremental_sync(
                job_id=jid,
                files=seed_files,
                auth_device_id=dev_id,
                mode="full",
                run_id="run-cap-retry-0",
            )
            for item in seed_files:
                b.upload_chunk(
                    job_id=jid,
                    session_id=p0["sessionId"],
                    rel_path=item["relPath"],
                    offset=0,
                    chunk_bytes=seed_payload,
                    file_sha256=seed_sha,
                    auth_device_id=dev_id,
                )
            b.commit_incremental_sync(job_id=jid, session_id=p0["sessionId"], auth_device_id=dev_id)
            base_bytes = b._manifest_file(jid).stat().st_size
            self.assertEqual(len(b._manifests[jid]), 40)

            # Proportionally scaled limit: allow 41st 1B file, reject 42nd 1B file
            scaled_limit = base_bytes + 215
            run_id = "run-cap-retry-1"
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", scaled_limit):
                b.report_job_state(job_id=jid, auth_device_id=dev_id, phase="scanning", run_id=run_id)

                # 41st file commits normally
                d41 = b"1"
                s41 = hashlib.sha256(d41).hexdigest()
                p41 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f41.txt", "size": 1, "sha256": s41}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p41["sessionId"],
                    rel_path="f41.txt",
                    offset=0,
                    chunk_bytes=d41,
                    file_sha256=s41,
                    auth_device_id=dev_id,
                )
                b.commit_incremental_sync(job_id=jid, session_id=p41["sessionId"], auth_device_id=dev_id)
                self.assertEqual(len(b._manifests[jid]), 41)

                # 42nd file exceeds scaled_limit
                d42 = b"2"
                s42 = hashlib.sha256(d42).hexdigest()
                p42 = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": "f42.txt", "size": 1, "sha256": s42}],
                    auth_device_id=dev_id,
                    mode="batch",
                    run_id=run_id,
                )
                b.upload_chunk(
                    job_id=jid,
                    session_id=p42["sessionId"],
                    rel_path="f42.txt",
                    offset=0,
                    chunk_bytes=d42,
                    file_sha256=s42,
                    auth_device_id=dev_id,
                )

                # 1st commit fails with MANIFEST_TOO_LARGE
                with self.assertRaises(SecurityBoundaryError) as ctx1:
                    b.commit_incremental_sync(job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx1.exception.code, "MANIFEST_TOO_LARGE")

                # 2nd commit on the SAME session MUST ALSO fail with MANIFEST_TOO_LARGE (no silent ok/completed)
                with self.assertRaises(SecurityBoundaryError) as ctx2:
                    b.commit_incremental_sync(job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id)
                self.assertEqual(ctx2.exception.code, "MANIFEST_TOO_LARGE")

                # In-memory manifest stays at 41 items; session remains active & unconfirmed
                self.assertEqual(len(b._manifests[jid]), 41)
                self.assertNotIn("f42.txt", b._manifests[jid])
                job_now = next(j for j in b._state["jobs"] if j["id"] == jid)
                self.assertEqual(job_now["activeSessionId"], p42["sessionId"])
                self.assertFalse(job_now["serverConfirmedCompleted"])
                self.assertNotEqual(job_now["status"], "completed")

                # Terminal report must fail with COMMIT_REQUIRED (matching main)
                with self.assertRaises(SecurityBoundaryError) as ctx_term:
                    b.report_job_state(
                        job_id=jid,
                        auth_device_id=dev_id,
                        phase="completed",
                        run_id=run_id,
                    )
                self.assertEqual(ctx_term.exception.code, "COMMIT_REQUIRED")

                # Restart with same scaled limit: job stays unconfirmed, session preserved, retry still rejected
                b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
                job_restarted = next(j for j in b_restarted._state["jobs"] if j["id"] == jid)
                self.assertEqual(job_restarted["activeSessionId"], p42["sessionId"])
                self.assertFalse(job_restarted["serverConfirmedCompleted"])
                self.assertNotEqual(job_restarted["status"], "completed")
                self.assertEqual(len(b_restarted._manifests[jid]), 41)
                self.assertNotIn("f42.txt", b_restarted._manifests[jid])

                with self.assertRaises(SecurityBoundaryError) as ctx3:
                    b_restarted.commit_incremental_sync(
                        job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id
                    )
                self.assertEqual(ctx3.exception.code, "MANIFEST_TOO_LARGE")
                self.assertEqual(len(b_restarted._manifests[jid]), 41)

            # Once normal capacity is restored, retrying the preserved session succeeds cleanly
            res_ok = b_restarted.commit_incremental_sync(
                job_id=jid, session_id=p42["sessionId"], auth_device_id=dev_id
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(len(b_restarted._manifests[jid]), 42)
            self.assertIn("f42.txt", b_restarted._manifests[jid])
            p_next = b_restarted.plan_incremental_sync(
                job_id=jid,
                files=seed_files
                + [
                    {"relPath": "f41.txt", "size": 1, "sha256": s41},
                    {"relPath": "f42.txt", "size": 1, "sha256": s42},
                ],
                auth_device_id=dev_id,
                mode="batch",
                run_id="run-cap-retry-2",
            )
            self.assertEqual(p_next["uploadPaths"], [])

if __name__ == "__main__":
    unittest.main()
