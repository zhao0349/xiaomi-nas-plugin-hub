"""Acceptance verification for first-party 115sync and aliyundrivesync backends (docs/HANDOFF.md)."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError
from hub.services.cloudsync_service import (
    CloudProviderError,
    CloudSyncBackend,
    CloudSyncHTTPServer,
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
                api_srv.shutdown()
                api_srv.server_close()


if __name__ == "__main__":
    unittest.main()
