"""CloudSync auth, QR session, token refresh, and two-level logout tests."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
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
from unittest import mock
from unittest.mock import patch

from hub.deploy import _deploy_lock
from shared.plugin_families.cloudsync import (
    backend as cs_backend,
    bidirectional as cs_bidir,
    files as cs_files,
    http_server as cs_http,
    io_guard as cs_io,
    ledger as cs_ledger,
    policy as cs_policy,
    transport as cs_transport,
)
from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from shared.plugin_families.cloudsync.http_server import CloudSyncHTTPServer, run_cloudsync_cli
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    CloudProviderError,
    _parse_provider_int,
    normalize_cloud_remote_path,
)
from shared.plugin_families.cloudsync.transport import (
    _HttpHttpsOnlyRedirectHandler,
    _build_oss_v1_url_and_headers,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    AliyunDriveOpenTransferAdapter,
    MemTransferIoGuard,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    make_real_gateway,
    validate_115_api_envelope,
    validate_alipan_api_payload,
)


class CloudSyncAuthAndLogoutTest(unittest.TestCase):
    def test_app_id_verify_and_stale_poll_discard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            gw = StubCloudGateway()
            entered = threading.Event()
            release = threading.Event()
            b = CloudSyncBackend(provider_id="115sync", state_dir=root / "app-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
            try:
                with self.subTest("invalid_app_id_preserves_unconfigured_state"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_bad:
                        b.verify_and_save_app_id("bad-app")
                    self.assertEqual(ctx_bad.exception.code, "invalid_app_id")
                    self.assertEqual(b.get_status()["phase"], "unconfigured")

                _connect_stub(b, gw, app_id="115-open-884210", account_id="a1", access_token="t1")
                gw.poll_device_auth = lambda *_a: (entered.set(), release.wait(timeout=3.0), {"status": "authorized", "accountId": "stale-a", "accountName": "Stale", "accessToken": "stale-t"})[2]  # type: ignore[method-assign]

                with self.subTest("qr_refresh_discards_stale_poll_and_preserves_active_account"):
                    b.start_qr_session()
                    poll_out: list[dict[str, Any]] = []
                    t_poll = threading.Thread(target=lambda: poll_out.append(b.poll_qr_session()), daemon=True)
                    t_poll.start()
                    self.assertTrue(entered.wait(timeout=3.0))
                    b.start_qr_session()
                    release.set()
                    t_poll.join(timeout=3.0)
                    self.assertEqual((poll_out[0]["pollStatus"], b.get_status()["activeAccount"]["accountId"]), ("stale", "a1"))

                with self.subTest("app_id_switch_resets_saved_app_id_and_discards_stale_poll"):
                    entered.clear(); release.clear()
                    poll_out2: list[dict[str, Any]] = []
                    t_poll2 = threading.Thread(target=lambda: poll_out2.append(b.poll_qr_session()), daemon=True)
                    t_poll2.start()
                    self.assertTrue(entered.wait(timeout=3.0))
                    b.verify_and_save_app_id("115-open-999111")
                    release.set()
                    t_poll2.join(timeout=3.0)
                    self.assertEqual((poll_out2[0]["pollStatus"], b.get_status()["savedAppId"], b.get_status()["activeAccount"]), ("stale", "115-open-999111", None))
            finally:
                release.set()
                b.close()


    def test_qr_115_meta_lru_cap(self) -> None:
        gw_meta = make_real_gateway(timeout_sec=2.0)
        for idx in range(70):
            gw_meta.seed_qr_session_meta(f"tok-{idx}", {"qrTime": str(1000 + idx), "qrSign": f"sig-{idx}"})
        self.assertEqual((len(gw_meta._drivers["115sync"]._qr_115_meta), "tok-0" in gw_meta._drivers["115sync"]._qr_115_meta, "tok-69" in gw_meta._drivers["115sync"]._qr_115_meta), (64, False, True))


    def test_real_http_qr_routes_and_pkce_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state: dict[str, Any] = {
                "m115": "waiting_scan",
                "tok115": "biz_error_200",
                "mali": "WaitLogin",
                "c115": {},
                "cali": {},
                "ex_calls": 0,
                "queries": [],
            }

            class QrAndPkceHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path)
                    qs = {k: v[0] for k, v in urllib.parse.parse_qs(p.query).items()}
                    if p.path == "/get/status/":
                        state["queries"].append(qs)
                        m = state["m115"]
                        if m == "waiting_scan":
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 0}})
                        elif m == "scanned":
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 1}})
                        elif m == "expired":
                            _send_json_resp(self, 200, {"state": 0, "code": 40199002, "message": "二维码已过期", "data": {}})
                        else:
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 2}})
                        return
                    if p.path == "/open/user/info":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"user_id": "u115-strict", "user_name": "115严格扫码"}})
                        return
                    if p.path.startswith("/oauth/qrcode/") and p.path.endswith("/status"):
                        m = state["mali"]
                        if m == "QRCodeExpired":
                            _send_json_resp(self, 200, {"status": "QRCodeExpired"})
                        elif m == "LoginSuccess":
                            _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "ali-code-ok"})
                        else:
                            _send_json_resp(self, 200, {"status": m})
                        return
                    _send_json_resp(self, 404, {"code": "NotFound"})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                    if self.path == "/open/authDeviceCode":
                        form = urllib.parse.parse_qs(raw)
                        uid = f"u115-uid-{len(state['c115']) + 1}"
                        state["c115"][uid] = form.get("code_challenge", [""])[0]
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"uid": uid, "time": 1795000123, "sign": "sig-115", "qrcode": f"https://qrcode.115.com/s/{uid}", "expires_in": 300}})
                        return
                    if self.path == "/open/deviceCodeToToken":
                        state["ex_calls"] += 1
                        if state["tok115"] == "biz_error_200":
                            _send_json_resp(self, 200, {"state": 0, "code": 40101017, "errno": 40101017, "data": {}, "message": "老乡验证失败！", "error": "老乡验证失败！"})
                            return
                        form = urllib.parse.parse_qs(raw)
                        uid, verifier = form.get("uid", [""])[0], form.get("code_verifier", [""])[0]
                        expect_c = base64.b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii") if verifier else ""
                        if not verifier or expect_c != state["c115"].get(uid):
                            _send_json_resp(self, 400, {"state": 0, "code": 40140117, "message": "PKCE mismatch"})
                            return
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"access_token": "tok-115-pkce", "refresh_token": "ref-115-pkce", "expires_in": 7200}})
                        return
                    body = json.loads(raw or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        sid = f"ali-sid-{len(state['cali']) + 1}"
                        state["cali"][sid] = str(body.get("code_challenge") or "")
                        _send_json_resp(self, 200, {"sid": sid, "qrCodeUrl": f"https://openapi.alipan.com/qr/{sid}", "expires_in": 300})
                        return
                    if self.path == "/oauth/access_token":
                        ver = str(body.get("code_verifier") or "")
                        if not ver or ver not in state["cali"].values():
                            _send_json_resp(self, 400, {"code": "InvalidCodeVerifier"})
                            return
                        _send_json_resp(self, 200, {"access_token": "tok-ali-pkce", "refresh_token": "ref-ali-pkce", "expires_in": 7200})
                        return
                    if self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "ali-u1", "nick_name": "阿里严格扫码", "default_drive_id": "drv-1"})
                        return
                    _send_json_resp(self, 404, {"code": "NotFound"})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), QrAndPkceHandler)
            start_test_server(srv)
            srv_u = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with self.subTest("115sync_qr_routes_40101017_and_pkce_restart"):
                    st_115 = root / "pkce-115"
                    b115 = CloudSyncBackend(provider_id="115sync", state_dir=st_115, pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), start_workers=False)
                    try:
                        pub = b115.verify_and_save_app_id("115-strict-app")
                        self.assertNotIn("codeVerifier", json.dumps(pub))
                        self.assertEqual((b115.poll_qr_session()["pollStatus"], state["ex_calls"], state["queries"][-1]["uid"]), ("pending", 0, "u115-uid-1"))
                        state["m115"] = "scanned"
                        self.assertEqual((b115.poll_qr_session()["pollStatus"], state["ex_calls"]), ("pending", 0))
                        state["m115"] = "expired"
                        r_exp = b115.poll_qr_session()
                        self.assertEqual((r_exp["pollStatus"], r_exp["qrExpired"], state["ex_calls"]), ("expired", True, 0))
                        b115.start_qr_session()
                        state["m115"], state["tok115"] = "confirmed", "biz_error_200"
                        with self.assertRaises(SecurityBoundaryError) as ctx_401:
                            b115.poll_qr_session()
                        self.assertEqual((ctx_401.exception.code, state["ex_calls"]), ("auth_expired", 1))
                    finally:
                        b115.close()

                    state["tok115"] = "ok"
                    b115_r = CloudSyncBackend(provider_id="115sync", state_dir=st_115, pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), start_workers=False)
                    try:
                        r_ok = b115_r.poll_qr_session()
                        self.assertEqual((r_ok["pollStatus"], r_ok["activeAccount"]["accountId"]), ("authorized", "u115-strict"))
                        self.assertIsNone(json.loads((st_115 / "cloudsync-state.json").read_text(encoding="utf-8"))["pendingQr"])
                    finally:
                        b115_r.close()

                with self.subTest("aliyundrivesync_qr_routes_and_pkce_restart"):
                    st_ali = root / "pkce-ali"
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=st_ali, pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), start_workers=False)
                    try:
                        bali.verify_and_save_app_id("ali-strict-app")
                        self.assertEqual(bali.poll_qr_session()["pollStatus"], "pending")
                        state["mali"] = "ScanSuccess"
                        self.assertEqual(bali.poll_qr_session()["pollStatus"], "pending")
                        state["mali"] = "QRCodeExpired"
                        self.assertEqual(bali.poll_qr_session()["pollStatus"], "expired")
                        pub_a = bali.start_qr_session()
                        self.assertNotIn("codeVerifier", json.dumps(pub_a))
                    finally:
                        bali.close()

                    state["mali"] = "LoginSuccess"
                    bali_r = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=st_ali, pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), start_workers=False)
                    try:
                        self.assertEqual(bali_r.poll_qr_session()["activeAccount"]["accountId"], "ali-u1")
                    finally:
                        bali_r.close()
            finally:
                srv.shutdown()
                srv.server_close()


    def test_two_account_isolation_epoch_fencing_and_dual_level_logout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "PhotosA").mkdir(parents=True)
            (data_root / "PhotosB").mkdir(parents=True)
            ui_dir = root / "cs-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            blocked: set[Path] = set()

            def guarded_rm(p: Path) -> None:
                if p in blocked:
                    raise OSError("temporary pool busy")
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    shutil.rmtree(p)

            gw = StubCloudGateway()
            b = CloudSyncBackend(provider_id="115sync", state_dir=root / "cs-iso", pool_mount=pool_mount, owner_id="u10001", gateway=gw, artifact_remover=guarded_rm, start_workers=False)
            srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=b, ui_dir=ui_dir, user_id="u10001", dev=False, trusted_proxy=True, proxy_token="cs-proxy-tok")
            start_test_server(srv)
            try:
                _base, _hdrs, post = _http_client(srv)
                ep_a = _connect_stub(b, gw, account_id="acct-A", account_name="A", access_token="tok-a")["sessionEpoch"]
                t_a = b.create_task(name="A-Task", direction="upload", nas_path="/nas/pool0/u10001/data/PhotosA", cloud_path="/CloudA", schedule="manual", expected_account_id="acct-A", expected_session_epoch=ep_a)

                with self.subTest("reject_non_boolean_wipe_local_data"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_bool:
                        b.logout_active_account(wipe_local_data="false")  # type: ignore[arg-type]
                    self.assertEqual(ctx_bool.exception.code, "INVALID_BOOLEAN")
                    st_nb, b_nb = post("/api/auth/logout", {"wipeLocalData": "true", "expectedAccountId": "acct-A", "expectedSessionEpoch": ep_a})
                    self.assertEqual((st_nb, b_nb["errorCode"], len(b.get_status()["tasks"])), (400, "INVALID_BOOLEAN", 1))

                # Concurrent QR switch A -> B fences stale create_task for A
                b.mutate_task(task_id=t_a["id"], action="run_now")
                b.start_qr_session()
                gw.next_poll_result = {"status": "authorized", "accountId": "acct-B", "accountName": "B", "accessToken": "tok-b", "refreshToken": "ref-b"}
                in_sw, rel_sw, about_to_c = threading.Event(), threading.Event(), threading.Event()
                b._checkpoint_saver_hook = lambda _aid: (in_sw.set(), rel_sw.wait(timeout=4.0))
                sw_errs: list[Exception] = []
                cr_errs: list[Exception] = []
                tsw = threading.Thread(target=lambda: _run_capture(b.poll_qr_session, sw_errs), daemon=True)
                tsw.start()
                self.assertTrue(in_sw.wait(timeout=4.0))
                tcr = threading.Thread(target=lambda: (about_to_c.set(), _run_capture(lambda: b.create_task(name="StaleA", direction="download", nas_path="/nas/pool0/u10001/data/NoDirB", cloud_path="/CloudA", schedule="6h", expected_account_id="acct-A", expected_session_epoch=ep_a), cr_errs)), daemon=True)
                tcr.start()
                self.assertTrue(about_to_c.wait(timeout=4.0))
                time.sleep(0.05)
                rel_sw.set()
                tsw.join(timeout=4.0)
                tcr.join(timeout=4.0)
                b._checkpoint_saver_hook = None
                self.assertEqual((sw_errs, isinstance(cr_errs[0], SecurityBoundaryError), cr_errs[0].code, cr_errs[0].status), ([], True, "ACCOUNT_CHANGED", 409))  # type: ignore[attr-defined]
                self.assertFalse((data_root / "NoDirB").exists())

                ep_b = b.get_status()["sessionEpoch"]
                self.assertEqual(b.get_status()["tasks"], [])
                b.start_qr_session()
                ep_b2 = b.poll_qr_session()["sessionEpoch"]
                self.assertGreater(ep_b2, ep_b)

                with self.subTest("http_epoch_and_account_fencing"):
                    for p_ep, payload, exp_s, exp_c in (
                        ("/api/tasks", {"name": "x", "direction": "download", "nasPath": "/nas/pool0/u10001/data/X1", "cloudPath": "/B", "schedule": "6h", "expectedSessionEpoch": ep_b2}, 400, "MISSING_EXPECTED_ACCOUNT"),
                        ("/api/tasks", {"name": "x", "direction": "download", "nasPath": "/nas/pool0/u10001/data/X2", "cloudPath": "/B", "schedule": "6h", "expectedAccountId": "acct-B"}, 400, "MISSING_EXPECTED_SESSION_EPOCH"),
                        ("/api/tasks", {"name": "x", "direction": "download", "nasPath": "/nas/pool0/u10001/data/X3", "cloudPath": "/B", "schedule": "6h", "expectedAccountId": "acct-A", "expectedSessionEpoch": ep_a}, 409, "ACCOUNT_CHANGED"),
                        ("/api/tasks", {"name": "x", "direction": "download", "nasPath": "/nas/pool0/u10001/data/X4", "cloudPath": "/B", "schedule": "6h", "expectedAccountId": "acct-B", "expectedSessionEpoch": ep_b}, 409, "ACCOUNT_SESSION_CHANGED"),
                    ):
                        self.assertEqual((post(p_ep, payload)[0], post(p_ep, payload)[1]["errorCode"]), (exp_s, exp_c))
                    self.assertFalse(any((data_root / d).exists() for d in ("X1", "X2", "X3", "X4")))

                s_ok, d_ok = post("/api/tasks", {"name": "B-OK", "direction": "upload", "nasPath": "/nas/pool0/u10001/data/PhotosB", "cloudPath": "/B", "schedule": "manual", "expectedAccountId": "acct-B", "expectedSessionEpoch": ep_b2})
                self.assertEqual((s_ok, d_ok["task"]["accountId"]), (200, "acct-B"))
                tid_b = d_ok["task"]["id"]
                self.assertEqual(post("/api/tasks/action", {"taskId": tid_b, "action": "pause", "expectedAccountId": "acct-B", "expectedSessionEpoch": ep_b})[1]["errorCode"], "ACCOUNT_SESSION_CHANGED")
                self.assertEqual(post("/api/auth/unbind", {"wipeLocalData": False, "expectedAccountId": "acct-A", "expectedSessionEpoch": ep_a})[1]["errorCode"], "ACCOUNT_CHANGED")

                with self.subTest("cleanup_incomplete_locks_and_continues_wipe"):
                    nested_dir = b._account_work_dir("acct-B") / "partials" / "nested-dir"
                    nested_dir.mkdir(parents=True)
                    p_part = b.create_tracked_partial_artifact(task_id=tid_b, filename="chunk.bin", content=b"part")
                    blocked.add(p_part)
                    with mock.patch.object(b, "_wait_for_account_io_quiescence_locked", return_value=False):
                        st_q, body_q = post("/api/auth/logout", {"wipeLocalData": True, "expectedAccountId": "acct-B", "expectedSessionEpoch": ep_b2})
                    self.assertEqual((st_q, body_q["logoutFailure"], body_q["sessionEpoch"]), (409, "cleanup_incomplete", ep_b2 + 1))

                    for act in ("pause", "resume", "run_now", "delete"):
                        self.assertEqual(post("/api/tasks/action", {"taskId": tid_b, "action": act, "expectedAccountId": "acct-B", "expectedSessionEpoch": body_q["sessionEpoch"]})[1]["errorCode"], "CLEANUP_INCOMPLETE_LOCKED")
                    st_a, body_a = post("/api/auth/logout", {"actionType": "continue_cleanup", "expectedAccountId": "acct-B", "expectedSessionEpoch": body_q["sessionEpoch"]})
                    self.assertEqual((st_a, body_a["sessionEpoch"]), (409, ep_b2 + 2))

                    blocked.clear()
                    st_c, body_c = post("/api/auth/logout", {"actionType": "continue_cleanup", "expectedAccountId": "acct-B", "expectedSessionEpoch": body_a["sessionEpoch"]})
                    self.assertEqual((st_c, body_c["ok"], body_c["activeAccount"], p_part.exists(), nested_dir.exists()), (200, True, None, False, False))

                    b.start_qr_session()
                    gw.next_poll_result = {"status": "authorized", "accountId": "acct-A", "accountName": "A", "accessToken": "tok-a2"}
                    b.poll_qr_session()
                    self.assertEqual([t["id"] for t in b.get_status()["tasks"]], [t_a["id"]])
            finally:
                srv.shutdown()
                srv.server_close()
                b.close()


    def test_create_task_serialized_with_logout_quiescence_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "PhotosA").mkdir(parents=True)
            (data_root / "PhotosB").mkdir(parents=True)
            entered_io, rel_io, q_ent = threading.Event(), threading.Event(), threading.Event()
            gw2 = StubCloudGateway()

            def hold_sync(**kw: Any) -> dict[str, Any]:
                with kw["io_guard"].open_part_writer(kw["partial_file_factory"]("h.bin"), kw["host_nas_dir"] / "h.bin", save_root=kw["host_nas_dir"], rel_posix="h.bin") as pfh:
                    if pfh is not None:
                        pfh.write(b"abc"); pfh.flush()
                        entered_io.set(); rel_io.wait(timeout=3.0)
                return {"aborted": True, "offsetBytes": 0}

            gw2.execute_resumable_sync = hold_sync  # type: ignore[method-assign]
            b2 = CloudSyncBackend(provider_id="115sync", state_dir=root / "cs-lock", pool_mount=pool_mount, owner_id="u10001", gateway=gw2, start_workers=True, scheduler_poll_sec=60.0, worker_quiesce_timeout_sec=2.0)
            try:
                _connect_stub(b2, gw2, account_id="acct-L", access_token="tok-l")
                t_hold = b2.create_task(name="Hold", direction="download", nas_path="/nas/pool0/u10001/data/PhotosA", cloud_path="/Hold", schedule="manual")
                b2.mutate_task(task_id=t_hold["id"], action="run_now")
                self.assertTrue(entered_io.wait(timeout=3.0))
                orig_wait = b2._wait_for_account_io_quiescence_locked
                b2._wait_for_account_io_quiescence_locked = lambda aid: (q_ent.set(), orig_wait(aid))[1]  # type: ignore[method-assign]
                lo_e: list[Exception] = []
                cr_e: list[Exception] = []
                t_lo = threading.Thread(target=lambda: _run_capture(lambda: b2.logout_active_account(wipe_local_data=False), lo_e), daemon=True)
                t_cr = threading.Thread(target=lambda: _run_capture(lambda: b2.create_task(name="Late", direction="download", nas_path="/nas/pool0/u10001/data/PhotosB", cloud_path="/Late", schedule="manual"), cr_e), daemon=True)
                t_lo.start()
                self.assertTrue(q_ent.wait(timeout=2.0))
                t_cr.start()
                time.sleep(0.05)
                rel_io.set()
                t_lo.join(timeout=4.0)
                t_cr.join(timeout=4.0)
                self.assertEqual((lo_e, cr_e[0].code), ([], "ACCOUNT_NOT_CONNECTED"))  # type: ignore[attr-defined]
            finally:
                rel_io.set()
                b2.close()


    def test_logout_wipe_races_midflight_transfers_leave_zero_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs_host = pool_mount / "u10001" / "data" / "Documents"
            photos_host = pool_mount / "u10001" / "data" / "Photos"
            docs_host.mkdir(parents=True)
            photos_host.mkdir(parents=True)
            blob = b"R" * 65536 + b"S" * 34464
            blob_sha1 = hashlib.sha1(blob).hexdigest()

            mode_holder = ["block_pre_headers"]
            pre_headers_entered = threading.Event()
            pre_headers_release = threading.Event()
            mid_stream_entered = threading.Event()
            mid_stream_release = threading.Event()
            upload_put_entered = threading.Event()
            upload_put_release = threading.Event()
            worker_finished_request = threading.Event()
            srv_url_ref: list[str] = [""]

            class WipeRaceAlipanHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path == "/oauth/qrcode/race-sid-1/status":
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "race-code-1"})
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
                    _send_json_resp(self, 404, {"code": "NotFound"})

                def do_PUT(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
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
                    body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        _send_json_resp(self, 200, {"sid": "race-sid-1", "qrCodeUrl": "https://example.com/qr", "expires_in": 300})
                    elif self.path == "/oauth/access_token":
                        _send_json_resp(self, 200, {"access_token": "race-tok-1", "refresh_token": "race-ref-1", "expires_in": 7200})
                    elif self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "race-acct-1", "nick_name": "竞态测试", "default_drive_id": "drv-race"})
                    elif self.path == "/adrive/v1.0/openFile/get_by_path":
                        _send_json_resp(self, 200, {"file_id": "fld-race-docs", "type": "folder", "name": "Docs"})
                    elif self.path == "/adrive/v1.0/openFile/list":
                        _send_json_resp(self, 200, {"items": [{"file_id": "file-race-1", "parent_file_id": "fld-race-docs", "name": "delayed-stream.bin", "type": "file", "size": len(blob), "content_hash": blob_sha1, "content_hash_name": "sha1"}], "next_marker": ""})
                    elif self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        _send_json_resp(self, 200, {"url": f"{srv_url_ref[0]}/oss-race/download/file-race-1"})
                    elif self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            _send_json_resp(self, 200, {"file_id": "fld-race-up", "type": "folder"})
                        else:
                            parts = [{"part_number": p["part_number"], "upload_url": f"{srv_url_ref[0]}/oss-race/upload/up-race-1/{p['part_number']}"} for p in body.get("part_info_list") or []]
                            _send_json_resp(self, 200, {"file_id": "f-up-race-1", "upload_id": "up-race-1", "part_info_list": parts})
                    else:
                        _send_json_resp(self, 404, {"code": "NotFound"})

            race_srv = ThreadingHTTPServer(("127.0.0.1", 0), WipeRaceAlipanHandler)
            srv_url_ref[0] = f"http://127.0.0.1:{race_srv.server_address[1]}"
            start_test_server(race_srv)

            def _new_backend(sub_name: str) -> tuple[CloudSyncBackend, Path]:
                st_d = root / sub_name
                b = CloudSyncBackend(
                    provider_id="aliyundrivesync",
                    state_dir=st_d,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=make_real_gateway(timeout_sec=5.0, api_base_overrides={"aliyundrivesync": srv_url_ref[0]}, upload_part_bytes=65536),
                    start_workers=True,
                    scheduler_poll_sec=0.5,
                )
                b.verify_and_save_app_id("ali-race-app-01")
                b.poll_qr_session()
                return b, st_d

            def _worker_idle(b: CloudSyncBackend) -> bool:
                with b._lock:
                    return b._active_job is None and not b._active_io_handles

            def _assert_wiped_and_idle(b: CloudSyncBackend) -> None:
                self.assertTrue(_wait_until(lambda: _worker_idle(b), 3.0))
                self.assertEqual(b.get_status()["tasks"], [])
                persisted = json.loads(b.state_file.read_text(encoding="utf-8"))
                self.assertIsNone(persisted["activeAccountId"])
                self.assertEqual(persisted["accounts"]["race-acct-1"]["tasks"], [])
                self.assertEqual(persisted["accounts"]["race-acct-1"]["checkpoints"], {})

            try:
                with self.subTest("download_blocked_pre_headers"):
                    b_a, _ = _new_backend("race-st-a")
                    try:
                        mode_holder[0] = "block_pre_headers"
                        pre_headers_entered.clear(); pre_headers_release.clear(); worker_finished_request.clear()
                        ta = b_a.create_task(name="PreHdrRace", direction="download", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/Race/Docs", schedule="manual")
                        b_a.mutate_task(task_id=ta["id"], action="run_now")
                        self.assertTrue(pre_headers_entered.wait(timeout=3.0))
                        res_a = b_a.logout_active_account(wipe_local_data=True)
                        self.assertEqual((res_a["ok"], res_a["phase"]), (True, "qr_connecting"))
                        pre_headers_release.set()
                        self.assertTrue(worker_finished_request.wait(timeout=3.0))
                        _assert_wiped_and_idle(b_a)
                        self.assertEqual(list(pool_mount.rglob("*.part")), [])
                        self.assertFalse((docs_host / "delayed-stream.bin").exists())
                    finally:
                        pre_headers_release.set()
                        b_a.close()

                with self.subTest("download_mid_stream_part_open"):
                    b_b, _ = _new_backend("race-st-b")
                    try:
                        mode_holder[0] = "block_mid_stream"
                        mid_stream_entered.clear(); mid_stream_release.clear(); worker_finished_request.clear()
                        tb = b_b.create_task(name="MidStreamRace", direction="download", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/Race/Docs", schedule="manual")
                        b_b.mutate_task(task_id=tb["id"], action="run_now")
                        self.assertTrue(mid_stream_entered.wait(timeout=3.0))
                        self.assertTrue(_wait_until(lambda: len(list(docs_host.glob(".*.part"))) == 1, 2.0))
                        res_b = b_b.logout_active_account(wipe_local_data=True)
                        self.assertTrue(res_b["ok"])
                        self.assertEqual(list(pool_mount.rglob("*.part")), [])
                        self.assertFalse((docs_host / "delayed-stream.bin").exists())
                        mid_stream_release.set()
                        self.assertTrue(worker_finished_request.wait(timeout=3.0))
                        _assert_wiped_and_idle(b_b)
                        self.assertEqual(list(pool_mount.rglob("*.part")), [])
                    finally:
                        mid_stream_release.set()
                        b_b.close()

                with self.subTest("upload_put_in_flight"):
                    (photos_host / "race-upload.bin").write_bytes(b"U" * 90000)
                    b_c, st_c = _new_backend("race-st-c")
                    try:
                        upload_put_entered.clear(); upload_put_release.clear(); worker_finished_request.clear()
                        tc = b_c.create_task(name="UploadPutRace", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/Race/Uploads", schedule="manual")
                        b_c.mutate_task(task_id=tc["id"], action="run_now")
                        self.assertTrue(upload_put_entered.wait(timeout=3.0))
                        res_c = b_c.logout_active_account(wipe_local_data=True)
                        self.assertTrue(res_c["ok"])
                        upload_put_release.set()
                        self.assertTrue(worker_finished_request.wait(timeout=3.0))
                        _assert_wiped_and_idle(b_c)
                        self.assertEqual(list(st_c.rglob("*.upload-session.json")), [])
                        self.assertEqual(list(st_c.rglob("checkpoints.json")), [])
                    finally:
                        upload_put_release.set()
                        b_c.close()
            finally:
                pre_headers_release.set()
                mid_stream_release.set()
                upload_put_release.set()
                race_srv.shutdown()
                race_srv.server_close()


    def test_token_auto_refresh_and_concurrent_single_use_serialization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            docs = pool_mount / "u10001" / "data" / "Documents"
            docs.mkdir(parents=True)
            (docs / "doc.txt").write_bytes(b"refresh-payload")

            now_sec = [1_795_300_000.0]
            s: dict[str, Any] = {
                "acc115": "115-t1", "ref115": "115-r1", "allow115": True, "calls115": [],
                "accali": "ali-t1", "consumed_ali": set(), "ali_calls": [], "ali_outage": False,
                "gate_ent": threading.Event(), "gate_rel": threading.Event(), "use_gate": False,
            }

            class RefreshHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path).path
                    if p == "/get/status/":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 2}})
                    elif p == "/open/user/info":
                        if self.headers.get("Authorization") != f"Bearer {s['acc115']}":
                            _send_json_resp(self, 401, {"state": 0, "code": 40140125, "message": "expired"})
                        else:
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"user_id": "u115-r", "user_name": "115续期"}})
                    elif p.startswith("/oauth/qrcode/") and p.endswith("/status"):
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "ali-c"})
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                    if self.path == "/open/authDeviceCode":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"uid": "u115-r-qr", "time": 1, "sign": "s", "qrcode": "https://qrcode.115.com/r", "expires_in": 300}})
                    elif self.path == "/open/deviceCodeToToken":
                        _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}})
                    elif self.path == "/open/refreshToken":
                        got = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}.get("refresh_token", "")
                        s["calls115"].append(got)
                        if not s["allow115"] or got != s["ref115"]:
                            _send_json_resp(self, 200, {"state": 0, "code": 40140116, "message": "expired", "data": {}})
                        else:
                            s["acc115"], s["ref115"] = "115-t2", "115-r2"
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}})
                    elif self.path in ("/open/folder/get_info", "/open/upload/init"):
                        if self.headers.get("Authorization") != f"Bearer {s['acc115']}":
                            _send_json_resp(self, 200, {"state": 0, "code": 40140125, "message": "expired"})
                        elif self.path == "/open/folder/get_info":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-r"}})
                        else:
                            _send_json_resp(self, 200, {"state": 1, "code": 0, "data": {"status": 2}})
                    else:
                        body = json.loads(raw or "{}")
                        if self.path == "/oauth/authorize/qrcode":
                            _send_json_resp(self, 200, {"sid": "ali-r-s", "qrCodeUrl": "https://openapi.alipan.com/qr/r", "expires_in": 300})
                        elif self.path == "/oauth/access_token":
                            if body.get("grant_type") == "refresh_token":
                                rt = str(body.get("refresh_token") or "")
                                s["ali_calls"].append(rt)
                                if s["ali_outage"]:
                                    _send_json_resp(self, 503, {"message": "down"}); return
                                if rt in s["consumed_ali"] or rt != "ali-r1":
                                    _send_json_resp(self, 401, {"code": "AccessTokenInvalid", "message": "replayed"}); return
                                s["consumed_ali"].add(rt)
                                if s["use_gate"]:
                                    s["gate_ent"].set(); s["gate_rel"].wait(timeout=4.0)
                                s["accali"] = "ali-t2"
                                _send_json_resp(self, 200, {"access_token": "ali-t2", "refresh_token": "ali-r2", "expires_in": 7200})
                            else:
                                _send_json_resp(self, 200, {"access_token": s["accali"], "refresh_token": "ali-r1", "expires_in": 7200})
                        elif self.path == "/adrive/v1.0/user/getDriveInfo":
                            if self.headers.get("Authorization") != f"Bearer {s['accali']}":
                                _send_json_resp(self, 401, {"code": "AccessTokenInvalid"})
                            else:
                                _send_json_resp(self, 200, {"user_id": "uali-r", "nick_name": "阿里续期", "default_drive_id": "drv-r"})
                        elif self.path == "/adrive/v1.0/openFile/create":
                            if self.headers.get("Authorization") != f"Bearer {s['accali']}":
                                _send_json_resp(self, 401, {"code": "AccessTokenInvalid"})
                            elif body.get("type") == "folder":
                                _send_json_resp(self, 200, {"file_id": "fld-r", "type": "folder"})
                            else:
                                _send_json_resp(self, 200, {"file_id": "fid-r", "rapid_upload": True})
                        else:
                            _send_json_resp(self, 404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), RefreshHandler)
            srv_u = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            try:
                with self.subTest("115_auto_refresh_and_revoked_scheduler_stop"):
                    b115 = CloudSyncBackend(provider_id="115sync", state_dir=root / "r115", pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.04)
                    try:
                        b115.verify_and_save_app_id("115-r"); b115.poll_qr_session()
                        t115 = b115.create_task(name="R115", direction="upload", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/R115", schedule="1h")
                        s["acc115"] = "expired-v1"
                        now_sec[0] += 3601.0
                        self.assertTrue(_wait_until(lambda: next(t for t in b115.get_status()["tasks"] if t["id"] == t115["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((b115.get_status()["phase"], s["calls115"]), ("connected", ["115-r1"]))
                        s["allow115"], s["acc115"] = False, "revoked"
                        st_rev = b115.check_connection_health()
                        self.assertEqual((st_rev["phase"], st_rev["exceptionType"], b115.tick_scheduler()), ("exception", "auth_expired", []))
                        reauth = b115.start_qr_session()
                        self.assertEqual((reauth["phase"], reauth["exceptionType"]), ("qr_connecting", "auth_expired"))
                        self.assertEqual(b115.tick_scheduler(), [])
                    finally:
                        b115.close()

                with self.subTest("alipan_outage_recovery_and_concurrent_refresh_serialization"):
                    s["use_gate"], s["ali_outage"] = True, True
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "rali", pool_mount=pool_mount, owner_id="u10001", gateway=make_real_gateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.05)
                    try:
                        bali.verify_and_save_app_id("ali-r"); bali.poll_qr_session()
                        ta = bali.create_task(name="RAli", direction="upload", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/RAli", schedule="1h")
                        s["accali"] = "invalidated-ali"
                        st_o = bali.check_connection_health()
                        self.assertEqual((st_o["phase"], st_o["exceptionType"], len(s["ali_calls"])), ("exception", "network_unreachable", 1))
                        s["ali_outage"] = False
                        s["ali_calls"].clear()
                        h_res: list[dict[str, Any]] = []
                        now_sec[0] += 3601.0
                        th_h = threading.Thread(target=lambda: h_res.append(bali.check_connection_health()), daemon=True)
                        self.assertTrue(s["gate_ent"].wait(timeout=3.0))
                        th_h.start()
                        time.sleep(0.08)
                        s["gate_rel"].set()
                        th_h.join(timeout=4.0)
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == ta["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((s["ali_calls"], bali.get_status()["exceptionType"], h_res[0]["exceptionType"]), (["ali-r1"], None, None))
                    finally:
                        s["gate_rel"].set()
                        bali.close()
            finally:
                srv.shutdown()
                srv.server_close()

if __name__ == "__main__":
    unittest.main()
