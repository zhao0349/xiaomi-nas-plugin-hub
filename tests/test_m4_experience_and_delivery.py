"""Offline verification for M4 unified navigation/categories/status, HubWebServer, and release verifier."""

from __future__ import annotations

import json
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hub.installer import HubInstaller
from hub.manifest import compare_semver
from hub.server import HubWebServer
from scripts.build_catalog import ALL_PLUGIN_IDS, build_catalog
from scripts.verify_release import VerificationError, verify_release_catalog
from tests.test_market_plugins import _create_fake_market_checkout
from tests.test_motrix_adapter import _create_fake_minas_checkout


class M4ExperienceAndDeliveryTest(unittest.TestCase):
    def test_catalog_status_unifies_categories_navigation_status_and_official_coexistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {
                            "status": "running",
                            "info": {"plugin": "baidupan", "name": "百度网盘", "id": 1, "port": "9000"},
                        },
                        "xunlei": {
                            "status": "running",
                            "info": {"plugin": "xunlei", "name": "迅雷下载", "id": 2, "port": "9001"},
                        },
                        "webdav": {
                            "status": "running",
                            "info": {
                                "plugin": "webdav",
                                "name": "WebDAV 文件桥",
                                "id": 11003,
                                "version": "0.1.9",
                                "port": "18120",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            installer.install("devicemanager")
            installer.install("dockerctl")
            installer.install("pcbackup")

            # Simulate an older managed version for dockerctl to test update_available status
            docker_state_path = installer.state_dir / "dockerctl.json"
            docker_state = json.loads(docker_state_path.read_text(encoding="utf-8"))
            docker_state["manifest"]["version"] = "0.9.0-hub.1"
            docker_state_path.write_text(json.dumps(docker_state), encoding="utf-8")

            # Simulate a newer installed version (2.0.0) than catalog (1.6.4-hub.1) to verify rollback_available
            pcbackup_state_path = installer.state_dir / "pcbackup.json"
            pcbackup_state = json.loads(pcbackup_state_path.read_text(encoding="utf-8"))
            pcbackup_state["manifest"]["version"] = "2.0.0"
            pcbackup_state_path.write_text(json.dumps(pcbackup_state), encoding="utf-8")

            # Verify SemVer pre-release ordering
            self.assertEqual(compare_semver("1.0.0", "2.0.0"), -1)
            self.assertEqual(compare_semver("2.0.0", "1.0.0"), 1)
            self.assertEqual(compare_semver("0.2.0-rc1", "0.2.0-rc5"), -1)
            self.assertEqual(compare_semver("0.2.0-rc5", "0.2.0"), -1)
            self.assertEqual(compare_semver("0.2.0", "0.2.0-rc5"), 1)

            status = installer.catalog_status()
            self.assertEqual(
                [c["id"] for c in status["categories"]],
                ["monitoring", "container", "backup", "download", "files"],
            )
            official_ids = [app["id"] for app in status["officialApps"]]
            self.assertEqual(official_ids, ["baidupan", "xunlei"])

            by_id = {pkg["id"]: pkg for pkg in status["packages"]}
            self.assertEqual(set(by_id.keys()), set(ALL_PLUGIN_IDS))
            self.assertEqual(by_id["devicemanager"]["status"], "installed")
            self.assertEqual(by_id["devicemanager"]["entryUrl"], "/plugin/10001/devicemanager/")
            self.assertEqual(by_id["dockerctl"]["status"], "update_available")
            self.assertEqual(by_id["dockerctl"]["installedVersion"], "0.9.0-hub.1")
            self.assertEqual(by_id["pcbackup"]["status"], "rollback_available")
            self.assertEqual(by_id["pcbackup"]["statusLabel"], "可回退")
            self.assertEqual(by_id["pcbackup"]["installedVersion"], "2.0.0")
            self.assertEqual(by_id["webdav"]["status"], "external")
            self.assertEqual(by_id["motrix"]["status"], "not_installed")
            self.assertEqual(by_id["motrix"]["category"], "download")

    def test_hub_web_server_auth_csrf_install_uninstall_and_responsive_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
                plugin_ids=["devicemanager"],
            )

            nas_root = work / "nas-root"
            reg_path = nas_root / "data/plugin/u10001.list"
            reg_path.parent.mkdir(parents=True, exist_ok=True)
            reg_path.write_text(
                json.dumps(
                    {
                        "baidupan": {"status": "running", "info": {"plugin": "baidupan", "id": 1, "port": "9000"}},
                    }
                ),
                encoding="utf-8",
            )

            installer = HubInstaller(
                catalog_dir=catalog_dir,
                public_key=catalog_dir / "repository-public.pem",
                user_id="u10001",
                root=nas_root,
                execute_system=False,
            )
            server = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_secret="unit-test-secret-token-with-sufficient-length",
                dev=False,
            )
            port = server.server_address[1]
            base_url = f"http://127.0.0.1:{port}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # 1. Health endpoint works without session
                with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(health["ok"])

                # 2. Catalog endpoint rejects unauthenticated request with 401
                with self.assertRaises(urllib.error.HTTPError) as ctx401:
                    urllib.request.urlopen(f"{base_url}/api/catalog", timeout=5)
                self.assertEqual(ctx401.exception.code, 401)
                ctx401.exception.close()

                # 2b. Reject valid client cert belonging to another user, missing DN, non-admin role, or other user URL prefix
                for bad_url, bad_headers in (
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=another-user",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10002.phone",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                        },
                    ),
                    (
                        f"{base_url}/",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client,OU=guest",
                        },
                    ),
                    (
                        f"{base_url}/plugin/u10002/pluginhub/index.html",
                        {
                            "X-Real-IP": "192.168.31.99",
                            "X-Xiaomi-Client-Verify": "SUCCESS",
                            "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        },
                    ),
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_forbid:
                        urllib.request.urlopen(
                            urllib.request.Request(bad_url, headers=bad_headers),
                            timeout=5,
                        )
                    self.assertEqual(ctx_forbid.exception.code, 403)
                    ctx_forbid.exception.close()

                # 3. Index page issues session & CSRF token for verified admin user and serves responsive CSS
                req_index = urllib.request.Request(
                    f"{base_url}/plugin/u10001/pluginhub/index.html",
                    headers={
                        "X-Real-IP": "192.168.31.88",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    },
                )
                with urllib.request.urlopen(req_index, timeout=5) as resp_idx:
                    html = resp_idx.read().decode("utf-8")
                csrf_match = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
                sess_match = re.search(r'<meta name="session-token" content="([^"]+)"', html)
                self.assertIsNotNone(csrf_match)
                self.assertIsNotNone(sess_match)
                csrf_token = csrf_match.group(1)  # type: ignore[union-attr]
                session_token = sess_match.group(1)  # type: ignore[union-attr]

                with urllib.request.urlopen(f"{base_url}/styles.css", timeout=5) as resp_css:
                    css_text = resp_css.read().decode("utf-8")
                    self.assertIn("@media (max-width: 640px)", css_text)

                # 4. POST /api/install without CSRF token is rejected with 403
                bad_post = urllib.request.Request(
                    f"{base_url}/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx403:
                    urllib.request.urlopen(bad_post, timeout=5)
                self.assertEqual(ctx403.exception.code, 403)
                ctx403.exception.close()

                # 5. POST /api/install with valid session + CSRF installs devicemanager
                good_post = urllib.request.Request(
                    f"{base_url}/api/install",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(good_post, timeout=5) as resp_inst:
                    inst_body = json.loads(resp_inst.read().decode("utf-8"))
                    self.assertTrue(inst_body["ok"])

                # 6. GET /api/catalog reflects installed state
                req_cat = urllib.request.Request(
                    f"{base_url}/api/catalog",
                    headers={"X-Hub-Session": session_token},
                )
                with urllib.request.urlopen(req_cat, timeout=5) as resp_cat:
                    cat_body = json.loads(resp_cat.read().decode("utf-8"))
                    self.assertEqual(cat_body["catalog"]["packages"][0]["status"], "installed")

                # 7. POST /api/uninstall removes devicemanager and preserves baidupan
                uninst_post = urllib.request.Request(
                    f"{base_url}/api/uninstall",
                    data=json.dumps({"id": "devicemanager"}).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "X-Hub-Session": session_token,
                        "X-CSRF-Token": csrf_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(uninst_post, timeout=5) as resp_uninst:
                    uninst_body = json.loads(resp_uninst.read().decode("utf-8"))
                    self.assertTrue(uninst_body["ok"])
            finally:
                server.shutdown()
                server.server_close()

    def test_verify_release_validates_checksums_signatures_and_blocks_tampering_or_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            minas = _create_fake_minas_checkout(work)
            market = _create_fake_market_checkout(work)
            catalog_dir = work / "catalog"
            key_file = work / "keys" / "signing.pem"
            build_catalog(
                minas_dir=minas,
                market_dir=market,
                output_dir=catalog_dir,
                signing_key=key_file,
                create_key=True,
                allow_unverified_source=True,
            )

            report = verify_release_catalog(catalog_dir=catalog_dir, repo_root=None)
            self.assertTrue(report["ok"])
            self.assertEqual(report["packageCount"], 8)
            self.assertTrue((catalog_dir / "verification.json").is_file())

            # Tamper with an icon file and confirm verify_release_catalog rejects it
            icon_file = catalog_dir / "icons" / "devicemanager.png"
            orig_bytes = icon_file.read_bytes()
            icon_file.write_bytes(orig_bytes + b"tampered")
            with self.assertRaises(VerificationError) as ctx_tamper:
                verify_release_catalog(catalog_dir=catalog_dir, repo_root=None)
            self.assertIn("Checksum mismatch", str(ctx_tamper.exception))
            icon_file.write_bytes(orig_bytes)

            # Inject a private key marker into a scanned repo directory and confirm rejection
            fake_repo = work / "fake-repo"
            fake_repo.mkdir(parents=True, exist_ok=True)
            (fake_repo / "leaked.txt").write_bytes(
                b"-----BEGIN " + b"EC PRIVATE KEY-----\nsecret\n"
            )
            with self.assertRaises(VerificationError) as ctx_secret:
                verify_release_catalog(catalog_dir=catalog_dir, repo_root=fake_repo)
            self.assertIn("private_key", str(ctx_secret.exception))


if __name__ == "__main__":
    unittest.main()
