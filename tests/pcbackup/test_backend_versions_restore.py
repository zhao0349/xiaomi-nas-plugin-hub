"""Historical version archiving, retention policies, web restore HTTP, and alternating restore ordering tests."""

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


class PcBackupVersionsRestoreTest(PcBackupBackendTestCase):
    def test_version_archiving_retention_pruning_and_web_restore_http(self) -> None:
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
            clock_now = [1_700_000_000.0]
            backend = PcBackupBackend(
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: clock_now[0],
            )
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                lan_tls_cert_sha256="a" * 64,
                lan_tls_port=18443,
            )
            start_test_server(srv)
            try:
                base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1])
                pair = _http_post_json(
                    f"{base}/api/companion/pairings",
                    {"nasUrl": "https://127.0.0.1:18443", "label": "Ver-WS"},
                    post_h,
                )[1]
                b64 = pair["pairingBundle"].split(":", 1)[1]
                b64 += "=" * (-len(b64) % 4)
                bundle = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
                ex = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {
                        "pairCode": bundle["pairCode"],
                        "deviceName": "Ver-WS",
                        "clientVersion": "0.2.0",
                        "protocolVersion": 1,
                        "authorizedSources": [
                            {"sourceId": "src-v", "displayName": "Docs", "displayPath": r"D:\Docs", "available": True}
                        ],
                    },
                    {},
                )[1]
                comp_h = {"Authorization": f"Bearer {ex['deviceToken']}"}

                # Create job with count=2 retention policy
                st_job, job_res = _http_post_json(
                    f"{base}/api/jobs",
                    {
                        "deviceId": ex["deviceId"],
                        "sourceId": "src-v",
                        "nasTargetPath": "/nas/pool0/u10001/data/VersionedDocs",
                        "schedule": "6h",
                        "retentionPolicy": {"mode": "count", "maxVersions": 2},
                    },
                    post_h,
                )
                self.assertEqual((st_job, job_res["ok"]), (200, True))
                jid = job_res["job"]["id"]
                self.assertEqual(job_res["job"]["retentionPolicy"]["mode"], "count")
                self.assertEqual(job_res["job"]["retentionPolicy"]["maxVersions"], 2)
                self.assertEqual(job_res["job"]["versionArchiveCount"], 0)

                def _sync(files_map: dict[str, bytes]) -> dict[str, Any]:
                    manifest = [
                        {"relPath": rp, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                        for rp, data in files_map.items()
                    ]
                    _, plan = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid, "files": manifest}, comp_h)
                    sid = plan["sessionId"]
                    for rp in plan["uploadPaths"]:
                        data = files_map[rp]
                        _http_post_json(
                            f"{base}/api/jobs/chunk",
                            {
                                "jobId": jid,
                                "sessionId": sid,
                                "relPath": rp,
                                "offset": 0,
                                "dataBase64": base64.b64encode(data).decode("ascii"),
                            },
                            comp_h,
                        )
                    st_c, cm = _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid, "sessionId": sid}, comp_h)
                    self.assertEqual((st_c, cm["ok"]), (200, True))
                    return cm

                # Gen 1: initial upload of notes/spec.txt and drafts/temp.txt
                _sync({"notes/spec.txt": b"spec-v1", "drafts/temp.txt": b"temp-v1"})
                # Gen 2: modify spec.txt -> spec-v1 archived
                clock_now[0] += 3600
                _sync({"notes/spec.txt": b"spec-v2", "drafts/temp.txt": b"temp-v1"})
                # Gen 3: modify spec.txt -> spec-v2 archived; delete drafts/temp.txt -> temp-v1 archived
                clock_now[0] += 3600
                _sync({"notes/spec.txt": b"spec-v3"})
                # Gen 4: modify spec.txt -> spec-v3 archived; count=2 prunes spec-v1!
                clock_now[0] += 3600
                cm4 = _sync({"notes/spec.txt": b"spec-v4"})

                dest = pool_mount / "u10001" / "data" / "VersionedDocs"
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v4")
                self.assertFalse((dest / "drafts/temp.txt").exists())
                # Hidden archive dir must contain only retained blobs (2 for spec.txt + 1 for deleted temp.txt = 3)
                self.assertEqual(cm4["job"]["versionArchiveCount"], 3)
                self.assertEqual(cm4["job"]["versionArchiveBytes"], len(b"spec-v3") + len(b"spec-v2") + len(b"temp-v1"))
                ver_blobs = list((dest / ".xiaomi-pcbackup-versions").rglob("*.ver"))
                self.assertEqual(len(ver_blobs), 3)

                # Browse root -> hidden dirs excluded
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}", headers=get_h), timeout=5
                ) as resp:
                    browse_root = json.loads(resp.read().decode("utf-8"))
                self.assertNotIn(".xiaomi-pcbackup-versions", [e["name"] for e in browse_root["entries"]])
                self.assertNotIn(".xiaomi-pcbackup-staging", [e["name"] for e in browse_root["entries"]])
                self.assertIn("notes", [e["name"] for e in browse_root["entries"]])

                # Browse drafts/ without includeDeleted -> deleted temp.txt is hidden
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}&path=drafts", headers=get_h), timeout=5
                ) as resp:
                    browse_drafts_active = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(browse_drafts_active["entries"], [])

                # Browse drafts/ with includeDeleted=1 -> deleted temp.txt appears with deleted=True
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/browse?jobId={jid}&path=drafts&includeDeleted=1", headers=get_h),
                    timeout=5,
                ) as resp:
                    browse_drafts_del = json.loads(resp.read().decode("utf-8"))
                self.assertEqual([(e["name"], e["deleted"], e["versionCount"]) for e in browse_drafts_del["entries"]], [("temp.txt", True, 1)])

                # List versions for notes/spec.txt -> latest 2 archived (v3, v2), v1 pruned
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/versions?jobId={jid}&relPath=notes/spec.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    vers_spec = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(vers_spec["current"]["size"], len(b"spec-v4"))
                self.assertEqual(len(vers_spec["versions"]), 2)
                v3_id = vers_spec["versions"][0]["versionId"]
                v2_id = vers_spec["versions"][1]["versionId"]

                # Download current file and historical version
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/download?jobId={jid}&relPath=notes/spec.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.read(), b"spec-v4")
                    self.assertIn("attachment", resp.headers["Content-Disposition"])
                    self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
                with _NO_PROXY_OPEN(
                    urllib.request.Request(
                        f"{base}/api/jobs/download?jobId={jid}&relPath=notes/spec.txt&versionId={v2_id}",
                        headers=get_h,
                    ),
                    timeout=5,
                ) as resp:
                    self.assertEqual(resp.read(), b"spec-v2")

                # Restore v2 to custom NAS folder
                custom_dir = pool_mount / "u10001" / "data" / "RestoredOut"
                custom_dir.mkdir(parents=True, exist_ok=True)
                st_rc, rc_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {
                        "jobId": jid,
                        "relPath": "notes/spec.txt",
                        "versionId": v2_id,
                        "targetMode": "custom",
                        "targetDir": "/nas/pool0/u10001/data/RestoredOut",
                    },
                    post_h,
                )
                self.assertEqual((st_rc, rc_doc["ok"]), (200, True))
                self.assertEqual((custom_dir / "spec.txt").read_bytes(), b"spec-v2")
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v4")

                # Restore v3 to original path -> active file becomes v3, previous v4 archived as pre_restore
                st_ro, ro_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {"jobId": jid, "relPath": "notes/spec.txt", "versionId": v3_id, "targetMode": "original"},
                    post_h,
                )
                self.assertEqual((st_ro, ro_doc["ok"]), (200, True))
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v3")

                # Restore deleted drafts/temp.txt to original path
                with _NO_PROXY_OPEN(
                    urllib.request.Request(f"{base}/api/jobs/versions?jobId={jid}&relPath=drafts/temp.txt", headers=get_h),
                    timeout=5,
                ) as resp:
                    vers_del = json.loads(resp.read().decode("utf-8"))
                self.assertFalse(vers_del["current"]["exists"])
                self.assertEqual(vers_del["versions"][0]["reason"], "deleted")
                st_rd, rd_doc = _http_post_json(
                    f"{base}/api/jobs/restore",
                    {
                        "jobId": jid,
                        "relPath": "drafts/temp.txt",
                        "versionId": vers_del["versions"][0]["versionId"],
                        "targetMode": "original",
                    },
                    post_h,
                )
                self.assertEqual((st_rd, rd_doc["ok"]), (200, True))
                self.assertEqual((dest / "drafts/temp.txt").read_bytes(), b"temp-v1")

                # Update retention to days=1 and advance clock by 2 days -> prunes all old archived versions
                clock_now[0] += 86400 * 2
                st_ret, ret_doc = _http_post_json(
                    f"{base}/api/jobs/retention",
                    {"jobId": jid, "retentionPolicy": {"mode": "days", "retentionDays": 1}},
                    post_h,
                )
                self.assertEqual((st_ret, ret_doc["ok"]), (200, True))
                self.assertEqual(ret_doc["job"]["retentionPolicy"]["mode"], "days")
                self.assertEqual(ret_doc["job"]["versionArchiveCount"], 0)
                self.assertEqual(ret_doc["job"]["versionArchiveBytes"], 0)
                # Active mirror remains intact after pruning
                self.assertEqual((dest / "notes/spec.txt").read_bytes(), b"spec-v3")
                self.assertEqual((dest / "drafts/temp.txt").read_bytes(), b"temp-v1")

                # Invalid retention policy rejected with 400
                st_bad_ret, bad_ret = _http_post_json(
                    f"{base}/api/jobs/retention",
                    {"jobId": jid, "retentionPolicy": {"mode": "count", "maxVersions": 0}},
                    post_h,
                )
                self.assertEqual((st_bad_ret, bad_ret["errorCode"]), (400, "INVALID_RETENTION_POLICY"))

                # Security guardrail: companion bearer token MUST get 403 on all new admin routes
                for method, ep, payload in (
                    ("GET", f"/api/jobs/browse?jobId={jid}", None),
                    ("GET", f"/api/jobs/versions?jobId={jid}&relPath=notes/spec.txt", None),
                    ("GET", f"/api/jobs/download?jobId={jid}&relPath=notes/spec.txt", None),
                    ("POST", "/api/jobs/retention", {"jobId": jid, "retentionPolicy": {"mode": "off"}}),
                    ("POST", "/api/jobs/restore", {"jobId": jid, "relPath": "notes/spec.txt", "targetMode": "original"}),
                ):
                    if method == "POST":
                        st_f, doc_f = _http_post_json(f"{base}{ep}", payload or {}, comp_h)
                        self.assertEqual((st_f, doc_f["errorCode"]), (403, "COMPANION_ROUTE_FORBIDDEN"))
                    else:
                        req_f = urllib.request.Request(f"{base}{ep}", headers=comp_h)
                        with self.assertRaises(urllib.error.HTTPError) as ctx_f:
                            _NO_PROXY_OPEN(req_f, timeout=5)
                        try:
                            self.assertEqual(ctx_f.exception.code, 403)
                            self.assertEqual(json.loads(ctx_f.exception.read().decode("utf-8"))["errorCode"], "COMPANION_ROUTE_FORBIDDEN")
                        finally:
                            ctx_f.exception.close()

                # Path traversal & reserved dir rejection on browse/download
                for bad_ep in (
                    f"/api/jobs/browse?jobId={jid}&path=../other",
                    f"/api/jobs/browse?jobId={jid}&path=.xiaomi-pcbackup-versions",
                    f"/api/jobs/download?jobId={jid}&relPath=.xiaomi-pcbackup-versions/x.ver",
                ):
                    req_b = urllib.request.Request(f"{base}{bad_ep}", headers=get_h)
                    with self.assertRaises(urllib.error.HTTPError) as ctx_b:
                        _NO_PROXY_OPEN(req_b, timeout=5)
                    try:
                        self.assertIn(ctx_b.exception.code, (400, 403))
                    finally:
                        ctx_b.exception.close()

                # Symlink rejection on download
                secret = root / "outside-secret.txt"
                secret.write_text("top-secret", encoding="utf-8")
                os.symlink(secret, dest / "leak.txt")
                req_sym = urllib.request.Request(f"{base}/api/jobs/download?jobId={jid}&relPath=leak.txt", headers=get_h)
                with self.assertRaises(urllib.error.HTTPError) as ctx_sym:
                    _NO_PROXY_OPEN(req_sym, timeout=5)
                try:
                    self.assertIn(ctx_sym.exception.code, (400, 403))
                finally:
                    ctx_sym.exception.close()
            finally:
                srv.shutdown()
                srv.server_close()

    def test_legacy_job_without_retention_policy_defaults_off_and_preserves_del(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            j = b1.create_job(pc_name="Legacy", source_path=r"D:\Legacy", nas_target_path="/nas/pool0/u10001/data/Legacy")
            # Simulate pre-upgrade persisted pcbackup-jobs.json without retentionPolicy field
            jobs_file = state_dir / "pcbackup-jobs.json"
            raw_jobs = json.loads(jobs_file.read_text(encoding="utf-8"))
            raw_jobs["jobs"][0].pop("retentionPolicy", None)
            jobs_file.write_text(json.dumps(raw_jobs), encoding="utf-8")

            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            loaded = b2.list_jobs()[0]
            self.assertEqual(loaded["retentionPolicy"]["mode"], "off")
            self.assertEqual(loaded["versionArchiveCount"], 0)

    def test_restore_in_place_with_max_versions_one_preserves_source_and_uses_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="MaxOne",
                source_path=r"D:\MaxOne",
                nas_target_path="/nas/pool0/u10001/data/MaxOne",
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "MaxOne"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            _sync_batch("notes.txt", b"version-A")
            _sync_batch("notes.txt", b"version-B")

            vers_before = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_before["versions"]), 1)
            vid_a = vers_before["versions"][0]["versionId"]
            self.assertEqual(vers_before["versions"][0]["sha256"], hashlib.sha256(b"version-A").hexdigest())

            # 1) Simulated failure during publish must NOT lose source version A or leave orphan pre_restore blob
            orig_replace = b._stream_atomic_replace

            def _fail_replace(*args: Any, **kwargs: Any) -> None:
                raise OSError("simulated publish failure")

            b._stream_atomic_replace = _fail_replace  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b.restore_file_version(
                        job_id=jid,
                        rel_path="notes.txt",
                        version_id=vid_a,
                        target_mode="original",
                    )
            finally:
                b._stream_atomic_replace = orig_replace  # type: ignore[method-assign]

            vers_after_fail = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_after_fail["versions"]), 1)
            self.assertEqual(vers_after_fail["versions"][0]["versionId"], vid_a)
            self.assertTrue(vers_after_fail["versions"][0]["available"])
            ver_blobs_after_fail = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_after_fail), 1)
            self.assertEqual((host_root / "notes.txt").read_bytes(), b"version-B")

            # 2) Real in-place restore succeeds, archives B as pre_restore, prunes old A.ver AFTER publish,
            #    and persists manifest via delta journal (not full snapshot bypass)
            delta_path = b._manifest_delta_file(jid)
            delta_before = delta_path.stat().st_size if delta_path.exists() else 0
            res = b.restore_file_version(
                job_id=jid,
                rel_path="notes.txt",
                version_id=vid_a,
                target_mode="original",
            )
            self.assertTrue(res["ok"])
            self.assertEqual((host_root / "notes.txt").read_bytes(), b"version-A")
            self.assertEqual(res["job"]["versionArchiveCount"], 1)
            self.assertGreater(delta_path.stat().st_size, delta_before)

            vers_after = b.list_file_versions(job_id=jid, rel_path="notes.txt")
            self.assertEqual(len(vers_after["versions"]), 1)
            self.assertEqual(vers_after["versions"][0]["reason"], "pre_restore")
            self.assertEqual(vers_after["versions"][0]["sha256"], hashlib.sha256(b"version-B").hexdigest())
            self.assertTrue(vers_after["versions"][0]["available"])

    def test_archive_records_actual_content_when_nas_file_modified_externally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="DriftPC",
                source_path=r"D:\Drift",
                nas_target_path="/nas/pool0/u10001/data/Drift",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Drift"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            # Initial backup writes "111"
            _sync_batch("doc.txt", b"111")
            # User edits the file directly on NAS to "NAS"
            (host_root / "doc.txt").write_bytes(b"NAS")
            # PC commits "222"
            _sync_batch("doc.txt", b"222")

            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], hashlib.sha256(b"NAS").hexdigest())
            self.assertEqual(vers[0]["size"], 3)

            # Restoring the archived NAS-edited version succeeds without 409 CHECKSUM_MISMATCH
            restored = b.restore_file_version(
                job_id=jid,
                rel_path="doc.txt",
                version_id=vers[0]["versionId"],
                target_mode="original",
            )
            self.assertTrue(restored["ok"])
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"NAS")

    def test_delete_job_unbinds_only_and_off_retention_preserves_history(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b.create_job(
                pc_name="LifePC",
                source_path=r"D:\Life",
                nas_target_path="/nas/pool0/u10001/data/Life",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Life"

            def _sync_batch(rel: str, data: bytes) -> None:
                sha = hashlib.sha256(data).hexdigest()
                plan = b.plan_incremental_sync(
                    job_id=jid,
                    files=[{"relPath": rel, "size": len(data), "sha256": sha}],
                    mode="batch",
                )
                sid = plan["sessionId"]
                if rel in plan["uploadPaths"]:
                    b.upload_chunk(
                        job_id=jid,
                        session_id=sid,
                        rel_path=rel,
                        offset=0,
                        chunk_bytes=data,
                        file_sha256=sha,
                    )
                b.commit_incremental_sync(job_id=jid, session_id=sid)

            _sync_batch("sub/report.txt", b"v1-data")
            _sync_batch("sub/report.txt", b"v2-data")

            # Turning retention OFF must NOT purge existing archived versions
            upd = b.update_job_retention(job_id=jid, retention_policy={"mode": "off"})
            self.assertEqual(upd["prunedCount"], 0)
            self.assertEqual(upd["job"]["versionArchiveCount"], 1)
            # Subsequent commit while OFF does not archive new versions, but preserves existing history
            _sync_batch("sub/report.txt", b"v3-data")
            vers = b.list_file_versions(job_id=jid, rel_path="sub/report.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], hashlib.sha256(b"v1-data").hexdigest())

            # Deleting job only unbinds it; preserves active files, .ver blobs, readable index.json, and versions file
            versions_state_file = b._versions_file(jid)
            nas_index_file = host_root / ".xiaomi-pcbackup-versions" / "index.json"
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())

            b.mutate_job(job_id=jid, action="delete")
            self.assertEqual(b.list_jobs(), [])
            self.assertEqual((host_root / "sub" / "report.txt").read_bytes(), b"v3-data")
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())
            readable_idx = json.loads(nas_index_file.read_text(encoding="utf-8"))
            self.assertIn("sub/report.txt", readable_idx["files"])
            blob_name = readable_idx["files"]["sub/report.txt"][0]["blobName"]
            self.assertEqual((host_root / ".xiaomi-pcbackup-versions" / blob_name).read_bytes(), b"v1-data")

            # Restarting backend must NOT delete preserved versions mapping file
            PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            self.assertTrue(versions_state_file.is_file())
            self.assertTrue(nas_index_file.is_file())

    def test_batch_commit_interrupted_after_publish_recovers_archived_version_on_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            b1 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            jid = b1.create_job(
                pc_name="CrashPC",
                source_path=r"D:\Crash",
                nas_target_path="/nas/pool0/u10001/data/Crash",
                retention_policy={"mode": "count", "maxVersions": 5},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "Crash"

            # Commit initial file A
            sha_a = hashlib.sha256(b"payload-A").hexdigest()
            p1 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "item.bin", "size": len(b"payload-A"), "sha256": sha_a}],
                mode="batch",
            )
            b1.upload_chunk(
                job_id=jid,
                session_id=p1["sessionId"],
                rel_path="item.bin",
                offset=0,
                chunk_bytes=b"payload-A",
                file_sha256=sha_a,
            )
            b1.commit_incremental_sync(job_id=jid, session_id=p1["sessionId"])

            # Plan & upload B, then simulate crash between NAS publish and metadata confirmation
            sha_b = hashlib.sha256(b"payload-B").hexdigest()
            p2 = b1.plan_incremental_sync(
                job_id=jid,
                files=[{"relPath": "item.bin", "size": len(b"payload-B"), "sha256": sha_b}],
                mode="batch",
            )
            sid2 = p2["sessionId"]
            b1.upload_chunk(
                job_id=jid,
                session_id=sid2,
                rel_path="item.bin",
                offset=0,
                chunk_bytes=b"payload-B",
                file_sha256=sha_b,
            )

            orig_persist_manifest = b1._persist_commit_manifest

            def _crash_after_publish(*args: Any, **kwargs: Any) -> None:
                raise OSError("simulated interruption between publish and metadata confirmation")

            b1._persist_commit_manifest = _crash_after_publish  # type: ignore[method-assign]
            try:
                with self.assertRaises(OSError):
                    b1.commit_incremental_sync(job_id=jid, session_id=sid2)
            finally:
                b1._persist_commit_manifest = orig_persist_manifest  # type: ignore[method-assign]

            # File B is already published on NAS and A.ver is on disk
            self.assertEqual((host_root / "item.bin").read_bytes(), b"payload-B")
            ver_blobs_before = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_before), 1)

            # Restart backend from disk and retry the SAME session
            b2 = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            commit_res = b2.commit_incremental_sync(job_id=jid, session_id=sid2)
            self.assertTrue(commit_res["ok"])
            self.assertEqual(commit_res["job"]["versionArchiveCount"], 1)
            self.assertEqual(commit_res["job"]["versionArchiveBytes"], len(b"payload-A"))

            vers = b2.list_file_versions(job_id=jid, rel_path="item.bin")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)
            self.assertTrue(vers[0]["available"])
            # Must NOT duplicate the .ver blob
            ver_blobs_after = list((host_root / ".xiaomi-pcbackup-versions").glob("*.ver"))
            self.assertEqual(len(ver_blobs_after), 1)
            self.assertEqual(ver_blobs_after[0].name, ver_blobs_before[0].name)

            # And restoring A works cleanly
            rest = b2.restore_file_version(
                job_id=jid,
                rel_path="item.bin",
                version_id=vers[0]["versionId"],
                target_mode="original",
            )
            self.assertTrue(rest["ok"])
            self.assertEqual((host_root / "item.bin").read_bytes(), b"payload-A")

    def test_same_second_alternating_restores_with_max_versions_one_keep_latest_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            frozen_clock = lambda: 1700000000.0
            b = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=frozen_clock,
            )
            jid = b.create_job(
                pc_name="SameSecPC",
                source_path=r"D:\SameSec",
                nas_target_path="/nas/pool0/u10001/data/SameSec",
                retention_policy={"mode": "count", "maxVersions": 1},
            )["id"]
            host_root = pool_mount / "u10001" / "data" / "SameSec"

            def _sync(data: bytes) -> None:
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

            sha_a = hashlib.sha256(b"content-A").hexdigest()
            sha_b = hashlib.sha256(b"content-B").hexdigest()
            _sync(b"content-A")
            _sync(b"content-B")

            # Same-second alternating restores: A -> B -> A -> (restart) -> B
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)

            # 1. Restore A: current becomes A, sole history must be B
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-A")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_b)

            # 2. Restore B in the exact same second: current becomes B, sole history must be A (not B!)
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-B")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_a)

            # 3. Restore A again in the exact same second: current becomes A, sole history must be B
            b.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-A")
            vers = b.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers), 1)
            self.assertEqual(vers[0]["sha256"], sha_b)

            # 4. Restart backend with the same frozen clock and restore B: current B, sole history A
            b2 = PcBackupBackend(
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=frozen_clock,
            )
            vers2 = b2.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers2), 1)
            self.assertEqual(vers2[0]["sha256"], sha_b)
            b2.restore_file_version(job_id=jid, rel_path="doc.txt", version_id=vers2[0]["versionId"], target_mode="original")
            self.assertEqual((host_root / "doc.txt").read_bytes(), b"content-B")
            vers_after = b2.list_file_versions(job_id=jid, rel_path="doc.txt")["versions"]
            self.assertEqual(len(vers_after), 1)
            self.assertEqual(vers_after[0]["sha256"], sha_a)

if __name__ == "__main__":
    unittest.main()
