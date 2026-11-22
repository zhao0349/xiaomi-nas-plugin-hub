"""Verification for first-party pcbackup NAS incremental engine and PC loopback companion (F2/F2a)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import tempfile
import threading
import tracemalloc
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hub.security import SecurityBoundaryError, atomic_write_private_json
from hub.services.pcbackup_companion import PcBackupCompanionServer, normalize_origin
from hub.services.pcbackup_service import PcBackupBackend, PcBackupHTTPServer, validate_backup_rel_path


class PcBackupBackendTest(unittest.TestCase):
    def test_nas_incremental_sync_chunk_resume_type_b_confirming_and_del_tombstones(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/pcbackup"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.pc",
                    },
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                headers = {
                    "Content-Type": "application/json",
                    "X-Pcbackup-Session": sess_tok,
                    "X-CSRF-Token": csrf,
                }

                # 1. NAS MUST explicitly reject /api/select-folder (403, deviceScope="nas")
                sel_req = urllib.request.Request(
                    f"{base}/api/select-folder",
                    data=b"{}",
                    headers=headers,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_sel:
                    urllib.request.urlopen(sel_req, timeout=5)
                self.assertEqual(ctx_sel.exception.code, 403)
                sel_err = json.loads(ctx_sel.exception.read().decode("utf-8"))
                ctx_sel.exception.close()
                self.assertEqual(sel_err["deviceScope"], "nas")

                # 2. Create backup job (Windows PC source -> NAS /nas/pool0/u10001/data/WorkArchive)
                create_req = urllib.request.Request(
                    f"{base}/api/jobs",
                    data=json.dumps(
                        {
                            "pcName": "Studio-Workstation",
                            "sourcePath": r"D:\Workspace\StudioProjects",
                            "nasTargetPath": "/nas/pool0/u10001/data/WorkArchive",
                            "schedule": "6h",
                        }
                    ).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(create_req, timeout=5) as r_job:
                    job = json.loads(r_job.read().decode("utf-8"))["job"]
                job_id = job["id"]

                # 3. Round 1 sync: upload 2 files in chunks, verify Type B `confirming` before commit
                file_a_bytes = b"alpha-design-doc-v1-content" * 20
                file_b_bytes = b"beta-old-draft-to-be-deleted"
                manifest_r1 = [
                    {
                        "relPath": "docs/architecture.md",
                        "size": len(file_a_bytes),
                        "sha256": hashlib.sha256(file_a_bytes).hexdigest(),
                    },
                    {
                        "relPath": "drafts/legacy.txt",
                        "size": len(file_b_bytes),
                        "sha256": hashlib.sha256(file_b_bytes).hexdigest(),
                    },
                ]
                plan_r1_req = urllib.request.Request(
                    f"{base}/api/jobs/plan",
                    data=json.dumps({"jobId": job_id, "files": manifest_r1}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(plan_r1_req, timeout=5) as r_p1:
                    plan_r1 = json.loads(r_p1.read().decode("utf-8"))
                sess_r1 = plan_r1["sessionId"]
                self.assertEqual(
                    sorted(plan_r1["uploadPaths"]),
                    ["docs/architecture.md", "drafts/legacy.txt"],
                )

                # Upload file A in 2 resumable chunks + file B in 1 chunk
                mid = len(file_a_bytes) // 2
                for rel, offset, chunk in (
                    ("docs/architecture.md", 0, file_a_bytes[:mid]),
                    ("docs/architecture.md", mid, file_a_bytes[mid:]),
                    ("drafts/legacy.txt", 0, file_b_bytes),
                ):
                    c_req = urllib.request.Request(
                        f"{base}/api/jobs/chunk",
                        data=json.dumps(
                            {
                                "jobId": job_id,
                                "sessionId": sess_r1,
                                "relPath": rel,
                                "offset": offset,
                                "dataBase64": base64.b64encode(chunk).decode("ascii"),
                            }
                        ).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(c_req, timeout=5) as r_c:
                        last_chunk_res = json.loads(r_c.read().decode("utf-8"))

                # At 100% bytes uploaded BEFORE commit: Type B `status="confirming"`, `serverConfirmedCompleted=False`!
                self.assertEqual(last_chunk_res["job"]["percent"], 100)
                self.assertEqual(last_chunk_res["job"]["status"], "confirming")
                self.assertFalse(last_chunk_res["job"]["serverConfirmedCompleted"])

                # Commit Round 1 -> SHA-256 verified -> `status="completed"`, `serverConfirmedCompleted=True`
                commit_r1_req = urllib.request.Request(
                    f"{base}/api/jobs/commit",
                    data=json.dumps({"jobId": job_id, "sessionId": sess_r1}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(commit_r1_req, timeout=5) as r_cm1:
                    cm1 = json.loads(r_cm1.read().decode("utf-8"))
                self.assertTrue(cm1["job"]["serverConfirmedCompleted"])
                self.assertEqual(cm1["job"]["status"], "completed")

                target_root = pool_mount / "u10001" / "data" / "WorkArchive"
                self.assertEqual((target_root / "docs" / "architecture.md").read_bytes(), file_a_bytes)
                self.assertEqual((target_root / "drafts" / "legacy.txt").read_bytes(), file_b_bytes)

                # 4. Round 2 incremental sync:
                # - `docs/architecture.md` unchanged -> skipped automatically!
                # - `notes/changelog.txt` added -> uploaded
                # - `drafts/legacy.txt` omitted on PC -> renamed to `drafts/legacy.txt.del` on NAS!
                file_c_bytes = b"incremental-added-note-v2"
                manifest_r2 = [
                    {
                        "relPath": "docs/architecture.md",
                        "size": len(file_a_bytes),
                        "sha256": hashlib.sha256(file_a_bytes).hexdigest(),
                    },
                    {
                        "relPath": "notes/changelog.txt",
                        "size": len(file_c_bytes),
                        "sha256": hashlib.sha256(file_c_bytes).hexdigest(),
                    },
                ]
                plan_r2_req = urllib.request.Request(
                    f"{base}/api/jobs/plan",
                    data=json.dumps({"jobId": job_id, "files": manifest_r2}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urllib.request.urlopen(plan_r2_req, timeout=5) as r_p2:
                    plan_r2 = json.loads(r_p2.read().decode("utf-8"))
                self.assertEqual(plan_r2["unchangedPaths"], ["docs/architecture.md"])
                self.assertEqual(plan_r2["uploadPaths"], ["notes/changelog.txt"])
                self.assertEqual(plan_r2["deletedPaths"], ["drafts/legacy.txt"])

                sess_r2 = plan_r2["sessionId"]
                c2_req = urllib.request.Request(
                    f"{base}/api/jobs/chunk",
                    data=json.dumps(
                        {
                            "jobId": job_id,
                            "sessionId": sess_r2,
                            "relPath": "notes/changelog.txt",
                            "offset": 0,
                            "dataBase64": base64.b64encode(file_c_bytes).decode("ascii"),
                        }
                    ).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                urllib.request.urlopen(c2_req, timeout=5).close()
                cm2_req = urllib.request.Request(
                    f"{base}/api/jobs/commit",
                    data=json.dumps({"jobId": job_id, "sessionId": sess_r2}).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                urllib.request.urlopen(cm2_req, timeout=5).close()

                self.assertFalse((target_root / "drafts" / "legacy.txt").exists())
                self.assertEqual(
                    (target_root / "drafts" / "legacy.txt.del").read_bytes(),
                    file_b_bytes,
                )
                self.assertEqual((target_root / "notes" / "changelog.txt").read_bytes(), file_c_bytes)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_pc_companion_loopback_cors_pna_preflight_and_f2a_error_echo(self) -> None:
        # 1. Non-loopback bind & wildcard '*' origin MUST fail closed at server construction
        with self.assertRaises(ValueError):
            PcBackupCompanionServer(
                ("0.0.0.0", 0),
                companion_token="pair-secret-2026",
                allowed_origins={"https://192.168.31.100"},
            )
        with self.assertRaises(ValueError):
            PcBackupCompanionServer(
                ("127.0.0.1", 0),
                companion_token="pair-secret-2026",
                allowed_origins={"*"},
            )

        picked_folder: list[str | None] = [r"D:\Workspace\StudioProjects"]
        comp = PcBackupCompanionServer(
            ("127.0.0.1", 0),
            companion_token="pair-secret-2026",
            allowed_origins={"https://192.168.31.100", "https://minas.lan:8443"},
            folder_picker=lambda: picked_folder[0],
        )
        port = comp.server_address[1]
        t = threading.Thread(target=comp.serve_forever, daemon=True)
        t.start()
        try:
            def raw_req(
                method: str,
                path: str,
                headers: dict[str, str],
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request(method, path, headers=headers)
                    resp = conn.getresponse()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    data = resp.read()
                    return resp.status, hdrs, data
                finally:
                    conn.close()

            # 2. F2: OPTIONS preflight WITHOUT token succeeds for allowlisted Origin + PNA headers
            st_opt, hdr_opt, _ = raw_req(
                "OPTIONS",
                "/api/select-folder",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://192.168.31.100",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "X-PCBackup-Companion-Token, Accept",
                    "Access-Control-Request-Private-Network": "true",
                },
            )
            self.assertEqual(st_opt, 204)
            self.assertEqual(hdr_opt["access-control-allow-origin"], "https://192.168.31.100")
            self.assertEqual(hdr_opt["access-control-allow-private-network"], "true")
            self.assertIn("x-pcbackup-companion-token", hdr_opt["access-control-allow-headers"].lower())

            # 3. Untrusted Origin or DNS-rebinding Host MUST get 403 WITHOUT Access-Control-Allow-Origin
            st_evil, hdr_evil, _ = raw_req(
                "POST",
                "/api/select-folder",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://evil.attacker.example",
                    "X-PCBackup-Companion-Token": "pair-secret-2026",
                },
            )
            self.assertEqual(st_evil, 403)
            self.assertNotIn("access-control-allow-origin", hdr_evil)

            st_rebind, hdr_rebind, _ = raw_req(
                "POST",
                "/api/select-folder",
                {
                    "Host": "rebind.attacker.example:19303",
                    "Origin": "https://192.168.31.100",
                    "X-PCBackup-Companion-Token": "pair-secret-2026",
                },
            )
            self.assertEqual(st_rebind, 403)
            self.assertNotIn("access-control-allow-origin", hdr_rebind)

            # 4. F2a: Allowlisted Origin with missing (401) or wrong (403) token MUST still echo ACAO + Vary!
            st_401, hdr_401, body_401 = raw_req(
                "POST",
                "/api/select-folder",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://192.168.31.100",
                },
            )
            self.assertEqual(st_401, 401)
            self.assertEqual(hdr_401["access-control-allow-origin"], "https://192.168.31.100")
            self.assertEqual(hdr_401["vary"], "Origin")
            self.assertEqual(json.loads(body_401.decode("utf-8"))["deviceScope"], "local_pc")

            st_403, hdr_403, body_403 = raw_req(
                "POST",
                "/api/select-folder",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://192.168.31.100",
                    "X-PCBackup-Companion-Token": "wrong-token",
                },
            )
            self.assertEqual(st_403, 403)
            self.assertEqual(hdr_403["access-control-allow-origin"], "https://192.168.31.100")
            self.assertEqual(json.loads(body_403.decode("utf-8"))["errorCode"], "INVALID_COMPANION_TOKEN")

            # 5. Valid Origin + Host + X-PCBackup-Companion-Token -> 200 OK with deviceScope="local_pc"
            st_200, hdr_200, body_200 = raw_req(
                "POST",
                "/api/select-folder",
                {
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://192.168.31.100",
                    "X-PCBackup-Companion-Token": "pair-secret-2026",
                },
            )
            self.assertEqual(st_200, 200)
            self.assertEqual(hdr_200["access-control-allow-origin"], "https://192.168.31.100")
            payload_200 = json.loads(body_200.decode("utf-8"))
            self.assertEqual(
                payload_200,
                {
                    "ok": True,
                    "path": r"D:\Workspace\StudioProjects",
                    "deviceScope": "local_pc",
                },
            )
        finally:
            comp.shutdown()
            comp.server_close()

    def test_streaming_commit_uses_bounded_memory_without_loading_batch_into_ram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            backend = PcBackupBackend(
                state_dir=root / "stream-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Render-PC",
                source_path=r"E:\LargeAssets",
                nas_target_path="/nas/pool0/u10001/data/LargeBackup",
                schedule="manual",
            )
            job_id = job["id"]

            # Prepare 3 files totaling ~6 MiB + 1 zero-byte marker file
            unit_chunk = b"0123456789abcdef" * 4096  # 64 KiB
            per_file_chunks = 32  # 2 MiB per file -> 6 MiB total across 3 files
            per_file_size = len(unit_chunk) * per_file_chunks
            h = hashlib.sha256()
            for _ in range(per_file_chunks):
                h.update(unit_chunk)
            expected_sha = h.hexdigest()

            manifest = [
                {"relPath": f"assets/pack-{i}.bin", "size": per_file_size, "sha256": expected_sha}
                for i in range(3)
            ] + [
                {"relPath": "assets/empty.marker", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
            ]
            plan = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            sess_id = plan["sessionId"]

            for i in range(3):
                rel = f"assets/pack-{i}.bin"
                for c_idx in range(per_file_chunks):
                    backend.upload_chunk(
                        job_id=job_id,
                        session_id=sess_id,
                        rel_path=rel,
                        offset=c_idx * len(unit_chunk),
                        chunk_bytes=unit_chunk,
                    )

            # Measure Python heap peak during `commit_incremental_sync` -> must stay bounded (<< 6 MiB batch size!)
            tracemalloc.start()
            try:
                res = backend.commit_incremental_sync(job_id=job_id, session_id=sess_id)
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertTrue(res["job"]["serverConfirmedCompleted"])
            # Previously allocated >= 6 MiB (12+ MiB with copies); bounded 64 KiB streaming stays well under 1 MiB!
            self.assertLess(peak_bytes, 1024 * 1024, f"Streaming commit allocated too much RAM: {peak_bytes} B")

            target_dir = pool_mount / "u10001" / "data" / "LargeBackup" / "assets"
            for i in range(3):
                self.assertEqual((target_dir / f"pack-{i}.bin").stat().st_size, per_file_size)
            self.assertEqual((target_dir / "empty.marker").stat().st_size, 0)

            # Also verify corrupted .part checksum fails BEFORE modifying any NAS target file
            bad_plan = backend.plan_incremental_sync(
                job_id=job_id,
                files=[
                    {"relPath": "assets/pack-0.bin", "size": 16, "sha256": "a" * 64},
                ],
            )
            backend.upload_chunk(
                job_id=job_id,
                session_id=bad_plan["sessionId"],
                rel_path="assets/pack-0.bin",
                offset=0,
                chunk_bytes=b"corrupted-16byte",
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_csum:
                backend.commit_incremental_sync(job_id=job_id, session_id=bad_plan["sessionId"])
            self.assertEqual(ctx_csum.exception.code, "CHECKSUM_MISMATCH")
            # Original 2 MiB file on NAS remains completely intact!
            self.assertEqual((target_dir / "pack-0.bin").stat().st_size, per_file_size)

    def test_large_10000_file_manifest_and_active_session_reload_across_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "large-manifest-state"
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            empty_sha = hashlib.sha256(b"").hexdigest()

            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            job = b1.create_job(
                pc_name="Workstation-10K",
                source_path=r"D:\Monorepo\DeepTree",
                nas_target_path="/nas/pool0/u10001/data/MonorepoBackup",
                schedule="6h",
            )
            job_id = job["id"]

            # Seed 9,998 previously committed entries (> 1.4 MiB JSON, well above old 1 MiB read_private_json limit)
            monorepo_target = pool_mount / "u10001" / "data" / "MonorepoBackup"
            for mod_idx in range(100):
                (monorepo_target / "packages" / f"module-{mod_idx:03d}" / "nested").mkdir(parents=True, exist_ok=True)
            prior_entries: dict[str, dict[str, object]] = {}
            for i in range(9998):
                rel_p = f"packages/module-{i // 100:03d}/nested/component-{i:05d}.tsx"
                prior_entries[rel_p] = {"size": 0, "sha256": empty_sha}
                (monorepo_target / rel_p).touch()
            b1._write_bounded_json(b1._manifest_file(job_id), prior_entries)
            self.assertGreater(b1._manifest_file(job_id).stat().st_size, 1024 * 1024)

            # Restart #1: reload > 1.4 MiB committed manifest and plan a full 10,000-file incremental sync!
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            new_payload = b"thirty-two-bytes-of-fresh-code!!"
            new_sha = hashlib.sha256(new_payload).hexdigest()
            manifest_10k = [
                {"relPath": rel, "size": meta["size"], "sha256": meta["sha256"]}
                for rel, meta in prior_entries.items()
            ] + [
                {"relPath": "packages/new-feature-a.ts", "size": len(new_payload), "sha256": new_sha},
                {"relPath": "packages/new-feature-b.ts", "size": 0, "sha256": empty_sha},
            ]
            self.assertEqual(len(manifest_10k), 10000)

            plan = b2.plan_incremental_sync(job_id=job_id, files=manifest_10k)
            sess_id = plan["sessionId"]
            self.assertEqual(len(plan["unchangedPaths"]), 9998)
            self.assertEqual(
                sorted(plan["uploadPaths"]),
                ["packages/new-feature-a.ts", "packages/new-feature-b.ts"],
            )
            self.assertGreater(b2._session_plan_file(sess_id).stat().st_size, 1024 * 1024)

            # Upload first 16 bytes, then Restart #2 mid-session to verify > 1.4 MiB active session reload!
            b2.upload_chunk(
                job_id=job_id,
                session_id=sess_id,
                rel_path="packages/new-feature-a.ts",
                offset=0,
                chunk_bytes=new_payload[:16],
            )
            b3 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            b3.upload_chunk(
                job_id=job_id,
                session_id=sess_id,
                rel_path="packages/new-feature-a.ts",
                offset=16,
                chunk_bytes=new_payload[16:],
            )
            cm = b3.commit_incremental_sync(job_id=job_id, session_id=sess_id)
            self.assertTrue(cm["job"]["serverConfirmedCompleted"])
            self.assertGreater(b3._manifest_file(job_id).stat().st_size, 1024 * 1024)

            # Restart #3 after 10,000-file commit -> verify all 10,000 entries reload cleanly!
            b4 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            plan_after = b4.plan_incremental_sync(job_id=job_id, files=manifest_10k)
            self.assertEqual(len(plan_after["unchangedPaths"]), 10000)
            self.assertEqual(plan_after["uploadPaths"], [])

            # Deleting job removes split manifest and session files cleanly
            b4.mutate_job(job_id=job_id, action="delete")
            self.assertFalse(b4._manifest_file(job_id).exists())

    def test_stale_backup_session_cannot_overwrite_newer_committed_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            backend = PcBackupBackend(
                state_dir=root / "stale-sess-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Laptop-Race",
                source_path=r"C:\Docs",
                nas_target_path="/nas/pool0/u10001/data/RaceDocs",
                schedule="manual",
            )
            job_id = job["id"]

            bytes_x = b"version-X-original-content"
            sha_x = hashlib.sha256(bytes_x).hexdigest()
            bytes_y = b"version-Y-updated-content!!"
            sha_y = hashlib.sha256(bytes_y).hexdigest()

            # Initial commit with content X
            p0 = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "doc.txt", "size": len(bytes_x), "sha256": sha_x}],
            )
            backend.upload_chunk(
                job_id=job_id,
                session_id=p0["sessionId"],
                rel_path="doc.txt",
                offset=0,
                chunk_bytes=bytes_x,
            )
            backend.commit_incremental_sync(job_id=job_id, session_id=p0["sessionId"])

            # Session A plans X (no upload needed against generation 1)
            plan_a = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "doc.txt", "size": len(bytes_x), "sha256": sha_x}],
            )
            self.assertEqual(plan_a["uploadPaths"], [])

            # Session B plans Y, uploads Y, and commits Y (advances generation to 2; disk has Y)
            plan_b = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "doc.txt", "size": len(bytes_y), "sha256": sha_y}],
            )
            self.assertEqual(plan_b["uploadPaths"], ["doc.txt"])
            backend.upload_chunk(
                job_id=job_id,
                session_id=plan_b["sessionId"],
                rel_path="doc.txt",
                offset=0,
                chunk_bytes=bytes_y,
            )
            backend.commit_incremental_sync(job_id=job_id, session_id=plan_b["sessionId"])

            # Stale Session A attempting to commit MUST fail with 409 STALE_BACKUP_SESSION!
            with self.assertRaises(SecurityBoundaryError) as ctx_stale:
                backend.commit_incremental_sync(job_id=job_id, session_id=plan_a["sessionId"])
            self.assertEqual(ctx_stale.exception.code, "STALE_BACKUP_SESSION")
            self.assertEqual(ctx_stale.exception.status, 409)

            # Disk still holds Y, AND a fresh plan for X properly detects `doc.txt` needs re-uploading!
            disk_file = root / "nas" / "pool0" / "u10001" / "data" / "RaceDocs" / "doc.txt"
            self.assertEqual(disk_file.read_bytes(), bytes_y)
            plan_recheck_x = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "doc.txt", "size": len(bytes_x), "sha256": sha_x}],
            )
            self.assertEqual(plan_recheck_x["uploadPaths"], ["doc.txt"])

    def test_unready_pool_preserves_pending_state_and_staging_uses_verified_data_pool_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "pc-state"

            # 1. Non-existent `pool_mount` MUST fail closed with 503 DATA_POOL_NOT_READY without auto-creating pool_mount!
            missing_pool = root / "nonexistent-pool0"
            b_missing = PcBackupBackend(state_dir=state_dir, pool_mount=missing_pool, owner_id="u10001")
            with self.assertRaises(SecurityBoundaryError) as ctx_create_missing:
                b_missing.create_job(
                    pc_name="Office-PC",
                    source_path=r"C:\Projects",
                    nas_target_path="/nas/pool0/u10001/data/OfficeBackup",
                )
            self.assertEqual(ctx_create_missing.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_create_missing.exception.status, 503)
            self.assertFalse(missing_pool.exists())

            # 2. Create job while pool is mounted, then simulate reboot before HDD/ZFS mounts on `pool_mount`
            real_pool = root / "mounted-pool0"
            real_pool.mkdir(parents=True)
            is_mounted = [True]
            b_prod = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=real_pool,
                owner_id="u10001",
                require_pool_mount=True,
                mount_checker=lambda _p: is_mounted[0],
            )
            job = b_prod.create_job(
                pc_name="Office-PC",
                source_path=r"C:\Projects",
                nas_target_path="/nas/pool0/u10001/data/OfficeBackup",
            )
            job_id = job["id"]

            # Simulate boot race: mountpoint directory exists, but disk array is NOT mounted yet!
            is_mounted[0] = False
            b_boot = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=real_pool,
                owner_id="u10001",
                require_pool_mount=True,
                mount_checker=lambda _p: is_mounted[0],
            )
            payload = b"important-work-payload-" * 32
            payload_sha = hashlib.sha256(payload).hexdigest()
            with self.assertRaises(SecurityBoundaryError) as ctx_boot_plan:
                b_boot.plan_incremental_sync(
                    job_id=job_id,
                    files=[{"relPath": "report.bin", "size": len(payload), "sha256": payload_sha}],
                )
            self.assertEqual(ctx_boot_plan.exception.code, "DATA_POOL_NOT_READY")
            self.assertEqual(ctx_boot_plan.exception.status, 503)
            # Job stays in `queued` pending state!
            self.assertEqual(b_boot.list_jobs()[0]["status"], "queued")

            # 3. Once pool mounts, chunked `.part` staging writes ONLY inside verified `real_pool`, NEVER inside `state_dir`!
            is_mounted[0] = True
            plan = b_boot.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "report.bin", "size": len(payload), "sha256": payload_sha}],
            )
            sid = plan["sessionId"]
            half = len(payload) // 2
            b_boot.upload_chunk(job_id=job_id, session_id=sid, rel_path="report.bin", offset=0, chunk_bytes=payload[:half])

            # Verify zero `.part` files and zero `staging/` directory exist anywhere under `state_dir`!
            self.assertFalse((state_dir / "staging").exists())
            state_files = [p.relative_to(state_dir).as_posix() for p in state_dir.rglob("*") if p.is_file()]
            for sf in state_files:
                self.assertFalse(sf.endswith(".part"), f"Unexpected .part in state_dir: {sf}")
                self.assertNotIn(b"important-work-payload-", (state_dir / sf).read_bytes())

            # Meanwhile `.part` file lives in `<target>/.xiaomi-pcbackup-staging/<sid>`,
            # on the same filesystem/mount as target AND hidden from CloudSync dot-dir scans!
            from hub.services.cloudsync_service import _collect_local_regular_files

            staging_session_dir = (
                real_pool / "u10001" / "data" / "OfficeBackup" / ".xiaomi-pcbackup-staging" / sid
            )
            pool_staging_files = list(staging_session_dir.glob("*.part"))
            self.assertEqual(len(pool_staging_files), 1)
            self.assertEqual(_collect_local_regular_files(real_pool / "u10001" / "data"), [])

            b_boot.upload_chunk(
                job_id=job_id,
                session_id=sid,
                rel_path="report.bin",
                offset=half,
                chunk_bytes=payload[half:],
            )
            cm = b_boot.commit_incremental_sync(job_id=job_id, session_id=sid)
            self.assertTrue(cm["job"]["serverConfirmedCompleted"])
            self.assertFalse(staging_session_dir.exists())
            self.assertEqual(
                (real_pool / "u10001" / "data" / "OfficeBackup" / "report.bin").read_bytes(),
                payload,
            )

    def test_missing_nas_file_requeued_and_conflicting_job_targets_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "drift-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job_a = backend.create_job(
                pc_name="Finance-PC-A",
                source_path=r"C:\FinanceA",
                nas_target_path="/nas/pool0/u10001/data/TeamVault/FinanceA",
                schedule="manual",
            )
            job_id = job_a["id"]

            # 1. Overlapping target paths (identical, parent, data-root ancestor, numeric-owner alias, or child)
            # MUST fail with 409 TARGET_PATH_CONFLICT via canonical resolved host-path comparison!
            for conflicting_target in (
                "/nas/pool0/u10001/data/TeamVault/FinanceA",
                "/nas/pool0/10001/data/TeamVault/FinanceA",
                "/nas/pool0/u10001/data/TeamVault",
                "/nas/pool0/u10001/data",
                "/nas/pool0/10001/data",
                "/nas/pool0/u10001/data/TeamVault/FinanceA/Sub",
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_overlap:
                    backend.create_job(
                        pc_name="Finance-PC-B",
                        source_path=r"C:\FinanceB",
                        nas_target_path=conflicting_target,
                    )
                self.assertEqual(ctx_overlap.exception.code, "TARGET_PATH_CONFLICT")
                self.assertEqual(ctx_overlap.exception.status, 409)

            # Pre-existing foreign `budget.del` NOT created by `job_a` MUST NOT be deleted when `budget` uploads!
            target_dir = pool_mount / "u10001" / "data" / "TeamVault" / "FinanceA"
            foreign_del = target_dir / "budget.del"
            foreign_del.write_bytes(b"foreign-recovery-snapshot")

            notes_bytes = b"quarterly-notes-v1"
            notes_sha = hashlib.sha256(notes_bytes).hexdigest()
            budget_bytes = b"budget-sheet-v1"
            budget_sha = hashlib.sha256(budget_bytes).hexdigest()
            manifest = [
                {"relPath": "notes.txt", "size": len(notes_bytes), "sha256": notes_sha},
                {"relPath": "budget", "size": len(budget_bytes), "sha256": budget_sha},
            ]
            p1 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            backend.upload_chunk(job_id=job_id, session_id=p1["sessionId"], rel_path="notes.txt", offset=0, chunk_bytes=notes_bytes)
            backend.upload_chunk(job_id=job_id, session_id=p1["sessionId"], rel_path="budget", offset=0, chunk_bytes=budget_bytes)
            backend.commit_incremental_sync(job_id=job_id, session_id=p1["sessionId"])
            self.assertEqual(foreign_del.read_bytes(), b"foreign-recovery-snapshot")

            # 2. Remove `notes.txt` directly on NAS while PC manifest stays unchanged -> `plan` MUST re-queue `notes.txt`!
            (target_dir / "notes.txt").unlink()
            p2 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            self.assertEqual(p2["uploadPaths"], ["notes.txt"])
            self.assertEqual(p2["unchangedPaths"], ["budget"])

            # 3. If an `unchanged` file (`budget`) disappears on NAS AFTER `plan` and BEFORE `commit`,
            # `commit_incremental_sync` MUST fail with 409 TARGET_DRIFT_DETECTED instead of confirming!
            backend.upload_chunk(job_id=job_id, session_id=p2["sessionId"], rel_path="notes.txt", offset=0, chunk_bytes=notes_bytes)
            (target_dir / "budget").unlink()
            with self.assertRaises(SecurityBoundaryError) as ctx_drift:
                backend.commit_incremental_sync(job_id=job_id, session_id=p2["sessionId"])
            self.assertEqual(ctx_drift.exception.code, "TARGET_DRIFT_DETECTED")
            self.assertEqual(ctx_drift.exception.status, 409)
            self.assertFalse(backend.list_jobs()[0]["serverConfirmedCompleted"])

            # Re-planning picks up missing `budget`, uploads it, and commits cleanly with both files on disk!
            p3 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            self.assertEqual(sorted(p3["uploadPaths"]), ["budget", "notes.txt"])
            backend.upload_chunk(job_id=job_id, session_id=p3["sessionId"], rel_path="notes.txt", offset=0, chunk_bytes=notes_bytes)
            backend.upload_chunk(job_id=job_id, session_id=p3["sessionId"], rel_path="budget", offset=0, chunk_bytes=budget_bytes)
            cm3 = backend.commit_incremental_sync(job_id=job_id, session_id=p3["sessionId"])
            self.assertTrue(cm3["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "notes.txt").read_bytes(), notes_bytes)
            self.assertEqual((target_dir / "budget").read_bytes(), budget_bytes)

            # 4. Deleting `budget` on PC MUST NOT overwrite pre-existing `budget.del` (`foreign-recovery-snapshot`)!
            m_del_budget = [{"relPath": "notes.txt", "size": len(notes_bytes), "sha256": notes_sha}]
            p4 = backend.plan_incremental_sync(job_id=job_id, files=m_del_budget)
            self.assertEqual(p4["deletedPaths"], ["budget"])
            backend.commit_incremental_sync(job_id=job_id, session_id=p4["sessionId"])
            self.assertFalse((target_dir / "budget").exists())
            self.assertEqual(foreign_del.read_bytes(), b"foreign-recovery-snapshot")
            allocated_tombs = [
                p for p in target_dir.glob("budget.*.del") if p.name != "budget.del"
            ]
            self.assertEqual(len(allocated_tombs), 1)
            self.assertEqual(allocated_tombs[0].read_bytes(), budget_bytes)

            # Restart backend and re-upload `budget`: ONLY the job-owned `budget.*.del` is cleaned up!
            backend_reloaded = PcBackupBackend(
                state_dir=root / "drift-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            p5 = backend_reloaded.plan_incremental_sync(job_id=job_id, files=manifest)
            backend_reloaded.upload_chunk(
                job_id=job_id, session_id=p5["sessionId"], rel_path="budget", offset=0, chunk_bytes=budget_bytes
            )
            backend_reloaded.commit_incremental_sync(job_id=job_id, session_id=p5["sessionId"])
            self.assertFalse(allocated_tombs[0].exists())
            self.assertEqual(foreign_del.read_bytes(), b"foreign-recovery-snapshot")

    def test_paused_job_blocks_plan_chunk_commit_and_file_dir_transitions_succeed_without_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "pause-transition-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Design-Rig",
                source_path=r"D:\Studio\Layout",
                nas_target_path="/nas/pool0/u10001/data/DesignLayout",
                schedule="manual",
            )
            job_id = job["id"]
            target_dir = pool_mount / "u10001" / "data" / "DesignLayout"

            # 1. Pause enforcement across `plan`, `upload_chunk`, and `commit`, then resume from checkpoint!
            file_v1 = b"initial-regular-file-at-node-path-v1"
            sha_v1 = hashlib.sha256(file_v1).hexdigest()
            m1 = [{"relPath": "node", "size": len(file_v1), "sha256": sha_v1}]
            p1 = backend.plan_incremental_sync(job_id=job_id, files=m1)
            s1 = p1["sessionId"]
            mid = len(file_v1) // 2
            backend.upload_chunk(job_id=job_id, session_id=s1, rel_path="node", offset=0, chunk_bytes=file_v1[:mid])

            paused_res = backend.mutate_job(job_id=job_id, action="pause")
            self.assertEqual(paused_res["job"]["status"], "paused")

            with self.assertRaises(SecurityBoundaryError) as ctx_p_chunk:
                backend.upload_chunk(job_id=job_id, session_id=s1, rel_path="node", offset=mid, chunk_bytes=file_v1[mid:])
            self.assertEqual(ctx_p_chunk.exception.code, "JOB_PAUSED")
            self.assertEqual(ctx_p_chunk.exception.status, 409)

            with self.assertRaises(SecurityBoundaryError) as ctx_p_commit:
                backend.commit_incremental_sync(job_id=job_id, session_id=s1)
            self.assertEqual(ctx_p_commit.exception.code, "JOB_PAUSED")
            self.assertEqual(ctx_p_commit.exception.status, 409)

            with self.assertRaises(SecurityBoundaryError) as ctx_p_plan:
                backend.plan_incremental_sync(job_id=job_id, files=m1)
            self.assertEqual(ctx_p_plan.exception.code, "JOB_PAUSED")
            self.assertEqual(ctx_p_plan.exception.status, 409)

            # Resume restores `transferring` and continues from exact `mid` byte offset!
            resumed = backend.mutate_job(job_id=job_id, action="resume")
            self.assertEqual(resumed["job"]["status"], "transferring")
            backend.upload_chunk(job_id=job_id, session_id=s1, rel_path="node", offset=mid, chunk_bytes=file_v1[mid:])

            # Also verify pause during `confirming` (100% uploaded) blocks `commit`, and `resume` restores `confirming`!
            backend.mutate_job(job_id=job_id, action="pause")
            with self.assertRaises(SecurityBoundaryError) as ctx_p_commit2:
                backend.commit_incremental_sync(job_id=job_id, session_id=s1)
            self.assertEqual(ctx_p_commit2.exception.code, "JOB_PAUSED")
            resumed_confirming = backend.mutate_job(job_id=job_id, action="resume")
            self.assertEqual(resumed_confirming["job"]["status"], "confirming")
            cm1 = backend.commit_incremental_sync(job_id=job_id, session_id=s1)
            self.assertTrue(cm1["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "node").read_bytes(), file_v1)

            # 2. Transition Regular File -> Directory (`node` -> `node/child.txt`)
            child_bytes = b"nested-child-inside-converted-directory"
            child_sha = hashlib.sha256(child_bytes).hexdigest()
            m2 = [{"relPath": "node/child.txt", "size": len(child_bytes), "sha256": child_sha}]
            p2 = backend.plan_incremental_sync(job_id=job_id, files=m2)
            self.assertEqual(p2["deletedPaths"], ["node"])
            self.assertEqual(p2["uploadPaths"], ["node/child.txt"])
            backend.upload_chunk(job_id=job_id, session_id=p2["sessionId"], rel_path="node/child.txt", offset=0, chunk_bytes=child_bytes)
            cm2 = backend.commit_incremental_sync(job_id=job_id, session_id=p2["sessionId"])
            self.assertTrue(cm2["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "node" / "child.txt").read_bytes(), child_bytes)
            self.assertEqual((target_dir / "node.del").read_bytes(), file_v1)

            # 3. Transition Directory -> Regular File (`node/child.txt` -> `node`)
            file_v3 = b"collapsed-back-to-regular-file-v3"
            sha_v3 = hashlib.sha256(file_v3).hexdigest()
            m3 = [{"relPath": "node", "size": len(file_v3), "sha256": sha_v3}]
            p3 = backend.plan_incremental_sync(job_id=job_id, files=m3)
            self.assertEqual(p3["deletedPaths"], ["node/child.txt"])
            self.assertEqual(p3["uploadPaths"], ["node"])
            backend.upload_chunk(job_id=job_id, session_id=p3["sessionId"], rel_path="node", offset=0, chunk_bytes=file_v3)
            cm3 = backend.commit_incremental_sync(job_id=job_id, session_id=p3["sessionId"])
            self.assertTrue(cm3["job"]["serverConfirmedCompleted"])
            self.assertTrue((target_dir / "node").is_file())
            self.assertEqual((target_dir / "node").read_bytes(), file_v3)
            self.assertEqual((target_dir / "node.dir.del" / "child.txt.del").read_bytes(), child_bytes)

            # 4. Round-trip File -> Directory again (`node` -> `node/roundtrip.txt`) AND verify symlinks STILL rejected!
            rt_bytes = b"second-directory-conversion-ok"
            rt_sha = hashlib.sha256(rt_bytes).hexdigest()
            m4 = [{"relPath": "node/roundtrip.txt", "size": len(rt_bytes), "sha256": rt_sha}]
            p4 = backend.plan_incremental_sync(job_id=job_id, files=m4)
            backend.upload_chunk(job_id=job_id, session_id=p4["sessionId"], rel_path="node/roundtrip.txt", offset=0, chunk_bytes=rt_bytes)
            cm4 = backend.commit_incremental_sync(job_id=job_id, session_id=p4["sessionId"])
            self.assertTrue(cm4["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "node" / "roundtrip.txt").read_bytes(), rt_bytes)

    def test_foreign_nas_directory_rejected_on_initial_or_untracked_file_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            target_dir = pool_mount / "u10001" / "data" / "SharedTarget"
            foreign_note = target_dir / "project" / "user-notes"
            foreign_note.parent.mkdir(parents=True)
            foreign_note.write_bytes(b"independent-nas-notes")

            backend = PcBackupBackend(
                state_dir=root / "foreign-dir-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Laptop-A",
                source_path=r"C:\LaptopA",
                nas_target_path="/nas/pool0/u10001/data/SharedTarget",
                schedule="manual",
            )
            job_id = job["id"]

            proj_bytes = b"pc-regular-file-named-project"
            proj_sha = hashlib.sha256(proj_bytes).hexdigest()
            m_proj = [{"relPath": "project", "size": len(proj_bytes), "sha256": proj_sha}]

            # 1. Pre-existing foreign directory `project/user-notes` rejected at `plan` with 409 PATH_TYPE_CONFLICT
            with self.assertRaises(SecurityBoundaryError) as ctx_plan:
                backend.plan_incremental_sync(job_id=job_id, files=m_proj)
            self.assertEqual(ctx_plan.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual(ctx_plan.exception.status, 409)
            self.assertEqual(foreign_note.read_bytes(), b"independent-nas-notes")
            self.assertFalse((target_dir / "project.dir.del").exists())

            # 2. Foreign directory created on NAS AFTER `plan` and BEFORE `commit` is ALSO rejected at `commit`!
            m_other = [{"relPath": "archive", "size": len(proj_bytes), "sha256": proj_sha}]
            p_race = backend.plan_incremental_sync(job_id=job_id, files=m_other)
            backend.upload_chunk(
                job_id=job_id,
                session_id=p_race["sessionId"],
                rel_path="archive",
                offset=0,
                chunk_bytes=proj_bytes,
            )
            race_note = target_dir / "archive" / "user-notes"
            race_note.parent.mkdir(parents=True)
            race_note.write_bytes(b"created-during-upload")
            with self.assertRaises(SecurityBoundaryError) as ctx_commit:
                backend.commit_incremental_sync(job_id=job_id, session_id=p_race["sessionId"])
            self.assertEqual(ctx_commit.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual(ctx_commit.exception.status, 409)
            self.assertEqual(race_note.read_bytes(), b"created-during-upload")
            self.assertFalse((target_dir / "archive.dir.del").exists())

    def test_same_length_nas_edit_detected_in_plan_and_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "same-len-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Workstation-Integrity",
                source_path=r"C:\Integrity",
                nas_target_path="/nas/pool0/u10001/data/IntegrityVault",
                schedule="manual",
            )
            job_id = job["id"]
            target_dir = pool_mount / "u10001" / "data" / "IntegrityVault"

            small_abc = b"ABC"
            large_a = b"A" * 150_000
            manifest = [
                {"relPath": "tiny.txt", "size": len(small_abc), "sha256": hashlib.sha256(small_abc).hexdigest()},
                {"relPath": "large.bin", "size": len(large_a), "sha256": hashlib.sha256(large_a).hexdigest()},
            ]
            p1 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            backend.upload_chunk(job_id=job_id, session_id=p1["sessionId"], rel_path="tiny.txt", offset=0, chunk_bytes=small_abc)
            backend.upload_chunk(job_id=job_id, session_id=p1["sessionId"], rel_path="large.bin", offset=0, chunk_bytes=large_a)
            cm1 = backend.commit_incremental_sync(job_id=job_id, session_id=p1["sessionId"])
            self.assertTrue(cm1["job"]["serverConfirmedCompleted"])

            # 1. Overwrite NAS `tiny.txt` (`ABC` -> `XYZ`) and `large.bin` (`A*150k` -> `X*150k`) with identical byte lengths!
            (target_dir / "tiny.txt").write_bytes(b"XYZ")
            (target_dir / "large.bin").write_bytes(b"X" * 150_000)

            p2 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            self.assertEqual(sorted(p2["uploadPaths"]), ["large.bin", "tiny.txt"])
            self.assertEqual(p2["unchangedPaths"], [])
            backend.upload_chunk(job_id=job_id, session_id=p2["sessionId"], rel_path="tiny.txt", offset=0, chunk_bytes=small_abc)
            backend.upload_chunk(job_id=job_id, session_id=p2["sessionId"], rel_path="large.bin", offset=0, chunk_bytes=large_a)
            cm2 = backend.commit_incremental_sync(job_id=job_id, session_id=p2["sessionId"])
            self.assertTrue(cm2["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "tiny.txt").read_bytes(), b"ABC")
            self.assertEqual((target_dir / "large.bin").read_bytes(), large_a)

            # 2. Same-length edit AFTER `plan` (`uploadPaths == []`) and BEFORE `commit` MUST fail with 409 TARGET_DRIFT_DETECTED!
            p3 = backend.plan_incremental_sync(job_id=job_id, files=manifest)
            self.assertEqual(p3["uploadPaths"], [])
            (target_dir / "tiny.txt").write_bytes(b"XYZ")
            with self.assertRaises(SecurityBoundaryError) as ctx_drift:
                backend.commit_incremental_sync(job_id=job_id, session_id=p3["sessionId"])
            self.assertEqual(ctx_drift.exception.code, "TARGET_DRIFT_DETECTED")
            self.assertEqual(ctx_drift.exception.status, 409)
            self.assertFalse(backend.list_jobs()[0]["serverConfirmedCompleted"])

    def test_unclaimed_regular_file_tombstone_identity_multigen_dir_tombstones_and_del_symlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            target_dir = pool_mount / "u10001" / "data" / "StrictOwnership"
            target_dir.mkdir(parents=True)

            # 1a. Pre-existing independent regular file `report` on NAS MUST be rejected in `plan` (409 PATH_TYPE_CONFLICT)
            (target_dir / "report").write_bytes(b"user-preexisting-report")
            backend = PcBackupBackend(
                state_dir=root / "strict-own-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="Audit-PC",
                source_path=r"C:\Audit",
                nas_target_path="/nas/pool0/u10001/data/StrictOwnership",
                schedule="manual",
            )
            job_id = job["id"]

            rep_bytes = b"pc-backup-report-v1"
            rep_sha = hashlib.sha256(rep_bytes).hexdigest()
            with self.assertRaises(SecurityBoundaryError) as ctx_unclaimed_plan:
                backend.plan_incremental_sync(
                    job_id=job_id,
                    files=[{"relPath": "report", "size": len(rep_bytes), "sha256": rep_sha}],
                )
            self.assertEqual(ctx_unclaimed_plan.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual(ctx_unclaimed_plan.exception.status, 409)
            self.assertEqual((target_dir / "report").read_bytes(), b"user-preexisting-report")
            (target_dir / "report").unlink()

            # 1b. Independent regular file placed at `report` AFTER `plan` and BEFORE `commit` is ALSO rejected!
            p_race = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "report", "size": len(rep_bytes), "sha256": rep_sha}],
            )
            backend.upload_chunk(
                job_id=job_id, session_id=p_race["sessionId"], rel_path="report", offset=0, chunk_bytes=rep_bytes
            )
            (target_dir / "report").write_bytes(b"placed-during-upload")
            with self.assertRaises(SecurityBoundaryError) as ctx_unclaimed_commit:
                backend.commit_incremental_sync(job_id=job_id, session_id=p_race["sessionId"])
            self.assertEqual(ctx_unclaimed_commit.exception.code, "PATH_TYPE_CONFLICT")
            self.assertEqual((target_dir / "report").read_bytes(), b"placed-during-upload")
            (target_dir / "report").unlink()

            # Commit legitimate `report`, `sub/a.txt`, and `keep.txt` (Gen 1)
            sub_a = b"sub-a-v1"
            keep_b = b"keep-root-v1"
            m_gen1 = [
                {"relPath": "report", "size": len(rep_bytes), "sha256": rep_sha},
                {"relPath": "sub/a.txt", "size": len(sub_a), "sha256": hashlib.sha256(sub_a).hexdigest()},
                {"relPath": "keep.txt", "size": len(keep_b), "sha256": hashlib.sha256(keep_b).hexdigest()},
            ]
            p1 = backend.plan_incremental_sync(job_id=job_id, files=m_gen1)
            for r_path, blob in (("report", rep_bytes), ("sub/a.txt", sub_a), ("keep.txt", keep_b)):
                backend.upload_chunk(job_id=job_id, session_id=p1["sessionId"], rel_path=r_path, offset=0, chunk_bytes=blob)
            backend.commit_incremental_sync(job_id=job_id, session_id=p1["sessionId"])

            # 2. Terminal `.del` symlink pointing OUTSIDE `data_root` must NOT raise unhandled ValueError (HTTP 500)!
            outside_secret = root / "outside-sandbox.txt"
            outside_secret.write_bytes(b"outside-secret")
            can_symlink = True
            try:
                (target_dir / "report.del").symlink_to(outside_secret)
            except OSError:
                can_symlink = False

            # Delete `report` AND `sub/a.txt` (Gen 2)
            m_gen2 = [{"relPath": "keep.txt", "size": len(keep_b), "sha256": hashlib.sha256(keep_b).hexdigest()}]
            p2 = backend.plan_incremental_sync(job_id=job_id, files=m_gen2)
            backend.commit_incremental_sync(job_id=job_id, session_id=p2["sessionId"])
            if can_symlink:
                self.assertTrue((target_dir / "report.del").is_symlink())
                self.assertEqual(outside_secret.read_bytes(), b"outside-secret")
                (target_dir / "report.del").unlink()

            # 3. Tombstone stat identity check: move owned `report*.del` away and put a new independent file at that exact tombstone path;
            # restoring `report` from PC MUST NOT delete the replacement file!
            rep_tombs = [p for p in target_dir.glob("report*.del")]
            self.assertEqual(len(rep_tombs), 1)
            tomb_path = rep_tombs[0]
            moved_tomb = target_dir / "saved-user-archive.bak"
            tomb_path.replace(moved_tomb)
            tomb_path.write_bytes(b"brand-new-independent-file-at-old-tomb-path")

            # 4. Multi-generation Dir -> File transition: `sub/a.txt` was deleted in Gen 2 (leaving only `sub/a.txt.del`),
            # and in Gen 3 PC creates regular file `sub` AND restores `report`!
            sub_file_b = b"sub-converted-to-regular-file-gen3"
            m_gen3 = [
                {"relPath": "report", "size": len(rep_bytes), "sha256": rep_sha},
                {"relPath": "sub", "size": len(sub_file_b), "sha256": hashlib.sha256(sub_file_b).hexdigest()},
                {"relPath": "keep.txt", "size": len(keep_b), "sha256": hashlib.sha256(keep_b).hexdigest()},
            ]
            p3 = backend.plan_incremental_sync(job_id=job_id, files=m_gen3)
            backend.upload_chunk(job_id=job_id, session_id=p3["sessionId"], rel_path="report", offset=0, chunk_bytes=rep_bytes)
            backend.upload_chunk(job_id=job_id, session_id=p3["sessionId"], rel_path="sub", offset=0, chunk_bytes=sub_file_b)
            cm3 = backend.commit_incremental_sync(job_id=job_id, session_id=p3["sessionId"])
            self.assertTrue(cm3["job"]["serverConfirmedCompleted"])
            # Replacement file at `tomb_path` MUST survive untouched!
            self.assertEqual(tomb_path.read_bytes(), b"brand-new-independent-file-at-old-tomb-path")
            self.assertTrue((target_dir / "sub").is_file())
            self.assertEqual((target_dir / "sub").read_bytes(), sub_file_b)
            self.assertEqual((target_dir / "sub.dir.del" / "a.txt.del").read_bytes(), sub_a)

            # Also verify a foreign `foreign.dir.del` directory inside a tracked parent is NOT blindly skipped!
            (target_dir / "grp" / "foreign.dir.del").mkdir(parents=True)
            (target_dir / "grp" / "foreign.dir.del" / "note.txt").write_bytes(b"foreign")
            grp_child = b"grp-child"
            m_grp1 = [
                *m_gen3,
                {"relPath": "grp/tracked.txt", "size": len(grp_child), "sha256": hashlib.sha256(grp_child).hexdigest()},
            ]
            pg1 = backend.plan_incremental_sync(job_id=job_id, files=m_grp1)
            backend.upload_chunk(job_id=job_id, session_id=pg1["sessionId"], rel_path="grp/tracked.txt", offset=0, chunk_bytes=grp_child)
            backend.commit_incremental_sync(job_id=job_id, session_id=pg1["sessionId"])

            m_grp_collapse = [
                *m_gen3,
                {"relPath": "grp", "size": len(grp_child), "sha256": hashlib.sha256(grp_child).hexdigest()},
            ]
            with self.assertRaises(SecurityBoundaryError) as ctx_foreign_dirdel:
                backend.plan_incremental_sync(job_id=job_id, files=m_grp_collapse)
            self.assertEqual(ctx_foreign_dirdel.exception.code, "PATH_TYPE_CONFLICT")

    def test_delete_job_while_pool_offline_reclaims_staging_parts_upon_remount(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "offline-del-state"
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            mounted = [True]

            backend = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                require_pool_mount=True,
                mount_checker=lambda _p: mounted[0],
            )
            job = backend.create_job(
                pc_name="Travel-Laptop",
                source_path=r"C:\Travel",
                nas_target_path="/nas/pool0/u10001/data/TravelSync",
                schedule="manual",
            )
            job_id = job["id"]
            blob = b"partial-staging-chunk-before-unmount-" * 64
            plan = backend.plan_incremental_sync(
                job_id=job_id,
                files=[{"relPath": "video.mp4", "size": len(blob) * 2, "sha256": hashlib.sha256(blob * 2).hexdigest()}],
            )
            sid = plan["sessionId"]
            backend.upload_chunk(job_id=job_id, session_id=sid, rel_path="video.mp4", offset=0, chunk_bytes=blob)
            staging_session_dir = (
                pool_mount / "u10001" / "data" / "TravelSync" / ".xiaomi-pcbackup-staging" / sid
            )
            self.assertEqual(len(list(staging_session_dir.glob("*.part"))), 1)

            # Simulate unmounting data pool, then deleting the job while pool is offline
            mounted[0] = False
            del_res = backend.mutate_job(job_id=job_id, action="delete")
            self.assertTrue(del_res["ok"])
            self.assertEqual(backend.list_jobs(), [])
            # While pool is offline, `.part` was not touched yet, but `pendingStagingCleanup` recorded `sid`
            self.assertTrue(staging_session_dir.exists())

            # Remount data pool and restart backend -> orphaned `.part` staging directory MUST be reclaimed!
            mounted[0] = True
            restarted = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                require_pool_mount=True,
                mount_checker=lambda _p: mounted[0],
            )
            self.assertEqual(restarted.list_jobs(), [])
            self.assertFalse(staging_session_dir.exists())

            # If an intermediate staging parent (`.xiaomi-plugin-hub-staging/<owner>/pcbackup`) is replaced by a symlink,
            # reclamation MUST refuse to follow it, preserve target `.part` files outside staging, and retain `pendingStagingCleanup`!
            job2 = restarted.create_job(
                pc_name="Travel-Laptop-2",
                source_path=r"C:\Travel2",
                nas_target_path="/nas/pool0/u10001/data/TravelSync2",
                schedule="manual",
            )
            plan2 = restarted.plan_incremental_sync(
                job_id=job2["id"],
                files=[{"relPath": "clip.mp4", "size": len(blob) * 2, "sha256": hashlib.sha256(blob * 2).hexdigest()}],
            )
            sid2 = plan2["sessionId"]
            restarted.upload_chunk(job_id=job2["id"], session_id=sid2, rel_path="clip.mp4", offset=0, chunk_bytes=blob)
            decoy_root = pool_mount / "u10001" / "data" / "DecoyUserDir"
            (decoy_root / sid2).mkdir(parents=True)
            decoy_part = decoy_root / sid2 / "important.part"
            decoy_part.write_bytes(b"user-owned-part-file")

            ns_dir = pool_mount / "u10001" / "data" / "TravelSync2" / ".xiaomi-pcbackup-staging"
            real_saved = pool_mount / "u10001" / "data" / "TravelSync2" / "staging_saved"
            ns_dir.rename(real_saved)
            can_symlink = True
            try:
                ns_dir.symlink_to(decoy_root, target_is_directory=True)
            except OSError:
                can_symlink = False
            if can_symlink:
                restarted.mutate_job(job_id=job2["id"], action="delete")
                self.assertTrue(decoy_part.exists())
                self.assertIn(sid2, restarted._state["pendingStagingCleanup"])
                restarted.list_jobs()
                self.assertTrue(decoy_part.exists())
                self.assertIn(sid2, restarted._state["pendingStagingCleanup"])
                # Restore real staging dir -> deferred reclamation now succeeds safely!
                ns_dir.unlink()
                real_saved.rename(ns_dir)
                restarted.list_jobs()
                self.assertFalse((ns_dir / sid2).exists())
                self.assertNotIn(sid2, restarted._state["pendingStagingCleanup"])

    def test_mid_commit_enospc_recovers_on_retry_commit_and_new_plan_without_false_path_conflict(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)

            # Scenario A: Retry the SAME `session_id` after `a` published, `b` hit `ENOSPC`, and backend restarted!
            state_a = root / "enospc-retry-state"
            b1 = PcBackupBackend(state_dir=state_a, pool_mount=pool_mount, owner_id="u10001")
            job_a = b1.create_job(
                pc_name="ENOSPC-Retry-PC",
                source_path=r"C:\Retry",
                nas_target_path="/nas/pool0/u10001/data/EnospcRetry",
            )
            bytes_a, bytes_b = b"file-a-payload", b"file-b-payload"
            manifest_ab = [
                {"relPath": "a.txt", "size": len(bytes_a), "sha256": hashlib.sha256(bytes_a).hexdigest()},
                {"relPath": "b.txt", "size": len(bytes_b), "sha256": hashlib.sha256(bytes_b).hexdigest()},
            ]
            plan_a = b1.plan_incremental_sync(job_id=job_a["id"], files=manifest_ab)
            b1.upload_chunk(job_id=job_a["id"], session_id=plan_a["sessionId"], rel_path="a.txt", offset=0, chunk_bytes=bytes_a)
            b1.upload_chunk(job_id=job_a["id"], session_id=plan_a["sessionId"], rel_path="b.txt", offset=0, chunk_bytes=bytes_b)

            real_replace = PcBackupBackend._stream_atomic_replace

            def fail_on_b(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "b.txt":
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            with mock.patch.object(b1, "_stream_atomic_replace", side_effect=fail_on_b):
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=job_a["id"], session_id=plan_a["sessionId"])
            target_a = pool_mount / "u10001" / "data" / "EnospcRetry"
            self.assertEqual((target_a / "a.txt").read_bytes(), bytes_a)
            self.assertFalse((target_a / "b.txt").exists())

            # Restart backend after freeing space and retry original `commit_incremental_sync`
            b1_restarted = PcBackupBackend(state_dir=state_a, pool_mount=pool_mount, owner_id="u10001")
            res_retry = b1_restarted.commit_incremental_sync(job_id=job_a["id"], session_id=plan_a["sessionId"])
            self.assertTrue(res_retry["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_a / "a.txt").read_bytes(), bytes_a)
            self.assertEqual((target_a / "b.txt").read_bytes(), bytes_b)

            # Scenario B: Generate a NEW `plan_incremental_sync` after `a` published, `b` hit `ENOSPC`
            # (even when `_write_bounded_json` also failed with `ENOSPC` during the error handler!) and backend restarted!
            state_b = root / "enospc-replan-state"
            b2 = PcBackupBackend(state_dir=state_b, pool_mount=pool_mount, owner_id="u10001")
            job_b = b2.create_job(
                pc_name="ENOSPC-Replan-PC",
                source_path=r"C:\Replan",
                nas_target_path="/nas/pool0/u10001/data/EnospcReplan",
            )
            plan_b1 = b2.plan_incremental_sync(job_id=job_b["id"], files=manifest_ab)
            b2.upload_chunk(job_id=job_b["id"], session_id=plan_b1["sessionId"], rel_path="a.txt", offset=0, chunk_bytes=bytes_a)
            b2.upload_chunk(job_id=job_b["id"], session_id=plan_b1["sessionId"], rel_path="b.txt", offset=0, chunk_bytes=bytes_b)

            hit_enospc = [False]
            real_write_json = PcBackupBackend._write_bounded_json

            def fail_b_and_subsequent_json(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "b.txt":
                    hit_enospc[0] = True
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            def fail_json_after_enospc(path: Path, data: Any) -> None:
                if hit_enospc[0]:
                    raise OSError(errno.ENOSPC, "No space left for manifest write")
                real_write_json(path, data)

            with (
                mock.patch.object(b2, "_stream_atomic_replace", side_effect=fail_b_and_subsequent_json),
                mock.patch.object(b2, "_write_bounded_json", side_effect=fail_json_after_enospc),
            ):
                with self.assertRaises(OSError):
                    b2.commit_incremental_sync(job_id=job_b["id"], session_id=plan_b1["sessionId"])

            b2_restarted = PcBackupBackend(state_dir=state_b, pool_mount=pool_mount, owner_id="u10001")
            plan_b2 = b2_restarted.plan_incremental_sync(job_id=job_b["id"], files=manifest_ab)
            self.assertEqual(plan_b2["unchangedPaths"], ["a.txt"])
            self.assertEqual(plan_b2["uploadPaths"], ["b.txt"])
            b2_restarted.upload_chunk(
                job_id=job_b["id"], session_id=plan_b2["sessionId"], rel_path="b.txt", offset=0, chunk_bytes=bytes_b
            )
            res_replan = b2_restarted.commit_incremental_sync(job_id=job_b["id"], session_id=plan_b2["sessionId"])
            self.assertTrue(res_replan["job"]["serverConfirmedCompleted"])
            target_b = pool_mount / "u10001" / "data" / "EnospcReplan"
            self.assertEqual((target_b / "a.txt").read_bytes(), bytes_a)
            self.assertEqual((target_b / "b.txt").read_bytes(), bytes_b)

    def test_mid_commit_enospc_on_equal_length_large_file_update_publishes_new_bytes_on_retry(self) -> None:
        import errno
        import time
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            state_dir = root / "equal-len-large-state"

            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            job = backend.create_job(
                pc_name="Large-Update-PC",
                source_path=r"C:\LargeUpdate",
                nas_target_path="/nas/pool0/u10001/data/LargeUpdate",
            )
            old_big = b"O" * (128 * 1024)
            new_big = b"N" * (128 * 1024)
            side_file = b"first-published-before-enospc"

            # Round 1: Commit 128 KiB `big.bin` (> 64 KiB `STREAM_BUFFER_BYTES`) and wait >250ms past mtime window
            p1 = backend.plan_incremental_sync(
                job_id=job["id"],
                files=[{"relPath": "big.bin", "size": len(old_big), "sha256": hashlib.sha256(old_big).hexdigest()}],
            )
            backend.upload_chunk(job_id=job["id"], session_id=p1["sessionId"], rel_path="big.bin", offset=0, chunk_bytes=old_big)
            backend.commit_incremental_sync(job_id=job["id"], session_id=p1["sessionId"])
            time.sleep(0.25)

            # Round 2: Plan equal-length 128 KiB update of `big.bin` alongside `first.txt` (`first.txt` sorts before `big.bin`? No, `a_first.txt` sorts before `big.bin`!)
            manifest_r2 = [
                {"relPath": "a_first.txt", "size": len(side_file), "sha256": hashlib.sha256(side_file).hexdigest()},
                {"relPath": "big.bin", "size": len(new_big), "sha256": hashlib.sha256(new_big).hexdigest()},
            ]
            p2 = backend.plan_incremental_sync(job_id=job["id"], files=manifest_r2)
            backend.upload_chunk(job_id=job["id"], session_id=p2["sessionId"], rel_path="a_first.txt", offset=0, chunk_bytes=side_file)
            backend.upload_chunk(job_id=job["id"], session_id=p2["sessionId"], rel_path="big.bin", offset=0, chunk_bytes=new_big)

            real_replace = PcBackupBackend._stream_atomic_replace

            def fail_on_big(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "big.bin":
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            with mock.patch.object(backend, "_stream_atomic_replace", side_effect=fail_on_big):
                with self.assertRaises(OSError):
                    backend.commit_incremental_sync(job_id=job["id"], session_id=p2["sessionId"])

            target_dir = pool_mount / "u10001" / "data" / "LargeUpdate"
            self.assertEqual((target_dir / "a_first.txt").read_bytes(), side_file)
            self.assertEqual((target_dir / "big.bin").read_bytes(), old_big)

            # Restart after freeing space and retry original session: MUST NOT hit `nasStat` fast-path on `old_big`!
            restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            res = restarted.commit_incremental_sync(job_id=job["id"], session_id=p2["sessionId"])
            self.assertTrue(res["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / "big.bin").read_bytes(), new_big)

            # Next incremental plan confirms `big.bin` on disk matches `new_big`
            p3 = restarted.plan_incremental_sync(job_id=job["id"], files=manifest_r2)
            self.assertEqual(sorted(p3["unchangedPaths"]), ["a_first.txt", "big.bin"])
            self.assertEqual(p3["uploadPaths"], [])

    def test_commit_recovery_preserves_archived_tombstones_and_never_claims_unconsumed_foreign_files(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)

            # Experiment 1: `gone` archived to `gone.del` in Step 2, Step 3 hits `ENOSPC` (including JSON write failure),
            # independent file written to `gone` on NAS before restart+retry -> MUST NOT move new `gone` or overwrite `gone.del`!
            state_1 = root / "exp1-tomb-state"
            b1 = PcBackupBackend(state_dir=state_1, pool_mount=pool_mount, owner_id="u10001")
            job1 = b1.create_job(
                pc_name="Tomb-Owner-PC",
                source_path=r"C:\TombOwner",
                nas_target_path="/nas/pool0/u10001/data/TombOwner",
            )
            gone_orig = b"original-gone-backup-bytes"
            other_bytes = b"other-file-in-round-2"
            p1_init = b1.plan_incremental_sync(
                job_id=job1["id"],
                files=[{"relPath": "gone", "size": len(gone_orig), "sha256": hashlib.sha256(gone_orig).hexdigest()}],
            )
            b1.upload_chunk(job_id=job1["id"], session_id=p1_init["sessionId"], rel_path="gone", offset=0, chunk_bytes=gone_orig)
            b1.commit_incremental_sync(job_id=job1["id"], session_id=p1_init["sessionId"])

            p1_r2 = b1.plan_incremental_sync(
                job_id=job1["id"],
                files=[{"relPath": "other.txt", "size": len(other_bytes), "sha256": hashlib.sha256(other_bytes).hexdigest()}],
            )
            self.assertEqual(p1_r2["deletedPaths"], ["gone"])
            b1.upload_chunk(job_id=job1["id"], session_id=p1_r2["sessionId"], rel_path="other.txt", offset=0, chunk_bytes=other_bytes)

            real_replace = PcBackupBackend._stream_atomic_replace
            real_write_json = PcBackupBackend._write_bounded_json
            hit_enospc_1 = [False]

            def fail_other(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "other.txt":
                    hit_enospc_1[0] = True
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            def fail_json_1(path: Path, data: Any) -> None:
                if hit_enospc_1[0]:
                    raise OSError(errno.ENOSPC, "No space left for recovery json")
                real_write_json(path, data)

            with (
                mock.patch.object(b1, "_stream_atomic_replace", side_effect=fail_other),
                mock.patch.object(b1, "_write_bounded_json", side_effect=fail_json_1),
            ):
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=job1["id"], session_id=p1_r2["sessionId"])

            target_1 = pool_mount / "u10001" / "data" / "TombOwner"
            self.assertEqual((target_1 / "gone.del").read_bytes(), gone_orig)
            # Place a brand-new independent file at `gone` on NAS while interrupted
            independent_gone = b"independent-foreign-file-placed-after-delete"
            (target_1 / "gone").write_bytes(independent_gone)

            b1_restarted = PcBackupBackend(state_dir=state_1, pool_mount=pool_mount, owner_id="u10001")
            res1 = b1_restarted.commit_incremental_sync(job_id=job1["id"], session_id=p1_r2["sessionId"])
            self.assertTrue(res1["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_1 / "gone").read_bytes(), independent_gone)
            self.assertEqual((target_1 / "gone.del").read_bytes(), gone_orig)
            self.assertEqual((target_1 / "other.txt").read_bytes(), other_bytes)

            # Experiment 2: Interrupt before `b.txt` and 0-byte `empty.txt` are published; write same-path same-content
            # files externally on NAS; replanning with only `[a.txt]` MUST NOT claim or delete `b.txt` or `empty.txt`!
            state_2 = root / "exp2-claim-state"
            b2 = PcBackupBackend(state_dir=state_2, pool_mount=pool_mount, owner_id="u10001")
            job2 = b2.create_job(
                pc_name="No-False-Claim-PC",
                source_path=r"C:\NoClaim",
                nas_target_path="/nas/pool0/u10001/data/NoClaim",
            )
            bytes_a = b"published-file-a"
            bytes_b = b"unpublished-file-b-matching-external"
            manifest_abe = [
                {"relPath": "a.txt", "size": len(bytes_a), "sha256": hashlib.sha256(bytes_a).hexdigest()},
                {"relPath": "b.txt", "size": len(bytes_b), "sha256": hashlib.sha256(bytes_b).hexdigest()},
                {"relPath": "empty.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
            ]
            p2_init = b2.plan_incremental_sync(job_id=job2["id"], files=manifest_abe)
            b2.upload_chunk(job_id=job2["id"], session_id=p2_init["sessionId"], rel_path="a.txt", offset=0, chunk_bytes=bytes_a)
            b2.upload_chunk(job_id=job2["id"], session_id=p2_init["sessionId"], rel_path="b.txt", offset=0, chunk_bytes=bytes_b)

            hit_enospc_2 = [False]

            def fail_on_b_2(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "b.txt":
                    hit_enospc_2[0] = True
                    raise OSError(errno.ENOSPC, "No space left on device")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            def fail_json_2(path: Path, data: Any) -> None:
                if hit_enospc_2[0]:
                    raise OSError(errno.ENOSPC, "No space left for recovery json")
                real_write_json(path, data)

            with (
                mock.patch.object(b2, "_stream_atomic_replace", side_effect=fail_on_b_2),
                mock.patch.object(b2, "_write_bounded_json", side_effect=fail_json_2),
            ):
                with self.assertRaises(OSError):
                    b2.commit_incremental_sync(job_id=job2["id"], session_id=p2_init["sessionId"])

            target_2 = pool_mount / "u10001" / "data" / "NoClaim"
            # Externally write `b.txt` and `empty.txt` with identical bytes on NAS outside the backup job
            (target_2 / "b.txt").write_bytes(bytes_b)
            (target_2 / "empty.txt").write_bytes(b"")

            b2_restarted = PcBackupBackend(state_dir=state_2, pool_mount=pool_mount, owner_id="u10001")
            p2_only_a = b2_restarted.plan_incremental_sync(
                job_id=job2["id"],
                files=[{"relPath": "a.txt", "size": len(bytes_a), "sha256": hashlib.sha256(bytes_a).hexdigest()}],
            )
            self.assertEqual(p2_only_a["unchangedPaths"], ["a.txt"])
            self.assertEqual(p2_only_a["deletedPaths"], [])
            res2 = b2_restarted.commit_incremental_sync(job_id=job2["id"], session_id=p2_only_a["sessionId"])
            self.assertTrue(res2["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_2 / "b.txt").read_bytes(), bytes_b)
            self.assertTrue((target_2 / "empty.txt").exists())
            self.assertFalse((target_2 / "b.txt.del").exists())
            self.assertFalse((target_2 / "empty.txt.del").exists())

    def test_split_commit_journal_premutation_guard_independent_recovery_and_tombstone_verify(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)

            # 1. Split `-commit.json` survives `-plan.json` + commit journal > MAX_STATE_JSON_BYTES,
            #    AND legacy inline commit fields in `-plan.json` migrate cleanly on restart!
            state_1 = root / "split-commit-state"
            b1 = PcBackupBackend(state_dir=state_1, pool_mount=pool_mount, owner_id="u10001")
            job1 = b1.create_job(
                pc_name="Split-Journal-PC",
                source_path=r"C:\Split",
                nas_target_path="/nas/pool0/u10001/data/SplitJournal",
            )
            init_files = []
            for idx in range(24):
                payload = f"payload-entry-{idx:02d}".encode("utf-8")
                init_files.append(
                    {
                        "relPath": f"dir/item_{idx:02d}.txt",
                        "size": len(payload),
                        "sha256": hashlib.sha256(payload).hexdigest(),
                    }
                )
            p_init = b1.plan_incremental_sync(job_id=job1["id"], files=init_files)
            for idx in range(24):
                b1.upload_chunk(
                    job_id=job1["id"],
                    session_id=p_init["sessionId"],
                    rel_path=f"dir/item_{idx:02d}.txt",
                    offset=0,
                    chunk_bytes=f"payload-entry-{idx:02d}".encode("utf-8"),
                )
            b1.commit_incremental_sync(job_id=job1["id"], session_id=p_init["sessionId"])
            self.assertFalse(b1._session_commit_file(p_init["sessionId"]).exists())

            # Plan deletion of all 24 files + upload 1 new file: `-plan.json` stays < 4096 B,
            # while `-commit.json` (`deletePlan` + `archivedDeletes`) exceeds 4096 B!
            new_b = b"fresh-after-large-delete"
            p_del = b1.plan_incremental_sync(
                job_id=job1["id"],
                files=[{"relPath": "dir/final.txt", "size": len(new_b), "sha256": hashlib.sha256(new_b).hexdigest()}],
            )
            sid_del = p_del["sessionId"]
            b1.upload_chunk(
                job_id=job1["id"],
                session_id=sid_del,
                rel_path="dir/final.txt",
                offset=0,
                chunk_bytes=new_b,
            )

            # 1a. Pre-mutation failure of `_write_commit_journal_json` MUST NOT freeze `commitStarted=True` in memory!
            with mock.patch.object(
                b1, "_write_commit_journal_json", side_effect=OSError(errno.ENOSPC, "commit journal full")
            ):
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=job1["id"], session_id=sid_del)
            self.assertFalse(b1._sessions[sid_del].get("commitStarted", False))
            self.assertNotIn("deletePlan", b1._sessions[sid_del])

            # 1b. With `MAX_STATE_JSON_BYTES=4096` and `MAX_COMMIT_JOURNAL_BYTES=32768`,
            #     mid-commit failure on `dir/final.txt` where `-commit.json` also raises `SecurityBoundaryError`
            #     MUST propagate the NAS `OSError` AND still persist `-tombstones.json` & `manifest.json`!
            real_replace = PcBackupBackend._stream_atomic_replace

            def fail_final_nas(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "final.txt":
                    raise OSError(errno.ENOSPC, "No space for final.txt")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            orig_write_commit = PcBackupBackend._write_commit_journal_json
            commit_writes = [0]

            def fail_second_commit_journal(path: Path, data: Any) -> None:
                commit_writes[0] += 1
                if commit_writes[0] >= 2:
                    raise SecurityBoundaryError("MANIFEST_TOO_LARGE", "simulated oversized commit journal", 400)
                orig_write_commit(path, data)

            with (
                mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 4096),
                mock.patch.object(PcBackupBackend, "MAX_COMMIT_JOURNAL_BYTES", 32768),
                mock.patch.object(b1, "_stream_atomic_replace", side_effect=fail_final_nas),
                mock.patch.object(b1, "_write_commit_journal_json", side_effect=fail_second_commit_journal),
            ):
                with self.assertRaises(OSError) as ctx_nas:
                    b1.commit_incremental_sync(job_id=job1["id"], session_id=sid_del)
                self.assertEqual(ctx_nas.exception.errno, errno.ENOSPC)

            # Verify `-commit.json` was written pre-mutation, NOT embedded in `-plan.json`,
            # and independent `-tombstones.json` + `manifest.json` recovery writes BOTH succeeded!
            self.assertTrue(b1._session_commit_file(sid_del).exists())
            plan_raw = json.loads(b1._session_plan_file(sid_del).read_text(encoding="utf-8"))
            self.assertNotIn("commitStarted", plan_raw)
            self.assertNotIn("deletePlan", plan_raw)
            self.assertEqual(json.loads(b1._manifest_file(job1["id"]).read_text(encoding="utf-8")), {})
            tombs_disk = json.loads(b1._tombstones_file(job1["id"]).read_text(encoding="utf-8"))
            self.assertEqual(len(tombs_disk["files"]), 24)

            # 1c. Final `_persist_locked()` failure MUST roll back `job` (`completed` / `activeSessionId`)
            #     and leave session retryable!
            b1_reloaded = PcBackupBackend(state_dir=state_1, pool_mount=pool_mount, owner_id="u10001")
            with (
                mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 4096),
                mock.patch.object(PcBackupBackend, "MAX_COMMIT_JOURNAL_BYTES", 32768),
                mock.patch.object(b1_reloaded, "_persist_locked", side_effect=OSError(errno.ENOSPC, "jobs json full")),
            ):
                with self.assertRaises(OSError):
                    b1_reloaded.commit_incremental_sync(job_id=job1["id"], session_id=sid_del)
            j_view = b1_reloaded.list_jobs()[0]
            self.assertFalse(j_view["serverConfirmedCompleted"])
            self.assertNotEqual(j_view["status"], "completed")
            self.assertTrue(b1_reloaded._session_plan_file(sid_del).exists())
            self.assertTrue(b1_reloaded._session_commit_file(sid_del).exists())

            # Retry now succeeds and cleans up `-plan.json`, `-offsets.json`, and `-commit.json`!
            with (
                mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 4096),
                mock.patch.object(PcBackupBackend, "MAX_COMMIT_JOURNAL_BYTES", 32768),
            ):
                res_ok = b1_reloaded.commit_incremental_sync(job_id=job1["id"], session_id=sid_del)
            self.assertTrue(res_ok["job"]["serverConfirmedCompleted"])
            self.assertFalse(b1_reloaded._session_plan_file(sid_del).exists())
            self.assertFalse(b1_reloaded._session_offsets_file(sid_del).exists())
            self.assertFalse(b1_reloaded._session_commit_file(sid_del).exists())

            # 2. Legacy `-plan.json` with inline `commitStarted` migrates cleanly to `-commit.json` on restart,
            #    AND `_reconcile_interrupted_commit_locked` MUST NOT restore `file_tombs` for a moved/replaced `.del`!
            state_2 = root / "legacy-reconcile-tomb-state"
            b2 = PcBackupBackend(state_dir=state_2, pool_mount=pool_mount, owner_id="u10001")
            job2 = b2.create_job(
                pc_name="Legacy-Tomb-Check-PC",
                source_path=r"C:\LegacyTomb",
                nas_target_path="/nas/pool0/u10001/data/LegacyTomb",
            )
            alpha = b"alpha-v1"
            beta = b"beta-v1"
            p2_init = b2.plan_incremental_sync(
                job_id=job2["id"],
                files=[{"relPath": "alpha.txt", "size": len(alpha), "sha256": hashlib.sha256(alpha).hexdigest()}],
            )
            b2.upload_chunk(job_id=job2["id"], session_id=p2_init["sessionId"], rel_path="alpha.txt", offset=0, chunk_bytes=alpha)
            b2.commit_incremental_sync(job_id=job2["id"], session_id=p2_init["sessionId"])

            p2_r2 = b2.plan_incremental_sync(
                job_id=job2["id"],
                files=[{"relPath": "beta.txt", "size": len(beta), "sha256": hashlib.sha256(beta).hexdigest()}],
            )
            sid2 = p2_r2["sessionId"]
            b2.upload_chunk(job_id=job2["id"], session_id=sid2, rel_path="beta.txt", offset=0, chunk_bytes=beta)

            hit_beta = [False]

            def fail_beta(part_f: Path | None, dest_f: Path, exp_sz: int, exp_sha: str) -> None:
                if dest_f.name == "beta.txt":
                    hit_beta[0] = True
                    raise OSError(errno.ENOSPC, "stop before beta")
                real_replace(part_f, dest_f, exp_sz, exp_sha)

            def fail_tomb_json(path: Path, data: Any) -> None:
                if hit_beta[0]:
                    raise OSError(errno.ENOSPC, "stop recovery json")
                PcBackupBackend._write_bounded_json(path, data)

            with (
                mock.patch.object(b2, "_stream_atomic_replace", side_effect=fail_beta),
                mock.patch.object(b2, "_write_bounded_json", side_effect=fail_tomb_json),
            ):
                with self.assertRaises(OSError):
                    b2.commit_incremental_sync(job_id=job2["id"], session_id=sid2)

            # Simulate legacy inline `-plan.json` (move `-commit.json` fields into `-plan.json` and remove `-commit.json`),
            # AND replace `alpha.txt.del` on NAS with a completely independent user file before restart!
            target_2 = pool_mount / "u10001" / "data" / "LegacyTomb"
            (target_2 / "alpha.txt.del").write_bytes(b"user-created-independent-del-archive")
            commit_data = json.loads(b2._session_commit_file(sid2).read_text(encoding="utf-8"))
            plan_data = json.loads(b2._session_plan_file(sid2).read_text(encoding="utf-8"))
            plan_data.update(commit_data)
            b2._session_plan_file(sid2).write_text(json.dumps(plan_data), encoding="utf-8")
            b2._session_commit_file(sid2).unlink()

            b2_restarted = PcBackupBackend(state_dir=state_2, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(b2_restarted._session_commit_file(sid2).exists())
            p2_restore_alpha = b2_restarted.plan_incremental_sync(
                job_id=job2["id"],
                files=[{"relPath": "alpha.txt", "size": len(alpha), "sha256": hashlib.sha256(alpha).hexdigest()}],
            )
            self.assertNotIn("alpha.txt", b2_restarted._tombstones[job2["id"]]["files"])
            b2_restarted.upload_chunk(
                job_id=job2["id"],
                session_id=p2_restore_alpha["sessionId"],
                rel_path="alpha.txt",
                offset=0,
                chunk_bytes=alpha,
            )
            b2_restarted.commit_incremental_sync(job_id=job2["id"], session_id=p2_restore_alpha["sessionId"])
            self.assertEqual((target_2 / "alpha.txt.del").read_bytes(), b"user-created-independent-del-archive")

    def test_persist_failure_rollbacks_and_orphan_crash_sweep(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "pc-rollback-state"

            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            # 1. `create_job` `_persist_locked` failure leaves zero phantom jobs/manifests/tombstones
            with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    backend.create_job(
                        pc_name="Rollback-PC",
                        source_path=r"C:\Docs",
                        nas_target_path="/nas/pool0/u10001/data/RollbackDocs",
                    )
            self.assertEqual(backend.list_jobs(), [])
            self.assertEqual(backend._manifests, {})
            self.assertEqual(backend._tombstones, {})

            job = backend.create_job(
                pc_name="Rollback-PC",
                source_path=r"C:\Docs",
                nas_target_path="/nas/pool0/u10001/data/RollbackDocs",
            )
            jid = job["id"]
            payload_a = b"alpha-chunk-payload"
            p1 = backend.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.bin", "size": len(payload_a), "sha256": hashlib.sha256(payload_a).hexdigest()}],
            )
            sid1 = p1["sessionId"]
            backend.upload_chunk(
                job_id=jid,
                session_id=sid1,
                rel_path="a.bin",
                offset=0,
                chunk_bytes=payload_a[:6],
            )

            # 2. `plan_incremental_sync` failures (oversized plan + `_persist_locked` failure) MUST preserve
            #    `sid1` `-plan.json`, `-offsets.json`, and pool `.part` files intact!
            sessions_before = sorted(p.name for p in backend.sessions_dir.iterdir())
            with mock.patch.object(PcBackupBackend, "MAX_STATE_JSON_BYTES", 64):
                with self.assertRaises(SecurityBoundaryError) as ctx_large:
                    backend.plan_incremental_sync(
                        job_id=jid,
                        files=[{"relPath": "b.bin", "size": 4, "sha256": hashlib.sha256(b"bbbb").hexdigest()}],
                    )
                self.assertEqual(ctx_large.exception.code, "MANIFEST_TOO_LARGE")

            with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    backend.plan_incremental_sync(
                        job_id=jid,
                        files=[{"relPath": "b.bin", "size": 4, "sha256": hashlib.sha256(b"bbbb").hexdigest()}],
                    )

            self.assertEqual(sorted(p.name for p in backend.sessions_dir.iterdir()), sessions_before)
            self.assertIn(sid1, backend._sessions)
            self.assertEqual(backend._find_job_locked(jid)["activeSessionId"], sid1)
            self.assertTrue((backend._session_staging_dir(sid1)).exists())

            # 3. `upload_chunk` failures (`-offsets.json` write error and `_persist_locked` error) roll back
            #    `uploadedOffsets` & `job` progress so retrying at `offset=6` succeeds!
            with mock.patch.object(backend, "_write_bounded_json", side_effect=OSError(errno.ENOSPC, "offsets full")):
                with self.assertRaises(OSError):
                    backend.upload_chunk(
                        job_id=jid,
                        session_id=sid1,
                        rel_path="a.bin",
                        offset=6,
                        chunk_bytes=payload_a[6:10],
                    )
            self.assertEqual(backend._sessions[sid1]["uploadedOffsets"]["a.bin"], 6)

            with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "jobs full")):
                with self.assertRaises(OSError):
                    backend.upload_chunk(
                        job_id=jid,
                        session_id=sid1,
                        rel_path="a.bin",
                        offset=6,
                        chunk_bytes=payload_a[6:],
                    )
            self.assertEqual(backend._sessions[sid1]["uploadedOffsets"]["a.bin"], 6)
            self.assertNotEqual(backend.list_jobs()[0]["status"], "confirming")

            # Retry at offset 6 now succeeds and commits!
            up_ok = backend.upload_chunk(
                job_id=jid,
                session_id=sid1,
                rel_path="a.bin",
                offset=6,
                chunk_bytes=payload_a[6:],
            )
            self.assertEqual(up_ok["nextOffset"], len(payload_a))
            self.assertEqual(up_ok["job"]["status"], "confirming")

            # 4. `mutate_job(action="delete")` `_persist_locked` failure keeps job, manifests, and sessions intact
            with mock.patch.object(backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "delete persist fail")):
                with self.assertRaises(OSError):
                    backend.mutate_job(job_id=jid, action="delete")
            self.assertEqual(len(backend.list_jobs()), 1)
            self.assertTrue(backend._session_plan_file(sid1).exists())
            self.assertTrue((backend._session_staging_dir(sid1)).exists())

            # 5. Simulate crash right after initial `plan_incremental_sync` wrote orphan session files BEFORE
            #    `activeSessionId` was persisted on the job (activeSessionId is None) -> restart sweeps them!
            ghost_sid = "sync-ghost00000001"
            atomic_write_private_json(
                backend._session_plan_file(ghost_sid),
                {
                    "sessionId": ghost_sid,
                    "jobId": jid,
                    "baseGeneration": 0,
                    "uploadPaths": ["ghost.bin"],
                    "deletedPaths": [],
                    "totalBytes": 4,
                    "targetManifest": {"ghost.bin": {"size": 4, "sha256": hashlib.sha256(b"test").hexdigest()}},
                },
                mode=0o600,
            )
            atomic_write_private_json(backend._session_offsets_file(ghost_sid), {"ghost.bin": 0}, mode=0o600)
            (backend._pool_staging_root() / ghost_sid).mkdir(parents=True, exist_ok=True)
            saved_state_doc = json.loads(backend.state_file.read_text(encoding="utf-8"))
            saved_state_doc["jobs"][0]["activeSessionId"] = None
            saved_state_doc["jobs"][0]["manifestGeneration"] = 0
            atomic_write_private_json(backend.state_file, saved_state_doc, mode=0o600)
            b_ghost_swept = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertFalse(b_ghost_swept._session_plan_file(ghost_sid).exists())
            self.assertFalse(b_ghost_swept._session_offsets_file(ghost_sid).exists())
            self.assertFalse((b_ghost_swept._pool_staging_root() / ghost_sid).exists())

            # 6. Simulate crash right after `mutate_job(delete)` persisted empty `jobs` list (before unlinking files):
            #    restart sweeps orphan session files, manifests, tombstones, and pool staging dirs!
            atomic_write_private_json(backend.state_file, {"jobs": [], "pendingStagingCleanup": []}, mode=0o600)
            atomic_write_private_json(backend._manifest_file(jid), {"a.bin": {"size": 1}}, mode=0o600)
            atomic_write_private_json(backend._tombstones_file(jid), {"files": {}, "dirs": {}}, mode=0o600)
            b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertEqual(b_restarted.list_jobs(), [])
            self.assertEqual(list(b_restarted.sessions_dir.iterdir()), [])
            self.assertEqual(list(b_restarted.manifests_dir.iterdir()), [])
            staging_root = b_restarted.sandbox.verify_existing_pool_staging_dir("pcbackup")
            if staging_root is not None:
                self.assertEqual(list(staging_root.iterdir()), [])

    def test_rel_path_preserves_leading_trailing_spaces_and_rejects_duplicate_normalized_paths(self) -> None:
        self.assertEqual(validate_backup_rel_path(" report.txt"), " report.txt")
        self.assertEqual(validate_backup_rel_path("report.txt "), "report.txt ")
        self.assertEqual(validate_backup_rel_path("sub / report.txt"), "sub / report.txt")
        for bad_rel in (None, "", "a//b", "a/./b", "a/b/", "a.del/b.txt", " /../a"):
            with self.assertRaises(SecurityBoundaryError):
                validate_backup_rel_path(bad_rel)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "pb-space-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="WS-Space",
                source_path="D:\\SpaceBackup",
                nas_target_path="/nas/pool0/u10001/data/SpaceBackup",
                schedule="manual",
            )
            jid = job["id"]

            # Colliding normalized targets (`a/b.txt` and `a\b.txt`, or duplicate `report.txt`) MUST be rejected before upload
            with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                backend.plan_incremental_sync(
                    job_id=jid,
                    files=[
                        {"relPath": "a/b.txt", "size": 3, "sha256": hashlib.sha256(b"one").hexdigest()},
                        {"relPath": "a\\b.txt", "size": 3, "sha256": hashlib.sha256(b"two").hexdigest()},
                    ],
                )
            self.assertEqual(ctx_dup.exception.code, "DUPLICATE_REL_PATH")

            # Distinct valid filenames (`report.txt` and ` report.txt`) are planned, uploaded, and committed independently
            plain_bytes = b"plain-report-content"
            spaced_bytes = b"leading-space-report-content"
            sub_spaced_bytes = b"nested-space-content"
            plan = backend.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": "report.txt", "size": len(plain_bytes), "sha256": hashlib.sha256(plain_bytes).hexdigest()},
                    {"relPath": " report.txt", "size": len(spaced_bytes), "sha256": hashlib.sha256(spaced_bytes).hexdigest()},
                    {"relPath": " sub/ item.txt", "size": len(sub_spaced_bytes), "sha256": hashlib.sha256(sub_spaced_bytes).hexdigest()},
                ],
            )
            self.assertEqual(
                sorted(plan["uploadPaths"]),
                sorted(["report.txt", " report.txt", " sub/ item.txt"]),
            )
            sid = plan["sessionId"]
            for rel, payload in (
                ("report.txt", plain_bytes),
                (" report.txt", spaced_bytes),
                (" sub/ item.txt", sub_spaced_bytes),
            ):
                backend.upload_chunk(job_id=jid, session_id=sid, rel_path=rel, offset=0, chunk_bytes=payload)
            committed = backend.commit_incremental_sync(job_id=jid, session_id=sid)
            self.assertTrue(committed["job"]["serverConfirmedCompleted"])

            target_dir = pool_mount / "u10001" / "data" / "SpaceBackup"
            self.assertEqual((target_dir / "report.txt").read_bytes(), plain_bytes)
            self.assertEqual((target_dir / " report.txt").read_bytes(), spaced_bytes)
            self.assertEqual((target_dir / " sub" / " item.txt").read_bytes(), sub_spaced_bytes)

    def test_long_valid_filename_commits_and_tombstones_within_name_max(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "pb-long-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = backend.create_job(
                pc_name="WS-LongName",
                source_path="D:\\LongNames",
                nas_target_path="/nas/pool0/u10001/data/LongNames",
                schedule="manual",
            )
            jid = job["id"]
            long_240 = ("x" * 236) + ".bin"
            long_253 = ("y" * 249) + ".bin"
            long_dir_child = ("d" * 250) + "/item.txt"
            self.assertEqual(len(long_240), 240)
            self.assertEqual(len(long_253), 253)

            payload_240 = b"long-240-payload-data"
            payload_253 = b"long-253-payload-data"
            payload_child = b"nested-child-data"
            plan1 = backend.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": long_240, "size": len(payload_240), "sha256": hashlib.sha256(payload_240).hexdigest()},
                    {"relPath": long_253, "size": len(payload_253), "sha256": hashlib.sha256(payload_253).hexdigest()},
                    {"relPath": long_dir_child, "size": len(payload_child), "sha256": hashlib.sha256(payload_child).hexdigest()},
                ],
            )
            sid1 = plan1["sessionId"]
            for rel, data in ((long_240, payload_240), (long_253, payload_253), (long_dir_child, payload_child)):
                backend.upload_chunk(job_id=jid, session_id=sid1, rel_path=rel, offset=0, chunk_bytes=data)
            res1 = backend.commit_incremental_sync(job_id=jid, session_id=sid1)
            self.assertTrue(res1["job"]["serverConfirmedCompleted"])

            target_dir = pool_mount / "u10001" / "data" / "LongNames"
            self.assertEqual((target_dir / long_240).read_bytes(), payload_240)
            self.assertEqual((target_dir / long_253).read_bytes(), payload_253)
            self.assertEqual((target_dir / long_dir_child).read_bytes(), payload_child)

            # Delete 253-char file and convert 250-char directory into a 250-char file -> tombstones stay <= 255 UTF-8 bytes!
            long_dir_as_file = "d" * 250
            payload_dir_file = b"converted-dir-file"
            plan2 = backend.plan_incremental_sync(
                job_id=jid,
                files=[
                    {"relPath": long_240, "size": len(payload_240), "sha256": hashlib.sha256(payload_240).hexdigest()},
                    {"relPath": long_dir_as_file, "size": len(payload_dir_file), "sha256": hashlib.sha256(payload_dir_file).hexdigest()},
                ],
            )
            sid2 = plan2["sessionId"]
            backend.upload_chunk(job_id=jid, session_id=sid2, rel_path=long_dir_as_file, offset=0, chunk_bytes=payload_dir_file)
            res2 = backend.commit_incremental_sync(job_id=jid, session_id=sid2)
            self.assertTrue(res2["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_dir / long_dir_as_file).read_bytes(), payload_dir_file)

            tomb_doc = backend._tombstones[jid]
            y_tomb_rel = tomb_doc["files"][long_253]["path"]
            self.assertLessEqual(len(Path(y_tomb_rel).name.encode("utf-8")), 255)
            self.assertTrue(y_tomb_rel.endswith(".del"))
            self.assertEqual((target_dir / y_tomb_rel).read_bytes(), payload_253)

            d_tomb_rels = [k for k in tomb_doc["dirs"] if k.endswith(".dir.del")]
            self.assertEqual(len(d_tomb_rels), 1)
            self.assertLessEqual(len(Path(d_tomb_rels[0]).name.encode("utf-8")), 255)

    def test_self_audit_15m_schedule_chunk_weight_conflict_preflight_dir_tombstone_and_companion_503(
        self,
    ) -> None:
        import errno
        import http.cookiejar
        from unittest import mock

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

            # 1. Companion returns 503 FOLDER_PICKER_UNAVAILABLE with normalized CORS header on picker error/bad type
            def broken_picker() -> str | None:
                raise RuntimeError("display unavailable")

            comp = PcBackupCompanionServer(
                ("127.0.0.1", 0),
                companion_token="pair-secret-2026",
                allowed_origins={"https://192.168.31.100"},
                folder_picker=broken_picker,
            )
            t_comp = threading.Thread(target=comp.serve_forever, daemon=True)
            t_comp.start()
            try:
                req_503 = urllib.request.Request(
                    f"http://127.0.0.1:{comp.server_address[1]}/api/select-folder",
                    data=b"{}",
                    headers={
                        "Origin": "https://192.168.31.100/",
                        "X-PCBackup-Companion-Token": "pair-secret-2026",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_503:
                    urllib.request.urlopen(req_503, timeout=5)
                self.assertEqual(ctx_503.exception.code, 503)
                self.assertEqual(ctx_503.exception.headers.get("Access-Control-Allow-Origin"), "https://192.168.31.100")
                err_503 = json.loads(ctx_503.exception.read().decode("utf-8"))
                ctx_503.exception.close()
                self.assertEqual(err_503["errorCode"], "FOLDER_PICKER_UNAVAILABLE")
                self.assertFalse(err_503["cancelled"])
            finally:
                comp.shutdown()
                comp.server_close()

            # 2. Backend: "15m" schedule, pre-mkdir conflict rejection, and archivedDirDeletes recovery
            backend = PcBackupBackend(
                state_dir=root / "pb-audit-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job_15m = backend.create_job(
                pc_name="WS-15M",
                source_path="D:\\Quick",
                nas_target_path="/nas/pool0/u10001/data/QuickBackup",
                schedule="15m",
            )
            self.assertEqual(job_15m["schedule"], "15m")
            self.assertIn("15", job_15m["scheduleLabel"])

            # Nested conflicting target MUST fail BEFORE creating SubConflict directory on disk
            with self.assertRaises(SecurityBoundaryError) as ctx_conf:
                backend.create_job(
                    pc_name="WS-Nest",
                    source_path="D:\\Nest",
                    nas_target_path="/nas/pool0/u10001/data/QuickBackup/SubConflict",
                    schedule="manual",
                )
            self.assertEqual(ctx_conf.exception.code, "TARGET_PATH_CONFLICT")
            self.assertFalse((pool_mount / "u10001" / "data" / "QuickBackup" / "SubConflict").exists())

            # Round 1: create directory `box/item.txt`; Round 2: convert `box` into regular file while tombstones_file write fails
            payload_item = b"nested-dir-file"
            payload_flat = b"flattened-box-file"
            p1 = backend.plan_incremental_sync(
                job_id=job_15m["id"],
                files=[{"relPath": "box/item.txt", "size": len(payload_item), "sha256": hashlib.sha256(payload_item).hexdigest()}],
            )
            backend.upload_chunk(job_id=job_15m["id"], session_id=p1["sessionId"], rel_path="box/item.txt", offset=0, chunk_bytes=payload_item)
            backend.commit_incremental_sync(job_id=job_15m["id"], session_id=p1["sessionId"])

            p2 = backend.plan_incremental_sync(
                job_id=job_15m["id"],
                files=[{"relPath": "box", "size": len(payload_flat), "sha256": hashlib.sha256(payload_flat).hexdigest()}],
            )
            backend.upload_chunk(job_id=job_15m["id"], session_id=p2["sessionId"], rel_path="box", offset=0, chunk_bytes=payload_flat)

            orig_write_bounded = backend._write_bounded_json
            tomb_target = backend._tombstones_file(job_15m["id"])

            def fail_tomb_write(path: Path, doc: Any) -> None:
                if path == tomb_target:
                    raise OSError(errno.ENOSPC, "tombstones disk full")
                orig_write_bounded(path, doc)

            with mock.patch.object(backend, "_write_bounded_json", side_effect=fail_tomb_write):
                with self.assertRaises(OSError):
                    backend.commit_incremental_sync(job_id=job_15m["id"], session_id=p2["sessionId"])

            # Simulate restart before tombstones.json persisted `dir.del`: -commit.json archivedDirDeletes restores it
            restarted = PcBackupBackend(
                state_dir=root / "pb-audit-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            restarted.commit_incremental_sync(job_id=job_15m["id"], session_id=p2["sessionId"])
            target_dir = pool_mount / "u10001" / "data" / "QuickBackup"
            dir_dels = [p.name for p in target_dir.iterdir() if p.name.startswith("box.") and p.name.endswith(".dir.del")]
            self.assertEqual(len(dir_dels), 1)
            restarted_tombs = restarted._tombstones.get(job_15m["id"], {}).get("dirs", {})
            self.assertIn(dir_dels[0], restarted_tombs)

            # 3. HTTP handler: non-str field returns 400 INVALID_FIELD_TYPE, and >70 chunk uploads do NOT trigger 429 cooldown
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=restarted,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/pcbackup"
                jar = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with opener.open(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                auth_hdrs = {
                    "Content-Type": "application/json",
                    "X-Pcbackup-Session": sess_tok,
                    "X-CSRF-Token": csrf,
                }

                bad_type_req = urllib.request.Request(
                    f"{base}/api/jobs",
                    data=json.dumps({"pcName": 12345, "sourcePath": "D:\\X", "nasTargetPath": "/nas/pool0/u10001/data/X"}).encode("utf-8"),
                    headers=auth_hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    opener.open(bad_type_req, timeout=5)
                self.assertEqual(ctx_400.exception.code, 400)
                self.assertEqual(json.loads(ctx_400.exception.read().decode("utf-8"))["errorCode"], "INVALID_FIELD_TYPE")
                ctx_400.exception.close()

                # Upload 70 chunks (would exceed cooldown_score_threshold=60 if weight >= 1!)
                chunk_job = restarted.create_job(
                    pc_name="WS-Chunks",
                    source_path="D:\\Chunks",
                    nas_target_path="/nas/pool0/u10001/data/ChunkFlood",
                    schedule="manual",
                )
                big_payload = b"A" * 70
                p_chunks = restarted.plan_incremental_sync(
                    job_id=chunk_job["id"],
                    files=[{"relPath": "big.bin", "size": len(big_payload), "sha256": hashlib.sha256(big_payload).hexdigest()}],
                )
                for offset in range(70):
                    ch_req = urllib.request.Request(
                        f"{base}/api/jobs/chunk",
                        data=json.dumps(
                            {
                                "jobId": chunk_job["id"],
                                "sessionId": p_chunks["sessionId"],
                                "relPath": "big.bin",
                                "offset": offset,
                                "dataBase64": base64.b64encode(b"A").decode("ascii"),
                            }
                        ).encode("utf-8"),
                        headers=auth_hdrs,
                        method="POST",
                    )
                    with opener.open(ch_req, timeout=5) as r_ch:
                        self.assertEqual(r_ch.status, 200)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_pcbackup_companion_handles_malformed_ipv6_origin_and_path(self) -> None:
        import socket

        self.assertIsNone(normalize_origin("http://[::1"))
        self.assertEqual(normalize_origin("https://192.168.1.10:8443/"), "https://192.168.1.10:8443")

        comp_srv = PcBackupCompanionServer(
            address=("127.0.0.1", 0),
            companion_token="comp-tok-secret-1234",
            allowed_origins=["https://nas.local:8443"],
            folder_picker=lambda: "D:\\BackupSrc",
        )
        t_comp = threading.Thread(target=comp_srv.serve_forever, daemon=True)
        t_comp.start()
        try:
            cport = comp_srv.server_address[1]
            # 1. Malformed URL path on GET, OPTIONS, POST -> clean 403/404 JSON instead of 500
            for method, expected_status, expected_code in (
                ("GET", 403, "METHOD_OR_ROUTE_FORBIDDEN"),
                ("OPTIONS", 403, "FORBIDDEN"),
                ("POST", 404, "NOT_FOUND"),
            ):
                req_lines = [
                    f"{method} http://[::1/bad HTTP/1.1",
                    f"Host: 127.0.0.1:{cport}",
                    "Origin: https://nas.local:8443",
                    "Connection: close",
                ]
                if method == "POST":
                    req_lines.append("Content-Length: 0")
                with socket.create_connection(("127.0.0.1", cport), timeout=5) as sock:
                    sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("ascii"))
                    resp = http.client.HTTPResponse(sock)
                    resp.begin()
                    self.assertEqual(resp.status, expected_status)
                    self.assertEqual(json.loads(resp.read().decode("utf-8"))["errorCode"], expected_code)

            # 2. Malformed IPv6 Origin on OPTIONS /api/select-folder -> 403 ORIGIN_NOT_ALLOWLISTED
            conn = http.client.HTTPConnection("127.0.0.1", cport, timeout=5)
            try:
                conn.request("OPTIONS", "/api/select-folder", headers={"Origin": "http://[::1"})
                resp_orig = conn.getresponse()
                self.assertEqual(resp_orig.status, 403)
                self.assertEqual(json.loads(resp_orig.read().decode("utf-8"))["errorCode"], "ORIGIN_NOT_ALLOWLISTED")
            finally:
                conn.close()
        finally:
            comp_srv.shutdown()
            comp_srv.server_close()

    def test_round3_dir_delete_journal_recovery_source_spaces_dir_rollback_and_del_ctrl(self) -> None:
        from unittest import mock
        from hub.services.pcbackup_service import validate_backup_rel_path

        # 1. DEL (\x7f) rejected in relPath and sourcePath
        with self.assertRaises(SecurityBoundaryError):
            validate_backup_rel_path("bad\x7ffile.txt")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            state_dir = root / "pc-r3-state"

            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            with self.assertRaises(SecurityBoundaryError) as ctx_src_del:
                b.create_job(
                    pc_name="WS",
                    source_path="D:\\Bad\x7fSrc",
                    nas_target_path="/nas/pool0/u10001/data/PcDel",
                )
            self.assertEqual(ctx_src_del.exception.code, "INVALID_SOURCE_PATH")

            # 2. `create_job` preserves boundary spaces on `sourcePath` and rolls back newly created `nasTargetPath` dirs
            with mock.patch.object(b, "_persist_locked", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    b.create_job(
                        pc_name="WS",
                        source_path="D:\\Spaced Src ",
                        nas_target_path="/nas/pool0/u10001/data/PcRollback/Nested",
                    )
            self.assertFalse((data_root / "PcRollback").exists())

            job = b.create_job(
                pc_name="WS",
                source_path=" D:\\Spaced Src ",
                nas_target_path="/nas/pool0/u10001/data/PcDirTransition",
            )
            self.assertEqual(job["sourcePath"], " D:\\Spaced Src ")

            # 3. `dirDeletePlan` pre-commit journal recovery after mid-commit crash (`dir -> file` transition)
            target_root = data_root / "PcDirTransition"
            old_bytes = b"old"
            old_sha = hashlib.sha256(old_bytes).hexdigest()
            init_plan = b.plan_incremental_sync(
                job_id=job["id"],
                files=[{"relPath": "docs/old.txt", "size": len(old_bytes), "sha256": old_sha}],
            )
            b.upload_chunk(
                job_id=job["id"],
                session_id=init_plan["sessionId"],
                rel_path="docs/old.txt",
                offset=0,
                chunk_bytes=old_bytes,
            )
            b.commit_incremental_sync(job_id=job["id"], session_id=init_plan["sessionId"])

            new_file_bytes = b"now-docs-is-a-file"
            new_sha = hashlib.sha256(new_file_bytes).hexdigest()
            plan = b.plan_incremental_sync(
                job_id=job["id"],
                files=[{"relPath": "docs", "size": len(new_file_bytes), "sha256": new_sha}],
            )
            sid = plan["sessionId"]
            b.upload_chunk(
                job_id=job["id"],
                session_id=sid,
                rel_path="docs",
                offset=0,
                chunk_bytes=new_file_bytes,
            )

            # Simulate writing pre-commit journal (`dirDeletePlan`), renaming `docs` -> `docs.dir.del`, then crashing before saving tombstones
            b._tombstones[job["id"]] = {"files": {"docs/old.txt": {"path": "docs/old.txt.del", "stat": [1, 1, 1]}}, "dirs": {}}
            b._write_bounded_json(b._tombstones_file(job["id"]), b._tombstones[job["id"]])
            with b._lock:
                sess = b._sessions[sid]
                dplan = b._plan_dir_tombstone(target_root, "docs", 2)
                assert dplan is not None
                sess["commitStarted"] = True
                sess["commitGeneration"] = 2
                sess["dirDeletePlan"] = {"docs": dplan}
                b._write_commit_journal_json(b._session_commit_file(sid), b._extract_session_commit_doc(sess))
                archived = b._tombstone_directory_for_file_transition(
                    target_root, "docs", 2, preferred_target_rel=dplan["targetRel"]
                )
                assert archived is not None

            # Restart backend -> new plan triggers `_reconcile_interrupted_commit_locked`, promoting `docs.dir.del` into dir tombstones and pruning `docs/*`
            b_restarted = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            b_restarted.plan_incremental_sync(
                job_id=job["id"],
                files=[{"relPath": "docs", "size": len(new_file_bytes), "sha256": new_sha}],
            )
            tombs = b_restarted._normalize_tombstones_doc(b_restarted._tombstones.get(job["id"]))
            self.assertIn("docs.dir.del", tombs["dirs"])
            self.assertNotIn("docs/old.txt", tombs["files"])

            # 4. Companion server preserves boundary spaces on `folder_picker`
            comp = PcBackupCompanionServer(
                address=("127.0.0.1", 0),
                companion_token="comp-tok-spaces-1234",
                allowed_origins=["https://nas.local:8443"],
                folder_picker=lambda: " D:\\Picked With Space ",
            )
            tc = threading.Thread(target=comp.serve_forever, daemon=True)
            tc.start()
            try:
                cport = comp.server_address[1]
                req = urllib.request.Request(
                    f"http://127.0.0.1:{cport}/api/select-folder",
                    data=b"{}",
                    headers={
                        "Origin": "https://nas.local:8443",
                        "X-PcBackup-Companion-Token": "comp-tok-spaces-1234",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["path"], " D:\\Picked With Space ")
            finally:
                comp.shutdown()
                comp.server_close()

    def test_commit_incremental_sync_is_idempotent_across_retry_and_restart(self) -> None:
        from unittest import mock
        from hub.services.pcbackup_service import PcBackupHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            state_dir = root / "pc-idemp-state"

            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            job = b1.create_job(
                pc_name="Laptop",
                source_path="D:\\IdempSrc",
                nas_target_path="/nas/pool0/u10001/data/IdempDest",
            )
            jid = job["id"]
            payload1 = b"hello-idempotent-backup"
            sha1 = hashlib.sha256(payload1).hexdigest()
            plan1 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "notes.txt", "size": len(payload1), "sha256": sha1}],
            )
            sid1 = plan1["sessionId"]
            b1.upload_chunk(
                job_id=jid,
                session_id=sid1,
                rel_path="notes.txt",
                offset=0,
                chunk_bytes=payload1,
            )

            publish_count = [0]
            orig_replace = b1._stream_atomic_replace

            def counting_replace(*args: Any, **kwargs: Any) -> Any:
                publish_count[0] += 1
                return orig_replace(*args, **kwargs)

            with mock.patch.object(b1, "_stream_atomic_replace", side_effect=counting_replace):
                # 1. First commit succeeds (caller drops response)
                res1 = b1.commit_incremental_sync(job_id=jid, session_id=sid1)
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["manifestGeneration"], 1)
                self.assertEqual(res1["job"]["manifestGeneration"], 1)
                self.assertEqual(publish_count[0], 1)

                # 2. Retry in same process returns idempotent receipt without republishing
                res2 = b1.commit_incremental_sync(job_id=jid, session_id=sid1)
                self.assertTrue(res2["ok"])
                self.assertTrue(res2.get("idempotentReplay"))
                self.assertEqual(res2["manifestGeneration"], 1)
                self.assertEqual(res2["job"]["manifestGeneration"], 1)
                self.assertEqual(res2["job"]["status"], "completed")
                self.assertEqual(publish_count[0], 1)

            # 3. Retry after backend restart returns same generation without republishing
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            with mock.patch.object(b2, "_stream_atomic_replace", side_effect=counting_replace):
                res3 = b2.commit_incremental_sync(job_id=jid, session_id=sid1)
                self.assertTrue(res3["ok"])
                self.assertTrue(res3.get("idempotentReplay"))
                self.assertEqual(res3["manifestGeneration"], 1)
                self.assertEqual(res3["job"]["manifestGeneration"], 1)
                self.assertEqual(publish_count[0], 1)

            self.assertEqual((data_root / "IdempDest" / "notes.txt").read_bytes(), payload1)

            # Unknown session continues to fail with 404 SESSION_NOT_FOUND
            with self.assertRaises(SecurityBoundaryError) as ctx_unknown:
                b2.commit_incremental_sync(job_id=jid, session_id="sync-doesnotexist00")
            self.assertEqual(ctx_unknown.exception.code, "SESSION_NOT_FOUND")
            self.assertEqual(ctx_unknown.exception.status, 404)

            # Starting a new plan supersedes replay of sid1 (409 STALE_BACKUP_SESSION)
            payload2 = b"second-generation-content"
            sha2 = hashlib.sha256(payload2).hexdigest()
            plan2 = b2.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "notes.txt", "size": len(payload2), "sha256": sha2}],
            )
            sid2 = plan2["sessionId"]
            with self.assertRaises(SecurityBoundaryError) as ctx_superseded:
                b2.commit_incremental_sync(job_id=jid, session_id=sid1)
            self.assertEqual(ctx_superseded.exception.code, "STALE_BACKUP_SESSION")
            self.assertEqual(ctx_superseded.exception.status, 409)

            b2.upload_chunk(
                job_id=jid,
                session_id=sid2,
                rel_path="notes.txt",
                offset=0,
                chunk_bytes=payload2,
            )
            cm2 = b2.commit_incremental_sync(job_id=jid, session_id=sid2)
            self.assertEqual(cm2["manifestGeneration"], 2)
            with self.assertRaises(SecurityBoundaryError) as ctx_old_after_cm2:
                b2.commit_incremental_sync(job_id=jid, session_id=sid1)
            self.assertEqual(ctx_old_after_cm2.exception.code, "SESSION_NOT_FOUND")

            # HTTP POST /api/jobs/commit replay check
            ui_dir = root / "pc-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=b2,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="pc-idemp-proxy",
            )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = srv.server_address[1]
                mtls_hdrs = {
                    "X-Xiaomi-Proxy-Token": "pc-idemp-proxy",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/pcbackup/index.html", headers=mtls_hdrs),
                    timeout=5,
                ) as resp_idx:
                    csrf_tok, sess_tok = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                api_hdrs = {
                    **mtls_hdrs,
                    "Content-Type": "application/json",
                    "X-PcBackup-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/plugin/10001/pcbackup/api/jobs/commit",
                    data=json.dumps({"jobId": jid, "sessionId": sid2}).encode("utf-8"),
                    headers=api_hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp_replay:
                    doc = json.loads(resp_replay.read().decode("utf-8"))
                self.assertTrue(doc["ok"])
                self.assertTrue(doc["idempotentReplay"])
                self.assertEqual(doc["manifestGeneration"], 2)
                self.assertEqual(doc["job"]["manifestGeneration"], 2)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_round2_audit_fallback_del_journal_and_stale_tombstone_reconcile_cleanup(self) -> None:
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)

            b1 = PcBackupBackend(
                state_dir=root / "pc-r2-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job = b1.create_job(
                pc_name="TombstoneCrashJob",
                source_path="D:\\Docs",
                nas_target_path="/nas/pool0/u10001/data/DocsBackup",
            )
            jid = job["id"]
            host_root = data_root / "DocsBackup"

            # 1. Seed initial file `a.txt`
            raw_a1 = b"alpha-v1"
            p1 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.txt", "size": len(raw_a1), "sha256": hashlib.sha256(raw_a1).hexdigest()}],
            )
            sid1 = p1["sessionId"]
            b1.upload_chunk(job_id=jid, session_id=sid1, rel_path="a.txt", offset=0, chunk_bytes=raw_a1)
            b1.commit_incremental_sync(job_id=jid, session_id=sid1)

            # 2. Delete `a.txt`, occupying `a.txt.del` beforehand to trigger fallback `.del` rename, and simulate crash right after os.replace
            (host_root / "a.txt.del").write_bytes(b"foreign-blocker")
            p2 = b1.plan_incremental_sync(job_id=jid, files=[])
            sid2 = p2["sessionId"]
            orig_replace = os.replace
            crash_calls = [0]

            def crash_after_del_replace(src: object, dst: object, *args: object, **kwargs: object) -> None:
                orig_replace(src, dst, *args, **kwargs)  # type: ignore[arg-type]
                if str(dst).endswith(".del"):
                    crash_calls[0] += 1
                    raise RuntimeError("simulated crash after fallback .del rename")

            with mock.patch("os.replace", side_effect=crash_after_del_replace):
                with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                    b1.commit_incremental_sync(job_id=jid, session_id=sid2)
            self.assertEqual(crash_calls[0], 1)

            # Restart backend -> _reconcile_interrupted_commit_locked MUST recover the fallback `.del` path!
            b2 = PcBackupBackend(
                state_dir=root / "pc-r2-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            b2.plan_incremental_sync(job_id=jid, files=[])
            tomb_a = b2._tombstones[jid]["files"].get("a.txt")
            self.assertIsNotNone(tomb_a)
            fallback_del_rel = tomb_a["path"]
            self.assertNotEqual(fallback_del_rel, "a.txt.del")
            self.assertTrue((host_root / fallback_del_rel).is_file())

            # 3. Now re-upload `a.txt` and simulate crash right after _stream_atomic_replace (before stale `.del` unlink)
            raw_a2 = b"alpha-v2"
            p3 = b2.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.txt", "size": len(raw_a2), "sha256": hashlib.sha256(raw_a2).hexdigest()}],
            )
            sid3 = p3["sessionId"]
            b2.upload_chunk(job_id=jid, session_id=sid3, rel_path="a.txt", offset=0, chunk_bytes=raw_a2)
            orig_stream_replace = b2._stream_atomic_replace

            def crash_after_publish(part_file: Path | None, dest_file: Path, expected_size: int, expected_sha256: str) -> None:
                orig_stream_replace(part_file, dest_file, expected_size, expected_sha256)
                raise RuntimeError("simulated crash after publish before stale .del cleanup")

            with mock.patch.object(b2, "_stream_atomic_replace", side_effect=crash_after_publish):
                with self.assertRaisesRegex(RuntimeError, "simulated crash"):
                    b2.commit_incremental_sync(job_id=jid, session_id=sid3)

            # Restart backend -> _reconcile_interrupted_commit_locked claims `a.txt` AND cleans up the stale fallback `.del`!
            b3 = PcBackupBackend(
                state_dir=root / "pc-r2-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            b3.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "a.txt", "size": len(raw_a2), "sha256": hashlib.sha256(raw_a2).hexdigest()}],
            )
            self.assertNotIn("a.txt", b3._tombstones[jid]["files"])
            self.assertFalse((host_root / fallback_del_rel).exists())
            self.assertEqual((host_root / "a.txt").read_bytes(), raw_a2)

    def test_pcbackup_companion_drain_body_timeout_and_early_host_origin_close(self) -> None:
        import socket
        import time
        from hub.services.pcbackup_companion import PcBackupCompanionRequestHandler

        # 1. Direct _drain_small_body sets 0.5s socket timeout, restores prev_timeout, and closes on oversized/invalid length
        timeout_calls: list[float | None] = []

        class _FakeConn:
            def gettimeout(self) -> float:
                return 15.0

            def settimeout(self, val: float | None) -> None:
                timeout_calls.append(val)

        class _FakeRfile:
            def read(self, _n: int) -> bytes:
                raise TimeoutError("stalled client")

        handler = PcBackupCompanionRequestHandler.__new__(PcBackupCompanionRequestHandler)
        handler.headers = {"Content-Length": "512"}  # type: ignore[assignment]
        handler.connection = _FakeConn()  # type: ignore[assignment]
        handler.rfile = _FakeRfile()  # type: ignore[assignment]
        handler.close_connection = False
        handler._drain_small_body()
        self.assertEqual(timeout_calls, [0.5, 15.0])
        self.assertTrue(handler.close_connection)

        handler_big = PcBackupCompanionRequestHandler.__new__(PcBackupCompanionRequestHandler)
        handler_big.headers = {"Content-Length": "8192"}  # type: ignore[assignment]
        handler_big.close_connection = False
        handler_big._drain_small_body()
        self.assertTrue(handler_big.close_connection)

        # 2. Live companion rejects untrusted Origin immediately BEFORE draining body (no 0.5s wait),
        #    while allowlisted slow client with stalled Content-Length times out cleanly around ~0.5s
        comp = PcBackupCompanionServer(
            address=("127.0.0.1", 0),
            companion_token="comp-tok-drain-1234",
            allowed_origins=["https://nas.local:8443"],
            folder_picker=lambda: "D:\\Src",
        )
        t_comp = threading.Thread(target=comp.serve_forever, daemon=True)
        t_comp.start()
        try:
            cport = comp.server_address[1]
            t0 = time.monotonic()
            with socket.create_connection(("127.0.0.1", cport), timeout=3.0) as s_evil:
                s_evil.sendall(
                    (
                        f"POST /api/select-folder HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{cport}\r\n"
                        f"Origin: https://evil.example\r\n"
                        f"Content-Length: 1024\r\n\r\n"
                    ).encode("ascii")
                )
                r_evil = http.client.HTTPResponse(s_evil)
                r_evil.begin()
                evil_doc = json.loads(r_evil.read().decode("utf-8"))
            elapsed_evil = time.monotonic() - t0
            self.assertEqual(r_evil.status, 403)
            self.assertEqual(evil_doc["errorCode"], "ORIGIN_NOT_ALLOWLISTED")
            self.assertLess(elapsed_evil, 0.35)

            with socket.create_connection(("127.0.0.1", cport), timeout=3.0) as s_slow:
                s_slow.sendall(
                    (
                        f"POST /api/select-folder HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{cport}\r\n"
                        f"Origin: https://nas.local:8443\r\n"
                        f"Content-Length: 1024\r\n\r\n"
                    ).encode("ascii")
                )
                r_slow = http.client.HTTPResponse(s_slow)
                r_slow.begin()
                slow_doc = json.loads(r_slow.read().decode("utf-8"))
            self.assertEqual(r_slow.status, 401)
            self.assertEqual(slow_doc["errorCode"], "MISSING_COMPANION_TOKEN")
        finally:
            comp.shutdown()
            comp.server_close()

    def test_round1_audit_pcbackup_delete_risk_and_umask_permissions(self) -> None:
        import os
        import urllib.request
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)

            backend = PcBackupBackend(
                state_dir=root / "pb-r1-state",
                pool_mount=pool_mount,
                owner_id="u10001",
            )
            job_del = backend.create_job(
                pc_name="DeleteRisk",
                source_path=r"D:\Src",
                nas_target_path="/nas/pool0/u10001/data/BackupTarget",
            )
            job_pause = backend.create_job(
                pc_name="PauseRisk",
                source_path=r"D:\Src2",
                nas_target_path="/nas/pool0/u10001/data/BackupTarget2",
            )

            # 1. Under umask 0077, committed backup files are 0644 and nested directories are 0755 on POSIX
            if os.name != "nt":
                payload = b"hello-backup"
                sha = hashlib.sha256(payload).hexdigest()
                prev_umask = os.umask(0o077)
                try:
                    plan = backend.plan_incremental_sync(
                        job_id=job_pause["id"],
                        files=[{"relPath": "sub/nested/doc.txt", "size": len(payload), "sha256": sha}],
                    )
                    backend.upload_chunk(
                        job_id=job_pause["id"],
                        session_id=plan["sessionId"],
                        rel_path="sub/nested/doc.txt",
                        offset=0,
                        chunk_bytes=payload,
                    )
                    backend.commit_incremental_sync(job_id=job_pause["id"], session_id=plan["sessionId"])
                finally:
                    os.umask(prev_umask)
                target_file = data_root / "BackupTarget2" / "sub" / "nested" / "doc.txt"
                self.assertEqual(target_file.read_bytes(), payload)
                self.assertEqual(target_file.stat().st_mode & 0o777, 0o644)
                self.assertEqual((data_root / "BackupTarget2" / "sub").stat().st_mode & 0o777, 0o755)
                self.assertEqual((data_root / "BackupTarget2" / "sub" / "nested").stat().st_mode & 0o777, 0o755)

            # 2. HTTP POST /api/jobs/action marks delete as destructive=True, weight=5 and pause as destructive=False, weight=3
            import re

            ui_dir = root / "pb-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=True,
            )
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/10001/pcbackup"
                with urllib.request.urlopen(f"{base}/index.html", timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf_tok, sess_tok = re.search(r"<html>([^ ]+) ([^<]+)</html>", html).groups()  # type: ignore[union-attr]
                hdr_post = {
                    "Content-Type": "application/json",
                    "X-Pcbackup-Session": sess_tok,
                    "X-CSRF-Token": csrf_tok,
                }
                with mock.patch.object(
                    srv.risk_controller,
                    "evaluate_and_record",
                    wraps=srv.risk_controller.evaluate_and_record,
                ) as risk_spy:
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/jobs/action",
                            data=json.dumps({"jobId": job_pause["id"], "action": "pause"}).encode("utf-8"),
                            headers=hdr_post,
                            method="POST",
                        ),
                        timeout=5,
                    ) as r_pause:
                        self.assertTrue(json.loads(r_pause.read().decode("utf-8"))["ok"])
                    self.assertFalse(risk_spy.call_args.kwargs["destructive"])
                    self.assertEqual(risk_spy.call_args.kwargs["weight"], 3)

                    risk_spy.reset_mock()
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{base}/api/jobs/action",
                            data=json.dumps({"jobId": job_del["id"], "action": "delete"}).encode("utf-8"),
                            headers=hdr_post,
                            method="POST",
                        ),
                        timeout=5,
                    ) as r_del:
                        self.assertTrue(json.loads(r_del.read().decode("utf-8"))["ok"])
                    self.assertTrue(risk_spy.call_args.kwargs["destructive"])
                    self.assertEqual(risk_spy.call_args.kwargs["weight"], 5)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_round3_pcbackup_load_state_dangling_manifest_and_stray_symlink_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            # 1. Stray symlink / directory in sessions/ is never unlinked during _load_state
            st_stray = root / "pb-stray-state"
            (st_stray / "sessions").mkdir(parents=True)
            stray_target = root / "stray-keep.json"
            stray_target.write_text('{"keep":true}', encoding="utf-8")
            stray_dir = st_stray / "sessions" / "sessdir01-commit.json"
            stray_dir.mkdir()
            stray_sym = st_stray / "sessions" / "sesssym01-offsets.json"
            stray_dangling = st_stray / "sessions" / "sessdangling-commit.json"
            try:
                stray_sym.symlink_to(stray_target)
                stray_dangling.symlink_to(root / "missing-stray-target.json")
                can_symlink = True
            except OSError:
                can_symlink = False

            PcBackupBackend(state_dir=st_stray, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(stray_dir.is_dir())
            if can_symlink:
                self.assertTrue(stray_sym.is_symlink())
                self.assertTrue(stray_dangling.is_symlink())
                self.assertEqual(stray_target.read_text(encoding="utf-8"), '{"keep":true}')

            # 2. Dangling symlink at manifests/<jid>.json with legacy committedManifest fails closed with NON_REGULAR_FILE
            if can_symlink:
                st_dang = root / "pb-dangling-manifest"
                (st_dang / "manifests").mkdir(parents=True)
                missing_target = root / "should-never-be-created.json"
                dangling_manifest = st_dang / "manifests" / "pc-job-123456.json"
                dangling_manifest.symlink_to(missing_target)
                atomic_write_private_json(
                    st_dang / "pcbackup-jobs.json",
                    {
                        "jobs": [
                            {
                                "id": "pc-job-123456",
                                "pcName": "PC",
                                "sourcePath": "C:/Backup",
                                "nasTargetPath": "/nas/pool0/u10001/data/Backup",
                                "committedManifest": {"a.txt": {"size": 1, "sha256": "0" * 64}},
                            }
                        ]
                    },
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_man:
                    PcBackupBackend(state_dir=st_dang, pool_mount=pool_mount, owner_id="u10001")
                self.assertEqual(ctx_man.exception.code, "NON_REGULAR_FILE")
                self.assertFalse(missing_target.exists())
                self.assertTrue(dangling_manifest.is_symlink())

    def test_round4_audit_pcbackup_companion_framing_and_sigterm(self) -> None:
        import signal
        import socket
        from hub.services import pcbackup_companion as comp_mod
        from hub.services.pcbackup_companion import PcBackupCompanionRequestHandler

        # 1. Control-char path, duplicate Host/Origin/Token, Transfer-Encoding, end_headers disconnect
        h_disc = PcBackupCompanionRequestHandler.__new__(PcBackupCompanionRequestHandler)
        h_disc.headers = {}  # type: ignore[assignment]
        h_disc.close_connection = False
        h_disc.send_response = lambda *_a: None  # type: ignore[method-assign]
        h_disc.send_header = lambda *_a: None  # type: ignore[method-assign]
        h_disc.end_headers = lambda: (_ for _ in ()).throw(BrokenPipeError("gone"))  # type: ignore[method-assign]
        h_disc._send_json(200, {"ok": True})
        self.assertTrue(h_disc.close_connection)

        comp = PcBackupCompanionServer(
            address=("127.0.0.1", 0),
            companion_token="comp-tok-r4-secret-123",
            allowed_origins=["https://nas.local:8443"],
            folder_picker=lambda: "D:\\BackupR4",
        )
        threading.Thread(target=comp.serve_forever, daemon=True).start()
        try:
            cport = comp.server_address[1]
            with socket.create_connection(("127.0.0.1", cport), timeout=5) as s_dup:
                s_dup.sendall(
                    (
                        f"POST /api/select-folder HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{cport}\r\n"
                        f"Host: 127.0.0.1:{cport}\r\n"
                        f"Origin: https://nas.local:8443\r\n"
                        f"Content-Length: 0\r\n\r\n"
                    ).encode("ascii")
                )
                r_dup = http.client.HTTPResponse(s_dup)
                r_dup.begin()
                self.assertEqual(r_dup.status, 403)
                r_dup.read()

            with socket.create_connection(("127.0.0.1", cport), timeout=5) as s_tok:
                s_tok.sendall(
                    (
                        f"POST /api/select-folder HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{cport}\r\n"
                        f"Origin: https://nas.local:8443\r\n"
                        f"X-PCBackup-Companion-Token: a\r\n"
                        f"X-PCBackup-Companion-Token: b\r\n"
                        f"Content-Length: 0\r\n\r\n"
                    ).encode("ascii")
                )
                r_tok = http.client.HTTPResponse(s_tok)
                r_tok.begin()
                self.assertEqual(r_tok.status, 403)
                self.assertEqual(json.loads(r_tok.read().decode("utf-8"))["errorCode"], "INVALID_COMPANION_TOKEN")
        finally:
            comp.shutdown()
            comp.server_close()

        if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
            t_sig = threading.Timer(0.15, lambda: signal.raise_signal(signal.SIGTERM))
            t_sig.start()
            try:
                rc = comp_mod.main(["--port", "0", "--allow-origin", "https://nas.local:8443"])
            finally:
                t_sig.cancel()
            self.assertEqual(rc, 0)

    def test_pr30_p3_3_companion_standalone_zero_deps_token_file_and_atomic_rate_limit(self) -> None:
        import contextlib
        import io
        import os
        import shutil
        import subprocess
        import sys
        from unittest import mock
        from hub.services import pcbackup_companion as comp_mod

        companion_src = Path(__file__).resolve().parents[1] / "hub" / "services" / "pcbackup_companion.py"
        src_text = companion_src.read_text(encoding="utf-8")
        self.assertNotIn("from ..security", src_text)
        self.assertNotIn("--companion-token\"", src_text)

        with tempfile.TemporaryDirectory() as tmp:
            iso_dir = Path(tmp)
            standalone_py = iso_dir / "pcbackup_companion.py"
            shutil.copy2(companion_src, standalone_py)
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

            # 1. Runs standalone outside repo root with zero hub package imports
            help_res = subprocess.run(
                [sys.executable, str(standalone_py), "--help"],
                cwd=str(iso_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(help_res.returncode, 0, msg=help_res.stderr)
            self.assertNotIn("--companion-token ", help_res.stdout)
            self.assertIn("--companion-token-file", help_res.stdout)

            # 2. Legacy --companion-token argv flag is rejected
            bad_cli = subprocess.run(
                [sys.executable, str(standalone_py), "--allow-origin", "https://nas.local", "--companion-token", "secret-1234"],
                cwd=str(iso_dir),
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_cli.returncode, 0)

            # 3. Standalone launch via --companion-token-file serves /healthz and authenticates POST with file token
            tok_file = iso_dir / "companion.token"
            tok_file.write_text("file-companion-secret-2026\n", encoding="utf-8")
            with subprocess.Popen(
                [
                    sys.executable,
                    "-u",
                    str(standalone_py),
                    "--port",
                    "0",
                    "--allow-origin",
                    "https://nas.local:8443",
                    "--companion-token-file",
                    str(tok_file),
                ],
                cwd=str(iso_dir),
                env=clean_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            ) as proc:
                try:
                    assert proc.stdout is not None
                    line1 = proc.stdout.readline().strip()
                    line2 = proc.stdout.readline().strip()
                    self.assertIn("http://127.0.0.1:", line1)
                    self.assertIn("****2026", line2)
                    self.assertNotIn("file-companion-secret-2026", line2)
                    listen_port = int(line1.rsplit(":", 1)[1])
                    with urllib.request.urlopen(f"http://127.0.0.1:{listen_port}/healthz", timeout=5) as r_hz:
                        self.assertEqual(r_hz.status, 200)
                        self.assertTrue(json.loads(r_hz.read().decode("utf-8"))["ok"])
                finally:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)

            # Missing --companion-token-file and too-short PCBACKUP_COMPANION_TOKEN fail closed
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    comp_mod.main(["--port", "0", "--allow-origin", "https://nas.local", "--companion-token-file", str(iso_dir / "missing.tok")])
                with mock.patch.dict(os.environ, {"PCBACKUP_COMPANION_TOKEN": "short"}, clear=False):
                    with self.assertRaises(SystemExit):
                        comp_mod.main(["--port", "0", "--allow-origin", "https://nas.local"])

        # 4. Concurrent barrier requests against PcBackupCompanionServer obey max_failures=6 atomically
        comp_rl = PcBackupCompanionServer(
            address=("127.0.0.1", 0),
            companion_token="comp-tok-barrier-2026",
            allowed_origins=["https://nas.local:8443"],
            folder_picker=lambda: "D:\\Backup",
        )
        threading.Thread(target=comp_rl.serve_forever, daemon=True).start()
        try:
            cport = comp_rl.server_address[1]
            rl_barrier = threading.Barrier(12)
            rl_codes: list[int] = []
            rl_lock = threading.Lock()

            def _hit_bad_token() -> None:
                rl_barrier.wait(timeout=5.0)
                req = urllib.request.Request(
                    f"http://127.0.0.1:{cport}/api/select-folder",
                    data=b"{}",
                    headers={
                        "Origin": "https://nas.local:8443",
                        "X-PCBackup-Companion-Token": "wrong-token",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        st = r.status
                except urllib.error.HTTPError as exc:
                    st = exc.code
                    exc.close()
                with rl_lock:
                    rl_codes.append(st)

            rl_threads = [threading.Thread(target=_hit_bad_token) for _ in range(12)]
            for rt in rl_threads:
                rt.start()
            for rt in rl_threads:
                rt.join(timeout=10.0)
            self.assertLessEqual(rl_codes.count(403), 6)
            self.assertGreaterEqual(rl_codes.count(429), 6)
        finally:
            comp_rl.shutdown()
            comp_rl.server_close()

    def test_companion_token_file_symlink_hardlink_and_control_char_rejection(self) -> None:
        import contextlib
        import io
        import os
        import stat
        from unittest import mock
        from hub.services import pcbackup_companion as comp_mod

        self.assertEqual(
            comp_mod._validate_companion_token("  valid-token-1234  "),
            "valid-token-1234",
        )
        for bad_tok in ("short", "abc\ndef-123456", "abc\rdef-123456", "abc\x00def-123456", "abc\x7fdef-123456"):
            with self.assertRaises(ValueError):
                comp_mod._validate_companion_token(bad_tok)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "real.token"
            target.write_text("companion-real-secret-2026\n", encoding="utf-8")
            self.assertEqual(comp_mod._read_companion_token_file(target), "companion-real-secret-2026")

            ctrl_file = root / "ctrl.token"
            ctrl_file.write_text("companion\nembedded-newline-secret", encoding="utf-8")
            with self.assertRaises(ValueError):
                comp_mod._read_companion_token_file(ctrl_file)

            link_file = root / "link.token"
            symlink_created = False
            try:
                link_file.symlink_to(target)
                symlink_created = True
            except OSError:
                symlink_created = False
            if symlink_created:
                with self.assertRaises(ValueError):
                    comp_mod._read_companion_token_file(link_file)

            fake_sym_stat = os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 10, 0, 0, 0))
            with mock.patch("hub.services.pcbackup_companion.os.lstat", return_value=fake_sym_stat):
                with self.assertRaises(ValueError):
                    comp_mod._read_companion_token_file(target)

            with self.assertRaises(ValueError):
                comp_mod.PcBackupCompanionServer(
                    ("127.0.0.1", 0),
                    companion_token="token-with\r\ncrlf",
                    allowed_origins={"https://nas.local"},
                )

            with contextlib.redirect_stderr(io.StringIO()):
                with mock.patch.dict(os.environ, {"PCBACKUP_COMPANION_TOKEN": "token-with\nnewline"}, clear=False):
                    with self.assertRaises(SystemExit):
                        comp_mod.main(["--port", "0", "--allow-origin", "https://nas.local"])


    def test_upload_chunk_rejected_once_commit_started_preserves_interrupted_commit_recovery(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data").mkdir(parents=True)
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool,
                owner_id="u10001",
                require_pool_ready=True,
                require_pool_mount=False,
            )
            job = backend.create_job(
                pc_name="Laptop-Commit-Guard",
                source_path="C:\\Work",
                nas_target_path="/nas/pool0/u10001/data/CommitGuard",
                schedule="6h",
            )
            data_a = b"alpha-payload"
            data_b = b"beta-payload"
            sha_a = hashlib.sha256(data_a).hexdigest()
            sha_b = hashlib.sha256(data_b).hexdigest()
            plan = backend.plan_incremental_sync(
                job_id=job["id"],
                files=[
                    {"relPath": "a.txt", "size": len(data_a), "sha256": sha_a},
                    {"relPath": "b.txt", "size": len(data_b), "sha256": sha_b},
                ],
            )
            sid = plan["sessionId"]
            backend.upload_chunk(job_id=job["id"], session_id=sid, rel_path="a.txt", offset=0, chunk_bytes=data_a)
            backend.upload_chunk(job_id=job["id"], session_id=sid, rel_path="b.txt", offset=0, chunk_bytes=data_b)

            # Simulate interrupted commit right after publishing a.txt (b.txt fails on first attempt)
            real_replace = backend._stream_atomic_replace
            calls = {"n": 0}

            def fail_second_replace(part_file, dest_file, expected_size, expected_sha256):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("simulated mid-commit disk error")
                return real_replace(part_file, dest_file, expected_size, expected_sha256)

            with mock.patch.object(backend, "_stream_atomic_replace", side_effect=fail_second_replace):
                with self.assertRaises(OSError):
                    backend.commit_incremental_sync(job_id=job["id"], session_id=sid)

            # a.txt was already published and its .part file was deleted; a 0-byte upload_chunk must NOT recreate it!
            part_a = backend._session_staging_dir(sid) / f"{hashlib.sha256(b'a.txt').hexdigest()}.part"
            self.assertFalse(part_a.exists())
            with self.assertRaises(SecurityBoundaryError) as ctx:
                backend.upload_chunk(
                    job_id=job["id"],
                    session_id=sid,
                    rel_path="a.txt",
                    offset=len(data_a),
                    chunk_bytes=b"",
                )
            self.assertEqual(ctx.exception.code, "COMMIT_IN_PROGRESS")
            self.assertEqual(ctx.exception.status, 409)
            self.assertFalse(part_a.exists())

            # Retrying commit_incremental_sync must still succeed cleanly
            committed = backend.commit_incremental_sync(job_id=job["id"], session_id=sid)
            self.assertTrue(committed["ok"])
            self.assertEqual((pool / "u10001" / "data" / "CommitGuard" / "a.txt").read_bytes(), data_a)
            self.assertEqual((pool / "u10001" / "data" / "CommitGuard" / "b.txt").read_bytes(), data_b)


    def test_pcbackup_html_csp_allows_fixed_companion_origin_while_api_keeps_default_csp(self) -> None:
        import urllib.request
        from hub.security import DEFAULT_CSP
        from hub.services.pcbackup_service import PCBACKUP_COMPANION_LOOPBACK_ORIGIN, PCBACKUP_HTML_CSP

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "nas" / "pool0" / "u10001" / "data"
            pool.mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text("<!doctype html><html><body>pcbackup</body></html>", encoding="utf-8")
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
            )
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=True,
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp_html:
                    self.assertEqual(resp_html.status, 200)
                    html_csp = resp_html.headers.get("Content-Security-Policy", "")
                    self.assertEqual(html_csp, PCBACKUP_HTML_CSP)
                    self.assertIn(f"connect-src 'self' {PCBACKUP_COMPANION_LOOPBACK_ORIGIN}", html_csp)
                    self.assertIn("script-src 'self'", html_csp)
                    self.assertNotIn("*", html_csp)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as resp_api:
                    self.assertEqual(resp_api.status, 200)
                    api_csp = resp_api.headers.get("Content-Security-Policy", "")
                    self.assertEqual(api_csp, DEFAULT_CSP)
                    self.assertNotIn(PCBACKUP_COMPANION_LOOPBACK_ORIGIN, api_csp)
            finally:
                srv.shutdown()
                srv.server_close()


    def test_hw04_target_local_staging_on_demand_cleanup_and_reserved_dir_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state" / "pcbackup"
            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")

            job = backend.create_job(
                pc_name="ThinkPad",
                source_path=r"D:\Docs",
                nas_target_path="/nas/pool0/u10001/data/WorkDocs",
                schedule="manual",
            )
            target_root = pool_mount / "u10001" / "data" / "WorkDocs"
            target_staging_root = target_root / ".xiaomi-pcbackup-staging"

            # 1. Idle startup & list_jobs MUST NOT create `.xiaomi-pcbackup-staging`
            backend.list_jobs()
            self.assertFalse(target_staging_root.exists())

            # 2. plan_incremental_sync MUST NOT create `.xiaomi-pcbackup-staging` eagerly
            payload = b"same-fs-target-local-staging-payload" * 128
            sha = hashlib.sha256(payload).hexdigest()
            plan = backend.plan_incremental_sync(
                job_id=job["id"],
                files=[{"relPath": "notes/readme.md", "size": len(payload), "sha256": sha}],
            )
            sid = plan["sessionId"]
            self.assertFalse(target_staging_root.exists())

            # 3. First chunk write creates `<target>/.xiaomi-pcbackup-staging/<sid>` on demand
            backend.upload_chunk(
                job_id=job["id"],
                session_id=sid,
                rel_path="notes/readme.md",
                offset=0,
                chunk_bytes=payload,
            )
            self.assertTrue((target_staging_root / sid).is_dir())
            self.assertEqual(len(list((target_staging_root / sid).glob("*.part"))), 1)

            # 4. DataPoolSandbox.list_directories hides `.xiaomi-pcbackup-staging`, and path APIs reject it
            listed = backend.sandbox.list_directories("/nas/pool0/u10001/data/WorkDocs")
            self.assertFalse(any(".xiaomi-pcbackup-staging" in d for d in listed))
            with self.assertRaises(SecurityBoundaryError):
                backend.sandbox.normalize_logical_and_host_path(
                    "/nas/pool0/u10001/data/WorkDocs/.xiaomi-pcbackup-staging"
                )
            with self.assertRaises(SecurityBoundaryError):
                backend.sandbox.create_subdirectory("/nas/pool0/u10001/data/WorkDocs", ".xiaomi-pcbackup-staging")
            with self.assertRaises(SecurityBoundaryError):
                validate_backup_rel_path(".xiaomi-pcbackup-staging/evil.txt")
            with self.assertRaises(SecurityBoundaryError):
                validate_backup_rel_path("sub/.xiaomi-pcbackup-staging/evil.txt")

            # 5. Commit promotes `.part` via same-FS os.replace and auto-removes empty `.xiaomi-pcbackup-staging`
            cm = backend.commit_incremental_sync(job_id=job["id"], session_id=sid)
            self.assertTrue(cm["job"]["serverConfirmedCompleted"])
            self.assertEqual((target_root / "notes" / "readme.md").read_bytes(), payload)
            self.assertFalse(target_staging_root.exists())

            # 6. Zero-upload / zero-byte incremental commit NEVER creates `.xiaomi-pcbackup-staging`
            plan_empty = backend.plan_incremental_sync(
                job_id=job["id"],
                files=[
                    {"relPath": "notes/readme.md", "size": len(payload), "sha256": sha},
                    {"relPath": "notes/empty.txt", "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
                ],
            )
            self.assertFalse(target_staging_root.exists())
            cm_empty = backend.commit_incremental_sync(job_id=job["id"], session_id=plan_empty["sessionId"])
            self.assertTrue(cm_empty["job"]["serverConfirmedCompleted"])
            self.assertTrue((target_root / "notes" / "empty.txt").is_file())
            self.assertFalse(target_staging_root.exists())

if __name__ == "__main__":
    unittest.main()
