"""Gallery end-to-end sync, bootstrap, lazy dirs, redirects, auth/relogin, and retry tests."""

from __future__ import annotations

import contextlib
import email.message
import errno
import hashlib
import io
import json
import os
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import unittest
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from tests._helpers import FakeNotifier
from tests._micloud_fixtures import (
    BACKEND_DIR,
    REPO_ROOT,
    BaseFakeMiCloudClient,
    DataPoolSandbox,
    MiCloudTestCase,
    SecurityBoundaryError,
    _FakeMiCloudClient,
    _encrypt_record_key_be,
    _fast_sqlite_ledgers,
    _isolated_micloud_fixture,
    _make_fake_response,
    audio_meta,
    auth,
    crypto_openssl,
    e2ee,
    exif,
    gallery,
    ledger,
    mcb_app,
    mipush,
    paths,
    recorder,
    service,
    xiaomi_auth,
    xmp,
)




class MiCloudBackupGallerySyncTest(MiCloudTestCase):

    def test_pending_rebuild_primary_does_not_update_its_existing_companion(self):
        for kind, side_name, option in (
            ("gallery", "file.jpg.xmp", "xmpSidecar"),
            ("recorder", "file.mp3.json", "metadataSidecar"),
        ):
            with self.subTest(kind=kind), _isolated_micloud_fixture(lambda *_: self.fail("unexpected cloud access")) as (svc, _, data, aid):
                root = data / "fixture"
                root.mkdir()
                side = root / side_name
                side.write_bytes(b"previous companion")
                primary = root / side_name.rsplit(".", 1)[0]
                primary.write_bytes(b"pending local original")
                task = dict(id="t", accountId=aid, taskType=kind, targetDir="/nas/pool0/u100/data/fixture", **{option: True})
                book = svc._get_ledger(aid)
                book.mark_rebuild_started("t")
                cloud_digest = hashlib.sha1(b"cloud version").hexdigest()
                book.record_rebuild_conflict("t", "a", "album", False, primary.name, primary.name,
                    "REBUILD_CONFLICT", "fixture", "{}", cloud_sha1=cloud_digest)
                book.record_rebuild_sidecar("t", "sidecar:a", side_name, hashlib.sha1(side.read_bytes()).hexdigest())
                item = dict(id="a", fileName=primary.name, sha1=cloud_digest, geoInfo={"address": "new"})
                stats = dict(downloaded=0, skipped=0, failed=0, bytes=0)
                args = dict(task=task, client=None, ledger=book, item=item, cancel_event=threading.Event(), stats=stats)
                if kind == "gallery":
                    svc._process_single_item(**args, gallery_keys={}, album_names={}, album_id="album", is_shared=False)
                else:
                    svc._process_single_recording(**args, micloud_keys={})
                self.assertEqual(stats["failed"], 1)
                self.assertEqual(primary.read_bytes(), b"pending local original")
                self.assertEqual(side.read_bytes(), b"previous companion")
                self.assertTrue(book.is_rebuild_conflict_pending("t", "a"))

    def test_sync_legacy_rc4_e2ee_ctr_private_album_retries_and_wsgi(self) -> None:
        app_key_b64 = e2ee.b64u_encode(os.urandom(32))
        block_size = 4 * 1024 * 1024

        # Item 1: legacy RC4 2-block image in album 1
        plain_rc4 = b"\xff\xd8\xff\xe0" + os.urandom(block_size + 100)
        sec_key = os.urandom(16)
        b0_rc4 = plain_rc4[:block_size]
        b1_rc4 = plain_rc4[block_size:]
        # Same RC4 key initialized per block
        w0_rc4 = crypto_openssl.Rc4Stream(sec_key).update(b0_rc4)
        w1_rc4 = crypto_openssl.Rc4Stream(sec_key).update(b1_rc4)

        # Item 2: E2EE AES-256-CTR 2-block photo in album 1
        plain_e2ee = b"\xff\xd8\xff\xe0" + os.urandom(block_size + 200)
        rk = os.urandom(32)
        riv = os.urandom(16)
        enc_rk = _encrypt_record_key_be(rk, riv, app_key_b64)
        w_e2ee: list[bytes] = []
        blk_e2ee: list[dict[str, Any]] = []
        for idx in range(2):
            part = plain_e2ee[idx * block_size : (idx + 1) * block_size]
            with crypto_openssl.Aes256CtrStream(rk, e2ee.calc_block_iv(riv, idx), encrypt=True) as enc:
                w_e2ee.append(enc.update(part) + enc.finalize())
            blk_e2ee.append({"sha1": hashlib.sha1(part).hexdigest(), "urls": [f"mock://item_e2ee/{idx}"], "size": len(part)})

        # Item 3: Private Album (1000) E2EE image
        plain_priv = b"\xff\xd8\xff\xe0" + b"private-image-payload"
        with crypto_openssl.Aes256CtrStream(rk, e2ee.calc_block_iv(riv, 0), encrypt=True) as enc:
            w_priv = enc.update(plain_priv) + enc.finalize()

        # Item 4: Permanent failing item to verify retry isolation
        media_store: dict[str, dict[str, Any]] = {
            "item_rc4": {
                "item": {"id": "item_rc4", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "legacy.jpg", "size": len(plain_rc4), "sha1": hashlib.sha1(plain_rc4).hexdigest(), "dateTaken": 1700000000000},
                "wire_blocks": [w0_rc4, w1_rc4],
                "storage": {
                    "kss": {
                        "secure_key": sec_key.hex(),
                        "blocks": [
                            {"sha1": hashlib.sha1(b0_rc4).hexdigest(), "urls": ["mock://item_rc4/0"], "size": len(b0_rc4)},
                            {"sha1": hashlib.sha1(b1_rc4).hexdigest(), "urls": ["mock://item_rc4/1"], "size": len(b1_rc4)},
                        ],
                    }
                },
            },
            "item_e2ee": {
                "item": {"id": "item_e2ee", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "e2ee.jpg", "size": len(plain_e2ee), "sha1": hashlib.sha1(plain_e2ee).hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": w_e2ee,
                "storage": {
                    "kss": {"blocks": blk_e2ee},
                    "encryptInfo": {"appKeyVersion": 100, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(riv)},
                },
            },
            "item_priv": {
                "item": {"id": "item_priv", "groupId": "1000", "type": "image", "mimeType": "image/jpeg", "fileName": "secret.jpg", "size": len(plain_priv), "sha1": hashlib.sha1(plain_priv).hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": [w_priv],
                "storage": {
                    "kss": {"blocks": [{"sha1": hashlib.sha1(plain_priv).hexdigest(), "urls": ["mock://item_priv/0"], "size": len(plain_priv)}]},
                    "encryptInfo": {"appKeyVersion": 100, "encryptedRecordKey": enc_rk, "recordIV": e2ee.b64u_encode(riv)},
                },
            },
            "item_bad": {
                "item": {"id": "item_bad", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "broken.jpg", "size": 10, "sha1": hashlib.sha1(b"0123456789").hexdigest(), "dateTaken": 1766400000000},
                "wire_blocks": [b"0123456789"],
                "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(b"0123456789").hexdigest(), "urls": ["mock://item_bad/0"], "size": 10}]}},
            },
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            fake_client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(session: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(session, cb, app_key_b64, media_store)
                c.fail_always.add("item_bad")
                fake_client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                # Import credentials and inject E2EE key
                imp = svc.import_credentials({"userId": "123456789", "passToken": "secret_pt_never_echo"})
                aid = imp["account"]["accountId"]
                svc._e2ee_keys[aid] = {
                    "zone": 301,
                    "maxAppKeyVersion": "100",
                    "gallery": [{"appKeyVersion": 100, "appKey": app_key_b64}],
                    "micloud": [],
                }
                svc._save_secrets_locked()

                # Albums MUST exclude 1000 from normal list
                albs = svc.get_albums(aid)
                self.assertEqual([a["albumId"] for a in albs["albums"]], ["1"])
                self.assertTrue(albs["privateAlbum"]["present"])
                self.assertEqual(albs["privateAlbum"]["count"], 1)

                # Save task with Private Album enabled + hidden dot folder (no premature mkdir!)
                saved = svc.save_task({
                    "name": "测试任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiBackup",
                    "selectedAlbumIds": ["1", "1000"],  # "1000" must be stripped from selectedAlbumIds
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/MiBackup",
                    "privateFolderName": "私密归档",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                self.assertNotIn("1000", saved["task"]["selectedAlbumIds"])
                self.assertFalse((pool_mount / "u10001" / "data" / "MiBackup").exists())

                # Run job synchronously
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())

                # Verify outputs
                legacy_file = pool_mount / "u10001" / "data" / "MiBackup" / "相机" / "legacy.jpg"
                e2ee_file = pool_mount / "u10001" / "data" / "MiBackup" / "相机" / "e2ee.jpg"
                priv_file = pool_mount / "u10001" / "data" / "MiBackup" / ".私密归档" / "secret.jpg"
                self.assertEqual(legacy_file.read_bytes(), plain_rc4)
                self.assertEqual(e2ee_file.read_bytes(), plain_e2ee)
                self.assertEqual(priv_file.read_bytes(), plain_priv)
                self.assertEqual(int(legacy_file.stat().st_mtime), 1700000000)

                # Verify /gallery/allitems sent explicit per-album groupId and stored independent cursors
                self.assertEqual(sorted(fake_client_holder["c"].allitems_calls), [("1", "0"), ("1000", "0")])
                lgr = svc._get_ledger(aid)
                self.assertEqual(lgr.get_cursor(tid, "1"), "99")
                self.assertEqual(lgr.get_cursor(tid, "1000"), "7")
                self.assertEqual(lgr.get_cursor(tid, "2"), "0")

                # Adding a brand-new album (2) later starts from tag 0 while keeping album 1/1000 cursors
                saved_added = svc.save_task({
                    "id": tid,
                    "name": "测试任务",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/MiBackup",
                    "selectedAlbumIds": ["1", "2"],
                    "includePrivateAlbum": True,
                    "privateParentPath": "/nas/pool0/u10001/data/MiBackup",
                    "privateFolderName": "私密归档",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                self.assertEqual(saved_added["task"]["id"], tid)
                fake_client_holder["c"].allitems_calls.clear()
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(
                    sorted(fake_client_holder["c"].allitems_calls),
                    [("1", "99"), ("1000", "7"), ("2", "0")],
                )

                # Verify secret never leaks in API state
                state_json = json.dumps(svc.get_state(), ensure_ascii=False)
                self.assertNotIn("secret_pt_never_echo", state_json)
                self.assertNotIn(app_key_b64, state_json)

                # Verify failed item isolated and retried
                failed = svc.list_failed_items(tid)["items"]
                self.assertEqual([x["itemId"] for x in failed], ["item_bad"])
                fake_client_holder["c"].fail_always.clear()
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                self.assertEqual(svc.list_failed_items(tid)["items"], [])

                # Verify WSGI REMOTE_USER owner enforcement
                wsgi = mcb_app.create_application(svc)
                captured: dict[str, Any] = {}

                def start_resp(status: str, headers: list[tuple[str, str]]) -> None:
                    captured["status"] = status
                    captured["headers"] = dict(headers)

                body_403 = b"".join(
                    wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/state", "REMOTE_USER": "u99999", "QUERY_STRING": ""}, start_resp)
                )
                self.assertTrue(captured["status"].startswith("403"))
                self.assertFalse(json.loads(body_403)["ok"])

                body_200 = b"".join(
                    wsgi({"REQUEST_METHOD": "GET", "PATH_INFO": "/api/state", "REMOTE_USER": "u10001", "QUERY_STRING": ""}, start_resp)
                )
                self.assertTrue(captured["status"].startswith("200"))
                self.assertTrue(json.loads(body_200)["ok"])
            finally:
                svc.close()

    def test_app_module_bootstrap_under_runtime_env(self) -> None:
        from hub.signing import extract_verified_bundle
        from scripts.build_catalog import build_catalog
        from scripts.verify_release import verify_release_catalog

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            catalog = root / "catalog"
            built = build_catalog(catalog, root / "fixture-signing.pem", create_key=True, plugin_ids=["micloudbackup"])
            self.assertEqual(verify_release_catalog(catalog, repo_root=REPO_ROOT)["verifiedPackages"], ["micloudbackup"])
            unpacked = root / "unpacked"
            extract_verified_bundle(catalog / built["catalog"]["packages"][0]["bundle"], unpacked)
            runtime = unpacked / "runtime"
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            env = {
                **os.environ,
                "XMHUB_PLUGIN_ID": "micloudbackup",
                "NAS_USER_ID": "u10001",
                "XMHUB_STATE_DIR": str(state_dir),
                "XMHUB_POOL_MOUNT": str(pool_mount),
                "XMHUB_REQUIRE_POOL_MOUNT": "0",
                "XMHUB_LOG_DIR": str(root / "logs"),
                "XMHUB_LOG_SETTINGS_FILE": "",
                "XMHUB_NOTIFICATION_SOCKET": str(root / "notifications.sock"),
            }
            script = (
                "import importlib, json, pathlib, sys, time; "
                "runtime = pathlib.Path(sys.argv[1]); "
                "sys.path[:0] = [str(runtime / 'backend'), str(runtime)]; "
                "mod = importlib.import_module('app'); "
                "sdk = importlib.import_module('sdk_http'); "
                "app = sdk.plugin_application('micloudbackup', 'u10001', 'fixture', runtime / 'ui', mod.application); "
                "status = []; "
                "payload = b''.join(app({'PATH_INFO': '/plugin/u10001/micloudbackup/api/state', "
                "'REQUEST_METHOD': 'GET', 'QUERY_STRING': '', 'HTTP_X_XIAOMI_AUTHENTICATED_USER': 'u10001', "
                "'HTTP_X_XIAOMI_PROXY_TOKEN': 'fixture'}, lambda s, h: status.append(s))); "
                "assert status == ['200 OK'] and json.loads(payload)['ok']; "
                "assert callable(mod.application); "
                "assert callable(mod.defer_update); "
                "assert mod.defer_update() == (False, ''); "
                "assert callable(mod.begin_shutdown); "
                "assert callable(mod.shutdown); "
                "assert mod.MANAGED_SHUTDOWN_SECONDS == 29.0; "
                "mod.begin_shutdown(); "
                "assert mod._service._stop_event.is_set(); "
                "close=mod._service.close; budgets=[]; "
                "mod._service.close=lambda timeout: budgets.append(timeout) or close(timeout=timeout); "
                "time.sleep(0.05); "
                "assert mod.shutdown() is True; assert mod.shutdown() is True; "
                "assert len(budgets)==1 and 0 < budgets[0] < mod.MANAGED_SHUTDOWN_SECONDS-0.02; "
                "print('BOOTSTRAP_OK')"
            )
            res = subprocess.run(
                [sys.executable, "-I", "-X", "utf8", "-c", script, str(runtime)],
                cwd=unpacked,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
            self.assertIn("BOOTSTRAP_OK", res.stdout)

    def test_lazy_ensure_host_dir_invoked_for_normal_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "state"
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            ensured_calls: list[tuple[str, bool]] = []
            orig_ensure = sandbox.ensure_host_dir

            def tracking_ensure(raw_path: str, *, validate_new_segments: bool = True):
                ensured_calls.append((raw_path, validate_new_segments))
                return orig_ensure(raw_path, validate_new_segments=validate_new_segments)

            sandbox.ensure_host_dir = tracking_ensure  # type: ignore[method-assign]
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            plain = b"\xff\xd8\xff\xe0hello"
            media_store = {
                "n1": {
                    "item": {"id": "n1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "n1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1766400000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://n1/0"], "size": len(plain)}]}},
                },
                "p1": {
                    "item": {"id": "p1", "groupId": "1000", "type": "image", "mimeType": "image/jpeg", "fileName": "p1.jpg", "size": len(plain), "sha1": hashlib.sha1(plain).hexdigest(), "dateTaken": 1766400000000},
                    "wire_blocks": [plain],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(plain).hexdigest(), "urls": ["mock://p1/0"], "size": len(plain)}]}},
                },
            }
            svc = service.MiCloudBackupService(
                state_dir,
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, media_store),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                saved = svc.save_task({
                    "name": "lazy",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Nested/Target",
                    "selectedAlbumIds": ["1"],
                    "includePrivateAlbum": True,
                    "privateAlbumConfirmed": True,
                    "privateParentPath": "/nas/pool0/u10001/data/Nested/PrivParent",
                    "privateFolderName": "MySecret",
                    "privateHideDot": True,
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                # Nothing created during save_task
                self.assertEqual(ensured_calls, [])
                self.assertFalse((pool_mount / "u10001" / "data" / "Nested").exists())

                svc.enqueue_task(saved["task"]["id"])
                self.assertTrue(svc.run_next_job_sync())

                # Sandbox ensure_host_dir was invoked for normal dir, private parent, and private hidden dot dir
                self.assertIn(("/nas/pool0/u10001/data/Nested/Target/相机", True), ensured_calls)
                self.assertIn(("/nas/pool0/u10001/data/Nested/PrivParent", True), ensured_calls)
                self.assertIn(("/nas/pool0/u10001/data/Nested/PrivParent/.MySecret", False), ensured_calls)
                self.assertEqual((pool_mount / "u10001" / "data" / "Nested" / "Target" / "相机" / "n1.jpg").read_bytes(), plain)
                self.assertEqual((pool_mount / "u10001" / "data" / "Nested" / "PrivParent" / ".MySecret" / "p1.jpg").read_bytes(), plain)
            finally:
                svc.close()

    def test_download_redirect_ssrf_and_valid_https_follow(self) -> None:
        client = auth.MiCloudClient(
            {"userId": "123456", "accountCookies": {"passToken": "pt"}, "cloudCookies": {"serviceToken": "st"}},
        )

        class _FakeOpener:
            def __init__(self, handler_fn):
                self._handler = handler_fn

            def open(self, req: Any, timeout: float = 90.0):
                return self._handler(req.full_url, timeout)

        # 302 redirect to loopback MUST be rejected with UNTRUSTED_DOWNLOAD_URL
        def _to_loopback(url: str, _timeout: float):
            if url == "https://cdn.example.com/b0":
                hdrs = email.message.Message()
                hdrs.add_header("Location", "http://127.0.0.1:18120/secret")
                raise urllib.error.HTTPError(url, 302, "Found", hdrs, io.BytesIO(b""))
            raise AssertionError(f"Unexpected request to {url}")

        with mock.patch.object(auth.urllib.request, "build_opener", return_value=_FakeOpener(_to_loopback)):
            with self.assertRaises(auth.MiCloudError) as ctx:
                client.open_download_stream("https://cdn.example.com/b0")
            self.assertEqual(ctx.exception.code, "UNTRUSTED_DOWNLOAD_URL")

        # Valid 302 redirect to another public HTTPS CDN MUST succeed
        def _to_cdn2(url: str, _timeout: float):
            if url == "https://cdn.example.com/b0":
                hdrs = email.message.Message()
                hdrs.add_header("Location", "https://cdn2.example.com/b0")
                raise urllib.error.HTTPError(url, 302, "Found", hdrs, io.BytesIO(b""))
            if url == "https://cdn2.example.com/b0":
                return _make_fake_response(b"ok-bytes")
            raise AssertionError(f"Unexpected request to {url}")

        with mock.patch.object(auth.urllib.request, "build_opener", return_value=_FakeOpener(_to_cdn2)):
            resp = client.open_download_stream("https://cdn.example.com/b0")
            try:
                self.assertEqual(resp.read(), b"ok-bytes")
            finally:
                resp.close()

    def test_password_captcha_preserves_set_cookie(self) -> None:
        seen_auth2_cookies: list[str] = []
        tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16

        def _fake_http(
            url: str,
            *,
            method: str = "GET",
            headers: dict[str, str] | None = None,
            data: bytes | None = None,
            timeout: float = 30.0,
        ):
            cookie_hdr = (headers or {}).get("Cookie", "")
            msg = email.message.Message()
            if "/pass/serviceLogin?" in url:
                body = (
                    "&&&START&&&"
                    + json.dumps({"sid": "i.mi.com", "callback": "https://i.mi.com/sts", "_sign": "sig", "qs": "qs"})
                ).encode("utf-8")
                return 200, msg, body
            if "/pass/serviceLoginAuth2" in url:
                seen_auth2_cookies.append(cookie_hdr)
                if "ick=cap_cookie_123" not in cookie_hdr:
                    body = ("&&&START&&&" + json.dumps({"captchaUrl": "/pass/getCode?t=1"})).encode("utf-8")
                    return 200, msg, body
                body = ("&&&START&&&" + json.dumps({"code": 0, "userId": "123456", "passToken": "pt_ok"})).encode("utf-8")
                return 200, msg, body
            if "/pass/getCode" in url:
                msg.add_header("Content-Type", "image/png")
                msg.add_header("Set-Cookie", "ick=cap_cookie_123; Path=/")
                return 200, msg, tiny_png
            raise AssertionError(f"Unexpected URL: {url}")

        mgr = auth.PasswordLoginManager(on_completed=lambda s, _rid: {"userId": s["userId"]})
        mgr._http_fn = _fake_http
        r1 = mgr.start("user@example.com", "pw")
        self.assertEqual(r1["status"], "captcha_required")
        self.assertTrue(r1["captchaDataUrl"].startswith("data:image/png;base64,"))
        # Second attempt MUST send the `ick` cookie captured from /pass/getCode
        r2 = mgr.start("user@example.com", "pw", captcha_code="ABCD", flow_id=r1["flowId"])
        self.assertEqual(r2["status"], "completed")
        self.assertGreaterEqual(len(seen_auth2_cookies), 2)
        self.assertIn("ick=cap_cookie_123", seen_auth2_cookies[1])

    def test_login_cannot_duplicate_or_restore_account_changed_during_cloud_check(self) -> None:
        # Schedule each competing operation precisely between lookup and commit.
        during_check: list[Any] = []
        clients: list[Any] = []
        retired: list[tuple[Any, bool]] = []

        class Client(_FakeMiCloudClient):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                clients.append(self)

            def close(self):
                retired.append((self, svc._lock._is_owned()))
                super().close()

            def common_check(self):
                if during_check:
                    during_check.pop()()
                return super().common_check()

        with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as cleanup:
            root = Path(tmp)
            (root / "pool" / "u10001" / "data").mkdir(parents=True)
            svc = service.MiCloudBackupService(
                root / "state", DataPoolSandbox(root / "pool", "u10001", require_mount=False),
                client_factory=lambda s, cb: Client(s, cb, "", {}), start_scheduler=False, start_realtime=False,
                retry_backoff_sec=0.0,
            )
            cleanup.callback(svc.close)
            creds = {"userId": "123456", "passToken": "fixture"}
            during_check.append(lambda: svc.import_credentials(creds))
            with self.assertRaises(auth.MiCloudError) as duplicate:
                svc.import_credentials(creds)
            self.assertEqual((duplicate.exception.code, duplicate.exception.status), ("ACCOUNT_ALREADY_EXISTS", 409))
            [account] = svc.get_state()["accounts"]
            aid = account["accountId"]
            self.assertEqual(retired, [(clients[0], False)])

            # A failed ordinary re-login retires its candidate but leaves the current client.
            def refuse():
                raise auth.MiCloudError("NETWORK_ERROR", "synthetic")
            during_check.append(refuse)
            with self.assertRaises(auth.MiCloudError):
                svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertEqual(retired[-1], (clients[2], False))
            self.assertIs(svc._get_client(aid), clients[1])

            svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertIs(svc._get_client(aid), clients[3])
            self.assertEqual(retired[-1], (clients[1], False))

            during_check.append(lambda: svc.delete_account(aid))
            with self.assertRaises(auth.MiCloudError) as deleted:
                svc.import_credentials(dict(creds, reloginAccountId=aid))
            self.assertEqual((deleted.exception.code, deleted.exception.status), ("ACCOUNT_NOT_FOUND", 404))
            self.assertEqual(svc.get_state()["accounts"], [])
            self.assertCountEqual(retired, [(item, False) for item in clients])

    def test_relogin_mismatch_and_task_account_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=lambda s, cb: _FakeMiCloudClient(s, cb, app_key_b64, {}),
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid1 = svc.import_credentials({"userId": "111111111", "passToken": "pt1"})["account"]["accountId"]
                aid2 = svc.import_credentials({"userId": "222222222", "passToken": "pt2"})["account"]["accountId"]

                # Relogin with a different userId MUST be rejected with 409 RELOGIN_USER_MISMATCH
                with self.assertRaises(auth.MiCloudError) as ctx:
                    svc.import_credentials({"userId": "999888777", "passToken": "pt_other", "reloginAccountId": aid1})
                self.assertEqual(ctx.exception.code, "RELOGIN_USER_MISMATCH")
                self.assertEqual(ctx.exception.status, 409)
                self.assertEqual(svc._accounts_meta[aid1]["userId"], "111111111")

                # Editing an existing task with a different accountId MUST be rejected with 400
                saved = svc.save_task({
                    "name": "t1",
                    "accountId": aid1,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })
                tid = saved["task"]["id"]
                with self.assertRaises(auth.MiCloudError) as ctx2:
                    svc.save_task({
                        "id": tid,
                        "name": "t1",
                        "accountId": aid2,
                        "targetDir": "/nas/pool0/u10001/data/Mi",
                        "selectedAlbumIds": ["1"],
                        "dirPreset": "album_flat",
                        "schedule": "manual",
                    })
                self.assertEqual(ctx2.exception.code, "TASK_ACCOUNT_IMMUTABLE")
                self.assertEqual(ctx2.exception.status, 400)
            finally:
                svc.close()

    def test_retry_failed_status_empty_page_and_progress_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)
            app_key_b64 = e2ee.b64u_encode(os.urandom(32))
            big_payload = os.urandom(3 * 64 * 1024 + 500)
            media_store = {
                "big1": {
                    "item": {"id": "big1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "big.jpg", "size": len(big_payload), "sha1": hashlib.sha1(big_payload).hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [big_payload],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(big_payload).hexdigest(), "urls": ["mock://big1/0"], "size": len(big_payload)}]}},
                },
                "bad1": {
                    "item": {"id": "bad1", "groupId": "1", "type": "image", "mimeType": "image/jpeg", "fileName": "bad.jpg", "size": 10, "sha1": hashlib.sha1(b"0123456789").hexdigest(), "dateTaken": 1700000000000},
                    "wire_blocks": [b"0123456789"],
                    "storage": {"kss": {"blocks": [{"sha1": hashlib.sha1(b"0123456789").hexdigest(), "urls": ["mock://bad1/0"], "size": 10}]}},
                },
            }

            client_holder: dict[str, _FakeMiCloudClient] = {}

            def _factory(s: dict[str, Any], cb: Any):
                c = _FakeMiCloudClient(s, cb, app_key_b64, media_store)
                c.fail_always.add("bad1")
                client_holder["c"] = c
                return c

            svc = service.MiCloudBackupService(
                root / "state",
                sandbox,
                client_factory=_factory,
                start_scheduler=False,
                retry_backoff_sec=0.0,
            )
            try:
                aid = svc.import_credentials({"userId": "123456789", "passToken": "pt"})["account"]["accountId"]
                tid = svc.save_task({
                    "name": "t_prog",
                    "accountId": aid,
                    "targetDir": "/nas/pool0/u10001/data/Mi",
                    "selectedAlbumIds": ["1"],
                    "dirPreset": "album_flat",
                    "schedule": "manual",
                })["task"]["id"]

                observed_bytes: list[int] = []
                observed_percents: list[float] = []
                orig_update = svc._update_progress

                def _spy_update(**kw: Any) -> None:
                    if "bytes" in kw:
                        observed_bytes.append(int(kw["bytes"]))
                    if isinstance(kw.get("percent"), (int, float)):
                        observed_percents.append(float(kw["percent"]))
                    orig_update(**kw)

                svc._update_progress = _spy_update  # type: ignore[method-assign]
                svc.enqueue_task(tid)
                self.assertTrue(svc.run_next_job_sync())
                # Progress bytes must strictly increase across multiple 64 KiB chunks
                self.assertGreaterEqual(max(observed_bytes), len(big_payload))
                self.assertGreater(len(set(b for b in observed_bytes if b > 0)), 2)
                # Real progress percent must advance monotonically from intermediate values to 100.0 (never stuck at 50)
                self.assertTrue(any(0.0 < p < 100.0 and p != 50.0 for p in observed_percents), observed_percents)
                self.assertEqual(observed_percents[-1], 100.0)
                self.assertEqual(observed_percents, sorted(observed_percents))

                # Retry when ALL failed items still fail MUST record status == "failed"
                svc.enqueue_task(tid, mode="retry_failed", trigger_type="retry")
                self.assertTrue(svc.run_next_job_sync())
                runs = svc.list_runs(task_id=tid, limit=5)
                self.assertEqual(runs[0]["status"], "failed")
                self.assertEqual(runs[0]["failedCount"], 1)

                # Empty page with lastPage=False and advancing syncTag must continue paging
                pages = [
                    (200, {"code": 0, "data": {"content": [], "syncTag": "10", "lastPage": False}}),
                    (200, {"code": 0, "data": {"content": [{"id": "x1"}], "syncTag": "20", "lastPage": True}}),
                ]
                idx = {"i": 0}

                class _EmptyPageClient:
                    def get_json(self, _path: str):
                        res = pages[idx["i"]]
                        idx["i"] += 1
                        return res

                batches = list(gallery.iter_all_items_batches(_EmptyPageClient(), album_id="1", sync_tag="0"))
                self.assertEqual(len(batches), 2)
                self.assertEqual(batches[0][0], [])
                self.assertEqual(batches[1][0], [{"id": "x1"}])
            finally:
                svc.close()

    def test_gallery_temp_id_sanitization_and_multiblock_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            dest = pool_mount / "u10001" / "data" / "album"
            dest.mkdir(parents=True)
            sandbox = DataPoolSandbox(pool_mount, "u10001", require_mount=False)

            bad_payload = b"hello"
            item = {
                "id": "../escape/x",
                "type": "image",
                "mimeType": "image/jpeg",
                "fileName": "safe.jpg",
                "size": len(bad_payload),
                "sha1": hashlib.sha1(bad_payload).hexdigest(),
                "dateTaken": 1700000000000,
            }
            block_abort_seen = threading.Event()
            block_started = threading.Event()

            class _SlowFailClient:
                def get_json(self, _path: str):
                    return 200, {
                        "code": 0,
                        "data": {
                            "kss": {
                                "blocks": [
                                    {"sha1": "deadbeef", "urls": ["mock://b0"], "size": 5},
                                    {"sha1": "deadbeef", "urls": ["mock://b1"], "size": 5},
                                ]
                            }
                        },
                    }

                def open_download_stream(self, url: str, timeout: float = 90.0):
                    if url == "mock://b0":
                        raise RuntimeError("boom")
                    block_started.set()

                    class _SlowResp:
                        status = 200
                        _reads = 0

                        def read(self, _n: int) -> bytes:
                            self._reads += 1
                            if self._reads == 1:
                                return b"a"
                            time.sleep(0.05)
                            if self._reads > 20:
                                return b""
                            return b"a"

                        def close(self) -> None:
                            block_abort_seen.set()

                    return _SlowResp()

            t0 = time.monotonic()
            with self.assertRaises(auth.MiCloudError):
                gallery.download_and_decrypt_item(
                    _SlowFailClient(),
                    item,
                    is_shared=False,
                    gallery_keys={},
                    sandbox=sandbox,
                    dest_dir=dest,
                    final_filename="safe.jpg",
                )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.8)
            self.assertFalse((dest / "escape").exists())
            self.assertFalse((dest.parent / "escape").exists())
