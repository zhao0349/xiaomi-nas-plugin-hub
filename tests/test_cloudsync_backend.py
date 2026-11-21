"""Acceptance verification for first-party 115sync and aliyundrivesync backends (docs/HANDOFF.md)."""

from __future__ import annotations

import base64
import hashlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from hub.security import SecurityBoundaryError, atomic_write_private_bytes
from hub.services.cloudsync_service import (
    CloudProviderError,
    CloudSyncBackend,
    CloudSyncHTTPServer,
    RealHttpCloudProviderGateway,
    TransferIoGuard,
)


class StubCloudGateway:
    def __init__(self) -> None:
        self.valid_app_ids: dict[str, str] = {
            "115-open-884210": "https://qrcode.115.com/scan/884210",
            "115-open-999111": "https://qrcode.115.com/scan/999111",
            "aliyun-open-992031": "https://openapi.alipan.com/qr/992031",
        }
        self.network_down = False
        self.next_poll_result: dict[str, Any] = {"status": "pending"}
        self.health_error: str | None = None
        self._qr_seq = 0

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        if self.network_down:
            raise CloudProviderError("network_error", "暂时无法验证，请重试")
        if app_id not in self.valid_app_ids:
            raise CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
        self._qr_seq += 1
        return {
            "qrCodeToken": f"{provider_id}-qr-tok-{self._qr_seq}",
            "qrUrl": self.valid_app_ids[app_id],
            "expiresInSec": 300,
        }

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
        if self.network_down:
            raise CloudProviderError("network_error", "暂时无法连接远端授权服务")
        return dict(self.next_poll_result)

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, Any]:
        if self.health_error:
            raise CloudProviderError(self.health_error, "健康探测异常")
        return {"ok": True}

    def execute_resumable_sync(
        self,
        *,
        provider_id: str,
        app_id: str,
        access_token: str,
        direction: str,
        host_nas_dir: Path,
        cloud_path: str,
        resume_offset_bytes: int,
        partial_file_factory: Callable[[str], Path],
        progress_callback: Callable[[int, int, bool], bool],
        upload_state_factory: Callable[[str], Path] | None = None,
        io_guard: Any = None,
    ) -> dict[str, Any]:
        # Hold in-flight until cancelled/logged out in isolation stub tests
        for _ in range(25):
            if not progress_callback(45, resume_offset_bytes, False):
                return {"aborted": True, "offsetBytes": resume_offset_bytes}
            time.sleep(0.02)
        return {"aborted": True, "offsetBytes": resume_offset_bytes}


class CloudSyncBackendTest(unittest.TestCase):
    def test_app_id_verify_before_save_and_failure_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            gw = StubCloudGateway()
            fail_pause = False

            def pause_hook(_acct_id: str) -> None:
                if fail_pause:
                    raise OSError("disk checkpoint write failed")

            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                checkpoint_saver_hook=pause_hook,
            )

            # 1. Initial invalid App ID leaves savedAppId empty & phase unconfigured
            with self.assertRaises(SecurityBoundaryError) as ctx_inv:
                backend.verify_and_save_app_id("bad-unregistered-id")
            self.assertEqual(ctx_inv.exception.code, "invalid_app_id")
            self.assertEqual(backend.get_status()["savedAppId"], "")
            self.assertEqual(backend.get_status()["phase"], "unconfigured")

            # 2. Valid App ID verifies in memory, persists, and enters qr_connecting
            st_qr = backend.verify_and_save_app_id("115-open-884210")
            self.assertEqual(st_qr["phase"], "qr_connecting")
            self.assertEqual(st_qr["savedAppId"], "115-open-884210")

            # Authorize Account Alpha (never exposing raw accessToken in status!)
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "115-uid-alpha",
                "accountName": "同名家庭云盘",
                "quotaUsedText": "1.2 TB",
                "quotaTotalText": "15.0 TB",
                "accessToken": "secret-oauth-access-alpha",
                "refreshToken": "secret-oauth-refresh-alpha",
            }
            st_conn = backend.poll_qr_session()
            self.assertEqual(st_conn["phase"], "connected")
            self.assertNotIn("secret-oauth-access-alpha", json.dumps(st_conn))

            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)
            task = backend.create_task(
                name="相册备份",
                direction="upload",
                nas_path="/nas/pool0/u10001/data/Photos",
                cloud_path="/Backup/Photos",
            )
            epoch = backend.current_epoch()
            self.assertTrue(
                backend.update_worker_progress(
                    worker_epoch=epoch,
                    account_id="115-uid-alpha",
                    task_id=task["id"],
                    percent=60,
                    offset_bytes=600_000,
                )
            )

            # 3. Attempting to replace App ID with invalid ID or network error preserves savedAppId & active session!
            with self.assertRaises(SecurityBoundaryError):
                backend.verify_and_save_app_id("invalid-candidate-000")
            gw.network_down = True
            with self.assertRaises(SecurityBoundaryError) as ctx_net:
                backend.verify_and_save_app_id("115-open-999111")
            self.assertEqual(ctx_net.exception.code, "network_error")
            gw.network_down = False

            st_preserved = backend.get_status()
            self.assertEqual(st_preserved["phase"], "connected")
            self.assertEqual(st_preserved["savedAppId"], "115-open-884210")
            self.assertEqual(st_preserved["activeAccount"]["accountId"], "115-uid-alpha")
            self.assertEqual(st_preserved["tasks"][0]["status"], "transferring")

            # 4. If pausing active transfer fails during App ID replacement, original config is preserved
            fail_pause = True
            with self.assertRaises(SecurityBoundaryError) as ctx_pause:
                backend.verify_and_save_app_id("115-open-999111")
            self.assertEqual(ctx_pause.exception.code, "pause_failed")
            self.assertEqual(backend.get_status()["savedAppId"], "115-open-884210")
            self.assertEqual(backend.get_status()["phase"], "connected")
            fail_pause = False

            # 5. Valid new App ID pauses active transfer, saves checkpoint, clears old token, enters qr_connecting
            st_replaced = backend.verify_and_save_app_id("115-open-999111")
            self.assertEqual(st_replaced["phase"], "qr_connecting")
            self.assertEqual(st_replaced["savedAppId"], "115-open-999111")
            self.assertIsNone(st_replaced["activeAccount"])
            backend.close()

    def test_two_account_isolation_resumable_logout_and_shared_dir_wipe_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            gw = StubCloudGateway()
            blocked_unlink_target: set[Path] = set()

            def controlled_remover(target: Path) -> None:
                if target in blocked_unlink_target:
                    raise OSError("transient busy file lock")
                target.unlink(missing_ok=True)

            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=root / "ali-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                artifact_remover=controlled_remover,
            )
            backend.verify_and_save_app_id("aliyun-open-992031")

            # --- Account A logs in, completes 1 task and starts 1 partial transfer in /nas/pool0/u10001/data/Photos ---
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "ali-acct-A",
                "accountName": "同名昵称不能当作同账号",
                "quotaUsedText": "500 GB",
                "quotaTotalText": "8 TB",
                "accessToken": "tok-A-1",
                "refreshToken": "ref-A-1",
            }
            backend.poll_qr_session()
            epoch_a1 = backend.current_epoch()

            shared_photos_host = pool_mount / "u10001" / "data" / "Photos"
            shared_photos_host.mkdir(parents=True, exist_ok=True)
            task_a_done = backend.create_task(
                name="A已完成相册",
                direction="upload",
                nas_path="/nas/pool0/u10001/data/Photos",
                cloud_path="/CloudA/PhotosDone",
            )
            completed_file_a = shared_photos_host / "family-a-completed.jpg"
            completed_file_a.write_bytes(b"completed-photo-A")
            backend.update_worker_progress(
                worker_epoch=epoch_a1,
                account_id="ali-acct-A",
                task_id=task_a_done["id"],
                percent=100,
                offset_bytes=1024,
                remote_confirmed=True,
            )

            task_a_partial = backend.create_task(
                name="A断点续传视频",
                direction="download",
                nas_path="/nas/pool0/u10001/data/Photos",
                cloud_path="/CloudA/RawVideo",
            )
            part_file_a = backend.create_tracked_partial_artifact(
                task_id=task_a_partial["id"],
                filename="movieA.mp4",
                content=b"partial-bytes-A",
                in_nas_dir=True,
            )
            backend.update_worker_progress(
                worker_epoch=epoch_a1,
                account_id="ali-acct-A",
                task_id=task_a_partial["id"],
                percent=45,
                offset_bytes=450_000,
            )

            # --- Account A Level-1 normal logout: pauses & saves checkpoint, fences old worker epoch ---
            res_logout_a1 = backend.logout_active_account(wipe_local_data=False)
            self.assertEqual(res_logout_a1["phase"], "qr_connecting")
            self.assertEqual(res_logout_a1["reconciliationStatus"], "confirmed_logged_out")
            # Stale worker from epoch_a1 MUST be rejected from writing into state after logout!
            self.assertFalse(
                backend.update_worker_progress(
                    worker_epoch=epoch_a1,
                    account_id="ali-acct-A",
                    task_id=task_a_partial["id"],
                    percent=99,
                    offset_bytes=990_000,
                )
            )

            # --- Account B logs in (even with the SAME nickname & SAME shared /nas/pool0/u10001/data/Photos directory!) ---
            backend.start_qr_session()
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "ali-acct-B",
                "accountName": "同名昵称不能当作同账号",
                "quotaUsedText": "100 GB",
                "quotaTotalText": "2 TB",
                "accessToken": "tok-B-1",
                "refreshToken": "ref-B-1",
            }
            st_b = backend.poll_qr_session()
            self.assertEqual(st_b["activeAccount"]["accountId"], "ali-acct-B")
            # Account B sees ZERO of Account A's tasks or completedPaths!
            self.assertEqual(st_b["tasks"], [])
            self.assertEqual(st_b["activeAccount"]["completedPaths"], [])
            # Account B CANNOT mutate or resume Account A's task
            with self.assertRaises(SecurityBoundaryError) as ctx_cross:
                backend.mutate_task(task_id=task_a_partial["id"], action="resume")
            self.assertEqual(ctx_cross.exception.code, "TASK_NOT_FOUND")

            task_b = backend.create_task(
                name="B独立任务",
                direction="download",
                nas_path="/nas/pool0/u10001/data/Photos",
                cloud_path="/CloudB/Studio",
            )
            completed_file_b = shared_photos_host / "studio-b-completed.png"
            completed_file_b.write_bytes(b"completed-photo-B")
            part_file_b = backend.create_tracked_partial_artifact(
                task_id=task_b["id"],
                filename="clipB.mov",
                content=b"partial-bytes-B",
                in_nas_dir=True,
            )
            backend.logout_active_account(wipe_local_data=False)

            # --- Account A re-authorizes: sees its own tasks and resumes from checkpoint 450_000! ---
            backend.start_qr_session()
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "ali-acct-A",
                "accountName": "同名昵称不能当作同账号",
                "quotaUsedText": "500 GB",
                "quotaTotalText": "8 TB",
                "accessToken": "tok-A-2",
                "refreshToken": "ref-A-2",
            }
            st_a_relogin = backend.poll_qr_session()
            self.assertEqual(len(st_a_relogin["tasks"]), 2)
            paused_view = next(t for t in st_a_relogin["tasks"] if t["id"] == task_a_partial["id"])
            self.assertEqual(paused_view["status"], "paused")
            self.assertEqual(paused_view["checkpointOffsetBytes"], 450_000)

            resumed = backend.mutate_task(task_id=task_a_partial["id"], action="resume")
            self.assertEqual(resumed["task"]["status"], "transferring")
            self.assertIn("450000 B", resumed["task"]["lastRunText"])

            # --- Account A Level-2 wipe logout with transient partial cleanup failure -> retry -> clean! ---
            blocked_unlink_target.add(part_file_a)
            res_incomplete = backend.logout_active_account(wipe_local_data=True)
            self.assertFalse(res_incomplete["ok"])
            self.assertEqual(res_incomplete["logoutFailure"], "cleanup_incomplete")
            self.assertTrue(any(p["path"] == "/nas/pool0/u10001/data/Photos" for p in res_incomplete["completedPaths"]))
            # Account A stays bound so `continue_cleanup` targets Account A
            self.assertEqual(backend.get_status()["reconciliationStatus"], "confirmed_connected")
            self.assertTrue(backend.get_status()["cleanupIncomplete"])

            blocked_unlink_target.clear()
            res_cleaned = backend.logout_active_account(wipe_local_data=True)
            self.assertTrue(res_cleaned["ok"])
            self.assertEqual(res_cleaned["phase"], "qr_connecting")
            self.assertEqual(res_cleaned["savedAppId"], "aliyun-open-992031")
            self.assertFalse(part_file_a.exists())
            # Completed files of BOTH A and B + Account B's partial file & tasks MUST remain intact!
            self.assertTrue(completed_file_a.is_file())
            self.assertTrue(completed_file_b.is_file())
            self.assertTrue(part_file_b.is_file())

            # Verify Account B's tasks are still intact upon B login, while A's tasks are wiped
            backend.start_qr_session()
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "ali-acct-B",
                "accountName": "B",
                "accessToken": "tok-B-2",
            }
            st_b_after = backend.poll_qr_session()
            self.assertEqual(len(st_b_after["tasks"]), 1)
            self.assertEqual(st_b_after["tasks"][0]["id"], task_b["id"])
            backend.close()

    def test_http_health_isolation_sandbox_blocking_and_exception_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = StubCloudGateway()
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "http-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
            )
            backend.verify_and_save_app_id("115-open-884210")
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "115-http-user",
                "accountName": "敏感账号昵称不应出现在探活端口",
                "accessToken": "tok-http-1",
            }
            backend.poll_qr_session()

            # 1. Health-only TCP listener on `/api/status` (spec.json healthPath) MUST NOT leak business data!
            health_srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                user_id="u10001",
                health_only=True,
            )
            th = threading.Thread(target=health_srv.serve_forever, daemon=True)
            th.start()
            try:
                h_base = f"http://127.0.0.1:{health_srv.server_address[1]}"
                with urllib.request.urlopen(f"{h_base}/api/status", timeout=5) as r_h:
                    h_body = r_h.read().decode("utf-8")
                    h_json = json.loads(h_body)
                self.assertEqual(h_json, {"ok": True, "service": "xiaomi-115sync"})
                self.assertNotIn("115-open-884210", h_body)
                self.assertNotIn("敏感账号昵称", h_body)
            finally:
                health_srv.shutdown()
                health_srv.server_close()

            # 2. Full Zero-Trust API server: session + CSRF + DataPoolSandbox + exception probe
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            api_srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            ta = threading.Thread(target=api_srv.serve_forever, daemon=True)
            ta.start()
            try:
                base = f"http://127.0.0.1:{api_srv.server_address[1]}/plugin/u10001/115sync"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                    },
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                auth_headers = {
                    "Content-Type": "application/json",
                    "X-115sync-Session": sess_tok,
                    "X-CSRF-Token": csrf,
                }

                # Reject /etc system partition path on task creation
                st_http = backend.get_status()
                bad_task_req = urllib.request.Request(
                    f"{base}/api/tasks",
                    data=json.dumps(
                        {
                            "name": "越权同步",
                            "direction": "upload",
                            "nasPath": "/etc",
                            "cloudPath": "/Leak",
                            "expectedAccountId": st_http["activeAccount"]["accountId"],
                            "expectedSessionEpoch": st_http["sessionEpoch"],
                        }
                    ).encode("utf-8"),
                    headers=auth_headers,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_etc:
                    urllib.request.urlopen(bad_task_req, timeout=5)
                self.assertEqual(ctx_etc.exception.code, 403)
                ctx_etc.exception.close()

                # Verify 3 exception states via health-check endpoint
                for gw_err, expected_exc in (
                    ("auth_expired", "auth_expired"),
                    ("invalid_app_id", "app_id_invalid"),
                    ("network_error", "network_unreachable"),
                ):
                    gw.health_error = gw_err
                    hc_req = urllib.request.Request(
                        f"{base}/api/auth/health-check",
                        data=b"{}",
                        headers=auth_headers,
                        method="POST",
                    )
                    with urllib.request.urlopen(hc_req, timeout=5) as r_hc:
                        hc_json = json.loads(r_hc.read().decode("utf-8"))
                    self.assertEqual(hc_json["phase"], "exception")
                    self.assertEqual(hc_json["exceptionType"], expected_exc)
            finally:
                backend.close()
                api_srv.shutdown()
                api_srv.server_close()

    def test_real_115_open_protocol_resumable_upload_download_and_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            pkce_challenges: dict[str, str] = {}
            folders_by_path: dict[str, str] = {"/": "0", "/CloudBackup/Docs": "cid-docs-1"}
            folder_seq = [100]
            oss_parts: dict[tuple[str, int], bytes] = {}
            oss_completed_objects: dict[str, bytes] = {}
            oss_part_put_history: list[tuple[str, int]] = []
            sign_challenged_files: set[str] = set()
            fail_upload_part2_once = [True]
            fail_oss_callback_with_200_error = [False]
            fail_download_after_first_chunk = [True]
            range_headers_seen: list[str] = []

            download_payload = b"A" * 65536 + b"B" * 40000  # 105,536 B
            download_sha1 = hashlib.sha1(download_payload).hexdigest().upper()
            server_addr_holder: list[str] = []

            class Fake115OpenHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/get/status/":
                        if (
                            (qs.get("uid") or [""])[0] != "115-qr-uid-001"
                            or (qs.get("time") or [""])[0] != "1700000000"
                            or (qs.get("sign") or [""])[0] != "sig-001"
                        ):
                            self._send_json_bytes(200, {"state": 0, "code": 40101017, "message": "bad sign"})
                            return
                        self._send_json_bytes(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if parsed.path == "/open/user/info":
                        if self.headers.get("Authorization") != "Bearer real-115-token-xyz":
                            self._send_json_bytes(401, {"state": False, "code": 40140125, "message": "bad token"})
                            return
                        self._send_json_bytes(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "message": "",
                                "data": {
                                    "user_id": "115-real-owner",
                                    "user_name": "实机验证账号",
                                    "rt_space_info": {
                                        "all_use": {"size": 1024, "size_format": "1.0 KB"},
                                        "all_total": {"size": 1099511627776, "size_format": "1.0 TB"},
                                    },
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/upload/get_token":
                        self._send_json_bytes(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "message": "",
                                "data": {
                                    "endpoint": server_addr_holder[0],
                                    "AccessKeyId": "STS.testAk115",
                                    "AccessKeySecret": "testSkSecret115",
                                    "SecurityToken": "sts-tok-115",
                                    "expiration": "2026-12-31T00:00:00Z",
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/ufile/files":
                        cid = (qs.get("cid") or [""])[0]
                        if cid == "cid-docs-1":
                            self._send_json_bytes(
                                200,
                                {
                                    "state": True,
                                    "code": 0,
                                    "count": 1,
                                    "data": [
                                        {
                                            "fid": "fid-doc-bin-1",
                                            "fc": "1",
                                            "fn": "remote-archive.bin",
                                            "fs": len(download_payload),
                                            "pc": "pick-doc-bin-1",
                                            "sha1": download_sha1,
                                            "fta": "1",
                                        }
                                    ],
                                },
                            )
                            return
                        self._send_json_bytes(200, {"state": True, "code": 0, "count": 0, "data": []})
                        return
                    if parsed.path == "/cdn/115/fid-doc-bin-1":
                        # 115 CDN requires matching User-Agent from `ufile/downurl`
                        if not self.headers.get("User-Agent"):
                            self._send_json_bytes(403, {"error": "ua_mismatch"})
                            return
                        rng = self.headers.get("Range", "")
                        range_headers_seen.append(rng)
                        if rng.startswith("bytes="):
                            start_idx = int(rng.split("=", 1)[1].split("-", 1)[0])
                            slice_bytes = download_payload[start_idx:]
                            self.send_response(206)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(slice_bytes)))
                            self.end_headers()
                            self.wfile.write(slice_bytes)
                            return
                        if fail_download_after_first_chunk[0]:
                            first_chunk = download_payload[:65536]
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(first_chunk)))
                            self.end_headers()
                            self.wfile.write(first_chunk)
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(download_payload)))
                        self.end_headers()
                        self.wfile.write(download_payload)
                        return
                    self._send_json_bytes(404, {"state": False, "code": 404, "message": "not_found"})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length)
                    # Verify OSS V1 signature header + STS token header
                    auth_hdr = self.headers.get("Authorization", "")
                    if not auth_hdr.startswith("OSS STS.testAk115:") or self.headers.get("x-oss-security-token") != "sts-tok-115":
                        self._send_json_bytes(403, {"error": "oss_signature_denied"})
                        return
                    part_num = int((qs.get("partNumber") or ["1"])[0])
                    upload_id = (qs.get("uploadId") or [""])[0]
                    if part_num == 2 and fail_upload_part2_once[0]:
                        fail_upload_part2_once[0] = False
                        self.send_response(503)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    oss_parts[(upload_id, part_num)] = chunk
                    oss_part_put_history.append((upload_id, part_num))
                    etag = f'"{hashlib.md5(chunk).hexdigest()}"'
                    self.send_response(200)
                    self.send_header("ETag", etag)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_POST(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    length = int(self.headers.get("Content-Length", "0"))
                    raw_bytes = self.rfile.read(length)
                    raw = raw_bytes.decode("utf-8", errors="replace")
                    form = {k: v[0] for k, v in urllib.parse.parse_qs(raw, keep_blank_values=True).items()}

                    if parsed.path == "/open/authDeviceCode":
                        uid = "115-qr-uid-001"
                        pkce_challenges[uid] = form.get("code_challenge", "")
                        self._send_json_bytes(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "uid": uid,
                                    "time": 1700000000,
                                    "sign": "sig-001",
                                    "qrcode": "https://qrcode.115.com/scan/real",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/deviceCodeToToken":
                        uid = form.get("uid", "")
                        verifier = form.get("code_verifier", "")
                        expected_chal = pkce_challenges.get(uid, "")
                        actual_chal = base64.b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii")
                        if not expected_chal or actual_chal != expected_chal:
                            self._send_json_bytes(400, {"state": 0, "code": 40140120, "message": "pkce mismatch"})
                            return
                        # Authentic 115 `deviceCodeToToken` returns token inside `data` without `user_id` -> adapter fetches `/open/user/info`!
                        self._send_json_bytes(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "access_token": "real-115-token-xyz",
                                    "refresh_token": "real-115-refresh-xyz",
                                    "expires_in": 7200,
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/refreshToken":
                        self._send_json_bytes(
                            200,
                            {"state": 0, "code": 40140116, "message": "refresh_token expired", "data": {}},
                        )
                        return
                    if parsed.path == "/open/folder/get_info":
                        p = form.get("path", "")
                        if p in folders_by_path:
                            self._send_json_bytes(
                                200,
                                {"state": True, "code": 0, "data": {"file_id": folders_by_path[p], "file_category": "0"}},
                            )
                        else:
                            self._send_json_bytes(200, {"state": True, "code": 0, "data": []})
                        return
                    if parsed.path == "/open/folder/add":
                        pid = form.get("pid", "0")
                        fname = form.get("file_name", "")
                        parent_path = next((k for k, v in folders_by_path.items() if v == pid), "/")
                        full_p = f"{parent_path.rstrip('/')}/{fname}"
                        folder_seq[0] += 1
                        new_cid = f"cid-{folder_seq[0]}"
                        folders_by_path[full_p] = new_cid
                        self._send_json_bytes(
                            200,
                            {"state": True, "code": 0, "data": {"file_id": new_cid, "file_name": fname}},
                        )
                        return
                    if parsed.path == "/open/upload/init":
                        fname = form.get("file_name", "")
                        fsize = int(form.get("file_size") or "0")
                        target = form.get("target", "")
                        assert target.startswith("U_1_")
                        # Exercise 115 `status=6` secondary range SHA-1 challenge on files >= 64 bytes!
                        if fsize >= 64 and fname not in sign_challenged_files and not form.get("sign_val"):
                            sign_challenged_files.add(fname)
                            self._send_json_bytes(
                                200,
                                {
                                    "state": True,
                                    "code": 0,
                                    "data": {
                                        "status": 6,
                                        "sign_key": "sign-key-77",
                                        "sign_check": "0-31",
                                    },
                                },
                            )
                            return
                        obj_key = f"115obj/{target}/{fname}"
                        self._send_json_bytes(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": {
                                    "status": 1,
                                    "pick_code": f"pc-{fname}",
                                    "bucket": "115-oss-bucket",
                                    "object": obj_key,
                                    "callback": {
                                        "callback": json.dumps({"callbackUrl": "https://proapi.115.com/cb"}),
                                        "callback_var": json.dumps({"x:pick_code": f"pc-{fname}"}),
                                    },
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/upload/resume":
                        target = form.get("target", "")
                        pc = form.get("pick_code", "")
                        fname = pc.removeprefix("pc-")
                        self._send_json_bytes(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": {
                                    "pick_code": pc,
                                    "target": target,
                                    "bucket": "115-oss-bucket",
                                    "object": f"115obj/{target}/{fname}",
                                    "callback": [
                                        {
                                            "callback": json.dumps({"callbackUrl": "https://proapi.115.com/cb"}),
                                            "callback_var": json.dumps({"x:pick_code": pc}),
                                        }
                                    ],
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/ufile/downurl":
                        pc = form.get("pick_code", "")
                        if pc == "pick-doc-bin-1":
                            self._send_json_bytes(
                                200,
                                {
                                    "state": True,
                                    "code": 0,
                                    "data": {
                                        "fid-doc-bin-1": {
                                            "file_name": "remote-archive.bin",
                                            "file_size": len(download_payload),
                                            "pick_code": pc,
                                            "sha1": download_sha1,
                                            "url": {"url": f"{server_addr_holder[0]}/cdn/115/fid-doc-bin-1"},
                                        }
                                    },
                                },
                            )
                            return
                    if parsed.path.startswith("/115-oss-bucket/"):
                        obj_key = urllib.parse.unquote(parsed.path.removeprefix("/115-oss-bucket/"))
                        if "uploads" in qs or parsed.query == "uploads":
                            up_id = f"oss-up-{len(oss_completed_objects) + 1}"
                            xml_out = (
                                '<?xml version="1.0" encoding="UTF-8"?>'
                                '<InitiateMultipartUploadResult xmlns="http://doc.oss-cn-hangzhou.aliyuncs.com">'
                                f"<Bucket>115-oss-bucket</Bucket><Key>{obj_key}</Key><UploadId>{up_id}</UploadId>"
                                "</InitiateMultipartUploadResult>"
                            ).encode("utf-8")
                            self.send_response(200)
                            self.send_header("Content-Type", "application/xml")
                            self.send_header("Content-Length", str(len(xml_out)))
                            self.end_headers()
                            self.wfile.write(xml_out)
                            return
                        if "uploadId" in qs:
                            # Require OSS callback headers on CompleteMultipartUpload!
                            if not self.headers.get("x-oss-callback") or not self.headers.get("x-oss-callback-var"):
                                self._send_json_bytes(400, {"state": False, "code": 400, "message": "missing callback"})
                                return
                            up_id = qs["uploadId"][0]
                            if fail_oss_callback_with_200_error[0]:
                                self._send_json_bytes(
                                    200,
                                    {"state": False, "code": 40100000, "message": "authorization rejected"},
                                )
                                return
                            xml_root = ET.fromstring(raw)
                            assembled = bytearray()
                            for p_el in xml_root.findall("Part"):
                                pn = int(p_el.findtext("PartNumber") or "0")
                                assembled.extend(oss_parts[(up_id, pn)])
                            oss_completed_objects[obj_key] = bytes(assembled)
                            self._send_json_bytes(
                                200,
                                {
                                    "state": True,
                                    "code": 0,
                                    "message": "",
                                    "data": {"file_id": f"fid-{obj_key}", "sha1": hashlib.sha1(assembled).hexdigest().upper()},
                                },
                            )
                            return
                    self._send_json_bytes(404, {"state": False, "code": 404, "message": "not_found"})

            cloud_srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake115OpenHandler)
            server_addr_holder.append(f"http://127.0.0.1:{cloud_srv.server_address[1]}")
            threading.Thread(target=cloud_srv.serve_forever, daemon=True).start()
            now_ref = [1_700_000_000.0]
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "real-115-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=5.0,
                    api_base_overrides={"115sync": server_addr_holder[0]},
                    upload_part_bytes=65536,
                ),
                wall_clock=lambda: now_ref[0],
                start_workers=True,
                scheduler_poll_sec=0.08,
            )
            try:
                backend.verify_and_save_app_id("115-real-appid-01")
                st_auth = backend.poll_qr_session()
                self.assertEqual(st_auth["activeAccount"]["accountId"], "115-real-owner")
                self.assertEqual(st_auth["activeAccount"]["quotaUsedText"], "1.0 KB")

                # 1. Multipart 115 + OSS upload: fails on Part 2 once -> saves checkpoint -> `resume` calls `/open/upload/resume` and uploads ONLY Part 2!
                photos_host = pool_mount / "u10001" / "data" / "Photos"
                photos_host.mkdir(parents=True, exist_ok=True)
                local_photo_bytes = b"P" * 65536 + b"Q" * 29464  # 95,000 B -> 2 parts (65536 + 29464)
                (photos_host / "vacation.raw").write_bytes(local_photo_bytes)

                up_task = backend.create_task(
                    name="115真实OSS分块上传",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/CloudBackup/Photos",
                    schedule="manual",
                )
                backend.mutate_task(task_id=up_task["id"], action="run_now")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_up = next(t for t in backend.get_status()["tasks"] if t["id"] == up_task["id"])
                    if cur_up["status"] == "paused" and cur_up["checkpointOffsetBytes"] == 65536:
                        break
                    time.sleep(0.05)
                self.assertEqual(cur_up["status"], "paused")
                self.assertEqual(cur_up["checkpointOffsetBytes"], 65536)
                self.assertEqual([pn for _, pn in oss_part_put_history], [1])

                # Resume upload: First verify HTTP 200 OSS callback business error fails closed & keeps upload session!
                fail_oss_callback_with_200_error[0] = True
                backend.check_connection_health()
                backend.mutate_task(task_id=up_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    st_cb_err = backend.get_status()
                    cur_up = next(t for t in st_cb_err["tasks"] if t["id"] == up_task["id"])
                    if cur_up["status"] == "paused" and st_cb_err["exceptionType"] == "auth_expired":
                        break
                    time.sleep(0.05)
                self.assertFalse(cur_up["serverConfirmedCompleted"])
                self.assertEqual(cur_up["status"], "paused")
                self.assertEqual(st_cb_err["exceptionType"], "auth_expired")

                # Clear callback error and resume again -> Parts 1 & 2 are ALREADY uploaded, so 0 duplicate PUTs occur and callback finalizes!
                fail_oss_callback_with_200_error[0] = False
                backend.check_connection_health()
                backend.mutate_task(task_id=up_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_up = next(t for t in backend.get_status()["tasks"] if t["id"] == up_task["id"])
                    if cur_up["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_up["serverConfirmedCompleted"])
                self.assertEqual([pn for _, pn in oss_part_put_history], [1, 2])
                photos_cid = folders_by_path["/CloudBackup/Photos"]
                self.assertEqual(
                    oss_completed_objects[f"115obj/U_1_{photos_cid}/vacation.raw"],
                    local_photo_bytes,
                )

                # 2. Authentic 115 download (`folder/get_info` -> `ufile/files` -> `ufile/downurl` -> CDN Range GET + SHA-1 verify)
                dl_task = backend.create_task(
                    name="115真实断点下载",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/CloudBackup/Docs",
                    schedule="manual",
                )
                backend.mutate_task(task_id=dl_task["id"], action="run_now")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_dl = next(t for t in backend.get_status()["tasks"] if t["id"] == dl_task["id"])
                    if cur_dl["status"] == "paused" and cur_dl["checkpointOffsetBytes"] == 65536:
                        break
                    time.sleep(0.05)
                self.assertEqual(cur_dl["status"], "paused")
                self.assertEqual(cur_dl["checkpointOffsetBytes"], 65536)

                fail_download_after_first_chunk[0] = False
                backend.check_connection_health()
                backend.mutate_task(task_id=dl_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_dl = next(t for t in backend.get_status()["tasks"] if t["id"] == dl_task["id"])
                    if cur_dl["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_dl["serverConfirmedCompleted"])
                self.assertIn("bytes=65536-", range_headers_seen)
                downloaded_file = pool_mount / "u10001" / "data" / "Documents" / "remote-archive.bin"
                self.assertEqual(downloaded_file.read_bytes(), download_payload)

                # 3. Periodic scheduler (`1h`) dispatches real 115 OSS upload automatically when clock advances
                sched_host = pool_mount / "u10001" / "data" / "ScheduledSet"
                sched_host.mkdir(parents=True, exist_ok=True)
                (sched_host / "hourly-note.txt").write_bytes(b"scheduled-sync-payload")
                sched_task = backend.create_task(
                    name="每小时自动同步",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/ScheduledSet",
                    cloud_path="/CloudBackup/Hourly",
                    schedule="1h",
                )
                time.sleep(0.15)
                self.assertEqual(
                    next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])["status"],
                    "queued",
                )
                now_ref[0] += 3605.0
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_sched = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                    if cur_sched["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_sched["serverConfirmedCompleted"])
                hourly_cid = folders_by_path["/CloudBackup/Hourly"]
                self.assertEqual(
                    oss_completed_objects[f"115obj/U_1_{hourly_cid}/hourly-note.txt"],
                    b"scheduled-sync-payload",
                )
            finally:
                backend.close()
                cloud_srv.shutdown()
                cloud_srv.server_close()

    def test_real_aliyundrive_open_protocol_resumable_upload_and_download(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            ali_folders: dict[tuple[str, str], str] = {("root", "AliBackup"): "fld-ali-backup", ("fld-ali-backup", "Docs"): "fld-ali-docs"}
            ali_folder_seq = [500]
            ali_uploads: dict[str, dict[str, Any]] = {}
            ali_completed_files: dict[str, bytes] = {}
            ali_put_history: list[tuple[str, int]] = []
            fail_ali_part2_once = [True]
            ali_range_seen: list[str] = []

            doc_page1_bytes = b"M" * 65536 + b"N" * 12000  # 77,536 B
            doc_page2_bytes = b"Z" * 1024
            server_url_ref: list[str] = []

            class FakeAliyunDriveOpenHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/oauth/qrcode/ali-sid-001/status":
                        self._send_json_bytes(200, {"status": "LoginSuccess", "authCode": "ali-auth-code-77"})
                        return
                    if parsed.path.startswith("/oss-alipan/download/"):
                        fid = parsed.path.rsplit("/", 1)[-1]
                        # Presigned OSS download URLs MUST NOT carry OpenAPI Bearer token
                        if self.headers.get("Authorization"):
                            self._send_json_bytes(403, {"code": "InvalidArgument", "message": "unexpected auth header"})
                            return
                        blob = doc_page1_bytes if fid == "ali-doc-1" else doc_page2_bytes
                        rng = self.headers.get("Range", "")
                        ali_range_seen.append(rng)
                        if rng.startswith("bytes="):
                            start_idx = int(rng.split("=", 1)[1].split("-", 1)[0])
                            slice_b = blob[start_idx:]
                            self.send_response(206)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(slice_b)))
                            self.end_headers()
                            self.wfile.write(slice_b)
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(blob)))
                        self.end_headers()
                        self.wfile.write(blob)
                        return
                    self._send_json_bytes(404, {"code": "NotFound", "message": "not found"})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length)
                    # Presigned OSS upload URLs MUST NOT leak OpenAPI Bearer token
                    if self.headers.get("Authorization"):
                        self._send_json_bytes(403, {"code": "InvalidArgument", "message": "unexpected auth header"})
                        return
                    parts = parsed.path.strip("/").split("/")
                    # /oss-alipan/upload/<upload_id>/<part_num>
                    up_id, p_num = parts[2], int(parts[3])
                    if p_num == 2 and fail_ali_part2_once[0]:
                        fail_ali_part2_once[0] = False
                        self.send_response(502)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    ali_uploads[up_id]["parts"][p_num] = chunk
                    ali_put_history.append((up_id, p_num))
                    self.send_response(200)
                    self.send_header("ETag", f'"{hashlib.md5(chunk).hexdigest()}"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json_bytes(
                            200,
                            {
                                "sid": "ali-sid-001",
                                "qrCodeUrl": "https://openapi.alipan.com/qr/ali-sid-001",
                                "expires_in": 300,
                            },
                        )
                        return
                    if self.path == "/oauth/access_token":
                        assert body.get("grant_type") == "authorization_code"
                        assert body.get("code") == "ali-auth-code-77"
                        assert bool(body.get("code_verifier"))
                        self._send_json_bytes(
                            200,
                            {
                                "access_token": "ali-real-access-tok",
                                "refresh_token": "ali-real-refresh-tok",
                                "expires_in": 7200,
                            },
                        )
                        return

                    if self.headers.get("Authorization") != "Bearer ali-real-access-tok":
                        self._send_json_bytes(401, {"code": "AccessTokenInvalid", "message": "invalid token"})
                        return

                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json_bytes(
                            200,
                            {
                                "user_id": "ali-real-owner",
                                "nick_name": "阿里云盘实测机主",
                                "default_drive_id": "drv-1001",
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        assert body.get("drive_id") == "drv-1001"
                        if body.get("file_path") == "/AliBackup/Docs":
                            self._send_json_bytes(200, {"file_id": "fld-ali-docs", "type": "folder", "name": "Docs"})
                        else:
                            self._send_json_bytes(400, {"code": "NotFound.File", "message": "not found"})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        assert body.get("drive_id") == "drv-1001"
                        if body.get("type") == "folder":
                            key = (body["parent_file_id"], body["name"])
                            if key not in ali_folders:
                                ali_folder_seq[0] += 1
                                ali_folders[key] = f"fld-{ali_folder_seq[0]}"
                            self._send_json_bytes(200, {"file_id": ali_folders[key], "type": "folder"})
                            return
                        up_id = f"ali-up-{len(ali_uploads) + 1}"
                        fid = f"ali-file-{len(ali_uploads) + 1}"
                        ali_uploads[up_id] = {"file_id": fid, "name": body["name"], "parts": {}}
                        p_list = [
                            {
                                "part_number": p["part_number"],
                                "upload_url": f"{server_url_ref[0]}/oss-alipan/upload/{up_id}/{p['part_number']}",
                            }
                            for p in body.get("part_info_list") or []
                        ]
                        self._send_json_bytes(
                            200,
                            {"file_id": fid, "upload_id": up_id, "part_info_list": p_list},
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/getUploadUrl":
                        up_id = body["upload_id"]
                        p_list = [
                            {
                                "part_number": p["part_number"],
                                "upload_url": f"{server_url_ref[0]}/oss-alipan/upload/{up_id}/{p['part_number']}",
                            }
                            for p in body.get("part_info_list") or []
                        ]
                        self._send_json_bytes(200, {"file_id": body["file_id"], "upload_id": up_id, "part_info_list": p_list})
                        return
                    if self.path == "/adrive/v1.0/openFile/complete":
                        up_rec = ali_uploads[body["upload_id"]]
                        joined = b"".join(b for _, b in sorted(up_rec["parts"].items()))
                        ali_completed_files[up_rec["name"]] = joined
                        self._send_json_bytes(200, {"file_id": body["file_id"], "name": up_rec["name"], "size": len(joined)})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        assert body.get("drive_id") == "drv-1001"
                        assert body.get("parent_file_id") == "fld-ali-docs"
                        if not body.get("marker"):
                            self._send_json_bytes(
                                200,
                                {
                                    "items": [
                                        {
                                            "file_id": "ali-doc-1",
                                            "parent_file_id": "fld-ali-docs",
                                            "name": "alpha.bin",
                                            "type": "file",
                                            "size": len(doc_page1_bytes),
                                            "content_hash": hashlib.sha1(doc_page1_bytes).hexdigest(),
                                            "content_hash_name": "sha1",
                                        }
                                    ],
                                    "next_marker": "page-2",
                                },
                            )
                        else:
                            self._send_json_bytes(
                                200,
                                {
                                    "items": [
                                        {
                                            "file_id": "ali-doc-2",
                                            "parent_file_id": "fld-ali-docs",
                                            "name": "beta.bin",
                                            "type": "file",
                                            "size": len(doc_page2_bytes),
                                            "content_hash": hashlib.sha1(doc_page2_bytes).hexdigest(),
                                            "content_hash_name": "sha1",
                                        }
                                    ],
                                    "next_marker": "",
                                },
                            )
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = body["file_id"]
                        self._send_json_bytes(200, {"url": f"{server_url_ref[0]}/oss-alipan/download/{fid}"})
                        return
                    self._send_json_bytes(404, {"code": "NotFound", "message": "unknown endpoint"})

            ali_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeAliyunDriveOpenHandler)
            server_url_ref.append(f"http://127.0.0.1:{ali_srv.server_address[1]}")
            threading.Thread(target=ali_srv.serve_forever, daemon=True).start()
            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=root / "real-ali-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=5.0,
                    api_base_overrides={"aliyundrivesync": server_url_ref[0]},
                    upload_part_bytes=65536,
                ),
                start_workers=True,
                scheduler_poll_sec=0.5,
            )
            try:
                issued = backend.verify_and_save_app_id("ali-real-appid-01")
                self.assertEqual(issued["qrUrl"], "https://www.aliyundrive.com/o/oauth/authorize?sid=ali-sid-001")
                st_conn = backend.poll_qr_session()
                self.assertEqual(st_conn["activeAccount"]["accountId"], "ali-real-owner")

                # 1. Resumable AliyunDrive multipart upload (`create` -> `PUT` Part 1 -> Part 2 fails -> `getUploadUrl` Part 2 -> `complete`)
                up_dir = pool_mount / "u10001" / "data" / "Photos"
                up_dir.mkdir(parents=True, exist_ok=True)
                ali_payload = b"U" * 65536 + b"V" * 18000
                (up_dir / "alipan-movie.mp4").write_bytes(ali_payload)
                up_task = backend.create_task(
                    name="阿里云盘分片续传上传",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/AliBackup/Movies",
                    schedule="manual",
                )
                backend.mutate_task(task_id=up_task["id"], action="run_now")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_up = next(t for t in backend.get_status()["tasks"] if t["id"] == up_task["id"])
                    if cur_up["status"] == "paused" and cur_up["checkpointOffsetBytes"] == 65536:
                        break
                    time.sleep(0.05)
                self.assertEqual(cur_up["status"], "paused")
                self.assertEqual([pn for _, pn in ali_put_history], [1])

                backend.check_connection_health()
                backend.mutate_task(task_id=up_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_up = next(t for t in backend.get_status()["tasks"] if t["id"] == up_task["id"])
                    if cur_up["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_up["serverConfirmedCompleted"])
                # Part 1 was NOT re-uploaded on resume; `getUploadUrl` refreshed Part 2 URL and completed!
                self.assertEqual([pn for _, pn in ali_put_history], [1, 2])
                self.assertEqual(ali_completed_files["alipan-movie.mp4"], ali_payload)

                # 2. Paginated AliyunDrive download (`get_by_path` -> 2-page `openFile/list` -> `getDownloadUrl` -> Range resume)
                dl_task = backend.create_task(
                    name="阿里云盘分页断点下载",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/AliBackup/Docs",
                    schedule="manual",
                )
                # Pre-create a 65,536-byte partial file + identity-bound ledger entry + checkpoint to verify Range resume on `alpha.bin`
                backend.create_tracked_partial_artifact(
                    task_id=dl_task["id"],
                    filename="alpha.bin",
                    content=doc_page1_bytes[:65536],
                    in_nas_dir=True,
                )
                ali_partials_dir = (
                    root
                    / "real-ali-state"
                    / "accounts"
                    / backend._account_storage_slug("ali-real-owner")
                    / "partials"
                )
                TransferIoGuard().save_transfer_ledger(
                    {
                        "direction": "download",
                        "completedFiles": {},
                        "partialFiles": {
                            "alpha.bin": {
                                "fileId": "ali-doc-1",
                                "size": len(doc_page1_bytes),
                                "sha1": hashlib.sha1(doc_page1_bytes).hexdigest().lower(),
                            }
                        },
                    },
                    upload_state_factory=lambda k: ali_partials_dir / f"{dl_task['id']}-{k}.upload-session.json",
                )
                backend.update_worker_progress(
                    worker_epoch=backend.current_epoch(),
                    account_id="ali-real-owner",
                    task_id=dl_task["id"],
                    percent=40,
                    offset_bytes=65536,
                )
                backend.mutate_task(task_id=dl_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_dl = next(t for t in backend.get_status()["tasks"] if t["id"] == dl_task["id"])
                    if cur_dl["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_dl["serverConfirmedCompleted"])
                self.assertIn("bytes=65536-", ali_range_seen)
                docs_host = pool_mount / "u10001" / "data" / "Documents"
                self.assertEqual((docs_host / "alpha.bin").read_bytes(), doc_page1_bytes)
                self.assertEqual((docs_host / "beta.bin").read_bytes(), doc_page2_bytes)
            finally:
                backend.close()
                ali_srv.shutdown()
                ali_srv.server_close()

    def test_stale_qr_poll_discarded_after_concurrent_app_id_switch_or_qr_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entered_poll = threading.Event()
            release_poll = threading.Event()

            class RacingQrGateway(StubCloudGateway):
                def __init__(self) -> None:
                    super().__init__()
                    self.block_token: str | None = None

                def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
                    if self.block_token and qr_code_token == self.block_token:
                        entered_poll.set()
                        release_poll.wait(timeout=5.0)
                    return super().poll_device_auth(provider_id, app_id, qr_code_token)

            gw = RacingQrGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "race-state",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                # 1. Start QR session on App ID 1 ("115-open-884210")
                st1 = backend.verify_and_save_app_id("115-open-884210")
                old_qr_tok = st1["qrCodeToken"]
                gw.block_token = old_qr_tok
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "stale-old-app-acct",
                    "accountName": "旧App账号不应串入新App",
                    "accessToken": "stale-tok-old-app",
                    "refreshToken": "stale-ref-old-app",
                }

                poll_outcome: list[dict[str, Any]] = []
                t_poll = threading.Thread(target=lambda: poll_outcome.append(backend.poll_qr_session()))
                t_poll.start()
                self.assertTrue(entered_poll.wait(timeout=5.0))

                # While Thread 1 is blocked inside unlocked poll_device_auth, user switches App ID to "115-open-999111"!
                st2 = backend.verify_and_save_app_id("115-open-999111")
                new_qr_tok = st2["qrCodeToken"]
                self.assertNotEqual(new_qr_tok, old_qr_tok)

                release_poll.set()
                t_poll.join(timeout=5.0)
                self.assertEqual(len(poll_outcome), 1)
                self.assertEqual(poll_outcome[0]["pollStatus"], "stale")

                # State MUST still reflect App ID 2 in qr_connecting with NO stale account logged in!
                cur = backend.get_status()
                self.assertEqual(cur["savedAppId"], "115-open-999111")
                self.assertEqual(cur["phase"], "qr_connecting")
                self.assertEqual(cur["qrCodeToken"], new_qr_tok)
                self.assertIsNone(cur["activeAccount"])

                # 2. Same race when user refreshes QR code (`start_qr_session`) on the SAME App ID!
                entered_poll.clear()
                release_poll.clear()
                gw.block_token = new_qr_tok
                gw.next_poll_result = {"status": "expired"}

                poll_outcome2: list[dict[str, Any]] = []
                t_poll2 = threading.Thread(target=lambda: poll_outcome2.append(backend.poll_qr_session()))
                t_poll2.start()
                self.assertTrue(entered_poll.wait(timeout=5.0))

                st3 = backend.start_qr_session()
                refreshed_qr_tok = st3["qrCodeToken"]
                self.assertNotEqual(refreshed_qr_tok, new_qr_tok)

                release_poll.set()
                t_poll2.join(timeout=5.0)
                self.assertEqual(poll_outcome2[0]["pollStatus"], "stale")
                cur2 = backend.get_status()
                self.assertEqual(cur2["qrCodeToken"], refreshed_qr_tok)
                self.assertFalse(cur2["qrExpired"])
            finally:
                backend.close()

    def test_http_200_provider_business_errors_fail_closed_and_preserve_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            # Exact Round-2 reproducer: HTTP 200 carrying `{"state":false,"code":40100000,"message":"authorization rejected"}`
            # and malformed `{}` missing-field responses MUST NEVER be treated as completed or empty-folder success!
            http_200_mode = ["auth_rejected"]  # "auth_rejected" | "missing_schema"

            class BusinessErrorOn200Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: Any) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def _business_payload(self) -> dict[str, Any]:
                    if http_200_mode[0] == "auth_rejected":
                        return {"state": False, "code": 40100000, "message": "authorization rejected"}
                    return {"unexpected": "no_state_or_items_field"}

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/qr-biz-err-1/status":
                        self._send_json_bytes(200, {"status": "LoginSuccess", "authCode": "biz-err-auth-code-1"})
                        return
                    if self.path.startswith("/get/status/"):
                        self._send_json_bytes(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    self._send_json_bytes(200, self._business_payload())

                def do_PUT(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 0:
                        self.rfile.read(length)
                    self._send_json_bytes(200, self._business_payload())

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 0:
                        self.rfile.read(length)
                    if self.path in ("/open/authDeviceCode", "/oauth/authorize/qrcode"):
                        self._send_json_bytes(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "uid": "qr-biz-err-1",
                                    "time": 1700000001,
                                    "sign": "sig-biz-err-1",
                                    "qrcode": "https://qrcode.example.com/1",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path == "/open/deviceCodeToToken":
                        self._send_json_bytes(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "access_token": "tok-biz-err-1",
                                    "refresh_token": "ref-biz-err-1",
                                    "user_id": "biz-err-acct",
                                    "user_name": "业务错误防误判测试账号",
                                },
                            },
                        )
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json_bytes(
                            200,
                            {
                                "access_token": "tok-biz-err-1",
                                "refresh_token": "ref-biz-err-1",
                                "user_id": "biz-err-acct",
                                "user_name": "业务错误防误判测试账号",
                            },
                        )
                        return
                    self._send_json_bytes(200, self._business_payload())

            err_srv = ThreadingHTTPServer(("127.0.0.1", 0), BusinessErrorOn200Handler)
            threading.Thread(target=err_srv.serve_forever, daemon=True).start()
            srv_url = f"http://127.0.0.1:{err_srv.server_address[1]}"
            try:
                for provider_id, app_id in (
                    ("115sync", "115-biz-err-001"),
                    ("aliyundrivesync", "ali-biz-err-001"),
                ):
                    with self.subTest(provider=provider_id):
                        backend = CloudSyncBackend(
                            provider_id=provider_id,
                            state_dir=root / f"biz-state-{provider_id}",
                            pool_mount=pool_mount,
                            owner_id="u10001",
                            gateway=RealHttpCloudProviderGateway(
                                timeout_sec=3.0,
                                api_base_overrides={provider_id: srv_url},
                            ),
                            start_workers=True,
                            scheduler_poll_sec=0.5,
                        )
                        try:
                            backend.verify_and_save_app_id(app_id)
                            backend.poll_qr_session()
                            photos_dir = pool_mount / "u10001" / "data" / "Photos"
                            photos_dir.mkdir(parents=True, exist_ok=True)
                            (photos_dir / "must-not-fake-complete.bin").write_bytes(b"X" * 8192)

                            up_task = backend.create_task(
                                name="HTTP200错误上传测试",
                                direction="upload",
                                nas_path="/nas/pool0/u10001/data/Photos",
                                cloud_path="/CloudErr/Upload",
                                schedule="manual",
                            )
                            dl_task = backend.create_task(
                                name="HTTP200错误下载测试",
                                direction="download",
                                nas_path="/nas/pool0/u10001/data/Documents",
                                cloud_path="/CloudErr/Download",
                                schedule="manual",
                            )
                            # Seed a non-zero checkpoint before starting so we verify checkpoints are preserved on error!
                            epoch = backend.current_epoch()
                            backend.update_worker_progress(
                                worker_epoch=epoch,
                                account_id="biz-err-acct",
                                task_id=dl_task["id"],
                                percent=35,
                                offset_bytes=4096,
                            )

                            for mode, expected_exc in (
                                ("auth_rejected", "auth_expired"),
                                ("missing_schema", "network_unreachable"),
                            ):
                                http_200_mode[0] = mode
                                backend.mutate_task(task_id=up_task["id"], action="run_now")
                                deadline = time.monotonic() + 4.0
                                while time.monotonic() < deadline:
                                    st = backend.get_status()
                                    cur_up = next(t for t in st["tasks"] if t["id"] == up_task["id"])
                                    if cur_up["status"] == "paused":
                                        break
                                    time.sleep(0.03)
                                self.assertFalse(cur_up["serverConfirmedCompleted"])
                                self.assertEqual(cur_up["status"], "paused")
                                self.assertEqual(st["exceptionType"], expected_exc)

                                backend.mutate_task(task_id=dl_task["id"], action="resume")
                                deadline = time.monotonic() + 4.0
                                while time.monotonic() < deadline:
                                    st = backend.get_status()
                                    cur_dl = next(t for t in st["tasks"] if t["id"] == dl_task["id"])
                                    if cur_dl["status"] == "paused":
                                        break
                                    time.sleep(0.03)
                                self.assertFalse(cur_dl["serverConfirmedCompleted"])
                                self.assertEqual(cur_dl["status"], "paused")
                                # Existing 4,096 B checkpoint MUST remain intact!
                                self.assertEqual(cur_dl["checkpointOffsetBytes"], 4096)
                                self.assertEqual(st["exceptionType"], expected_exc)
                        finally:
                            backend.close()
            finally:
                err_srv.shutdown()
                err_srv.server_close()

    def test_logout_wipe_races_with_blocked_and_midstream_transfers_leave_zero_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            state_dir = root / "wipe-race-state"
            blob = b"R" * 65536 + b"S" * 34464  # 100,000 B
            blob_sha1 = hashlib.sha1(blob).hexdigest()

            mode_holder = ["block_pre_headers"]  # "block_pre_headers" | "block_mid_stream"
            pre_headers_entered = threading.Event()
            pre_headers_release = threading.Event()
            mid_stream_entered = threading.Event()
            mid_stream_release = threading.Event()
            upload_put_entered = threading.Event()
            upload_put_release = threading.Event()
            worker_finished_request = threading.Event()
            srv_url_ref: list[str] = []

            class WipeRaceAlipanHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/oauth/qrcode/race-sid-1/status":
                        self._send_json_bytes(200, {"status": "LoginSuccess", "authCode": "race-code-1"})
                        return
                    if parsed.path == "/oss-race/download/file-race-1":
                        try:
                            if mode_holder[0] == "block_pre_headers":
                                pre_headers_entered.set()
                                pre_headers_release.wait(timeout=5.0)
                                self.send_response(200)
                                self.send_header("Content-Type", "application/octet-stream")
                                self.send_header("Content-Length", str(len(blob)))
                                self.end_headers()
                                self.wfile.write(blob)
                                self.wfile.flush()
                                return

                            # "block_mid_stream": send 200 + first 64 KiB so worker opens .part and writes chunk 1,
                            # then hold connection open before chunk 2 while logout(wipe_local_data=True) runs!
                            self.send_response(200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(blob)))
                            self.end_headers()
                            self.wfile.write(blob[:65536])
                            self.wfile.flush()
                            mid_stream_entered.set()
                            mid_stream_release.wait(timeout=5.0)
                            try:
                                self.wfile.write(blob[65536:])
                                self.wfile.flush()
                            except OSError:
                                pass
                        finally:
                            worker_finished_request.set()
                        return
                    self._send_json_bytes(404, {"code": "NotFound", "message": "not found"})

                def do_PUT(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 0:
                        self.rfile.read(length)
                    try:
                        upload_put_entered.set()
                        upload_put_release.wait(timeout=5.0)
                        self.send_response(200)
                        self.send_header("ETag", '"etag-race-1"')
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    finally:
                        worker_finished_request.set()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json_bytes(
                            200,
                            {"sid": "race-sid-1", "qrCodeUrl": "https://example.com/qr", "expires_in": 300},
                        )
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json_bytes(
                            200,
                            {"access_token": "race-tok-1", "refresh_token": "race-ref-1", "expires_in": 7200},
                        )
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json_bytes(
                            200,
                            {"user_id": "race-acct-1", "nick_name": "竞态测试机主", "default_drive_id": "drv-race"},
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._send_json_bytes(200, {"file_id": "fld-race-docs", "type": "folder", "name": "Docs"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        self._send_json_bytes(
                            200,
                            {
                                "items": [
                                    {
                                        "file_id": "file-race-1",
                                        "parent_file_id": "fld-race-docs",
                                        "name": "delayed-stream.bin",
                                        "type": "file",
                                        "size": len(blob),
                                        "content_hash": blob_sha1,
                                        "content_hash_name": "sha1",
                                    }
                                ],
                                "next_marker": "",
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        self._send_json_bytes(200, {"url": f"{srv_url_ref[0]}/oss-race/download/file-race-1"})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            self._send_json_bytes(200, {"file_id": "fld-race-up", "type": "folder"})
                            return
                        p_list = [
                            {
                                "part_number": p["part_number"],
                                "upload_url": f"{srv_url_ref[0]}/oss-race/upload/up-race-1/{p['part_number']}",
                            }
                            for p in body.get("part_info_list") or []
                        ]
                        self._send_json_bytes(
                            200,
                            {"file_id": "f-up-race-1", "upload_id": "up-race-1", "part_info_list": p_list},
                        )
                        return
                    self._send_json_bytes(404, {"code": "NotFound", "message": "not found"})

            race_srv = ThreadingHTTPServer(("127.0.0.1", 0), WipeRaceAlipanHandler)
            srv_url_ref.append(f"http://127.0.0.1:{race_srv.server_address[1]}")
            threading.Thread(target=race_srv.serve_forever, daemon=True).start()
            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=5.0,
                    api_base_overrides={"aliyundrivesync": srv_url_ref[0]},
                    upload_part_bytes=65536,
                ),
                start_workers=True,
                scheduler_poll_sec=0.5,
            )
            try:
                docs_host = pool_mount / "u10001" / "data" / "Documents"
                photos_host = pool_mount / "u10001" / "data" / "Photos"

                # --- Window A: Worker blocked inside `urlopen` BEFORE response headers arrive ---
                backend.verify_and_save_app_id("ali-race-app-01")
                backend.poll_qr_session()
                dl_task_a = backend.create_task(
                    name="阻塞响应头下载竞态",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/Race/Docs",
                    schedule="manual",
                )
                mode_holder[0] = "block_pre_headers"
                worker_finished_request.clear()
                backend.mutate_task(task_id=dl_task_a["id"], action="run_now")
                self.assertTrue(pre_headers_entered.wait(timeout=3.0))

                res_wipe_a = backend.logout_active_account(wipe_local_data=True)
                self.assertTrue(res_wipe_a["ok"])
                self.assertEqual(res_wipe_a["phase"], "qr_connecting")

                # Release the delayed HTTP 200 response AFTER wipe completed -> stale worker MUST NOT open `.part`!
                pre_headers_release.set()
                self.assertTrue(worker_finished_request.wait(timeout=3.0))
                time.sleep(0.1)
                self.assertEqual(list(docs_host.glob(".*.part")), [])
                self.assertFalse((docs_host / "delayed-stream.bin").exists())

                # --- Window B: Worker has `.part` open mid-stream (64 KiB written) when wipe runs ---
                backend.start_qr_session()
                backend.poll_qr_session()
                dl_task_b = backend.create_task(
                    name="流式中途句柄打开退出竞态",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/Race/Docs",
                    schedule="manual",
                )
                mode_holder[0] = "block_mid_stream"
                worker_finished_request.clear()
                backend.mutate_task(task_id=dl_task_b["id"], action="run_now")
                self.assertTrue(mid_stream_entered.wait(timeout=3.0))

                # Wait until worker physically writes the first 64 KiB into `.part`
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not list(docs_host.glob(".*.part")):
                    time.sleep(0.02)
                self.assertEqual(len(list(docs_host.glob(".*.part"))), 1)

                # Call wipe WHILE server is still holding chunk 2 open -> worker aborts read slice, closes `.part`, and wipe deletes it!
                res_wipe_b = backend.logout_active_account(wipe_local_data=True)
                self.assertTrue(res_wipe_b["ok"])
                self.assertEqual(list(docs_host.glob(".*.part")), [])
                self.assertFalse((docs_host / "delayed-stream.bin").exists())
                mid_stream_release.set()
                self.assertTrue(worker_finished_request.wait(timeout=3.0))
                time.sleep(0.1)
                self.assertEqual(list(docs_host.glob(".*.part")), [])

                # --- Window C: Upload worker blocked in part PUT `urlopen` MUST NOT recreate `.upload-session.json` ---
                photos_host.mkdir(parents=True, exist_ok=True)
                (photos_host / "race-upload.bin").write_bytes(b"U" * 90000)
                backend.start_qr_session()
                backend.poll_qr_session()
                up_task_c = backend.create_task(
                    name="分片上传会话清理竞态",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Race/Uploads",
                    schedule="manual",
                )
                worker_finished_request.clear()
                backend.mutate_task(task_id=up_task_c["id"], action="run_now")
                self.assertTrue(upload_put_entered.wait(timeout=3.0))

                res_wipe_c = backend.logout_active_account(wipe_local_data=True)
                self.assertTrue(res_wipe_c["ok"])
                upload_put_release.set()
                self.assertTrue(worker_finished_request.wait(timeout=3.0))
                time.sleep(0.1)
                self.assertEqual(list(state_dir.rglob("*.upload-session.json")), [])
                self.assertEqual(list(state_dir.rglob("checkpoints.json")), [])
            finally:
                pre_headers_release.set()
                mid_stream_release.set()
                upload_put_release.set()
                backend.close()
                race_srv.shutdown()
                race_srv.server_close()

    def test_aliyundrive_qrcode_status_route_wait_expired_and_strict_authcode_exchange(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qr_seq = [0]
            pkce_by_sid: dict[str, str] = {}
            status_mode = ["wait_login"]
            status_paths_seen: list[str] = []
            token_requests_seen: list[dict[str, Any]] = []

            class AlipanQrFlowHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    status_paths_seen.append(self.path)
                    # Real AliyunDrive returns 404 on `/oauth/authorize/<sid>/status`; ONLY `/oauth/qrcode/<sid>/status` exists!
                    if not self.path.startswith("/oauth/qrcode/") or not self.path.endswith("/status"):
                        self._send_json_bytes(404, {"code": "NotFound", "message": "not found"})
                        return
                    if status_mode[0] == "wait_login":
                        self._send_json_bytes(200, {"status": "WaitLogin"})
                        return
                    if status_mode[0] == "scan_success":
                        self._send_json_bytes(200, {"status": "ScanSuccess"})
                        return
                    if status_mode[0] == "http_400_expired":
                        self._send_json_bytes(400, {"code": "QRCodeExpired", "message": "qrcode expired"})
                        return
                    if status_mode[0] == "http_404_error":
                        self._send_json_bytes(404, {"code": "NotFound", "message": "route missing"})
                        return
                    if status_mode[0] == "login_success_missing_code":
                        self._send_json_bytes(200, {"status": "LoginSuccess"})
                        return
                    self._send_json_bytes(200, {"status": "LoginSuccess", "authCode": "real-auth-code-991"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        qr_seq[0] += 1
                        sid = f"sid-check-{qr_seq[0]}"
                        pkce_by_sid[sid] = str(body.get("code_challenge") or "")
                        self._send_json_bytes(
                            200,
                            {
                                "sid": sid,
                                "qrCodeUrl": f"https://openapi.alipan.com/qr/{sid}",
                                "expires_in": 300,
                            },
                        )
                        return
                    if self.path == "/oauth/access_token":
                        token_requests_seen.append(body)
                        expected_sid = f"sid-check-{qr_seq[0]}"
                        if (
                            body.get("grant_type") != "authorization_code"
                            or body.get("code") != "real-auth-code-991"
                            or body.get("code_verifier") != pkce_by_sid[expected_sid]
                        ):
                            self._send_json_bytes(400, {"code": "InvalidCode", "message": "invalid grant or verifier"})
                            return
                        self._send_json_bytes(
                            200,
                            {
                                "access_token": "ali-qr-verified-tok",
                                "refresh_token": "ali-qr-verified-ref",
                                "expires_in": 7200,
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json_bytes(
                            200,
                            {
                                "user_id": "ali-qr-user-1",
                                "nick_name": "扫码路由验证账号",
                                "default_drive_id": "drv-qr-1",
                            },
                        )
                        return
                    self._send_json_bytes(404, {"code": "NotFound", "message": "not found"})

            qr_srv = ThreadingHTTPServer(("127.0.0.1", 0), AlipanQrFlowHandler)
            threading.Thread(target=qr_srv.serve_forever, daemon=True).start()
            srv_url = f"http://127.0.0.1:{qr_srv.server_address[1]}"
            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=root / "ali-qr-route-state",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=3.0,
                    api_base_overrides={"aliyundrivesync": srv_url},
                ),
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("ali-qr-app-001")

                # 1. WaitLogin & ScanSuccess query `/oauth/qrcode/<sid>/status` and NEVER hit `/oauth/access_token`
                status_mode[0] = "wait_login"
                st1 = backend.poll_qr_session()
                self.assertEqual(st1["phase"], "qr_connecting")
                self.assertFalse(st1["qrExpired"])
                self.assertEqual(status_paths_seen[-1], "/oauth/qrcode/sid-check-1/status")
                self.assertEqual(token_requests_seen, [])

                status_mode[0] = "scan_success"
                st2 = backend.poll_qr_session()
                self.assertEqual(st2["phase"], "qr_connecting")
                self.assertEqual(token_requests_seen, [])

                # 2. Real AliyunDrive HTTP 400 `QRCodeExpired` marks QR expired cleanly without calling `/oauth/access_token`
                status_mode[0] = "http_400_expired"
                st_exp = backend.poll_qr_session()
                self.assertTrue(st_exp["qrExpired"])
                self.assertEqual(token_requests_seen, [])

                # 3. Refresh QR (`sid-check-2`), verify HTTP 404 or missing authCode fails closed WITHOUT `device_code` fallback!
                backend.start_qr_session()
                status_mode[0] = "http_404_error"
                with self.assertRaises(SecurityBoundaryError):
                    backend.poll_qr_session()
                self.assertEqual(token_requests_seen, [])

                status_mode[0] = "login_success_missing_code"
                with self.assertRaises(SecurityBoundaryError):
                    backend.poll_qr_session()
                self.assertEqual(token_requests_seen, [])

                # 4. LoginSuccess with valid `authCode` exchanges via `grant_type=authorization_code` + PKCE `code_verifier`
                status_mode[0] = "login_success"
                st_ok = backend.poll_qr_session()
                self.assertEqual(st_ok["phase"], "connected")
                self.assertEqual(st_ok["activeAccount"]["accountId"], "ali-qr-user-1")
                self.assertEqual(len(token_requests_seen), 1)
                self.assertEqual(token_requests_seen[0]["grant_type"], "authorization_code")
                self.assertEqual(token_requests_seen[0]["code"], "real-auth-code-991")
                self.assertTrue(all(p.startswith("/oauth/qrcode/") for p in status_paths_seen))
            finally:
                backend.close()
                qr_srv.shutdown()
                qr_srv.server_close()

    def test_paused_directory_mutations_reconcile_via_identity_ledger_without_skipping_new_or_modified_files(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            up_115_dir = pool_mount / "u10001" / "data" / "Mutate115"
            up_ali_dir = pool_mount / "u10001" / "data" / "MutateAliUp"
            dl_ali_dir = pool_mount / "u10001" / "data" / "MutateAliDl"
            up_115_dir.mkdir(parents=True, exist_ok=True)
            up_ali_dir.mkdir(parents=True, exist_ok=True)
            dl_ali_dir.mkdir(parents=True, exist_ok=True)

            # --- Part 1: 115 Open upload paused after `a-keep.txt` & `a-modify.txt` complete;
            # while paused: insert `00-new.txt`, modify `a-modify.txt` (same 1,000B size, new SHA-1), delete `c-gone.txt` ---
            keep_bytes = b"K" * 1000
            mod_v1_bytes = b"M" * 1000
            mod_v2_bytes = b"N" * 1000
            pending_bytes = b"B" * 1000
            new_head_bytes = b"Z" * 1000
            (up_115_dir / "a-keep.txt").write_bytes(keep_bytes)
            (up_115_dir / "a-modify.txt").write_bytes(mod_v1_bytes)
            (up_115_dir / "b-pending.txt").write_bytes(pending_bytes)
            (up_115_dir / "c-gone.txt").write_bytes(b"G" * 800)

            b_init_entered_115 = threading.Event()
            b_init_release_115 = threading.Event()
            block_b_115 = [True]
            oss_parts_115: dict[str, dict[int, bytes]] = {}
            committed_115: dict[str, bytes] = {}
            upload_counts_115: dict[str, int] = {}
            seq_115 = [0]
            srv_115_url = [""]

            class Mutate115Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_bytes(self, status: int, raw: bytes, ctype: str = "application/json", extra: dict[str, str] | None = None) -> None:
                    self.send_response(status)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(raw)))
                    for hk, hv in (extra or {}).items():
                        self.send_header(hk, hv)
                    self.end_headers()
                    self.wfile.write(raw)

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    self._send_bytes(status, json.dumps(obj).encode("utf-8"))

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/get/status/":
                        self._send_json(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if parsed.path == "/open/ufile/files":
                        items_115 = [
                            {
                                "fid": f"done-{fn}",
                                "fn": fn,
                                "fc": "1",
                                "fs": len(raw_b),
                                "sha1": hashlib.sha1(raw_b).hexdigest().upper(),
                            }
                            for fn, raw_b in sorted(committed_115.items())
                        ]
                        self._send_json(200, {"state": True, "code": 0, "count": len(items_115), "data": items_115})
                        return
                    if parsed.path == "/open/upload/get_token":
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "data": {
                                    "endpoint": srv_115_url[0],
                                    "AccessKeyId": "sts-ak-mut",
                                    "AccessKeySecret": "sts-sk-mut",
                                    "SecurityToken": "sts-tok-mut",
                                },
                            },
                        )
                        return
                    self._send_json(404, {"state": False})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    q = urllib.parse.parse_qs(parsed.query)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length) if length > 0 else b""
                    if parsed.path.startswith("/bkt115/") and "partNumber" in q and "uploadId" in q:
                        uid = q["uploadId"][0]
                        pnum = int(q["partNumber"][0])
                        oss_parts_115.setdefault(uid, {})[pnum] = chunk
                        etag = f'"{hashlib.md5(chunk).hexdigest()}"'
                        self._send_bytes(200, b"", "text/plain", {"ETag": etag})
                        return
                    self._send_json(404, {"state": False})

                def do_POST(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    q = urllib.parse.parse_qs(parsed.query)
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b""
                    if parsed.path == "/open/authDeviceCode":
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "data": {
                                    "uid": "m115-uid",
                                    "time": 1700000002,
                                    "sign": "sig-m115",
                                    "qrcode": "https://qrcode.115.com/m115",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/deviceCodeToToken":
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "data": {
                                    "access_token": "m115-tok",
                                    "refresh_token": "m115-ref",
                                    "user_id": "m115-owner",
                                    "user_name": "目录变更校验账号",
                                },
                            },
                        )
                        return
                    if parsed.path == "/open/folder/get_info":
                        self._send_json(200, {"state": True, "data": {"file_id": "cid-mut-115"}})
                        return
                    if parsed.path == "/open/upload/init":
                        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8")).items()}
                        fname = form.get("file_name", "")
                        if fname == "b-pending.txt" and block_b_115[0]:
                            block_b_115[0] = False
                            b_init_entered_115.set()
                            b_init_release_115.wait(timeout=5.0)
                        seq_115[0] += 1
                        cb_var = json.dumps({"x:fname": fname})
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "data": {
                                    "status": 1,
                                    "bucket": "bkt115",
                                    "object": f"obj/{seq_115[0]}-{fname}",
                                    "pick_code": f"pc-{seq_115[0]}",
                                    "callback": {"callback": "cb-mut", "callback_var": cb_var},
                                },
                            },
                        )
                        return
                    if parsed.path.startswith("/bkt115/") and parsed.query == "uploads":
                        seq_115[0] += 1
                        uid = f"mp-mut-{seq_115[0]}"
                        xml = f"<InitiateMultipartUploadResult><UploadId>{uid}</UploadId></InitiateMultipartUploadResult>"
                        self._send_bytes(200, xml.encode("utf-8"), "application/xml")
                        return
                    if parsed.path.startswith("/bkt115/") and "uploadId" in q:
                        uid = q["uploadId"][0]
                        cb_var_raw = base64.b64decode(self.headers.get("x-oss-callback-var", "")).decode("utf-8")
                        fname = json.loads(cb_var_raw)["x:fname"]
                        root_xml = ET.fromstring(raw.decode("utf-8"))
                        assembled = bytearray()
                        for pel in root_xml:
                            pn_el = pel.find("PartNumber")
                            assert pn_el is not None and pn_el.text
                            assembled.extend(oss_parts_115[uid][int(pn_el.text)])
                        committed_115[fname] = bytes(assembled)
                        upload_counts_115[fname] = upload_counts_115.get(fname, 0) + 1
                        self._send_json(200, {"state": True, "data": {"file_id": f"done-{fname}"}})
                        return
                    self._send_json(404, {"state": False})

            srv_115 = ThreadingHTTPServer(("127.0.0.1", 0), Mutate115Handler)
            threading.Thread(target=srv_115.serve_forever, daemon=True).start()
            srv_115_url[0] = f"http://127.0.0.1:{srv_115.server_address[1]}"
            state_115 = root / "mut-115-state"
            backend_115 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_115,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"115sync": srv_115_url[0]},
                ),
            )
            try:
                backend_115.verify_and_save_app_id("m115-app-1")
                backend_115.poll_qr_session()
                t115 = backend_115.create_task(
                    name="115目录变更续传验证",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Mutate115",
                    cloud_path="/Backup/Mutate115",
                    schedule="manual",
                )
                backend_115.mutate_task(task_id=t115["id"], action="run_now")
                self.assertTrue(b_init_entered_115.wait(timeout=4.0))
                # At this exact point: `a-keep.txt` (1,000B) and `a-modify.txt` (1,000B) are server-confirmed (`offsetBytes == 2000`)
                self.assertEqual(committed_115["a-keep.txt"], keep_bytes)
                self.assertEqual(committed_115["a-modify.txt"], mod_v1_bytes)
                backend_115.mutate_task(task_id=t115["id"], action="pause")
                b_init_release_115.set()
                time.sleep(0.1)

                # Mutate local directory while paused:
                # 1) Insert `00-new.txt` (1,000B) BEFORE `a-keep.txt`
                # 2) Modify `a-modify.txt` with same 1,000B size but new content
                # 3) Delete `c-gone.txt`
                (up_115_dir / "00-new.txt").write_bytes(new_head_bytes)
                (up_115_dir / "a-modify.txt").write_bytes(mod_v2_bytes)
                (up_115_dir / "c-gone.txt").unlink()

                backend_115.mutate_task(task_id=t115["id"], action="resume")
                deadline = time.monotonic() + 5.0
                cur_115 = {}
                while time.monotonic() < deadline:
                    cur_115 = next(t for t in backend_115.get_status()["tasks"] if t["id"] == t115["id"])
                    if cur_115["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_115.get("serverConfirmedCompleted"))
                # Newly inserted `00-new.txt` MUST NOT be skipped by `resume_offset_bytes`!
                self.assertEqual(committed_115["00-new.txt"], new_head_bytes)
                self.assertEqual(upload_counts_115["00-new.txt"], 1)
                # Unchanged `a-keep.txt` MUST be skipped via identity-bound ledger (uploaded only once!)
                self.assertEqual(committed_115["a-keep.txt"], keep_bytes)
                self.assertEqual(upload_counts_115["a-keep.txt"], 1)
                # Same-size modified `a-modify.txt` MUST be detected via SHA-1 mismatch and re-uploaded!
                self.assertEqual(committed_115["a-modify.txt"], mod_v2_bytes)
                self.assertEqual(upload_counts_115["a-modify.txt"], 2)
                # Pending `b-pending.txt` finishes cleanly; deleted `c-gone.txt` is pruned cleanly
                self.assertEqual(committed_115["b-pending.txt"], pending_bytes)
                self.assertNotIn("c-gone.txt", committed_115)
                self.assertEqual(list(state_115.rglob("*.upload-session.json")), [])
            finally:
                b_init_release_115.set()
                backend_115.close()
                srv_115.shutdown()
                srv_115.server_close()

            # --- Part 2: AliyunDrive upload & download directory mutations while paused ---
            (up_ali_dir / "a-old.txt").write_bytes(keep_bytes)
            (up_ali_dir / "b-pending.txt").write_bytes(pending_bytes)

            dl_a_bytes = b"A" * 65536
            dl_b_bytes = (b"1" * 65536) + (b"2" * 65536)
            dl_new_bytes = b"0" * 131072
            remote_dl_items: list[dict[str, Any]] = [
                {
                    "file_id": "dl-fid-a",
                    "name": "a-done.bin",
                    "type": "file",
                    "size": len(dl_a_bytes),
                    "content_hash_name": "sha1",
                    "content_hash": hashlib.sha1(dl_a_bytes).hexdigest(),
                },
                {
                    "file_id": "dl-fid-b",
                    "name": "b-part.bin",
                    "type": "file",
                    "size": len(dl_b_bytes),
                    "content_hash_name": "sha1",
                    "content_hash": hashlib.sha1(dl_b_bytes).hexdigest(),
                },
            ]
            dl_blobs = {
                "dl-fid-a": dl_a_bytes,
                "dl-fid-b": dl_b_bytes,
                "dl-fid-00": dl_new_bytes,
            }

            ali_b_create_entered = threading.Event()
            ali_b_create_release = threading.Event()
            block_ali_up_b = [True]
            ali_dl_mid_entered = threading.Event()
            ali_dl_mid_release = threading.Event()
            block_ali_dl_b = [True]

            ali_up_buffers: dict[str, dict[int, bytes]] = {}
            ali_up_names: dict[str, str] = {}
            ali_up_committed: dict[str, bytes] = {}
            ali_up_fids: dict[str, str] = {}
            ali_up_counts: dict[str, int] = {}
            ali_dl_get_counts: dict[str, int] = {}
            ali_b_ranges: list[str] = []
            ali_seq = [0]
            srv_ali_url = [""]

            class MutateAliHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/oauth/qrcode/mali-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "mali-code"})
                        return
                    if parsed.path.startswith("/oss-ali/dl/"):
                        fid = parsed.path.rsplit("/", 1)[-1]
                        blob = dl_blobs[fid]
                        rng = self.headers.get("Range", "")
                        if fid == "dl-fid-b":
                            ali_b_ranges.append(rng)
                            if block_ali_dl_b[0]:
                                block_ali_dl_b[0] = False
                                self.send_response(200)
                                self.send_header("Content-Type", "application/octet-stream")
                                self.send_header("Content-Length", str(len(blob)))
                                self.end_headers()
                                self.wfile.write(blob[:65536])
                                self.wfile.flush()
                                ali_dl_mid_entered.set()
                                ali_dl_mid_release.wait(timeout=5.0)
                                return
                        if rng.startswith("bytes="):
                            start_idx = int(rng.split("=", 1)[1].split("-", 1)[0])
                            sub = blob[start_idx:]
                            self.send_response(206)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Range", f"bytes {start_idx}-{len(blob) - 1}/{len(blob)}")
                            self.send_header("Content-Length", str(len(sub)))
                            self.end_headers()
                            self.wfile.write(sub)
                            return
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(blob)))
                        self.end_headers()
                        self.wfile.write(blob)
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length) if length > 0 else b""
                    if parsed.path.startswith("/oss-ali/up/"):
                        _, _, _, uid, p_str = parsed.path.split("/", 4)
                        ali_up_buffers.setdefault(uid, {})[int(p_str)] = chunk
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "mali-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/mali", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json(200, {"access_token": "mali-tok", "refresh_token": "mali-ref", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json(200, {"user_id": "mali-owner", "nick_name": "阿里续传对账", "default_drive_id": "drv-mut"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._send_json(200, {"file_id": "ali-dl-root", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        if body.get("parent_file_id") == "ali-up-root":
                            up_items = [
                                {
                                    "file_id": ali_up_fids[fn],
                                    "parent_file_id": "ali-up-root",
                                    "name": fn,
                                    "type": "file",
                                    "size": len(raw_b),
                                    "content_hash_name": "sha1",
                                    "content_hash": hashlib.sha1(raw_b).hexdigest(),
                                }
                                for fn, raw_b in sorted(ali_up_committed.items())
                            ]
                            self._send_json(200, {"items": up_items, "next_marker": ""})
                            return
                        self._send_json(200, {"items": list(remote_dl_items), "next_marker": ""})
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = str(body.get("file_id") or "")
                        ali_dl_get_counts[fid] = ali_dl_get_counts.get(fid, 0) + 1
                        self._send_json(200, {"url": f"{srv_ali_url[0]}/oss-ali/dl/{fid}"})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            self._send_json(200, {"file_id": "ali-up-root", "type": "folder"})
                            return
                        fname = str(body.get("name") or "")
                        if fname == "b-pending.txt" and block_ali_up_b[0]:
                            block_ali_up_b[0] = False
                            ali_b_create_entered.set()
                            ali_b_create_release.wait(timeout=5.0)
                        ali_seq[0] += 1
                        fid = f"ali-f-{ali_seq[0]}"
                        uid = f"ali-u-{ali_seq[0]}"
                        ali_up_names[uid] = fname
                        plist = [
                            {"part_number": p["part_number"], "upload_url": f"{srv_ali_url[0]}/oss-ali/up/{uid}/{p['part_number']}"}
                            for p in body.get("part_info_list", [])
                        ]
                        self._send_json(200, {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": plist})
                        return
                    if self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or "")
                        fname = ali_up_names[uid]
                        assembled = b"".join(v for _, v in sorted(ali_up_buffers[uid].items()))
                        ali_up_committed[fname] = assembled
                        ali_up_fids[fname] = str(body["file_id"])
                        ali_up_counts[fname] = ali_up_counts.get(fname, 0) + 1
                        self._send_json(200, {"file_id": body["file_id"], "name": fname})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            srv_ali = ThreadingHTTPServer(("127.0.0.1", 0), MutateAliHandler)
            threading.Thread(target=srv_ali.serve_forever, daemon=True).start()
            srv_ali_url[0] = f"http://127.0.0.1:{srv_ali.server_address[1]}"
            state_ali = root / "mut-ali-state"
            backend_ali = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=state_ali,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_ali_url[0]},
                ),
            )
            try:
                backend_ali.verify_and_save_app_id("mali-app-1")
                backend_ali.poll_qr_session()

                # 2a. AliyunDrive upload: exact `a-old.txt` + `b-pending.txt` + inserted `00-new.txt` scenario
                t_ali_up = backend_ali.create_task(
                    name="阿里云盘上传新增文件续传对账",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/MutateAliUp",
                    cloud_path="/AliBackup/MutateUp",
                    schedule="manual",
                )
                backend_ali.mutate_task(task_id=t_ali_up["id"], action="run_now")
                self.assertTrue(ali_b_create_entered.wait(timeout=4.0))
                self.assertEqual(ali_up_committed["a-old.txt"], keep_bytes)
                backend_ali.mutate_task(task_id=t_ali_up["id"], action="pause")
                ali_b_create_release.set()
                time.sleep(0.1)

                (up_ali_dir / "00-new.txt").write_bytes(new_head_bytes)
                backend_ali.mutate_task(task_id=t_ali_up["id"], action="resume")
                deadline = time.monotonic() + 5.0
                cur_ali_up = {}
                while time.monotonic() < deadline:
                    cur_ali_up = next(t for t in backend_ali.get_status()["tasks"] if t["id"] == t_ali_up["id"])
                    if cur_ali_up["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_ali_up.get("serverConfirmedCompleted"))
                self.assertEqual(ali_up_committed["00-new.txt"], new_head_bytes)
                self.assertEqual(ali_up_counts["a-old.txt"], 1)
                self.assertEqual(ali_up_committed["b-pending.txt"], pending_bytes)

                # 2b. AliyunDrive download: `a-done.bin` finishes, `b-part.bin` pauses after writing 64 KiB `.part`,
                # then `00-inserted.bin` is added remotely BEFORE `a-done.bin` & `b-part.bin`!
                t_ali_dl = backend_ali.create_task(
                    name="阿里云盘下载远端新增文件续传对账",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/MutateAliDl",
                    cloud_path="/AliBackup/MutateDl",
                    schedule="manual",
                )
                backend_ali.mutate_task(task_id=t_ali_dl["id"], action="run_now")
                self.assertTrue(ali_dl_mid_entered.wait(timeout=4.0))
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not any(
                    p.is_file() and p.stat().st_size >= 65536 for p in dl_ali_dir.glob(".*.part")
                ):
                    time.sleep(0.02)
                self.assertTrue(
                    any(p.is_file() and p.stat().st_size == 65536 for p in dl_ali_dir.glob(".*.part"))
                )
                backend_ali.mutate_task(task_id=t_ali_dl["id"], action="pause")
                ali_dl_mid_release.set()
                time.sleep(0.1)

                # Insert `00-inserted.bin` at the head of remote directory while download is paused
                remote_dl_items.insert(
                    0,
                    {
                        "file_id": "dl-fid-00",
                        "name": "00-inserted.bin",
                        "type": "file",
                        "size": len(dl_new_bytes),
                        "content_hash_name": "sha1",
                        "content_hash": hashlib.sha1(dl_new_bytes).hexdigest(),
                    },
                )
                backend_ali.mutate_task(task_id=t_ali_dl["id"], action="resume")
                deadline = time.monotonic() + 5.0
                cur_ali_dl = {}
                while time.monotonic() < deadline:
                    cur_ali_dl = next(t for t in backend_ali.get_status()["tasks"] if t["id"] == t_ali_dl["id"])
                    if cur_ali_dl["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_ali_dl.get("serverConfirmedCompleted"))
                self.assertEqual((dl_ali_dir / "00-inserted.bin").read_bytes(), dl_new_bytes)
                self.assertEqual((dl_ali_dir / "a-done.bin").read_bytes(), dl_a_bytes)
                self.assertEqual((dl_ali_dir / "b-part.bin").read_bytes(), dl_b_bytes)
                # `a-done.bin` was NOT re-downloaded despite `00-inserted.bin` shifting `global_cursor`!
                self.assertEqual(ali_dl_get_counts["dl-fid-a"], 1)
                # `b-part.bin` resumed from byte 65,536 via identity-bound `partialFiles` ledger entry!
                self.assertIn("bytes=65536-", ali_b_ranges)
                self.assertEqual(list(state_ali.rglob("*.upload-session.json")), [])
            finally:
                ali_b_create_release.set()
                ali_dl_mid_release.set()
                backend_ali.close()
                srv_ali.shutdown()
                srv_ali.server_close()

    def test_large_over_1mib_transfer_ledger_persists_resumes_and_enforces_symmetric_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger_dir = root / "direct-ledger"
            ledger_dir.mkdir(parents=True, exist_ok=True)

            def _direct_factory(session_key: str) -> Path:
                return ledger_dir / f"task-large-{session_key}.upload-session.json"

            # 1. Exact 10,000-photo sharded ledger (> 1.3 MiB persisted bytes across shards) saves & reloads cleanly
            guard = TransferIoGuard()
            photo_sha1 = hashlib.sha1(b"photo-sample").hexdigest().upper()
            ten_thousand_photos = {
                f"DCIM/2026-11-Autumn-Vacation/Album_{i // 100:03d}/IMG_20261113_{i:06d}_HDR.JPG": {
                    "size": 4096 + (i % 512),
                    "sha1": photo_sha1,
                }
                for i in range(10000)
            }
            self.assertTrue(
                guard.save_transfer_ledger(
                    {"direction": "upload", "completedFiles": ten_thousand_photos, "partialFiles": []},
                    upload_state_factory=_direct_factory,
                )
            )
            persisted_files = list(ledger_dir.glob("*.upload-session.json"))
            total_persisted_bytes = sum(p.stat().st_size for p in persisted_files)
            self.assertGreater(total_persisted_bytes, 1_200_000)

            reloaded = guard.read_transfer_ledger(upload_state_factory=_direct_factory)
            self.assertEqual(reloaded.get("version"), 2)
            self.assertEqual(len(reloaded["completedFiles"]), 10000)
            self.assertEqual(reloaded["completedFiles"], ten_thousand_photos)

            # Single > 1 MiB `.upload-session.json` file also saves & reloads symmetrically up to `max_state_bytes`
            big_single_session = {"parts": {str(i): f'"etag-{i:08d}-{"x" * 96}"' for i in range(1, 9501)}}
            self.assertTrue(
                guard.save_upload_state("single-over-1mib", big_single_session, upload_state_factory=_direct_factory)
            )
            self.assertGreater(_direct_factory("single-over-1mib").stat().st_size, 1_100_000)
            self.assertEqual(
                guard.read_upload_state("single-over-1mib", upload_state_factory=_direct_factory),
                big_single_session,
            )

            # Symmetric write-time gate: oversized shard fails closed BEFORE modifying existing persisted ledger
            small_cap_dir = root / "small-cap-ledger"
            small_cap_dir.mkdir(parents=True, exist_ok=True)
            small_guard = TransferIoGuard(max_state_bytes=16384)
            valid_small = {
                f"Album/IMG_{i:04d}.JPG": {"size": 128, "sha1": photo_sha1}
                for i in range(40)
            }
            self.assertTrue(
                small_guard.save_transfer_ledger(
                    {"direction": "upload", "completedFiles": valid_small},
                    upload_state_factory=lambda k: small_cap_dir / f"{k}.json",
                )
            )
            with self.assertRaises(SecurityBoundaryError) as ctx:
                small_guard.save_transfer_ledger(
                    {"direction": "upload", "completedFiles": ten_thousand_photos},
                    upload_state_factory=lambda k: small_cap_dir / f"{k}.json",
                )
            self.assertEqual(ctx.exception.code, "FILE_TOO_LARGE")
            # Previously saved ledger remains intact and readable!
            self.assertEqual(
                small_guard.read_transfer_ledger(
                    upload_state_factory=lambda k: small_cap_dir / f"{k}.json"
                )["completedFiles"],
                valid_small,
            )

            # 2. End-to-end `CloudSyncBackend` upload pause -> reload > 1 MiB persisted ledger across service restart -> resume
            pool_mount = root / "nas" / "pool0"
            sub1 = "2026-11-13-Autumn-Archive-HighDynamicRange-Original-Series"
            sub2 = "Collection_A_FullFrame_Uncompressed_RAW_Master_Sequence"
            album_dir = pool_mount / "u10001" / "data" / "LargePhotoAlbum" / sub1 / sub2
            album_dir.mkdir(parents=True, exist_ok=True)

            sample_payload = b"RAW-PHOTO-16BYTE"
            sample_sha1 = hashlib.sha1(sample_payload).hexdigest().upper()
            pre_completed_map: dict[str, dict[str, Any]] = {}
            rel_prefix = f"{sub1}/{sub2}"
            # 5,000 files with ~240-byte entries -> persisted ledger strictly > 1.1 MiB (> 1,048,576 B)
            for idx in range(5000):
                fname = f"Panorama_DSC_20261113_Frame_{idx:05d}_Original_Master.ARW"
                (album_dir / fname).write_bytes(sample_payload)
                pre_completed_map[f"{rel_prefix}/{fname}"] = {
                    "size": len(sample_payload),
                    "sha1": sample_sha1,
                    "driveId": "drv-lg",
                    "parentDirId": f"fld-{sub2}",
                }

            tail_payload = b"TAIL-PENDING-IMG"
            new_head_payload = b"NEW-INSERTED-IMG"
            (album_dir / "zzz-tail-pending.arw").write_bytes(tail_payload)

            uploaded_names: list[str] = []
            uploaded_blobs: dict[str, bytes] = {}
            up_buffers: dict[str, dict[int, bytes]] = {}
            up_names: dict[str, str] = {}
            up_parents: dict[str, str] = {}
            lg_remote_by_parent: dict[str, list[dict[str, Any]]] = {
                f"fld-{sub2}": [
                    {
                        "file_id": f"pre-fid-{idx:05d}",
                        "parent_file_id": f"fld-{sub2}",
                        "name": f"Panorama_DSC_20261113_Frame_{idx:05d}_Original_Master.ARW",
                        "type": "file",
                        "size": len(sample_payload),
                        "content_hash_name": "sha1",
                        "content_hash": sample_sha1.lower(),
                    }
                    for idx in range(5000)
                ]
            }
            seq = [0]
            srv_url = [""]

            tail_create_entered = threading.Event()
            tail_create_release = threading.Event()
            block_tail_once = [True]

            class LargeAlbumAliHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/lg-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "lg-code"})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length) if length > 0 else b""
                    if parsed.path.startswith("/oss-lg/up/"):
                        _, _, _, uid, p_str = parsed.path.split("/", 4)
                        up_buffers.setdefault(uid, {})[int(p_str)] = chunk
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "lg-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/lg", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json(200, {"access_token": "lg-tok", "refresh_token": "lg-ref", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json(200, {"user_id": "lg-owner", "nick_name": "大目录续传", "default_drive_id": "drv-lg"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        p_id = str(body.get("parent_file_id") or "")
                        all_items = lg_remote_by_parent.get(p_id, [])
                        lim = int(body.get("limit") or 200)
                        start_off = int(body.get("marker") or "0")
                        page = all_items[start_off : start_off + lim]
                        nxt = str(start_off + lim) if start_off + lim < len(all_items) else ""
                        self._send_json(200, {"items": page, "next_marker": nxt})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            self._send_json(200, {"file_id": f"fld-{body.get('name')}", "type": "folder"})
                            return
                        fname = str(body.get("name") or "")
                        if fname == "zzz-tail-pending.arw" and block_tail_once[0]:
                            block_tail_once[0] = False
                            tail_create_entered.set()
                            tail_create_release.wait(timeout=5.0)
                        seq[0] += 1
                        fid = f"lg-f-{seq[0]}"
                        uid = f"lg-u-{seq[0]}"
                        up_names[uid] = fname
                        up_parents[uid] = str(body.get("parent_file_id") or "")
                        plist = [
                            {"part_number": p["part_number"], "upload_url": f"{srv_url[0]}/oss-lg/up/{uid}/{p['part_number']}"}
                            for p in body.get("part_info_list", [])
                        ]
                        self._send_json(200, {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": plist})
                        return
                    if self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or "")
                        fname = up_names[uid]
                        assembled_blob = b"".join(v for _, v in sorted(up_buffers[uid].items()))
                        uploaded_names.append(fname)
                        uploaded_blobs[fname] = assembled_blob
                        p_id = up_parents[uid]
                        lg_remote_by_parent.setdefault(p_id, []).append(
                            {
                                "file_id": str(body["file_id"]),
                                "parent_file_id": p_id,
                                "name": fname,
                                "type": "file",
                                "size": len(assembled_blob),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(assembled_blob).hexdigest(),
                            }
                        )
                        self._send_json(200, {"file_id": body["file_id"], "name": fname})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            lg_srv = ThreadingHTTPServer(("127.0.0.1", 0), LargeAlbumAliHandler)
            threading.Thread(target=lg_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{lg_srv.server_address[1]}"
            state_dir = root / "lg-ali-state"

            backend1 = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_url[0]},
                ),
                start_workers=False,
            )
            try:
                backend1.verify_and_save_app_id("lg-app-001")
                backend1.poll_qr_session()
                lg_task = backend1.create_task(
                    name="4600张照片超1MiB账本续传",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/LargePhotoAlbum",
                    cloud_path="/AliBackup/LargePhotoAlbum",
                    schedule="manual",
                )
                acct_slug = backend1._account_storage_slug("lg-owner")
                partials_dir = state_dir / "accounts" / acct_slug / "partials"
                partials_dir.mkdir(parents=True, exist_ok=True)
                ledger_file = partials_dir / f"{lg_task['id']}-__transfer_ledger__.upload-session.json"
                raw_over_1mib = (
                    json.dumps(
                        {"direction": "upload", "completedFiles": pre_completed_map, "partialFiles": []},
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
                self.assertGreater(len(raw_over_1mib), 1_100_000)
                atomic_write_private_bytes(ledger_file, raw_over_1mib, mode=0o600)
                backend1.update_worker_progress(
                    worker_epoch=backend1.current_epoch(),
                    account_id="lg-owner",
                    task_id=lg_task["id"],
                    percent=99,
                    offset_bytes=5000 * len(sample_payload),
                )
                backend1.mutate_task(task_id=lg_task["id"], action="pause")
            finally:
                backend1.close()

            # Insert a brand-new head file while paused, then restart `CloudSyncBackend` and resume!
            (pool_mount / "u10001" / "data" / "LargePhotoAlbum" / "00-inserted-after-pause.arw").write_bytes(
                new_head_payload
            )
            backend2 = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_url[0]},
                ),
            )
            try:
                # Resume #1: loads > 1.1 MiB v1 ledger, migrates to 16 v2 shards (> 1.1 MiB on disk),
                # uploads `00-inserted-after-pause.arw`, skips all 4,600 completed files, then pauses on tail!
                backend2.mutate_task(task_id=lg_task["id"], action="resume")
                self.assertTrue(tail_create_entered.wait(timeout=8.0))
                self.assertEqual(uploaded_names, ["00-inserted-after-pause.arw"])
                shard_files = list(partials_dir.glob(f"{lg_task['id']}-__transfer_ledger*.upload-session.json"))
                self.assertEqual(len(shard_files), 17)
                self.assertGreater(sum(p.stat().st_size for p in shard_files), 1_100_000)
                backend2.mutate_task(task_id=lg_task["id"], action="pause")
                tail_create_release.set()
                time.sleep(0.1)

                # Resume #2: reloads the > 1.1 MiB v2 sharded ledger written by `_BackendJobIoGuard`,
                # skips all 4,601 completed files (`00-inserted` + 4,600 original), and finishes `zzz-tail-pending.arw`!
                backend2.mutate_task(task_id=lg_task["id"], action="resume")
                deadline = time.monotonic() + 8.0
                cur_lg = {}
                while time.monotonic() < deadline:
                    cur_lg = next(t for t in backend2.get_status()["tasks"] if t["id"] == lg_task["id"])
                    if cur_lg["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_lg.get("serverConfirmedCompleted"), f"task stalled: {cur_lg}")
                self.assertEqual(uploaded_names, ["00-inserted-after-pause.arw", "zzz-tail-pending.arw"])
                self.assertEqual(uploaded_blobs["00-inserted-after-pause.arw"], new_head_payload)
                self.assertEqual(uploaded_blobs["zzz-tail-pending.arw"], tail_payload)
                # All ledger header + 16 shard files cleaned up upon confirmed completion
                self.assertEqual(list(state_dir.rglob("*.upload-session.json")), [])
            finally:
                tail_create_release.set()
                backend2.close()
                lg_srv.shutdown()
                lg_srv.server_close()

    def test_logout_rejects_non_boolean_wipe_local_data_and_preserves_account_tasks_and_checkpoints(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gw = StubCloudGateway()
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "strict-bool-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            api_srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            threading.Thread(target=api_srv.serve_forever, daemon=True).start()
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-bool-guard",
                    "accountName": "布尔校验账号",
                    "accessToken": "tok-bool-1",
                }
                backend.poll_qr_session()
                (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)
                task = backend.create_task(
                    name="关键相册备份",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Backup/Photos",
                    schedule="manual",
                )
                backend.update_worker_progress(
                    worker_epoch=backend.current_epoch(),
                    account_id="acct-bool-guard",
                    task_id=task["id"],
                    percent=50,
                    offset_bytes=65536,
                )
                backend.mutate_task(task_id=task["id"], action="pause")

                # Direct backend guard also rejects non-boolean `"false"`
                with self.assertRaises(SecurityBoundaryError) as ctx_direct:
                    backend.logout_active_account(wipe_local_data="false")  # type: ignore[arg-type]
                self.assertEqual(ctx_direct.exception.code, "INVALID_BOOLEAN")
                self.assertEqual(ctx_direct.exception.status, 400)

                base = f"http://127.0.0.1:{api_srv.server_address[1]}/plugin/u10001/115sync"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                    },
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess = html.split('name="sess" content="')[1].split('"')[0]
                hdrs = {
                    "Content-Type": "application/json",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.mobile",
                    "X-115sync-Session": sess,
                    "X-CSRF-Token": csrf,
                }

                # HTTP POST `/api/auth/logout` with `{"wipeLocalData": "false"}` -> HTTP 400 INVALID_BOOLEAN!
                bad_req = urllib.request.Request(
                    f"{base}/api/auth/logout",
                    data=json.dumps({"wipeLocalData": "false"}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_http:
                    urllib.request.urlopen(bad_req, timeout=5)
                self.assertEqual(ctx_http.exception.code, 400)
                err_body = json.loads(ctx_http.exception.read().decode("utf-8"))
                ctx_http.exception.close()
                self.assertEqual(err_body["errorCode"], "INVALID_BOOLEAN")

                # Account, task list, and saved 65,536-byte checkpoint remain 100% intact!
                st_after = backend.get_status()
                self.assertEqual(st_after["phase"], "connected")
                self.assertEqual(st_after["activeAccount"]["accountId"], "acct-bool-guard")
                self.assertEqual(len(st_after["tasks"]), 1)
                self.assertEqual(st_after["tasks"][0]["id"], task["id"])
                self.assertEqual(st_after["tasks"][0]["checkpointOffsetBytes"], 65536)
            finally:
                api_srv.shutdown()
                api_srv.server_close()
                backend.close()

    def test_download_part_filename_digest_prevents_cjk_collision_and_rejects_unledgered_part_splice(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            chunjie_bytes = (b"C" * 65536) + (b"J" * 65536)
            yuandan_bytes = (b"Y" * 65536) + (b"D" * 65536)
            nested_slash_bytes = b"SLASH-FILE-DATA"
            flat_underscore_bytes = b"UNDERSCORE-DATA"

            # Remote items WITHOUT sha1 (`content_hash_name != "sha1"`) — previously vulnerable to silent 50/50 splice!
            remote_items: list[dict[str, Any]] = [
                {
                    "file_id": "fid-chunjie",
                    "name": "春节.bin",
                    "type": "file",
                    "size": len(chunjie_bytes),
                    "content_hash_name": "crc64",
                    "content_hash": "12345",
                }
            ]
            blobs = {
                "fid-chunjie": chunjie_bytes,
                "fid-yuandan": yuandan_bytes,
                "fid-slash": nested_slash_bytes,
                "fid-under": flat_underscore_bytes,
            }
            mid_entered = threading.Event()
            mid_release = threading.Event()
            pause_chunjie_once = [True]
            range_by_fid: dict[str, list[str]] = {}
            srv_url = [""]

            class CjkDownloadAliHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/cjk-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "cjk-code"})
                        return
                    if self.path.startswith("/cdn-cjk/"):
                        fid = self.path.rsplit("/", 1)[-1]
                        blob = blobs[fid]
                        rng = self.headers.get("Range", "")
                        range_by_fid.setdefault(fid, []).append(rng)
                        start = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
                        payload = blob[start:]
                        if fid == "fid-chunjie" and pause_chunjie_once[0]:
                            pause_chunjie_once[0] = False
                            self.send_response(206 if start > 0 else 200)
                            self.send_header("Content-Type", "application/octet-stream")
                            self.send_header("Content-Length", str(len(payload)))
                            if start > 0:
                                self.send_header("Content-Range", f"bytes {start}-{len(blob) - 1}/{len(blob)}")
                            self.end_headers()
                            self.wfile.write(payload[:65536])
                            self.wfile.flush()
                            mid_entered.set()
                            mid_release.wait(timeout=5.0)
                            return
                        self.send_response(206 if start > 0 else 200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(payload)))
                        if start > 0:
                            self.send_header("Content-Range", f"bytes {start}-{len(blob) - 1}/{len(blob)}")
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "cjk-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/cjk", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json(200, {"access_token": "cjk-tok", "refresh_token": "cjk-ref", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json(200, {"user_id": "cjk-owner", "nick_name": "中文分片隔离", "default_drive_id": "drv-cjk"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._send_json(200, {"file_id": "fld-cjk-root", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        parent_id = body.get("parent_file_id")
                        if parent_id == "fld-cjk-root":
                            self._send_json(200, {"items": list(remote_items), "next_marker": ""})
                        elif parent_id == "fld-sub-a":
                            self._send_json(
                                200,
                                {
                                    "items": [
                                        {"file_id": "fid-slash", "name": "b.bin", "type": "file", "size": len(nested_slash_bytes)}
                                    ],
                                    "next_marker": "",
                                },
                            )
                        else:
                            self._send_json(200, {"items": [], "next_marker": ""})
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = str(body.get("file_id") or "")
                        self._send_json(200, {"url": f"{srv_url[0]}/cdn-cjk/{fid}"})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            cjk_srv = ThreadingHTTPServer(("127.0.0.1", 0), CjkDownloadAliHandler)
            threading.Thread(target=cjk_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{cjk_srv.server_address[1]}"
            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=root / "cjk-dl-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_url[0]},
                ),
            )
            try:
                backend.verify_and_save_app_id("cjk-app-1")
                backend.poll_qr_session()
                dl_task = backend.create_task(
                    name="中文文件名分片防碰撞",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/FestivalDocs",
                    schedule="manual",
                )
                # Verify distinct `.part` paths for `a/b.bin` vs `a_b.bin` and `元旦.bin` vs `春节.bin`
                p_slash = backend.create_tracked_partial_artifact(
                    task_id=dl_task["id"], filename="a/b.bin", content=b"123", in_nas_dir=True
                )
                p_under = backend.create_tracked_partial_artifact(
                    task_id=dl_task["id"], filename="a_b.bin", content=b"456", in_nas_dir=True
                )
                self.assertNotEqual(p_slash, p_under)
                p_slash.unlink()
                p_under.unlink()

                backend.mutate_task(task_id=dl_task["id"], action="run_now")
                self.assertTrue(mid_entered.wait(timeout=4.0))
                docs_dir = pool_mount / "u10001" / "data" / "Documents"
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not any(
                    p.is_file() and p.stat().st_size >= 65536 for p in docs_dir.glob(".*.part")
                ):
                    time.sleep(0.02)
                backend.mutate_task(task_id=dl_task["id"], action="pause")
                time.sleep(0.15)
                mid_release.set()
                time.sleep(0.05)

                # Insert `元旦.bin` (U+5143 sorts BEFORE `春` U+6625!), `a/b.bin`, and `a_b.bin`
                # PLUS plant an unledgered stale `.part` for `元旦.bin` to prove unledgered `.part` is truncated, NEVER spliced!
                yuandan_stale_part = backend.create_tracked_partial_artifact(
                    task_id=dl_task["id"],
                    filename="元旦.bin",
                    content=b"Z" * 65536,
                    in_nas_dir=True,
                )
                self.assertTrue(yuandan_stale_part.is_file())
                remote_items[:] = [
                    {
                        "file_id": "fid-yuandan",
                        "name": "元旦.bin",
                        "type": "file",
                        "size": len(yuandan_bytes),
                        "content_hash_name": "crc64",
                        "content_hash": "99999",
                    },
                    {
                        "file_id": "fid-chunjie",
                        "name": "春节.bin",
                        "type": "file",
                        "size": len(chunjie_bytes),
                        "content_hash_name": "crc64",
                        "content_hash": "12345",
                    },
                    {"file_id": "fld-sub-a", "name": "a", "type": "folder"},
                    {"file_id": "fid-under", "name": "a_b.bin", "type": "file", "size": len(flat_underscore_bytes)},
                ]

                backend.mutate_task(task_id=dl_task["id"], action="resume")
                deadline = time.monotonic() + 5.0
                cur_t = {}
                while time.monotonic() < deadline:
                    cur_t = next(t for t in backend.get_status()["tasks"] if t["id"] == dl_task["id"])
                    if cur_t["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_t.get("serverConfirmedCompleted"))

                # `元旦.bin` had NO ledger entry -> downloaded from byte 0 (`Range == ""`), NOT spliced onto `Z` * 65536 or `春节.bin`!
                self.assertEqual(range_by_fid["fid-yuandan"], [""])
                self.assertEqual((docs_dir / "元旦.bin").read_bytes(), yuandan_bytes)
                # `春节.bin` preserved its own digest-isolated `.part` and resumed cleanly at `bytes=65536-`!
                self.assertIn("bytes=65536-", range_by_fid["fid-chunjie"])
                self.assertEqual((docs_dir / "春节.bin").read_bytes(), chunjie_bytes)
                self.assertEqual((docs_dir / "a" / "b.bin").read_bytes(), nested_slash_bytes)
                self.assertEqual((docs_dir / "a_b.bin").read_bytes(), flat_underscore_bytes)
            finally:
                mid_release.set()
                backend.close()
                cjk_srv.shutdown()
                cjk_srv.server_close()

    def test_open115_qrcode_status_route_pending_expired_and_strict_token_envelope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            qr_status_mode = ["waiting_scan"]  # "waiting_scan" | "scanned" | "expired" | "confirmed"
            token_mode = ["biz_error_200"]  # "biz_error_200" | "ok"
            status_queries: list[dict[str, str]] = []
            token_exchange_calls = [0]

            class Strict115QrHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                    if parsed.path == "/get/status/":
                        status_queries.append(qs)
                        if qr_status_mode[0] == "waiting_scan":
                            self._send_json(200, {"state": 1, "code": 0, "data": {"status": 0}})
                        elif qr_status_mode[0] == "scanned":
                            self._send_json(200, {"state": 1, "code": 0, "data": {"status": 1}})
                        elif qr_status_mode[0] == "expired":
                            self._send_json(200, {"state": 0, "code": 40199002, "message": "二维码已过期", "data": {}})
                        else:
                            self._send_json(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if parsed.path == "/open/user/info":
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {"user_id": "u115-strict", "user_name": "115扫码对账账号"},
                            },
                        )
                        return
                    self._send_json(404, {"state": 0, "code": 404})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 0:
                        self.rfile.read(length)
                    if self.path == "/open/authDeviceCode":
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "uid": "uid-115-strict-1",
                                    "time": 1795000123,
                                    "sign": "sign-115-strict-abc",
                                    "qrcode": "https://qrcode.115.com/strict/1",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path == "/open/deviceCodeToToken":
                        token_exchange_calls[0] += 1
                        if token_mode[0] == "biz_error_200":
                            # Exact real-world 115 HTTP 200 business error packet (`state: 0, code: 40101017`)
                            self._send_json(
                                200,
                                {
                                    "state": 0,
                                    "code": 40101017,
                                    "errno": 40101017,
                                    "data": {},
                                    "message": "老乡验证失败！",
                                    "error": "老乡验证失败！",
                                },
                            )
                            return
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "access_token": "tok-115-strict-ok",
                                    "refresh_token": "ref-115-strict-ok",
                                    "expires_in": 7200,
                                },
                            },
                        )
                        return
                    self._send_json(404, {"state": 0, "code": 404})

            passport_srv = ThreadingHTTPServer(("127.0.0.1", 0), Strict115QrHandler)
            qrcode_srv = ThreadingHTTPServer(("127.0.0.1", 0), Strict115QrHandler)
            threading.Thread(target=passport_srv.serve_forever, daemon=True).start()
            threading.Thread(target=qrcode_srv.serve_forever, daemon=True).start()
            passport_url = f"http://127.0.0.1:{passport_srv.server_address[1]}"
            qrcode_url = f"http://127.0.0.1:{qrcode_srv.server_address[1]}"
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "strict-115-qr-state",
                pool_mount=root / "nas" / "pool0",
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={
                        "115sync": passport_url,
                        "115sync_qrcode": qrcode_url,
                    },
                ),
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-strict-app")
                # 1. `status == 0` and `status == 1` hit `qrcodeapi` ONLY (`deviceCodeToToken` NEVER called!)
                r0 = backend.poll_qr_session()
                self.assertEqual(r0["pollStatus"], "pending")
                self.assertEqual(token_exchange_calls[0], 0)
                self.assertEqual(
                    status_queries[-1],
                    {"uid": "uid-115-strict-1", "time": "1795000123", "sign": "sign-115-strict-abc"},
                )

                qr_status_mode[0] = "scanned"
                r1 = backend.poll_qr_session()
                self.assertEqual(r1["pollStatus"], "pending")
                self.assertEqual(token_exchange_calls[0], 0)

                # 2. `code == 40199002` returns `expired` cleanly without calling `deviceCodeToToken`
                qr_status_mode[0] = "expired"
                r_exp = backend.poll_qr_session()
                self.assertEqual(r_exp["pollStatus"], "expired")
                self.assertTrue(r_exp["qrExpired"])
                self.assertEqual(token_exchange_calls[0], 0)

                # 3. Refresh QR -> `status == 2` calls `deviceCodeToToken`; HTTP 200 `state:0, code:40101017` MUST fail closed (NOT pending!)
                backend.start_qr_session()
                qr_status_mode[0] = "confirmed"
                token_mode[0] = "biz_error_200"
                with self.assertRaises(SecurityBoundaryError) as ctx_40101017:
                    backend.poll_qr_session()
                self.assertEqual(ctx_40101017.exception.code, "auth_expired")
                self.assertEqual(token_exchange_calls[0], 1)

                # 4. Valid `deviceCodeToToken` envelope -> authorized + fetches `/open/user/info`
                token_mode[0] = "ok"
                r_ok = backend.poll_qr_session()
                self.assertEqual(r_ok["pollStatus"], "authorized")
                self.assertEqual(r_ok["activeAccount"]["accountId"], "u115-strict")
            finally:
                backend.close()
                passport_srv.shutdown()
                passport_srv.server_close()
                qrcode_srv.shutdown()
                qrcode_srv.server_close()

    def test_restart_recovers_inflight_transferring_and_confirming_tasks_and_reschedules_when_due(
        self,
    ) -> None:
        class CompletingGateway(StubCloudGateway):
            def __init__(self) -> None:
                super().__init__()
                self.resumed_offsets: list[int] = []

            def execute_resumable_sync(
                self,
                *,
                provider_id: str,
                app_id: str,
                access_token: str,
                direction: str,
                host_nas_dir: Path,
                cloud_path: str,
                resume_offset_bytes: int,
                partial_file_factory: Callable[[str], Path],
                progress_callback: Callable[[int, int, bool], bool],
                upload_state_factory: Callable[[str], Path] | None = None,
                io_guard: Any = None,
            ) -> dict[str, Any]:
                self.resumed_offsets.append(resume_offset_bytes)
                progress_callback(100, resume_offset_bytes + 4096, True)
                return {"completed": True, "transferredBytes": resume_offset_bytes + 4096}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "restart-recover-state"
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            now_sec = [1_795_100_000.0]
            gw1 = StubCloudGateway()

            b1 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw1,
                wall_clock=lambda: now_sec[0],
                start_workers=False,
            )
            try:
                b1.verify_and_save_app_id("115-open-884210")
                gw1.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-restart-1",
                    "accountName": "重启恢复账号",
                    "accessToken": "tok-restart-1",
                }
                b1.poll_qr_session()
                (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True, exist_ok=True)
                (pool_mount / "u10001" / "data" / "Downloads").mkdir(parents=True, exist_ok=True)
                sched_inflight = b1.create_task(
                    name="崩溃中断的定时任务",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Backup/Photos",
                    schedule="6h",
                )
                manual_confirming = b1.create_task(
                    name="崩溃中断的手动确认任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/Backup/Docs",
                    schedule="manual",
                )
                manual_paused = b1.create_task(
                    name="用户主动暂停的定时任务",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Downloads",
                    cloud_path="/Backup/Downloads",
                    schedule="1h",
                )
                b1.mutate_task(task_id=manual_paused["id"], action="pause")

                # Simulate crash/power loss while `sched_inflight` is `transferring` (45%, 65536 B)
                # and `manual_confirming` is `confirming` (100%, unconfirmed)
                b1.update_worker_progress(
                    worker_epoch=b1.current_epoch(),
                    account_id="acct-restart-1",
                    task_id=sched_inflight["id"],
                    percent=45,
                    offset_bytes=65536,
                    remote_confirmed=False,
                )
                b1.update_worker_progress(
                    worker_epoch=b1.current_epoch(),
                    account_id="acct-restart-1",
                    task_id=manual_confirming["id"],
                    percent=100,
                    offset_bytes=131072,
                    remote_confirmed=False,
                )
                t_pre = {t["id"]: t for t in b1.get_status()["tasks"]}
                self.assertEqual(t_pre[sched_inflight["id"]]["status"], "transferring")
                self.assertEqual(t_pre[manual_confirming["id"]]["status"], "confirming")
            finally:
                b1.close()

            # Restart backend -> zombie `transferring`/`confirming` states MUST normalize to `paused` with checkpoints intact!
            gw2 = CompletingGateway()
            b2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw2,
                wall_clock=lambda: now_sec[0],
                start_workers=True,
                scheduler_poll_sec=0.05,
            )
            try:
                t_after_boot = {t["id"]: t for t in b2.get_status()["tasks"]}
                self.assertEqual(t_after_boot[sched_inflight["id"]]["status"], "paused")
                self.assertEqual(t_after_boot[sched_inflight["id"]]["checkpointOffsetBytes"], 65536)
                self.assertIn("服务重启中断", t_after_boot[sched_inflight["id"]]["lastRunText"])
                self.assertEqual(t_after_boot[manual_confirming["id"]]["status"], "paused")
                self.assertEqual(t_after_boot[manual_confirming["id"]]["checkpointOffsetBytes"], 131072)
                self.assertFalse(t_after_boot[manual_confirming["id"]]["serverConfirmedCompleted"])

                # Advance clock by 1 day -> background scheduler loop is the single trigger re-enqueueing `sched_inflight`,
                # while explicitly user-paused `manual_paused` stays paused!
                now_sec[0] += 86400.0

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_map = {t["id"]: t for t in b2.get_status()["tasks"]}
                    if t_map[sched_inflight["id"]]["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.03)
                t_final = {t["id"]: t for t in b2.get_status()["tasks"]}
                self.assertTrue(t_final[sched_inflight["id"]]["serverConfirmedCompleted"])
                self.assertEqual(t_final[sched_inflight["id"]]["status"], "completed")
                self.assertEqual(gw2.resumed_offsets, [65536])
                self.assertEqual(t_final[manual_paused["id"]]["status"], "paused")
            finally:
                b2.close()

    def test_legitimate_json_file_with_code_and_message_keys_downloads_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            json_doc_bytes = b'{"code":"draft","message":"notes","state":false,"error":"none"}'
            json_doc_sha1 = hashlib.sha1(json_doc_bytes).hexdigest()
            srv_url = [""]

            class JsonFileCdnHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/js-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "js-code"})
                        return
                    if self.path == "/cdn-json/draft.json":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json; charset=utf-8")
                        self.send_header("Content-Length", str(len(json_doc_bytes)))
                        self.end_headers()
                        self.wfile.write(json_doc_bytes)
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length > 0:
                        self.rfile.read(length)
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "js-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/js", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json(200, {"access_token": "js-tok", "refresh_token": "js-ref", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json(200, {"user_id": "js-owner", "nick_name": "JSON文件下载", "default_drive_id": "drv-js"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._send_json(200, {"file_id": "fld-js", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        self._send_json(
                            200,
                            {
                                "items": [
                                    {
                                        "file_id": "fid-draft-json",
                                        "name": "draft.json",
                                        "type": "file",
                                        "size": len(json_doc_bytes),
                                        "content_hash_name": "sha1",
                                        "content_hash": json_doc_sha1,
                                    }
                                ],
                                "next_marker": "",
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        self._send_json(200, {"url": f"{srv_url[0]}/cdn-json/draft.json"})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            js_srv = ThreadingHTTPServer(("127.0.0.1", 0), JsonFileCdnHandler)
            threading.Thread(target=js_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{js_srv.server_address[1]}"
            backend = CloudSyncBackend(
                provider_id="aliyundrivesync",
                state_dir=root / "json-dl-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_url[0]},
                ),
            )
            try:
                backend.verify_and_save_app_id("js-app-1")
                backend.poll_qr_session()
                dl_task = backend.create_task(
                    name="JSON配置文件下载",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/Documents",
                    cloud_path="/Configs",
                    schedule="manual",
                )
                backend.mutate_task(task_id=dl_task["id"], action="run_now")
                deadline = time.monotonic() + 4.0
                cur = {}
                while time.monotonic() < deadline:
                    cur = next(t for t in backend.get_status()["tasks"] if t["id"] == dl_task["id"])
                    if cur["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.03)
                self.assertTrue(cur.get("serverConfirmedCompleted"), f"unexpected task state: {cur}")
                saved_json = pool_mount / "u10001" / "data" / "Documents" / "draft.json"
                self.assertEqual(saved_json.read_bytes(), json_doc_bytes)
            finally:
                backend.close()
                js_srv.shutdown()
                js_srv.server_close()

    def test_aliyundrive_periodic_and_direct_uploads_skip_unchanged_files_across_runs(self) -> None:
        from hub.services.cloudsync_service import AliyunDriveOpenTransferAdapter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            photos_dir = pool_mount / "u10001" / "data" / "Photos"
            photos_dir.mkdir(parents=True, exist_ok=True)
            (photos_dir / "keep.jpg").write_bytes(b"UNCHANGED-PHOTO-BYTES")
            (photos_dir / "edit.txt").write_bytes(b"v1-notes")

            file_creates: list[str] = []
            up_buffers: dict[str, dict[int, bytes]] = {}
            up_names: dict[str, str] = {}
            up_meta: dict[str, tuple[str, str, str, int, str]] = {}
            remote_ali_by_parent: dict[str, dict[str, dict[str, Any]]] = {}
            remote_115_by_cid: dict[str, dict[str, tuple[int, str]]] = {}
            seq = [0]
            folder_epoch = [1]
            cid_115 = ["cid-100"]
            uploads_115: list[str] = []
            srv_url = [""]
            now_sec = [1_795_200_000.0]

            class IncrementalAliHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if self.path == "/oauth/qrcode/inc-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "inc-code"})
                        return
                    if parsed.path == "/open/ufile/files":
                        req_cid = (qs.get("cid") or ["0"])[0]
                        if req_cid == "0":
                            self._send_json(
                                200,
                                {
                                    "state": True,
                                    "code": 0,
                                    "count": 1,
                                    "data": [{"fid": cid_115[0], "fn": "DirectBackup", "fc": "0"}],
                                },
                            )
                            return
                        files_map = remote_115_by_cid.get(req_cid, {})
                        data_items = [
                            {
                                "fid": f"115-{req_cid}-{fn}",
                                "fn": fn,
                                "fc": "1",
                                "fs": fsize,
                                "sha1": fsha,
                            }
                            for fn, (fsize, fsha) in sorted(files_map.items())
                        ]
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "count": len(data_items),
                                "data": data_items,
                            },
                        )
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_PUT(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length) if length > 0 else b""
                    if parsed.path.startswith("/oss-inc/"):
                        _, _, uid, p_str = parsed.path.split("/", 3)
                        up_buffers.setdefault(uid, {})[int(p_str)] = chunk
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    if self.path == "/open/folder/get_info":
                        self._send_json(
                            200,
                            {"state": True, "code": 0, "data": {"file_id": cid_115[0]}},
                        )
                        return
                    if self.path == "/open/upload/init":
                        form = urllib.parse.parse_qs(raw_body)
                        fname_115 = form.get("file_name", [""])[0]
                        target_raw = form.get("target", ["U_1_0"])[0]
                        target_cid_val = target_raw.rsplit("_", 1)[-1]
                        fsize_115 = int(form.get("file_size", ["0"])[0])
                        fsha_115 = form.get("fileid", [""])[0].upper()
                        uploads_115.append(fname_115)
                        remote_115_by_cid.setdefault(target_cid_val, {})[fname_115] = (fsize_115, fsha_115)
                        self._send_json(200, {"state": True, "code": 0, "data": {"status": 2}})
                        return
                    body = json.loads(raw_body or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "inc-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/inc", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        self._send_json(200, {"access_token": "inc-tok", "refresh_token": "inc-ref", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._send_json(200, {"user_id": "inc-owner", "nick_name": "增量去重验证", "default_drive_id": "drv-inc"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        parent_id = str(body.get("parent_file_id") or "")
                        f_map = remote_ali_by_parent.get(parent_id, {})
                        self._send_json(
                            200,
                            {"items": [dict(v) for _, v in sorted(f_map.items())], "next_marker": ""},
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            self._send_json(
                                200,
                                {"file_id": f"fld-{body.get('name')}-e{folder_epoch[0]}", "type": "folder"},
                            )
                            return
                        fname = str(body.get("name") or "")
                        parent_id = str(body.get("parent_file_id") or "")
                        file_creates.append(fname)
                        seq[0] += 1
                        fid = f"inc-f-{seq[0]}"
                        uid = f"inc-u-{seq[0]}"
                        up_names[uid] = fname
                        up_meta[uid] = (
                            parent_id,
                            fname,
                            fid,
                            int(body.get("size") or 0),
                            str(body.get("content_hash") or ""),
                        )
                        plist = [
                            {"part_number": p["part_number"], "upload_url": f"{srv_url[0]}/oss-inc/{uid}/{p['part_number']}"}
                            for p in body.get("part_info_list", [])
                        ]
                        self._send_json(200, {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": plist})
                        return
                    if self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or "")
                        parent_id, fname, fid, fsize, fhash = up_meta[uid]
                        remote_ali_by_parent.setdefault(parent_id, {})[fname] = {
                            "file_id": fid,
                            "parent_file_id": parent_id,
                            "name": fname,
                            "type": "file",
                            "size": fsize,
                            "content_hash_name": "sha1",
                            "content_hash": fhash,
                        }
                        self._send_json(200, {"file_id": body["file_id"], "name": up_names[uid]})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            inc_srv = ThreadingHTTPServer(("127.0.0.1", 0), IncrementalAliHandler)
            threading.Thread(target=inc_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{inc_srv.server_address[1]}"
            try:
                # 1. Direct adapter back-to-back runs on persistent ledger dir: 2nd identical run issues ZERO file `openFile/create`!
                direct_ledger_dir = root / "direct-ledger"
                direct_ledger_dir.mkdir(parents=True, exist_ok=True)
                adapter = AliyunDriveOpenTransferAdapter(
                    api_base=srv_url[0],
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                adapter.execute_upload(
                    access_token="inc-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: direct_ledger_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(sorted(file_creates), ["edit.txt", "keep.jpg"])
                file_creates.clear()
                adapter.execute_upload(
                    access_token="inc-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: direct_ledger_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(file_creates, [])

                # 1b. If `/DirectBackup` is deleted & recreated on AliyunDrive (new folder ID `fld-DirectBackup-e2`),
                # the committed manifest MUST NOT skip — ALL files MUST be uploaded into the new folder!
                folder_epoch[0] = 2
                adapter.execute_upload(
                    access_token="inc-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: direct_ledger_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(sorted(file_creates), ["edit.txt", "keep.jpg"])
                file_creates.clear()

                # 1b-single. Keeping AliyunDrive folder ID `fld-DirectBackup-e2` unchanged while deleting ONLY `keep.jpg`
                # remotely MUST re-upload `keep.jpg` (while still skipping intact `edit.txt`)!
                del remote_ali_by_parent["fld-DirectBackup-e2"]["keep.jpg"]
                adapter.execute_upload(
                    access_token="inc-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: direct_ledger_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(file_creates, ["keep.jpg"])
                self.assertEqual(sorted(remote_ali_by_parent["fld-DirectBackup-e2"].keys()), ["edit.txt", "keep.jpg"])
                file_creates.clear()

                # 1c. Same guarantee on `Open115TransferAdapter`: same `/DirectBackup` resolving to `cid-100` skips on 2nd run,
                # then resolving to recreated empty `cid-200` MUST re-upload ALL files!
                from hub.services.cloudsync_service import Open115TransferAdapter
                ledger_115_dir = root / "direct-115-ledger"
                ledger_115_dir.mkdir(parents=True, exist_ok=True)
                adapter_115 = Open115TransferAdapter(
                    api_base=srv_url[0],
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                adapter_115.execute_upload(
                    access_token="115-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: ledger_115_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(sorted(uploads_115), ["edit.txt", "keep.jpg"])
                uploads_115.clear()
                adapter_115.execute_upload(
                    access_token="115-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: ledger_115_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(uploads_115, [])
                cid_115[0] = "cid-200"
                adapter_115.execute_upload(
                    access_token="115-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: ledger_115_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(sorted(uploads_115), ["edit.txt", "keep.jpg"])
                uploads_115.clear()

                # 1c-single. Keeping 115 folder CID `cid-200` unchanged while deleting ONLY `keep.jpg` remotely
                # MUST re-upload `keep.jpg` (while still skipping intact `edit.txt`)!
                del remote_115_by_cid["cid-200"]["keep.jpg"]
                adapter_115.execute_upload(
                    access_token="115-tok",
                    host_nas_dir=photos_dir,
                    cloud_path="/DirectBackup",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: ledger_115_dir / f"{k}.upload-session.json",
                )
                self.assertEqual(uploads_115, ["keep.jpg"])
                self.assertEqual(sorted(remote_115_by_cid["cid-200"].keys()), ["edit.txt", "keep.jpg"])

                # 2. Periodic `CloudSyncBackend` scheduled runs (single background scheduler trigger, zero manual race!):
                backend = CloudSyncBackend(
                    provider_id="aliyundrivesync",
                    state_dir=root / "inc-backend-state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"aliyundrivesync": srv_url[0]},
                    ),
                    wall_clock=lambda: now_sec[0],
                    start_workers=True,
                    scheduler_poll_sec=0.05,
                )
                try:
                    backend.verify_and_save_app_id("inc-app-1")
                    backend.poll_qr_session()
                    sched_task = backend.create_task(
                        name="阿里云盘定时增量上传",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Photos",
                        cloud_path="/ScheduledPhotos",
                        schedule="1h",
                    )

                    def _wait_completed_run(expected_run_seq: int) -> None:
                        deadline = time.monotonic() + 4.0
                        while time.monotonic() < deadline:
                            with backend._lock:
                                acct_internal = backend._state["accounts"][backend._state["activeAccountId"]]
                                t_internal = next(t for t in acct_internal["tasks"] if t["id"] == sched_task["id"])
                                cur_seq = int(t_internal.get("runSeq") or 0)
                            cur = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                            if cur_seq >= expected_run_seq and cur["status"] == "completed" and cur["serverConfirmedCompleted"]:
                                return
                            time.sleep(0.03)
                        self.fail(f"scheduled upload run #{expected_run_seq} did not complete")

                    # Periodic Run #1
                    now_sec[0] += 3601.0
                    _wait_completed_run(1)
                    self.assertEqual(sorted(file_creates), ["edit.txt", "keep.jpg"])
                    file_creates.clear()

                    # Periodic Run #2 (zero local changes) -> ZERO `openFile/create` calls!
                    now_sec[0] += 3601.0
                    _wait_completed_run(2)
                    self.assertEqual(file_creates, [])

                    # Periodic Run #3 (`edit.txt` modified, `keep.jpg` unchanged) -> ONLY `edit.txt` created!
                    (photos_dir / "edit.txt").write_bytes(b"v2-updated-notes")
                    now_sec[0] += 3601.0
                    _wait_completed_run(3)
                    self.assertEqual(file_creates, ["edit.txt"])
                finally:
                    backend.close()
            finally:
                inc_srv.shutdown()
                inc_srv.server_close()

    def test_expired_access_token_auto_refreshes_on_115_and_aliyundrive_scheduled_sync_and_health_check(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs_dir = pool_mount / "u10001" / "data" / "Documents"
            docs_dir.mkdir(parents=True, exist_ok=True)
            (docs_dir / "token-renew.txt").write_bytes(b"auto-refresh-payload")

            refresh_calls_115: list[str] = []
            refresh_calls_ali: list[dict[str, Any]] = []
            valid_115_access = ["115-tok-v1"]
            valid_115_refresh = ["115-ref-v1"]
            allow_115_refresh = [True]
            valid_ali_access = ["ali-tok-v1"]
            valid_ali_refresh = ["ali-ref-v1"]
            ali_refresh_outage = [False]
            srv_url = [""]
            now_sec = [1_795_300_000.0]

            class RefreshBothProvidersHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/get/status/":
                        self._send_json(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if parsed.path == "/open/user/info":
                        if self.headers.get("Authorization") != f"Bearer {valid_115_access[0]}":
                            self._send_json(401, {"state": 0, "code": 40140125, "message": "token expired"})
                            return
                        self._send_json(200, {"state": 1, "code": 0, "data": {"user_id": "u115-ref", "user_name": "115自动续期"}})
                        return
                    if parsed.path == "/oauth/qrcode/ref-ali-sid/status":
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "ref-ali-code"})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    # 115 endpoints
                    if self.path == "/open/authDeviceCode":
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "uid": "u115-qr-ref",
                                    "time": 1795300001,
                                    "sign": "sig-ref-1",
                                    "qrcode": "https://qrcode.115.com/ref",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path == "/open/deviceCodeToToken":
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "access_token": valid_115_access[0],
                                    "refresh_token": valid_115_refresh[0],
                                    "expires_in": 7200,
                                },
                            },
                        )
                        return
                    if self.path == "/open/refreshToken":
                        form = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
                        got_ref = form.get("refresh_token", "")
                        refresh_calls_115.append(got_ref)
                        if not allow_115_refresh[0] or got_ref != valid_115_refresh[0]:
                            self._send_json(200, {"state": 0, "code": 40140116, "message": "refresh_token expired", "data": {}})
                            return
                        valid_115_access[0] = "115-tok-v2-rotated"
                        valid_115_refresh[0] = "115-ref-v2-rotated"
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "access_token": valid_115_access[0],
                                    "refresh_token": valid_115_refresh[0],
                                    "expires_in": 7200,
                                },
                            },
                        )
                        return
                    if self.path == "/open/folder/get_info":
                        if self.headers.get("Authorization") != f"Bearer {valid_115_access[0]}":
                            self._send_json(200, {"state": 0, "code": 40140125, "message": "access_token expired"})
                            return
                        self._send_json(200, {"state": 1, "code": 0, "data": {"file_id": "cid-ref-115"}})
                        return
                    if self.path == "/open/upload/init":
                        if self.headers.get("Authorization") != f"Bearer {valid_115_access[0]}":
                            self._send_json(200, {"state": 0, "code": 40140125, "message": "access_token expired"})
                            return
                        # Rapid upload status=2 once valid rotated token is presented
                        self._send_json(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return

                    # AliyunDrive endpoints
                    body = json.loads(raw or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        self._send_json(200, {"sid": "ref-ali-sid", "qrCodeUrl": "https://openapi.alipan.com/qr/ref", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        if body.get("grant_type") == "refresh_token":
                            refresh_calls_ali.append(body)
                            if ali_refresh_outage[0]:
                                self._send_json(503, {"message": "service temporarily unavailable"})
                                return
                            if body.get("refresh_token") != valid_ali_refresh[0]:
                                self._send_json(400, {"code": "InvalidParameter.RefreshToken", "message": "expired"})
                                return
                            valid_ali_access[0] = "ali-tok-v2-rotated"
                            valid_ali_refresh[0] = "ali-ref-v2-rotated"
                            self._send_json(
                                200,
                                {
                                    "access_token": valid_ali_access[0],
                                    "refresh_token": valid_ali_refresh[0],
                                    "expires_in": 7200,
                                },
                            )
                            return
                        self._send_json(
                            200,
                            {
                                "access_token": valid_ali_access[0],
                                "refresh_token": valid_ali_refresh[0],
                                "expires_in": 7200,
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        if self.headers.get("Authorization") != f"Bearer {valid_ali_access[0]}":
                            self._send_json(401, {"code": "AccessTokenInvalid", "message": "access token expired"})
                            return
                        self._send_json(200, {"user_id": "uali-ref", "nick_name": "阿里云自动续期", "default_drive_id": "drv-ref"})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if self.headers.get("Authorization") != f"Bearer {valid_ali_access[0]}":
                            self._send_json(401, {"code": "AccessTokenInvalid", "message": "access token expired"})
                            return
                        if body.get("type") == "folder":
                            self._send_json(200, {"file_id": "fld-ref-ali", "type": "folder"})
                            return
                        self._send_json(200, {"file_id": "fid-rapid-ref", "rapid_upload": True})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            ref_srv = ThreadingHTTPServer(("127.0.0.1", 0), RefreshBothProvidersHandler)
            threading.Thread(target=ref_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{ref_srv.server_address[1]}"
            try:
                # --- 1. 115sync scheduled task & health check auto-renew expired access_token via `/open/refreshToken` ---
                b115 = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=root / "ref-115-state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"115sync": srv_url[0]},
                    ),
                    wall_clock=lambda: now_sec[0],
                    start_workers=True,
                    scheduler_poll_sec=0.05,
                )
                try:
                    b115.verify_and_save_app_id("115-ref-app")
                    b115.poll_qr_session()
                    t115 = b115.create_task(
                        name="115令牌过期自动续期同步",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Documents",
                        cloud_path="/Renew115",
                        schedule="1h",
                    )
                    # Expire initial access token on server (`115-tok-v1` is no longer accepted!)
                    valid_115_access[0] = "server-invalidated-v1"
                    now_sec[0] += 3601.0
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        cur = next(t for t in b115.get_status()["tasks"] if t["id"] == t115["id"])
                        if cur["serverConfirmedCompleted"]:
                            break
                        time.sleep(0.03)
                    st115 = b115.get_status()
                    self.assertEqual(st115["phase"], "connected")
                    self.assertIsNone(st115["exceptionType"])
                    self.assertTrue(st115["tasks"][0]["serverConfirmedCompleted"])
                    self.assertEqual(refresh_calls_115, ["115-ref-v1"])

                    # When BOTH access token AND refresh token are revoked -> fails closed into `auth_expired` and skips scheduler!
                    allow_115_refresh[0] = False
                    valid_115_access[0] = "revoked-all"
                    now_sec[0] += 3601.0
                    st_revoked = b115.check_connection_health()
                    self.assertEqual(st_revoked["phase"], "exception")
                    self.assertEqual(st_revoked["exceptionType"], "auth_expired")
                    self.assertEqual(b115.tick_scheduler(), [])
                finally:
                    b115.close()

                # --- 2. AliyunDrive: transient refresh network outage sets `network_unreachable` (NOT `auth_expired`),
                #     preserving periodic scheduler automatic retry once connectivity recovers! ---
                bali = CloudSyncBackend(
                    provider_id="aliyundrivesync",
                    state_dir=root / "ref-ali-state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"aliyundrivesync": srv_url[0]},
                    ),
                    wall_clock=lambda: now_sec[0],
                    start_workers=True,
                    scheduler_poll_sec=0.05,
                )
                try:
                    bali.verify_and_save_app_id("ali-ref-app")
                    bali.poll_qr_session()
                    tali = bali.create_task(
                        name="阿里云令牌过期自动续期同步",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Documents",
                        cloud_path="/RenewAli",
                        schedule="1h",
                    )
                    valid_ali_access[0] = "server-invalidated-ali-v1"
                    ali_refresh_outage[0] = True
                    st_outage = bali.check_connection_health()
                    self.assertEqual(st_outage["phase"], "exception")
                    self.assertEqual(st_outage["exceptionType"], "network_unreachable")
                    self.assertEqual(len(refresh_calls_ali), 1)

                    # Restore refresh endpoint and advance periodic clock: scheduler MUST auto-retry & recover!
                    ali_refresh_outage[0] = False
                    now_sec[0] += 3601.0
                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        cur_a = next(t for t in bali.get_status()["tasks"] if t["id"] == tali["id"])
                        if cur_a["serverConfirmedCompleted"]:
                            break
                        time.sleep(0.03)
                    st_ali = bali.get_status()
                    self.assertEqual(st_ali["phase"], "connected")
                    self.assertIsNone(st_ali["exceptionType"])
                    self.assertTrue(st_ali["tasks"][0]["serverConfirmedCompleted"])
                    self.assertEqual(len(refresh_calls_ali), 2)
                    self.assertEqual(refresh_calls_ali[-1]["grant_type"], "refresh_token")
                    self.assertEqual(refresh_calls_ali[-1]["refresh_token"], "ali-ref-v1")
                finally:
                    bali.close()
            finally:
                ref_srv.shutdown()
                ref_srv.server_close()

    def test_pkce_code_verifier_survives_service_restart_and_concurrent_token_refresh_serializes(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Documents").mkdir(parents=True, exist_ok=True)
            (pool_mount / "u10001" / "data" / "Documents" / "doc.txt").write_bytes(b"pkce-and-refresh-doc")

            challenges_115: dict[str, str] = {}
            challenges_ali: dict[str, str] = {}
            active_ali_access = ["ali-tok-v1"]
            consumed_ali_refresh: set[str] = set()
            ali_refresh_calls: list[str] = []
            refresh_gate_entered = threading.Event()
            refresh_gate_release = threading.Event()
            srv_url = [""]

            class StrictPkceAndRotatingRefreshHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/get/status/":
                        self._send_json(200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if parsed.path == "/open/user/info":
                        self._send_json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": {"user_id": "115-pkce-u1", "user_name": "115重启扫码用户"},
                            },
                        )
                        return
                    if parsed.path.startswith("/oauth/qrcode/") and parsed.path.endswith("/status"):
                        self._send_json(200, {"status": "LoginSuccess", "authCode": "ali-pkce-code"})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    if self.path == "/open/authDeviceCode":
                        form = urllib.parse.parse_qs(raw)
                        uid = "115-uid-restart"
                        challenges_115[uid] = form.get("code_challenge", [""])[0]
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {
                                    "uid": uid,
                                    "qrcode": "https://qrcodeapi.115.com/qr/restart",
                                    "time": 1795500000,
                                    "sign": "sig-restart-115",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path == "/open/deviceCodeToToken":
                        form = urllib.parse.parse_qs(raw)
                        uid = form.get("uid", [""])[0]
                        verifier = form.get("code_verifier", [""])[0]
                        computed_challenge = (
                            base64.b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii")
                            if verifier
                            else ""
                        )
                        if not verifier or computed_challenge != challenges_115.get(uid):
                            self._send_json(400, {"state": 0, "code": 40140117, "message": "PKCE code_verifier mismatch"})
                            return
                        self._send_json(
                            200,
                            {
                                "state": 1,
                                "code": 0,
                                "data": {"access_token": "115-pkce-tok", "refresh_token": "115-pkce-ref"},
                            },
                        )
                        return

                    body = json.loads(raw or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        sid = f"ali-sid-{len(challenges_ali) + 1}"
                        challenges_ali[sid] = str(body.get("code_challenge") or "")
                        self._send_json(
                            200,
                            {"sid": sid, "qrCodeUrl": f"https://openapi.alipan.com/qr/{sid}", "expires_in": 300},
                        )
                        return
                    if self.path == "/oauth/access_token":
                        gt = body.get("grant_type")
                        if gt == "authorization_code":
                            verifier_ali = str(body.get("code_verifier") or "")
                            if not verifier_ali or verifier_ali not in challenges_ali.values():
                                self._send_json(400, {"code": "InvalidCodeVerifier", "message": "PKCE verifier missing"})
                                return
                            self._send_json(
                                200,
                                {
                                    "access_token": active_ali_access[0],
                                    "refresh_token": "ali-ref-single-v1",
                                    "expires_in": 7200,
                                },
                            )
                            return
                        if gt == "refresh_token":
                            rt = str(body.get("refresh_token") or "")
                            ali_refresh_calls.append(rt)
                            if rt in consumed_ali_refresh or rt != "ali-ref-single-v1":
                                self._send_json(401, {"code": "AccessTokenInvalid", "message": "refresh token replayed"})
                                return
                            consumed_ali_refresh.add(rt)
                            refresh_gate_entered.set()
                            refresh_gate_release.wait(timeout=4.0)
                            active_ali_access[0] = "ali-tok-v2"
                            self._send_json(
                                200,
                                {
                                    "access_token": "ali-tok-v2",
                                    "refresh_token": "ali-ref-single-v2",
                                    "expires_in": 7200,
                                },
                            )
                            return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        auth_hdr = self.headers.get("Authorization", "")
                        if auth_hdr != f"Bearer {active_ali_access[0]}":
                            self._send_json(401, {"code": "AccessTokenInvalid", "message": "expired"})
                            return
                        self._send_json(
                            200,
                            {"user_id": "ali-pkce-u1", "nick_name": "阿里重启扫码用户", "default_drive_id": "drv-pkce"},
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        auth_hdr = self.headers.get("Authorization", "")
                        if auth_hdr != f"Bearer {active_ali_access[0]}":
                            self._send_json(401, {"code": "AccessTokenInvalid", "message": "expired"})
                            return
                        if body.get("type") == "folder":
                            self._send_json(200, {"file_id": f"fld-{body.get('name')}", "type": "folder"})
                            return
                        self._send_json(200, {"file_id": "ali-rapid-f1", "rapid_upload": True})
                        return
                    self._send_json(404, {"code": "NotFound", "message": "not found"})

            pkce_srv = ThreadingHTTPServer(("127.0.0.1", 0), StrictPkceAndRotatingRefreshHandler)
            threading.Thread(target=pkce_srv.serve_forever, daemon=True).start()
            srv_url[0] = f"http://127.0.0.1:{pkce_srv.server_address[1]}"
            try:
                # 1. 115sync: start QR via `verify_and_save_app_id`, restart process, then complete PKCE scan!
                st_115_dir = root / "pkce-115-state"
                b115_init = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_115_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"115sync": srv_url[0], "115sync_qrcode": srv_url[0]},
                    ),
                    start_workers=False,
                )
                try:
                    pub_115 = b115_init.verify_and_save_app_id("115-pkce-app")
                    self.assertNotIn("codeVerifier", json.dumps(pub_115))
                finally:
                    b115_init.close()

                # Brand-new backend + brand-new gateway (in-memory `_pkce_verifiers` is completely empty!)
                b115_restarted = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_115_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"115sync": srv_url[0], "115sync_qrcode": srv_url[0]},
                    ),
                    start_workers=False,
                )
                try:
                    poll_115 = b115_restarted.poll_qr_session()
                    self.assertEqual(poll_115["pollStatus"], "authorized")
                    self.assertEqual(poll_115["phase"], "connected")
                    disk_115 = json.loads((st_115_dir / "cloudsync-state.json").read_text(encoding="utf-8"))
                    self.assertIsNone(disk_115["pendingQr"])
                finally:
                    b115_restarted.close()

                # 2. AliyunDrive: start QR via `start_qr_session`, restart process, complete PKCE scan,
                #    then trigger concurrent `check_connection_health` + transfer job on expired token!
                st_ali_dir = root / "pkce-ali-state"
                bali_init = CloudSyncBackend(
                    provider_id="aliyundrivesync",
                    state_dir=st_ali_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"aliyundrivesync": srv_url[0]},
                    ),
                    start_workers=False,
                )
                try:
                    bali_init.verify_and_save_app_id("ali-pkce-app")
                    pub_ali = bali_init.start_qr_session()
                    self.assertNotIn("codeVerifier", json.dumps(pub_ali))
                finally:
                    bali_init.close()

                bali_restarted = CloudSyncBackend(
                    provider_id="aliyundrivesync",
                    state_dir=st_ali_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=RealHttpCloudProviderGateway(
                        timeout_sec=4.0,
                        api_base_overrides={"aliyundrivesync": srv_url[0]},
                    ),
                    start_workers=True,
                    scheduler_poll_sec=1.0,
                )
                try:
                    poll_ali = bali_restarted.poll_qr_session()
                    self.assertEqual(poll_ali["pollStatus"], "authorized")
                    self.assertEqual(poll_ali["phase"], "connected")

                    task_ali = bali_restarted.create_task(
                        name="并发续期验证任务",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Documents",
                        cloud_path="/ConcurrentRefresh",
                        schedule="manual",
                    )

                    # Invalidate `ali-tok-v1` on server so BOTH worker & health check hit 401 simultaneously!
                    active_ali_access[0] = "invalidated-ali-v1"
                    health_result: list[dict[str, Any]] = []

                    def _run_health() -> None:
                        health_result.append(bali_restarted.check_connection_health())

                    bali_restarted.mutate_task(task_id=task_ali["id"], action="run_now")
                    ht = threading.Thread(target=_run_health, daemon=True)
                    ht.start()

                    self.assertTrue(refresh_gate_entered.wait(timeout=3.0))
                    # Give second thread time to enter `_try_refresh_account_token` and wait on `_get_refresh_lock`
                    time.sleep(0.08)
                    refresh_gate_release.set()
                    ht.join(timeout=4.0)

                    deadline = time.monotonic() + 4.0
                    while time.monotonic() < deadline:
                        cur_t = next(t for t in bali_restarted.get_status()["tasks"] if t["id"] == task_ali["id"])
                        if cur_t["serverConfirmedCompleted"]:
                            break
                        time.sleep(0.03)

                    final_st = bali_restarted.get_status()
                    self.assertEqual(final_st["phase"], "connected")
                    self.assertIsNone(final_st["exceptionType"])
                    self.assertTrue(final_st["tasks"][0]["serverConfirmedCompleted"])
                    # Single-use `ali-ref-single-v1` was exchanged ONLY ONCE across both concurrent callers!
                    self.assertEqual(ali_refresh_calls, ["ali-ref-single-v1"])
                    self.assertEqual(health_result[0]["phase"], "connected")
                    self.assertIsNone(health_result[0]["exceptionType"])
                finally:
                    refresh_gate_release.set()
                    bali_restarted.close()
            finally:
                pkce_srv.shutdown()
                pkce_srv.server_close()

    def test_renamed_nas_upload_source_fails_closed_without_recreating_empty_dir_or_reporting_completed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            photos_dir = pool_mount / "u10001" / "data" / "FamilyPhotos"
            photos_dir.mkdir(parents=True)
            (photos_dir / "vacation.jpg").write_bytes(b"real-family-photo-payload")

            now_clock = [1_800_000_000.0]

            class CompletingGateway(StubCloudGateway):
                def __init__(self) -> None:
                    super().__init__()
                    self.calls: list[Path] = []

                def execute_resumable_sync(
                    self,
                    provider_id: str,
                    *,
                    app_id: str,
                    access_token: str,
                    direction: str,
                    host_nas_dir: Path,
                    cloud_path: str,
                    resume_offset_bytes: int,
                    partial_file_factory: Callable[[str], Path],
                    progress_callback: Callable[[int, int, bool], bool],
                    upload_state_factory: Callable[[str], Path] | None = None,
                    io_guard: Any = None,
                ) -> dict[str, Any]:
                    self.calls.append(host_nas_dir)
                    total = sum(p.stat().st_size for p in host_nas_dir.rglob("*") if p.is_file())
                    progress_callback(100, total, True)
                    return {"aborted": False, "completedBytes": total, "remoteConfirmed": True}

            gw = CompletingGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-renamed-src-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                scheduler_poll_sec=3600.0,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-src-check",
                    "accountName": "源目录保护账号",
                    "accessToken": "tok-src-1",
                }
                backend.poll_qr_session()

                # Creating an upload task on a non-existent NAS folder MUST fail closed without mkdir!
                with self.assertRaises(SecurityBoundaryError) as ctx_missing_create:
                    backend.create_task(
                        name="不存在的源目录",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/TypoFolder",
                        cloud_path="/Backup/Typo",
                        schedule="1h",
                    )
                self.assertEqual(ctx_missing_create.exception.code, "SOURCE_DIR_MISSING")
                self.assertFalse((pool_mount / "u10001" / "data" / "TypoFolder").exists())

                task = backend.create_task(
                    name="每小时相册上传",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/FamilyPhotos",
                    cloud_path="/Backup/FamilyPhotos",
                    schedule="1h",
                )
                # Run 1 succeeds on existing `FamilyPhotos`
                backend.mutate_task(task_id=task["id"], action="run_now")
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_cur = backend.get_status()["tasks"][0]
                    if t_cur["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(backend.get_status()["tasks"][0]["serverConfirmedCompleted"])
                self.assertEqual(len(gw.calls), 1)

                # Owner renames `FamilyPhotos` -> `FamilyPhotosArchive`; advance 1h and trigger periodic scheduler!
                renamed_dir = pool_mount / "u10001" / "data" / "FamilyPhotosArchive"
                photos_dir.rename(renamed_dir)
                now_clock[0] += 3605.0
                triggered = backend.tick_scheduler()
                self.assertEqual(triggered, [task["id"]])

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_cur = backend.get_status()["tasks"][0]
                    if t_cur["status"] == "paused":
                        break
                    time.sleep(0.02)
                t_after = backend.get_status()["tasks"][0]
                self.assertEqual(t_after["status"], "paused")
                self.assertFalse(t_after["serverConfirmedCompleted"])
                self.assertIn("不存在或已被改名", t_after["lastRunText"])
                # Old directory MUST NOT be recreated as an empty folder, and gateway MUST NOT run!
                self.assertFalse(photos_dir.exists())
                self.assertEqual(len(gw.calls), 1)
            finally:
                backend.close()

    def test_periodic_schedule_recovers_after_data_pool_remount_auth_relogin_and_checkpoint_logout(self) -> None:
        from hub.services.cloudsync_service import CloudProviderError

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            photos_dir = pool_mount / "u10001" / "data" / "Photos"
            manual_dir = pool_mount / "u10001" / "data" / "ManualPaused"
            photos_dir.mkdir(parents=True)
            manual_dir.mkdir(parents=True)
            (photos_dir / "a.jpg").write_bytes(b"photo-bytes")

            mounted = [True]
            now_clock = [1_800_000_000.0]
            mode = ["complete"]  # "complete" | "auth_expired" | "hold_checkpoint"
            hold_entered = threading.Event()
            resumed_offsets: list[int] = []

            class ControllableGateway(StubCloudGateway):
                def execute_resumable_sync(
                    self,
                    provider_id: str,
                    *,
                    app_id: str,
                    access_token: str,
                    direction: str,
                    host_nas_dir: Path,
                    cloud_path: str,
                    resume_offset_bytes: int,
                    partial_file_factory: Callable[[str], Path],
                    progress_callback: Callable[[int, int, bool], bool],
                    upload_state_factory: Callable[[str], Path] | None = None,
                    io_guard: Any = None,
                ) -> dict[str, Any]:
                    resumed_offsets.append(resume_offset_bytes)
                    if mode[0] == "auth_expired":
                        progress_callback(40, 4096, False)
                        raise CloudProviderError("auth_expired", "访问令牌已失效")
                    if mode[0] == "hold_checkpoint":
                        progress_callback(55, 8192, False)
                        hold_entered.set()
                        for _ in range(80):
                            if not progress_callback(55, 8192, False):
                                return {"aborted": True, "offsetBytes": 8192}
                            time.sleep(0.02)
                        return {"aborted": True, "offsetBytes": 8192}
                    progress_callback(100, 16384, True)
                    return {"aborted": False, "completedBytes": 16384, "remoteConfirmed": True}

            gw = ControllableGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-sched-heal-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                scheduler_poll_sec=3600.0,
                require_pool_mount=True,
                mount_checker=lambda _p: mounted[0],
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-heal-acct",
                    "accountName": "自动恢复测试账号",
                    "accessToken": "tok-heal-1",
                }
                backend.poll_qr_session()

                sched_task = backend.create_task(
                    name="每小时相册同步",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Backup/Photos",
                    schedule="1h",
                )
                user_paused = backend.create_task(
                    name="用户手动暂停的周期任务",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/ManualPaused",
                    cloud_path="/Backup/ManualPaused",
                    schedule="1h",
                )
                backend.mutate_task(task_id=user_paused["id"], action="pause")

                # 1. Pool temporarily unmounted during periodic tick -> pauses with `retryOnSchedule=True`,
                # then automatically resumes and completes on the next periodic tick after remount!
                mounted[0] = False
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_map = {t["id"]: t for t in backend.get_status()["tasks"]}
                    if t_map[sched_task["id"]]["status"] == "paused":
                        break
                    time.sleep(0.02)

                mounted[0] = True
                resumed_offsets.clear()
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_map = {t["id"]: t for t in backend.get_status()["tasks"]}
                    if t_map[sched_task["id"]]["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(
                    next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])[
                        "serverConfirmedCompleted"
                    ]
                )

                # 2. Periodic run hits `auth_expired` at 4096 B -> pauses; after QR re-login, next schedule resumes from 4096 B!
                mode[0] = "auth_expired"
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st = backend.get_status()
                    if st["exceptionType"] == "auth_expired":
                        break
                    time.sleep(0.02)

                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-heal-acct",
                    "accountName": "自动恢复测试账号",
                    "accessToken": "tok-heal-2",
                }
                backend.poll_qr_session()
                mode[0] = "complete"
                resumed_offsets.clear()
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_cur = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                    if t_cur["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertEqual(resumed_offsets, [4096])

                # 3. Logout mid-transfer with checkpoint 8192 B, then re-login -> `sched_task` resumes at 8192 B on schedule,
                # while `user_paused` remains untouched!
                mode[0] = "hold_checkpoint"
                hold_entered.clear()
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                self.assertTrue(hold_entered.wait(timeout=3.0))
                backend.logout_active_account(wipe_local_data=False)

                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-heal-acct",
                    "accountName": "自动恢复测试账号",
                    "accessToken": "tok-heal-3",
                }
                backend.poll_qr_session()
                mode[0] = "complete"
                resumed_offsets.clear()
                now_clock[0] += 3605.0
                self.assertEqual(backend.tick_scheduler(), [sched_task["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    t_cur = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                    if t_cur["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertEqual(resumed_offsets, [8192])
                t_manual_after = next(t for t in backend.get_status()["tasks"] if t["id"] == user_paused["id"])
                self.assertEqual(t_manual_after["status"], "paused")
            finally:
                backend.close()

    def test_aliyundrive_auto_rename_upload_matches_saved_remote_file_id_without_duplicate_reuploads(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hub.services.cloudsync_service import RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            src_dir = pool_mount / "u10001" / "data" / "AutoRenameDocs"
            src_dir.mkdir(parents=True)
            note_file = src_dir / "notes.txt"
            note_file.write_bytes(b"version-1-notes")

            remote_files: list[dict[str, Any]] = []
            pending_uploads: dict[str, dict[str, Any]] = {}
            srv_url = [""]

            class AutoRenameAliHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _json(self, code: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_PUT(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    data = self.rfile.read(length) if length > 0 else b""
                    uid = self.path.rsplit("/", 1)[-1]
                    if uid in pending_uploads:
                        pending_uploads[uid]["buf"].extend(data)
                    self.send_response(200)
                    self.send_header("ETag", '"etag-1"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length > 0 else {}
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._json(200, {"default_drive_id": "drv-1", "nick_name": "AutoRenameUser"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        parent_id = body.get("parent_file_id")
                        if parent_id == "root":
                            self._json(
                                200,
                                {
                                    "items": [
                                        {"file_id": "dir-sync", "name": "Sync", "type": "folder"}
                                    ],
                                    "next_marker": "",
                                },
                            )
                            return
                        self._json(200, {"items": list(remote_files), "next_marker": ""})
                        return
                    if self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            self._json(200, {"file_id": "dir-sync", "file_name": body.get("name")})
                            return
                        req_name = str(body.get("name") or "notes.txt")
                        existing_names = {f["name"] for f in remote_files}
                        actual_name = req_name
                        if actual_name in existing_names and body.get("check_name_mode") == "auto_rename":
                            stem, dot, ext = req_name.partition(".")
                            n = 1
                            while actual_name in existing_names:
                                actual_name = f"{stem} ({n}){dot}{ext}"
                                n += 1
                        fid = f"fid-{len(remote_files) + len(pending_uploads) + 1}"
                        uid = f"up-{fid}"
                        pending_uploads[uid] = {
                            "file_id": fid,
                            "name": actual_name,
                            "size": int(body.get("size") or 0),
                            "sha1": str(body.get("content_hash") or "").upper(),
                            "buf": bytearray(),
                        }
                        self._json(
                            200,
                            {
                                "file_id": fid,
                                "upload_id": uid,
                                "file_name": actual_name,
                                "rapid_upload": False,
                                "part_info_list": [{"part_number": 1, "upload_url": f"{srv_url[0]}/upload/{uid}"}],
                            },
                        )
                        return
                    if self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or "")
                        meta = pending_uploads.pop(uid)
                        entry = {
                            "file_id": meta["file_id"],
                            "name": meta["name"],
                            "type": "file",
                            "size": meta["size"],
                            "content_hash_name": "sha1",
                            "content_hash": meta["sha1"],
                        }
                        remote_files.append(entry)
                        self._json(200, entry)
                        return
                    self._json(404, {"code": "NotFound"})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), AutoRenameAliHandler)
            srv_url[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                gw = RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"aliyundrivesync": srv_url[0]},
                )
                state_dir = root / "ali-autorename-state"

                def run_upload_once() -> None:
                    gw.execute_resumable_sync(
                        provider_id="aliyundrivesync",
                        app_id="ali-app-1",
                        access_token="ali-tok",
                        direction="upload",
                        host_nas_dir=src_dir,
                        cloud_path="/Sync",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda name: state_dir / name,
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda key: state_dir / f"{key}.json",
                    )

                state_dir.mkdir(parents=True)
                # Cycle 1 (`v1`) -> creates `notes.txt` (`fid-1`)
                run_upload_once()
                self.assertEqual([f["name"] for f in remote_files], ["notes.txt"])

                # Cycle 2 (`v2`) -> server auto-renames to `notes (1).txt` (`fid-2`)
                note_file.write_bytes(b"version-2-notes-updated")
                run_upload_once()
                self.assertEqual([f["name"] for f in remote_files], ["notes.txt", "notes (1).txt"])

                # Cycles 3 & 4 (`v2` unchanged) -> matches saved `fid-2` in `by_fid` with ZERO duplicate uploads!
                run_upload_once()
                run_upload_once()
                self.assertEqual(len(remote_files), 2)

                # Cycle 5: If `fid-2` (`notes (1).txt`) is deleted on cloud drive, next cycle detects missing `fid-2` and re-uploads!
                remote_files[:] = [f for f in remote_files if f["file_id"] != "fid-2"]
                run_upload_once()
                self.assertEqual(len(remote_files), 2)
                self.assertEqual(remote_files[-1]["name"], "notes (1).txt")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_download_resume_revalidates_local_file_identity_and_sha1_on_115_and_aliyundrive(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hub.services.cloudsync_service import CloudProviderError, RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file1_bytes = b"GOOD_001"
            file2_bytes = b"GOOD_002"
            sha1_f1 = hashlib.sha1(file1_bytes).hexdigest()
            sha1_f2 = hashlib.sha1(file2_bytes).hexdigest()
            fail_second_download = [True]
            srv_url = [""]

            class DualProviderDlHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _json(self, code: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path.startswith("/open/ufile/files"):
                        self._json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": [
                                    {"fid": "115-f1", "fn": "a.bin", "fc": "1", "fs": 8, "pc": "pc1", "sha1": sha1_f1.upper()},
                                    {"fid": "115-f2", "fn": "b.bin", "fc": "1", "fs": 8, "pc": "pc2", "sha1": sha1_f2.upper()},
                                ],
                                "count": 2,
                            },
                        )
                        return
                    if self.path == "/cdn/f2" and fail_second_download[0]:
                        self.send_response(503)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    payload = file1_bytes if self.path == "/cdn/f1" else file2_bytes
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    if self.path == "/open/folder/get_info":
                        self._json(200, {"state": True, "code": 0, "data": {"file_id": "cid-dl"}})
                        return
                    if self.path == "/open/ufile/downurl":
                        is_p1 = "pc1" in raw_body
                        fid = "115-f1" if is_p1 else "115-f2"
                        sh = sha1_f1 if is_p1 else sha1_f2
                        u = f"{srv_url[0]}/cdn/f1" if is_p1 else f"{srv_url[0]}/cdn/f2"
                        self._json(200, {"state": True, "code": 0, "data": {fid: {"url": {"url": u}, "sha1": sh}}})
                        return
                    body = json.loads(raw_body or "{}")
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._json(200, {"default_drive_id": "drv-dl"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._json(200, {"file_id": "ali-dir", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        if body.get("parent_file_id") == "root":
                            self._json(200, {"items": [{"file_id": "ali-dir", "name": "Remote", "type": "folder"}], "next_marker": ""})
                        else:
                            self._json(
                                200,
                                {
                                    "items": [
                                        {
                                            "file_id": "ali-f1",
                                            "name": "a.bin",
                                            "type": "file",
                                            "size": 8,
                                            "content_hash_name": "sha1",
                                            "content_hash": sha1_f1.upper(),
                                        },
                                        {
                                            "file_id": "ali-f2",
                                            "name": "b.bin",
                                            "type": "file",
                                            "size": 8,
                                            "content_hash_name": "sha1",
                                            "content_hash": sha1_f2.upper(),
                                        },
                                    ],
                                    "next_marker": "",
                                },
                            )
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = body.get("file_id")
                        u = f"{srv_url[0]}/cdn/f1" if fid == "ali-f1" else f"{srv_url[0]}/cdn/f2"
                        self._json(200, {"url": u})
                        return
                    self._json(404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), DualProviderDlHandler)
            srv_url[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                gw = RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"115sync": srv_url[0], "aliyundrivesync": srv_url[0]},
                )
                for prov in ("115sync", "aliyundrivesync"):
                    dest_dir = root / f"{prov}-dest"
                    st_dir = root / f"{prov}-state"
                    dest_dir.mkdir(parents=True)
                    st_dir.mkdir(parents=True)

                    fail_second_download[0] = True
                    with self.assertRaises(CloudProviderError):
                        gw.execute_resumable_sync(
                            provider_id=prov,
                            app_id="app-1",
                            access_token="tok-1",
                            direction="download",
                            host_nas_dir=dest_dir,
                            cloud_path="/Remote",
                            resume_offset_bytes=0,
                            partial_file_factory=lambda name, sd=st_dir: sd / f"{name}.part",
                            progress_callback=lambda _p, _o, _c: True,
                            upload_state_factory=lambda key, sd=st_dir: sd / f"{key}.json",
                        )
                    self.assertEqual((dest_dir / "a.bin").read_bytes(), file1_bytes)
                    # Corrupt `a.bin` with SAME-LENGTH wrong content before resuming!
                    (dest_dir / "a.bin").write_bytes(b"CORRUPT!")

                    fail_second_download[0] = False
                    res = gw.execute_resumable_sync(
                        provider_id=prov,
                        app_id="app-1",
                        access_token="tok-1",
                        direction="download",
                        host_nas_dir=dest_dir,
                        cloud_path="/Remote",
                        resume_offset_bytes=8,
                        partial_file_factory=lambda name, sd=st_dir: sd / f"{name}.part",
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda key, sd=st_dir: sd / f"{key}.json",
                    )
                    self.assertTrue(res["completed"])
                    self.assertEqual((dest_dir / "a.bin").read_bytes(), file1_bytes)
                    self.assertEqual((dest_dir / "b.bin").read_bytes(), file2_bytes)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_upload_source_vanishing_after_preflight_and_mid_run_file_delete_recover_cleanly(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        import hub.services.cloudsync_service as cs_mod
        from hub.services.cloudsync_service import CloudSyncBackend, RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            src_dir = pool_mount / "u10001" / "data" / "LiveUploadSrc"
            src_dir.mkdir(parents=True)
            (src_dir / "keep.txt").write_bytes(b"keep-content")
            (src_dir / "ephemeral.txt").write_bytes(b"ephemeral-content")

            uploaded_names: list[str] = []

            class Mock115UploadHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _json(self, code: int, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path.startswith("/open/upload/get_token"):
                        self._json(200, {"state": True, "code": 0, "data": {"endpoint": "https://oss.example"}})
                        return
                    if self.path.startswith("/open/ufile/files"):
                        self._json(200, {"state": True, "code": 0, "data": [], "count": 0})
                        return
                    self._json(404, {})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw_body = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    if self.path == "/open/folder/get_info":
                        self._json(200, {"state": True, "code": 0, "data": {"file_id": "cid-up"}})
                        return
                    if self.path == "/open/upload/init":
                        from urllib.parse import parse_qs

                        qs = parse_qs(raw_body)
                        fname = (qs.get("file_name") or [""])[0]
                        uploaded_names.append(fname)
                        self._json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": {"status": 2, "pick_code": f"pc-{fname}", "file_id": f"fid-{fname}"},
                            },
                        )
                        return
                    self._json(404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock115UploadHandler)
            srv_url = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            now_clock = [1_780_000_000.0]
            gw = RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_url})
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-race-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                scheduler_poll_sec=60.0,
                start_workers=False,
            )
            try:
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={
                        "qrCodeToken": "qr-1",
                        "qrUrl": "https://115.example/qr",
                        "expiresInSec": 180,
                    },
                ):
                    backend.verify_and_save_app_id("115-open-884210")
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "115-race-acct",
                        "accountName": "并发测试账号",
                        "accessToken": "tok-race-1",
                    },
                ):
                    backend.poll_qr_session()

                created = backend.create_task(
                    name="并发上传恢复",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/LiveUploadSrc",
                    cloud_path="/Backup",
                    schedule="6h",
                )
                task_id = created["id"]
                backend.mutate_task(task_id=task_id, action="run_now")
                job = backend._job_queue.pop(0)

                # Scenario 1: Source directory vanishes AFTER preflight (`require_existing_host_dir`) and BEFORE `_collect_local_regular_files`!
                moved_away = pool_mount / "u10001" / "data" / "LiveUploadSrcMoved"
                real_collect = cs_mod._collect_local_regular_files

                def vanish_dir_before_collect(host_dir: Path) -> list[tuple[str, Path, int]]:
                    src_dir.rename(moved_away)
                    return real_collect(host_dir)

                with mock.patch.object(cs_mod, "_collect_local_regular_files", side_effect=vanish_dir_before_collect):
                    backend._execute_transfer_job(*job)

                t_after_vanish = next(t for t in backend.get_status()["tasks"] if t["id"] == task_id)
                self.assertEqual(t_after_vanish["status"], "paused")
                self.assertFalse(t_after_vanish["serverConfirmedCompleted"])
                self.assertFalse(src_dir.exists())

                # Restore directory and run Scenario 2: `ephemeral.txt` vanishes AFTER `_collect_local_regular_files` and BEFORE hashing!
                moved_away.rename(src_dir)
                backend.mutate_task(task_id=task_id, action="run_now")
                job2 = backend._job_queue.pop(0)
                real_hash = cs_mod._compute_file_sha1_and_pre128k_upper

                def delete_ephemeral_before_hash(fpath: Path) -> tuple[str, str]:
                    if fpath.name == "ephemeral.txt":
                        fpath.unlink()
                    return real_hash(fpath)

                with mock.patch.object(
                    cs_mod, "_compute_file_sha1_and_pre128k_upper", side_effect=delete_ephemeral_before_hash
                ):
                    backend._execute_transfer_job(*job2)

                t_after_file_del = next(t for t in backend.get_status()["tasks"] if t["id"] == task_id)
                self.assertEqual(t_after_file_del["status"], "paused")
                self.assertFalse(t_after_file_del["serverConfirmedCompleted"])

                # Advancing schedule clock MUST re-enqueue the scheduled task and complete remaining `keep.txt`!
                now_clock[0] += 21605.0
                self.assertEqual(backend.tick_scheduler(), [task_id])
                job3 = backend._job_queue.pop(0)
                backend._execute_transfer_job(*job3)

                t_final = next(t for t in backend.get_status()["tasks"] if t["id"] == task_id)
                self.assertEqual(t_final["status"], "completed")
                self.assertTrue(t_final["serverConfirmedCompleted"])
                self.assertIn("keep.txt", uploaded_names)
            finally:
                backend.close()
                srv.shutdown()
                srv.server_close()

    def test_level2_logout_and_task_delete_defer_pool_partials_while_pool_offline_until_remount(self) -> None:
        from unittest import mock
        from hub.services.cloudsync_service import CloudSyncBackend, RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            state_dir = root / "cs-offline-wipe-state"
            mounted = [True]

            gw = RealHttpCloudProviderGateway(timeout_sec=2.0)
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                require_pool_ready=True,
                require_pool_mount=True,
                mount_checker=lambda _p: mounted[0],
                start_workers=False,
            )
            try:
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={"qrCodeToken": "qr-off", "qrUrl": "https://115.example/qr", "expiresInSec": 180},
                ):
                    backend.verify_and_save_app_id("115-open-884210")
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "115-offline-acct",
                        "accountName": "离线池清理测试账号",
                        "accessToken": "tok-off-1",
                    },
                ):
                    backend.poll_qr_session()

                dl_task = backend.create_task(
                    name="离线分片清理",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                part_path = backend.create_tracked_partial_artifact(
                    task_id=dl_task["id"],
                    filename="archive.zip",
                    content=b"partial-chunk-bytes",
                    in_nas_dir=True,
                )
                self.assertTrue(part_path.exists())

                # Simulate pool unmount (even when stub mountpoint dir still exists or is absent)
                mounted[0] = False
                offline_res = backend.logout_active_account(wipe_local_data=True)
                self.assertIs(offline_res["ok"], False)
                self.assertEqual(offline_res["logoutFailure"], "cleanup_incomplete")

                st_mid = backend.get_status()
                self.assertTrue(st_mid["cleanupIncomplete"])
                self.assertEqual(st_mid["phase"], "connected")
                self.assertEqual(len(st_mid["tasks"]), 1)
                self.assertTrue(part_path.exists())

                # Verify pending cleanup survives restart while pool remains offline
                backend.close()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    require_pool_ready=True,
                    require_pool_mount=True,
                    mount_checker=lambda _p: mounted[0],
                    start_workers=False,
                )
                self.assertTrue(backend.get_status()["cleanupIncomplete"])
                offline_retry = backend.logout_active_account(wipe_local_data=True)
                self.assertIs(offline_retry["ok"], False)
                self.assertEqual(offline_retry["logoutFailure"], "cleanup_incomplete")

                # Remount pool -> continue_cleanup removes the pool `.part` file and completes logout
                mounted[0] = True
                clean_res = backend.logout_active_account(wipe_local_data=True)
                self.assertIs(clean_res["ok"], True)
                self.assertFalse(clean_res["cleanupIncomplete"])
                self.assertEqual(clean_res["phase"], "qr_connecting")
                self.assertFalse(part_path.exists())

                # Also test `mutate_task(delete)` while pool is offline defers `.part` cleanup until remount!
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "115-offline-acct",
                        "accountName": "离线池清理测试账号",
                        "accessToken": "tok-off-2",
                    },
                ):
                    with mock.patch.object(
                        gw,
                        "verify_and_start_device_auth",
                        return_value={"qrCodeToken": "qr-off-2", "qrUrl": "https://115.example/qr", "expiresInSec": 180},
                    ):
                        backend.start_qr_session()
                    backend.poll_qr_session()
                dl_task2 = backend.create_task(
                    name="删任务离线分片",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                part_path2 = backend.create_tracked_partial_artifact(
                    task_id=dl_task2["id"],
                    filename="video.mp4",
                    content=b"partial-video-bytes",
                    in_nas_dir=True,
                )
                mounted[0] = False
                backend.mutate_task(task_id=dl_task2["id"], action="delete")
                self.assertTrue(part_path2.exists())
                mounted[0] = True
                backend.tick_scheduler()
                self.assertFalse(part_path2.exists())
            finally:
                backend.close()

    def test_run_now_resume_and_tick_scheduler_never_enqueue_when_persist_fails(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            now_clock = [1_700_000_000.0]
            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-persist-fail-enqueue",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-enospc-acct",
                    "accountName": "写盘失败隔离账号",
                    "accessToken": "tok-enospc-1",
                }
                backend.poll_qr_session()

                manual_task = backend.create_task(
                    name="手动运行失败不入队",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/CloudDocs",
                    schedule="manual",
                )
                sched_task = backend.create_task(
                    name="定时任务失败不入队",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/CloudSched",
                    schedule="1h",
                )
                # Pause manual task with a checkpoint so `resume` also gets exercised
                backend.update_worker_progress(
                    worker_epoch=backend.current_epoch(),
                    account_id="115-enospc-acct",
                    task_id=manual_task["id"],
                    percent=40,
                    offset_bytes=8192,
                )
                backend.mutate_task(task_id=manual_task["id"], action="pause")
                manual_snap = next(t for t in backend.get_status()["tasks"] if t["id"] == manual_task["id"])
                sched_snap = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                raw_tasks = backend._state["accounts"]["115-enospc-acct"]["tasks"]
                raw_manual_snap = dict(next(t for t in raw_tasks if t["id"] == manual_task["id"]))
                raw_sched_snap = dict(next(t for t in raw_tasks if t["id"] == sched_task["id"]))

                gateway_calls: list[str] = []
                done_event = threading.Event()

                def tracking_sync(**kwargs: Any) -> dict[str, Any]:
                    gateway_calls.append(kwargs["cloud_path"])
                    kwargs["progress_callback"](100, 16384, True)
                    done_event.set()
                    return {"aborted": False, "offsetBytes": 16384}

                with mock.patch.object(gw, "execute_resumable_sync", side_effect=tracking_sync):
                    with mock.patch.object(
                        backend, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")
                    ):
                        # 1. `run_now` fails on persist -> worker thread MUST NOT enter gateway, state stays paused!
                        with self.assertRaises(OSError):
                            backend.mutate_task(task_id=manual_task["id"], action="run_now")
                        time.sleep(0.15)
                        self.assertEqual(gateway_calls, [])
                        self.assertEqual(backend._job_queue, [])
                        self.assertFalse(backend._wake_event.is_set())

                        # 2. `resume` fails on persist -> worker thread MUST NOT enter gateway!
                        with self.assertRaises(OSError):
                            backend.mutate_task(task_id=manual_task["id"], action="resume")
                        time.sleep(0.15)
                        self.assertEqual(gateway_calls, [])
                        self.assertEqual(backend._job_queue, [])
                        self.assertFalse(backend._wake_event.is_set())

                        # 3. `tick_scheduler` fails on persist -> worker thread MUST NOT enter gateway!
                        now_clock[0] += 3605.0
                        with self.assertRaises(OSError):
                            backend.tick_scheduler()
                        time.sleep(0.15)
                        self.assertEqual(gateway_calls, [])
                        self.assertEqual(backend._job_queue, [])
                        self.assertFalse(backend._wake_event.is_set())

                        # 4. `create_task`, `pause`, and `delete` fail on persist -> tasks rolled back cleanly
                        with self.assertRaises(OSError):
                            backend.create_task(
                                name="写盘失败任务",
                                direction="download",
                                nas_path="/nas/pool0/u10001/data/SyncDocs",
                                cloud_path="/CloudDrop",
                                schedule="manual",
                            )
                        with self.assertRaises(OSError):
                            backend.mutate_task(task_id=sched_task["id"], action="pause")
                        with self.assertRaises(OSError):
                            backend.mutate_task(task_id=manual_task["id"], action="delete")

                    st_rolled_back = backend.get_status()
                    self.assertEqual(len(st_rolled_back["tasks"]), 2)
                    cur_manual = next(t for t in st_rolled_back["tasks"] if t["id"] == manual_task["id"])
                    cur_sched = next(t for t in st_rolled_back["tasks"] if t["id"] == sched_task["id"])
                    self.assertEqual(cur_manual["status"], manual_snap["status"])
                    self.assertEqual(cur_manual["checkpointOffsetBytes"], manual_snap["checkpointOffsetBytes"])
                    self.assertEqual(cur_manual["lastRunText"], manual_snap["lastRunText"])
                    self.assertEqual(cur_sched["status"], sched_snap["status"])
                    raw_tasks_after = backend._state["accounts"]["115-enospc-acct"]["tasks"]
                    raw_sched_after = next(t for t in raw_tasks_after if t["id"] == sched_task["id"])
                    self.assertEqual(raw_sched_after["nextRunAt"], raw_sched_snap["nextRunAt"])
                    self.assertEqual(raw_sched_after["runSeq"], raw_sched_snap["runSeq"])
                    raw_manual_after = next(t for t in raw_tasks_after if t["id"] == manual_task["id"])
                    self.assertEqual(raw_manual_after["lastRunText"], raw_manual_snap["lastRunText"])

                    # 5. Once disk space recovers, `run_now` succeeds and executes normally!
                    backend.mutate_task(task_id=manual_task["id"], action="run_now")
                    self.assertTrue(done_event.wait(timeout=3.0))
                    self.assertEqual(gateway_calls, ["/CloudDocs"])
            finally:
                backend.close()

    def test_download_progress_persists_coalesced_and_flushes_on_pause_and_close(self) -> None:
        from unittest import mock
        from hub.services.cloudsync_service import CloudSyncBackend, RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "BigDownloads").mkdir(parents=True)
            state_dir = root / "cs-coalesce-state"

            payload_4m = (b"CLOUD-SYNC-4MIB-BLOCK-" * ((4 * 1024 * 1024) // 22 + 1))[: 4 * 1024 * 1024]
            sha1_4m = hashlib.sha1(payload_4m).hexdigest().upper()
            payload_2m = (b"CLOUD-SYNC-2MIB-PAUSE-" * ((2 * 1024 * 1024) // 22 + 1))[: 2 * 1024 * 1024]
            sha1_2m = hashlib.sha1(payload_2m).hexdigest().upper()

            active_file = {"name": "big4m.bin", "payload": payload_4m, "sha1": sha1_4m}
            gate_mode = ["fast"]  # "fast" | "pause_mid" | "close_mid"
            mid_reached = threading.Event()
            release_stream = threading.Event()
            sent_ranges: list[str] = []
            bytes_sent_in_mid = [0]
            srv_holder = [""]

            class Mock115CdnHandler(BaseHTTPRequestHandler):
                def log_message(self, _fmt: str, *args: Any) -> None:
                    return

                def _json(self, code: int, body: dict[str, Any]) -> None:
                    raw = json.dumps(body).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/open/ufile/files":
                        cur = active_file
                        self._json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "count": 1,
                                "data": [
                                    {
                                        "fid": "fid-big-1",
                                        "fc": "1",
                                        "fn": cur["name"],
                                        "fs": len(cur["payload"]),
                                        "pc": "pc-big-1",
                                        "sha1": cur["sha1"],
                                        "fta": "1",
                                    }
                                ],
                            },
                        )
                        return
                    if parsed.path == "/cdn/big":
                        data = active_file["payload"]
                        rng = self.headers.get("Range", "")
                        sent_ranges.append(rng)
                        start = 0
                        status_code = 200
                        if rng.startswith("bytes="):
                            start = int(rng.split("=", 1)[1].split("-", 1)[0])
                            status_code = 206
                        slice_data = data[start:]
                        self.send_response(status_code)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(slice_data)))
                        self.end_headers()
                        if gate_mode[0] == "fast":
                            self.wfile.write(slice_data)
                            return
                        chunk_size = 65536
                        sent = 0
                        while sent < len(slice_data):
                            part = slice_data[sent : sent + chunk_size]
                            try:
                                self.wfile.write(part)
                                self.wfile.flush()
                            except OSError:
                                break
                            sent += len(part)
                            bytes_sent_in_mid[0] = start + sent
                            if sent >= 512 * 1024:
                                mid_reached.set()
                                release_stream.wait(timeout=3.0)
                                time.sleep(0.02)
                        return
                    self._json(404, {"state": False, "code": 404})

                def do_POST(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    ln = int(self.headers.get("Content-Length", "0"))
                    _ = self.rfile.read(ln)
                    if parsed.path == "/open/folder/get_info":
                        self._json(200, {"state": True, "code": 0, "data": {"file_id": "cid-big", "file_category": "0"}})
                        return
                    if parsed.path == "/open/ufile/downurl":
                        cur = active_file
                        self._json(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "data": {
                                    "fid-big-1": {
                                        "file_name": cur["name"],
                                        "file_size": len(cur["payload"]),
                                        "pick_code": "pc-big-1",
                                        "sha1": cur["sha1"],
                                        "url": {"url": f"{srv_holder[0]}/cdn/big"},
                                    }
                                },
                            },
                        )
                        return
                    self._json(404, {"state": False, "code": 404})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Mock115CdnHandler)
            srv_holder[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            gw = RealHttpCloudProviderGateway(
                timeout_sec=3.0,
                api_base_overrides={"115sync": srv_holder[0]},
            )
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={"qrCodeToken": "qr-big", "qrUrl": "https://115.example/qr", "expiresInSec": 180},
                ):
                    backend.verify_and_save_app_id("115-open-884210")
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "115-big-acct",
                        "accountName": "大文件节流测试账号",
                        "accessToken": "tok-big-1",
                    },
                ):
                    backend.poll_qr_session()

                # 1. 4 MiB download (64 x 64 KiB chunks): state persist count stays tiny (coalesced), never 64+ times!
                t4m = backend.create_task(
                    name="4MiB合并写盘测试",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/BigDownloads",
                    cloud_path="/CloudBig",
                    schedule="manual",
                )
                persist_calls = [0]
                progress_calls = [0]
                progress_persist_calls = [0]
                orig_persist = backend._persist_locked
                orig_update_prog = backend.update_worker_progress

                def counting_persist() -> None:
                    persist_calls[0] += 1
                    orig_persist()

                def counting_progress(**kwargs: Any) -> bool:
                    progress_calls[0] += 1
                    if kwargs.get("persist", True):
                        progress_persist_calls[0] += 1
                    return orig_update_prog(**kwargs)

                with mock.patch.object(backend, "_persist_locked", side_effect=counting_persist):
                    with mock.patch.object(
                        backend, "update_worker_progress", side_effect=counting_progress
                    ):
                        backend.mutate_task(task_id=t4m["id"], action="run_now")
                        deadline = time.monotonic() + 8.0
                        while time.monotonic() < deadline:
                            cur = next(t for t in backend.get_status()["tasks"] if t["id"] == t4m["id"])
                            if cur["serverConfirmedCompleted"]:
                                break
                            time.sleep(0.02)
                        self.assertTrue(cur["serverConfirmedCompleted"])

                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "BigDownloads" / "big4m.bin").read_bytes(),
                    payload_4m,
                )
                # Chunk-level cancellation/progress checks still run per <= 64 KiB chunk (64+ updates),
                # while disk persistence is coalesced to <= 4 progress saves / <= 12 total state saves (down from 68+)!
                self.assertGreaterEqual(progress_calls[0], 64)
                self.assertLessEqual(progress_persist_calls[0], 4)
                self.assertLessEqual(persist_calls[0], 12)

                # 2. Mid-transfer pause (< 4 MiB threshold) cancels within ~1 chunk and immediately persists checkpoint!
                active_file = {"name": "big2m_pause.bin", "payload": payload_2m, "sha1": sha1_2m}
                gate_mode[0] = "pause_mid"
                mid_reached.clear()
                release_stream.clear()
                sent_ranges.clear()
                t2m_pause = backend.create_task(
                    name="2MiB中途暂停落盘",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/BigDownloads",
                    cloud_path="/CloudPause",
                    schedule="manual",
                )
                backend.mutate_task(task_id=t2m_pause["id"], action="run_now")
                self.assertTrue(mid_reached.wait(timeout=4.0))
                deadline_mid = time.monotonic() + 3.0
                while time.monotonic() < deadline_mid:
                    cur_mid = next(t for t in backend.get_status()["tasks"] if t["id"] == t2m_pause["id"])
                    if cur_mid["checkpointOffsetBytes"] >= 512 * 1024:
                        break
                    time.sleep(0.01)
                backend.mutate_task(task_id=t2m_pause["id"], action="pause")
                release_stream.set()

                paused_view = next(t for t in backend.get_status()["tasks"] if t["id"] == t2m_pause["id"])
                self.assertEqual(paused_view["status"], "paused")
                self.assertGreaterEqual(paused_view["checkpointOffsetBytes"], 512 * 1024)
                self.assertLess(paused_view["checkpointOffsetBytes"], len(payload_2m))

                saved_state = json.loads(backend.state_file.read_text(encoding="utf-8"))
                saved_t = next(
                    t for t in saved_state["accounts"]["115-big-acct"]["tasks"] if t["id"] == t2m_pause["id"]
                )
                self.assertEqual(saved_t["checkpointOffsetBytes"], paused_view["checkpointOffsetBytes"])

                # Resume continues with Range header and completes cleanly!
                gate_mode[0] = "fast"
                backend.mutate_task(task_id=t2m_pause["id"], action="resume")
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    cur2 = next(t for t in backend.get_status()["tasks"] if t["id"] == t2m_pause["id"])
                    if cur2["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(cur2["serverConfirmedCompleted"])
                resumed_starts = [
                    int(r.split("=", 1)[1].split("-", 1)[0])
                    for r in sent_ranges
                    if r.startswith("bytes=")
                ]
                self.assertTrue(
                    any(paused_view["checkpointOffsetBytes"] <= s < len(payload_2m) for s in resumed_starts),
                    f"Expected Range resume in [{paused_view['checkpointOffsetBytes']}, {len(payload_2m)}), got {sent_ranges}",
                )
                self.assertEqual(
                    (pool_mount / "u10001" / "data" / "BigDownloads" / "big2m_pause.bin").read_bytes(),
                    payload_2m,
                )

                # 3. Mid-transfer close() (< 4 MiB threshold) flushes dirty progress to disk before shutdown!
                active_file = {"name": "big2m_close.bin", "payload": payload_2m, "sha1": sha1_2m}
                gate_mode[0] = "close_mid"
                mid_reached.clear()
                release_stream.clear()
                t2m_close = backend.create_task(
                    name="2MiB优雅停机落盘",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/BigDownloads",
                    cloud_path="/CloudClose",
                    schedule="manual",
                )
                backend.mutate_task(task_id=t2m_close["id"], action="run_now")
                self.assertTrue(mid_reached.wait(timeout=4.0))
                deadline_close = time.monotonic() + 3.0
                while time.monotonic() < deadline_close:
                    cur_close = next(t for t in backend.get_status()["tasks"] if t["id"] == t2m_close["id"])
                    if cur_close["checkpointOffsetBytes"] >= 512 * 1024:
                        break
                    time.sleep(0.01)
                release_stream.set()
                backend.close()

                backend_restarted = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=False,
                )
                try:
                    re_t = next(t for t in backend_restarted.get_status()["tasks"] if t["id"] == t2m_close["id"])
                    self.assertEqual(re_t["status"], "paused")
                    self.assertGreaterEqual(re_t["checkpointOffsetBytes"], 512 * 1024)
                finally:
                    backend_restarted.close()
            finally:
                release_stream.set()
                backend.close()
                srv.shutdown()
                srv.server_close()

    def test_self_audit_15m_schedule_nested_dir_wipe_io_quiescence_and_cli_ui_dir(self) -> None:
        from unittest import mock
        from hub.services.cloudsync_service import run_cloudsync_cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "SyncDocs" / "doc.txt").write_bytes(b"hello")
            now_clock = [1_810_000_000.0]

            class FastDoneGateway(StubCloudGateway):
                def execute_resumable_sync(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
                    kwargs["progress_callback"](100, 5, True)
                    return {"aborted": False, "completedBytes": 5, "remoteConfirmed": True}

            gw = FastDoneGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-audit-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-audit-acct",
                    "accountName": "审计测试账号",
                    "accessToken": "tok-audit-1",
                }
                backend.poll_qr_session()

                # 1. "15m" schedule advances nextRunAt by 900s and triggers tick_scheduler at +905s
                t15 = backend.create_task(
                    name="15分钟增量任务",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Sync15",
                    schedule="15m",
                )
                raw_t15 = next(
                    t for t in backend._state["accounts"]["115-audit-acct"]["tasks"] if t["id"] == t15["id"]
                )
                self.assertEqual(raw_t15["nextRunAt"], int(now_clock[0]) + 900)
                now_clock[0] += 890.0
                self.assertEqual(backend.tick_scheduler(), [])
                now_clock[0] += 15.0
                self.assertEqual(backend.tick_scheduler(), [t15["id"]])

                # 2. mutate_task(delete) fails closed with 409 TASK_IO_BUSY when IO handles fail to quiesce
                with mock.patch.object(backend, "_wait_for_task_io_quiescence_locked", return_value=False):
                    with self.assertRaises(SecurityBoundaryError) as ctx_busy:
                        backend.mutate_task(task_id=t15["id"], action="delete")
                    self.assertEqual(ctx_busy.exception.code, "TASK_IO_BUSY")
                    self.assertEqual(ctx_busy.exception.status, 409)

                # 3. Level-2 wipe cleans nested directory inside partials/ via rmtree
                nested_dir = backend._account_work_dir("115-audit-acct") / "partials" / "nested-dir"
                nested_dir.mkdir(parents=True)
                (nested_dir / "chunk.part").write_bytes(b"chunk")
                wipe_res = backend.logout_active_account(wipe_local_data=True)
                self.assertTrue(wipe_res["ok"])
                self.assertFalse(nested_dir.exists())

                # 4. HTTP handler rejects non-string fields (400 INVALID_FIELD_TYPE) & invalid Content-Length on logout
                ui_dir = root / "cs-ui"
                ui_dir.mkdir()
                (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                cs_srv = CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    trusted_proxy=True,
                )
                t_cs = threading.Thread(target=cs_srv.serve_forever, daemon=True)
                t_cs.start()
                try:
                    cs_base = f"http://127.0.0.1:{cs_srv.server_address[1]}/plugin/u10001/115sync"
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{cs_base}/index.html",
                            headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.cs"},
                        ),
                        timeout=5,
                    ) as r_cs:
                        cs_html = r_cs.read().decode("utf-8")
                    cs_csrf, cs_sess = cs_html.replace("<html>", "").replace("</html>", "").split(" ", 1)

                    with self.assertRaises(urllib.error.HTTPError) as ctx_app_type:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{cs_base}/api/appid/verify",
                                data=json.dumps({"appId": 999}).encode("utf-8"),
                                headers={
                                    "Content-Type": "application/json",
                                    "X-115sync-Session": cs_sess,
                                    "X-CSRF-Token": cs_csrf,
                                },
                                method="POST",
                            ),
                            timeout=5,
                        )
                    try:
                        self.assertEqual(ctx_app_type.exception.code, 400)
                        self.assertEqual(
                            json.loads(ctx_app_type.exception.read().decode("utf-8"))["errorCode"],
                            "INVALID_FIELD_TYPE",
                        )
                    finally:
                        ctx_app_type.exception.close()

                    import http.client
                    conn_raw = http.client.HTTPConnection("127.0.0.1", cs_srv.server_address[1], timeout=5)
                    try:
                        conn_raw.putrequest("POST", "/plugin/u10001/115sync/api/auth/logout", skip_host=True, skip_accept_encoding=True)
                        conn_raw.putheader("Host", f"127.0.0.1:{cs_srv.server_address[1]}")
                        conn_raw.putheader("X-115sync-Session", cs_sess)
                        conn_raw.putheader("X-CSRF-Token", cs_csrf)
                        conn_raw.putheader("Content-Length", "not-an-int")
                        conn_raw.endheaders()
                        raw_resp = conn_raw.getresponse()
                        raw_body = json.loads(raw_resp.read().decode("utf-8"))
                        self.assertEqual(raw_resp.status, 400)
                        self.assertEqual(raw_body["errorCode"], "INVALID_CONTENT_LENGTH")
                    finally:
                        conn_raw.close()
                finally:
                    cs_srv.shutdown()
                    cs_srv.server_close()
            finally:
                backend.close()

            # 5. run_cloudsync_cli defaults --ui-dir to /data/plugin/115-sync/current/web and handles empty env strings
            captured_ui_dirs: list[Path] = []

            class StopLoopServer:
                def __init__(self, *args: Any, **kwargs: Any) -> None:
                    captured_ui_dirs.append(Path(kwargs["ui_dir"]))

                def serve_forever(self) -> None:
                    return

                def server_close(self) -> None:
                    return

            with (
                mock.patch.dict("os.environ", {"PORT": "  ", "STATIC_DIR": "", "NAS_USER_ID": "10001"}, clear=False),
                mock.patch("hub.services.cloudsync_service.CloudSyncHTTPServer", StopLoopServer),
            ):
                rc = run_cloudsync_cli(
                    provider_id="115sync",
                    default_port=18121,
                    default_socket=str(root / "115.sock"),
                    argv=["--dev", "--state-dir", str(root / "cli-st"), "--pool-mount", str(pool_mount)],
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured_ui_dirs[0].as_posix(), "/data/plugin/115-sync/current/web")

    def test_part_writer_oss_xml_escaping_provider_ints_and_qr_meta_cap(self) -> None:
        import os
        import stat
        from unittest import mock

        from hub.services.cloudsync_service import (
            Open115TransferAdapter,
            _build_oss_v1_url_and_headers,
            _parse_provider_int,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            save_root = root / "pool0" / "u10001" / "data" / "SyncDest"
            dest_file = save_root / "chunked.bin"
            part_file = save_root / "chunked.bin.part"

            # 1. open_part_writer uses O_RDWR (readable + writable) and closes fd on fdopen/fstat failure
            guard = TransferIoGuard()
            with guard.open_part_writer(
                part_file,
                dest_file,
                save_root=save_root,
                rel_posix="chunked.bin",
            ) as pfh:
                assert pfh is not None
                pfh.write(b"HELLO")
                pfh.seek(0)
                self.assertEqual(pfh.read(), b"HELLO")

            real_open = os.open
            real_close = os.close
            opened_fds: list[int] = []
            closed_fds: list[int] = []

            def tracking_open(path_arg: Any, flags: int, mode: int = 0o777) -> int:
                fd = real_open(path_arg, flags, mode)
                opened_fds.append(fd)
                return fd

            def tracking_close(fd: int) -> None:
                closed_fds.append(fd)
                real_close(fd)

            with (
                mock.patch("hub.services.cloudsync_service.os.open", side_effect=tracking_open),
                mock.patch("hub.services.cloudsync_service.os.close", side_effect=tracking_close),
                mock.patch("hub.services.cloudsync_service.os.fdopen", side_effect=OSError("fdopen failed")),
            ):
                with self.assertRaises(OSError):
                    with guard.open_part_writer(
                        part_file,
                        dest_file,
                        save_root=save_root,
                        rel_posix="chunked.bin",
                    ):
                        pass
            self.assertEqual(len(opened_fds), 1)
            self.assertEqual(closed_fds, opened_fds)

            opened_fds.clear()
            closed_fds.clear()
            fake_fifo_stat = mock.Mock(st_mode=stat.S_IFIFO | 0o600)
            with (
                mock.patch("hub.services.cloudsync_service.os.open", side_effect=tracking_open),
                mock.patch("hub.services.cloudsync_service.os.close", side_effect=tracking_close),
                mock.patch("hub.services.cloudsync_service.os.fstat", return_value=fake_fifo_stat),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_fifo:
                    with guard.open_part_writer(
                        part_file,
                        dest_file,
                        save_root=save_root,
                        rel_posix="chunked.bin",
                    ):
                        pass
            self.assertEqual(ctx_fifo.exception.code, "SYMLINK_FORBIDDEN")
            self.assertEqual(closed_fds, opened_fds)

            # 2. Invalid provider integers & malformed OSS endpoints raise CloudProviderError
            for bad_val in (True, "abc", "", None):
                with self.assertRaises(CloudProviderError):
                    _parse_provider_int(bad_val, field_name="count")
            with self.assertRaises(CloudProviderError):
                _build_oss_v1_url_and_headers(
                    endpoint="http://[::1/bad",
                    bucket="bkt",
                    object_key="obj",
                    subresource="",
                    method="PUT",
                    access_key_id="ak",
                    access_key_secret="sk",
                    security_token="sts",
                )
            with self.assertRaises(CloudProviderError):
                _build_oss_v1_url_and_headers(
                    endpoint="ftp://oss.example.com",
                    bucket="bkt",
                    object_key="obj",
                    subresource="",
                    method="PUT",
                    access_key_id="ak",
                    access_key_secret="sk",
                    security_token="sts",
                )

            # 3. _qr_115_meta is strictly capped at 64 entries
            gw_meta = RealHttpCloudProviderGateway(timeout_sec=2.0)
            for idx in range(70):
                gw_meta.seed_qr_session_meta(
                    f"tok-{idx}",
                    {"qrTime": str(1000 + idx), "qrSign": f"sig-{idx}"},
                )
            self.assertEqual(len(gw_meta._qr_115_meta), 64)
            self.assertNotIn("tok-0", gw_meta._qr_115_meta)
            self.assertIn("tok-69", gw_meta._qr_115_meta)

            # 4. CompleteMultipartUpload escapes XML special characters in part ETags
            captured_xml: list[bytes] = []
            bad_int_mode = [False]
            port_box = [0]

            class FakeOss115Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _json(self, payload: dict[str, Any]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path.startswith("/open/ufile/files"):
                        if bad_int_mode[0]:
                            self._json({"state": True, "code": 0, "count": "not-an-int", "data": []})
                            return
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "count": 1,
                                "data": [{"fid": "cid-1", "fn": "Up", "fc": "0"}],
                            }
                        )
                        return
                    if self.path.startswith("/open/upload/get_token"):
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "data": {
                                    "endpoint": f"http://127.0.0.1:{port_box[0]}",
                                    "AccessKeyId": "ak",
                                    "AccessKeySecret": "sk",
                                    "SecurityToken": "sts",
                                },
                            }
                        )
                        return
                    self.send_error(404)

                def do_PUT(self) -> None:
                    clen = int(self.headers.get("Content-Length", "0"))
                    self.rfile.read(clen)
                    self.send_response(200)
                    self.send_header("ETag", '"etag&<1>"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_POST(self) -> None:
                    clen = int(self.headers.get("Content-Length", "0"))
                    body = self.rfile.read(clen)
                    if self.path.startswith("/open/upload/init"):
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "data": {
                                    "status": 1,
                                    "bucket": "bkt",
                                    "object": "obj/test.bin",
                                    "pick_code": "pc-1",
                                    "callback": {"callback": "{}", "callback_var": "{}"},
                                },
                            }
                        )
                        return
                    if "uploads" in self.path:
                        xml_init = b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/xml")
                        self.send_header("Content-Length", str(len(xml_init)))
                        self.end_headers()
                        self.wfile.write(xml_init)
                        return
                    if "uploadId=up-1" in self.path:
                        captured_xml.append(body)
                        self._json({"state": True, "code": 0, "data": {"file_id": "fid-1"}})
                        return
                    self.send_error(404)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeOss115Handler)
            port_box[0] = srv.server_address[1]
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                src_dir = root / "src-upload"
                src_dir.mkdir()
                (src_dir / "test.bin").write_bytes(b"PAYLOAD-123")
                ledger_dir = root / "ledger"
                ledger_dir.mkdir()
                adapter = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{port_box[0]}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                res_up = adapter.execute_upload(
                    access_token="tok-115",
                    host_nas_dir=src_dir,
                    cloud_path="/Up",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: ledger_dir / f"{k}.json",
                )
                self.assertTrue(res_up["completed"])
                self.assertEqual(len(captured_xml), 1)
                self.assertIn(b'&amp;&lt;1&gt;', captured_xml[0])
                parsed_xml = ET.fromstring(captured_xml[0])
                self.assertEqual(parsed_xml.findtext("./Part/ETag"), '"etag&<1>"')

                bad_int_mode[0] = True
                with self.assertRaises(CloudProviderError) as ctx_cnt:
                    adapter._list_children("tok-115", "0")
                self.assertEqual(ctx_cnt.exception.reason, "provider_error")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_cloudsync_download_preserves_entry_spaces_and_rejects_collisions_for_115_and_alipan(self) -> None:
        import hashlib
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hub.services.cloudsync_service import (
            AliyunDriveOpenTransferAdapter,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            normalize_cloud_remote_path,
        )

        self.assertEqual(normalize_cloud_remote_path("/Photos "), "/Photos ")
        self.assertEqual(normalize_cloud_remote_path("/ Photos/Sub "), "/ Photos/Sub ")
        with self.assertRaises(SecurityBoundaryError) as ctx_ws:
            normalize_cloud_remote_path("/   ")
        self.assertEqual(ctx_ws.exception.code, "INVALID_CLOUD_PATH")

        payload_leading = b"LEAD"
        payload_plain = b"NORM"
        sha_leading = hashlib.sha1(payload_leading).hexdigest().lower()
        sha_plain = hashlib.sha1(payload_plain).hexdigest().lower()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mode_115 = ["distinct_spaces"]
            mode_ali = ["distinct_spaces"]
            port_box = [0]

            class FakeDualCloudHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: object) -> None:
                    return

                def _json(self, payload: dict[str, object]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    if self.path.startswith("/open/ufile/files"):
                        if mode_115[0] == "distinct_spaces":
                            items = [
                                {"fn": " report.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": sha_leading},
                                {"fn": "report.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": sha_plain},
                            ]
                        elif mode_115[0] == "duplicate_file":
                            items = [
                                {"fn": "dup.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": sha_leading},
                                {"fn": "dup.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": sha_plain},
                            ]
                        else:
                            items = [
                                {"fn": "docs", "fc": "0", "fid": "d1"},
                                {"fn": "docs", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": sha_leading},
                            ]
                        if "cid=d1" in self.path:
                            items = []
                        self._json({"state": True, "code": 0, "count": len(items), "data": items})
                        return
                    if self.path.startswith("/dl/lead"):
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload_leading)))
                        self.end_headers()
                        self.wfile.write(payload_leading)
                        return
                    if self.path.startswith("/dl/plain"):
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(payload_plain)))
                        self.end_headers()
                        self.wfile.write(payload_plain)
                        return
                    self.send_error(404)

                def do_POST(self) -> None:
                    clen = int(self.headers.get("Content-Length", "0"))
                    raw_body = self.rfile.read(clen) if clen else b""
                    if self.path == "/open/folder/get_info":
                        self._json({"state": True, "code": 0, "data": {"file_id": "cid-root"}})
                        return
                    if self.path == "/open/ufile/downurl":
                        raw_form = raw_body.decode("utf-8")
                        if "pick_code=pc1" in raw_form:
                            self._json({"state": True, "code": 0, "data": {"f1": {"url": f"http://127.0.0.1:{port_box[0]}/dl/lead", "sha1": sha_leading}}})
                        else:
                            self._json({"state": True, "code": 0, "data": {"f2": {"url": f"http://127.0.0.1:{port_box[0]}/dl/plain", "sha1": sha_plain}}})
                        return
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._json({"default_drive_id": "drv-1"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._json({"file_id": "ali-root", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        if body.get("parent_file_id") == "d-sub":
                            self._json({"items": []})
                            return
                        if mode_ali[0] == "distinct_spaces":
                            items = [
                                {
                                    "name": " report.txt",
                                    "file_id": "af1",
                                    "type": "file",
                                    "size": 4,
                                    "content_hash_name": "sha1",
                                    "content_hash": sha_leading,
                                },
                                {
                                    "name": "report.txt",
                                    "file_id": "af2",
                                    "type": "file",
                                    "size": 4,
                                    "content_hash_name": "sha1",
                                    "content_hash": sha_plain,
                                },
                            ]
                        else:
                            items = [
                                {"name": "dup.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": sha_leading},
                                {"name": "dup.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": sha_plain},
                            ]
                        self._json({"items": items})
                        return
                    if self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = body.get("file_id")
                        suffix = "lead" if fid == "af1" else "plain"
                        self._json({"url": f"http://127.0.0.1:{port_box[0]}/dl/{suffix}"})
                        return
                    self.send_error(404)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeDualCloudHandler)
            port_box[0] = srv.server_address[1]
            t_srv = threading.Thread(target=srv.serve_forever, daemon=True)
            t_srv.start()
            try:
                adapter_115 = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{port_box[0]}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                adapter_ali = AliyunDriveOpenTransferAdapter(
                    api_base=f"http://127.0.0.1:{port_box[0]}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )

                dest_115 = root / "nas-115"
                dest_115.mkdir()
                part_115 = root / "part-115"
                part_115.mkdir()
                res_115 = adapter_115.execute_download(
                    access_token="tok-115",
                    host_nas_dir=dest_115,
                    cloud_path="/Docs",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda rel: part_115 / (hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12] + ".part"),
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: part_115 / f"{hashlib.sha1(k.encode('utf-8')).hexdigest()[:12]}.json",
                )
                self.assertEqual(res_115, {"completed": True, "transferredBytes": 8})
                self.assertEqual((dest_115 / " report.txt").read_bytes(), payload_leading)
                self.assertEqual((dest_115 / "report.txt").read_bytes(), payload_plain)

                dest_ali = root / "nas-ali"
                dest_ali.mkdir()
                part_ali = root / "part-ali"
                part_ali.mkdir()
                res_ali = adapter_ali.execute_download(
                    access_token="tok-ali",
                    host_nas_dir=dest_ali,
                    cloud_path="/Docs",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda rel: part_ali / (hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12] + ".part"),
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: part_ali / f"{hashlib.sha1(k.encode('utf-8')).hexdigest()[:12]}.json",
                )
                self.assertEqual(res_ali, {"completed": True, "transferredBytes": 8})
                self.assertEqual((dest_ali / " report.txt").read_bytes(), payload_leading)
                self.assertEqual((dest_ali / "report.txt").read_bytes(), payload_plain)

                # Duplicate file name & folder-vs-file collisions must fail upfront with CLOUD_PATH_CONFLICT
                mode_115[0] = "duplicate_file"
                with self.assertRaises(SecurityBoundaryError) as ctx_dup_115:
                    adapter_115.execute_download(
                        access_token="tok-115",
                        host_nas_dir=dest_115,
                        cloud_path="/Docs",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda rel: part_115 / (hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12] + ".part"),
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: part_115 / f"{hashlib.sha1(k.encode('utf-8')).hexdigest()[:12]}.json",
                    )
                self.assertEqual(ctx_dup_115.exception.code, "CLOUD_PATH_CONFLICT")
                self.assertFalse((dest_115 / "dup.txt").exists())

                mode_115[0] = "folder_vs_file"
                with self.assertRaises(SecurityBoundaryError) as ctx_fld_115:
                    adapter_115.execute_download(
                        access_token="tok-115",
                        host_nas_dir=dest_115,
                        cloud_path="/Docs",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda rel: part_115 / (hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12] + ".part"),
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: part_115 / f"{hashlib.sha1(k.encode('utf-8')).hexdigest()[:12]}.json",
                    )
                self.assertEqual(ctx_fld_115.exception.code, "CLOUD_PATH_CONFLICT")

                mode_ali[0] = "duplicate_file"
                with self.assertRaises(SecurityBoundaryError) as ctx_dup_ali:
                    adapter_ali.execute_download(
                        access_token="tok-ali",
                        host_nas_dir=dest_ali,
                        cloud_path="/Docs",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda rel: part_ali / (hashlib.sha1(rel.encode("utf-8")).hexdigest()[:12] + ".part"),
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: part_ali / f"{hashlib.sha1(k.encode('utf-8')).hexdigest()[:12]}.json",
                    )
                self.assertEqual(ctx_dup_ali.exception.code, "CLOUD_PATH_CONFLICT")
                self.assertFalse((dest_ali / "dup.txt").exists())
            finally:
                srv.shutdown()
                srv.server_close()

    def test_same_account_qr_rescan_pauses_queued_and_active_periodic_tasks_for_next_schedule(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncMedia").mkdir(parents=True)
            now_clock = [1_820_000_000.0]
            gw = StubCloudGateway()

            in_io_gate = threading.Event()
            release_io_gate = threading.Event()
            sync_tokens: list[str] = []
            mode = ["block_with_io"]  # "block_with_io" | "complete"

            def scripted_sync(**kwargs: Any) -> dict[str, Any]:
                if not kwargs["io_guard"].is_live():
                    return {"aborted": True, "offsetBytes": 0}
                sync_tokens.append(kwargs["access_token"])
                if mode[0] == "block_with_io":
                    part_path = kwargs["partial_file_factory"]("clip.bin")
                    with kwargs["io_guard"].open_part_writer(
                        part_path,
                        kwargs["host_nas_dir"] / "clip.bin",
                        save_root=kwargs["host_nas_dir"],
                        rel_posix="clip.bin",
                    ) as pfh:
                        self.assertIsNotNone(pfh)
                        pfh.write(b"chunk-4096")
                        pfh.flush()
                        kwargs["progress_callback"](35, 4096, False)
                        in_io_gate.set()
                        release_io_gate.wait(timeout=3.0)
                        while kwargs["io_guard"].is_live():
                            time.sleep(0.01)
                    return {"aborted": True, "offsetBytes": 4096}
                kwargs["progress_callback"](100, 8192, True)
                return {"aborted": False, "completedBytes": 8192, "remoteConfirmed": True}

            gw.execute_resumable_sync = scripted_sync  # type: ignore[method-assign]
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-qr-rescan-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-rescan-acct",
                    "accountName": "重扫码测试账号",
                    "accessToken": "tok-scan-1",
                }
                backend.poll_qr_session()

                t_active = backend.create_task(
                    name="传输中被重扫码",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncMedia",
                    cloud_path="/Cloud/Active",
                    schedule="1h",
                )
                t_queued = backend.create_task(
                    name="排队中被重扫码",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncMedia",
                    cloud_path="/Cloud/Queued",
                    schedule="1h",
                )
                # Start `t_active` and hold it inside active IO, then queue `t_queued` behind it
                backend.mutate_task(task_id=t_active["id"], action="run_now")
                self.assertTrue(in_io_gate.wait(timeout=3.0))
                backend.mutate_task(task_id=t_queued["id"], action="run_now")
                self.assertEqual(len(backend._job_queue), 1)

                # Same-account QR re-scan succeeds while `t_active` is transferring & `t_queued` is queued
                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-rescan-acct",
                    "accountName": "重扫码测试账号",
                    "accessToken": "tok-scan-2",
                }
                release_io_gate.set()

                # First test persist failure rollback during QR re-scan preserves queue & state
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        backend.poll_qr_session()
                st_after_fail = backend.get_status()
                t_queued_fail = next(t for t in st_after_fail["tasks"] if t["id"] == t_queued["id"])
                self.assertEqual(t_queued_fail["status"], "transferring")
                self.assertTrue(
                    any(j[2] == t_queued["id"] for j in backend._job_queue),
                    "rollback of poll_qr_session must keep queued job in _job_queue",
                )

                # Re-run QR re-scan cleanly (wait for `t_active` IO quiescence if a re-enqueued job started)
                in_io_gate.clear()
                release_io_gate.set()
                st_rescan = backend.poll_qr_session()
                self.assertEqual(st_rescan["pollStatus"], "authorized")
                self.assertEqual(backend._job_queue, [])
                for tid in (t_active["id"], t_queued["id"]):
                    tv = next(t for t in st_rescan["tasks"] if t["id"] == tid)
                    self.assertEqual(tv["status"], "paused", f"task {tid} must not stay transferring after rescan")

                # Advancing one period must schedule and complete BOTH tasks with the new session token
                mode[0] = "complete"
                sync_tokens.clear()
                now_clock[0] += 3605.0
                triggered = backend.tick_scheduler()
                self.assertEqual(set(triggered), {t_active["id"], t_queued["id"]})

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    tasks_now = backend.get_status()["tasks"]
                    if all(t["serverConfirmedCompleted"] for t in tasks_now):
                        break
                    time.sleep(0.02)
                self.assertTrue(all(t["serverConfirmedCompleted"] for t in backend.get_status()["tasks"]))
                self.assertEqual(sync_tokens, ["tok-scan-2", "tok-scan-2"])
            finally:
                release_io_gate.set()
                backend.close()

    def test_level1_logout_persist_failure_restores_queue_and_reenqueues_aborted_inflight_task(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            now_clock = [1_830_000_000.0]
            gw = StubCloudGateway()

            # Case 1: Job still sitting in `_job_queue` when Level-1 logout fails on `_persist_locked`
            b_queued = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-logout-q",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=False,
            )
            try:
                b_queued.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-q-acct",
                    "accountName": "队列回滚账号",
                    "accessToken": "tok-q-1",
                }
                b_queued.poll_qr_session()
                tq = b_queued.create_task(
                    name="队列退出回滚任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/Q",
                    schedule="1h",
                )
                now_clock[0] += 3605.0
                self.assertEqual(b_queued.tick_scheduler(), [tq["id"]])
                self.assertEqual(len(b_queued._job_queue), 1)
                orig_job = b_queued._job_queue[0]

                with mock.patch.object(b_queued, "_persist_locked", side_effect=OSError("enospc")):
                    with self.assertRaises(SecurityBoundaryError) as ctx_fail:
                        b_queued.logout_active_account(wipe_local_data=False)
                    self.assertEqual(ctx_fail.exception.code, "pause_failed")

                # Executable job MUST be back in `_job_queue` and complete when worker executes it!
                self.assertEqual(b_queued._job_queue, [orig_job])
                completed_calls: list[str] = []

                def done_sync(**kwargs: Any) -> dict[str, Any]:
                    completed_calls.append(kwargs["cloud_path"])
                    kwargs["progress_callback"](100, 1024, True)
                    return {"aborted": False, "completedBytes": 1024, "remoteConfirmed": True}

                with mock.patch.object(gw, "execute_resumable_sync", side_effect=done_sync):
                    b_queued._execute_transfer_job(*b_queued._job_queue.pop(0))
                self.assertEqual(completed_calls, ["/Docs/Q"])
                self.assertTrue(b_queued.get_status()["tasks"][0]["serverConfirmedCompleted"])
                now_clock[0] += 3605.0
                self.assertEqual(b_queued.tick_scheduler(), [tq["id"]])
            finally:
                b_queued.close()

            # Case 2: Job ALREADY popped & running in worker thread, aborted during quiesce wait, then persist fails
            entered_io = threading.Event()
            release_io = threading.Event()
            run_count = [0]

            def inflight_then_complete(**kwargs: Any) -> dict[str, Any]:
                run_count[0] += 1
                if run_count[0] == 1:
                    part_path = kwargs["partial_file_factory"]("doc.bin")
                    with kwargs["io_guard"].open_part_writer(
                        part_path,
                        kwargs["host_nas_dir"] / "doc.bin",
                        save_root=kwargs["host_nas_dir"],
                        rel_posix="doc.bin",
                    ) as pfh:
                        self.assertIsNotNone(pfh)
                        pfh.write(b"part1")
                        pfh.flush()
                        kwargs["progress_callback"](50, 512, False)
                        entered_io.set()
                        release_io.wait(timeout=3.0)
                        while kwargs["io_guard"].is_live():
                            time.sleep(0.01)
                    return {"aborted": True, "offsetBytes": 512}
                kwargs["progress_callback"](100, 2048, True)
                return {"aborted": False, "completedBytes": 2048, "remoteConfirmed": True}

            gw2 = StubCloudGateway()
            gw2.execute_resumable_sync = inflight_then_complete  # type: ignore[method-assign]
            b_live = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-logout-live",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw2,
                wall_clock=lambda: now_clock[0],
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                b_live.verify_and_save_app_id("115-open-884210")
                gw2.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-live-acct",
                    "accountName": "运行中回滚账号",
                    "accessToken": "tok-live-1",
                }
                b_live.poll_qr_session()
                t_live = b_live.create_task(
                    name="运行中退出回滚任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/Live",
                    schedule="1h",
                )
                now_clock[0] += 3605.0
                self.assertEqual(b_live.tick_scheduler(), [t_live["id"]])
                self.assertTrue(entered_io.wait(timeout=3.0))
                release_io.set()

                with mock.patch.object(b_live, "_persist_locked", side_effect=OSError("enospc")):
                    with self.assertRaises(SecurityBoundaryError) as ctx_live_fail:
                        b_live.logout_active_account(wipe_local_data=False)
                    self.assertEqual(ctx_live_fail.exception.code, "pause_failed")

                # Re-enqueued job MUST run to completion automatically instead of staying stuck in `transferring`
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    cur_t = b_live.get_status()["tasks"][0]
                    if cur_t["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(b_live.get_status()["tasks"][0]["serverConfirmedCompleted"])

                # Next periodic tick ALSO starts cleanly
                now_clock[0] += 3605.0
                self.assertEqual(b_live.tick_scheduler(), [t_live["id"]])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if run_count[0] >= 3 and b_live.get_status()["tasks"][0]["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertGreaterEqual(run_count[0], 3)
            finally:
                release_io.set()
                b_live.close()

    def test_rotating_token_refresh_survives_persist_failure_without_reconsuming_old_refresh_token(self) -> None:
        from unittest import mock
        import hub.services.cloudsync_service as cloudsync_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            state_dir = root / "cs-token-persist-fail"
            now_clock = [1_840_000_000.0]

            fail_writes = [False]
            real_write_bounded = cloudsync_mod._write_bounded_private_json

            def flaky_write_bounded(*args: Any, **kwargs: Any) -> Any:
                if fail_writes[0]:
                    raise OSError("disk full")
                return real_write_bounded(*args, **kwargs)

            # Provider enforces single-use rotating refresh tokens!
            valid_access = {"acc-1"}
            valid_refresh = {"ref-1": ("acc-2", "ref-2"), "ref-2": ("acc-3", "ref-3")}
            consumed_refresh: set[str] = set()
            probe_calls: list[str] = []
            refresh_calls: list[str] = []
            sync_tokens: list[str] = []
            sync_entered = threading.Event()

            class RotatingTokenGateway(StubCloudGateway):
                def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> None:
                    probe_calls.append(access_token)
                    if access_token not in valid_access:
                        raise CloudProviderError("auth_expired", "access token expired")

                def refresh_access_token(
                    self, provider_id: str, app_id: str, refresh_token: str
                ) -> dict[str, Any]:
                    refresh_calls.append(refresh_token)
                    if refresh_token in consumed_refresh or refresh_token not in valid_refresh:
                        raise CloudProviderError("auth_expired", "single-use refresh token already consumed")
                    consumed_refresh.add(refresh_token)
                    new_acc, new_ref = valid_refresh[refresh_token]
                    valid_access.discard("acc-1")
                    valid_access.discard("acc-2")
                    valid_access.add(new_acc)
                    return {"accessToken": new_acc, "refreshToken": new_ref, "expiresInSec": 7200}

                def execute_resumable_sync(self, *_args: Any, **kwargs: Any) -> dict[str, Any]:
                    tok = kwargs["access_token"]
                    sync_tokens.append(tok)
                    if tok not in valid_access:
                        fail_writes[0] = True
                        sync_entered.set()
                        raise CloudProviderError("auth_expired", "access token expired")
                    kwargs["progress_callback"](100, 1024, True)
                    return {"aborted": False, "completedBytes": 1024, "remoteConfirmed": True}

            gw = RotatingTokenGateway()
            with mock.patch("hub.services.cloudsync_service._write_bounded_private_json", side_effect=flaky_write_bounded):
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    wall_clock=lambda: now_clock[0],
                    start_workers=True,
                    scheduler_poll_sec=60.0,
                )
                try:
                    backend.verify_and_save_app_id("115-open-884210")
                    gw.next_poll_result = {
                        "status": "authorized",
                        "accountId": "115-rotate-acct",
                        "accountName": "轮换令牌防丢账号",
                        "accessToken": "acc-1",
                        "refreshToken": "ref-1",
                    }
                    backend.poll_qr_session()

                    # Expire `acc-1` on provider, then fail local disk write right after rotating `ref-1 -> (acc-2, ref-2)`
                    valid_access.discard("acc-1")
                    fail_writes[0] = True
                    with self.assertRaises(SecurityBoundaryError) as ctx_fail:
                        backend.check_connection_health()
                    self.assertEqual(ctx_fail.exception.code, "TOKEN_PERSIST_FAILED")
                    self.assertEqual(ctx_fail.exception.status, 503)

                    st_pending = backend.get_status()
                    self.assertTrue(st_pending["tokenPersistPending"])
                    self.assertEqual(st_pending["phase"], "connected")
                    self.assertIsNone(st_pending["exceptionType"])
                    self.assertEqual(refresh_calls, ["ref-1"])

                    # Disk recovers -> re-running health check MUST use `acc-2` (NOT re-consume `ref-1`),
                    # persist `(acc-2, ref-2)` to disk, and clear `tokenPersistPending`!
                    fail_writes[0] = False
                    st_ok = backend.check_connection_health()
                    self.assertFalse(st_ok["tokenPersistPending"])
                    self.assertEqual(st_ok["phase"], "connected")
                    self.assertIsNone(st_ok["exceptionType"])
                    self.assertEqual(probe_calls[-1], "acc-2")
                    self.assertEqual(refresh_calls, ["ref-1"])

                    disk_state = json.loads((state_dir / "cloudsync-state.json").read_text(encoding="utf-8"))
                    disk_acct = disk_state["accounts"]["115-rotate-acct"]
                    self.assertEqual(disk_acct["accessToken"], "acc-2")
                    self.assertEqual(disk_acct["refreshToken"], "ref-2")
                    self.assertNotIn("tokenPersistPending", disk_acct)

                    # Also test periodic transfer job hitting `auth_expired` -> rotating `ref-2 -> (acc-3, ref-3)`
                    # when disk write fails, then recovering cleanly on next `tick_scheduler()`!
                    t_sched = backend.create_task(
                        name="轮换令牌周期任务",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/SyncDocs",
                        cloud_path="/Docs/Rotate",
                        schedule="1h",
                    )
                    valid_access.discard("acc-2")
                    backend.mutate_task(task_id=t_sched["id"], action="run_now")
                    self.assertTrue(sync_entered.wait(timeout=3.0))
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        cur_st = backend.get_status()
                        if cur_st["tasks"][0]["status"] == "paused" and cur_st["tokenPersistPending"]:
                            break
                        time.sleep(0.02)
                    st_mid = backend.get_status()
                    self.assertTrue(st_mid["tokenPersistPending"])
                    self.assertIsNone(st_mid["exceptionType"])
                    self.assertEqual(st_mid["tasks"][0]["status"], "paused")
                    self.assertEqual(refresh_calls, ["ref-1", "ref-2"])

                    # Disk recovers -> next periodic `tick_scheduler()` flushes `acc-3/ref-3` and completes the task!
                    fail_writes[0] = False
                    now_clock[0] += 3605.0
                    self.assertEqual(backend.tick_scheduler(), [t_sched["id"]])
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        cur_st = backend.get_status()
                        if cur_st["tasks"][0]["serverConfirmedCompleted"] and not cur_st["tokenPersistPending"]:
                            break
                        time.sleep(0.02)
                    st_done = backend.get_status()
                    self.assertTrue(st_done["tasks"][0]["serverConfirmedCompleted"])
                    self.assertFalse(st_done["tokenPersistPending"])
                    self.assertEqual(sync_tokens[-1], "acc-3")
                    self.assertEqual(refresh_calls, ["ref-1", "ref-2"])
                finally:
                    backend.close()

            # Restart backend from disk and confirm `acc-3`/`ref-3` survived on disk
            backend2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=False,
            )
            try:
                st_restarted = backend2.check_connection_health()
                self.assertEqual(st_restarted["phase"], "connected")
                self.assertFalse(st_restarted["tokenPersistPending"])
                self.assertEqual(probe_calls[-1], "acc-3")
            finally:
                backend2.close()

    def test_create_task_serialized_under_lifecycle_lock_survives_logout_timeout_and_rejects_after_logout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            state_dir = root / "cs-create-vs-logout"

            entered_io = threading.Event()
            release_io = threading.Event()

            def holding_sync(*_args: Any, **kwargs: Any) -> dict[str, Any]:
                guard = kwargs["io_guard"]
                part_path = kwargs["partial_file_factory"]("hold.bin")
                with guard.open_part_writer(
                    part_path,
                    kwargs["host_nas_dir"] / "hold.bin",
                    save_root=kwargs["host_nas_dir"],
                    rel_posix="hold.bin",
                ) as pfh:
                    if pfh is not None:
                        pfh.write(b"abc")
                        pfh.flush()
                        entered_io.set()
                        release_io.wait(timeout=3.0)
                return {"aborted": True, "offsetBytes": 0}

            gw = StubCloudGateway()
            gw.execute_resumable_sync = holding_sync  # type: ignore[method-assign]
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=True,
                scheduler_poll_sec=60.0,
                worker_quiesce_timeout_sec=0.35,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-concurrent-acct",
                    "accountName": "并发建任务账号",
                    "accessToken": "tok-conc-1",
                }
                backend.poll_qr_session()
                inflight_task = backend.create_task(
                    name="在途阻塞任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/Hold",
                    schedule="manual",
                )
                backend.mutate_task(task_id=inflight_task["id"], action="run_now")
                self.assertTrue(entered_io.wait(timeout=3.0))

                # Hook `_wait_for_account_io_quiescence_locked` to signal once logout is inside its quiescence wait
                quiesce_entered = threading.Event()
                orig_wait = backend._wait_for_account_io_quiescence_locked

                def signaling_wait(acct_id: str) -> bool:
                    quiesce_entered.set()
                    return orig_wait(acct_id)

                backend._wait_for_account_io_quiescence_locked = signaling_wait  # type: ignore[method-assign]

                logout_err: list[Exception] = []
                created_box: list[dict[str, Any]] = []
                create_err: list[Exception] = []

                def do_logout() -> None:
                    try:
                        backend.logout_active_account(wipe_local_data=False)
                    except Exception as exc:
                        logout_err.append(exc)

                def do_create() -> None:
                    try:
                        created_box.append(
                            backend.create_task(
                                name="并发新建任务",
                                direction="download",
                                nas_path="/nas/pool0/u10001/data/SyncDocs",
                                cloud_path="/Docs/Concurrent",
                                schedule="manual",
                            )
                        )
                    except Exception as exc:
                        create_err.append(exc)

                t_logout = threading.Thread(target=do_logout)
                t_logout.start()
                self.assertTrue(quiesce_entered.wait(timeout=2.0))

                t_create = threading.Thread(target=do_create)
                t_create.start()
                t_logout.join(timeout=4.0)
                t_create.join(timeout=4.0)

                self.assertEqual(len(logout_err), 1)
                self.assertIsInstance(logout_err[0], SecurityBoundaryError)
                self.assertEqual(logout_err[0].code, "pause_failed")  # type: ignore[attr-defined]
                self.assertEqual(create_err, [])
                self.assertEqual(len(created_box), 1)
                new_id = created_box[0]["id"]

                # Created task MUST remain present in memory, survive another save, AND survive restart!
                self.assertIn(new_id, {t["id"] for t in backend.get_status()["tasks"]})
                backend.check_connection_health()
                self.assertIn(new_id, {t["id"] for t in backend.get_status()["tasks"]})
            finally:
                release_io.set()
                backend.close()

            backend_restarted = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                self.assertIn(new_id, {t["id"] for t in backend_restarted.get_status()["tasks"]})
            finally:
                backend_restarted.close()

            # Case 2: If logout finishes cleanly while `create_task` waits on `_lifecycle_lock`,
            # `create_task` MUST observe logged-out state and reject with `ACCOUNT_NOT_CONNECTED`.
            entered_io.clear()
            release_io.clear()
            backend2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-create-after-logout-ok",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=True,
                scheduler_poll_sec=60.0,
                worker_quiesce_timeout_sec=2.0,
            )
            try:
                backend2.verify_and_save_app_id("115-open-884210")
                backend2.poll_qr_session()
                t2 = backend2.create_task(
                    name="在途即将退出任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/Hold2",
                    schedule="manual",
                )
                backend2.mutate_task(task_id=t2["id"], action="run_now")
                self.assertTrue(entered_io.wait(timeout=3.0))

                q2_entered = threading.Event()
                orig_wait2 = backend2._wait_for_account_io_quiescence_locked

                def sig_wait2(acct_id: str) -> bool:
                    q2_entered.set()
                    return orig_wait2(acct_id)

                backend2._wait_for_account_io_quiescence_locked = sig_wait2  # type: ignore[method-assign]
                create2_ok: list[dict[str, Any]] = []
                create2_err: list[Exception] = []
                logout2_err: list[Exception] = []

                tl2 = threading.Thread(target=lambda: _run_capture(lambda: backend2.logout_active_account(wipe_local_data=False), logout2_err))
                tc2 = threading.Thread(
                    target=lambda: _run_capture(
                        lambda: create2_ok.append(
                            backend2.create_task(
                                name="应被拒任务",
                                direction="download",
                                nas_path="/nas/pool0/u10001/data/SyncDocs",
                                cloud_path="/Docs/ShouldReject",
                                schedule="manual",
                            )
                        ),
                        create2_err,
                    )
                )
                tl2.start()
                self.assertTrue(q2_entered.wait(timeout=2.0))
                tc2.start()
                time.sleep(0.05)
                release_io.set()
                tl2.join(timeout=4.0)
                tc2.join(timeout=4.0)

                self.assertEqual(logout2_err, [])
                self.assertEqual(create2_ok, [])
                self.assertEqual(len(create2_err), 1)
                self.assertIsInstance(create2_err[0], SecurityBoundaryError)
                self.assertEqual(create2_err[0].code, "ACCOUNT_NOT_CONNECTED")  # type: ignore[attr-defined]
            finally:
                release_io.set()
                backend2.close()

    def test_qr_switch_to_new_account_rolls_back_old_account_session_and_jobs_on_workdir_enospc(self) -> None:
        import errno
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncDocs").mkdir(parents=True)
            now_clock = [1_850_000_000.0]

            # Case 1: Queued job still in `_job_queue` when switching A -> brand-new B fails in `_account_work_dir(B)`
            gw = StubCloudGateway()
            b_q = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-qr-switch-q",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                start_workers=False,
            )
            try:
                b_q.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-A",
                    "accountName": "旧账号A",
                    "accessToken": "tok-A",
                    "refreshToken": "ref-A",
                }
                b_q.poll_qr_session()
                task_a = b_q.create_task(
                    name="账号A待传任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/A",
                    schedule="1h",
                )
                now_clock[0] += 3605.0
                self.assertEqual(b_q.tick_scheduler(), [task_a["id"]])
                orig_job = b_q._job_queue[0]

                b_q.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-B-new",
                    "accountName": "新账号B",
                    "accessToken": "tok-B",
                    "refreshToken": "ref-B",
                }
                orig_work_dir = b_q._account_work_dir

                def fail_b_workdir(acct_id: str) -> Path:
                    if acct_id == "acct-B-new":
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_work_dir(acct_id)

                with mock.patch.object(b_q, "_account_work_dir", side_effect=fail_b_workdir):
                    with self.assertRaises(OSError):
                        b_q.poll_qr_session()

                # Account A session, tokens, unfrozen scheduler, and executable queue MUST be intact!
                self.assertEqual(b_q._state["activeAccountId"], "acct-A")
                self.assertNotIn("acct-B-new", b_q._state["accounts"])
                acct_a = b_q._state["accounts"]["acct-A"]
                self.assertEqual(acct_a["accessToken"], "tok-A")
                self.assertEqual(acct_a["refreshToken"], "ref-A")
                self.assertFalse(acct_a["schedulerFrozen"])
                self.assertEqual(b_q._job_queue, [orig_job])

                seen_tokens: list[str] = []

                def exec_ok(**kwargs: Any) -> dict[str, Any]:
                    seen_tokens.append(kwargs["access_token"])
                    kwargs["progress_callback"](100, 1024, True)
                    return {"aborted": False, "completedBytes": 1024, "remoteConfirmed": True}

                with mock.patch.object(gw, "execute_resumable_sync", side_effect=exec_ok):
                    b_q._execute_transfer_job(*b_q._job_queue.pop(0))
                self.assertEqual(seen_tokens, ["tok-A"])
                self.assertTrue(b_q.get_status()["tasks"][0]["serverConfirmedCompleted"])
            finally:
                b_q.close()

            # Case 2: In-flight job aborted during quiesce wait, then `_account_work_dir(B)` fails -> A recovers & completes!
            entered_run1 = threading.Event()
            release_run1 = threading.Event()
            run_counter = [0]

            def abort_then_finish(**kwargs: Any) -> dict[str, Any]:
                run_counter[0] += 1
                if run_counter[0] == 1:
                    entered_run1.set()
                    release_run1.wait(timeout=3.0)
                    while kwargs["io_guard"].is_live():
                        time.sleep(0.01)
                    return {"aborted": True, "offsetBytes": 0}
                kwargs["progress_callback"](100, 2048, True)
                return {"aborted": False, "completedBytes": 2048, "remoteConfirmed": True}

            gw2 = StubCloudGateway()
            gw2.execute_resumable_sync = abort_then_finish  # type: ignore[method-assign]
            b_live = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-qr-switch-live",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw2,
                wall_clock=lambda: now_clock[0],
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                b_live.verify_and_save_app_id("115-open-884210")
                gw2.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-A-live",
                    "accountName": "在途A",
                    "accessToken": "tok-A-live",
                    "refreshToken": "ref-A-live",
                }
                b_live.poll_qr_session()
                t_live = b_live.create_task(
                    name="在途切号回滚任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncDocs",
                    cloud_path="/Docs/ALive",
                    schedule="manual",
                )
                b_live.mutate_task(task_id=t_live["id"], action="run_now")
                self.assertTrue(entered_run1.wait(timeout=3.0))
                release_run1.set()

                b_live.start_qr_session()
                gw2.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-B-live-new",
                    "accountName": "新账号B2",
                    "accessToken": "tok-B2",
                    "refreshToken": "ref-B2",
                }
                orig_wd2 = b_live._account_work_dir
                with mock.patch.object(
                    b_live,
                    "_account_work_dir",
                    side_effect=lambda aid: (
                        (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device"))
                        if aid == "acct-B-live-new"
                        else orig_wd2(aid)
                    ),
                ):
                    with self.assertRaises(OSError):
                        b_live.poll_qr_session()

                self.assertEqual(b_live._state["activeAccountId"], "acct-A-live")
                self.assertEqual(b_live._state["accounts"]["acct-A-live"]["accessToken"], "tok-A-live")
                self.assertFalse(b_live._state["accounts"]["acct-A-live"]["schedulerFrozen"])
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if b_live.get_status()["tasks"][0]["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(b_live.get_status()["tasks"][0]["serverConfirmedCompleted"])
                self.assertFalse(
                    (root / "cs-qr-switch-live" / "accounts" / b_live._account_storage_slug("acct-B-live-new")).exists()
                )
            finally:
                release_run1.set()
                b_live.close()

    def test_download_create_task_rejection_never_creates_stray_nas_directories(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)

            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-no-stray-dir",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                # 1. Not connected yet -> `ACCOUNT_NOT_CONNECTED`, target dir must NOT be created
                target_unauth = data_root / "ShouldNotExistUnauth"
                with self.assertRaises(SecurityBoundaryError) as ctx_unauth:
                    backend.create_task(
                        name="未连接下载",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/ShouldNotExistUnauth",
                        cloud_path="/ValidCloud",
                        schedule="manual",
                    )
                self.assertEqual(ctx_unauth.exception.code, "ACCOUNT_NOT_CONNECTED")
                self.assertFalse(target_unauth.exists())

                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-no-stray-acct",
                    "accountName": "无残留目录账号",
                    "accessToken": "tok-stray-1",
                }
                backend.poll_qr_session()

                # 2. Invalid cloud path -> `INVALID_CLOUD_PATH`, zero tasks and target dir must NOT be created
                target_bad_cloud = data_root / "ShouldNotExistBadCloud"
                with self.assertRaises(SecurityBoundaryError) as ctx_bad_cloud:
                    backend.create_task(
                        name="非法云端路径下载",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/ShouldNotExistBadCloud",
                        cloud_path="relative/no-leading-slash",
                        schedule="manual",
                    )
                self.assertEqual(ctx_bad_cloud.exception.code, "INVALID_CLOUD_PATH")
                self.assertEqual(backend.get_status()["tasks"], [])
                self.assertFalse(target_bad_cloud.exists())

                # 3. `cleanupPendingArtifacts` lock -> `CLEANUP_INCOMPLETE_LOCKED`, target dir must NOT be created
                acct = backend._state["accounts"][backend._state["activeAccountId"]]
                acct["cleanupPendingArtifacts"] = ["pending-wipe-item"]
                target_cleanup = data_root / "ShouldNotExistCleanup"
                with self.assertRaises(SecurityBoundaryError) as ctx_cleanup:
                    backend.create_task(
                        name="清理锁定期下载",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/ShouldNotExistCleanup",
                        cloud_path="/ValidCloud",
                        schedule="manual",
                    )
                self.assertEqual(ctx_cleanup.exception.code, "CLEANUP_INCOMPLETE_LOCKED")
                self.assertFalse(target_cleanup.exists())
                acct["cleanupPendingArtifacts"] = []

                # 4. State persist failure (`ENOSPC`) -> newly created NAS dirs are rolled back cleanly
                target_persist_fail = data_root / "ShouldRollbackPersistFail" / "Nested"
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        backend.create_task(
                            name="落盘失败下载",
                            direction="download",
                            nas_path="/nas/pool0/u10001/data/ShouldRollbackPersistFail/Nested",
                            cloud_path="/ValidCloud",
                            schedule="manual",
                        )
                self.assertFalse(target_persist_fail.exists())
                self.assertFalse((data_root / "ShouldRollbackPersistFail").exists())
                self.assertEqual(backend.get_status()["tasks"], [])

                # 5. Valid download task creates the NAS target directory and persists cleanly
                created = backend.create_task(
                    name="正常下载任务",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/CreatedValid",
                    cloud_path="/ValidCloud",
                    schedule="manual",
                )
                self.assertEqual(created["nasPath"], "/nas/pool0/u10001/data/CreatedValid")
                self.assertTrue((data_root / "CreatedValid").is_dir())
            finally:
                backend.close()

    def test_cloudsync_nas_path_and_http_mkdir_preserve_boundary_spaces(self) -> None:
        import os
        import urllib.parse
        import urllib.request
        from hub.services.cloudsync_service import CloudSyncHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " Photos").mkdir()

            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-nas-space-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-space-acct",
                    "accountName": "空格目录账号",
                    "accessToken": "tok-space-1",
                }
                backend.poll_qr_session()

                t_lead = backend.create_task(
                    name="前导空格上传",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/ Photos",
                    cloud_path="/CloudLead",
                    schedule="manual",
                )
                self.assertEqual(t_lead["nasPath"], "/nas/pool0/u10001/data/ Photos")

                ui_dir = root / "cs-ui"
                ui_dir.mkdir()
                (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                srv = CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    proxy_token="cs-proxy-tok",
                )
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    port = srv.server_address[1]
                    mtls_hdrs = {
                        "X-Xiaomi-Proxy-Token": "cs-proxy-tok",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "u10001",
                    }
                    with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/115sync/index.html", headers=mtls_hdrs),
                        timeout=5,
                    ) as resp_idx:
                        csrf_tok, sess_tok = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                    api_hdrs = {
                        **mtls_hdrs,
                        "Content-Type": "application/json",
                        "X-115Sync-Session": sess_tok,
                        "X-CSRF-Token": csrf_tok,
                    }
                    mkdir_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/directories/mkdir",
                        data=json.dumps({"parentPath": "/nas/pool0/u10001/data/ Photos", "name": " Sub"}).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(mkdir_req, timeout=5) as r_mk:
                        mk_body = json.loads(r_mk.read().decode("utf-8"))
                    self.assertEqual(mk_body["path"], "/nas/pool0/u10001/data/ Photos/ Sub")
                    self.assertIn("/nas/pool0/u10001/data/ Photos/ Sub", mk_body["directories"])

                    if os.name != "nt":
                        (data_root / "Archive").mkdir()
                        (data_root / "Archive ").mkdir()
                        t_trail_up = backend.create_task(
                            name="尾随空格上传",
                            direction="upload",
                            nas_path="/nas/pool0/u10001/data/Archive ",
                            cloud_path="/ArchiveTrail",
                            schedule="manual",
                        )
                        self.assertEqual(t_trail_up["nasPath"], "/nas/pool0/u10001/data/Archive ")
                        t_trail_dl = backend.create_task(
                            name="尾随空格下载",
                            direction="download",
                            nas_path="/nas/pool0/u10001/data/Archive /2026 ",
                            cloud_path="/ArchiveTrail",
                            schedule="manual",
                        )
                        self.assertEqual(t_trail_dl["nasPath"], "/nas/pool0/u10001/data/Archive /2026 ")
                        self.assertTrue((data_root / "Archive " / "2026 ").is_dir())
                        self.assertFalse((data_root / "Archive" / "2026 ").exists())

                        q_parent = urllib.parse.quote("/nas/pool0/u10001/data/Archive ", safe="")
                        with urllib.request.urlopen(
                            urllib.request.Request(
                                f"http://127.0.0.1:{port}/plugin/10001/115sync/api/directories?parent={q_parent}",
                                headers=api_hdrs,
                            ),
                            timeout=5,
                        ) as r_ls:
                            ls_body = json.loads(r_ls.read().decode("utf-8"))
                        self.assertEqual(
                            ls_body["directories"],
                            ["/nas/pool0/u10001/data/Archive ", "/nas/pool0/u10001/data/Archive /2026 "],
                        )
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backend.close()

    def test_round3_del_control_char_guards_and_completed_pause_resume_rejection(self) -> None:
        from hub.services.cloudsync_service import _validate_safe_remote_entry_name, normalize_cloud_remote_path

        with self.assertRaises(SecurityBoundaryError):
            _validate_safe_remote_entry_name("bad\x7fname.txt")
        with self.assertRaises(SecurityBoundaryError):
            normalize_cloud_remote_path("/Cloud/bad\x7fdir")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)
            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-r3-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-r3-acct",
                    "accountName": "R3User",
                    "accessToken": "tok-r3",
                }
                backend.poll_qr_session()

                with self.assertRaises(SecurityBoundaryError) as ctx_name:
                    backend.create_task(
                        name="bad\x7ftask",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Photos",
                        cloud_path="/Photos",
                    )
                self.assertEqual(ctx_name.exception.code, "INVALID_TASK_NAME")

                task = backend.create_task(
                    name="CompletedTask",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                )
                backend.update_worker_progress(
                    worker_epoch=backend.current_epoch(),
                    account_id="115-r3-acct",
                    task_id=task["id"],
                    percent=100,
                    offset_bytes=1024,
                    remote_confirmed=True,
                )

                for forbidden_act in ("pause", "resume"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_done:
                        backend.mutate_task(task_id=task["id"], action=forbidden_act)
                    self.assertEqual(ctx_done.exception.code, "TASK_ALREADY_COMPLETED")
                    self.assertEqual(ctx_done.exception.status, 409)

                rerun = backend.mutate_task(task_id=task["id"], action="run_now")["task"]
                self.assertEqual(rerun["status"], "transferring")
                self.assertFalse(rerun["serverConfirmedCompleted"])
            finally:
                backend.close()

    def test_create_task_rejects_stale_account_and_session_epoch_during_qr_switch(self) -> None:
        import urllib.error
        import urllib.request
        from hub.services.cloudsync_service import CloudSyncHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "PhotosA").mkdir(parents=True)
            (data_root / "PhotosB").mkdir(parents=True)

            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-acct-switch-race",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-A",
                    "accountName": "账号A",
                    "accessToken": "tok-A",
                    "refreshToken": "ref-A",
                }
                backend.poll_qr_session()
                st_a = backend.get_status()
                self.assertEqual(st_a["activeAccount"]["accountId"], "acct-A")
                epoch_a = st_a["sessionEpoch"]
                self.assertGreaterEqual(epoch_a, 1)

                # Start a transfer on A so A has an active task before switching to B
                existing_a = backend.create_task(
                    name="A-InFlight",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/PhotosA",
                    cloud_path="/CloudA",
                    schedule="manual",
                    expected_account_id="acct-A",
                    expected_session_epoch=epoch_a,
                )
                backend.mutate_task(task_id=existing_a["id"], action="run_now")

                # Start QR switch to B; pause poll_qr_session inside lifecycle lock while A is switching
                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-B",
                    "accountName": "账号B",
                    "accessToken": "tok-B",
                    "refreshToken": "ref-B",
                }
                in_switch = threading.Event()
                allow_switch_finish = threading.Event()
                create_about_to_run = threading.Event()

                def _hook(_acct_id: str) -> None:
                    in_switch.set()
                    allow_switch_finish.wait(timeout=5.0)

                backend._checkpoint_saver_hook = _hook
                switch_errors: list[Exception] = []
                create_errors: list[Exception] = []
                created_box: list[dict[str, Any]] = []

                def _do_switch() -> None:
                    try:
                        backend.poll_qr_session()
                    except Exception as exc:
                        switch_errors.append(exc)

                def _do_stale_create() -> None:
                    try:
                        create_about_to_run.set()
                        created_box.append(
                            backend.create_task(
                                name="Scheduled-For-A",
                                direction="download",
                                nas_path="/nas/pool0/u10001/data/ShouldNotExistForB",
                                cloud_path="/CloudA",
                                schedule="6h",
                                expected_account_id="acct-A",
                                expected_session_epoch=epoch_a,
                            )
                        )
                    except Exception as exc:
                        create_errors.append(exc)

                t_switch = threading.Thread(target=_do_switch, daemon=True)
                t_switch.start()
                self.assertTrue(in_switch.wait(timeout=5.0))

                t_create = threading.Thread(target=_do_stale_create, daemon=True)
                t_create.start()
                self.assertTrue(create_about_to_run.wait(timeout=5.0))
                time.sleep(0.05)
                allow_switch_finish.set()

                t_switch.join(timeout=5.0)
                t_create.join(timeout=5.0)
                backend._checkpoint_saver_hook = None
                self.assertEqual(switch_errors, [])
                self.assertEqual(created_box, [])
                self.assertEqual(len(create_errors), 1)
                self.assertIsInstance(create_errors[0], SecurityBoundaryError)
                self.assertEqual(create_errors[0].code, "ACCOUNT_CHANGED")
                self.assertEqual(create_errors[0].status, 409)
                self.assertFalse((data_root / "ShouldNotExistForB").exists())

                st_b = backend.get_status()
                self.assertEqual(st_b["activeAccount"]["accountId"], "acct-B")
                self.assertEqual(st_b["tasks"], [])
                epoch_b = st_b["sessionEpoch"]
                self.assertGreater(epoch_b, epoch_a)

                # Resubmitting under B succeeds cleanly
                b_task = backend.create_task(
                    name="Scheduled-For-B",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/PhotosB",
                    cloud_path="/CloudB",
                    schedule="6h",
                    expected_account_id="acct-B",
                    expected_session_epoch=epoch_b,
                )
                self.assertEqual(b_task["accountId"], "acct-B")

                # Re-authorizing the same account B advances sessionEpoch; stale epoch is rejected
                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-B",
                    "accountName": "账号B",
                    "accessToken": "tok-B-2",
                    "refreshToken": "ref-B-2",
                }
                backend.poll_qr_session()
                st_b2 = backend.get_status()
                epoch_b2 = st_b2["sessionEpoch"]
                self.assertGreater(epoch_b2, epoch_b)

                with self.assertRaises(SecurityBoundaryError) as ctx_epoch:
                    backend.create_task(
                        name="Stale-Epoch-Same-Acct",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/PhotosB",
                        cloud_path="/CloudB",
                        schedule="6h",
                        expected_account_id="acct-B",
                        expected_session_epoch=epoch_b,
                    )
                self.assertEqual(ctx_epoch.exception.code, "ACCOUNT_SESSION_CHANGED")
                self.assertEqual(ctx_epoch.exception.status, 409)

                # HTTP /api/tasks contract check
                ui_dir = root / "cs-ui"
                ui_dir.mkdir()
                (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
                srv = CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    proxy_token="cs-proxy-tok",
                )
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    port = srv.server_address[1]
                    mtls_hdrs = {
                        "X-Xiaomi-Proxy-Token": "cs-proxy-tok",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "u10001",
                    }
                    with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/115sync/index.html", headers=mtls_hdrs),
                        timeout=5,
                    ) as resp_idx:
                        csrf_tok, sess_tok = resp_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                    api_hdrs = {
                        **mtls_hdrs,
                        "Content-Type": "application/json",
                        "X-115Sync-Session": sess_tok,
                        "X-CSRF-Token": csrf_tok,
                    }
                    # Missing or blank expectedAccountId / expectedSessionEpoch -> 400 with zero task or directory created
                    for bad_label, bad_payload, expected_err_code in (
                        (
                            "missing-account",
                            {
                                "name": "HTTP-Missing-Acct",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/MissingAcctDir",
                                "cloudPath": "/CloudB",
                                "schedule": "6h",
                                "expectedSessionEpoch": epoch_b2,
                            },
                            "MISSING_EXPECTED_ACCOUNT",
                        ),
                        (
                            "blank-account",
                            {
                                "name": "HTTP-Blank-Acct",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/BlankAcctDir",
                                "cloudPath": "/CloudB",
                                "schedule": "6h",
                                "expectedAccountId": "   ",
                                "expectedSessionEpoch": epoch_b2,
                            },
                            "MISSING_EXPECTED_ACCOUNT",
                        ),
                        (
                            "missing-epoch",
                            {
                                "name": "HTTP-Missing-Epoch",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/MissingEpochDir",
                                "cloudPath": "/CloudB",
                                "schedule": "6h",
                                "expectedAccountId": "acct-B",
                            },
                            "MISSING_EXPECTED_SESSION_EPOCH",
                        ),
                    ):
                        req_bad = urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks",
                            data=json.dumps(bad_payload).encode("utf-8"),
                            headers=api_hdrs,
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError, msg=bad_label) as bad_err:
                            urllib.request.urlopen(req_bad, timeout=5)
                        try:
                            self.assertEqual(bad_err.exception.code, 400)
                            self.assertEqual(
                                json.loads(bad_err.exception.read().decode("utf-8"))["errorCode"],
                                expected_err_code,
                            )
                        finally:
                            bad_err.exception.close()
                    self.assertFalse((data_root / "MissingAcctDir").exists())
                    self.assertFalse((data_root / "BlankAcctDir").exists())
                    self.assertFalse((data_root / "MissingEpochDir").exists())

                    req_stale = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks",
                        data=json.dumps(
                            {
                                "name": "HTTP-Stale-A",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/StaleAcctDownloadDir",
                                "cloudPath": "/CloudB",
                                "schedule": "6h",
                                "expectedAccountId": "acct-A",
                                "expectedSessionEpoch": epoch_a,
                            }
                        ).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as http_err:
                        urllib.request.urlopen(req_stale, timeout=5)
                    try:
                        self.assertEqual(http_err.exception.code, 409)
                        err_doc = json.loads(http_err.exception.read().decode("utf-8"))
                        self.assertEqual(err_doc["errorCode"], "ACCOUNT_CHANGED")
                    finally:
                        http_err.exception.close()
                    self.assertFalse((data_root / "StaleAcctDownloadDir").exists())

                    req_ok = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks",
                        data=json.dumps(
                            {
                                "name": "HTTP-Valid-B",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/ValidBDownloadDir",
                                "cloudPath": "/CloudB",
                                "schedule": "6h",
                                "expectedAccountId": "acct-B",
                                "expectedSessionEpoch": epoch_b2,
                            }
                        ).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_ok, timeout=5) as ok_resp:
                        ok_doc = json.loads(ok_resp.read().decode("utf-8"))
                    self.assertTrue(ok_doc["ok"])
                    self.assertEqual(ok_doc["task"]["accountId"], "acct-B")
                    self.assertTrue((data_root / "ValidBDownloadDir").is_dir())
                    created_b_task_id = ok_doc["task"]["id"]

                    # HTTP /api/tasks/action enforces expectedAccountId & expectedSessionEpoch
                    for action_payload, exp_status, exp_code in (
                        ({"taskId": created_b_task_id, "action": "pause"}, 400, "MISSING_EXPECTED_ACCOUNT"),
                        (
                            {
                                "taskId": created_b_task_id,
                                "action": "pause",
                                "expectedAccountId": "acct-A",
                                "expectedSessionEpoch": epoch_a,
                            },
                            409,
                            "ACCOUNT_CHANGED",
                        ),
                        (
                            {
                                "taskId": created_b_task_id,
                                "action": "pause",
                                "expectedAccountId": "acct-B",
                                "expectedSessionEpoch": epoch_b,
                            },
                            409,
                            "ACCOUNT_SESSION_CHANGED",
                        ),
                    ):
                        req_act_bad = urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks/action",
                            data=json.dumps(action_payload).encode("utf-8"),
                            headers=api_hdrs,
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as act_err:
                            urllib.request.urlopen(req_act_bad, timeout=5)
                        try:
                            self.assertEqual(act_err.exception.code, exp_status)
                            self.assertEqual(
                                json.loads(act_err.exception.read().decode("utf-8"))["errorCode"],
                                exp_code,
                            )
                        finally:
                            act_err.exception.close()
                    b_task_before = next(t for t in backend.get_status()["tasks"] if t["id"] == created_b_task_id)
                    self.assertEqual(b_task_before["status"], "queued")

                    req_act_ok = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks/action",
                        data=json.dumps(
                            {
                                "taskId": created_b_task_id,
                                "action": "pause",
                                "expectedAccountId": "acct-B",
                                "expectedSessionEpoch": epoch_b2,
                            }
                        ).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_act_ok, timeout=5) as act_ok_resp:
                        act_ok_doc = json.loads(act_ok_resp.read().decode("utf-8"))
                    self.assertTrue(act_ok_doc["ok"])
                    self.assertEqual(act_ok_doc["task"]["status"], "paused")

                    # HTTP /api/auth/logout and /api/auth/unbind enforce expectedAccountId & expectedSessionEpoch
                    for ep, logout_body, exp_status, exp_code in (
                        ("/api/auth/logout", b"", 400, "MISSING_EXPECTED_ACCOUNT"),
                        ("/api/auth/logout", json.dumps({"wipeLocalData": False}).encode("utf-8"), 400, "MISSING_EXPECTED_ACCOUNT"),
                        (
                            "/api/auth/logout",
                            json.dumps(
                                {
                                    "wipeLocalData": True,
                                    "expectedAccountId": "acct-A",
                                    "expectedSessionEpoch": epoch_a,
                                }
                            ).encode("utf-8"),
                            409,
                            "ACCOUNT_CHANGED",
                        ),
                        (
                            "/api/auth/unbind",
                            json.dumps(
                                {
                                    "wipeLocalData": False,
                                    "expectedAccountId": "acct-B",
                                    "expectedSessionEpoch": epoch_b,
                                }
                            ).encode("utf-8"),
                            409,
                            "ACCOUNT_SESSION_CHANGED",
                        ),
                    ):
                        req_lo_bad = urllib.request.Request(
                            f"http://127.0.0.1:{port}/plugin/10001/115sync{ep}",
                            data=logout_body,
                            headers=api_hdrs,
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as lo_err:
                            urllib.request.urlopen(req_lo_bad, timeout=5)
                        try:
                            self.assertEqual(lo_err.exception.code, exp_status)
                            self.assertEqual(
                                json.loads(lo_err.exception.read().decode("utf-8"))["errorCode"],
                                exp_code,
                            )
                        finally:
                            lo_err.exception.close()
                    st_still_b = backend.get_status()
                    self.assertEqual(st_still_b["activeAccount"]["accountId"], "acct-B")
                    self.assertEqual(len(st_still_b["tasks"]), 2)

                    req_lo_ok = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/auth/logout",
                        data=json.dumps(
                            {
                                "wipeLocalData": False,
                                "expectedAccountId": "acct-B",
                                "expectedSessionEpoch": epoch_b2,
                            }
                        ).encode("utf-8"),
                        headers=api_hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(req_lo_ok, timeout=5) as lo_ok_resp:
                        lo_ok_doc = json.loads(lo_ok_resp.read().decode("utf-8"))
                    self.assertTrue(lo_ok_doc["ok"])
                    self.assertIsNone(lo_ok_doc["activeAccount"])
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backend.close()

    def test_mutate_task_blocks_cleanup_incomplete_and_level1_fallback_unblocks_relogin(self) -> None:
        import shutil
        import urllib.error
        import urllib.request
        from unittest import mock
        from hub.services.cloudsync_service import CloudSyncHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Photos").mkdir(parents=True)

            gw = StubCloudGateway()
            blocked_target: set[Path] = set()

            def guarded_remover(path: Path) -> None:
                if path in blocked_target:
                    raise OSError("permission denied")
                if path.is_symlink() or path.is_file():
                    path.unlink()
                elif path.is_dir():
                    shutil.rmtree(path)

            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-cleanup-lock-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                artifact_remover=guarded_remover,
                start_workers=False,
            )
            ui_dir = root / "cs-cleanup-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-clean-lock",
                    "accountName": "清理锁定测试",
                    "accessToken": "tok-cl-1",
                    "refreshToken": "ref-cl-1",
                }
                backend.poll_qr_session()
                st0 = backend.get_status()
                epoch1 = st0["sessionEpoch"]
                task = backend.create_task(
                    name="PendingTask",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                    schedule="manual",
                    expected_account_id="acct-clean-lock",
                    expected_session_epoch=epoch1,
                )
                part_file = backend.create_tracked_partial_artifact(
                    task_id=task["id"],
                    filename="chunk.bin",
                    content=b"partial",
                )
                blocked_target.add(part_file)

                res_inc = backend.logout_active_account(wipe_local_data=True)
                self.assertFalse(res_inc["ok"])
                self.assertEqual(res_inc["logoutFailure"], "cleanup_incomplete")
                epoch_after_freeze = backend.get_status()["sessionEpoch"]
                raw_task_before = backend._state["accounts"]["acct-clean-lock"]["tasks"][0]
                seq_before = raw_task_before["runSeq"]
                status_before = raw_task_before["status"]

                # All mutate_task actions must reject with 409 CLEANUP_INCOMPLETE_LOCKED without mutating task state
                for action in ("pause", "resume", "run_now", "delete"):
                    with self.assertRaises(SecurityBoundaryError, msg=action) as ctx_lock:
                        backend.mutate_task(
                            task_id=task["id"],
                            action=action,
                            expected_account_id="acct-clean-lock",
                            expected_session_epoch=epoch_after_freeze,
                        )
                    self.assertEqual(ctx_lock.exception.code, "CLEANUP_INCOMPLETE_LOCKED")
                    self.assertEqual(ctx_lock.exception.status, 409)

                srv = CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    proxy_token="cs-cl-proxy",
                )
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    port = srv.server_address[1]
                    hdrs = {
                        "X-Xiaomi-Proxy-Token": "cs-cl-proxy",
                        "X-Xiaomi-Client-Verify": "SUCCESS",
                        "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                        "X-Xiaomi-Authenticated-User": "u10001",
                    }
                    with urllib.request.urlopen(
                        urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/115sync/index.html", headers=hdrs),
                        timeout=5,
                    ) as r_idx:
                        csrf_tok, sess_tok = r_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                    req_act = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/tasks/action",
                        data=json.dumps(
                            {
                                "taskId": task["id"],
                                "action": "run_now",
                                "expectedAccountId": "acct-clean-lock",
                                "expectedSessionEpoch": epoch_after_freeze,
                            }
                        ).encode("utf-8"),
                        headers={
                            **hdrs,
                            "Content-Type": "application/json",
                            "X-115Sync-Session": sess_tok,
                            "X-CSRF-Token": csrf_tok,
                        },
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as http_lock:
                        urllib.request.urlopen(req_act, timeout=5)
                    try:
                        self.assertEqual(http_lock.exception.code, 409)
                        self.assertEqual(
                            json.loads(http_lock.exception.read().decode("utf-8"))["errorCode"],
                            "CLEANUP_INCOMPLETE_LOCKED",
                        )
                    finally:
                        http_lock.exception.close()
                finally:
                    srv.shutdown()
                    srv.server_close()

                raw_task_after = backend._state["accounts"]["acct-clean-lock"]["tasks"][0]
                self.assertEqual(raw_task_after["runSeq"], seq_before)
                self.assertEqual(raw_task_after["status"], status_before)
                self.assertEqual(backend._job_queue, [])

                # Fallback Level-1 logout persist failure preserves cleanupPendingArtifacts
                with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(SecurityBoundaryError) as ctx_l1_fail:
                        backend.logout_active_account(wipe_local_data=False)
                    self.assertEqual(ctx_l1_fail.exception.code, "pause_failed")
                self.assertTrue(backend.get_status()["cleanupIncomplete"])

                # Successful Level-1 fallback clears cleanupPendingArtifacts so re-login is not wedged
                blocked_target.clear()
                res_l1 = backend.logout_active_account(wipe_local_data=False)
                self.assertIsNone(res_l1["activeAccount"])
                self.assertFalse(res_l1["cleanupIncomplete"])

                backend.start_qr_session()
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-clean-lock",
                    "accountName": "清理锁定测试",
                    "accessToken": "tok-cl-2",
                    "refreshToken": "ref-cl-2",
                }
                st_relogin = backend.poll_qr_session()
                self.assertFalse(st_relogin["cleanupIncomplete"])
                self.assertFalse(backend._state["accounts"]["acct-clean-lock"]["schedulerFrozen"])
                resumed = backend.mutate_task(
                    task_id=task["id"],
                    action="run_now",
                    expected_account_id="acct-clean-lock",
                    expected_session_epoch=st_relogin["sessionEpoch"],
                )
                self.assertEqual(resumed["task"]["status"], "transferring")
            finally:
                backend.close()

    def test_http_cleanup_incomplete_returns_new_session_epoch_for_immediate_continue_cleanup(self) -> None:
        from unittest import mock
        from hub.services.cloudsync_service import CloudSyncHTTPServer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool0"
            (pool / "u10001" / "data" / "Sync").mkdir(parents=True)
            ui_dir = root / "cs-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            gw = StubCloudGateway()
            gw.next_poll_result = {
                "status": "authorized",
                "accountId": "acct-inc-http",
                "accountName": "分步清理 HTTP",
                "accessToken": "tok-inc-1",
                "refreshToken": "ref-inc-1",
            }
            blocked_target: set[Path] = set()

            def guarded_remove(p: Path) -> None:
                if p in blocked_target:
                    raise OSError("temporary pool busy")
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    shutil.rmtree(p)

            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-state-inc-http",
                pool_mount=pool,
                owner_id="u10001",
                gateway=gw,
                require_pool_ready=True,
                require_pool_mount=False,
                artifact_remover=guarded_remove,
                start_workers=False,
            )
            srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="cs-inc-proxy",
            )
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                backend.verify_and_save_app_id("115-open-884210")
                backend.start_qr_session()
                st0 = backend.poll_qr_session()
                initial_epoch = st0["sessionEpoch"]
                task = backend.create_task(
                    name="测试任务",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Sync",
                    cloud_path="/Cloud",
                    schedule="manual",
                )
                part_file = backend.create_tracked_partial_artifact(
                    task_id=task["id"],
                    filename="part.tmp",
                    content=b"bytes",
                )
                blocked_target.add(part_file)

                port = srv.server_address[1]
                hdrs = {
                    "X-Xiaomi-Proxy-Token": "cs-inc-proxy",
                    "X-Xiaomi-Client-Verify": "SUCCESS",
                    "X-Xiaomi-Client-DN": "CN=nas.10001.client",
                    "X-Xiaomi-Authenticated-User": "u10001",
                }
                with urllib.request.urlopen(
                    urllib.request.Request(f"http://127.0.0.1:{port}/plugin/10001/115sync/index.html", headers=hdrs),
                    timeout=5,
                ) as r_idx:
                    csrf_tok, sess_tok = r_idx.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)

                def post_logout(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/plugin/10001/115sync/api/auth/logout",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            **hdrs,
                            "Content-Type": "application/json",
                            "X-115Sync-Session": sess_tok,
                            "X-CSRF-Token": csrf_tok,
                        },
                        method="POST",
                    )
                    try:
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as err:
                        try:
                            return err.code, json.loads(err.read().decode("utf-8"))
                        finally:
                            err.close()

                # 1. IO quiescence timeout branch returns updated sessionEpoch & activeAccountId in 409
                with mock.patch.object(backend, "_wait_for_account_io_quiescence_locked", return_value=False):
                    status_q, body_q = post_logout(
                        {
                            "wipeLocalData": True,
                            "expectedAccountId": "acct-inc-http",
                            "expectedSessionEpoch": initial_epoch,
                        }
                    )
                self.assertEqual(status_q, 409)
                self.assertEqual(body_q["logoutFailure"], "cleanup_incomplete")
                self.assertEqual(body_q["activeAccountId"], "acct-inc-http")
                self.assertEqual(body_q["sessionEpoch"], initial_epoch + 1)

                # 2. Immediate continue_cleanup with returned sessionEpoch hits artifact failure -> returns next sessionEpoch
                status_a, body_a = post_logout(
                    {
                        "actionType": "continue_cleanup",
                        "expectedAccountId": body_q["activeAccountId"],
                        "expectedSessionEpoch": body_q["sessionEpoch"],
                    }
                )
                self.assertEqual(status_a, 409)
                self.assertEqual(body_a["logoutFailure"], "cleanup_incomplete")
                self.assertEqual(body_a["activeAccountId"], "acct-inc-http")
                self.assertEqual(body_a["sessionEpoch"], initial_epoch + 2)

                # 3. Clear blocker and retry continue_cleanup with returned sessionEpoch -> 200 clean logout
                blocked_target.clear()
                status_ok, body_ok = post_logout(
                    {
                        "actionType": "continue_cleanup",
                        "expectedAccountId": body_a["activeAccountId"],
                        "expectedSessionEpoch": body_a["sessionEpoch"],
                    }
                )
                self.assertEqual(status_ok, 200)
                self.assertTrue(body_ok["ok"])
                self.assertIsNone(body_ok["activeAccount"])
                self.assertFalse(part_file.exists())
            finally:
                srv.shutdown()
                srv.server_close()
                backend.close()

    def test_round1_batch3_cloudsync_hardening(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        import urllib.error
        import urllib.request
        from hub.services import cloudsync_service as cs_mod
        from hub.services.cloudsync_service import (
            AliyunDriveOpenTransferAdapter,
            CloudProviderError,
            CloudSyncHTTPServer,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            TransferIoGuard,
            _stream_download_with_range_and_verify,
            validate_alipan_api_payload,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "Docs").mkdir(parents=True)
            (data_root / "Photos" / "sample.bin").write_bytes(b"hello-cloudsync-b3")

            # 1. validate_alipan_api_payload classifies refresh-token failures as auth_expired
            for err_payload in (
                {"code": "InvalidParameter.RefreshToken", "message": "expired"},
                {"error": "invalid_grant", "message": "refresh token revoked"},
            ):
                with self.assertRaises(CloudProviderError) as ctx_rt:
                    validate_alipan_api_payload(err_payload, context="oauth/access_token/refresh")
                self.assertEqual(ctx_rt.exception.reason, "auth_expired")

            # 2. Epoch-fence + IO quiescence order before checkpoint capture, active-resume no-op,
            #    and TASK_IO_BUSY rollback on mutate_task(delete)
            gw = StubCloudGateway()
            call_order: list[str] = []
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "b3-order-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                checkpoint_saver_hook=lambda _aid: call_order.append("checkpoint"),
                start_workers=False,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "acct-b3-1",
                    "accountName": "Batch3",
                    "accessToken": "tok-b3-1",
                    "refreshToken": "ref-b3-1",
                }
                backend.poll_qr_session()
                orig_wait = backend._wait_for_account_io_quiescence_locked

                def _track_wait(aid: str) -> bool:
                    call_order.append(f"quiesce:{backend._state['sessionEpoch']}")
                    return orig_wait(aid)

                backend._wait_for_account_io_quiescence_locked = _track_wait  # type: ignore[method-assign]
                epoch_before = backend.current_epoch()
                t1 = backend.create_task(
                    name="OrderTask",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                    schedule="manual",
                )
                resumed_1 = backend.mutate_task(task_id=t1["id"], action="run_now")["task"]
                seq_running = backend._state["accounts"]["acct-b3-1"]["tasks"][0]["runSeq"]
                queue_len_before = len(backend._job_queue)

                # resume on genuinely queued/active task is a no-op (does not bump runSeq or duplicate queue)
                noop_res = backend.mutate_task(task_id=t1["id"], action="resume")["task"]
                self.assertEqual(noop_res["status"], "transferring")
                self.assertEqual(backend._state["accounts"]["acct-b3-1"]["tasks"][0]["runSeq"], seq_running)
                self.assertEqual(len(backend._job_queue), queue_len_before)

                # delete on TASK_IO_BUSY rolls back status/runSeq/_job_queue cleanly
                with mock.patch.object(backend, "_wait_for_task_io_quiescence_locked", return_value=False):
                    with self.assertRaises(SecurityBoundaryError) as ctx_busy:
                        backend.mutate_task(task_id=t1["id"], action="delete")
                    self.assertEqual(ctx_busy.exception.code, "TASK_IO_BUSY")
                self.assertEqual(backend._state["accounts"]["acct-b3-1"]["tasks"][0]["status"], resumed_1["status"])
                self.assertEqual(backend._state["accounts"]["acct-b3-1"]["tasks"][0]["runSeq"], seq_running)
                self.assertEqual(len(backend._job_queue), queue_len_before)

                # Level-1 logout advances sessionEpoch & quiesces BEFORE checkpoint capture
                backend.logout_active_account(wipe_local_data=False)
                self.assertEqual(call_order, [f"quiesce:{epoch_before + 1}", "checkpoint"])
            finally:
                backend.close()

            # 3. Level-2 persist rollback + Level-1 fallback transferring pending cleanup into deferredPartialCleanup
            blocked_items: set[Path] = set()

            def _selective_rm(p: Path) -> None:
                if p in blocked_items:
                    raise OSError("locked")
                p.unlink(missing_ok=True)

            b_clean = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "b3-clean-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                artifact_remover=_selective_rm,
                start_workers=False,
            )
            try:
                b_clean.verify_and_save_app_id("115-open-884210")
                b_clean.poll_qr_session()
                tc = b_clean.create_task(
                    name="DeferredTransferTask",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                    schedule="manual",
                )
                part_p = b_clean.create_tracked_partial_artifact(
                    task_id=tc["id"],
                    filename="stuck.bin",
                    content=b"stuck-partial",
                )
                blocked_items.add(part_p)
                acct_ref = b_clean._state["accounts"]["acct-b3-1"]
                epoch_pre_wipe = b_clean.current_epoch()
                with mock.patch.object(b_clean, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        b_clean.logout_active_account(wipe_local_data=True)
                self.assertFalse(acct_ref.get("schedulerFrozen"))
                self.assertEqual(b_clean.current_epoch(), epoch_pre_wipe)
                self.assertEqual(acct_ref.get("cleanupPendingArtifacts"), [])

                res_inc = b_clean.logout_active_account(wipe_local_data=True)
                self.assertEqual(res_inc["logoutFailure"], "cleanup_incomplete")
                self.assertIn(str(part_p), acct_ref["cleanupPendingArtifacts"])

                # Level-1 fallback moves remaining item into deferredPartialCleanup
                b_clean.logout_active_account(wipe_local_data=False)
                self.assertEqual(acct_ref["cleanupPendingArtifacts"], [])
                self.assertIn(str(part_p), acct_ref["deferredPartialCleanup"])
                self.assertTrue(part_p.exists())

                # Unblocking and re-logging in reclaims deferred item cleanly without touching checkpoints.json
                blocked_items.clear()
                b_clean.start_qr_session()
                b_clean.poll_qr_session()
                self.assertEqual(acct_ref["deferredPartialCleanup"], [])
                self.assertFalse(part_p.exists())
            finally:
                b_clean.close()

            # 4. Concurrent poll_qr_session serialization prevents PKCE .pop() race + expired pop cleanup
            stub_opener = mock.MagicMock()
            stub_opener.open.return_value = mock.MagicMock(
                __enter__=lambda s: s,
                __exit__=lambda s, *a: None,
                read=lambda _n=-1: b'{"status":"QRCodeExpired"}',
            )
            gw_race = RealHttpCloudProviderGateway(
                timeout_sec=2.0,
                opener_factory=lambda _origins: stub_opener,
            )
            gw_race.seed_qr_session_meta("qr-exp-b3", {"codeVerifier": "v-exp", "qrTime": "1", "qrSign": "s"})
            with mock.patch.object(
                gw_race,
                "_oauth_urls",
                return_value=("http://127.0.0.1:9/auth", "http://127.0.0.1:9/tok"),
            ):
                exp_res = gw_race.poll_device_auth("aliyundrivesync", "app-ali", "qr-exp-b3")
            self.assertEqual(exp_res["status"], "expired")
            self.assertNotIn("qr-exp-b3", gw_race._pkce_verifiers)

            entered_ser = threading.Event()
            release_ser = threading.Event()
            poll_calls_ser = [0]

            class SerializedQrGateway(StubCloudGateway):
                def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
                    poll_calls_ser[0] += 1
                    entered_ser.set()
                    release_ser.wait(timeout=5.0)
                    return {
                        "status": "authorized",
                        "accountId": "acct-ser-b3",
                        "accountName": "SerialUser",
                        "accessToken": "tok-ser",
                        "refreshToken": "ref-ser",
                    }

            b_ser = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "b3-ser-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=SerializedQrGateway(),
                start_workers=False,
            )
            try:
                b_ser.verify_and_save_app_id("115-open-884210")
                ser_res: list[dict[str, Any]] = []
                ser_err: list[Exception] = []

                def _run_poll() -> None:
                    try:
                        ser_res.append(b_ser.poll_qr_session())
                    except Exception as exc:
                        ser_err.append(exc)

                t_p1 = threading.Thread(target=_run_poll)
                t_p2 = threading.Thread(target=_run_poll)
                t_p1.start()
                self.assertTrue(entered_ser.wait(timeout=3.0))
                t_p2.start()
                time.sleep(0.1)
                self.assertEqual(poll_calls_ser[0], 1)
                release_ser.set()
                t_p1.join(timeout=5.0)
                t_p2.join(timeout=5.0)
                self.assertEqual(ser_err, [])
                self.assertEqual(poll_calls_ser[0], 1)
                self.assertEqual({r["pollStatus"] for r in ser_res}, {"authorized", "stale"})
            finally:
                b_ser.close()

            # 5. _execute_transfer_job handles _account_work_dir / _persist_locked failure cleanly
            b_job = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "b3-job-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                b_job.verify_and_save_app_id("115-open-884210")
                b_job.poll_qr_session()
                tj = b_job.create_task(
                    name="WorkDirFail",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Photos",
                    cloud_path="/Photos",
                    schedule="manual",
                )
                b_job.mutate_task(task_id=tj["id"], action="run_now")
                j_item = b_job._job_queue.pop(0)
                with (
                    mock.patch.object(b_job, "_account_work_dir", side_effect=OSError("ro fs")),
                    mock.patch.object(b_job, "_persist_locked", side_effect=OSError("disk full")),
                    mock.patch.object(gw, "execute_resumable_sync", side_effect=CloudProviderError("network_error", "offline")),
                ):
                    b_job._execute_transfer_job(*j_item)
                tj_after = next(t for t in b_job.get_status()["tasks"] if t["id"] == tj["id"])
                self.assertEqual(tj_after["status"], "paused")
                self.assertIn("状态落盘失败", tj_after["lastRunText"])
            finally:
                b_job.close()

            # 6. Open115 integer fc: 0, AliyunDrive exist SHA-1/folder type/next_marker/expired upload session,
            #    OSS/CDN 403 -> network_error, download size overrun guard, and ledger flush on skip
            dl_expected = b"0123456789ABCDEF"
            folder_add_calls: list[str] = []
            ali_open_get_payload: list[dict[str, Any]] = [
                {"file_id": "ali-exist-bad", "type": "file", "size": 5, "content_hash_name": "sha1", "content_hash": "deadbeef"}
            ]
            ali_create_mode = ["exist_mismatch"]
            ali_next_marker_cycle = [False]
            ali_upload_url_404 = [False]

            class AdapterEdgeHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _json(self, code: int, payload: Any) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/open/ufile/files":
                        qs = urllib.parse.parse_qs(parsed.query)
                        cid = (qs.get("cid") or ["0"])[0]
                        if cid == "0":
                            self._json(200, {"state": True, "code": 0, "count": 1, "data": [{"fc": 0, "fid": "cid-sub", "fn": "SubDir"}]})
                            return
                        if cid == "cid-sub":
                            self._json(200, {"state": True, "code": 0, "count": 1, "data": [{"fc": 1, "fid": "fid-in-sub", "fn": "item.bin", "pc": "pc-sub", "fs": len(dl_expected), "sha1": hashlib.sha1(dl_expected).hexdigest()}]})
                            return
                        self._json(200, {"state": True, "code": 0, "count": 0, "data": []})
                        return
                    if parsed.path == "/cdn/overrun":
                        blob = dl_expected + b"EXTRA_OVERFLOW"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.end_headers()
                        self.wfile.write(blob)
                        return
                    if parsed.path == "/cdn/403":
                        self._json(403, {"error": "presigned_expired"})
                        return
                    if parsed.path == "/cdn/sub":
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(dl_expected)))
                        self.end_headers()
                        self.wfile.write(dl_expected)
                        return
                    self._json(404, {"error": "not_found"})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length)
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/open/folder/get_info":
                        form = urllib.parse.parse_qs(raw.decode("utf-8"))
                        req_path = (form.get("path") or [""])[0]
                        if req_path == "/SubDir":
                            self._json(200, {"state": True, "code": 0, "data": {"file_id": "cid-sub"}})
                        else:
                            self._json(200, {"state": False, "code": 404, "message": "not found"})
                        return
                    if parsed.path == "/open/folder/add":
                        form = urllib.parse.parse_qs(raw.decode("utf-8"))
                        folder_add_calls.append((form.get("file_name") or [""])[0])
                        self._json(200, {"state": True, "code": 0, "data": {"file_id": "cid-created"}})
                        return
                    if parsed.path == "/open/ufile/downurl":
                        self._json(200, {"state": True, "code": 0, "data": {"fid-in-sub": {"url": f"{srv_url}/cdn/sub"}}})
                        return
                    body = json.loads(raw or "{}")
                    if parsed.path == "/adrive/v1.0/user/getDriveInfo":
                        self._json(200, {"default_drive_id": "drv-b3", "user_id": "u-b3"})
                        return
                    if parsed.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            if ali_create_mode[0] == "folder_is_file":
                                self._json(200, {"file_id": "f-wrong-type", "type": "file", "exist": True})
                            else:
                                self._json(200, {"file_id": "fld-ok", "type": "folder"})
                            return
                        if ali_create_mode[0] == "exist_mismatch":
                            self._json(200, {"file_id": "ali-exist-bad", "exist": True, "rapid_upload": False})
                            return
                        self._json(200, {"file_id": "ali-new-1", "upload_id": "up-new-1", "rapid_upload": False, "part_info_list": [{"part_number": 1, "upload_url": f"{srv_url}/oss/put/1"}]})
                        return
                    if parsed.path == "/adrive/v1.0/openFile/get":
                        self._json(200, ali_open_get_payload[0])
                        return
                    if parsed.path == "/adrive/v1.0/openFile/getUploadUrl":
                        if ali_upload_url_404[0]:
                            self._json(404, {"code": "NotFound.UploadId", "message": "upload session expired"})
                        else:
                            self._json(200, {"part_info_list": [{"part_number": 1, "upload_url": f"{srv_url}/oss/put/1"}]})
                        return
                    if parsed.path == "/adrive/v1.0/openFile/list":
                        if ali_next_marker_cycle[0]:
                            self._json(200, {"items": [], "next_marker": "loop-m1"})
                        else:
                            self._json(200, {"items": [], "next_marker": ""})
                        return
                    self._json(404, {"code": "NotFound"})

            edge_srv = ThreadingHTTPServer(("127.0.0.1", 0), AdapterEdgeHandler)
            srv_url = f"http://127.0.0.1:{edge_srv.server_address[1]}"
            threading.Thread(target=edge_srv.serve_forever, daemon=True).start()
            try:
                a115 = Open115TransferAdapter(
                    api_base=srv_url,
                    timeout_sec=2.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                # Integer fc: 0 folder resolved via _list_children without calling /open/folder/add!
                self.assertEqual(a115._resolve_folder_cid("tok", "/SubDir", ensure_create=True), "cid-sub")
                self.assertEqual(folder_add_calls, [])

                # Integer fc: 0 folder walked cleanly during 115 download!
                dl115_dir = data_root / "Docs" / "115-fc0"
                dl115_dir.mkdir(parents=True)
                dl115_partials = root / "115-fc0-partials"
                dl115_partials.mkdir()
                res_dl115 = a115.execute_download(
                    access_token="tok",
                    host_nas_dir=dl115_dir,
                    cloud_path="/SubDir",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda rel: dl115_partials / f"{rel.replace('/', '_')}.part",
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=lambda k: dl115_partials / f"{k}.upload-session.json",
                )
                self.assertTrue(res_dl115["completed"])
                self.assertEqual((dl115_dir / "item.bin").read_bytes(), dl_expected)

                # execute_download flushes stale partialFiles out of __transfer_ledger__ on verified-complete skip
                dl_guard = TransferIoGuard()
                skip_dir = data_root / "Docs" / "115-skip-flush"
                skip_dir.mkdir(parents=True)
                (skip_dir / "item.bin").write_bytes(dl_expected)
                skip_st = (skip_dir / "item.bin").lstat()
                skip_partials = root / "115-skip-partials"
                skip_partials.mkdir()
                dl_guard.save_transfer_ledger(
                    {
                        "direction": "download",
                        "completedFiles": {
                            "item.bin": {
                                "fileId": "fid-in-sub",
                                "size": len(dl_expected),
                                "sha1": hashlib.sha1(dl_expected).hexdigest(),
                                "nasStat": [int(skip_st.st_size), int(skip_st.st_mtime_ns), int(skip_st.st_ino)],
                            }
                        },
                        "partialFiles": {"item.bin": {"fileId": "fid-in-sub", "size": len(dl_expected)}},
                    },
                    upload_state_factory=lambda k: skip_partials / f"{k}.upload-session.json",
                )
                # Abort right after skipping item.bin (or check header flushed before abort)
                # Simulate by adding a second remote check via direct progress abort after skip!
                aborted_skip = a115.execute_download(
                    access_token="tok",
                    host_nas_dir=skip_dir,
                    cloud_path="/SubDir",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda rel: skip_partials / f"{rel.replace('/', '_')}.part",
                    progress_callback=lambda _p, _o, _c: False,
                    upload_state_factory=lambda k: skip_partials / f"{k}.upload-session.json",
                )
                self.assertTrue(aborted_skip["aborted"])
                flushed_hdr = json.loads((skip_partials / "__transfer_ledger__.upload-session.json").read_text(encoding="utf-8"))
                self.assertEqual(flushed_hdr["partialFiles"], {})

                # CDN 403 maps to network_error (NOT auth_expired) & overrun aborts before exceeding expected_size
                from hub.services.cloudsync_service import _extract_loopback_test_origins

                srv_allowed = _extract_loopback_test_origins(srv_url)
                part_over = root / "overrun.part"
                with self.assertRaises(CloudProviderError) as ctx_403:
                    _stream_download_with_range_and_verify(
                        dl_url=f"{srv_url}/cdn/403",
                        dl_headers={},
                        save_root=dl115_dir,
                        rel_posix="403.bin",
                        dest_file=dl115_dir / "403.bin",
                        part_path=part_over,
                        expected_size=len(dl_expected),
                        expected_sha1_lower="",
                        local_start=0,
                        global_cursor=0,
                        total_bytes=len(dl_expected),
                        timeout_sec=2.0,
                        progress_callback=lambda _p, _o, _c: True,
                        map_http_error=RealHttpCloudProviderGateway._map_http_error,
                        allowed_origins=srv_allowed,
                    )
                self.assertEqual(ctx_403.exception.reason, "network_error")

                with self.assertRaises(CloudProviderError) as ctx_over:
                    _stream_download_with_range_and_verify(
                        dl_url=f"{srv_url}/cdn/overrun",
                        dl_headers={},
                        save_root=dl115_dir,
                        rel_posix="over.bin",
                        dest_file=dl115_dir / "over.bin",
                        part_path=part_over,
                        expected_size=len(dl_expected),
                        expected_sha1_lower="",
                        local_start=0,
                        global_cursor=0,
                        total_bytes=len(dl_expected),
                        timeout_sec=2.0,
                        progress_callback=lambda _p, _o, _c: True,
                        map_http_error=RealHttpCloudProviderGateway._map_http_error,
                        allowed_origins=srv_allowed,
                    )
                self.assertEqual(ctx_over.exception.reason, "provider_error")
                self.assertLessEqual(part_over.stat().st_size, len(dl_expected))

                # AliyunDrive adapter edge checks
                ali = AliyunDriveOpenTransferAdapter(
                    api_base=srv_url,
                    timeout_sec=2.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                ali_create_mode[0] = "folder_is_file"
                with self.assertRaises(CloudProviderError) as ctx_ft:
                    ali._resolve_folder_id("tok", "drv-b3", "/ConflictFile", ensure_create=True)
                self.assertEqual(ctx_ft.exception.reason, "provider_error")

                ali_create_mode[0] = "ok"
                ali_next_marker_cycle[0] = True
                with self.assertRaises(CloudProviderError) as ctx_cyc:
                    ali._list_remote_file_index("tok", "drv-b3", "fld-ok")
                self.assertEqual(ctx_cyc.exception.reason, "provider_error")
                ali_next_marker_cycle[0] = False

                ali_up_dir = data_root / "Photos"
                ali_state_dir = root / "ali-b3-up"
                ali_state_dir.mkdir()
                ali_create_mode[0] = "exist_mismatch"
                with self.assertRaises(CloudProviderError) as ctx_ex:
                    ali.execute_upload(
                        access_token="tok",
                        host_nas_dir=ali_up_dir,
                        cloud_path="/Sync",
                        resume_offset_bytes=0,
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: ali_state_dir / f"{k}.upload-session.json",
                    )
                self.assertEqual(ctx_ex.exception.reason, "provider_error")

                # Expired upload session (404 NotFound.UploadId) clears stale `.upload-session.json`
                sample_sha1 = hashlib.sha1((ali_up_dir / "sample.bin").read_bytes()).hexdigest().upper()
                sample_sz = (ali_up_dir / "sample.bin").stat().st_size
                stale_sess_path = ali_state_dir / "ali-up-sample.bin.upload-session.json"
                TransferIoGuard().save_upload_state(
                    "ali-up-sample.bin",
                    {
                        "driveId": "drv-b3",
                        "parentFolderId": "fld-ok",
                        "fileId": "expired-f",
                        "uploadId": "expired-up",
                        "sha1": sample_sha1,
                        "fileSize": sample_sz,
                        "partBytes": 65536,
                        "completedParts": [],
                    },
                    upload_state_factory=lambda k: ali_state_dir / f"{k}.upload-session.json",
                )
                self.assertTrue(stale_sess_path.exists())
                ali_upload_url_404[0] = True
                with self.assertRaises(CloudProviderError) as ctx_exp_sess:
                    ali.execute_upload(
                        access_token="tok",
                        host_nas_dir=ali_up_dir,
                        cloud_path="/Sync",
                        resume_offset_bytes=0,
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: ali_state_dir / f"{k}.upload-session.json",
                    )
                self.assertEqual(ctx_exp_sess.exception.reason, "not_found")
                self.assertFalse(stale_sess_path.exists())
            finally:
                edge_srv.shutdown()
                edge_srv.server_close()

            # 7. HTTP handler & CLI checks (qr/poll risk_weight=0, empty-body bounds, conflicting logout,
            #    destructive delete risk weight, mkdir under backend._lock, optional_native_access CLI)
            ui_dir = root / "b3-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            b_http = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "b3-http-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                b_http.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {"status": "pending"}
                srv_b3 = CloudSyncHTTPServer(
                    ("127.0.0.1", 0),
                    backend=b_http,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    dev=False,
                    trusted_proxy=True,
                    cgi_proxy_token="b3-cgi-secret",
                    require_account_header=True,
                )
                threading.Thread(target=srv_b3.serve_forever, daemon=True).start()
                try:
                    base_b3 = f"http://127.0.0.1:{srv_b3.server_address[1]}/plugin/10001/115sync"
                    hdr_get = {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-Proxy-Token": "b3-cgi-secret"}
                    with urllib.request.urlopen(urllib.request.Request(f"{base_b3}/index.html", headers=hdr_get), timeout=5) as r_i:
                        csrf_b3, sess_b3 = r_i.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split()
                        ck_b3 = r_i.headers.get("Set-Cookie", "").split(";", 1)[0]
                    hdr_post = {
                        **hdr_get,
                        "Cookie": ck_b3,
                        "X-115sync-Session": sess_b3,
                        "X-CSRF-Token": csrf_b3,
                        "Content-Type": "application/json",
                    }

                    # 20 rapid qr/poll requests never trip rate limit (risk_weight=0)
                    for _ in range(20):
                        with urllib.request.urlopen(
                            urllib.request.Request(f"{base_b3}/api/auth/qr/poll", data=b"{}", headers=hdr_post, method="POST"),
                            timeout=5,
                        ) as rp:
                            self.assertEqual(rp.status, 200)

                    # Oversized body on qr/start rejected with 400 PAYLOAD_OUT_OF_BOUNDS
                    with self.assertRaises(urllib.error.HTTPError) as ctx_big:
                        urllib.request.urlopen(
                            urllib.request.Request(f"{base_b3}/api/auth/qr/start", data=b"x" * 5000, headers=hdr_post, method="POST"),
                            timeout=5,
                        )
                    try:
                        self.assertEqual(ctx_big.exception.code, 400)
                        self.assertEqual(json.loads(ctx_big.exception.read().decode("utf-8"))["errorCode"], "PAYLOAD_OUT_OF_BOUNDS")
                    finally:
                        ctx_big.exception.close()

                    # Contradictory wipeLocalData: false + actionType: "continue_cleanup" rejected with 400
                    gw.next_poll_result = {
                        "status": "authorized",
                        "accountId": "acct-b3-http",
                        "accountName": "HTTP",
                        "accessToken": "tok-h",
                        "refreshToken": "ref-h",
                    }
                    b_http.poll_qr_session()
                    st_h = b_http.get_status()
                    with self.assertRaises(urllib.error.HTTPError) as ctx_conf:
                        urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base_b3}/api/auth/logout",
                                data=json.dumps({
                                    "wipeLocalData": False,
                                    "actionType": "continue_cleanup",
                                    "expectedAccountId": "acct-b3-http",
                                    "expectedSessionEpoch": st_h["sessionEpoch"],
                                }).encode("utf-8"),
                                headers=hdr_post,
                                method="POST",
                            ),
                            timeout=5,
                        )
                    try:
                        self.assertEqual(ctx_conf.exception.code, 400)
                        self.assertEqual(json.loads(ctx_conf.exception.read().decode("utf-8"))["errorCode"], "CONFLICTING_LOGOUT_INTENT")
                    finally:
                        ctx_conf.exception.close()

                    # /api/directories/mkdir goes through backend.create_nas_subdirectory (under backend._lock)
                    with mock.patch.object(b_http, "create_nas_subdirectory", wraps=b_http.create_nas_subdirectory) as mk_spy:
                        with urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base_b3}/api/directories/mkdir",
                                data=json.dumps({"parentPath": "/nas/pool0/u10001/data", "name": "B3Mkdir"}).encode("utf-8"),
                                headers=hdr_post,
                                method="POST",
                            ),
                            timeout=5,
                        ) as rm:
                            self.assertTrue(json.loads(rm.read().decode("utf-8"))["ok"])
                        mk_spy.assert_called_once()

                    # /api/tasks/action delete evaluates destructive=True, weight=5
                    t_del = b_http.create_task(
                        name="HttpDel",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/Photos",
                        cloud_path="/Photos",
                        schedule="manual",
                    )
                    with mock.patch.object(
                        srv_b3.risk_controller,
                        "evaluate_and_record",
                        wraps=srv_b3.risk_controller.evaluate_and_record,
                    ) as risk_spy:
                        with urllib.request.urlopen(
                            urllib.request.Request(
                                f"{base_b3}/api/tasks/action",
                                data=json.dumps({
                                    "taskId": t_del["id"],
                                    "action": "delete",
                                    "expectedAccountId": "acct-b3-http",
                                    "expectedSessionEpoch": b_http.current_epoch(),
                                }).encode("utf-8"),
                                headers=hdr_post,
                                method="POST",
                            ),
                            timeout=5,
                        ) as rd:
                            self.assertTrue(json.loads(rd.read().decode("utf-8"))["ok"])
                        risk_spy.assert_called_once()
                        self.assertTrue(risk_spy.call_args.kwargs["destructive"])
                        self.assertEqual(risk_spy.call_args.kwargs["weight"], 5)
                finally:
                    srv_b3.shutdown()
                    srv_b3.server_close()
            finally:
                b_http.close()

            # optional_native_access env fallback in run_cloudsync_cli
            captured_cli: list[Any] = []

            class _CaptureCsSrv(CloudSyncHTTPServer):
                def serve_forever(self, poll_interval: float = 0.5) -> None:
                    captured_cli.append(self)
                    raise KeyboardInterrupt

            with (
                mock.patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(root / "missing-na.json")}, clear=False),
                mock.patch.object(cs_mod, "CloudSyncHTTPServer", _CaptureCsSrv),
            ):
                rc_cli = cs_mod.run_cloudsync_cli(
                    provider_id="115sync",
                    default_port=18121,
                    default_socket="",
                    argv=[
                        "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                        "--user-id", "u10001", "--ui-dir", str(ui_dir),
                        "--state-dir", str(root / "cli-b3-st"), "--pool-mount", str(pool_mount),
                    ],
                )
            self.assertEqual(rc_cli, 0)
            self.assertEqual(len(captured_cli), 1)
            self.assertFalse(captured_cli[0].require_account_header)
            captured_cli[0].server_close()

    def test_round2_audit_cloudsync_active_job_part_bytes_progress_symlink_and_url_checks(self) -> None:
        from unittest import mock
        from hub.services.cloudsync_service import (
            AliyunDriveOpenTransferAdapter,
            CloudProviderError,
            CloudSyncBackend,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            TransferIoGuard,
            _validate_provider_transfer_url,
        )

        class _StubReadSessIoGuard(TransferIoGuard):
            def __init__(self, sess: dict[str, Any] | None) -> None:
                super().__init__()
                self._sess = sess
                self._store: dict[str, dict[str, Any]] = {}

            def read_upload_state(self, key: str, *, upload_state_factory: Any = None) -> dict[str, Any] | None:
                if key in self._store:
                    return self._store[key]
                return self._sess if ("-up-" in key and "-ledger" not in key) else None

            def save_upload_state(self, key: str, payload: dict[str, Any], *, upload_state_factory: Any = None) -> bool:
                self._store[key] = dict(payload)
                return True

            def clear_upload_state(self, key: str, *, upload_state_factory: Any = None) -> None:
                self._store.pop(key, None)

            def _read_manifest_doc(self, _key: str, *, upload_state_factory: Any = None) -> dict[str, Any] | None:
                return None

            def _save_manifest_doc(self, _key: str, _payload: dict[str, Any], *, upload_state_factory: Any = None) -> bool:
                return True

            def _clear_manifest_doc(self, _key: str, *, upload_state_factory: Any = None) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            up_dir = data_root / "UploadSrc"
            up_dir.mkdir(parents=True)
            bak_dir = pool_mount / "u10001" / "bak"
            bak_dir.mkdir(parents=True)
            secret_bak = bak_dir / "keep-me.part"
            secret_bak.write_bytes(b"firmware-backup-data")

            # 1. _execute_transfer_job clears self._active_job on early sandbox error so resume works
            gw = RealHttpCloudProviderGateway(timeout_sec=2.0)
            b1 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-r2-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                require_pool_ready=True,
                start_workers=False,
            )
            try:
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={"qrCodeToken": "qr-r2", "qrUrl": "https://115.example/qr", "expiresInSec": 180},
                ):
                    b1.verify_and_save_app_id("115-open-884210")
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "acct-r2",
                        "accountName": "R2",
                        "accessToken": "tok-r2",
                    },
                ):
                    b1.poll_qr_session()

                t1 = b1.create_task(
                    name="EarlySandboxFail",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/UploadSrc",
                    cloud_path="/CloudR2",
                    schedule="manual",
                )
                with b1._lock:
                    t1_ref = b1._state["accounts"]["acct-r2"]["tasks"][0]
                    epoch = int(b1._state["sessionEpoch"])
                    seq = int(t1_ref["runSeq"]) + 1
                    t1_ref["runSeq"] = seq
                    t1_ref["status"] = "transferring"
                with mock.patch.object(
                    b1.sandbox,
                    "require_existing_host_dir",
                    side_effect=SecurityBoundaryError("SOURCE_DIR_MISSING", "missing", 409),
                ):
                    b1._execute_transfer_job(epoch, "acct-r2", t1["id"], seq)
                self.assertIsNone(b1._active_job)
                # Subsequent resume MUST enqueue cleanly instead of being wedged by stale _active_job
                resumed = b1.mutate_task(
                    task_id=t1["id"],
                    action="resume",
                    expected_account_id="acct-r2",
                    expected_session_epoch=epoch,
                )
                self.assertEqual(resumed["task"]["status"], "transferring")
                self.assertEqual(len(b1._job_queue), 1)
            finally:
                b1.close()

            # 2. Provider transfer URL validation rejects non-http(s) and empty netloc (including redirects)
            from hub.services.cloudsync_service import _HttpHttpsOnlyRedirectHandler
            import urllib.request as _ur

            for bad_url in ("file:///etc/passwd", "ftp://example.com/a", "http:///nohost", "https://example.com/\nbad"):
                with self.assertRaises(CloudProviderError):
                    _validate_provider_transfer_url(bad_url, context="test")
            redir = _HttpHttpsOnlyRedirectHandler()
            with self.assertRaises(CloudProviderError):
                redir.redirect_request(
                    _ur.Request("https://example.com/file"),
                    None,
                    302,
                    "Found",
                    {},
                    "ftp://example.com/evil",
                )

            # 3. 115 & AliyunDrive ignore corrupt partBytes on non-resumed upload AND preserve completed-part bytes in initial progress
            f_up = up_dir / "big.bin"
            payload = b"A" * (128 * 1024)
            f_up.write_bytes(payload)

            # 3a. 115 upload
            a115 = Open115TransferAdapter(
                api_base="https://127.0.0.1:9",
                timeout_sec=5.0,
                part_bytes=64 * 1024,
                map_http_error=lambda exc: CloudProviderError("network_error", str(exc)),
            )
            stale_115_sess = {
                "sha1": "OLD-SHA1",
                "fileSize": len(payload),
                "targetCid": "10",
                "uploadId": "up-old",
                "partBytes": "corrupt-not-int",
                "parts": {"1": "etag1"},
            }
            prog_calls_115: list[tuple[int, int, bool]] = []
            with (
                mock.patch.object(a115, "_resolve_folder_cid", return_value="10"),
                mock.patch.object(a115, "_list_remote_file_index", return_value={"by_name": {}, "by_fid": {}}),
                mock.patch.object(
                    a115,
                    "_request_115",
                    side_effect=[
                        (200, {"status": 2, "file_id": "fid-rapid"}),
                    ],
                ),
            ):
                res_non_resumed_115 = a115.execute_upload(
                    access_token="tok",
                    host_nas_dir=up_dir,
                    cloud_path="/Cloud",
                    resume_offset_bytes=0,
                    progress_callback=lambda pct, off, conf: (prog_calls_115.append((pct, off, conf)) or True),
                    upload_state_factory=None,
                    io_guard=_StubReadSessIoGuard(stale_115_sess),
                )
            self.assertTrue(res_non_resumed_115["completed"])

            valid_115_sess = {
                "sha1": hashlib.sha1(payload).hexdigest().upper(),
                "fileSize": len(payload),
                "targetCid": "10",
                "pickCode": "pk1",
                "uploadId": "up-1",
                "partBytes": 64 * 1024,
                "parts": {"1": "etag1"},
            }
            prog_resume_115: list[tuple[int, int, bool]] = []
            with (
                mock.patch.object(a115, "_resolve_folder_cid", return_value="10"),
                mock.patch.object(a115, "_list_remote_file_index", return_value={"by_name": {}, "by_fid": {}}),
                mock.patch.object(
                    a115,
                    "_request_115",
                    side_effect=CloudProviderError("network_error", "resume call failed"),
                ),
            ):
                with self.assertRaises(CloudProviderError):
                    a115.execute_upload(
                        access_token="tok",
                        host_nas_dir=up_dir,
                        cloud_path="/Cloud",
                        resume_offset_bytes=64 * 1024,
                        progress_callback=lambda pct, off, conf: (prog_resume_115.append((pct, off, conf)) or True),
                        upload_state_factory=None,
                        io_guard=_StubReadSessIoGuard(valid_115_sess),
                    )
            self.assertEqual(prog_resume_115[0][1], 64 * 1024)

            # 3b. AliyunDrive upload
            a_ali = AliyunDriveOpenTransferAdapter(
                api_base="https://127.0.0.1:9",
                timeout_sec=5.0,
                part_bytes=64 * 1024,
                map_http_error=lambda exc: CloudProviderError("network_error", str(exc)),
            )
            stale_ali_sess = {
                "driveId": "d1",
                "parentFolderId": "f1",
                "sha1": "OLD-SHA1",
                "fileSize": len(payload),
                "fileId": "fid-old",
                "uploadId": "up-old",
                "partBytes": "corrupt-not-int",
                "completedParts": [1],
            }
            with (
                mock.patch.object(a_ali, "get_default_drive_id", return_value="d1"),
                mock.patch.object(a_ali, "_resolve_folder_id", return_value="f1"),
                mock.patch.object(a_ali, "_list_remote_file_index", return_value={"by_name": {}, "by_fid": {}}),
                mock.patch.object(
                    a_ali,
                    "_post_alipan",
                    return_value={"file_id": "fid-new", "rapid_upload": True, "content_hash_name": "sha1", "content_hash": hashlib.sha1(payload).hexdigest().upper()},
                ),
            ):
                res_non_resumed_ali = a_ali.execute_upload(
                    access_token="tok",
                    host_nas_dir=up_dir,
                    cloud_path="/Cloud",
                    resume_offset_bytes=0,
                    progress_callback=lambda _pct, _off, _conf: True,
                    upload_state_factory=None,
                    io_guard=_StubReadSessIoGuard(stale_ali_sess),
                )
            self.assertTrue(res_non_resumed_ali["completed"])

            valid_ali_sess = {
                "driveId": "d1",
                "parentFolderId": "f1",
                "sha1": hashlib.sha1(payload).hexdigest().upper(),
                "fileSize": len(payload),
                "fileId": "fid-1",
                "uploadId": "up-1",
                "partBytes": 64 * 1024,
                "completedParts": [1],
            }
            prog_resume_ali: list[tuple[int, int, bool]] = []
            with (
                mock.patch.object(a_ali, "get_default_drive_id", return_value="d1"),
                mock.patch.object(a_ali, "_resolve_folder_id", return_value="f1"),
                mock.patch.object(a_ali, "_list_remote_file_index", return_value={"by_name": {}, "by_fid": {}}),
                mock.patch.object(a_ali, "_get_part_upload_url", return_value="file:///etc/passwd"),
            ):
                with self.assertRaises(CloudProviderError):
                    a_ali.execute_upload(
                        access_token="tok",
                        host_nas_dir=up_dir,
                        cloud_path="/Cloud",
                        resume_offset_bytes=64 * 1024,
                        progress_callback=lambda pct, off, conf: (prog_resume_ali.append((pct, off, conf)) or True),
                        upload_state_factory=None,
                        io_guard=_StubReadSessIoGuard(valid_ali_sess),
                    )
            self.assertEqual(prog_resume_ali[0][1], 64 * 1024)

            # 4. Pool partial cleanup refuses symlinked parent dirs pointing into bak/
            sym_parent = data_root / "SymEscape"
            try:
                sym_parent.symlink_to(bak_dir, target_is_directory=True)
                can_symlink = True
            except OSError:
                can_symlink = False
            if can_symlink:
                b2 = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=root / "cs-r2-sym-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    require_pool_ready=True,
                    start_workers=False,
                )
                try:
                    with mock.patch.object(
                        gw,
                        "verify_and_start_device_auth",
                        return_value={"qrCodeToken": "qr-sym", "qrUrl": "https://115.example/qr", "expiresInSec": 180},
                    ):
                        b2.verify_and_save_app_id("115-open-884210")
                    with mock.patch.object(
                        gw,
                        "poll_device_auth",
                        return_value={"status": "authorized", "accountId": "acct-sym", "accountName": "Sym", "accessToken": "tok-s"},
                    ):
                        b2.poll_qr_session()
                    t_sym = b2.create_task(
                        name="SymTask",
                        direction="download",
                        nas_path="/nas/pool0/u10001/data/UploadSrc",
                        cloud_path="/Cloud",
                        schedule="manual",
                    )
                    escaped_target = str(sym_parent / "keep-me.part")
                    with b2._lock:
                        b2._state["accounts"]["acct-sym"]["tasks"][0]["partialArtifacts"] = [escaped_target]
                    del_res = b2.mutate_task(
                        task_id=t_sym["id"],
                        action="delete",
                        expected_account_id="acct-sym",
                        expected_session_epoch=b2.current_epoch(),
                    )
                    self.assertTrue(del_res["ok"])
                    self.assertTrue(secret_bak.exists())
                    self.assertIn(escaped_target, b2._state["accounts"]["acct-sym"]["deferredPartialCleanup"])
                finally:
                    b2.close()

    def test_round2_batch4_cloudsync_upload_state_cleanup_and_qr_eviction(self) -> None:
        import os
        import shutil
        from unittest import mock
        from hub.services.cloudsync_service import CloudSyncBackend, RealHttpCloudProviderGateway

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "UploadSrc").mkdir(parents=True)

            # 1. save_upload_state pre-record prevents orphan .upload-session.json on persist failure,
            #    and mutate_task("delete") records failed upload-session/manifest removals into deferredPartialCleanup
            gw = RealHttpCloudProviderGateway(timeout_sec=2.0)
            blocked_paths: set[Path] = set()
            removed_paths: list[Path] = []

            def selective_remover(p: Path) -> None:
                if p in blocked_paths:
                    raise OSError("temporary EIO")
                removed_paths.append(p)
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    raise IsADirectoryError(str(p))

            now_clock = [1_860_000_000.0]
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-b4-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                wall_clock=lambda: now_clock[0],
                artifact_remover=selective_remover,
                start_workers=False,
            )
            try:
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={
                        "qrCodeToken": "qr-b4-1",
                        "qrUrl": "https://115.example/qr1",
                        "qrTime": "100",
                        "qrSign": "sig-b4-1",
                        "codeVerifier": "ver-b4-1",
                        "expiresInSec": 120,
                    },
                ):
                    backend.verify_and_save_app_id("115-open-884210")

                # Seed RealHttpCloudProviderGateway caches for qr-b4-1, then advance clock past expiresAt
                # inside the second check (after acquiring _get_qr_poll_lock)
                gw.seed_qr_session_meta("qr-b4-1", {"qrTime": "100", "qrSign": "sig-b4-1", "codeVerifier": "ver-b4-1"})
                self.assertIn("qr-b4-1", gw._pkce_verifiers)
                self.assertIn("qr-b4-1", gw._qr_115_meta)

                orig_get_qr_lock = backend._get_qr_poll_lock

                def advance_clock_on_qr_lock(token: str) -> threading.Lock:
                    now_clock[0] += 300.0
                    return orig_get_qr_lock(token)

                with mock.patch.object(backend, "_get_qr_poll_lock", side_effect=advance_clock_on_qr_lock):
                    exp_second = backend.poll_qr_session()
                self.assertEqual(exp_second["pollStatus"], "expired")
                self.assertTrue(exp_second["qrExpired"])
                self.assertEqual(backend._state["pendingQr"]["codeVerifier"], "")
                self.assertEqual(backend._state["pendingQr"]["qrSign"], "")
                disk_qr = json.loads(backend.state_file.read_text(encoding="utf-8"))["pendingQr"]
                self.assertEqual(disk_qr["codeVerifier"], "")
                self.assertEqual(disk_qr["qrSign"], "")
                self.assertNotIn("qr-b4-1", gw._pkce_verifiers)
                self.assertNotIn("qr-b4-1", gw._qr_115_meta)

                # start_qr_session replaces qr-b4-1 -> qr-b4-2, and stale epoch discards new qr-b4-stale
                gw.seed_qr_session_meta("qr-b4-1", {"qrTime": "100", "qrSign": "sig-old", "codeVerifier": "ver-old"})
                with mock.patch.object(
                    gw,
                    "verify_and_start_device_auth",
                    return_value={
                        "qrCodeToken": "qr-b4-2",
                        "qrUrl": "https://115.example/qr2",
                        "qrTime": "200",
                        "qrSign": "sig-b4-2",
                        "codeVerifier": "ver-b4-2",
                        "expiresInSec": 180,
                    },
                ):
                    backend.start_qr_session()
                self.assertNotIn("qr-b4-1", gw._pkce_verifiers)
                self.assertNotIn("qr-b4-1", gw._qr_115_meta)

                gw.seed_qr_session_meta("qr-b4-stale", {"qrTime": "201", "qrSign": "sig-st", "codeVerifier": "ver-st"})

                def start_auth_and_bump_epoch(_pid: str, _app: str) -> dict[str, Any]:
                    with backend._lock:
                        backend._state["sessionEpoch"] = int(backend._state["sessionEpoch"]) + 1
                    return {
                        "qrCodeToken": "qr-b4-stale",
                        "qrUrl": "https://115.example/qr-stale",
                        "expiresInSec": 180,
                    }

                with mock.patch.object(gw, "verify_and_start_device_auth", side_effect=start_auth_and_bump_epoch):
                    backend.start_qr_session()
                self.assertNotIn("qr-b4-stale", gw._pkce_verifiers)
                self.assertNotIn("qr-b4-stale", gw._qr_115_meta)

                # Connect account, test save_upload_state pre-record + delete cleanup + Level-2 dir artifact_remover
                with mock.patch.object(
                    gw,
                    "poll_device_auth",
                    return_value={
                        "status": "authorized",
                        "accountId": "acct-b4",
                        "accountName": "Batch4",
                        "accessToken": "tok-b4",
                    },
                ):
                    backend.poll_qr_session()

                t_up = backend.create_task(
                    name="Batch4Task",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/UploadSrc",
                    cloud_path="/CloudB4",
                    schedule="manual",
                )
                acct_dir = backend._account_work_dir("acct-b4")
                partials_dir = acct_dir / "partials"
                manifests_dir = acct_dir / "manifests"
                partials_dir.mkdir(parents=True, exist_ok=True)
                manifests_dir.mkdir(parents=True, exist_ok=True)

                captured_guard: list[Any] = []

                def capture_guard_sync(**kwargs: Any) -> dict[str, Any]:
                    captured_guard.append(kwargs["io_guard"])
                    return {"aborted": True, "offsetBytes": 0}

                with backend._lock:
                    t_ref = backend._state["accounts"]["acct-b4"]["tasks"][0]
                    epoch = int(backend._state["sessionEpoch"])
                    run_seq = int(t_ref["runSeq"]) + 1
                    t_ref["runSeq"] = run_seq
                    t_ref["status"] = "transferring"
                with mock.patch.object(gw, "execute_resumable_sync", side_effect=capture_guard_sync):
                    backend._execute_transfer_job(epoch, "acct-b4", t_up["id"], run_seq)
                guard = captured_guard[0]

                # Re-arm job liveness so guard.save_upload_state runs against BackendJobIoGuard
                with backend._lock:
                    t_ref["status"] = "transferring"
                    t_ref["runSeq"] = run_seq
                    backend._active_job = (epoch, "acct-b4", t_up["id"], run_seq)
                try:
                    with mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")):
                        with self.assertRaises(OSError):
                            guard.save_upload_state("sess-persist-fail", {"k": "v"}, upload_state_factory=None)
                    self.assertFalse((partials_dir / f"{t_up['id']}-sess-persist-fail.upload-session.json").exists())

                    with mock.patch(
                        "hub.services.cloudsync_service.atomic_write_private_bytes",
                        side_effect=OSError("atomic write fail"),
                    ):
                        with self.assertRaises(OSError):
                            guard.save_upload_state("sess-write-fail", {"k": "v"}, upload_state_factory=None)
                    self.assertNotIn(
                        str(partials_dir / f"{t_up['id']}-sess-write-fail.upload-session.json"),
                        t_ref.get("partialArtifacts") or [],
                    )
                finally:
                    with backend._lock:
                        backend._active_job = None

                # Orphan upload-session + manifest files on delete: blocked manifest goes to deferredPartialCleanup, then reclaimed
                orphan_sess = partials_dir / f"{t_up['id']}-orphan.upload-session.json"
                orphan_mf = manifests_dir / f"{t_up['id']}-1.manifest.json"
                orphan_sess.write_text("{}", encoding="utf-8")
                orphan_mf.write_text("{}", encoding="utf-8")
                blocked_paths.add(orphan_mf)

                del_res = backend.mutate_task(
                    task_id=t_up["id"],
                    action="delete",
                    expected_account_id="acct-b4",
                    expected_session_epoch=epoch,
                )
                self.assertTrue(del_res["ok"])
                self.assertFalse(orphan_sess.exists())
                self.assertTrue(orphan_mf.exists())
                self.assertIn(
                    str(orphan_mf),
                    backend._state["accounts"]["acct-b4"]["deferredPartialCleanup"],
                )

                blocked_paths.clear()
                backend.tick_scheduler()
                self.assertFalse(orphan_mf.exists())
                self.assertEqual(backend._state["accounts"]["acct-b4"]["deferredPartialCleanup"], [])

                # Level-2 logout routes directories through _remove_managed_dir -> custom artifact_remover
                nested_dir = partials_dir / "dir-for-remover"
                nested_dir.mkdir(parents=True, exist_ok=True)
                (nested_dir / "nested-part.bin").write_bytes(b"data")
                blocked_paths.add(nested_dir)
                inc_res = backend.logout_active_account(wipe_local_data=True)
                self.assertFalse(inc_res["ok"])
                self.assertEqual(inc_res["logoutFailure"], "cleanup_incomplete")
                self.assertTrue(nested_dir.exists())

                blocked_paths.clear()
                removed_paths.clear()
                # Also verify logout clears & evicts any remaining pendingQr token from gateway
                with backend._lock:
                    backend._state["pendingQr"] = {"appId": "115-open-884210", "qrCodeToken": "qr-b4-logout"}
                gw.seed_qr_session_meta("qr-b4-logout", {"qrTime": "300", "qrSign": "sig-lo", "codeVerifier": "ver-lo"})
                ok_res = backend.logout_active_account(wipe_local_data=True)
                self.assertTrue(ok_res["ok"])
                self.assertFalse(nested_dir.exists())
                self.assertIn(nested_dir, removed_paths)
                self.assertNotIn("qr-b4-logout", gw._pkce_verifiers)
                self.assertNotIn("qr-b4-logout", gw._qr_115_meta)
            finally:
                backend.close()
                # Ensure TempDir cleanup succeeds even if selective_remover raised IsADirectoryError earlier
                if (root / "cs-b4-state").exists():
                    shutil.rmtree(root / "cs-b4-state", ignore_errors=True)

    def test_pr30_review_ssrf_and_http_error_resilience(self) -> None:
        import io
        import socket
        import urllib.error
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        from hub.services.cloudsync_service import (
            CloudProviderError,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            _HttpHttpsOnlyRedirectHandler,
            _build_oss_v1_url_and_headers,
            _map_storage_http_error,
            _validate_provider_transfer_url,
        )

        # 1. _validate_provider_transfer_url & _build_oss_v1_url_and_headers block internal/SSRF URLs & DNS private results
        for bad_ssrf in (
            "http://127.0.0.1/secret",
            "http://127.0.0.1:2375/containers/json",
            "https://localhost/admin",
            "http://[::1]/meta",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/api",
            "http://172.16.0.5/api",
            "http://[::ffff:127.0.0.1]/api",
            "http://[64:ff9b:1::7f00:1]/api",
            "http://[64:ff9b:1::a9fe:a9fe]/api",
            "http://0177.0.0.1/api",
            "http://2130706433/api",
            "https://user:pass@93.184.216.34/file",
        ):
            with self.assertRaises(CloudProviderError, msg=bad_ssrf):
                _validate_provider_transfer_url(bad_ssrf, context="ssrf_check")

        with mock.patch(
            "hub.services.cloudsync_service.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.10.0.5", 443))],
        ):
            with self.assertRaises(CloudProviderError):
                _validate_provider_transfer_url("https://cdn.example.com/file.bin", context="dns_ssrf")

        with self.assertRaises(CloudProviderError):
            _build_oss_v1_url_and_headers(
                endpoint="http://169.254.169.254",
                bucket="bkt",
                object_key="obj",
                subresource="",
                method="PUT",
                access_key_id="ak",
                access_key_secret="sk",
                security_token="st",
            )
        with self.assertRaises(CloudProviderError):
            _build_oss_v1_url_and_headers(
                endpoint="https://93.184.216.34",
                bucket="evil/bucket",
                object_key="obj",
                subresource="",
                method="PUT",
                access_key_id="ak",
                access_key_secret="sk",
                security_token="st",
            )

        redir = _HttpHttpsOnlyRedirectHandler()
        with self.assertRaises(CloudProviderError):
            redir.redirect_request(
                urllib.request.Request("https://93.184.216.34/dl"),
                None,
                302,
                "Found",
                {},
                "http://169.254.169.254/latest/meta-data/",
            )

        # 2. Adapter using test loopback api_base still blocks redirects to OTHER loopback ports or internal hosts
        secret_hits: list[str] = []

        class SecretTargetHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                secret_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        class RedirectingCloudHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path.startswith("/open/ufile/files"):
                    raw = json.dumps({
                        "state": True,
                        "code": 0,
                        "count": 1,
                        "data": [{"fid": "f1", "fn": "a.bin", "fc": "1", "fs": 3, "pc": "pc1", "sha1": ""}],
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if self.path == "/cdn/redir-evil":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{secret_srv.server_address[1]}/internal-secret")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_error(404)

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length") or 0)
                if clen:
                    self.rfile.read(clen)
                if self.path == "/open/folder/get_info":
                    raw = json.dumps({"state": True, "code": 0, "data": {"file_id": "cid-1"}}).encode("utf-8")
                elif self.path == "/open/ufile/downurl":
                    raw = json.dumps({
                        "state": True,
                        "code": 0,
                        "data": {"f1": {"url": f"http://127.0.0.1:{cloud_srv.server_address[1]}/cdn/redir-evil"}},
                    }).encode("utf-8")
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        secret_srv = ThreadingHTTPServer(("127.0.0.1", 0), SecretTargetHandler)
        cloud_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectingCloudHandler)
        threading.Thread(target=secret_srv.serve_forever, daemon=True).start()
        threading.Thread(target=cloud_srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                dl_dir = root / "dl"
                part_dir = root / "part"
                dl_dir.mkdir()
                part_dir.mkdir()
                adapter = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{cloud_srv.server_address[1]}",
                    timeout_sec=3.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                with self.assertRaises(CloudProviderError) as ctx_redir:
                    adapter.execute_download(
                        access_token="tok",
                        host_nas_dir=dl_dir,
                        cloud_path="/Docs",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda r: part_dir / f"{r}.part",
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=lambda k: part_dir / f"{k}.json",
                    )
                self.assertEqual(ctx_redir.exception.reason, "provider_error")
                self.assertEqual(secret_hits, [])
        finally:
            cloud_srv.shutdown()
            cloud_srv.server_close()
            secret_srv.shutdown()
            secret_srv.server_close()

        # 3. _map_storage_http_error / _map_http_error / refresh_access_token close open HTTPError sockets AND survive closed HTTPError
        fp_open = io.BytesIO(b"<Error><Code>NoSuchUpload</Code></Error>")
        err_open = urllib.error.HTTPError("https://93.184.216.34/x", 404, "Not Found", {}, fp_open)
        mapped_open = _map_storage_http_error(err_open, allow_not_found=True)
        self.assertEqual(mapped_open.reason, "not_found")
        self.assertTrue(fp_open.closed)

        # Already-closed HTTPError must NOT raise ValueError
        mapped_closed = _map_storage_http_error(err_open, allow_not_found=True)
        self.assertEqual(mapped_closed.reason, "not_found")
        mapped_gw_closed = RealHttpCloudProviderGateway._map_http_error(err_open)
        self.assertEqual(mapped_gw_closed.reason, "network_error")

        class Refresh400Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length") or 0)
                if clen:
                    self.rfile.read(clen)
                raw = b"invalid client_id error body"
                self.send_response(400)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        ref_srv = ThreadingHTTPServer(("127.0.0.1", 0), Refresh400Handler)
        threading.Thread(target=ref_srv.serve_forever, daemon=True).start()
        try:
            gw_ref = RealHttpCloudProviderGateway(
                timeout_sec=3.0,
                api_base_overrides={"115sync": f"http://127.0.0.1:{ref_srv.server_address[1]}"},
            )
            with self.assertRaises(CloudProviderError) as ctx_ref:
                gw_ref.refresh_access_token("115sync", "app-1", "ref-1")
            self.assertEqual(ctx_ref.exception.reason, "invalid_app_id")
        finally:
            ref_srv.shutdown()
            ref_srv.server_close()

    def test_pr30_review_dns_rebinding_pinning_proxy_and_control_plane_opener(self) -> None:
        import io
        import os
        import socket
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        from hub.services.cloudsync_service import (
            AliyunDriveOpenTransferAdapter,
            CloudProviderError,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            _build_transfer_opener,
            _stream_download_with_range_and_verify,
            _urlopen_transfer,
            _validate_provider_transfer_url,
        )

        # 1. Validator -> opener DNS rebinding: 1st DNS returns public IP, 2nd returns 127.0.0.1 -> connect blocked
        connect_attempts: list[Any] = []

        class _NoConnectSocket:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def settimeout(self, _t: Any) -> None:
                pass

            def setsockopt(self, *_args: Any) -> None:
                pass

            def bind(self, _addr: Any) -> None:
                pass

            def connect(self, addr: Any) -> None:
                connect_attempts.append(addr)
                raise AssertionError(f"unexpected connect to {addr!r}")

            def close(self) -> None:
                pass

        dns_seq_rebind = iter([
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))],
            [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))],
        ])
        with (
            mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=lambda *_a, **_kw: next(dns_seq_rebind)),
            mock.patch("hub.services.cloudsync_service.socket.socket", side_effect=_NoConnectSocket),
        ):
            validated_url = _validate_provider_transfer_url("http://rebind.example/file", context="rebind")
            with self.assertRaises(CloudProviderError):
                _urlopen_transfer(urllib.request.Request(validated_url), timeout=2.0)
        self.assertEqual(connect_attempts, [])

        # 2. Single-lookup DNS pinning + Host preservation on direct transfer AND 302 redirect (no 2nd DNS lookup)
        class _FakeHttpSocket:
            def __init__(self, resp_bytes: bytes, addr_log: list[Any], sent_log: list[bytes]) -> None:
                self._resp_bytes = resp_bytes
                self._addr_log = addr_log
                self._sent_log = sent_log

            def settimeout(self, _t: Any) -> None:
                pass

            def setsockopt(self, *_args: Any) -> None:
                pass

            def bind(self, _addr: Any) -> None:
                pass

            def connect(self, addr: Any) -> None:
                self._addr_log.append(addr)

            def sendall(self, data: bytes) -> None:
                self._sent_log.append(bytes(data))

            def makefile(self, mode: str, buffering: Any = None) -> io.BytesIO:
                return io.BytesIO(self._resp_bytes) if "r" in mode else io.BytesIO()

            def close(self) -> None:
                pass

        dns_calls_by_host: list[str] = []
        sock_addrs_direct: list[Any] = []
        sent_direct: list[bytes] = []
        payload_dl = b"pinned-ok"
        resp_direct = (
            f"HTTP/1.1 200 OK\r\nContent-Length: {len(payload_dl)}\r\n\r\n".encode("ascii") + payload_dl
        )

        def _direct_dns(host: str, port: int, *_a: Any, **_kw: Any) -> list[Any]:
            dns_calls_by_host.append(host)
            if len(dns_calls_by_host) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=_direct_dns),
            mock.patch(
                "hub.services.cloudsync_service.socket.socket",
                side_effect=lambda *_a, **_kw: _FakeHttpSocket(resp_direct, sock_addrs_direct, sent_direct),
            ),
        ):
            root = Path(tmp)
            dest = root / "pinned.bin"
            part = root / "pinned.part"
            res_dl = _stream_download_with_range_and_verify(
                dl_url="http://cdn.rebind.example/file.bin",
                dl_headers={},
                save_root=root,
                rel_posix="pinned.bin",
                dest_file=dest,
                part_path=part,
                expected_size=len(payload_dl),
                expected_sha1_lower=hashlib.sha1(payload_dl).hexdigest(),
                local_start=0,
                global_cursor=0,
                total_bytes=len(payload_dl),
                timeout_sec=2.0,
                progress_callback=lambda _p, _o, _c: True,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )
            self.assertIsNone(res_dl)
            self.assertEqual(dest.read_bytes(), payload_dl)
        self.assertEqual(dns_calls_by_host, ["cdn.rebind.example"])
        self.assertEqual(sock_addrs_direct, [("93.184.216.34", 80)])
        self.assertIn(b"Host: cdn.rebind.example\r\n", b"".join(sent_direct))

        # 302 redirect pins hop2 DNS in redirect_request so opener dials 93.184.216.35 without a 2nd DNS call
        redir_dns_calls: list[str] = []
        redir_sock_addrs: list[Any] = []
        redir_sent: list[bytes] = []
        sock_queue = iter([
            b"HTTP/1.1 302 Found\r\nLocation: http://hop2.rebind.example/final\r\nContent-Length: 0\r\n\r\n",
            b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhop2",
        ])

        def _redir_dns(host: str, port: int, *_a: Any, **_kw: Any) -> list[Any]:
            redir_dns_calls.append(host)
            if host == "hop1.rebind.example" and redir_dns_calls.count(host) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            if host == "hop2.rebind.example" and redir_dns_calls.count(host) == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        with (
            mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=_redir_dns),
            mock.patch(
                "hub.services.cloudsync_service.socket.socket",
                side_effect=lambda *_a, **_kw: _FakeHttpSocket(next(sock_queue), redir_sock_addrs, redir_sent),
            ),
        ):
            with _urlopen_transfer(urllib.request.Request("http://hop1.rebind.example/start"), timeout=2.0) as r_hop:
                self.assertEqual(r_hop.read(), b"hop2")
        self.assertEqual(redir_dns_calls, ["hop1.rebind.example", "hop2.rebind.example"])
        self.assertEqual(redir_sock_addrs, [("93.184.216.34", 80), ("93.184.216.35", 80)])
        self.assertIn(b"Host: hop2.rebind.example\r\n", redir_sent[1])

        # Redirect resolving to private IP fails before any socket connect to that IP
        hop2_bad_addrs: list[Any] = []

        def _redir_bad_dns(host: str, port: int, *_a: Any, **_kw: Any) -> list[Any]:
            if host == "hop1.rebind.example":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", port))]

        with (
            mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=_redir_bad_dns),
            mock.patch(
                "hub.services.cloudsync_service.socket.socket",
                side_effect=lambda *_a, **_kw: _FakeHttpSocket(
                    b"HTTP/1.1 302 Found\r\nLocation: http://hop2.internal.example/secret\r\nContent-Length: 0\r\n\r\n",
                    hop2_bad_addrs,
                    [],
                ),
            ),
        ):
            with self.assertRaises(CloudProviderError):
                _urlopen_transfer(urllib.request.Request("http://hop1.rebind.example/start"), timeout=2.0)
        self.assertEqual(hop2_bad_addrs, [("93.184.216.34", 80)])

        # 3. Connect-time DNS OSError fails closed, HTTP_PROXY env bypass is ignored, and non-http(s) fails closed
        with (
            mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=OSError("dns failed")),
            mock.patch("hub.services.cloudsync_service.socket.socket", side_effect=_NoConnectSocket),
        ):
            with self.assertRaises(urllib.error.URLError):
                _urlopen_transfer(urllib.request.Request("http://dnsfail.example/x"), timeout=2.0)

        with self.assertRaises(CloudProviderError):
            _urlopen_transfer(urllib.request.Request("file:///etc/passwd"), timeout=2.0)

        # Monkeypatching global urllib.request.urlopen MUST NOT bypass _urlopen_transfer SSRF/scheme/pinning checks
        global_urlopen_calls: list[str] = []
        with mock.patch(
            "hub.services.cloudsync_service.urllib.request.urlopen",
            side_effect=lambda req, **_kw: global_urlopen_calls.append(req.full_url),
        ):
            with self.assertRaises(CloudProviderError):
                _urlopen_transfer(urllib.request.Request("file:///etc/passwd"), timeout=2.0)
            with self.assertRaises(CloudProviderError):
                _urlopen_transfer(urllib.request.Request("http://127.0.0.1:9/secret"), timeout=2.0)
        self.assertEqual(global_urlopen_calls, [])

        proxy_bypass_addrs: list[Any] = []
        with (
            mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:8888", "http_proxy": "http://127.0.0.1:8888"}),
            mock.patch(
                "hub.services.cloudsync_service.socket.getaddrinfo",
                return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))],
            ),
            mock.patch(
                "hub.services.cloudsync_service.socket.socket",
                side_effect=lambda *_a, **_kw: _FakeHttpSocket(
                    b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok",
                    proxy_bypass_addrs,
                    [],
                ),
            ),
        ):
            with _urlopen_transfer(
                urllib.request.Request("http://direct.example/ok"),
                timeout=2.0,
                opener=_build_transfer_opener(),
            ) as r_noproxy:
                self.assertEqual(r_noproxy.read(), b"ok")
        self.assertEqual(proxy_bypass_addrs, [("93.184.216.34", 80)])

        # 4. Control-plane 9 routes (Open115TransferAdapter, AliyunDriveOpenTransferAdapter, RealHttpCloudProviderGateway)
        #    enforce _transfer_opener redirect SSRF blocking rather than global urllib.request.urlopen
        secret_hits: list[str] = []

        class _SecretTarget(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                secret_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

            def do_POST(self) -> None:
                secret_hits.append(self.path)
                self.send_response(200)
                self.end_headers()

        secret_srv = ThreadingHTTPServer(("127.0.0.1", 0), _SecretTarget)
        threading.Thread(target=secret_srv.serve_forever, daemon=True).start()

        class _RedirectCtrl(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def _redir(self) -> None:
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{secret_srv.server_address[1]}/pwn")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                self._redir()

            def do_POST(self) -> None:
                clen = int(self.headers.get("Content-Length") or 0)
                if clen:
                    self.rfile.read(clen)
                self._redir()

        ctrl_srv = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectCtrl)
        threading.Thread(target=ctrl_srv.serve_forever, daemon=True).start()
        try:
            ctrl_base = f"http://127.0.0.1:{ctrl_srv.server_address[1]}"
            a115_ctrl = Open115TransferAdapter(
                api_base=ctrl_base,
                timeout_sec=2.0,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )
            with self.assertRaises(CloudProviderError) as ctx_a115:
                a115_ctrl._request_115("GET", "/open/user/info", "tok")
            self.assertEqual(ctx_a115.exception.reason, "provider_error")

            ali_ctrl = AliyunDriveOpenTransferAdapter(
                api_base=ctrl_base,
                timeout_sec=2.0,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )
            with self.assertRaises(CloudProviderError) as ctx_ali:
                ali_ctrl._post_alipan("/adrive/v1.0/user/getDriveInfo", "tok", {})
            self.assertEqual(ctx_ali.exception.reason, "provider_error")

            gw_ctrl = RealHttpCloudProviderGateway(
                timeout_sec=2.0,
                api_base_overrides={"115sync": ctrl_base, "115sync_qrcode": ctrl_base, "aliyundrivesync": ctrl_base},
            )
            with self.assertRaises(CloudProviderError) as ctx_gw_auth:
                gw_ctrl.verify_and_start_device_auth("115sync", "app-1")
            self.assertEqual(ctx_gw_auth.exception.reason, "provider_error")

            gw_ctrl.seed_qr_session_meta("qr-ctrl", {"qrTime": "1", "qrSign": "s", "codeVerifier": "v"})
            with self.assertRaises(CloudProviderError) as ctx_gw_poll:
                gw_ctrl.poll_device_auth("115sync", "app-1", "qr-ctrl")
            self.assertEqual(ctx_gw_poll.exception.reason, "provider_error")

            with self.assertRaises(CloudProviderError) as ctx_gw_ref:
                gw_ctrl.refresh_access_token("aliyundrivesync", "app-1", "ref-1")
            self.assertEqual(ctx_gw_ref.exception.reason, "provider_error")

            self.assertEqual(secret_hits, [])
        finally:
            ctrl_srv.shutdown()
            ctrl_srv.server_close()
            secret_srv.shutdown()
            secret_srv.server_close()

    def test_round1_audit_cloudsync_redirects_range_chunked_idna_zero_cb_and_umask(self) -> None:
        import hashlib
        import io
        import os
        import socket
        import tempfile
        import threading
        import urllib.request
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        from hub.services.cloudsync_service import (
            CloudProviderError,
            CloudSyncBackend,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            TransferIoGuard,
            _HttpHttpsOnlyRedirectHandler,
            _stream_download_with_range_and_verify,
            _validate_provider_transfer_url,
        )

        # 1. URL validator rejects backslashes & malformed IDNA, normalizes Unicode IDN host
        with self.assertRaises(CloudProviderError):
            _validate_provider_transfer_url("https://93.184.216.34\\@127.0.0.1/file", context="backslash")
        with mock.patch(
            "hub.services.cloudsync_service.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ):
            self.assertEqual(
                _validate_provider_transfer_url("https://xn--bcher-kva.example/f", context="idn"),
                "https://xn--bcher-kva.example/f",
            )

        # 2. _HttpHttpsOnlyRedirectHandler blocks https->http downgrade & strips sensitive headers cross-origin
        redir = _HttpHttpsOnlyRedirectHandler()
        with mock.patch(
            "hub.services.cloudsync_service.socket.getaddrinfo",
            return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
        ):
            with self.assertRaises(CloudProviderError) as ctx_down:
                redir.redirect_request(
                    urllib.request.Request("https://cdn1.example/a"),
                    None,
                    302,
                    "Found",
                    {},
                    "http://cdn1.example/b",
                )
            self.assertEqual(ctx_down.exception.reason, "network_error")

            cross_req = urllib.request.Request(
                "https://cdn1.example/a",
                headers={
                    "Authorization": "Bearer sec",
                    "Cookie": "sid=1",
                    "x-oss-security-token": "sts",
                    "x-oss-callback": "cb",
                    "x-oss-callback-var": "cbv",
                    "X-Safe-Keep": "ok",
                },
            )
            cross_out = redir.redirect_request(cross_req, None, 302, "Found", {}, "https://cdn2.example/b")
            assert cross_out is not None
            for sensitive_hdr in ("Authorization", "Cookie", "x-oss-security-token", "x-oss-callback", "x-oss-callback-var"):
                self.assertFalse(cross_out.has_header(sensitive_hdr))
            self.assertEqual(cross_out.get_header("X-safe-keep"), "ok")

            same_req = urllib.request.Request("https://cdn1.example/a", headers={"Authorization": "Bearer sec"})
            same_out = redir.redirect_request(same_req, None, 302, "Found", {}, "https://cdn1.example/c")
            assert same_out is not None
            self.assertEqual(same_out.get_header("Authorization"), "Bearer sec")

        # 3. _stream_download_with_range_and_verify: 206 validation, chunked timeout preservation, & 0755/0644 under umask 0077
        class _Chunked200AndBad206Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/bad-206-unsolicited":
                    self.send_response(206)
                    self.send_header("Content-Length", "3")
                    self.end_headers()
                    self.wfile.write(b"abc")
                    return
                if self.path == "/bad-206-range":
                    self.send_response(206)
                    self.send_header("Content-Range", "bytes 0-2/5")
                    self.send_header("Content-Length", "3")
                    self.end_headers()
                    self.wfile.write(b"abc")
                    return
                if self.path == "/chunked-ok":
                    self.send_response(200)
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"3\r\nabc\r\n")
                    self.wfile.flush()
                    time.sleep(0.15)
                    self.wfile.write(b"3\r\ndef\r\n0\r\n\r\n")
                    self.wfile.flush()
                    return
                self.send_error(404)

        srv_dl = ThreadingHTTPServer(("127.0.0.1", 0), _Chunked200AndBad206Handler)
        threading.Thread(target=srv_dl.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                base_dl = f"http://127.0.0.1:{srv_dl.server_address[1]}"
                allowed_dl = frozenset({("http", "127.0.0.1", int(srv_dl.server_address[1]))})
                for url_sub, lstart, exp_sz in (
                    ("/bad-206-unsolicited", 0, 3),
                    ("/bad-206-range", 2, 5),
                ):
                    with self.assertRaises(CloudProviderError) as ctx_206:
                        _stream_download_with_range_and_verify(
                            dl_url=f"{base_dl}{url_sub}",
                            dl_headers={},
                            save_root=root / "dl",
                            rel_posix="sub/f.bin",
                            dest_file=root / "dl" / "sub" / "f.bin",
                            part_path=root / "part.bin",
                            expected_size=exp_sz,
                            expected_sha1_lower="",
                            local_start=lstart,
                            global_cursor=0,
                            total_bytes=exp_sz,
                            timeout_sec=2.0,
                            progress_callback=lambda _p, _o, _c: True,
                            map_http_error=RealHttpCloudProviderGateway._map_http_error,
                            allowed_origins=allowed_dl,
                        )
                    self.assertEqual(ctx_206.exception.reason, "provider_error")

                # Chunked slow stream (>100ms pause between chunks) succeeds & creates 0755 dir / 0644 file under umask 0077
                prev_umask = os.umask(0o077) if os.name != "nt" else None
                try:
                    chunk_dest = root / "dl_chunk" / "nested" / "chunk.bin"
                    res_chunk = _stream_download_with_range_and_verify(
                        dl_url=f"{base_dl}/chunked-ok",
                        dl_headers={},
                        save_root=root / "dl_chunk",
                        rel_posix="nested/chunk.bin",
                        dest_file=chunk_dest,
                        part_path=root / "chunk.part",
                        expected_size=6,
                        expected_sha1_lower=hashlib.sha1(b"abcdef").hexdigest(),
                        local_start=0,
                        global_cursor=0,
                        total_bytes=6,
                        timeout_sec=2.0,
                        progress_callback=lambda _p, _o, _c: True,
                        map_http_error=RealHttpCloudProviderGateway._map_http_error,
                        allowed_origins=allowed_dl,
                    )
                finally:
                    if prev_umask is not None:
                        os.umask(prev_umask)
                self.assertIsNone(res_chunk)
                self.assertEqual(chunk_dest.read_bytes(), b"abcdef")
                if os.name != "nt":
                    self.assertEqual(chunk_dest.stat().st_mode & 0o777, 0o644)
                    self.assertEqual((root / "dl_chunk" / "nested").stat().st_mode & 0o777, 0o755)
        finally:
            srv_dl.shutdown()
            srv_dl.server_close()

        # 4. 0-byte 115 upload validates dict callback payload & records remoteFileId + committed_prev flush + _execute_transfer_job exception safety
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            up_src = root / "up_zero"
            up_src.mkdir()
            (up_src / "empty.txt").write_bytes(b"")
            (up_src / "prev.txt").write_bytes(b"abc")
            state_dir = root / "up_state"
            state_dir.mkdir()

            def state_factory(k: str) -> Path:
                return state_dir / f"{k}.json"

            # Pre-seed committed manifest for prev.txt without ledger completedFiles entry
            guard_seed = TransferIoGuard()
            guard_seed.save_committed_upload_manifest(
                {"prev.txt": {"size": 3, "sha1": hashlib.sha1(b"abc").hexdigest(), "parentDirId": "cid-root"}},
                cloud_path="/CloudZero",
                target_root_id="115:cid-root",
                upload_state_factory=state_factory,
            )

            class _ZeroCbHandler(BaseHTTPRequestHandler):
                cb_payload: dict[str, Any] = {"state": True, "code": 0, "data": "not-a-dict"}

                def log_message(self, *_args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    if self.path.startswith("/open/ufile/files"):
                        raw = json.dumps({
                            "state": True,
                            "code": 0,
                            "count": 1,
                            "data": [{
                                "fid": "fid-prev",
                                "fn": "prev.txt",
                                "fc": "1",
                                "fs": 3,
                                "pc": "pc-prev",
                                "sha1": hashlib.sha1(b"abc").hexdigest().upper(),
                            }],
                        }).encode("utf-8")
                    elif self.path.startswith("/open/upload/get_token"):
                        raw = json.dumps({
                            "state": True,
                            "code": 0,
                            "data": {
                                "endpoint": f"http://127.0.0.1:{srv_115.server_address[1]}",
                                "AccessKeyId": "ak",
                                "AccessKeySecret": "sk",
                                "SecurityToken": "st",
                            },
                        }).encode("utf-8")
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:
                    clen = int(self.headers.get("Content-Length") or 0)
                    if clen:
                        self.rfile.read(clen)
                    if self.path == "/open/folder/get_info":
                        raw = json.dumps({"state": True, "code": 0, "data": {"file_id": "cid-root"}}).encode("utf-8")
                    elif self.path == "/open/upload/init":
                        raw = json.dumps({
                            "state": True,
                            "code": 0,
                            "data": {
                                "status": 1,
                                "pick_code": "pk0",
                                "bucket": "bkt",
                                "object": "obj0",
                                "callback": {"callback": "{}", "callback_var": "{}"},
                            },
                        }).encode("utf-8")
                    else:
                        self.send_error(404)
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_PUT(self) -> None:
                    clen = int(self.headers.get("Content-Length") or 0)
                    if clen:
                        self.rfile.read(clen)
                    raw = json.dumps(self.cb_payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv_115 = ThreadingHTTPServer(("127.0.0.1", 0), _ZeroCbHandler)
            threading.Thread(target=srv_115.serve_forever, daemon=True).start()
            try:
                adapter_115 = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{srv_115.server_address[1]}",
                    timeout_sec=2.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                with self.assertRaises(CloudProviderError) as ctx_bad_cb:
                    adapter_115.execute_upload(
                        access_token="tok",
                        host_nas_dir=up_src,
                        cloud_path="/CloudZero",
                        resume_offset_bytes=0,
                        progress_callback=lambda _p, _o, _c: True,
                        upload_state_factory=state_factory,
                    )
                self.assertEqual(ctx_bad_cb.exception.reason, "provider_error")
                # Even though 0-byte upload failed, committed_prev was flushed to transfer ledger
                flushed_ledger = TransferIoGuard().read_transfer_ledger(upload_state_factory=state_factory)
                self.assertIn("prev.txt", flushed_ledger["completedFiles"])

                _ZeroCbHandler.cb_payload = {"state": True, "code": 0, "data": {"file_id": "fid-zero-99"}}
                res_zero = adapter_115.execute_upload(
                    access_token="tok",
                    host_nas_dir=up_src,
                    cloud_path="/CloudZero",
                    resume_offset_bytes=0,
                    progress_callback=lambda _p, _o, _c: True,
                    upload_state_factory=state_factory,
                )
                self.assertTrue(res_zero.get("completed"))
                committed_after = guard_seed.read_committed_upload_manifest(
                    cloud_path="/CloudZero",
                    target_root_id="115:cid-root",
                    upload_state_factory=state_factory,
                )
                self.assertEqual(committed_after["empty.txt"]["remoteFileId"], "fid-zero-99")
            finally:
                srv_115.shutdown()
                srv_115.server_close()

            # _execute_transfer_job catches unexpected RuntimeError -> pauses task & clears _active_job
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "Src").mkdir(parents=True)
            gw_ex = RealHttpCloudProviderGateway(timeout_sec=2.0)
            b_ex = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-ex-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw_ex,
                start_workers=False,
            )
            try:
                b_ex._state["appId"] = "115-open-884210"
                b_ex._state["accounts"]["acct-ex"] = {
                    "accountId": "acct-ex",
                    "accountName": "ExAcct",
                    "accessToken": "tok-ex",
                    "tasks": [],
                    "checkpoints": {},
                    "deferredPartialCleanup": [],
                }
                b_ex._state["activeAccountId"] = "acct-ex"
                b_ex._state["phase"] = "connected"
                t_ex = b_ex.create_task(
                    name="ErrSafe",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/Src",
                    cloud_path="/ErrSafe",
                    schedule="manual",
                )
                with b_ex._lock:
                    t_obj = b_ex._state["accounts"]["acct-ex"]["tasks"][0]
                    t_obj["status"] = "transferring"
                    t_obj["runSeq"] = 1
                    epoch_ex = int(b_ex._state["sessionEpoch"])
                    b_ex._active_job = (epoch_ex, "acct-ex", t_ex["id"], 1)
                with mock.patch.object(gw_ex, "execute_resumable_sync", side_effect=RuntimeError("unexpected crash")):
                    b_ex._execute_transfer_job(epoch_ex, "acct-ex", t_ex["id"], 1)
                self.assertIsNone(b_ex._active_job)
                self.assertEqual(t_obj["status"], "paused")
                self.assertIn("RuntimeError", t_obj["lastRunText"])
            finally:
                b_ex.close()

    def test_round2_audit_idn_pinning_cleanup_health_115_folder_and_data_root_rollback(self) -> None:
        import socket
        from unittest import mock
        from hub.services.cloudsync_service import (
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            _connect_pinned_transfer_socket,
        )

        # 1. Unicode IDN connect matches Punycode-normalized pinned_addrs without re-querying DNS
        fake_sock = mock.MagicMock()
        with (
            mock.patch("socket.getaddrinfo", side_effect=AssertionError("must not re-query DNS for pinned IDN")),
            mock.patch("socket.socket", return_value=fake_sock),
        ):
            res_sock = _connect_pinned_transfer_socket(
                ("bücher.example", 443),
                2.0,
                scheme="https",
                allowed_origins=frozenset(),
                pinned_addrs=(("https", "xn--bcher-kva.example", 443), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]),
            )
            self.assertIs(res_sock, fake_sock)
            fake_sock.connect.assert_called_once_with(("93.184.216.34", 443))

        # 2. Open115TransferAdapter._resolve_folder_cid rejects regular-file category ("1")
        adapter_115 = Open115TransferAdapter(
            api_base="https://proapi.115.com",
            timeout_sec=2.0,
            part_bytes=65536,
            map_http_error=RealHttpCloudProviderGateway._map_http_error,
        )
        with mock.patch.object(
            adapter_115,
            "_request_115",
            return_value=(200, {"file_id": "fid-file-1", "file_category": "1"}),
        ):
            for ensure_flag in (False, True):
                with self.assertRaises(CloudProviderError) as ctx_not_dir:
                    adapter_115._resolve_folder_cid("tok", "/NotAFolder", ensure_create=ensure_flag)
                self.assertEqual(ctx_not_dir.exception.reason, "provider_error")

        # 3. check_connection_health skips probe & preserves state during cleanupIncomplete freeze
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            pool_mount.mkdir()
            gw = RealHttpCloudProviderGateway(timeout_sec=2.0)
            b = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-r2-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                b._state["savedAppId"] = "115-open-884210"
                b._state["activeAccountId"] = "acct-r2"
                b._state["accounts"]["acct-r2"] = {
                    "accountId": "acct-r2",
                    "accountName": "CleanupAcct",
                    "accessToken": "tok-r2",
                    "refreshToken": "ref-r2",
                    "schedulerFrozen": True,
                    "cleanupPendingArtifacts": ["/tmp/pending.part"],
                    "tasks": [],
                    "checkpoints": {},
                    "deferredPartialCleanup": [],
                }
                with mock.patch.object(gw, "probe_account_health", side_effect=AssertionError("must not probe frozen cleanup")):
                    st_health = b.check_connection_health()
                self.assertIsNone(st_health["exceptionType"])
                self.assertTrue(st_health["cleanupIncomplete"])

                # 4. Download create_task rollback stops at data_root, never removing <owner>/data or <owner>
                b._state["accounts"]["acct-r2"]["schedulerFrozen"] = False
                b._state["accounts"]["acct-r2"]["cleanupPendingArtifacts"] = []
                with mock.patch.object(b, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        b.create_task(
                            name="RollbackLeafOnly",
                            direction="download",
                            nas_path="/nas/pool0/u10001/data/OnlyThisSubdir",
                            cloud_path="/CloudLeaf",
                            schedule="manual",
                        )
                self.assertTrue((pool_mount / "u10001" / "data").is_dir())
                self.assertFalse((pool_mount / "u10001" / "data" / "OnlyThisSubdir").exists())
            finally:
                b.close()

    def test_round4_audit_cloudsync_dangling_symlinks_framing_and_sigterm(self) -> None:
        import http.client
        import os
        import signal
        import socket
        import urllib.request
        from hub.services import cloudsync_service as cs_mod
        from hub.services.cloudsync_service import CloudSyncBackend, CloudSyncHTTPServer, TransferIoGuard

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            # 1. Dangling symlink at upload-session & manifest MUST fail closed rather than returning None
            partials_dir = root / "partials"
            manifests_dir = partials_dir / ".committed_manifests"
            partials_dir.mkdir(parents=True)
            manifests_dir.mkdir(parents=True)
            sym_sess = partials_dir / "s1.upload-session.json"
            sym_mf = manifests_dir / "m1.manifest.json"
            try:
                sym_sess.symlink_to(root / "missing-sess.json")
                sym_mf.symlink_to(root / "missing-mf.json")
                can_sym = True
            except OSError:
                can_sym = False
            if can_sym:
                guard = TransferIoGuard()
                with self.assertRaises(SecurityBoundaryError):
                    guard.read_upload_state("s1", upload_state_factory=lambda k: partials_dir / f"{k}.upload-session.json")
                with self.assertRaises(SecurityBoundaryError):
                    guard._read_manifest_doc("m1", upload_state_factory=lambda _k: partials_dir / "probe.json")

            # 2. TE+CL rejected on _read_optional_empty_json_object & /api/auth/logout
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-r4-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                start_workers=False,
            )
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            try:
                srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, user_id="u10001", dev=True)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    port = srv.server_address[1]
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/plugin/u10001/115sync/index.html", timeout=5) as ri:
                        csrf, sess = ri.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
                    for path in ("/plugin/u10001/115sync/api/auth/qr/start", "/plugin/u10001/115sync/api/auth/logout"):
                        with socket.create_connection(("127.0.0.1", port), timeout=5) as s_te:
                            s_te.sendall(
                                (
                                    f"POST {path} HTTP/1.1\r\n"
                                    f"Host: 127.0.0.1:{port}\r\n"
                                    f"X-115sync-Session: {sess}\r\n"
                                    f"X-CSRF-Token: {csrf}\r\n"
                                    f"Transfer-Encoding: chunked\r\nContent-Length: 2\r\n\r\n{{}}"
                                ).encode("ascii")
                            )
                            r_te = http.client.HTTPResponse(s_te)
                            r_te.begin()
                            self.assertEqual(r_te.status, 400)
                            self.assertEqual(json.loads(r_te.read().decode("utf-8"))["errorCode"], "INVALID_CONTENT_LENGTH")
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                backend.close()

            if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():
                t_sig = threading.Timer(0.2, lambda: signal.raise_signal(signal.SIGTERM))
                t_sig.start()
                try:
                    rc = cs_mod.run_cloudsync_cli(
                        "115sync",
                        19306,
                        "",
                        [
                            "--host", "127.0.0.1", "--port", "0", "--unix-socket", "",
                            "--dev", "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "cs-sig-st"), "--pool-mount", str(pool_mount),
                        ],
                    )
                finally:
                    t_sig.cancel()
                self.assertEqual(rc, 0)


    def test_gemini_r1_dir_io_fencing_pre_gateway_abort_and_delete_persist_rollback(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "SyncA").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "SyncB").mkdir(parents=True)

            # 1) Fencing while worker is inside sandbox.ensure_host_dir blocks quiescence & skips gateway call
            gw1 = StubCloudGateway()
            gateway_calls: list[str] = []

            def record_sync(**kwargs: Any) -> dict[str, Any]:
                gateway_calls.append(str(kwargs["access_token"]))
                return {"aborted": False, "completedBytes": 0, "remoteConfirmed": True}

            gw1.execute_resumable_sync = record_sync  # type: ignore[method-assign]
            b1 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "st1",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw1,
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            entered_dir = threading.Event()
            release_dir = threading.Event()
            orig_ensure = b1.sandbox.ensure_host_dir

            def gated_ensure(nas_path: str) -> tuple[str, Path]:
                entered_dir.set()
                release_dir.wait(timeout=3.0)
                return orig_ensure(nas_path)

            try:
                b1.verify_and_save_app_id("115-open-884210")
                gw1.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-dir-fence",
                    "accountName": "目录围栏账号",
                    "accessToken": "tok-old-1",
                }
                b1.poll_qr_session()
                task1 = b1.create_task(
                    name="目录准备围栏测试",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncA",
                    cloud_path="/Cloud/A",
                    schedule="manual",
                )
                b1.sandbox.ensure_host_dir = gated_ensure  # type: ignore[method-assign]
                b1.mutate_task(task_id=task1["id"], action="run_now")
                self.assertTrue(entered_dir.wait(timeout=3.0))

                logout_done = threading.Event()
                logout_res: list[dict[str, Any]] = []

                def do_logout() -> None:
                    logout_res.append(b1.logout_active_account(wipe_local_data=False))
                    logout_done.set()

                t_lo = threading.Thread(target=do_logout)
                t_lo.start()
                # Logout must wait for ensure_host_dir IO handle to release
                self.assertFalse(logout_done.wait(timeout=0.12))
                release_dir.set()
                t_lo.join(timeout=3.0)
                self.assertTrue(logout_done.is_set())
                self.assertIsNone(logout_res[0]["activeAccount"])
                time.sleep(0.05)
                # Stale worker MUST abort before invoking gateway.execute_resumable_sync
                self.assertEqual(gateway_calls, [])
            finally:
                release_dir.set()
                b1.close()

            # 2) Adapters abort immediately before making any HTTP call when guard.is_live() is False
            from hub.services.cloudsync_service import (
                AliyunDriveOpenTransferAdapter,
                Open115TransferAdapter,
                TransferIoGuard,
            )

            class DeadGuard(TransferIoGuard):
                def is_live(self) -> bool:
                    return False

            def forbid_http(*_args: Any, **_kwargs: Any) -> Any:
                raise AssertionError("HTTP must not be called when io_guard.is_live() is False")

            a115 = Open115TransferAdapter(
                api_base="http://127.0.0.1:1",
                timeout_sec=1.0,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )
            aali = AliyunDriveOpenTransferAdapter(
                api_base="http://127.0.0.1:1",
                timeout_sec=1.0,
                part_bytes=65536,
                map_http_error=RealHttpCloudProviderGateway._map_http_error,
            )
            with mock.patch("hub.services.cloudsync_service._urlopen_transfer", side_effect=forbid_http):
                r1 = a115.execute_upload(
                    access_token="tok",
                    host_nas_dir=pool_mount / "u10001" / "data" / "SyncA",
                    cloud_path="/Cloud/A",
                    resume_offset_bytes=123,
                    progress_callback=lambda *_: True,
                    upload_state_factory=None,
                    io_guard=DeadGuard(),
                )
                r2 = a115.execute_download(
                    access_token="tok",
                    host_nas_dir=pool_mount / "u10001" / "data" / "SyncA",
                    cloud_path="/Cloud/A",
                    resume_offset_bytes=123,
                    partial_file_factory=lambda rel: root / rel,
                    progress_callback=lambda *_: True,
                    upload_state_factory=None,
                    io_guard=DeadGuard(),
                )
                r3 = aali.execute_upload(
                    access_token="tok",
                    host_nas_dir=pool_mount / "u10001" / "data" / "SyncA",
                    cloud_path="/Cloud/A",
                    resume_offset_bytes=456,
                    progress_callback=lambda *_: True,
                    upload_state_factory=None,
                    io_guard=DeadGuard(),
                )
                r4 = aali.execute_download(
                    access_token="tok",
                    host_nas_dir=pool_mount / "u10001" / "data" / "SyncA",
                    cloud_path="/Cloud/A",
                    resume_offset_bytes=456,
                    partial_file_factory=lambda rel: root / rel,
                    progress_callback=lambda *_: True,
                    upload_state_factory=None,
                    io_guard=DeadGuard(),
                )
                self.assertTrue(all(r.get("aborted") is True for r in (r1, r2, r3, r4)))

            # 3) mutate_task(delete) persist failure restores task status/runSeq/queue without disturbing unrelated active task
            gw2 = StubCloudGateway()
            task_a_live = threading.Event()
            release_a = threading.Event()
            task_a_stayed_live = [False]

            def sync_hold_a(**kwargs: Any) -> dict[str, Any]:
                if kwargs["cloud_path"] == "/Cloud/A":
                    task_a_live.set()
                    release_a.wait(timeout=3.0)
                    task_a_stayed_live[0] = kwargs["io_guard"].is_live()
                return {"aborted": False, "completedBytes": 0, "remoteConfirmed": True}

            gw2.execute_resumable_sync = sync_hold_a  # type: ignore[method-assign]
            b2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "st2",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw2,
                start_workers=True,
                scheduler_poll_sec=60.0,
            )
            try:
                b2.verify_and_save_app_id("115-open-884210")
                gw2.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-del-rb",
                    "accountName": "删除回滚账号",
                    "accessToken": "tok-del-1",
                }
                b2.poll_qr_session()
                ta = b2.create_task(
                    name="在途任务A",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncA",
                    cloud_path="/Cloud/A",
                    schedule="manual",
                )
                tb = b2.create_task(
                    name="排队任务B",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncB",
                    cloud_path="/Cloud/B",
                    schedule="manual",
                )
                b2.mutate_task(task_id=ta["id"], action="run_now")
                self.assertTrue(task_a_live.wait(timeout=3.0))
                b2.mutate_task(task_id=tb["id"], action="run_now")
                with b2._lock:
                    ta_seq_before = next(
                        int(t["runSeq"]) for t in b2._state["accounts"]["115-del-rb"]["tasks"] if t["id"] == ta["id"]
                    )
                    tb_seq_before = next(
                        int(t["runSeq"]) for t in b2._state["accounts"]["115-del-rb"]["tasks"] if t["id"] == tb["id"]
                    )
                with mock.patch.object(b2, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        b2.mutate_task(task_id=tb["id"], action="delete")

                # Task B must be restored to transferring + original runSeq + present in _job_queue; Task A untouched!
                with b2._lock:
                    ta_after = next(t for t in b2._state["accounts"]["115-del-rb"]["tasks"] if t["id"] == ta["id"])
                    tb_after = next(t for t in b2._state["accounts"]["115-del-rb"]["tasks"] if t["id"] == tb["id"])
                    self.assertEqual(int(ta_after["runSeq"]), ta_seq_before)
                    self.assertEqual(tb_after["status"], "transferring")
                    self.assertEqual(int(tb_after["runSeq"]), tb_seq_before)
                    self.assertTrue(any(j[2] == tb["id"] for j in b2._job_queue))
                    self.assertFalse(any(j[2] == ta["id"] for j in b2._job_queue))
                release_a.set()
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not task_a_stayed_live[0]:
                    time.sleep(0.02)
                self.assertTrue(task_a_stayed_live[0], "unrelated active task A must stay live after task B delete rollback")
            finally:
                release_a.set()
                b2.close()

    def test_delete_rollback_restores_only_deleted_task_without_requeueing_popped_sibling(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "SyncB").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "SyncC").mkdir(parents=True)
            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "st",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
                scheduler_poll_sec=60.0,
            )
            try:
                backend.verify_and_save_app_id("115-open-884210")
                gw.next_poll_result = {
                    "status": "authorized",
                    "accountId": "115-del-min",
                    "accountName": "最小队列回滚账号",
                    "accessToken": "tok-min-1",
                }
                backend.poll_qr_session()
                tb = backend.create_task(
                    name="待删任务B",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncB",
                    cloud_path="/Cloud/B",
                    schedule="manual",
                )
                tc = backend.create_task(
                    name="兄弟任务C",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/SyncC",
                    cloud_path="/Cloud/C",
                    schedule="manual",
                )
                backend.mutate_task(task_id=tb["id"], action="run_now")
                backend.mutate_task(task_id=tc["id"], action="run_now")

                def _simulate_worker_pop_c_during_wait(account_id: str, target_task_id: str, timeout_sec: float = 4.0) -> bool:
                    # Worker holds _lock while waiting is released, pops C, and starts executing it
                    backend._job_queue = [j for j in backend._job_queue if j[2] != tc["id"]]
                    return True

                with (
                    mock.patch.object(
                        backend,
                        "_wait_for_task_io_quiescence_locked",
                        side_effect=_simulate_worker_pop_c_during_wait,
                    ),
                    mock.patch.object(backend, "_persist_locked", side_effect=OSError("disk full")),
                ):
                    with self.assertRaises(OSError):
                        backend.mutate_task(task_id=tb["id"], action="delete")

                with backend._lock:
                    self.assertTrue(any(j[2] == tb["id"] for j in backend._job_queue))
                    self.assertFalse(any(j[2] == tc["id"] for j in backend._job_queue))
            finally:
                backend.close()


    def test_115_list_children_rejects_premature_empty_page_and_preserves_download_ledger(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hub.services.cloudsync_service import (
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            TransferIoGuard,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest_dir = root / "nas_dest"
            dest_dir.mkdir(parents=True, exist_ok=True)
            ledger_dir = root / "ledgers"
            ledger_dir.mkdir(parents=True, exist_ok=True)
            state_box: dict[str, Any] = {"mode": "custom_count", "count": 2}

            class Fake115Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: object) -> None:
                    return

                def _json(self, payload: dict[str, object]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    if length > 0:
                        self.rfile.read(length)
                    if self.path.startswith("/open/folder/get_info"):
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "data": {"file_id": "dir-backup", "file_name": "BackupRoot"},
                            }
                        )
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    cid = qs.get("cid", ["0"])[0]
                    offset = int(qs.get("offset", ["0"])[0])
                    if parsed.path != "/open/ufile/files":
                        self.send_response(404)
                        self.end_headers()
                        return
                    if cid == "0":
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "count": 1,
                                "data": [{"fn": "BackupRoot", "fc": "0", "fid": "dir-backup"}],
                            }
                        )
                        return
                    if state_box["mode"] == "custom_count":
                        self._json({"state": True, "code": 0, "count": state_box["count"], "data": []})
                    elif state_box["mode"] == "truncated_second_page":
                        if offset == 0:
                            self._json(
                                {
                                    "state": True,
                                    "code": 0,
                                    "count": 3,
                                    "data": [
                                        {"fn": "a.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 10},
                                        {"fn": "b.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 10},
                                    ],
                                }
                            )
                        else:
                            self._json({"state": True, "code": 0, "count": 3, "data": []})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Fake115Handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                adapter = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{port}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                factory = lambda k: ledger_dir / f"{k}.json"
                guard = TransferIoGuard()
                expected_completed = {"keep.txt": {"size": 4, "sha1": "a" * 40}}
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "download", "completedFiles": expected_completed},
                        upload_state_factory=factory,
                    )
                )
                self.assertEqual(
                    guard.read_transfer_ledger(upload_state_factory=factory).get("completedFiles"),
                    expected_completed,
                )

                # Invalid or contradictory counts with empty data MUST fail closed and keep production ledger + shards
                for bad_count in (2, None, "", "   ", 0.5, "0.5", -1, True):
                    callbacks: list[tuple[int, int, bool]] = []
                    state_box["mode"] = "custom_count"
                    state_box["count"] = bad_count
                    with self.assertRaises(CloudProviderError) as ctx:
                        adapter.execute_download(
                            access_token="tok-115",
                            host_nas_dir=dest_dir,
                            cloud_path="/BackupRoot",
                            resume_offset_bytes=0,
                            progress_callback=lambda p, b, c: callbacks.append((p, b, c)) or True,
                            upload_state_factory=factory,
                            partial_file_factory=lambda k: root / f"{k}.part",
                            io_guard=guard,
                        )
                    self.assertEqual(ctx.exception.reason, "provider_error", f"bad_count={bad_count!r}")
                    self.assertEqual(callbacks, [], f"bad_count={bad_count!r}")
                    self.assertEqual(
                        guard.read_transfer_ledger(upload_state_factory=factory).get("completedFiles"),
                        expected_completed,
                        f"Production transfer ledger must stay intact for bad_count={bad_count!r}",
                    )

                # Multi-page truncation must also fail closed
                state_box["mode"] = "truncated_second_page"
                with self.assertRaises(CloudProviderError) as ctx2:
                    adapter._list_children("tok-115", "dir-backup")
                self.assertEqual(ctx2.exception.reason, "provider_error")

                # Confirmed empty directory (count=0 or "0", data=[]) completes and clears production ledger
                for zero_count in (0, "0"):
                    self.assertTrue(
                        guard.save_transfer_ledger(
                            {"direction": "download", "completedFiles": expected_completed},
                            upload_state_factory=factory,
                        )
                    )
                    callbacks_ok: list[tuple[int, int, bool]] = []
                    state_box["mode"] = "custom_count"
                    state_box["count"] = zero_count
                    res = adapter.execute_download(
                        access_token="tok-115",
                        host_nas_dir=dest_dir,
                        cloud_path="/BackupRoot",
                        resume_offset_bytes=0,
                        progress_callback=lambda p, b, c: callbacks_ok.append((p, b, c)) or True,
                        upload_state_factory=factory,
                        partial_file_factory=lambda k: root / f"{k}.part",
                        io_guard=guard,
                    )
                    self.assertEqual(res, {"completed": True, "transferredBytes": 0})
                    self.assertEqual(callbacks_ok, [(100, 0, True)])
                    self.assertEqual(guard.read_transfer_ledger(upload_state_factory=factory), {})
            finally:
                srv.shutdown()
                srv.server_close()


    def test_download_walk_rejects_missing_or_unknown_entry_types_and_preserves_ledger(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from hub.services.cloudsync_service import (
            AliyunDriveOpenTransferAdapter,
            Open115TransferAdapter,
            RealHttpCloudProviderGateway,
            TransferIoGuard,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dest_dir = root / "nas_dest"
            dest_dir.mkdir(parents=True, exist_ok=True)
            ledger_dir = root / "ledgers"
            ledger_dir.mkdir(parents=True, exist_ok=True)
            state_box: dict[str, Any] = {"items_115": [], "items_ali": []}

            class FakeCloudHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: object) -> None:
                    return

                def _json(self, payload: dict[str, object]) -> None:
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw_body = self.rfile.read(length) if length > 0 else b""
                    if self.path.startswith("/open/folder/get_info"):
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "data": {"file_id": "dir-backup", "file_name": "BackupRoot"},
                            }
                        )
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        self._json({"default_drive_id": "drv-1"})
                        return
                    if self.path == "/adrive/v1.0/openFile/get_by_path":
                        self._json({"file_id": "ali-root", "type": "folder"})
                        return
                    if self.path == "/adrive/v1.0/openFile/list":
                        body = json.loads(raw_body.decode("utf-8") or "{}")
                        if body.get("parent_file_id") == "ali-root":
                            self._json({"items": state_box["items_ali"], "next_marker": ""})
                            return
                        self._json({"items": [], "next_marker": ""})
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    cid = qs.get("cid", ["0"])[0]
                    if parsed.path != "/open/ufile/files":
                        self.send_response(404)
                        self.end_headers()
                        return
                    if cid == "0":
                        self._json(
                            {
                                "state": True,
                                "code": 0,
                                "count": 1,
                                "data": [{"fn": "BackupRoot", "fc": "0", "fid": "dir-backup"}],
                            }
                        )
                        return
                    items = state_box["items_115"]
                    self._json({"state": True, "code": 0, "count": len(items), "data": items})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCloudHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                adapter_115 = Open115TransferAdapter(
                    api_base=f"http://127.0.0.1:{port}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                adapter_ali = AliyunDriveOpenTransferAdapter(
                    api_base=f"http://127.0.0.1:{port}",
                    timeout_sec=4.0,
                    part_bytes=65536,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                )
                factory = lambda k: ledger_dir / f"{k}.json"
                guard = TransferIoGuard()
                expected_completed = {"keep.txt": {"size": 4, "sha1": "a" * 40}}
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "download", "completedFiles": expected_completed},
                        upload_state_factory=factory,
                    )
                )

                # 115 cases: omitted fc, None fc, empty fc, unknown fc, boolean fc
                bad_115_items: list[dict[str, Any]] = [
                    {"fn": "doc.txt", "fid": "f1", "pc": "pc1", "fs": 10},
                    {"fn": "doc.txt", "fc": None, "fid": "f1", "pc": "pc1", "fs": 10},
                    {"fn": "doc.txt", "fc": "", "fid": "f1", "pc": "pc1", "fs": 10},
                    {"fn": "doc.txt", "fc": "2", "fid": "f1", "pc": "pc1", "fs": 10},
                    {"fn": "doc.txt", "fc": True, "fid": "f1", "pc": "pc1", "fs": 10},
                ]
                for bad_item in bad_115_items:
                    callbacks: list[tuple[int, int, bool]] = []
                    state_box["items_115"] = [bad_item]
                    with self.assertRaises(CloudProviderError) as ctx:
                        adapter_115.execute_download(
                            access_token="tok-115",
                            host_nas_dir=dest_dir,
                            cloud_path="/BackupRoot",
                            resume_offset_bytes=0,
                            progress_callback=lambda p, b, c: callbacks.append((p, b, c)) or True,
                            upload_state_factory=factory,
                            partial_file_factory=lambda k: root / f"{k}.part",
                            io_guard=guard,
                        )
                    self.assertEqual(ctx.exception.reason, "provider_error")
                    self.assertEqual(callbacks, [])
                    self.assertEqual(list(dest_dir.iterdir()), [])
                    self.assertEqual(
                        guard.read_transfer_ledger(upload_state_factory=factory).get("completedFiles"),
                        expected_completed,
                    )

                # AliyunDrive cases: omitted type, None type, unknown type, non-dict item
                bad_ali_items: list[Any] = [
                    {"name": "doc.txt", "file_id": "a1", "size": 10},
                    {"name": "doc.txt", "file_id": "a1", "type": None, "size": 10},
                    {"name": "doc.txt", "file_id": "a1", "type": "symlink", "size": 10},
                    "not-a-dict-entry",
                ]
                for bad_item in bad_ali_items:
                    callbacks = []
                    state_box["items_ali"] = [bad_item]
                    with self.assertRaises(CloudProviderError) as ctx:
                        adapter_ali.execute_download(
                            access_token="tok-ali",
                            host_nas_dir=dest_dir,
                            cloud_path="/BackupRoot",
                            resume_offset_bytes=0,
                            progress_callback=lambda p, b, c: callbacks.append((p, b, c)) or True,
                            upload_state_factory=factory,
                            partial_file_factory=lambda k: root / f"{k}.part",
                            io_guard=guard,
                        )
                    self.assertEqual(ctx.exception.reason, "provider_error")
                    self.assertEqual(callbacks, [])
                    self.assertEqual(list(dest_dir.iterdir()), [])
                    self.assertEqual(
                        guard.read_transfer_ledger(upload_state_factory=factory).get("completedFiles"),
                        expected_completed,
                    )
            finally:
                srv.shutdown()
                srv.server_close()

def _run_capture(fn: Any, err_box: list[Exception]) -> None:
    try:
        fn()
    except Exception as exc:
        err_box.append(exc)


if __name__ == "__main__":
    unittest.main()
