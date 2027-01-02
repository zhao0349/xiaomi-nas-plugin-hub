"""Companion pairing, scoped routes, revocation, rate limits, release manifest resolution, and allowlist parity tests."""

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


class PcBackupPairingHttpTest(PcBackupBackendTestCase):
    def test_companion_pairing_scoped_routes_revocation_and_rate_limits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            now_box = [1_700_000_000.0]
            backend = PcBackupBackend(
                state_dir=root / "st",
                pool_mount=pool_mount,
                owner_id="u10001",
                wall_clock=lambda: now_box[0],
            )
            cert_fp = hashlib.sha256(b"dummy-der-cert").hexdigest()
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                lan_tls_cert_sha256=cert_fp,
                lan_tls_port=18443,
            )
            start_test_server(srv)
            try:
                base, get_hdrs, post_hdrs = _bootstrap_http_tokens(srv.server_address[1])

                # 1. Pairing TTL, single-use replay rejection, hashed persistence
                p_exp = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "Exp"}, post_hdrs)[1]
                exp_code = json.loads(base64.urlsafe_b64decode(p_exp["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                now_box[0] += 601.0
                st_e, d_e = _http_post_json(f"{base}/api/companion/exchange", {"pairCode": exp_code, "deviceName": "PC-E", "protocolVersion": 1}, {})
                self.assertEqual((st_e, d_e["errorCode"]), (401, "PAIRING_CODE_EXPIRED"))

                p_a = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "PCA"}, post_hdrs)[1]
                code_a = json.loads(base64.urlsafe_b64decode(p_a["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                st_ea, doc_a = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {"pairCode": code_a, "deviceName": "PC-Alpha", "protocolVersion": 1, "authorizedSources": [{"sourceId": "src-alpha", "displayName": "Docs", "displayPath": r"D:\Docs"}]},
                    {},
                )
                self.assertEqual(st_ea, 200)
                st_rep, rep_doc = _http_post_json(f"{base}/api/companion/exchange", {"pairCode": code_a, "deviceName": "PC-Replay", "protocolVersion": 1}, {})
                self.assertEqual((st_rep, rep_doc["errorCode"]), (401, "PAIRING_CODE_USED"))

                # Ensure raw secrets are NEVER persisted to state JSON
                raw_state = (root / "st" / "pcbackup-jobs.json").read_text(encoding="utf-8")
                self.assertNotIn(code_a, raw_state)
                self.assertNotIn(doc_a["deviceToken"], raw_state)

                # Pair second device B
                p_b = _http_post_json(f"{base}/api/companion/pairings", {"nasUrl": "https://192.168.1.50:18443", "label": "PCB"}, post_hdrs)[1]
                code_b = json.loads(base64.urlsafe_b64decode(p_b["pairingBundle"].split(":", 1)[1] + "==="))["pairCode"]
                _, doc_b = _http_post_json(
                    f"{base}/api/companion/exchange",
                    {"pairCode": code_b, "deviceName": "PC-Beta", "protocolVersion": 1, "authorizedSources": [{"sourceId": "src-beta", "displayName": "Pics", "displayPath": r"E:\Pics"}]},
                    {},
                )

                tok_a = {"Authorization": f"Bearer {doc_a['deviceToken']}"}
                tok_b = {"Authorization": f"Bearer {doc_b['deviceToken']}"}

                # Unknown/unpaired sourceId or arbitrary path rejected on admin POST /api/jobs
                st_bad_src, _ = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-unknown", "nasTargetPath": "/nas/pool0/u10001/data/Bad"}, post_hdrs)
                self.assertEqual(st_bad_src, 400)
                st_bare, _ = _http_post_json(f"{base}/api/jobs", {"nasTargetPath": "/nas/pool0/u10001/data/Bad"}, post_hdrs)
                self.assertEqual(st_bare, 400)
                st_nul_job, d_nul_job = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/NUL"}, post_hdrs)
                self.assertEqual((st_nul_job, d_nul_job["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                (pool_mount / "u10001/data/ExistingFolder").mkdir(parents=True, exist_ok=True)
                st_case_job, d_case_job = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/existingfolder"}, post_hdrs)
                self.assertEqual((st_case_job, d_case_job["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))

                job_a = _http_post_json(f"{base}/api/jobs", {"deviceId": doc_a["deviceId"], "sourceId": "src-alpha", "nasTargetPath": "/nas/pool0/u10001/data/AlphaDest"}, post_hdrs)[1]["job"]
                jid_a = job_a["id"]

                # Companion bearer blocked on non-allowlisted admin/browser routes
                for forbidden_path in ("/api/companion/pairings", "/api/companion/devices/revoke", "/api/jobs", "/api/jobs/action", "/api/directories/mkdir"):
                    st_f, df = _http_post_json(f"{base}{forbidden_path}", {}, tok_a)
                    self.assertEqual((st_f, df["errorCode"]), (403, "COMPANION_ROUTE_FORBIDDEN"))
                for forbidden_get in ("/api/status", "/api/jobs", "/api/jobs?mode=light", "/api/companion/devices", "/api/directories"):
                    try:
                        _NO_PROXY_OPEN(urllib.request.Request(f"{base}{forbidden_get}", headers=tok_a), timeout=5)
                        self.fail(f"Expected 403 for {forbidden_get}")
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 403)
                        exc.close()

                # Admin GET /api/jobs supports ?mode=light without disk scan while preserving full 7-field contract
                with mock.patch.object(
                    backend.sandbox,
                    "list_directories",
                    side_effect=AssertionError("unexpected disk scan"),
                ):
                    with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/jobs?mode=light", headers=get_hdrs), timeout=5) as resp_light:
                        self.assertEqual(resp_light.status, 200)
                        light_doc = json.loads(resp_light.read().decode("utf-8"))
                self.assertEqual(set(light_doc.keys()), {"ok", "jobs", "devices"})
                self.assertEqual((light_doc["ok"], light_doc["jobs"][0]["id"]), (True, jid_a))
                self.assertTrue(any(d["deviceId"] == doc_a["deviceId"] for d in light_doc["devices"]))

                for full_url in (f"{base}/api/jobs", f"{base}/api/jobs?mode=full"):
                    with _NO_PROXY_OPEN(urllib.request.Request(full_url, headers=get_hdrs), timeout=5) as resp_full:
                        self.assertEqual(resp_full.status, 200)
                        full_doc = json.loads(resp_full.read().decode("utf-8"))
                    self.assertTrue(
                        {"ok", "poolReady", "jobs", "devices", "directories", "lanTlsCertSha256", "lanTlsPort", "companionRelease"}.issubset(
                            full_doc.keys()
                        )
                    )

                for bad_url in (f"{base}/api/jobs?mode=bad", f"{base}/api/jobs?mode=light&mode=full"):
                    try:
                        _NO_PROXY_OPEN(urllib.request.Request(bad_url, headers=get_hdrs), timeout=5)
                        self.fail(f"Expected 400 for {bad_url}")
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 400)
                        bad_doc = json.loads(exc.read().decode("utf-8"))
                        self.assertEqual(bad_doc["errorCode"], "INVALID_MODE")
                        exc.close()

                # Browser Origin rejected on companion route
                st_orig, d_orig = _http_post_json(f"{base}/api/companion/heartbeat", {}, {**tok_a, "Origin": "https://evil.example"})
                self.assertEqual((st_orig, d_orig["errorCode"]), (403, "BROWSER_ORIGIN_FORBIDDEN"))

                # Cross-device ownership strictly blocked (device B cannot access device A's job)
                st_cross, d_cross = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid_a, "files": [], "mode": "batch"}, tok_b)
                self.assertEqual((st_cross, d_cross["errorCode"]), (403, "DEVICE_JOB_FORBIDDEN"))

                # Valid chunk bursts never throttled, while invalid bearer attempts hit 429 cleanly
                payload = b"hello-chunk"
                sha = hashlib.sha256(payload).hexdigest()
                _, pl_a = _http_post_json(f"{base}/api/jobs/plan", {"jobId": jid_a, "files": [{"relPath": "k.txt", "size": len(payload), "sha256": sha}], "mode": "batch"}, tok_a)
                sid_a = pl_a["sessionId"]
                _http_post_json(f"{base}/api/jobs/chunk", {"jobId": jid_a, "sessionId": sid_a, "relPath": "k.txt", "offset": 0, "dataBase64": base64.b64encode(payload).decode("ascii"), "chunkSha256": sha, "fileSha256": sha}, tok_a)
                _http_post_json(f"{base}/api/jobs/commit", {"jobId": jid_a, "sessionId": sid_a}, tok_a)
                self.assertEqual((pool_mount / "u10001/data/AlphaDest/k.txt").read_bytes(), payload)

                # Invalid auth limiter isolates invalid guesses without blocking valid device token
                for _ in range(13):
                    st_inv, _ = _http_post_json(f"{base}/api/companion/heartbeat", {}, {"Authorization": "Bearer invalid-wrong-token-123456"})
                self.assertEqual(st_inv, 429)
                st_val_hb, _ = _http_post_json(f"{base}/api/companion/heartbeat", {}, tok_a)
                self.assertEqual(st_val_hb, 200)

                # Revoking device A blocks subsequent requests & preserves committed NAS files
                st_rev, rev_doc = _http_post_json(f"{base}/api/companion/devices/revoke", {"deviceId": doc_a["deviceId"]}, post_hdrs)
                self.assertEqual((st_rev, rev_doc["device"]["revoked"]), (200, True))
                st_after_rev, after_doc = _http_post_json(f"{base}/api/companion/heartbeat", {}, tok_a)
                self.assertEqual((st_after_rev, after_doc["errorCode"]), (401, "DEVICE_REVOKED"))
                self.assertEqual((pool_mount / "u10001/data/AlphaDest/k.txt").read_bytes(), payload)
            finally:
                srv.shutdown(); srv.server_close()

    def test_companion_release_manifest_resolution_and_status_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "plugin-data" / "state"
            default_manifest = root / "plugin-data" / "companion" / "companion-release.json"
            env_manifest = root / "env-manifest.json"
            cli_manifest = root / "cli-manifest.json"

            self.assertEqual(
                _resolve_companion_release_manifest_path(None, None, state_dir),
                default_manifest,
            )
            self.assertEqual(
                _resolve_companion_release_manifest_path(None, f" {env_manifest} ", state_dir),
                env_manifest,
            )
            self.assertEqual(
                _resolve_companion_release_manifest_path(cli_manifest, str(env_manifest), state_dir),
                cli_manifest,
            )

            from hub.signing import verify_detached

            project = Path(__file__).resolve().parents[2]
            bundled = project / "adapters/pcbackup/companion-release.json"
            verify_detached(bundled, bundled.with_suffix(".json.sig"), project / ".github/release-signing.pub")
            self.assertEqual(_resolve_companion_release_manifest_path(None, None, state_dir, bundled), bundled)
            default_manifest.parent.mkdir(parents=True)
            default_manifest.write_bytes(bundled.read_bytes())
            self.assertEqual(_resolve_companion_release_manifest_path(None, None, state_dir, bundled), default_manifest)

            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = PcBackupBackend(state_dir=state_dir, pool_mount=pool_mount, owner_id="u10001")
            manifest_path = root / "companion-release.json"
            srv = PcBackupHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
                companion_release_manifest_path=manifest_path,
            )
            start_test_server(srv)
            try:
                base, get_h, _ = _bootstrap_http_tokens(srv.server_address[1])
                with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/status", headers=get_h), timeout=5) as r1:
                    st1 = json.loads(r1.read().decode("utf-8"))
                self.assertFalse(st1["companionRelease"]["available"])
                self.assertIsNone(st1["companionRelease"]["downloadUrl"])

                fake_sha = "a" * 64
                manifest_path.write_text(
                    json.dumps(
                        {
                            "version": "1.2.3",
                            "protocolVersion": 1,
                            "arch": "win-x64",
                            "packaging": "pyinstaller-onedir-zip",
                            "authenticodeSigned": False,
                            "signatureType": "project-p256-detached",
                            "downloadUrl": "https://github.com/zhao0349/xiaomi-nas-plugin-hub/releases/download/v1.2.3/xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                            "artifact": {
                                "filename": "xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                                "sha256": fake_sha,
                            },
                        }
                    ),
                    encoding="utf-8",
                )
                with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/api/status", headers=get_h), timeout=5) as r2:
                    st2 = json.loads(r2.read().decode("utf-8"))
                self.assertTrue(st2["companionRelease"]["available"])
                self.assertEqual(st2["companionRelease"]["version"], "1.2.3")
                self.assertEqual(st2["companionRelease"]["sha256"], fake_sha)
                self.assertEqual(
                    st2["companionRelease"]["filename"],
                    "xiaomi-pcbackup-companion-1.2.3-win-x64.zip",
                )
                self.assertFalse(st2["companionRelease"]["authenticodeSigned"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_companion_route_allowlist_parity_with_native_entry(self) -> None:
        from hub.manifest import resolve_manifest_bridge
        spec = json.loads((Path(__file__).resolve().parents[2] / "adapters/pcbackup/spec.json").read_text(encoding="utf-8"))
        self.assertEqual(
            resolve_manifest_bridge(spec, app_id="pcbackup")["companionRoutes"],
            xmhub_pcbackup.PCBACKUP_COMPANION_ALLOWED_ROUTES,
        )
        self.assertEqual(
            resolve_manifest_bridge(None, app_id="pcbackup")["companionRoutes"],
            xmhub_pcbackup.PCBACKUP_COMPANION_ALLOWED_ROUTES,
        )

if __name__ == "__main__":
    unittest.main()
