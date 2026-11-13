"""Acceptance verification for first-party 115sync and aliyundrivesync backends (docs/HANDOFF.md)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from hub.security import SecurityBoundaryError
from hub.services.cloudsync_service import (
    CloudProviderError,
    CloudSyncBackend,
    CloudSyncHTTPServer,
    RealHttpCloudProviderGateway,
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
            gw = StubCloudGateway()
            fail_pause = False

            def pause_hook(_acct_id: str) -> None:
                if fail_pause:
                    raise OSError("disk checkpoint write failed")

            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=root / "nas" / "pool0",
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

            task = backend.create_task(
                name="相册备份",
                direction="upload",
                nas_path="/MiShare/Photos",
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

            # --- Account A logs in, completes 1 task and starts 1 partial transfer in /MiShare/Photos ---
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

            shared_photos_host = pool_mount / "u10001" / "MiShare" / "Photos"
            task_a_done = backend.create_task(
                name="A已完成相册",
                direction="upload",
                nas_path="/MiShare/Photos",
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
                nas_path="/MiShare/Photos",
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

            # --- Account B logs in (even with the SAME nickname & SAME shared /MiShare/Photos directory!) ---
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
                nas_path="/MiShare/Photos",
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
            self.assertTrue(any(p["path"] == "/MiShare/Photos" for p in res_incomplete["completedPaths"]))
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
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "http-state",
                pool_mount=root / "nas" / "pool0",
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
                bad_task_req = urllib.request.Request(
                    f"{base}/api/tasks",
                    data=json.dumps(
                        {
                            "name": "越权同步",
                            "direction": "upload",
                            "nasPath": "/etc",
                            "cloudPath": "/Leak",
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

    def test_real_resumable_transfer_worker_and_periodic_scheduler_with_http_gateway(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            uploaded_chunks: dict[tuple[str, str], bytearray] = {}
            committed_uploads: list[dict[str, Any]] = []
            download_payload = b"A" * 65536 + b"B" * 40000  # 105,536 bytes (2 chunks)
            download_sha = hashlib.sha256(download_payload).hexdigest()
            range_headers_seen: list[str] = []
            fail_download_after_first_chunk = [True]

            class FakeCloudApiHandler(BaseHTTPRequestHandler):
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
                    if parsed.path == "/open/user/info":
                        self._send_json_bytes(
                            200,
                            {"state": True, "code": 0, "message": "", "data": {"user_id": "115-real-owner"}},
                        )
                        return
                    if parsed.path == "/open/ufile/files":
                        self._send_json_bytes(
                            200,
                            {
                                "state": True,
                                "code": 0,
                                "count": 1,
                                "data": [
                                    {
                                        "name": "remote-archive.bin",
                                        "size": len(download_payload),
                                        "sha256": download_sha,
                                    }
                                ],
                            },
                        )
                        return
                    if parsed.path == "/open/ufile/download":
                        rng = self.headers.get("Range", "")
                        range_headers_seen.append(rng)
                        if rng.startswith("bytes="):
                            start_idx = int(rng.split("=", 1)[1].split("-", 1)[0])
                            slice_bytes = download_payload[start_idx:]
                            self.send_response(206)
                            self.send_header("Content-Length", str(len(slice_bytes)))
                            self.end_headers()
                            self.wfile.write(slice_bytes)
                            return
                        if fail_download_after_first_chunk[0]:
                            # Send only first 64 KiB chunk on a 200 response with incomplete length so verify catches partial download!
                            first_chunk = download_payload[:65536]
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(first_chunk)))
                            self.end_headers()
                            self.wfile.write(first_chunk)
                            return
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(download_payload)))
                        self.end_headers()
                        self.wfile.write(download_payload)
                        return
                    self._send_json_bytes(404, {"error": "not_found"})

                def do_PUT(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    chunk = self.rfile.read(length)
                    cpath = urllib.parse.unquote(self.headers.get("X-Cloud-Path", ""))
                    rel = urllib.parse.unquote(self.headers.get("X-File-Relpath", ""))
                    crange = self.headers.get("Content-Range", "")
                    start_pos = int(crange.split(" ", 1)[1].split("-", 1)[0])
                    buf = uploaded_chunks.setdefault((cpath, rel), bytearray())
                    if len(buf) < start_pos:
                        buf.extend(b"\x00" * (start_pos - len(buf)))
                    buf[start_pos : start_pos + len(chunk)] = chunk
                    self._send_json_bytes(200, {"state": True, "code": 0, "data": {"accepted": len(chunk)}})

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length).decode("utf-8")
                    if self.path == "/open/authDeviceCode":
                        self._send_json_bytes(
                            200,
                            {
                                "code": 0,
                                "data": {
                                    "uid": "real-qr-001",
                                    "qrcode": "https://qrcode.115.com/scan/real",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path == "/open/deviceCodeToToken":
                        self._send_json_bytes(
                            200,
                            {
                                "access_token": "real-oauth-token-xyz",
                                "refresh_token": "real-refresh-xyz",
                                "user_id": "115-real-owner",
                                "user_name": "实机验证账号",
                            },
                        )
                        return
                    if self.path == "/open/upload/complete":
                        committed_uploads.append(json.loads(raw))
                        self._send_json_bytes(200, {"state": True, "code": 0, "data": {"file_id": "fid-1"}})
                        return
                    self._send_json_bytes(404, {"error": "not_found"})

            cloud_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCloudApiHandler)
            threading.Thread(target=cloud_srv.serve_forever, daemon=True).start()
            now_ref = [1_700_000_000.0]
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "real-sync-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=RealHttpCloudProviderGateway(
                    timeout_sec=5.0,
                    api_base_overrides={"115sync": f"http://127.0.0.1:{cloud_srv.server_address[1]}"},
                ),
                wall_clock=lambda: now_ref[0],
                start_workers=True,
                scheduler_poll_sec=0.08,
            )
            try:
                backend.verify_and_save_app_id("115-real-appid-01")
                backend.poll_qr_session()

                # 1. Real multi-chunk upload via `run_now` on background worker thread
                photos_host = pool_mount / "u10001" / "MiShare" / "Photos"
                photos_host.mkdir(parents=True, exist_ok=True)
                local_photo_bytes = b"P" * 70000 + b"Q" * 25000  # > 64 KiB -> 2 chunks
                (photos_host / "vacation.raw").write_bytes(local_photo_bytes)

                up_task = backend.create_task(
                    name="真实分块上传",
                    direction="upload",
                    nas_path="/MiShare/Photos",
                    cloud_path="/CloudBackup/Photos",
                    schedule="manual",
                )
                backend.mutate_task(task_id=up_task["id"], action="run_now")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_up = next(t for t in backend.get_status()["tasks"] if t["id"] == up_task["id"])
                    if cur_up["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_up["serverConfirmedCompleted"])
                self.assertEqual(cur_up["status"], "completed")
                self.assertEqual(bytes(uploaded_chunks[("/CloudBackup/Photos", "vacation.raw")]), local_photo_bytes)
                self.assertEqual(len(committed_uploads), 1)

                # 2. Real resumable download: drops at 65,536 B -> saves checkpoint -> `resume` fetches Range: bytes=65536-!
                dl_task = backend.create_task(
                    name="真实断点下载",
                    direction="download",
                    nas_path="/MiShare/Documents",
                    cloud_path="/CloudBackup/Docs",
                    schedule="manual",
                )
                backend.mutate_task(task_id=dl_task["id"], action="run_now")

                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    st_dl = backend.get_status()
                    cur_dl = next(t for t in st_dl["tasks"] if t["id"] == dl_task["id"])
                    if cur_dl["status"] == "paused" and cur_dl["checkpointOffsetBytes"] == 65536:
                        break
                    time.sleep(0.05)
                self.assertEqual(cur_dl["status"], "paused")
                self.assertEqual(cur_dl["checkpointOffsetBytes"], 65536)

                # Clear network error & resume from 65,536 B checkpoint!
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
                downloaded_file = pool_mount / "u10001" / "MiShare" / "Documents" / "remote-archive.bin"
                self.assertEqual(downloaded_file.read_bytes(), download_payload)

                # 3. Periodic scheduler (`1h` schedule): advancing wall_clock triggers automatic background execution!
                sched_host = pool_mount / "u10001" / "MiShare" / "ScheduledSet"
                sched_host.mkdir(parents=True, exist_ok=True)
                (sched_host / "hourly-note.txt").write_bytes(b"scheduled-sync-payload")
                sched_task = backend.create_task(
                    name="每小时自动同步",
                    direction="upload",
                    nas_path="/MiShare/ScheduledSet",
                    cloud_path="/CloudBackup/Hourly",
                    schedule="1h",
                )
                # Not due yet -> stays queued
                time.sleep(0.15)
                cur_sched = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                self.assertEqual(cur_sched["status"], "queued")

                # Advance clock past 1 hour -> background scheduler thread automatically dispatches & completes!
                now_ref[0] += 3605.0
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    cur_sched = next(t for t in backend.get_status()["tasks"] if t["id"] == sched_task["id"])
                    if cur_sched["serverConfirmedCompleted"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(cur_sched["serverConfirmedCompleted"])
                self.assertEqual(
                    bytes(uploaded_chunks[("/CloudBackup/Hourly", "hourly-note.txt")]),
                    b"scheduled-sync-payload",
                )
            finally:
                backend.close()
                cloud_srv.shutdown()
                cloud_srv.server_close()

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
                                    "qrcode": "https://qrcode.example.com/1",
                                    "expires_in": 300,
                                },
                            },
                        )
                        return
                    if self.path in ("/open/deviceCodeToToken", "/oauth/access_token"):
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
                            photos_dir = pool_mount / "u10001" / "MiShare" / "Photos"
                            photos_dir.mkdir(parents=True, exist_ok=True)
                            (photos_dir / "must-not-fake-complete.bin").write_bytes(b"X" * 8192)

                            up_task = backend.create_task(
                                name="HTTP200错误上传测试",
                                direction="upload",
                                nas_path="/MiShare/Photos",
                                cloud_path="/CloudErr/Upload",
                                schedule="manual",
                            )
                            dl_task = backend.create_task(
                                name="HTTP200错误下载测试",
                                direction="download",
                                nas_path="/MiShare/Documents",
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


if __name__ == "__main__":
    unittest.main()
