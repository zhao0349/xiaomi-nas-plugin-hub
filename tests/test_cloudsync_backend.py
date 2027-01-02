"""Backend, protocol, safety, and HTTP API tests for first-party 115sync & aliyundrivesync plugins."""

from __future__ import annotations

import base64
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

from hub.security import SecurityBoundaryError, atomic_write_private_bytes
from hub.services import cloudsync_service as cs_mod
from hub.services.cloudsync_service import (
    AliyunDriveOpenTransferAdapter,
    CloudProviderError,
    CloudSyncBackend,
    CloudSyncHTTPServer,
    Open115TransferAdapter,
    RealHttpCloudProviderGateway,
    TransferIoGuard,
    _HttpHttpsOnlyRedirectHandler,
    _build_oss_v1_url_and_headers,
    _build_transfer_opener,
    _map_storage_http_error,
    _parse_provider_int,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
    normalize_cloud_remote_path,
    run_cloudsync_cli,
)
from tests._helpers import start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _run_capture(fn: Any, err_box: list[Exception]) -> None:
    try:
        fn()
    except Exception as exc:
        err_box.append(exc)


def _wait_until(pred: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def _send_json_resp(handler: BaseHTTPRequestHandler, status: int, obj: Any) -> None:
    raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _http_client(srv: CloudSyncHTTPServer, provider_id: str = "115sync", user_id: str = "u10001", proxy_token: str = "cs-proxy-tok"):
    port = srv.server_address[1]
    hdr_name = f"X-{provider_id.capitalize()}-Session"
    mtls_hdrs = {
        "X-Xiaomi-Proxy-Token": proxy_token,
        "X-Xiaomi-Client-Verify": "SUCCESS",
        "X-Xiaomi-Client-DN": f"CN=nas.{user_id}.client",
        "X-Xiaomi-Authenticated-User": user_id,
    }
    base = f"http://127.0.0.1:{port}/plugin/{user_id}/{provider_id}"
    with _NO_PROXY_OPEN(urllib.request.Request(f"{base}/index.html", headers=mtls_hdrs), timeout=5) as resp:
        csrf_tok, sess_tok = resp.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
    api_hdrs = {**mtls_hdrs, "Content-Type": "application/json", hdr_name: sess_tok, "X-CSRF-Token": csrf_tok}

    def post_json(subpath: str, payload: dict[str, Any] | bytes | None) -> tuple[int, dict[str, Any]]:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(f"{base}{subpath}", data=raw, headers=api_hdrs, method="POST")
        try:
            with _NO_PROXY_OPEN(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                return err.code, json.loads(err.read().decode("utf-8"))
            finally:
                err.close()

    return base, api_hdrs, post_json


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
        return {"qrCodeToken": f"{provider_id}-qr-tok-{self._qr_seq}", "qrUrl": self.valid_app_ids[app_id], "expiresInSec": 300}

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
        if self.network_down:
            raise CloudProviderError("network_error", "暂时无法连接远端授权服务")
        return dict(self.next_poll_result)

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, Any]:
        if self.health_error:
            raise CloudProviderError(self.health_error, "健康探测异常")
        return {"ok": True}

    def execute_resumable_sync(self, *, resume_offset_bytes: int, progress_callback: Callable[[int, int, bool], bool], **_kw: Any) -> dict[str, Any]:
        for _ in range(25):
            if not progress_callback(45, resume_offset_bytes, False):
                return {"aborted": True, "offsetBytes": resume_offset_bytes}
            time.sleep(0.02)
        return {"aborted": True, "offsetBytes": resume_offset_bytes}


def _connect_stub(backend: CloudSyncBackend, gw: StubCloudGateway, *, app_id: str = "115-open-884210", account_id: str = "acct-1", account_name: str = "主账号", access_token: str = "tok-1", refresh_token: str = "ref-1") -> dict[str, Any]:
    backend.verify_and_save_app_id(app_id)
    gw.next_poll_result = {"status": "authorized", "accountId": account_id, "accountName": account_name, "accessToken": access_token, "refreshToken": refresh_token}
    return backend.poll_qr_session()


class CloudSyncBackendTest(unittest.TestCase):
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
        gw_meta = RealHttpCloudProviderGateway(timeout_sec=2.0)
        for idx in range(70):
            gw_meta.seed_qr_session_meta(f"tok-{idx}", {"qrTime": str(1000 + idx), "qrSign": f"sig-{idx}"})
        self.assertEqual((len(gw_meta._qr_115_meta), "tok-0" in gw_meta._qr_115_meta, "tok-69" in gw_meta._qr_115_meta), (64, False, True))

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
                    b115 = CloudSyncBackend(provider_id="115sync", state_dir=st_115, pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), start_workers=False)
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
                    b115_r = CloudSyncBackend(provider_id="115sync", state_dir=st_115, pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), start_workers=False)
                    try:
                        r_ok = b115_r.poll_qr_session()
                        self.assertEqual((r_ok["pollStatus"], r_ok["activeAccount"]["accountId"]), ("authorized", "u115-strict"))
                        self.assertIsNone(json.loads((st_115 / "cloudsync-state.json").read_text(encoding="utf-8"))["pendingQr"])
                    finally:
                        b115_r.close()

                with self.subTest("aliyundrivesync_qr_routes_and_pkce_restart"):
                    st_ali = root / "pkce-ali"
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=st_ali, pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), start_workers=False)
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
                    bali_r = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=st_ali, pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), start_workers=False)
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
                    gateway=RealHttpCloudProviderGateway(timeout_sec=5.0, api_base_overrides={"aliyundrivesync": srv_url_ref[0]}, upload_part_bytes=65536),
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

    def test_normalize_cloud_remote_path_spaces_and_whitespace_rejection(self) -> None:
        self.assertEqual((normalize_cloud_remote_path("/Photos "), normalize_cloud_remote_path("/ Photos/Sub ")), ("/Photos ", "/ Photos/Sub "))
        with self.assertRaises(SecurityBoundaryError) as ctx_ws:
            normalize_cloud_remote_path("/   ")
        self.assertEqual(ctx_ws.exception.code, "INVALID_CLOUD_PATH")

    def test_real_115_and_aliyundrive_resumable_upload_download_json_xml_and_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "AutoRenameDocs").mkdir(parents=True)
            (pool_mount / "u10001" / "data" / "AutoRenameDocs" / "notes.txt").write_bytes(b"v1-notes")
            json_doc = b'{"code":"draft","message":"notes","state":false,"error":"none"}'
            chunjie_b = (b"C" * 65536) + (b"J" * 65536)
            yuandan_b = (b"Y" * 65536) + (b"D" * 65536)
            slash_b, under_b, lead_b, plain_b = b"SLASH", b"UNDER", b"LEAD", b"NORM"

            st: dict[str, Any] = {
                "url": "",
                "xml_bodies": [],
                "bad_int": False,
                "ali_mode": "cjk",
                "115_mode": "normal",
                "115_count": 2,
                "bad_item": {},
                "remote_files": [],
                "pending_up": {},
                "cjk_items": [{"file_id": "fid-chunjie", "name": "春节.bin", "type": "file", "size": len(chunjie_b), "content_hash_name": "crc64", "content_hash": "123"}],
                "pause_cj": True,
                "mid_ent": threading.Event(),
                "mid_rel": threading.Event(),
                "range_by_fid": {},
            }
            blobs = {"fid-chunjie": chunjie_b, "fid-yuandan": yuandan_b, "fid-slash": slash_b, "fid-under": under_b, "fid-json": json_doc, "lead": lead_b, "plain": plain_b}

            class CombinedCloudHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_PUT(self) -> None:
                    data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path.startswith("/upload/"):
                        uid = self.path.rsplit("/", 1)[-1]
                        if uid in st["pending_up"]:
                            st["pending_up"][uid]["buf"].extend(data)
                    self.send_response(200); self.send_header("ETag", '"etag&<1>"'); self.send_header("Content-Length", "0"); self.end_headers()

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path)
                    qs = urllib.parse.parse_qs(p.query)
                    if p.path == "/oauth/qrcode/ali-s/status":
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "ali-c"}); return
                    if p.path.startswith("/cdn/"):
                        fid = p.path.rsplit("/", 1)[-1]
                        blob = blobs[fid]
                        rng = self.headers.get("Range", "")
                        st["range_by_fid"].setdefault(fid, []).append(rng)
                        start = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
                        pay = blob[start:]
                        self.send_response(206 if start > 0 else 200)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Content-Length", str(len(pay)))
                        if start > 0:
                            self.send_header("Content-Range", f"bytes {start}-{len(blob) - 1}/{len(blob)}")
                        self.end_headers()
                        if fid == "fid-chunjie" and st["pause_cj"]:
                            st["pause_cj"] = False
                            self.wfile.write(pay[:65536]); self.wfile.flush()
                            st["mid_ent"].set(); st["mid_rel"].wait(timeout=5.0); return
                        self.wfile.write(pay); return
                    if p.path == "/open/upload/get_token":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"endpoint": st["url"], "AccessKeyId": "ak", "AccessKeySecret": "sk", "SecurityToken": "sts"}}); return
                    if p.path == "/open/ufile/files":
                        if st["bad_int"]:
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": "not-an-int", "data": []}); return
                        cid, off, m = (qs.get("cid") or ["0"])[0], int((qs.get("offset") or ["0"])[0]), st["115_mode"]
                        if cid == "0":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 1, "data": [{"fn": "Root", "fc": "0", "fid": "cid-r"}]}); return
                        if cid == "d1":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 0, "data": []}); return
                        if m == "spaces":
                            items = [{"fn": " report.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}, {"fn": "report.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()}]
                        elif m == "dup":
                            items = [{"fn": "dup.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}, {"fn": "dup.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()}]
                        elif m == "fld_vs_file":
                            items = [{"fn": "docs", "fc": "0", "fid": "d1"}, {"fn": "docs", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}]
                        elif m in ("bad_count", "empty_zero"):
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": st["115_count"], "data": []}); return
                        elif m == "trunc":
                            _send_json_resp(self, 200, {"state": True, "code": 0, "count": 3, "data": ([{"fn": "a.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 10}, {"fn": "b.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 10}] if off == 0 else [])}); return
                        elif m == "bad_entry":
                            items = [st["bad_item"]]
                        else:
                            items = [{"fid": "cid-1", "fn": "Up", "fc": "0"}]
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": len(items), "data": items}); return
                    _send_json_resp(self, 404, {"code": "NotFound"})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path.startswith("/open/upload/init"):
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"status": 1, "bucket": "bkt", "object": "obj/test.bin", "pick_code": "pc-1", "callback": {"callback": "{}", "callback_var": "{}"}}}); return
                    if "uploads" in self.path:
                        xml = b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>"
                        self.send_response(200); self.send_header("Content-Type", "application/xml"); self.send_header("Content-Length", str(len(xml))); self.end_headers(); self.wfile.write(xml); return
                    if "uploadId=up-1" in self.path:
                        st["xml_bodies"].append(raw)
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "fid-1"}}); return
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-r"}}); return
                    if self.path == "/open/ufile/downurl":
                        suf = "lead" if "pc1" in raw.decode("utf-8") else "plain"
                        fid = "f1" if suf == "lead" else "f2"
                        sh = hashlib.sha1(lead_b if suf == "lead" else plain_b).hexdigest()
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {fid: {"url": f"{st['url']}/cdn/{suf}", "sha1": sh}}}); return
                    body = json.loads(raw.decode("utf-8") or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        _send_json_resp(self, 200, {"sid": "ali-s", "qrCodeUrl": "https://openapi.alipan.com/qr/s", "expires_in": 300})
                    elif self.path == "/oauth/access_token":
                        _send_json_resp(self, 200, {"access_token": "ali-t", "refresh_token": "ali-r", "expires_in": 7200})
                    elif self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "ali-owner", "nick_name": "Combined", "default_drive_id": "drv-1"})
                    elif self.path == "/adrive/v1.0/openFile/get_by_path":
                        _send_json_resp(self, 200, {"file_id": "ali-root", "type": "folder"})
                    elif self.path == "/adrive/v1.0/openFile/list":
                        pid, m = body.get("parent_file_id"), st["ali_mode"]
                        if m == "cjk":
                            if pid == "ali-root":
                                _send_json_resp(self, 200, {"items": list(st["cjk_items"]), "next_marker": ""})
                            elif pid == "fld-sub-a":
                                _send_json_resp(self, 200, {"items": [{"file_id": "fid-slash", "name": "b.bin", "type": "file", "size": len(slash_b)}], "next_marker": ""})
                            else:
                                _send_json_resp(self, 200, {"items": [], "next_marker": ""})
                        elif m == "json":
                            _send_json_resp(self, 200, {"items": [{"file_id": "fid-json", "name": "draft.json", "type": "file", "size": len(json_doc), "content_hash_name": "sha1", "content_hash": hashlib.sha1(json_doc).hexdigest()}], "next_marker": ""})
                        elif m == "autorename":
                            _send_json_resp(self, 200, {"items": [{"file_id": "dir-sync", "name": "Sync", "type": "folder"}], "next_marker": ""} if pid == "root" else {"items": list(st["remote_files"]), "next_marker": ""})
                        elif m == "spaces":
                            _send_json_resp(self, 200, {"items": [{"name": " report.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "report.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""})
                        elif m == "dup":
                            _send_json_resp(self, 200, {"items": [{"name": "dup.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "dup.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""})
                        elif m == "bad_entry":
                            _send_json_resp(self, 200, {"items": [st["bad_item"]], "next_marker": ""})
                    elif self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        fid = str(body.get("file_id") or "")
                        suf = "lead" if fid == "af1" else ("plain" if fid == "af2" else fid)
                        _send_json_resp(self, 200, {"url": f"{st['url']}/cdn/{suf}"})
                    elif self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            _send_json_resp(self, 200, {"file_id": "dir-sync", "file_name": body.get("name")}); return
                        req_n = str(body.get("name") or "notes.txt")
                        exist = {f["name"] for f in st["remote_files"]}
                        act_n = req_n
                        if act_n in exist and body.get("check_name_mode") == "auto_rename":
                            stem, dot, ext = req_n.partition("."); n = 1
                            while act_n in exist:
                                act_n = f"{stem} ({n}){dot}{ext}"; n += 1
                        fid = f"fid-{len(st['remote_files']) + len(st['pending_up']) + 1}"
                        uid = f"up-{fid}"
                        st["pending_up"][uid] = {"file_id": fid, "name": act_n, "size": int(body.get("size") or 0), "sha1": str(body.get("content_hash") or "").upper(), "buf": bytearray()}
                        _send_json_resp(self, 200, {"file_id": fid, "upload_id": uid, "file_name": act_n, "rapid_upload": False, "part_info_list": [{"part_number": 1, "upload_url": f"{st['url']}/upload/{uid}"}]})
                    elif self.path == "/adrive/v1.0/openFile/complete":
                        meta = st["pending_up"].pop(str(body.get("upload_id") or ""))
                        entry = {"file_id": meta["file_id"], "name": meta["name"], "type": "file", "size": meta["size"], "content_hash_name": "sha1", "content_hash": meta["sha1"]}
                        st["remote_files"].append(entry)
                        _send_json_resp(self, 200, entry)
                    else:
                        _send_json_resp(self, 404, {"code": "NotFound"})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), CombinedCloudHandler)
            st["url"] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            try:
                gw = RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": st["url"], "115sync": st["url"]})
                a115 = Open115TransferAdapter(api_base=st["url"], timeout_sec=4.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)
                aali = AliyunDriveOpenTransferAdapter(api_base=st["url"], timeout_sec=4.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)

                with self.subTest("115_xml_etag_escape_and_bad_int_guard"):
                    up_src = root / "up-115"; up_src.mkdir(); (up_src / "test.bin").write_bytes(b"PAYLOAD-123")
                    led115 = root / "led-115"; led115.mkdir()
                    self.assertTrue(a115.execute_upload(access_token="t", host_nas_dir=up_src, cloud_path="/Up", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=lambda k: led115 / f"{k}.json")["completed"])
                    self.assertIn(b"&amp;&lt;1&gt;", st["xml_bodies"][0])
                    self.assertEqual(ET.fromstring(st["xml_bodies"][0]).findtext("./Part/ETag"), '"etag&<1>"')
                    st["bad_int"] = True
                    with self.assertRaises(CloudProviderError) as ctx_bi:
                        a115._list_children("t", "cid-r")
                    self.assertEqual(ctx_bi.exception.reason, "provider_error")
                    st["bad_int"] = False

                with self.subTest("alipan_cjk_partial_isolation_and_draft_json"):
                    st["ali_mode"] = "cjk"
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "cjk-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw)
                    try:
                        bali.verify_and_save_app_id("cjk-app-1"); bali.poll_qr_session()
                        t_cjk = bali.create_task(name="中文防碰撞", direction="download", nas_path="/nas/pool0/u10001/data/DocsCJK", cloud_path="/Festival", schedule="manual")
                        p_s = bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="a/b.bin", content=b"1", in_nas_dir=True)
                        p_u = bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="a_b.bin", content=b"2", in_nas_dir=True)
                        self.assertNotEqual(p_s, p_u); p_s.unlink(); p_u.unlink()
                        bali.mutate_task(task_id=t_cjk["id"], action="run_now")
                        self.assertTrue(st["mid_ent"].wait(timeout=4.0))
                        docs_cjk = pool_mount / "u10001" / "data" / "DocsCJK"
                        self.assertTrue(_wait_until(lambda: any(p.is_file() and p.stat().st_size >= 65536 for p in docs_cjk.glob(".*.part")), 2.5))
                        bali.mutate_task(task_id=t_cjk["id"], action="pause")
                        time.sleep(0.1); st["mid_rel"].set(); time.sleep(0.05)
                        bali.create_tracked_partial_artifact(task_id=t_cjk["id"], filename="元旦.bin", content=b"Z" * 65536, in_nas_dir=True)
                        st["cjk_items"] = [
                            {"file_id": "fid-yuandan", "name": "元旦.bin", "type": "file", "size": len(yuandan_b), "content_hash_name": "crc64", "content_hash": "99"},
                            {"file_id": "fid-chunjie", "name": "春节.bin", "type": "file", "size": len(chunjie_b), "content_hash_name": "crc64", "content_hash": "12"},
                            {"file_id": "fld-sub-a", "name": "a", "type": "folder"},
                            {"file_id": "fid-under", "name": "a_b.bin", "type": "file", "size": len(under_b)},
                        ]
                        bali.mutate_task(task_id=t_cjk["id"], action="resume")
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == t_cjk["id"])["serverConfirmedCompleted"], 5.0))
                        self.assertEqual((st["range_by_fid"]["fid-yuandan"], (docs_cjk / "元旦.bin").read_bytes()), ([""], yuandan_b))
                        self.assertIn("bytes=65536-", st["range_by_fid"]["fid-chunjie"])
                        self.assertEqual(((docs_cjk / "春节.bin").read_bytes(), (docs_cjk / "a" / "b.bin").read_bytes(), (docs_cjk / "a_b.bin").read_bytes()), (chunjie_b, slash_b, under_b))

                        st["ali_mode"] = "json"
                        t_js = bali.create_task(name="JSON", direction="download", nas_path="/nas/pool0/u10001/data/DocsJSON", cloud_path="/Cfg", schedule="manual")
                        bali.mutate_task(task_id=t_js["id"], action="run_now")
                        self.assertTrue(_wait_until(lambda: next(t for t in bali.get_status()["tasks"] if t["id"] == t_js["id"])["serverConfirmedCompleted"], 4.0))
                        self.assertEqual((pool_mount / "u10001" / "data" / "DocsJSON" / "draft.json").read_bytes(), json_doc)
                    finally:
                        st["mid_rel"].set()
                        bali.close()

                with self.subTest("alipan_auto_rename_file_id_dedup"):
                    st["ali_mode"] = "autorename"
                    st_ar = root / "ali-ar-st"; st_ar.mkdir()
                    note_f = pool_mount / "u10001" / "data" / "AutoRenameDocs" / "notes.txt"
                    run_ar = lambda: gw.execute_resumable_sync(provider_id="aliyundrivesync", app_id="a", access_token="ali-t", direction="upload", host_nas_dir=note_f.parent, cloud_path="/Sync", resume_offset_bytes=0, partial_file_factory=lambda n: st_ar / n, progress_callback=lambda *_: True, upload_state_factory=lambda k: st_ar / f"{k}.json")
                    run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt"])
                    note_f.write_bytes(b"v2-notes-updated"); run_ar(); run_ar(); run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt", "notes (1).txt"])
                    st["remote_files"][:] = [f for f in st["remote_files"] if f["file_id"] != "fid-2"]
                    run_ar()
                    self.assertEqual([f["name"] for f in st["remote_files"]], ["notes.txt", "notes (1).txt"])

                with self.subTest("spaces_path_conflict_and_ledger_preservation"):
                    st["115_mode"], st["ali_mode"] = "spaces", "spaces"
                    for idx, (adp, tok) in enumerate(((a115, "t115"), (aali, "tali"))):
                        d_dst, p_dst = root / f"sp-d-{idx}", root / f"sp-p-{idx}"
                        d_dst.mkdir(); p_dst.mkdir()
                        res_sp = adp.execute_download(access_token=tok, host_nas_dir=d_dst, cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r, pd=p_dst: pd / (hashlib.sha1(r.encode()).hexdigest()[:12] + ".part"), progress_callback=lambda *_: True, upload_state_factory=lambda k, pd=p_dst: pd / f"{hashlib.sha1(k.encode()).hexdigest()[:12]}.json")
                        self.assertEqual((res_sp, (d_dst / " report.txt").read_bytes(), (d_dst / "report.txt").read_bytes()), ({"completed": True, "transferredBytes": 8}, lead_b, plain_b))

                    for m115 in ("dup", "fld_vs_file"):
                        st["115_mode"] = m115
                        with self.assertRaises(SecurityBoundaryError) as ctx_c:
                            a115.execute_download(access_token="t115", host_nas_dir=root / "sp-d-0", cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r: root / "sp-p-0" / f"{r}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k: root / "sp-p-0" / f"{k}.j")
                        self.assertEqual(ctx_c.exception.code, "CLOUD_PATH_CONFLICT")
                    st["ali_mode"] = "dup"
                    with self.assertRaises(SecurityBoundaryError) as ctx_ac:
                        aali.execute_download(access_token="tali", host_nas_dir=root / "sp-d-1", cloud_path="/Docs", resume_offset_bytes=0, partial_file_factory=lambda r: root / "sp-p-1" / f"{r}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k: root / "sp-p-1" / f"{k}.j")
                    self.assertEqual(ctx_ac.exception.code, "CLOUD_PATH_CONFLICT")

                    guard = TransferIoGuard()
                    led_g = root / "led-guard"; led_g.mkdir()
                    fac_g = lambda k: led_g / f"{k}.json"
                    exp_comp = {"keep.txt": {"size": 4, "sha1": "a" * 40}}
                    self.assertTrue(guard.save_transfer_ledger({"direction": "download", "completedFiles": exp_comp}, upload_state_factory=fac_g))
                    empty_dst = root / "empty-dst"; empty_dst.mkdir()

                    st["115_mode"] = "bad_count"
                    for bad_c in (2, None, "", "0.5", -1, True):
                        st["115_count"] = bad_c
                        with self.assertRaises(CloudProviderError) as ctx_bc:
                            a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual((ctx_bc.exception.reason, guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles")), ("provider_error", exp_comp))
                    st["115_mode"] = "trunc"
                    with self.assertRaises(CloudProviderError):
                        a115._list_children("t115", "cid-r")

                    st["115_mode"] = "bad_entry"
                    for bad_115 in ({"fn": "d.txt", "fid": "f1", "pc": "p1", "fs": 10}, {"fn": "d.txt", "fc": "2", "fid": "f1", "pc": "p1", "fs": 10}, {"fn": "d.txt", "fc": True, "fid": "f1", "pc": "p1", "fs": 10}):
                        st["bad_item"] = bad_115
                        with self.assertRaises(CloudProviderError):
                            a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles"), exp_comp)
                    st["ali_mode"] = "bad_entry"
                    for bad_ali in ({"name": "d.txt", "file_id": "a1", "size": 10}, {"name": "d.txt", "file_id": "a1", "type": "symlink", "size": 10}, "not-a-dict"):
                        st["bad_item"] = bad_ali
                        with self.assertRaises(CloudProviderError):
                            aali.execute_download(access_token="tali", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard)
                        self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g).get("completedFiles"), exp_comp)

                    st["115_mode"], st["115_count"] = "empty_zero", "0"
                    self.assertEqual(a115.execute_download(access_token="t115", host_nas_dir=empty_dst, cloud_path="/Root", resume_offset_bytes=0, progress_callback=lambda *_: True, upload_state_factory=fac_g, partial_file_factory=lambda k: root / f"{k}.part", io_guard=guard), {"completed": True, "transferredBytes": 0})
                    self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac_g), {})
            finally:
                srv.shutdown()
                srv.server_close()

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
                    b115 = CloudSyncBackend(provider_id="115sync", state_dir=root / "r115", pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"115sync": srv_u, "115sync_qrcode": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.04)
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
                    bali = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=root / "rali", pool_mount=pool_mount, owner_id="u10001", gateway=RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u}), wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=0.05)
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

    def test_rotating_refresh_token_persist_failure_survival(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Documents").mkdir(parents=True)
            now_sec = [1_795_300_000.0]
            st_rot = root / "rot-st"
            fail_wr, valid_acc = [False], {"acc-1"}
            rot_map = {"ref-1": ("acc-2", "ref-2"), "ref-2": ("acc-3", "ref-3")}
            consumed, probes, refs, sync_toks = set(), [], [], []
            sync_ent = threading.Event()
            real_wb = cs_mod._write_bounded_private_json

            class RotGw(StubCloudGateway):
                def probe_account_health(self, _p: str, _a: str, tok: str) -> dict[str, Any]:
                    probes.append(tok)
                    if tok not in valid_acc:
                        raise CloudProviderError("auth_expired", "expired")
                    return {"ok": True}

                def refresh_access_token(self, _p: str, _a: str, rt: str) -> dict[str, Any]:
                    refs.append(rt)
                    if rt in consumed or rt not in rot_map:
                        raise CloudProviderError("auth_expired", "replayed")
                    consumed.add(rt); na, nr = rot_map[rt]; valid_acc.clear(); valid_acc.add(na)
                    return {"accessToken": na, "refreshToken": nr, "expiresInSec": 7200}

                def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                    tok = kw["access_token"]; sync_toks.append(tok)
                    if tok not in valid_acc:
                        fail_wr[0] = True; sync_ent.set(); raise CloudProviderError("auth_expired", "expired")
                    kw["progress_callback"](100, 1024, True)
                    return {"aborted": False, "completedBytes": 1024, "remoteConfirmed": True}

            rgw = RotGw()
            with mock.patch("hub.services.cloudsync_service._write_bounded_private_json", side_effect=lambda *a, **k: (_ for _ in ()).throw(OSError("full")) if fail_wr[0] else real_wb(*a, **k)):
                br = CloudSyncBackend(provider_id="115sync", state_dir=st_rot, pool_mount=pool_mount, owner_id="u10001", gateway=rgw, wall_clock=lambda: now_sec[0], start_workers=True, scheduler_poll_sec=60.0)
                try:
                    _connect_stub(br, rgw, account_id="rot-a", access_token="acc-1", refresh_token="ref-1")
                    valid_acc.discard("acc-1"); fail_wr[0] = True
                    with self.assertRaises(SecurityBoundaryError) as ctx_tp:
                        br.check_connection_health()
                    self.assertEqual((ctx_tp.exception.code, ctx_tp.exception.status, br.get_status()["tokenPersistPending"], refs), ("TOKEN_PERSIST_FAILED", 503, True, ["ref-1"]))
                    fail_wr[0] = False
                    st_rec = br.check_connection_health()
                    self.assertEqual((st_rec["tokenPersistPending"], probes[-1], refs), (False, "acc-2", ["ref-1"]))
                    t_rot = br.create_task(name="Rot", direction="download", nas_path="/nas/pool0/u10001/data/Documents", cloud_path="/Rot", schedule="1h")
                    valid_acc.discard("acc-2")
                    br.mutate_task(task_id=t_rot["id"], action="run_now")
                    self.assertTrue(sync_ent.wait(timeout=3.0))
                    self.assertTrue(_wait_until(lambda: br.get_status()["tokenPersistPending"] and br.get_status()["tasks"][0]["status"] == "paused", 3.0))
                    fail_wr[0] = False
                    now_sec[0] += 3605.0
                    br.tick_scheduler()
                    self.assertTrue(_wait_until(lambda: br.get_status()["tasks"][0]["serverConfirmedCompleted"] and not br.get_status()["tokenPersistPending"], 3.0))
                    self.assertEqual((sync_toks[-1], refs), ("acc-3", ["ref-1", "ref-2"]))
                finally:
                    br.close()

            br2 = CloudSyncBackend(provider_id="115sync", state_dir=st_rot, pool_mount=pool_mount, owner_id="u10001", gateway=rgw, start_workers=False)
            try:
                self.assertEqual((br2.check_connection_health()["tokenPersistPending"], probes[-1]), (False, "acc-3"))
            finally:
                br2.close()

    def test_open_part_writer_fifo_closes_fd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_root = Path(tmp) / "nas" / "pool0" / "u10001" / "data" / "BigDownloads"
            save_root.mkdir(parents=True)
            guard = TransferIoGuard()
            with guard.open_part_writer(save_root / "c.part", save_root / "c.bin", save_root=save_root, rel_posix="c.bin") as pfh:
                assert pfh is not None
                pfh.write(b"HI"); pfh.seek(0); self.assertEqual(pfh.read(), b"HI")
            opened_f, closed_f = [], []
            o_open, o_close = os.open, os.close
            with (
                mock.patch("hub.services.cloudsync_service.os.open", side_effect=lambda p, f, m=0o777: (fd := o_open(p, f, m), opened_f.append(fd), fd)[2]),
                mock.patch("hub.services.cloudsync_service.os.close", side_effect=lambda fd: (closed_f.append(fd), o_close(fd))[1]),
                mock.patch("hub.services.cloudsync_service.os.fstat", return_value=mock.Mock(st_mode=stat.S_IFIFO | 0o600)),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_fifo:
                    with guard.open_part_writer(save_root / "c.part", save_root / "c.bin", save_root=save_root, rel_posix="c.bin"):
                        pass
                self.assertEqual((ctx_fifo.exception.code, closed_f), ("SYMLINK_FORBIDDEN", opened_f))

    def test_pool_staging_coalesced_progress_and_wipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            flash_st = root / "data-emmc" / "115-state"
            stub_gateway = StubCloudGateway()
            bm = CloudSyncBackend(provider_id="115sync", state_dir=flash_st, pool_mount=pool_mount, owner_id="u10001", gateway=stub_gateway, start_workers=False)
            try:
                ep = _connect_stub(bm, stub_gateway, account_id="uid-100")["sessionEpoch"]
                tm = bm.create_task(name="PoolStage", direction="download", nas_path="/nas/pool0/u10001/data/MediaLibrary", cloud_path="/Archive", schedule="manual")
                part_p = bm.create_tracked_partial_artifact(task_id=tm["id"], filename="large.iso", content=b"partial-iso-payload", in_nas_dir=False)
                self.assertTrue(str(part_p.resolve()).startswith(str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())))
                self.assertEqual(list(flash_st.rglob("*.part")), [])

                p_cnt = [0]
                orig_pm = bm._persist_locked
                with mock.patch.object(bm, "_persist_locked", side_effect=lambda: (p_cnt.__setitem__(0, p_cnt[0] + 1), orig_pm())[1]):
                    for step in range(1, 81):
                        self.assertTrue(bm.update_worker_progress(worker_epoch=ep, account_id="uid-100", task_id=tm["id"], percent=min(95, step), offset_bytes=step * 65536))
                self.assertEqual(bm.get_status()["tasks"][0]["checkpointOffsetBytes"], 80 * 65536)
                self.assertLessEqual(p_cnt[0], 2)
                out_w = bm.logout_active_account(wipe_local_data=True, expected_account_id="uid-100", expected_session_epoch=ep)
                self.assertEqual((out_w["reconciliationStatus"], part_p.exists()), ("confirmed_logged_out", False))
            finally:
                bm.close()

    def test_cdn_download_coalesced_flush_range_resume_and_close_persist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "BigDownloads").mkdir(parents=True)
            p4m = (b"4MIB-" * ((4 * 1024 * 1024) // 5 + 1))[: 4 * 1024 * 1024]
            p2m = (b"2MIB-" * ((2 * 1024 * 1024) // 5 + 1))[: 2 * 1024 * 1024]
            act_f = {"name": "big4m.bin", "pay": p4m, "sha1": hashlib.sha1(p4m).hexdigest().upper()}
            mode, mid_ent, rel_st, srv_u = ["fast"], threading.Event(), threading.Event(), [""]
            ranges: list[str] = []

            class CdnHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    p = urllib.parse.urlsplit(self.path).path
                    if p == "/open/ufile/files":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": 1, "data": [{"fid": "fb", "fc": "1", "fn": act_f["name"], "fs": len(act_f["pay"]), "pc": "pc1", "sha1": act_f["sha1"], "fta": "1"}]})
                    elif p == "/cdn/big":
                        data = act_f["pay"]; rng = self.headers.get("Range", ""); ranges.append(rng)
                        st_off = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
                        sl = data[st_off:]
                        self.send_response(206 if st_off > 0 else 200); self.send_header("Content-Type", "application/octet-stream"); self.send_header("Content-Length", str(len(sl)))
                        if st_off > 0:
                            self.send_header("Content-Range", f"bytes {st_off}-{len(data)-1}/{len(data)}")
                        self.end_headers()
                        if mode[0] == "fast":
                            self.wfile.write(sl); return
                        sent = 0
                        while sent < len(sl):
                            try:
                                self.wfile.write(sl[sent : sent + 65536]); self.wfile.flush()
                            except OSError:
                                break
                            sent += 65536
                            if sent >= 512 * 1024:
                                mid_ent.set(); rel_st.wait(timeout=3.0); time.sleep(0.02)
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-b"}})
                    elif self.path == "/open/ufile/downurl":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"fb": {"file_name": act_f["name"], "file_size": len(act_f["pay"]), "pick_code": "pc1", "sha1": act_f["sha1"], "url": {"url": f"{srv_u[0]}/cdn/big"}}}})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), CdnHandler)
            srv_u[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            gw_h = RealHttpCloudProviderGateway(timeout_sec=3.0, api_base_overrides={"115sync": srv_u[0]})
            co_st = root / "co-st"
            b = CloudSyncBackend(provider_id="115sync", state_dir=co_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw_h, start_workers=True, scheduler_poll_sec=60.0)
            try:
                with mock.patch.object(gw_h, "verify_and_start_device_auth", return_value={"qrCodeToken": "q", "qrUrl": "https://115.example/q", "expiresInSec": 180}), mock.patch.object(gw_h, "poll_device_auth", return_value={"status": "authorized", "accountId": "115-big", "accountName": "Big", "accessToken": "tok"}):
                    b.verify_and_save_app_id("115-open-884210"); b.poll_qr_session()

                with self.subTest("4mib_download_coalesces_progress_persists"):
                    t4m = b.create_task(name="4MiB", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CloudBig", schedule="manual")
                    p_cnts, pr_cnts, pr_pers = [0], [0], [0]
                    op, ou = b._persist_locked, b.update_worker_progress
                    with mock.patch.object(b, "_persist_locked", side_effect=lambda: (p_cnts.__setitem__(0, p_cnts[0] + 1), op())[1]), mock.patch.object(b, "update_worker_progress", side_effect=lambda **kw: (pr_cnts.__setitem__(0, pr_cnts[0] + 1), pr_pers.__setitem__(0, pr_pers[0] + (1 if kw.get("persist", True) else 0)), ou(**kw))[2]):
                        b.mutate_task(task_id=t4m["id"], action="run_now")
                        self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == t4m["id"])["serverConfirmedCompleted"], 8.0))
                    self.assertGreaterEqual(pr_cnts[0], 64); self.assertLessEqual(pr_pers[0], 4); self.assertLessEqual(p_cnts[0], 12)
                    self.assertEqual((pool_mount / "u10001" / "data" / "BigDownloads" / "big4m.bin").read_bytes(), p4m)

                with self.subTest("mid_transfer_pause_and_range_resume"):
                    act_f = {"name": "big2m_p.bin", "pay": p2m, "sha1": hashlib.sha1(p2m).hexdigest().upper()}
                    mode[0] = "pause_mid"; mid_ent.clear(); rel_st.clear(); ranges.clear()
                    tp = b.create_task(name="2MiB-P", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CP", schedule="manual")
                    b.mutate_task(task_id=tp["id"], action="run_now")
                    self.assertTrue(mid_ent.wait(timeout=4.0))
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])["checkpointOffsetBytes"] >= 512 * 1024, 3.0))
                    b.mutate_task(task_id=tp["id"], action="pause"); rel_st.set()
                    pv = next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])
                    self.assertEqual(pv["status"], "paused")
                    mode[0] = "fast"; b.mutate_task(task_id=tp["id"], action="resume")
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tp["id"])["serverConfirmedCompleted"], 8.0))
                    self.assertTrue(any(pv["checkpointOffsetBytes"] <= int(r.split("=")[1].split("-")[0]) < len(p2m) for r in ranges if r.startswith("bytes=")))

                with self.subTest("graceful_close_flushes_dirty_checkpoint"):
                    act_f = {"name": "big2m_c.bin", "pay": p2m, "sha1": hashlib.sha1(p2m).hexdigest().upper()}
                    mode[0] = "close_mid"; mid_ent.clear(); rel_st.clear()
                    tc = b.create_task(name="2MiB-C", direction="download", nas_path="/nas/pool0/u10001/data/BigDownloads", cloud_path="/CC", schedule="manual")
                    b.mutate_task(task_id=tc["id"], action="run_now")
                    self.assertTrue(mid_ent.wait(timeout=4.0))
                    self.assertTrue(_wait_until(lambda: next(t for t in b.get_status()["tasks"] if t["id"] == tc["id"])["checkpointOffsetBytes"] >= 512 * 1024, 3.0))
                    rel_st.set(); b.close()
                    br = CloudSyncBackend(provider_id="115sync", state_dir=co_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw_h, start_workers=False)
                    try:
                        rt = next(t for t in br.get_status()["tasks"] if t["id"] == tc["id"])
                        self.assertEqual(rt["status"], "paused"); self.assertGreaterEqual(rt["checkpointOffsetBytes"], 512 * 1024)
                    finally:
                        br.close()
            finally:
                rel_st.set(); b.close(); srv.shutdown(); srv.server_close()

    def test_sharded_transfer_ledger_over_1mib_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            led_dir = root / "direct-ledger"; led_dir.mkdir()
            fac = lambda k: led_dir / f"task-lg-{k}.upload-session.json"
            guard = TransferIoGuard()
            sha1_p = hashlib.sha1(b"photo").hexdigest().upper()
            photos = {f"DCIM/2026-11/Album_{i // 100:03d}/IMG_20261113_{i:06d}_{'X' * 120}.JPG": {"size": 4096, "sha1": sha1_p} for i in range(5500)}
            self.assertTrue(guard.save_transfer_ledger({"direction": "upload", "completedFiles": photos, "partialFiles": []}, upload_state_factory=fac))
            self.assertGreater(sum(p.stat().st_size for p in led_dir.glob("*.upload-session.json")), 1_200_000)
            self.assertEqual(guard.read_transfer_ledger(upload_state_factory=fac)["completedFiles"], photos)

            small_dir = root / "small-cap"; small_dir.mkdir()
            sg = TransferIoGuard(max_state_bytes=16384)
            sf = lambda k: small_dir / f"{k}.json"
            valid_sm = {f"A/I_{i:04d}.JPG": {"size": 128, "sha1": sha1_p} for i in range(30)}
            self.assertTrue(sg.save_transfer_ledger({"direction": "upload", "completedFiles": valid_sm}, upload_state_factory=sf))
            with self.assertRaises(SecurityBoundaryError) as ctx_fl:
                sg.save_transfer_ledger({"direction": "upload", "completedFiles": photos}, upload_state_factory=sf)
            self.assertEqual((ctx_fl.exception.code, sg.read_transfer_ledger(upload_state_factory=sf)["completedFiles"]), ("FILE_TOO_LARGE", valid_sm))

            with self.subTest("committed_manifest_migrates_legacy_sha1_scope_on_save"):
                man_dir = root / "manifest-mig"
                man_dir.mkdir()
                mf = lambda k: man_dir / f"{k}.json"
                c_path, r_id = "/Legacy/Album", "115:9988"
                legacy_scope = hashlib.sha1(c_path.encode("utf-8")).hexdigest()[:16]
                new_scope = hashlib.sha256(c_path.encode("utf-8")).hexdigest()[:16]
                cm_dir = man_dir / ".committed_manifests"
                cm_dir.mkdir(parents=True)
                legacy_files = {"01.jpg": {"size": 10, "sha1": sha1_p}}
                shard_idx = cs_mod._ledger_shard_index("01.jpg")
                (cm_dir / f"{legacy_scope}-s{shard_idx:02x}.manifest.json").write_text(
                    json.dumps({"completedFiles": legacy_files}), encoding="utf-8"
                )
                (cm_dir / f"{legacy_scope}-header.manifest.json").write_text(
                    json.dumps({"version": 2, "cloudPath": c_path, "targetRootId": r_id, "shards": [shard_idx]}),
                    encoding="utf-8",
                )
                self.assertEqual(guard.read_committed_upload_manifest(cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf), legacy_files)
                updated_files = {**legacy_files, "02.jpg": {"size": 20, "sha1": sha1_p}}
                self.assertTrue(guard.save_committed_upload_manifest(updated_files, cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf))
                self.assertEqual(guard.read_committed_upload_manifest(cloud_path=c_path, target_root_id=r_id, upload_state_factory=mf), updated_files)
                self.assertTrue((cm_dir / f"{new_scope}-header.manifest.json").is_file())
                self.assertFalse((cm_dir / f"{legacy_scope}-header.manifest.json").exists())
                self.assertFalse((cm_dir / f"{legacy_scope}-s{shard_idx:02x}.manifest.json").exists())

    def test_large_over_1mib_sharded_migration_and_sha1_resume_revalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            sub1, sub2 = "Autumn_Archive_Series", "FullFrame_RAW_Seq"
            album = pool_mount / "u10001" / "data" / "LargeAlbum" / sub1 / sub2
            album.mkdir(parents=True)
            pay = b"RAW-PHOTO-16BYTE"; pay_sha1 = hashlib.sha1(pay).hexdigest().upper()
            long_drv, long_fld = "drv-" + "D" * 180, "fld-" + "P" * 180
            n_files = 2300
            pre_map: dict[str, dict[str, Any]] = {}
            remote_items: list[dict[str, Any]] = []
            for idx in range(n_files):
                fn = f"Pano_{idx:05d}_{'M' * 40}.ARW"
                (album / fn).write_bytes(pay)
                pre_map[f"{sub1}/{sub2}/{fn}"] = {"size": len(pay), "sha1": pay_sha1, "driveId": long_drv, "parentDirId": long_fld}
                remote_items.append({"file_id": f"pf-{idx}", "parent_file_id": long_fld, "name": fn, "type": "file", "size": len(pay), "content_hash_name": "sha1", "content_hash": pay_sha1.lower()})
            tail_pay, head_pay = b"TAIL-IMG", b"HEAD-IMG"
            (album / "zzz-tail.arw").write_bytes(tail_pay)

            up_names, up_blobs, up_bufs, up_n, up_p = [], {}, {}, {}, {}
            lg_by_p: dict[str, list[dict[str, Any]]] = {long_fld: remote_items}
            tail_ent, tail_rel, block_tail, seq, srv_u = threading.Event(), threading.Event(), [True], [0], [""]
            dl_f1, dl_f2, fail_dl2 = b"GOOD_001", b"GOOD_002", [True]
            dl_s1, dl_s2 = hashlib.sha1(dl_f1).hexdigest(), hashlib.sha1(dl_f2).hexdigest()

            class LedgerAndResumeHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_PUT(self) -> None:
                    chunk = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                    _, _, _, uid, ps = urllib.parse.urlsplit(self.path).path.split("/", 4)
                    up_bufs.setdefault(uid, {})[int(ps)] = chunk
                    self.send_response(200); self.send_header("Content-Length", "0"); self.end_headers()

                def do_GET(self) -> None:
                    if self.path == "/oauth/qrcode/lg-s/status":
                        _send_json_resp(self, 200, {"status": "LoginSuccess", "authCode": "lg-c"})
                    elif self.path.startswith("/open/ufile/files"):
                        _send_json_resp(self, 200, {"state": True, "code": 0, "count": 2, "data": [{"fid": "115-f1", "fn": "a.bin", "fc": "1", "fs": 8, "pc": "pc1", "sha1": dl_s1.upper()}, {"fid": "115-f2", "fn": "b.bin", "fc": "1", "fs": 8, "pc": "pc2", "sha1": dl_s2.upper()}]})
                    elif self.path in ("/cdn/f1", "/cdn/f2"):
                        if self.path == "/cdn/f2" and fail_dl2[0]:
                            self.send_response(503); self.send_header("Content-Length", "0"); self.end_headers(); return
                        p_bytes = dl_f1 if self.path == "/cdn/f1" else dl_f2
                        self.send_response(200); self.send_header("Content-Length", str(len(p_bytes))); self.end_headers(); self.wfile.write(p_bytes)
                    else:
                        _send_json_resp(self, 404, {})

                def do_POST(self) -> None:
                    raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8")
                    if self.path == "/open/folder/get_info":
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {"file_id": "cid-dl"}}); return
                    if self.path == "/open/ufile/downurl":
                        p1 = "pc1" in raw; fid = "115-f1" if p1 else "115-f2"; sh = dl_s1 if p1 else dl_s2
                        _send_json_resp(self, 200, {"state": True, "code": 0, "data": {fid: {"url": {"url": f"{srv_u[0]}/cdn/{'f1' if p1 else 'f2'}"}, "sha1": sh}}}); return
                    body = json.loads(raw or "{}")
                    if self.path == "/oauth/authorize/qrcode":
                        _send_json_resp(self, 200, {"sid": "lg-s", "qrCodeUrl": "https://openapi.alipan.com/qr/lg", "expires_in": 300})
                    elif self.path == "/oauth/access_token":
                        _send_json_resp(self, 200, {"access_token": "lg-tok", "refresh_token": "lg-ref", "expires_in": 7200})
                    elif self.path == "/adrive/v1.0/user/getDriveInfo":
                        _send_json_resp(self, 200, {"user_id": "lg-owner", "nick_name": "LG", "default_drive_id": long_drv})
                    elif self.path == "/adrive/v1.0/openFile/get_by_path":
                        _send_json_resp(self, 200, {"file_id": "ali-dir", "type": "folder"})
                    elif self.path == "/adrive/v1.0/openFile/list":
                        pid = str(body.get("parent_file_id") or "")
                        if pid in ("ali-dir", "root"):
                            _send_json_resp(self, 200, {"items": [{"file_id": "af1", "name": "a.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s1.upper()}, {"file_id": "af2", "name": "b.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s2.upper()}], "next_marker": ""})
                        else:
                            items = lg_by_p.get(pid, []); off = int(body.get("marker") or "0"); lim = int(body.get("limit") or 200)
                            _send_json_resp(self, 200, {"items": items[off : off + lim], "next_marker": str(off + lim) if off + lim < len(items) else ""})
                    elif self.path == "/adrive/v1.0/openFile/getDownloadUrl":
                        _send_json_resp(self, 200, {"url": f"{srv_u[0]}/cdn/{'f1' if body.get('file_id') == 'af1' else 'f2'}"})
                    elif self.path == "/adrive/v1.0/openFile/create":
                        if body.get("type") == "folder":
                            _send_json_resp(self, 200, {"file_id": f"fld-{body.get('name')}" if body.get("name") != sub2 else long_fld, "type": "folder"}); return
                        fn = str(body.get("name") or "")
                        if fn == "zzz-tail.arw" and block_tail[0]:
                            block_tail[0] = False; tail_ent.set(); tail_rel.wait(timeout=5.0)
                        seq[0] += 1; fid, uid = f"f-{seq[0]}", f"u-{seq[0]}"
                        up_n[uid], up_p[uid] = fn, str(body.get("parent_file_id") or "")
                        _send_json_resp(self, 200, {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": [{"part_number": p["part_number"], "upload_url": f"{srv_u[0]}/oss-lg/up/{uid}/{p['part_number']}"} for p in body.get("part_info_list", [])]})
                    elif self.path == "/adrive/v1.0/openFile/complete":
                        uid = str(body.get("upload_id") or ""); fn = up_n[uid]
                        blob = b"".join(v for _, v in sorted(up_bufs[uid].items()))
                        up_names.append(fn); up_blobs[fn] = blob
                        lg_by_p.setdefault(up_p[uid], []).append({"file_id": str(body["file_id"]), "parent_file_id": up_p[uid], "name": fn, "type": "file", "size": len(blob), "content_hash_name": "sha1", "content_hash": hashlib.sha1(blob).hexdigest()})
                        _send_json_resp(self, 200, {"file_id": body["file_id"], "name": fn})
                    else:
                        _send_json_resp(self, 404, {})

            srv = ThreadingHTTPServer(("127.0.0.1", 0), LedgerAndResumeHandler)
            srv_u[0] = f"http://127.0.0.1:{srv.server_address[1]}"
            start_test_server(srv)
            lg_st = root / "lg-ali-st"
            gw = RealHttpCloudProviderGateway(timeout_sec=4.0, api_base_overrides={"aliyundrivesync": srv_u[0], "115sync": srv_u[0]})
            try:
                with self.subTest("v1_to_v2_16_shard_migration_and_head_insert"):
                    b1 = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
                    try:
                        b1.verify_and_save_app_id("lg-app-1"); b1.poll_qr_session()
                        t_lg = b1.create_task(name="Over1MiB", direction="upload", nas_path="/nas/pool0/u10001/data/LargeAlbum", cloud_path="/AliB", schedule="manual")
                        p_dir = lg_st / "accounts" / b1._account_storage_slug("lg-owner") / "partials"
                        p_dir.mkdir(parents=True, exist_ok=True)
                        raw_1m = (json.dumps({"direction": "upload", "completedFiles": pre_map, "partialFiles": []}) + "\n").encode("utf-8")
                        self.assertGreater(len(raw_1m), 1_100_000)
                        atomic_write_private_bytes(p_dir / f"{t_lg['id']}-__transfer_ledger__.upload-session.json", raw_1m, mode=0o600)
                        b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="lg-owner", task_id=t_lg["id"], percent=99, offset_bytes=n_files * len(pay))
                        b1.mutate_task(task_id=t_lg["id"], action="pause")
                    finally:
                        b1.close()

                    (pool_mount / "u10001" / "data" / "LargeAlbum" / "00-head.arw").write_bytes(head_pay)
                    b2 = CloudSyncBackend(provider_id="aliyundrivesync", state_dir=lg_st, pool_mount=pool_mount, owner_id="u10001", gateway=gw)
                    try:
                        b2.mutate_task(task_id=t_lg["id"], action="resume")
                        self.assertTrue(tail_ent.wait(timeout=8.0))
                        self.assertEqual(up_names, ["00-head.arw"])
                        shards = list(p_dir.glob(f"{t_lg['id']}-__transfer_ledger*.upload-session.json"))
                        self.assertEqual(len(shards), 17)
                        self.assertGreater(sum(p.stat().st_size for p in shards), 1_100_000)
                        b2.mutate_task(task_id=t_lg["id"], action="pause"); tail_rel.set(); time.sleep(0.1)
                        b2.mutate_task(task_id=t_lg["id"], action="resume")
                        self.assertTrue(_wait_until(lambda: next(t for t in b2.get_status()["tasks"] if t["id"] == t_lg["id"])["serverConfirmedCompleted"], 8.0))
                        self.assertEqual((up_names, up_blobs["00-head.arw"], up_blobs["zzz-tail.arw"], list(lg_st.rglob("*.upload-session.json"))), (["00-head.arw", "zzz-tail.arw"], head_pay, tail_pay, []))
                    finally:
                        tail_rel.set(); b2.close()

                for prov in ("115sync", "aliyundrivesync"):
                    with self.subTest("sha1_corrupt_resume_revalidation", provider=prov):
                        dd, sd = root / f"{prov}-dd", root / f"{prov}-sd"
                        dd.mkdir(); sd.mkdir()
                        fail_dl2[0] = True
                        with self.assertRaises(CloudProviderError):
                            gw.execute_resumable_sync(provider_id=prov, app_id="a", access_token="t", direction="download", host_nas_dir=dd, cloud_path="/R", resume_offset_bytes=0, partial_file_factory=lambda n, s=sd: s / f"{n}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k, s=sd: s / f"{k}.j")
                        (dd / "a.bin").write_bytes(b"CORRUPT!")
                        fail_dl2[0] = False
                        self.assertTrue(gw.execute_resumable_sync(provider_id=prov, app_id="a", access_token="t", direction="download", host_nas_dir=dd, cloud_path="/R", resume_offset_bytes=8, partial_file_factory=lambda n, s=sd: s / f"{n}.p", progress_callback=lambda *_: True, upload_state_factory=lambda k, s=sd: s / f"{k}.j", conflict_policy="overwrite")["completed"])
                        self.assertEqual(((dd / "a.bin").read_bytes(), (dd / "b.bin").read_bytes()), (dl_f1, dl_f2))
            finally:
                tail_rel.set(); srv.shutdown(); srv.server_close()

    def test_restart_recovers_zombie_transfers_and_ticks_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            for d in ("Photos", "Docs", "Downloads"):
                (data_root / d).mkdir(parents=True)
            (data_root / "Photos" / "keep.jpg").write_bytes(b"img-1")
            now_s = [1_795_100_000.0]
            res_offs: list[int] = []

            class RecGw(StubCloudGateway):
                def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                    res_offs.append(kw["resume_offset_bytes"])
                    kw["progress_callback"](100, kw["resume_offset_bytes"] + 4096, True)
                    return {"completed": True, "transferredBytes": kw["resume_offset_bytes"] + 4096}

            gw1 = StubCloudGateway()
            st_rec = root / "rec-st"
            b1 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=gw1, wall_clock=lambda: now_s[0], start_workers=False)
            try:
                _connect_stub(b1, gw1, account_id="a-rec")
                t_inf = b1.create_task(name="Inf", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/P", schedule="15m")
                t_cnf = b1.create_task(name="Cnf", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/D", schedule="manual")
                t_up = b1.create_task(name="UP", direction="upload", nas_path="/nas/pool0/u10001/data/Downloads", cloud_path="/DL", schedule="1h")
                b1.mutate_task(task_id=t_up["id"], action="pause")
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_inf["id"], percent=45, offset_bytes=65536)
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_cnf["id"], percent=100, offset_bytes=131072, remote_confirmed=False)
            finally:
                b1.close()

            b2 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=RecGw(), wall_clock=lambda: now_s[0], start_workers=True, scheduler_poll_sec=0.05)
            try:
                boot_m = {t["id"]: t for t in b2.get_status()["tasks"]}
                self.assertEqual((boot_m[t_inf["id"]]["status"], boot_m[t_inf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["status"], boot_m[t_cnf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["serverConfirmedCompleted"]), ("paused", 65536, "paused", 131072, False))
                now_s[0] += 905.0
                self.assertTrue(_wait_until(lambda: {t["id"]: t for t in b2.get_status()["tasks"]}[t_inf["id"]]["serverConfirmedCompleted"], 3.0))
                self.assertEqual((res_offs, {t["id"]: t for t in b2.get_status()["tasks"]}[t_up["id"]]["status"]), ([65536], "paused"))
            finally:
                b2.close()

    def test_source_missing_task_io_busy_and_offline_pool_cleanup_deferral(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Docs").mkdir(parents=True)
            mounted = [True]
            gw_real = RealHttpCloudProviderGateway(timeout_sec=2.0)
            bo = CloudSyncBackend(provider_id="115sync", state_dir=root / "off-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_real, require_pool_ready=True, require_pool_mount=True, mount_checker=lambda _p: mounted[0], start_workers=False)
            try:
                with mock.patch.object(gw_real, "verify_and_start_device_auth", return_value={"qrCodeToken": "qo", "qrUrl": "https://115.example/qo", "expiresInSec": 180}), mock.patch.object(gw_real, "poll_device_auth", return_value={"status": "authorized", "accountId": "a-off", "accountName": "Off", "accessToken": "to"}):
                    bo.verify_and_save_app_id("115-open-884210"); bo.poll_qr_session()
                with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                    bo.create_task(name="Typo", direction="upload", nas_path="/nas/pool0/u10001/data/Typo", cloud_path="/T", schedule="1h")
                self.assertEqual((ctx_miss.exception.code, (data_root / "Typo").exists()), ("SOURCE_DIR_MISSING", False))

                with mock.patch.object(bo.sandbox, "data_owner_ids", return_value=(10001, 10001)), mock.patch.object(bo, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        bo.create_task(name="FailDir", direction="download", nas_path="/nas/pool0/u10001/data/RollbackD/Sub", cloud_path="/RD", schedule="manual")
                self.assertFalse((data_root / "RollbackD").exists())

                td_off = bo.create_task(name="OffPart", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/OffD", schedule="manual")
                p_off = bo.create_tracked_partial_artifact(task_id=td_off["id"], filename="arc.zip", content=b"123", in_nas_dir=True)
                with mock.patch.object(bo, "_wait_for_task_io_quiescence_locked", return_value=False):
                    with self.assertRaises(SecurityBoundaryError) as ctx_busy:
                        bo.mutate_task(task_id=td_off["id"], action="delete")
                    self.assertEqual((ctx_busy.exception.code, ctx_busy.exception.status), ("TASK_IO_BUSY", 409))

                mounted[0] = False
                self.assertEqual(bo.logout_active_account(wipe_local_data=True)["logoutFailure"], "cleanup_incomplete")
                self.assertTrue(p_off.exists())
                mounted[0] = True
                self.assertTrue(bo.logout_active_account(wipe_local_data=True)["ok"])
                self.assertFalse(p_off.exists())
            finally:
                bo.close()

    def test_vanishing_source_persist_rollbacks_and_qr_switch_enospc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "SyncC").mkdir(parents=True)
            gw_v = StubCloudGateway()
            bv = CloudSyncBackend(provider_id="115sync", state_dir=root / "van-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_v, start_workers=False, scheduler_poll_sec=60.0)
            try:
                _connect_stub(bv, gw_v, account_id="a-van")
                t_v = bv.create_task(name="Van", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/Van", schedule="6h")
                t_c = bv.create_task(name="Sib", direction="download", nas_path="/nas/pool0/u10001/data/SyncC", cloud_path="/Sib", schedule="manual")

                with self.subTest("vanishing_source_dir_pauses_task_without_recreating_dir"):
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    job_v = bv._job_queue.pop(0)
                    moved = data_root / "PhotosMoved"
                    (data_root / "Photos").rename(moved)
                    bv._execute_transfer_job(*job_v)
                    self.assertEqual(next(t for t in bv.get_status()["tasks"] if t["id"] == t_v["id"])["status"], "paused")
                    self.assertFalse((data_root / "Photos").exists())
                    moved.rename(data_root / "Photos")

                with self.subTest("run_now_and_delete_persist_rollbacks_preserve_sibling_queue"):
                    with mock.patch.object(bv, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="run_now")
                        self.assertEqual(bv._job_queue, [])
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    bv.mutate_task(task_id=t_c["id"], action="run_now")
                    with mock.patch.object(bv, "_wait_for_task_io_quiescence_locked", side_effect=lambda *_a, **_k: bv._job_queue.__setitem__(slice(None), [j for j in bv._job_queue if j[2] != t_c["id"]]) or True), mock.patch.object(bv, "_persist_locked", side_effect=OSError("full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="delete")
                    with bv._lock:
                        self.assertTrue(any(j[2] == t_v["id"] for j in bv._job_queue))
                        self.assertFalse(any(j[2] == t_c["id"] for j in bv._job_queue))

                with self.subTest("qr_switch_enospc_rolls_back_active_account"):
                    bv.start_qr_session()
                    gw_v.next_poll_result = {"status": "authorized", "accountId": "a-new-fail", "accountName": "B", "accessToken": "tb"}
                    orig_wd = bv._account_work_dir
                    with mock.patch.object(bv, "_account_work_dir", side_effect=lambda aid: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")) if aid == "a-new-fail" else orig_wd(aid)):
                        with self.assertRaises(OSError):
                            bv.poll_qr_session()
                    self.assertEqual(bv._state["activeAccountId"], "a-van")
                    self.assertFalse((root / "van-st" / "accounts" / bv._account_storage_slug("a-new-fail")).exists())
            finally:
                bv.close()

    def test_http_server_health_sandbox_and_boundary_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " Photos").mkdir()
            ui_dir = root / "cs-ui"; ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            gw = StubCloudGateway()
            b = CloudSyncBackend(provider_id="115sync", state_dir=root / "http-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
            srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=b, ui_dir=ui_dir, user_id="u10001", dev=False, trusted_proxy=True, proxy_token="cs-proxy-tok")
            start_test_server(srv)
            try:
                _base, hdrs, post = _http_client(srv)
                _connect_stub(b, gw)

                with self.subTest("sandbox_guards_and_leading_space_task"):
                    t_lead = b.create_task(name="Lead", direction="upload", nas_path="/nas/pool0/u10001/data/ Photos", cloud_path="/Lead", schedule="manual")
                    self.assertEqual(t_lead["nasPath"], "/nas/pool0/u10001/data/ Photos")
                    st_sys, d_sys = post("/api/tasks", {"name": "Sys", "direction": "download", "nasPath": "/etc/passwd", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    st_esc, d_esc = post("/api/tasks", {"name": "Esc", "direction": "download", "nasPath": "/nas/pool0/u10002/data/Other", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_sys, d_sys["errorCode"], st_esc, d_esc["errorCode"]), (403, "SYSTEM_PARTITION_DENIED", 403, "CROSS_OWNER_POOL_DENIED"))

                with self.subTest("invalid_field_type_and_content_length"):
                    self.assertEqual(post("/api/appid/verify", {"appId": 999})[1]["errorCode"], "INVALID_FIELD_TYPE")
                    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                    try:
                        conn.putrequest("POST", "/plugin/u10001/115sync/api/auth/logout", skip_host=True, skip_accept_encoding=True)
                        conn.putheader("Host", f"127.0.0.1:{srv.server_address[1]}")
                        for hk, hv in hdrs.items():
                            conn.putheader(hk, hv)
                        conn.putheader("Content-Length", "bad-int")
                        conn.endheaders()
                        rr = conn.getresponse()
                        self.assertEqual((rr.status, json.loads(rr.read().decode("utf-8"))["errorCode"]), (400, "INVALID_CONTENT_LENGTH"))
                    finally:
                        conn.close()

                with self.subTest("mkdir_cross_platform_guards_and_health_probe"):
                    st_mk, d_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "My Sub"})
                    self.assertEqual((st_mk, d_mk["path"]), (200, "/nas/pool0/u10001/data/ Photos/My Sub"))
                    self.assertIn("/nas/pool0/u10001/data/ Photos/My Sub", d_mk["directories"])
                    for bad_name in (" Sub", "NUL", "a:b", ".hidden"):
                        st_bad_mk, d_bad_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": bad_name})
                        self.assertEqual((st_bad_mk, d_bad_mk["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    st_case_mk, d_case_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "my sub"})
                    self.assertEqual((st_case_mk, d_case_mk["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))
                    st_bad_dl, d_bad_dl = post("/api/tasks", {"name": "NulTask", "direction": "download", "nasPath": "/nas/pool0/u10001/data/NUL", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_bad_dl, d_bad_dl["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    gw.health_error = "network_error"
                    st_h, d_h = post("/api/auth/health-check", {})
                    self.assertEqual((st_h, d_h["phase"], d_h["exceptionType"]), (200, "exception", "network_unreachable"))
            finally:
                srv.shutdown()
                srv.server_close()
                b.close()

    def test_run_cloudsync_cli_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            captured_ui: list[Path] = []

            class StopSrv:
                def __init__(self, *_a: Any, **kw: Any) -> None:
                    captured_ui.append(Path(kw["ui_dir"]))
                def serve_forever(self) -> None:
                    return
                def server_close(self) -> None:
                    return

            with mock.patch.dict("os.environ", {"PORT": "  ", "STATIC_DIR": "", "NAS_USER_ID": "10001"}, clear=False), mock.patch("hub.services.cloudsync_service.CloudSyncHTTPServer", StopSrv):
                rc = run_cloudsync_cli(provider_id="115sync", default_port=18121, default_socket=str(root / "115.sock"), argv=["--dev", "--state-dir", str(root / "cli-st"), "--pool-mount", str(pool_mount)])
            self.assertEqual((rc, captured_ui[0].as_posix()), (0, "/data/plugin/115-sync/current/ui"))

    def test_transfer_url_oss_validators_and_error_mapper(self) -> None:
        with self.subTest("transfer_url_and_dns_ssrf_guards"):
            for bad_u in ("http://127.0.0.1/a", "http://127.0.0.1:2375/c", "https://localhost/a", "http://[::1]/a", "http://169.254.169.254/latest", "http://10.0.0.1/a", "http://192.168.1.1/a", "http://172.16.0.5/a", "http://[::ffff:127.0.0.1]/a", "http://[64:ff9b:1::7f00:1]/a", "http://[64:ff9b:1::a9fe:a9fe]/a", "http://0177.0.0.1/a", "http://2130706433/a", "https://user:pass@93.184.216.34/a"):
                with self.assertRaises(CloudProviderError, msg=bad_u):
                    _validate_provider_transfer_url(bad_u, context="ssrf")
            with mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.10.0.5", 443))]):
                with self.assertRaises(CloudProviderError):
                    _validate_provider_transfer_url("https://cdn.example.com/f", context="dns_ssrf")

        with self.subTest("oss_builder_int_parser_and_redirect_handler"):
            for kw in ({"endpoint": "http://169.254.169.254", "bucket": "bkt"}, {"endpoint": "http://[::1/bad", "bucket": "bkt"}, {"endpoint": "ftp://oss.example.com", "bucket": "bkt"}, {"endpoint": "https://93.184.216.34", "bucket": "bad/bkt"}):
                with self.assertRaises(CloudProviderError):
                    _build_oss_v1_url_and_headers(object_key="o", subresource="", method="PUT", access_key_id="ak", access_key_secret="sk", security_token="st", **kw)  # type: ignore[arg-type]
            for bad_v in (True, "abc", "", None):
                with self.assertRaises(CloudProviderError):
                    _parse_provider_int(bad_v, field_name="count")
            with self.assertRaises(CloudProviderError):
                _HttpHttpsOnlyRedirectHandler().redirect_request(urllib.request.Request("https://93.184.216.34/dl"), None, 302, "Found", {}, "http://169.254.169.254/meta")  # type: ignore[arg-type]

        with self.subTest("map_storage_http_error_closes_open_and_survives_closed_fp"):
            fp = io.BytesIO(b"<Error><Code>NoSuchUpload</Code></Error>")
            err_open = urllib.error.HTTPError("https://93.184.216.34/x", 404, "Not Found", {}, fp)  # type: ignore[arg-type]
            self.assertEqual((_map_storage_http_error(err_open, allow_not_found=True).reason, fp.closed, _map_storage_http_error(err_open, allow_not_found=True).reason, RealHttpCloudProviderGateway._map_http_error(err_open).reason), ("not_found", True, "not_found", "network_error"))

    def test_dns_pinning_redirect_and_proxy_bypass_guards(self) -> None:
        class FakeSock:
            def __init__(self, resp: bytes | None, addrs: list[Any], sent: list[bytes]) -> None:
                self._resp, self._addrs, self._sent = resp, addrs, sent
            def settimeout(self, _t: Any) -> None: return
            def setsockopt(self, *_a: Any) -> None: return
            def bind(self, _a: Any) -> None: return
            def connect(self, a: Any) -> None: self._addrs.append(a)
            def sendall(self, d: bytes) -> None: self._sent.append(bytes(d))
            def makefile(self, m: str, _b: Any = None) -> io.BytesIO: return io.BytesIO(self._resp or b"") if "r" in m else io.BytesIO()
            def close(self) -> None: return

        with self.subTest("single_lookup_dns_pinning_prevents_rebinding"):
            addrs, sent, dns_hosts = [], [], []
            pay_pin = b"pinned-ok"
            with (
                tempfile.TemporaryDirectory() as tmp,
                mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (dns_hosts.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if len(dns_hosts) == 1 else "127.0.0.1", p))])[1]),
                mock.patch("hub.services.cloudsync_service.socket.socket", side_effect=lambda *_a, **_k: FakeSock(f"HTTP/1.1 200 OK\r\nContent-Length: {len(pay_pin)}\r\n\r\n".encode("ascii") + pay_pin, addrs, sent)),
            ):
                dest = Path(tmp) / "p.bin"
                self.assertIsNone(_stream_download_with_range_and_verify(dl_url="http://cdn.rebind.example/f", dl_headers={}, save_root=Path(tmp), rel_posix="p.bin", dest_file=dest, part_path=Path(tmp) / "p.part", expected_size=len(pay_pin), expected_sha1_lower=hashlib.sha1(pay_pin).hexdigest(), local_start=0, global_cursor=0, total_bytes=len(pay_pin), timeout_sec=2.0, progress_callback=lambda *_: True, map_http_error=RealHttpCloudProviderGateway._map_http_error))
                self.assertEqual((dest.read_bytes(), dns_hosts, addrs), (pay_pin, ["cdn.rebind.example"], [("93.184.216.34", 80)]))
                self.assertIn(b"Host: cdn.rebind.example\r\n", b"".join(sent))

        with self.subTest("redirect_pins_hop2_and_blocks_proxy_or_scheme_bypass"):
            rd_dns, rd_addrs, rd_sent = [], [], []
            sq = iter([b"HTTP/1.1 302 Found\r\nLocation: http://hop2.example/fin\r\nContent-Length: 0\r\n\r\n", b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\nhop2"])
            with (
                mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", side_effect=lambda h, p, *_a, **_k: (rd_dns.append(h), [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34" if h == "hop1.example" else "93.184.216.35", p))])[1]),
                mock.patch("hub.services.cloudsync_service.socket.socket", side_effect=lambda *_a, **_k: FakeSock(next(sq), rd_addrs, rd_sent)),
            ):
                with _urlopen_transfer(urllib.request.Request("http://hop1.example/s"), timeout=2.0) as rh:
                    self.assertEqual(rh.read(), b"hop2")
            self.assertEqual((rd_dns, rd_addrs), (["hop1.example", "hop2.example"], [("93.184.216.34", 80), ("93.184.216.35", 80)]))
            self.assertIn(b"Host: hop2.example\r\n", rd_sent[1])

            px_addrs: list[Any] = []
            with (
                mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:8888", "http_proxy": "http://127.0.0.1:8888"}),
                mock.patch("hub.services.cloudsync_service.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 80))]),
                mock.patch("hub.services.cloudsync_service.socket.socket", side_effect=lambda *_a, **_k: FakeSock(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok", px_addrs, [])),
            ):
                with _urlopen_transfer(urllib.request.Request("http://direct.example/ok"), timeout=2.0, opener=_build_transfer_opener()) as rn:
                    self.assertEqual((rn.read(), px_addrs), (b"ok", [("93.184.216.34", 80)]))

            u_calls: list[str] = []
            with mock.patch("hub.services.cloudsync_service.urllib.request.urlopen", side_effect=lambda r, **_k: u_calls.append(r.full_url)):
                for bad_r in ("file:///etc/passwd", "http://127.0.0.1:9/s"):
                    with self.assertRaises(CloudProviderError):
                        _urlopen_transfer(urllib.request.Request(bad_r), timeout=2.0)
            self.assertEqual(u_calls, [])

    def test_control_plane_redirect_ssrf_blocked(self) -> None:
        hits: list[str] = []

        class SecretH(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None: return
            def do_GET(self) -> None: hits.append(self.path); self.send_response(200); self.end_headers()
            def do_POST(self) -> None: hits.append(self.path); self.send_response(200); self.end_headers()

        sec_srv = ThreadingHTTPServer(("127.0.0.1", 0), SecretH)

        class RedirH(BaseHTTPRequestHandler):
            def log_message(self, *_a: Any) -> None: return
            def do_GET(self) -> None:
                self.send_response(302); self.send_header("Location", f"http://127.0.0.1:{sec_srv.server_address[1]}/pwn"); self.send_header("Content-Length", "0"); self.end_headers()
            def do_POST(self) -> None:
                self.rfile.read(int(self.headers.get("Content-Length") or 0)); self.do_GET()

        red_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirH)
        start_test_server(sec_srv)
        start_test_server(red_srv)
        try:
            cb = f"http://127.0.0.1:{red_srv.server_address[1]}"
            with self.assertRaises(CloudProviderError):
                Open115TransferAdapter(api_base=cb, timeout_sec=2.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)._request_115("GET", "/open/user/info", "t")
            with self.assertRaises(CloudProviderError):
                AliyunDriveOpenTransferAdapter(api_base=cb, timeout_sec=2.0, part_bytes=65536, map_http_error=RealHttpCloudProviderGateway._map_http_error)._post_alipan("/adrive/v1.0/user/getDriveInfo", "t", {})
            gw_c = RealHttpCloudProviderGateway(timeout_sec=2.0, api_base_overrides={"115sync": cb, "115sync_qrcode": cb, "aliyundrivesync": cb})
            with self.assertRaises(CloudProviderError):
                gw_c.verify_and_start_device_auth("115sync", "app-1")
            self.assertEqual(hits, [])
        finally:
            red_srv.shutdown(); red_srv.server_close()
            sec_srv.shutdown(); sec_srv.server_close()

    def test_existing_task_migration_and_in_place_update_with_checkpoint_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "Docs").mkdir(parents=True)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)

            # Seed legacy state.json without filters, rate limits, or conflictPolicy.
            legacy_state = {
                "schemaVersion": 1,
                "savedAppId": "legacy-app-1",
                "sessionEpoch": 3,
                "phase": "connected",
                "activeAccountId": "acct-mig",
                "accounts": {
                    "acct-mig": {
                        "accountId": "acct-mig",
                        "accountName": "LegacyUser",
                        "quotaUsedText": "1 GB",
                        "quotaTotalText": "10 GB",
                        "completedPaths": [],
                        "tasks": [
                            {
                                "id": "115sync-task-legacy1",
                                "accountId": "acct-mig",
                                "name": "Legacy Photos",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/Photos",
                                "cloudPath": "/Photos",
                                "schedule": "6h",
                                "percent": 42,
                                "offsetBytes": 8192,
                                "serverConfirmedCompleted": False,
                                "status": "paused",
                                "lastRunText": "已暂停",
                            }
                        ],
                    }
                },
            }
            atomic_write_private_bytes(
                state_dir / "cloudsync-state.json",
                (json.dumps(legacy_state) + "\n").encode("utf-8"),
                mode=0o600,
            )

            gw = StubCloudGateway()
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                "<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>",
                encoding="utf-8",
            )
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="cs-proxy-tok",
            )
            start_test_server(srv)
            try:
                _base, _hdrs, post = _http_client(srv)
                # 1. Verify legacy migration defaults & preserved direction
                st = backend.get_status()
                task = st["tasks"][0]
                self.assertEqual(task["direction"], "download")
                self.assertEqual(
                    task["filters"],
                    {"excludeGlobs": [], "excludeExtensions": [], "maxFileSizeBytes": 0},
                )
                self.assertEqual(task["uploadLimitKbps"], 0)
                self.assertEqual(task["downloadLimitKbps"], 0)
                self.assertEqual(task["conflictPolicy"], "keep_both")

                # Seed a dummy checkpoint ledger & baseline to test preserve vs reset
                p_dir = state_dir / "accounts" / backend._account_storage_slug("acct-mig") / "partials"
                p_dir.mkdir(parents=True, exist_ok=True)
                ledger_file = p_dir / "115sync-task-legacy1-__transfer_ledger__.upload-session.json"
                ledger_file.write_text('{"completedFiles":{}}', encoding="utf-8")
                baseline_file = backend._task_baseline_path("acct-mig", "115sync-task-legacy1")
                baseline_file.parent.mkdir(parents=True, exist_ok=True)
                baseline_file.write_text('{"schemaVersion":1,"files":{}}', encoding="utf-8")

                # 2. Validation guards on POST /api/tasks/update
                code, err = post(
                    "/api/tasks/update",
                    {"taskId": "115sync-task-legacy1", "name": "Bad"},
                )
                self.assertEqual(code, 400)
                self.assertEqual(err["errorCode"], "MISSING_EXPECTED_ACCOUNT")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadAcct",
                        "expectedAccountId": "wrong-acct",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_CHANGED")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadEpoch",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 99,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_SESSION_CHANGED")

                # 3. Non-structural update preserves checkpoint, percent, ledger & baseline
                code, resp = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "Legacy Photos Updated",
                        "schedule": "1h",
                        "filters": {
                            "excludeGlobs": ["*.tmp", "@eaDir/**"],
                            "excludeExtensions": ["log", ".PART"],
                            "maxFileSizeBytes": 10485760,
                        },
                        "uploadLimitKbps": 512,
                        "downloadLimitKbps": 1024,
                        "conflictPolicy": "skip",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp["task"]["name"], "Legacy Photos Updated")
                self.assertEqual(resp["task"]["percent"], 42)
                self.assertEqual(resp["task"]["filters"]["excludeExtensions"], [".log", ".part"])
                self.assertEqual(resp["task"]["uploadLimitKbps"], 512)
                self.assertEqual(resp["task"]["downloadLimitKbps"], 1024)
                self.assertEqual(resp["task"]["conflictPolicy"], "skip")
                self.assertTrue(ledger_file.exists())
                self.assertTrue(baseline_file.exists())

                # 4. Structural update (direction -> bidirectional) resets checkpoints, ledgers, and conflictPolicy to bidirectional default
                code, resp2 = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "direction": "bidirectional",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp2["task"]["direction"], "bidirectional")
                self.assertEqual(resp2["task"]["conflictPolicy"], "conflict_copy")
                self.assertEqual(resp2["task"]["percent"], 0)
                self.assertFalse(ledger_file.exists())
                self.assertFalse(baseline_file.exists())

                # Update bidirectional conflictPolicy explicitly before restart persistence check
                code, resp3 = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "conflictPolicy": "prefer_local",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp3["task"]["conflictPolicy"], "prefer_local")
            finally:
                srv.shutdown()
                srv.server_close()
                backend.close()

            # 5. Restart persistence check
            backend2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                t2 = backend2.get_status()["tasks"][0]
                self.assertEqual(t2["name"], "Legacy Photos Updated")
                self.assertEqual(t2["direction"], "bidirectional")
                self.assertEqual(t2["uploadLimitKbps"], 512)
                self.assertEqual(t2["downloadLimitKbps"], 1024)
                self.assertEqual(t2["conflictPolicy"], "prefer_local")
                self.assertEqual(t2["filters"]["excludeGlobs"], ["*.tmp", "@eaDir/**"])
            finally:
                backend2.close()

    def test_bandwidth_throttling_paces_transfers_without_blocking_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = os.urandom(64 * 1024)  # 64 KiB
            src = root / "src.bin"
            src.write_bytes(payload)

            # 1. Upload slice reader pacing at 128 KB/s (~0.5s for 64 KiB)
            guard_up = TransferIoGuard(upload_limit_kbps=128)
            reader = cs_mod._BoundedFileSliceReader(src, 0, len(payload), guard=guard_up)
            t0 = time.monotonic()
            chunks: list[bytes] = []
            try:
                while True:
                    c = reader.read(32768)
                    if not c:
                        break
                    chunks.append(c)
            finally:
                reader.close()
            elapsed_up = time.monotonic() - t0
            self.assertEqual(b"".join(chunks), payload)
            self.assertGreaterEqual(elapsed_up, 0.30)

            # 2. Abort responsiveness during extreme throttle (1 KB/s)
            live_flag = [True]

            class _AbortableGuard(TransferIoGuard):
                def is_live(self) -> bool:
                    return live_flag[0]

            guard_abort = _AbortableGuard(upload_limit_kbps=1)
            reader2 = cs_mod._BoundedFileSliceReader(src, 0, len(payload), guard=guard_abort)

            def _cancel_soon() -> None:
                time.sleep(0.08)
                live_flag[0] = False

            th = threading.Thread(target=_cancel_soon, daemon=True)
            th.start()
            t1 = time.monotonic()
            try:
                with self.assertRaises(cs_mod._TransferJobAborted):
                    while reader2.read(16384):
                        pass
            finally:
                reader2.close()
                th.join(timeout=2.0)
            self.assertLess(time.monotonic() - t1, 0.6)

            # 3. Download streaming pacing at 128 KB/s
            class _DlHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _DlHandler)
            start_test_server(srv)
            try:
                dl_url = f"http://127.0.0.1:{srv.server_address[1]}/file.bin"
                dest_dir = root / "dl_dest"
                dest_dir.mkdir()
                dest_file = dest_dir / "file.bin"
                part_path = root / "dl.part"
                guard_dl = TransferIoGuard(download_limit_kbps=128)
                t2 = time.monotonic()
                dl_res = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={},
                    save_root=dest_dir,
                    rel_posix="file.bin",
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=len(payload),
                    expected_sha1_lower=hashlib.sha1(payload).hexdigest().lower(),
                    local_start=0,
                    global_cursor=0,
                    total_bytes=len(payload),
                    timeout_sec=5.0,
                    progress_callback=lambda *_a: True,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                    io_guard=guard_dl,
                    allowed_origins=frozenset({("http", "127.0.0.1", srv.server_address[1])}),
                )
                elapsed_dl = time.monotonic() - t2
                self.assertIsNone(dl_res)
                self.assertEqual(dest_file.read_bytes(), payload)
                self.assertGreaterEqual(elapsed_dl, 0.30)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_filters_history_pagination_and_bidirectional_conflicts_both_providers(self) -> None:
        """End-to-end test for exclusion filters, transfer history, and bidirectional sync on 115 & Aliyun."""
        for prov in ("115sync", "aliyundrivesync"):
            with self.subTest(provider=prov), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                nas_dir = pool_mount / "u10001" / "data" / "SyncDir"
                nas_dir.mkdir(parents=True)

                # In-memory mock cloud storage supporting both 115 and Aliyun Drive APIs
                # Maps rel_posix -> {"content": bytes, "mtime": int, "fid": str}
                cloud_files: dict[str, dict[str, Any]] = {}
                cloud_lock = threading.Lock()
                seq = [100]
                up_pending: dict[str, dict[str, Any]] = {}
                srv_url = [""]

                def _put_cloud(rel: str, data: bytes, mtime: int, fid: str | None = None) -> str:
                    with cloud_lock:
                        if not fid:
                            seq[0] += 1
                            fid = f"fid-{seq[0]}"
                        cloud_files[rel] = {"content": data, "mtime": mtime, "fid": fid}
                        return fid

                def _cloud_children(prefix: str) -> tuple[list[str], list[tuple[str, dict[str, Any]]]]:
                    dirs: set[str] = set()
                    files: list[tuple[str, dict[str, Any]]] = []
                    with cloud_lock:
                        for rel, meta in sorted(cloud_files.items()):
                            if prefix:
                                if not rel.startswith(prefix + "/"):
                                    continue
                                rest = rel[len(prefix) + 1 :]
                            else:
                                rest = rel
                            if "/" in rest:
                                dirs.add(rest.split("/", 1)[0])
                            else:
                                files.append((rest, dict(meta)))
                    return sorted(dirs), files

                # Folder ID <-> prefix mapping
                folder_id_to_prefix: dict[str, str] = {"root": "", "0": "", "sync-root": ""}
                prefix_to_folder_id: dict[str, str] = {"": "sync-root"}

                def _ensure_folder_id(prefix: str) -> str:
                    if prefix in prefix_to_folder_id:
                        return prefix_to_folder_id[prefix]
                    seq[0] += 1
                    fid = f"fld-{seq[0]}"
                    prefix_to_folder_id[prefix] = fid
                    folder_id_to_prefix[fid] = prefix
                    return fid

                class _DualCloudHandler(BaseHTTPRequestHandler):
                    def log_message(self, *_a: Any) -> None:
                        return

                    def do_GET(self) -> None:
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        if parsed.path.startswith("/cdn/"):
                            fid = parsed.path.rsplit("/", 1)[-1]
                            with cloud_lock:
                                target = next((m for m in cloud_files.values() if m["fid"] == fid), None)
                            if not target:
                                self.send_response(404); self.end_headers(); return
                            data = target["content"]
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                            self.end_headers()
                            self.wfile.write(data)
                            return
                        if parsed.path == "/open/user/info":
                            _send_json_resp(self, 200, {"state": True, "data": {"user_id": "u-115", "user_name": "U115"}})
                            return
                        if parsed.path == "/open/folder/get_info":
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}})
                            return
                        if parsed.path == "/open/ufile/files":
                            cid = (qs.get("cid") or ["sync-root"])[0]
                            prefix = folder_id_to_prefix.get(cid, "")
                            dirs, files = _cloud_children(prefix)
                            rows: list[dict[str, Any]] = []
                            for d in dirs:
                                sub_p = f"{prefix}/{d}" if prefix else d
                                rows.append({"fid": _ensure_folder_id(sub_p), "fn": d, "fc": "0", "fs": 0})
                            for name, meta in files:
                                rows.append({
                                    "fid": meta["fid"],
                                    "fn": name,
                                    "fc": "1",
                                    "fs": len(meta["content"]),
                                    "sha1": hashlib.sha1(meta["content"]).hexdigest().upper(),
                                    "pc": f"pc-{meta['fid']}",
                                    "upt": meta["mtime"],
                                })
                            _send_json_resp(self, 200, {"state": True, "count": len(rows), "data": rows})
                            return
                        if parsed.path == "/open/upload/get_token":
                            _send_json_resp(self, 200, {
                                "state": True,
                                "data": {
                                    "endpoint": srv_url[0],
                                    "AccessKeyId": "ak",
                                    "AccessKeySecret": "sk",
                                    "SecurityToken": "st",
                                },
                            })
                            return
                        _send_json_resp(self, 404, {})

                    def do_PUT(self) -> None:
                        n = int(self.headers.get("Content-Length") or 0)
                        data = self.rfile.read(n)
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        if parsed.path.startswith("/bkt/"):
                            obj_key = urllib.parse.unquote(parsed.path[len("/bkt/") :])
                            info = up_pending.setdefault(obj_key, {"rel": obj_key, "parts": {}})
                            if "partNumber" in qs or "uploadId" in qs:
                                pno = int((qs.get("partNumber") or ["1"])[0])
                                info.setdefault("parts", {})[pno] = data
                                self.send_response(200)
                                self.send_header("ETag", f'"e{pno}"')
                                self.send_header("Content-Length", "0")
                                self.end_headers()
                                return
                            fid = _put_cloud(info.get("rel", obj_key), data, int(time.time()))
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": fid}})
                            return
                        if parsed.path.startswith("/ali-oss/"):
                            parts = parsed.path.split("/")
                            uid = parts[2]
                            pno = int(parts[3])
                            up_pending.setdefault(uid, {}).setdefault("parts", {})[pno] = data
                            self.send_response(200)
                            self.send_header("ETag", f'"p{pno}"')
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        self.send_response(404); self.end_headers()

                    def do_POST(self) -> None:
                        n = int(self.headers.get("Content-Length") or 0)
                        raw = self.rfile.read(n)
                        parsed = urllib.parse.urlsplit(self.path)
                        qs = urllib.parse.parse_qs(parsed.query)
                        # 115 OSS multipart initiate (?uploads) and complete (?uploadId=)
                        if parsed.path.startswith("/bkt/"):
                            obj_key = urllib.parse.unquote(parsed.path[len("/bkt/") :])
                            if "uploads" in parsed.query and "uploadId" not in qs:
                                xml_body = f"<InitiateMultipartUploadResult><UploadId>up-{seq[0]}</UploadId></InitiateMultipartUploadResult>".encode("utf-8")
                                seq[0] += 1
                                self.send_response(200)
                                self.send_header("Content-Type", "application/xml")
                                self.send_header("Content-Length", str(len(xml_body)))
                                self.end_headers()
                                self.wfile.write(xml_body)
                                return
                            info = up_pending.get(obj_key, {})
                            rel = info.get("rel", obj_key)
                            parts_map = info.get("parts", {})
                            blob = b"".join(v for _, v in sorted(parts_map.items()))
                            fid = _put_cloud(rel, blob, int(time.time()))
                            _send_json_resp(self, 200, {"state": True, "data": {"file_id": fid}})
                            return
                        # Form-encoded 115 endpoints
                        if parsed.path.startswith("/open/"):
                            form = {k: v[0] for k, v in urllib.parse.parse_qs(raw.decode("utf-8", errors="replace")).items()}
                            if parsed.path == "/open/folder/get_info":
                                _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}})
                                return
                            if parsed.path == "/open/folder/add":
                                parent_p = folder_id_to_prefix.get(form.get("pid", "sync-root"), "")
                                name = form.get("file_name", "")
                                if form.get("pid") in ("0", "root") and name == "CloudRoot":
                                    _send_json_resp(self, 200, {"state": True, "data": {"file_id": "sync-root"}})
                                    return
                                sub_p = f"{parent_p}/{name}" if parent_p else name
                                _send_json_resp(self, 200, {"state": True, "data": {"file_id": _ensure_folder_id(sub_p)}})
                                return
                            if parsed.path == "/open/ufile/downurl":
                                pc = form.get("pick_code", "")
                                fid = pc[3:] if pc.startswith("pc-") else pc
                                _send_json_resp(self, 200, {"state": True, "data": {fid: {"url": {"url": f"{srv_url[0]}/cdn/{fid}"}}}})
                                return
                            if parsed.path == "/open/upload/init":
                                target = form.get("target", "U_1_sync-root")
                                cid = target.split("_", 2)[-1]
                                parent_p = folder_id_to_prefix.get(cid, "")
                                fname = form.get("file_name", "")
                                rel = f"{parent_p}/{fname}" if parent_p else fname
                                obj_key = f"obj-{seq[0]}-{rel}"
                                seq[0] += 1
                                up_pending[obj_key] = {"rel": rel, "parts": {}}
                                _send_json_resp(self, 200, {
                                    "state": True,
                                    "data": {
                                        "status": 1,
                                        "bucket": "bkt",
                                        "object": obj_key,
                                        "callback": {"callback": "cb", "callback_var": "cv"},
                                    },
                                })
                                return
                            _send_json_resp(self, 404, {})
                            return
                        # JSON Aliyun endpoints
                        body = json.loads(raw.decode("utf-8")) if raw else {}
                        if parsed.path == "/adrive/v1.0/user/getDriveInfo":
                            _send_json_resp(self, 200, {"user_id": "u-ali", "nick_name": "UAli", "default_drive_id": "drv-1"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/get_by_path":
                            _send_json_resp(self, 200, {"file_id": "sync-root", "type": "folder"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/list":
                            pid = str(body.get("parent_file_id") or "sync-root")
                            prefix = folder_id_to_prefix.get(pid, "")
                            dirs, files = _cloud_children(prefix)
                            items: list[dict[str, Any]] = []
                            for d in dirs:
                                sub_p = f"{prefix}/{d}" if prefix else d
                                items.append({"file_id": _ensure_folder_id(sub_p), "name": d, "type": "folder", "size": 0})
                            for name, meta in files:
                                items.append({
                                    "file_id": meta["fid"],
                                    "name": name,
                                    "type": "file",
                                    "size": len(meta["content"]),
                                    "content_hash_name": "sha1",
                                    "content_hash": hashlib.sha1(meta["content"]).hexdigest().upper(),
                                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(meta["mtime"])),
                                })
                            _send_json_resp(self, 200, {"items": items, "next_marker": ""})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/getDownloadUrl":
                            fid = str(body.get("file_id") or "")
                            _send_json_resp(self, 200, {"url": f"{srv_url[0]}/cdn/{fid}"})
                            return
                        if parsed.path == "/adrive/v1.0/openFile/create":
                            parent_id = str(body.get("parent_file_id") or "sync-root")
                            name = str(body.get("name") or "")
                            if body.get("type") == "folder" and parent_id == "root" and name == "CloudRoot":
                                _send_json_resp(self, 200, {"file_id": "sync-root", "type": "folder"})
                                return
                            parent_p = folder_id_to_prefix.get(parent_id, "")
                            rel = f"{parent_p}/{name}" if parent_p else name
                            if body.get("type") == "folder":
                                _send_json_resp(self, 200, {"file_id": _ensure_folder_id(rel), "type": "folder"})
                                return
                            seq[0] += 1
                            uid = f"u-{seq[0]}"
                            fid = f"fid-{seq[0]}"
                            up_pending[uid] = {"rel": rel, "fid": fid, "parts": {}}
                            _send_json_resp(self, 200, {
                                "file_id": fid,
                                "upload_id": uid,
                                "rapid_upload": False,
                                "part_info_list": [
                                    {"part_number": p["part_number"], "upload_url": f"{srv_url[0]}/ali-oss/{uid}/{p['part_number']}"}
                                    for p in body.get("part_info_list", [])
                                ],
                            })
                            return
                        if parsed.path == "/adrive/v1.0/openFile/complete":
                            uid = str(body.get("upload_id") or "")
                            info = up_pending[uid]
                            blob = b"".join(v for _, v in sorted(info["parts"].items()))
                            fid = _put_cloud(info["rel"], blob, int(time.time()), fid=info["fid"])
                            _send_json_resp(self, 200, {"file_id": fid, "name": info["rel"].rsplit("/", 1)[-1]})
                            return
                        _send_json_resp(self, 404, {})

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _DualCloudHandler)
                srv_url[0] = f"http://127.0.0.1:{srv.server_address[1]}"
                start_test_server(srv)

                # Seed initial files: local-only, remote-only, shared, plus excluded files on both sides
                now_ts = int(time.time())
                (nas_dir / "local_only.txt").write_bytes(b"local-v1")
                (nas_dir / "shared.txt").write_bytes(b"shared-v1")
                (nas_dir / "keep_remote.txt").write_bytes(b"keep-v1")
                (nas_dir / "skip.tmp").write_bytes(b"ignored-ext")
                (nas_dir / "big.dat").write_bytes(b"X" * 2048)
                _put_cloud("remote_only.txt", b"remote-v1", now_ts - 60)
                _put_cloud("shared.txt", b"shared-v1", now_ts - 60)
                _put_cloud("keep_remote.txt", b"keep-v1", now_ts - 60)
                _put_cloud("secret.bak", b"ignored-glob", now_ts - 60)

                gw = RealHttpCloudProviderGateway(
                    timeout_sec=4.0,
                    api_base_overrides={"115sync": srv_url[0], "aliyundrivesync": srv_url[0]},
                )
                st_dir = root / f"st-{prov}"
                backend = CloudSyncBackend(
                    provider_id=prov,
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=False,
                )
                try:
                    # Bind account directly in state
                    acct_id = "u-115" if prov == "115sync" else "u-ali"
                    with backend._lock:
                        backend._state["savedAppId"] = "app-bidir"
                        backend._state["phase"] = "connected"
                        backend._state["activeAccountId"] = acct_id
                        backend._state.setdefault("accounts", {})[acct_id] = {
                            "accountId": acct_id,
                            "accountName": "BidirUser",
                            "quotaUsedText": "1 GB",
                            "quotaTotalText": "10 GB",
                            "completedPaths": [],
                            "accessToken": "tok-1",
                            "refreshToken": "ref-1",
                        }
                        backend._persist_locked()

                    task = backend.create_task(
                        name="BidirSync",
                        direction="bidirectional",
                        nas_path="/nas/pool0/u10001/data/SyncDir",
                        cloud_path="/CloudRoot",
                        schedule="manual",
                        filters={
                            "excludeGlobs": ["*.bak"],
                            "excludeExtensions": [".tmp"],
                            "maxFileSizeBytes": 1024,
                        },
                        conflict_policy="conflict_copy",
                    )

                    # Round 1: initial bidirectional sync + filter enforcement
                    backend.mutate_task(task_id=task["id"], action="run_now")
                    with backend._lock:
                        seq1 = int(
                            next(
                                t
                                for t in backend._state["accounts"][acct_id]["tasks"]
                                if t["id"] == task["id"]
                            )["runSeq"]
                        )
                    backend._execute_transfer_job(
                        worker_epoch=backend.current_epoch(),
                        account_id=acct_id,
                        task_id=task["id"],
                        run_seq=seq1,
                    )
                    self.assertEqual(cloud_files["local_only.txt"]["content"], b"local-v1")
                    self.assertEqual((nas_dir / "remote_only.txt").read_bytes(), b"remote-v1")
                    # Excluded files were NOT transferred
                    self.assertNotIn("skip.tmp", cloud_files)
                    self.assertNotIn("big.dat", cloud_files)
                    self.assertFalse((nas_dir / "secret.bak").exists())

                    hist1 = backend.get_task_history(task_id=task["id"], page=1, page_size=50)
                    statuses1 = {(e["path"], e["status"]) for e in hist1["entries"]}
                    self.assertIn(("skip.tmp", "skipped"), statuses1)
                    self.assertIn(("big.dat", "skipped"), statuses1)
                    self.assertIn(("secret.bak", "skipped"), statuses1)
                    self.assertIn(("local_only.txt", "transferred"), statuses1)
                    self.assertIn(("remote_only.txt", "transferred"), statuses1)

                    # Round 2: delete keep_remote.txt locally (must NOT auto-delete remote),
                    # and create two-sided conflict on shared.txt (local newer, remote older)
                    (nas_dir / "keep_remote.txt").unlink()
                    (nas_dir / "shared.txt").write_bytes(b"shared-LOCAL-newer")
                    os.utime(nas_dir / "shared.txt", (now_ts + 120, now_ts + 120))
                    _put_cloud("shared.txt", b"shared-REMOTE-older", now_ts + 30)

                    backend.mutate_task(task_id=task["id"], action="run_now")
                    with backend._lock:
                        seq2 = int(
                            next(
                                t
                                for t in backend._state["accounts"][acct_id]["tasks"]
                                if t["id"] == task["id"]
                            )["runSeq"]
                        )
                    backend._execute_transfer_job(
                        worker_epoch=backend.current_epoch(),
                        account_id=acct_id,
                        task_id=task["id"],
                        run_seq=seq2,
                    )
                    # Deletion was NOT auto-propagated to cloud
                    self.assertIn("keep_remote.txt", cloud_files)
                    # Canonical shared.txt has newer local content on both sides
                    self.assertEqual((nas_dir / "shared.txt").read_bytes(), b"shared-LOCAL-newer")
                    self.assertEqual(cloud_files["shared.txt"]["content"], b"shared-LOCAL-newer")
                    # Conflict copy for remote side exists on both NAS and cloud
                    conflict_locals = list(nas_dir.glob("shared.conflict-*-remote.txt"))
                    self.assertEqual(len(conflict_locals), 1)
                    self.assertEqual(conflict_locals[0].read_bytes(), b"shared-REMOTE-older")
                    self.assertIn(conflict_locals[0].name, cloud_files)
                    self.assertEqual(cloud_files[conflict_locals[0].name]["content"], b"shared-REMOTE-older")

                    # Conflicted event recorded in history
                    hist2 = backend.get_task_history(task_id=task["id"], page=1, page_size=50)
                    self.assertTrue(
                        any(e["path"] == "shared.txt" and e["status"] == "conflicted" for e in hist2["entries"])
                    )

                    # History rotation cap & pagination
                    for idx in range(260):
                        backend._append_task_history(
                            acct_id,
                            task["id"],
                            path=f"batch/file-{idx}.bin",
                            direction="bidirectional",
                            status="transferred",
                            bytes_count=100,
                            reason="ok " + ("x" * 120),
                        )
                    p1 = backend.get_task_history(task_id=task["id"], page=1, page_size=10)
                    p2 = backend.get_task_history(task_id=task["id"], page=2, page_size=10)
                    h_path = backend._task_history_path(acct_id, task["id"])
                    self.assertLessEqual(h_path.stat().st_size, cs_mod.MAX_BACKEND_STATE_JSON_BYTES)
                    self.assertEqual(len(p1["entries"]), 10)
                    self.assertEqual(len(p2["entries"]), 10)
                    self.assertNotEqual(p1["entries"][0]["id"], p2["entries"][0]["id"])
                    self.assertGreater(p1["total"], 10)
                    self.assertGreaterEqual(p1["totalPages"], 2)
                    self.assertTrue(p1["hasMore"])

                    # Delete task cleans up history and baseline files
                    b_path = backend._task_baseline_path(acct_id, task["id"])
                    self.assertTrue(h_path.exists())
                    self.assertTrue(b_path.exists())
                    backend.mutate_task(task_id=task["id"], action="delete")
                    self.assertFalse(h_path.exists())
                    self.assertFalse(b_path.exists())
                finally:
                    backend.close()
                    srv.shutdown()
                    srv.server_close()

    def test_bidirectional_missing_remote_digest_preserves_baseline_and_requires_verification(self) -> None:
        """Same-size local edit with missing remote SHA-1 must NOT claim completed or overwrite baseline."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_dir = root / "nas"
            nas_dir.mkdir()
            (nas_dir / "doc.txt").write_bytes(b"EDIT")
            orig_sha1 = hashlib.sha1(b"ORIG").hexdigest().upper()
            baseline_store: dict[str, dict[str, Any]] = {
                "doc.txt": {
                    "size": 4,
                    "sha1": orig_sha1,
                    "localMtimeNs": 1000,
                    "remoteId": "rem-1",
                    "remoteUpdatedAt": 1700000000,
                }
            }
            events: list[dict[str, Any]] = []
            confirmed_calls: list[bool] = []
            upload_calls = 0
            download_calls = 0

            class _MemGuard(TransferIoGuard):
                def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                    return copy.deepcopy(baseline_store)

                def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                    baseline_store.clear()
                    baseline_store.update(copy.deepcopy(files_map))
                    return True

                def record_transfer_event(self, **kwargs: Any) -> None:
                    events.append(dict(kwargs))

            class _NoDigestAdapter:
                def list_remote_snapshot(self, **_kw: Any) -> tuple[list[dict[str, Any]], set[str], str]:
                    return (
                        [{"relPosix": "doc.txt", "size": 4, "sha1": "", "remoteId": "rem-1", "mtimeSec": 1700000000}],
                        set(),
                        "root",
                    )

                def execute_upload(self, **_kw: Any) -> dict[str, Any]:
                    nonlocal upload_calls
                    upload_calls += 1
                    return {"completed": True, "transferredBytes": 4}

                def execute_download(self, **_kw: Any) -> dict[str, Any]:
                    nonlocal download_calls
                    download_calls += 1
                    return {"completed": True, "transferredBytes": 4}

            guard = _MemGuard()
            adapter = _NoDigestAdapter()

            for _round in range(2):
                res = cs_mod._execute_bidirectional_sync(
                    adapter=adapter,  # type: ignore[arg-type]
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: (confirmed_calls.append(conf) or True),
                    io_guard=guard,
                )
                self.assertFalse(res.get("completed"))
                self.assertTrue(res.get("verificationRequired"))
                self.assertEqual(res.get("unverifiedPaths"), ["doc.txt"])
                self.assertEqual(res.get("transferredBytes"), 0)
                self.assertEqual(upload_calls, 0)
                self.assertEqual(download_calls, 0)
                self.assertEqual(baseline_store["doc.txt"]["sha1"], orig_sha1)
            self.assertFalse(any(confirmed_calls))
            self.assertTrue(any(e["path"] == "doc.txt" and e["status"] == "conflicted" for e in events))

    def test_bidirectional_upload_only_updates_baseline_when_canonical_remote_confirmed(self) -> None:
        """Bidirectional upload must preserve baseline if remote returns a duplicate copy instead of replacing canonical path."""
        orig_bytes = b"OLD-V1"
        new_bytes = b"NEW-V2-EDITED"
        orig_sha1 = hashlib.sha1(orig_bytes).hexdigest().upper()
        new_sha1 = hashlib.sha1(new_bytes).hexdigest().upper()

        for scenario in ("duplicate_same_name", "duplicate_renamed", "canonical_replaced"):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                nas_dir = root / "nas"
                nas_dir.mkdir()
                (nas_dir / "doc.txt").write_bytes(new_bytes)
                baseline_store: dict[str, dict[str, Any]] = {
                    "doc.txt": {
                        "size": len(orig_bytes),
                        "sha1": orig_sha1,
                        "localMtimeNs": 1000,
                        "remoteId": "rem-orig",
                        "remoteUpdatedAt": 1700000000,
                    }
                }
                uploaded = [False]
                events: list[dict[str, Any]] = []

                class _MemGuard(TransferIoGuard):
                    def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                        return copy.deepcopy(baseline_store)

                    def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                        baseline_store.clear()
                        baseline_store.update(copy.deepcopy(files_map))
                        return True

                    def record_transfer_event(self, **kwargs: Any) -> None:
                        events.append(dict(kwargs))

                class _SyntheticAdapter:
                    def list_remote_snapshot(self, **_kw: Any) -> tuple[list[dict[str, Any]], set[str], str]:
                        if not uploaded[0]:
                            return (
                                [{"relPosix": "doc.txt", "size": len(orig_bytes), "sha1": orig_sha1, "remoteId": "rem-orig", "mtimeSec": 1700000000}],
                                set(),
                                "root",
                            )
                        if scenario == "duplicate_same_name":
                            return (
                                [
                                    {"relPosix": "doc.txt", "size": len(orig_bytes), "sha1": orig_sha1, "remoteId": "rem-orig", "mtimeSec": 1700000000},
                                    {"relPosix": "doc.txt", "size": len(new_bytes), "sha1": new_sha1, "remoteId": "rem-copy", "mtimeSec": 1700000100},
                                ],
                                set(),
                                "root",
                            )
                        if scenario == "duplicate_renamed":
                            return (
                                [
                                    {"relPosix": "doc.txt", "size": len(orig_bytes), "sha1": orig_sha1, "remoteId": "rem-orig", "mtimeSec": 1700000000},
                                    {"relPosix": "doc (1).txt", "size": len(new_bytes), "sha1": new_sha1, "remoteId": "rem-copy", "mtimeSec": 1700000100},
                                ],
                                set(),
                                "root",
                            )
                        return (
                            [{"relPosix": "doc.txt", "size": len(new_bytes), "sha1": new_sha1, "remoteId": "rem-new", "mtimeSec": 1700000100}],
                            set(),
                            "root",
                        )

                    def execute_upload(self, **_kw: Any) -> dict[str, Any]:
                        uploaded[0] = True
                        return {"completed": True, "transferredBytes": len(new_bytes)}

                    def execute_download(self, **_kw: Any) -> dict[str, Any]:
                        return {"completed": True, "transferredBytes": 0}

                res = cs_mod._execute_bidirectional_sync(
                    adapter=_SyntheticAdapter(),  # type: ignore[arg-type]
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: True,
                    io_guard=_MemGuard(),
                )
                if scenario == "canonical_replaced":
                    self.assertTrue(res.get("completed"))
                    self.assertFalse(res.get("verificationRequired"))
                    self.assertEqual(baseline_store["doc.txt"]["sha1"], new_sha1)
                    self.assertEqual(baseline_store["doc.txt"]["remoteId"], "rem-new")
                else:
                    self.assertFalse(res.get("completed"))
                    self.assertTrue(res.get("verificationRequired"))
                    self.assertEqual(res.get("unverifiedPaths"), ["doc.txt"])
                    self.assertEqual(baseline_store["doc.txt"]["sha1"], orig_sha1)
                    self.assertTrue(any(e["path"] == "doc.txt" and e["status"] == "conflicted" for e in events))

    def test_bidirectional_size_filtered_files_not_overwritten_in_either_direction(self) -> None:
        """Bidirectional sync must never treat a size-filtered file on either side as absent or overwrite it."""
        local_big = b"LOCAL-24-BYTES-CONTENT!!"  # 24 B (> 10 B limit)
        remote_small = b"SMALL"  # 5 B (<= 10 B limit)
        local_small = b"TINY!"  # 5 B (<= 10 B limit)
        remote_big = b"REMOTE-24-BYTES-CONTENT!"  # 24 B (> 10 B limit)
        self.assertEqual(len(local_big), 24)
        self.assertEqual(len(remote_small), 5)
        self.assertEqual(len(local_small), 5)
        self.assertEqual(len(remote_big), 24)

        orig_report_base = {
            "size": 6,
            "sha1": hashlib.sha1(b"BASE-1").hexdigest().upper(),
            "localMtimeNs": 1000,
            "remoteId": "rem-report-base",
            "remoteUpdatedAt": 1700000000,
        }
        orig_remote_big_base = {
            "size": 6,
            "sha1": hashlib.sha1(b"BASE-2").hexdigest().upper(),
            "localMtimeNs": 1000,
            "remoteId": "rem-big-base",
            "remoteUpdatedAt": 1700000000,
        }

        for provider_id in ("115sync", "aliyundrivesync"):
            with self.subTest(provider=provider_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                nas_dir = root / "nas"
                nas_dir.mkdir()
                (nas_dir / "report.txt").write_bytes(local_big)
                (nas_dir / "remote_big.txt").write_bytes(local_small)
                (nas_dir / "new_local_big.txt").write_bytes(local_big)

                baseline_store: dict[str, dict[str, Any]] = {
                    "report.txt": dict(orig_report_base),
                    "remote_big.txt": dict(orig_remote_big_base),
                }
                events: list[dict[str, Any]] = []
                upload_calls: list[set[str] | None] = []
                download_calls: list[set[str] | None] = []

                class _FilteredMemGuard(TransferIoGuard):
                    def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                        return copy.deepcopy(baseline_store)

                    def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                        baseline_store.clear()
                        baseline_store.update(copy.deepcopy(files_map))
                        return True

                    def record_transfer_event(self, **kwargs: Any) -> None:
                        events.append(dict(kwargs))

                if provider_id == "115sync":
                    adapter: Any = cs_mod.Open115TransferAdapter(
                        api_base="http://127.0.0.1:1",
                        timeout_sec=1.0,
                        part_bytes=1024,
                        map_http_error=lambda *a, **kw: cs_mod.CloudProviderError("network_error", "offline"),
                    )
                    adapter._resolve_folder_cid = lambda access_token, cloud_path, ensure_create=False: "cid-root"
                    adapter._list_children = lambda access_token, cid: [
                        {
                            "fn": "report.txt",
                            "fc": "1",
                            "fid": "fid-report",
                            "pc": "pc-report",
                            "fs": len(remote_small),
                            "sha1": hashlib.sha1(remote_small).hexdigest(),
                            "te": 1700000100,
                        },
                        {
                            "fn": "remote_big.txt",
                            "fc": "1",
                            "fid": "fid-remote-big",
                            "pc": "pc-remote-big",
                            "fs": len(remote_big),
                            "sha1": hashlib.sha1(remote_big).hexdigest(),
                            "te": 1700000100,
                        },
                        {
                            "fn": "new_local_big.txt",
                            "fc": "1",
                            "fid": "fid-new-big",
                            "pc": "pc-new-big",
                            "fs": len(remote_small),
                            "sha1": hashlib.sha1(remote_small).hexdigest(),
                            "te": 1700000100,
                        },
                    ]
                else:
                    adapter = cs_mod.AliyunDriveOpenTransferAdapter(
                        api_base="http://127.0.0.1:1",
                        timeout_sec=1.0,
                        part_bytes=1024,
                        map_http_error=lambda *a, **kw: cs_mod.CloudProviderError("network_error", "offline"),
                    )
                    adapter.get_default_drive_id = lambda access_token: "drv-1"
                    adapter._resolve_folder_id = lambda access_token, drive_id, cloud_path, ensure_create=False: "fld-root"
                    adapter._post_alipan = lambda path, access_token, payload, required_keys=(): {
                        "items": [
                            {
                                "name": "report.txt",
                                "type": "file",
                                "file_id": "ali-report",
                                "size": len(remote_small),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_small).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                            {
                                "name": "remote_big.txt",
                                "type": "file",
                                "file_id": "ali-remote-big",
                                "size": len(remote_big),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_big).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                            {
                                "name": "new_local_big.txt",
                                "type": "file",
                                "file_id": "ali-new-big",
                                "size": len(remote_small),
                                "content_hash_name": "sha1",
                                "content_hash": hashlib.sha1(remote_small).hexdigest(),
                                "updated_at": "2026-01-01T00:00:00Z",
                            },
                        ],
                        "next_marker": "",
                    }

                def _fail_upload(**kw: Any) -> dict[str, Any]:
                    upload_calls.append(kw.get("only_rel_paths"))
                    raise AssertionError(f"Unexpected upload for filtered paths: {kw.get('only_rel_paths')}")

                def _fail_download(**kw: Any) -> dict[str, Any]:
                    download_calls.append(kw.get("only_rel_paths"))
                    raise AssertionError(f"Unexpected download for filtered paths: {kw.get('only_rel_paths')}")

                adapter.execute_upload = _fail_upload
                adapter.execute_download = _fail_download

                res = cs_mod._execute_bidirectional_sync(
                    adapter=adapter,
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: True,
                    io_guard=_FilteredMemGuard(
                        filters={
                            "excludeGlobs": [],
                            "excludeExtensions": [],
                            "maxFileSizeBytes": 10,
                        }
                    ),
                )

                self.assertTrue(res.get("completed"))
                self.assertEqual(res.get("transferredBytes"), 0)
                self.assertEqual(upload_calls, [])
                self.assertEqual(download_calls, [])
                # Original local files and directory contents must be completely untouched (no overwrite, no conflict copy)
                self.assertEqual((nas_dir / "report.txt").read_bytes(), local_big)
                self.assertEqual((nas_dir / "remote_big.txt").read_bytes(), local_small)
                self.assertEqual((nas_dir / "new_local_big.txt").read_bytes(), local_big)
                self.assertEqual(
                    sorted(p.name for p in nas_dir.iterdir()),
                    ["new_local_big.txt", "remote_big.txt", "report.txt"],
                )
                # Prior baselines preserved verbatim; unfiltered-prior-absent path stays absent from baseline
                self.assertEqual(baseline_store, {
                    "report.txt": orig_report_base,
                    "remote_big.txt": orig_remote_big_base,
                })
                skipped_paths = {e["path"] for e in events if e["status"] == "skipped"}
                self.assertEqual(skipped_paths, {"report.txt", "remote_big.txt", "new_local_big.txt"})

    def test_bidirectional_one_sided_deletions_preserve_asymmetry_across_consecutive_rounds(self) -> None:
        """One-sided deletions must keep the surviving side, never auto-restore the deleted side across consecutive rounds (even after surviving-side edits), drop baseline when both sides are gone, and resume 3-way sync/conflict logic upon active user restore."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            nas_dir = root / "nas"
            nas_dir.mkdir()
            now_ts = 1775990000

            (nas_dir / "local_del.txt").write_bytes(b"keep-on-remote")
            (nas_dir / "remote_del.txt").write_bytes(b"keep-on-local")
            (nas_dir / "local_del_conflict.txt").write_bytes(b"conflict-v1")
            (nas_dir / "both_del.txt").write_bytes(b"remove-both-v1")
            (nas_dir / "both_edit.txt").write_bytes(b"shared-v1")
            for name in ("local_del.txt", "remote_del.txt", "local_del_conflict.txt", "both_del.txt", "both_edit.txt"):
                os.utime(nas_dir / name, (now_ts, now_ts))

            remote_files: dict[str, dict[str, Any]] = {}
            baseline_store: dict[str, dict[str, Any]] = {}
            events: list[dict[str, Any]] = []
            upload_calls: list[set[str]] = []
            download_calls: list[set[str]] = []

            def _put_remote(rel: str, content: bytes, mtime_sec: int) -> None:
                remote_files[rel] = {
                    "relPosix": rel,
                    "content": content,
                    "size": len(content),
                    "sha1": hashlib.sha1(content).hexdigest().upper(),
                    "remoteId": f"rem-{rel}",
                    "mtimeSec": mtime_sec,
                }

            class _MemGuard(TransferIoGuard):
                def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                    return copy.deepcopy(baseline_store)

                def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                    baseline_store.clear()
                    baseline_store.update(copy.deepcopy(files_map))
                    return True

                def record_transfer_event(self, **kwargs: Any) -> None:
                    events.append(dict(kwargs))

            class _SyntheticBidirAdapter:
                def list_remote_snapshot(self, **_kw: Any) -> tuple[list[dict[str, Any]], set[str], str]:
                    entries = [
                        {
                            "relPosix": rel,
                            "size": item["size"],
                            "sha1": item["sha1"],
                            "remoteId": item["remoteId"],
                            "mtimeSec": item["mtimeSec"],
                        }
                        for rel, item in sorted(remote_files.items())
                    ]
                    return (entries, set(), "root")

                def execute_upload(self, **kw: Any) -> dict[str, Any]:
                    rels = set(kw.get("only_rel_paths") or set())
                    upload_calls.append(rels)
                    total = 0
                    for rel in sorted(rels):
                        data = (nas_dir / rel).read_bytes()
                        _put_remote(rel, data, now_ts + 200)
                        total += len(data)
                    return {"completed": True, "transferredBytes": total}

                def execute_download(self, **kw: Any) -> dict[str, Any]:
                    rels = set(kw.get("only_rel_paths") or set())
                    overrides = dict(kw.get("dest_rel_overrides") or {})
                    download_calls.append(rels)
                    total = 0
                    for rel in sorted(rels):
                        item = remote_files[rel]
                        dest_rel = overrides.get(rel, rel)
                        dest_path = nas_dir / dest_rel
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        dest_path.write_bytes(item["content"])
                        total += len(item["content"])
                    return {"completed": True, "transferredBytes": total}

            guard = _MemGuard(conflict_policy="conflict_copy", wall_clock=lambda: float(now_ts + 300))
            adapter = _SyntheticBidirAdapter()

            def _run_round() -> dict[str, Any]:
                upload_calls.clear()
                download_calls.clear()
                return cs_mod._execute_bidirectional_sync(
                    adapter=adapter,  # type: ignore[arg-type]
                    access_token="tok",
                    host_nas_dir=nas_dir,
                    cloud_path="/Sync",
                    resume_offset_bytes=0,
                    partial_file_factory=lambda name: root / name,
                    progress_callback=lambda pct, off, conf: True,
                    io_guard=guard,
                )

            # Round 1: initial sync establishes shared baseline for all five files
            res1 = _run_round()
            self.assertTrue(res1.get("completed"))
            expected_all = {"local_del.txt", "remote_del.txt", "local_del_conflict.txt", "both_del.txt", "both_edit.txt"}
            self.assertEqual(set(remote_files.keys()), expected_all)
            self.assertEqual(set(baseline_store.keys()), expected_all)
            orig_local_del_base = copy.deepcopy(baseline_store["local_del.txt"])
            orig_remote_del_base = copy.deepcopy(baseline_store["remote_del.txt"])
            orig_local_del_conflict_base = copy.deepcopy(baseline_store["local_del_conflict.txt"])

            # Perform one-sided deletions on opposite sides
            (nas_dir / "local_del.txt").unlink()
            (nas_dir / "local_del_conflict.txt").unlink()
            del remote_files["remote_del.txt"]
            del remote_files["both_del.txt"]

            # Round 2 & Round 3: consecutive normal syncs must preserve asymmetry on both sides
            for round_idx in (2, 3):
                with self.subTest(round=round_idx):
                    res = _run_round()
                    self.assertTrue(res.get("completed"))
                    self.assertEqual(res.get("transferredBytes"), 0)
                    self.assertEqual(upload_calls, [])
                    self.assertEqual(download_calls, [])
                    # Local deletion: remote kept, local NOT auto-restored
                    self.assertFalse((nas_dir / "local_del.txt").exists())
                    self.assertIn("local_del.txt", remote_files)
                    self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote")
                    self.assertFalse((nas_dir / "local_del_conflict.txt").exists())
                    self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-v1")
                    # Remote deletion: local kept, remote NOT auto-restored
                    self.assertTrue((nas_dir / "remote_del.txt").exists())
                    self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local")
                    self.assertNotIn("remote_del.txt", remote_files)
                    self.assertTrue((nas_dir / "both_del.txt").exists())
                    self.assertNotIn("both_del.txt", remote_files)
                    # Original baseline entries retained across consecutive rounds
                    self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                    self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                    self.assertEqual(baseline_store["local_del_conflict.txt"], orig_local_del_conflict_base)
                    self.assertIn("both_del.txt", baseline_store)

            # Edit surviving sides on BOTH directions after deletion; also delete remaining local copy of both_del.txt
            _put_remote("local_del.txt", b"keep-on-remote-edited-v2", now_ts + 100)
            _put_remote("local_del_conflict.txt", b"conflict-remote-edited-v2", now_ts + 100)
            (nas_dir / "remote_del.txt").write_bytes(b"keep-on-local-edited-v2")
            os.utime(nas_dir / "remote_del.txt", (now_ts + 100, now_ts + 100))
            (nas_dir / "both_del.txt").unlink()

            # Round 4 & Round 5: surviving-side edits must NOT recreate deleted sides in either direction
            for round_idx in (4, 5):
                with self.subTest(round=round_idx):
                    res = _run_round()
                    self.assertTrue(res.get("completed"))
                    self.assertEqual(res.get("transferredBytes"), 0)
                    self.assertEqual(upload_calls, [])
                    self.assertEqual(download_calls, [])
                    # Local-deleted paths stay absent locally; surviving remote edits & original baselines kept
                    self.assertFalse((nas_dir / "local_del.txt").exists())
                    self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote-edited-v2")
                    self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                    self.assertFalse((nas_dir / "local_del_conflict.txt").exists())
                    self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-remote-edited-v2")
                    self.assertEqual(baseline_store["local_del_conflict.txt"], orig_local_del_conflict_base)
                    # Remote-deleted path stays absent remotely; surviving local edit & original baseline kept
                    self.assertTrue((nas_dir / "remote_del.txt").exists())
                    self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local-edited-v2")
                    self.assertNotIn("remote_del.txt", remote_files)
                    self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                    # Both-sides-absent path is naturally removed from baseline
                    self.assertNotIn("both_del.txt", baseline_store)

            # Round 6: active user restore/recreation resumes 3-way comparison & conflict logic
            # 1) User copies surviving remote edit back to local -> converges cleanly without transfer
            (nas_dir / "local_del.txt").write_bytes(b"keep-on-remote-edited-v2")
            # 2) User restores original baseline content on remote while local has surviving edit -> 3-way uploads local edit
            _put_remote("remote_del.txt", b"keep-on-local", now_ts + 50)
            # 3) User recreates local with different new content while remote also edited -> 3-way conflict copy
            (nas_dir / "local_del_conflict.txt").write_bytes(b"conflict-local-recreated-v2")
            os.utime(nas_dir / "local_del_conflict.txt", (now_ts + 150, now_ts + 150))
            # 4) User creates a brand-new file at previously both-deleted path -> treated as new addition and uploaded
            (nas_dir / "both_del.txt").write_bytes(b"brand-new-after-both-deleted")
            os.utime(nas_dir / "both_del.txt", (now_ts + 150, now_ts + 150))
            # 5) Normal two-sided concurrent edit on both_edit.txt -> conflict copy preserved
            (nas_dir / "both_edit.txt").write_bytes(b"both-local-v2")
            os.utime(nas_dir / "both_edit.txt", (now_ts + 120, now_ts + 120))
            _put_remote("both_edit.txt", b"both-remote-v2", now_ts + 30)

            res6 = _run_round()
            self.assertTrue(res6.get("completed"))
            # 1) Identical active restore converges cleanly with no transfer and updated baseline
            self.assertEqual((nas_dir / "local_del.txt").read_bytes(), b"keep-on-remote-edited-v2")
            self.assertEqual(remote_files["local_del.txt"]["content"], b"keep-on-remote-edited-v2")
            self.assertEqual(
                baseline_store["local_del.txt"]["sha1"],
                hashlib.sha1(b"keep-on-remote-edited-v2").hexdigest().upper(),
            )
            for rel_set in upload_calls + download_calls:
                self.assertNotIn("local_del.txt", rel_set)
            # 2) Restoring original baseline on remote resumes 3-way diff -> local surviving edit propagates to remote
            self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), b"keep-on-local-edited-v2")
            self.assertEqual(remote_files["remote_del.txt"]["content"], b"keep-on-local-edited-v2")
            self.assertEqual(
                baseline_store["remote_del.txt"]["sha1"],
                hashlib.sha1(b"keep-on-local-edited-v2").hexdigest().upper(),
            )
            # 3) Recreating local with divergent content triggers 3-way conflict copy preservation
            self.assertEqual((nas_dir / "local_del_conflict.txt").read_bytes(), b"conflict-local-recreated-v2")
            self.assertEqual(remote_files["local_del_conflict.txt"]["content"], b"conflict-local-recreated-v2")
            restored_conflicts = list(nas_dir.glob("local_del_conflict.conflict-*-remote.txt"))
            self.assertEqual(len(restored_conflicts), 1)
            self.assertEqual(restored_conflicts[0].read_bytes(), b"conflict-remote-edited-v2")
            self.assertIn(restored_conflicts[0].name, remote_files)
            self.assertTrue(any(e["path"] == "local_del_conflict.txt" and e["status"] == "conflicted" for e in events))
            # 4) Brand-new file after both-sides deletion syncs cleanly as new addition
            self.assertEqual(remote_files["both_del.txt"]["content"], b"brand-new-after-both-deleted")
            self.assertEqual(
                baseline_store["both_del.txt"]["sha1"],
                hashlib.sha1(b"brand-new-after-both-deleted").hexdigest().upper(),
            )
            # 5) Two-sided concurrent edit still preserves both versions via conflict copy
            self.assertEqual((nas_dir / "both_edit.txt").read_bytes(), b"both-local-v2")
            self.assertEqual(remote_files["both_edit.txt"]["content"], b"both-local-v2")
            conflict_copies = list(nas_dir.glob("both_edit.conflict-*-remote.txt"))
            self.assertEqual(len(conflict_copies), 1)
            self.assertEqual(conflict_copies[0].read_bytes(), b"both-remote-v2")
            self.assertIn(conflict_copies[0].name, remote_files)
            self.assertEqual(remote_files[conflict_copies[0].name]["content"], b"both-remote-v2")
            self.assertTrue(any(e["path"] == "both_edit.txt" and e["status"] == "conflicted" for e in events))

    def test_bidirectional_remote_only_duplicate_paths_require_verification_and_preserve_neighbors(self) -> None:
        """Duplicate remote-only paths must be marked unverified regardless of enumeration order, never downloaded or added to baseline, while unambiguous neighbors and one-sided deletion semantics continue normally across repeated runs."""
        dup_a = b"DUP-VARIANT-ALPHA"
        dup_b = b"DUP-VARIANT-BETA-LONGER"
        neighbor_remote_bytes = b"NEIGHBOR-REMOTE-OK"
        neighbor_local_bytes = b"NEIGHBOR-LOCAL-OK"
        local_del_remote_bytes = b"LOCAL-DELETED-KEEP-REMOTE"
        remote_del_local_bytes = b"REMOTE-DELETED-KEEP-LOCAL"
        now_ts = 1776000000

        order_summaries: dict[str, dict[str, Any]] = {}
        for order_name in ("a_then_b", "b_then_a"):
            with self.subTest(order=order_name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                nas_dir = root / "nas"
                nas_dir.mkdir()
                (nas_dir / "neighbor_local.txt").write_bytes(neighbor_local_bytes)
                (nas_dir / "remote_del.txt").write_bytes(remote_del_local_bytes)
                os.utime(nas_dir / "neighbor_local.txt", (now_ts, now_ts))
                os.utime(nas_dir / "remote_del.txt", (now_ts, now_ts))

                orig_dup_base = {
                    "size": 8,
                    "sha1": hashlib.sha1(b"OLD-BASE").hexdigest().upper(),
                    "localMtimeNs": 1000,
                    "remoteId": "rem-dup-base",
                    "remoteUpdatedAt": now_ts - 100,
                }
                orig_local_del_base = {
                    "size": len(local_del_remote_bytes),
                    "sha1": hashlib.sha1(local_del_remote_bytes).hexdigest().upper(),
                    "localMtimeNs": 1000,
                    "remoteId": "rem-local-del",
                    "remoteUpdatedAt": now_ts - 100,
                }
                orig_remote_del_base = {
                    "size": len(remote_del_local_bytes),
                    "sha1": hashlib.sha1(remote_del_local_bytes).hexdigest().upper(),
                    "localMtimeNs": 1000,
                    "remoteId": "rem-remote-del",
                    "remoteUpdatedAt": now_ts - 100,
                }
                baseline_store: dict[str, dict[str, Any]] = {
                    "dup_with_base.txt": copy.deepcopy(orig_dup_base),
                    "local_del.txt": copy.deepcopy(orig_local_del_base),
                    "remote_del.txt": copy.deepcopy(orig_remote_del_base),
                }

                def _make_remote_entry(rel: str, content: bytes, remote_id: str, mtime_sec: int) -> dict[str, Any]:
                    return {
                        "relPosix": rel,
                        "content": content,
                        "size": len(content),
                        "sha1": hashlib.sha1(content).hexdigest().upper(),
                        "remoteId": remote_id,
                        "mtimeSec": mtime_sec,
                    }

                dup_new_pair = [
                    _make_remote_entry("dup_new.txt", dup_a, "rem-dup-new-a", now_ts + 10),
                    _make_remote_entry("dup_new.txt", dup_b, "rem-dup-new-b", now_ts + 20),
                ]
                dup_base_pair = [
                    _make_remote_entry("dup_with_base.txt", dup_a, "rem-dup-base-a", now_ts + 10),
                    _make_remote_entry("dup_with_base.txt", dup_b, "rem-dup-base-b", now_ts + 20),
                ]
                if order_name == "b_then_a":
                    dup_new_pair.reverse()
                    dup_base_pair.reverse()

                remote_entries_list: list[dict[str, Any]] = [
                    *dup_new_pair,
                    *dup_base_pair,
                    _make_remote_entry("neighbor_remote.txt", neighbor_remote_bytes, "rem-neighbor", now_ts + 5),
                    _make_remote_entry("local_del.txt", local_del_remote_bytes, "rem-local-del", now_ts - 100),
                ]

                events: list[dict[str, Any]] = []
                confirmed_calls: list[bool] = []
                upload_calls: list[set[str]] = []
                download_calls: list[set[str]] = []

                class _MemGuard(TransferIoGuard):
                    def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
                        return copy.deepcopy(baseline_store)

                    def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
                        baseline_store.clear()
                        baseline_store.update(copy.deepcopy(files_map))
                        return True

                    def record_transfer_event(self, **kwargs: Any) -> None:
                        events.append(dict(kwargs))

                class _SyntheticDuplicateRemoteAdapter:
                    def list_remote_snapshot(self, **_kw: Any) -> tuple[list[dict[str, Any]], set[str], str]:
                        return (
                            [
                                {
                                    "relPosix": item["relPosix"],
                                    "size": item["size"],
                                    "sha1": item["sha1"],
                                    "remoteId": item["remoteId"],
                                    "mtimeSec": item["mtimeSec"],
                                }
                                for item in remote_entries_list
                            ],
                            set(),
                            "root",
                        )

                    def execute_upload(self, **kw: Any) -> dict[str, Any]:
                        rels = set(kw.get("only_rel_paths") or set())
                        upload_calls.append(rels)
                        total = 0
                        for rel in sorted(rels):
                            data = (nas_dir / rel).read_bytes()
                            remote_entries_list[:] = [it for it in remote_entries_list if it["relPosix"] != rel]
                            remote_entries_list.append(
                                _make_remote_entry(rel, data, f"rem-up-{rel}", now_ts + 30)
                            )
                            total += len(data)
                        return {"completed": True, "transferredBytes": total}

                    def execute_download(self, **kw: Any) -> dict[str, Any]:
                        rels = set(kw.get("only_rel_paths") or set())
                        overrides = dict(kw.get("dest_rel_overrides") or {})
                        download_calls.append(rels)
                        total = 0
                        for rel in sorted(rels):
                            matches = [it for it in remote_entries_list if it["relPosix"] == rel]
                            item = matches[-1]
                            dest_rel = overrides.get(rel, rel)
                            dest_path = nas_dir / dest_rel
                            dest_path.parent.mkdir(parents=True, exist_ok=True)
                            dest_path.write_bytes(item["content"])
                            total += len(item["content"])
                        return {"completed": True, "transferredBytes": total}

                guard = _MemGuard(conflict_policy="conflict_copy", wall_clock=lambda: float(now_ts + 50))
                adapter = _SyntheticDuplicateRemoteAdapter()

                def _run_round() -> dict[str, Any]:
                    upload_calls.clear()
                    download_calls.clear()
                    return cs_mod._execute_bidirectional_sync(
                        adapter=adapter,  # type: ignore[arg-type]
                        access_token="tok",
                        host_nas_dir=nas_dir,
                        cloud_path="/Sync",
                        resume_offset_bytes=0,
                        partial_file_factory=lambda name: root / name,
                        progress_callback=lambda pct, off, conf: (confirmed_calls.append(conf) or True),
                        io_guard=guard,
                    )

                # Round 1: duplicates marked unverified & skipped; unambiguous neighbors synced; one-sided deletions preserved
                res1 = _run_round()
                self.assertFalse(res1.get("completed"))
                self.assertTrue(res1.get("verificationRequired"))
                self.assertEqual(res1.get("unverifiedPaths"), ["dup_new.txt", "dup_with_base.txt"])
                self.assertEqual(download_calls, [{"neighbor_remote.txt"}])
                self.assertEqual(upload_calls, [{"neighbor_local.txt"}])
                self.assertFalse((nas_dir / "dup_new.txt").exists())
                self.assertFalse((nas_dir / "dup_with_base.txt").exists())
                self.assertEqual((nas_dir / "neighbor_remote.txt").read_bytes(), neighbor_remote_bytes)
                self.assertTrue(any(it["relPosix"] == "neighbor_local.txt" for it in remote_entries_list))
                self.assertNotIn("dup_new.txt", baseline_store)
                self.assertEqual(baseline_store["dup_with_base.txt"], orig_dup_base)
                self.assertEqual(
                    baseline_store["neighbor_remote.txt"]["sha1"],
                    hashlib.sha1(neighbor_remote_bytes).hexdigest().upper(),
                )
                self.assertEqual(
                    baseline_store["neighbor_local.txt"]["sha1"],
                    hashlib.sha1(neighbor_local_bytes).hexdigest().upper(),
                )
                # One-sided deletion semantics remain intact in both directions
                self.assertFalse((nas_dir / "local_del.txt").exists())
                self.assertTrue(any(it["relPosix"] == "local_del.txt" for it in remote_entries_list))
                self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), remote_del_local_bytes)
                self.assertFalse(any(it["relPosix"] == "remote_del.txt" for it in remote_entries_list))
                self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                self.assertFalse(any(confirmed_calls))

                round1_dup_events = [
                    (e["path"], e["status"], e["bytes_count"])
                    for e in events
                    if e["path"] in {"dup_new.txt", "dup_with_base.txt"}
                ]
                self.assertEqual(
                    round1_dup_events,
                    [("dup_new.txt", "conflicted", 0), ("dup_with_base.txt", "conflicted", 0)],
                )

                # Round 2: subsequent repeated run keeps duplicates unverified without re-transferring neighbors or restoring deletions
                res2 = _run_round()
                self.assertFalse(res2.get("completed"))
                self.assertTrue(res2.get("verificationRequired"))
                self.assertEqual(res2.get("unverifiedPaths"), ["dup_new.txt", "dup_with_base.txt"])
                self.assertEqual(res2.get("transferredBytes"), 0)
                self.assertEqual(download_calls, [])
                self.assertEqual(upload_calls, [])
                self.assertFalse((nas_dir / "dup_new.txt").exists())
                self.assertFalse((nas_dir / "dup_with_base.txt").exists())
                self.assertNotIn("dup_new.txt", baseline_store)
                self.assertEqual(baseline_store["dup_with_base.txt"], orig_dup_base)
                self.assertFalse((nas_dir / "local_del.txt").exists())
                self.assertEqual(baseline_store["local_del.txt"], orig_local_del_base)
                self.assertEqual((nas_dir / "remote_del.txt").read_bytes(), remote_del_local_bytes)
                self.assertFalse(any(it["relPosix"] == "remote_del.txt" for it in remote_entries_list))
                self.assertEqual(baseline_store["remote_del.txt"], orig_remote_del_base)
                self.assertFalse(any(confirmed_calls))

                order_summaries[order_name] = {
                    "res1": res1,
                    "res2": res2,
                    "baselineKeys": sorted(baseline_store.keys()),
                    "dupEvents": round1_dup_events,
                }

        self.assertEqual(order_summaries["a_then_b"], order_summaries["b_then_a"])

    def test_batched_history_writes_avoid_per_file_full_rewrite(self) -> None:
        """Appending 2000 excluded file history events must batch disk writes instead of rewriting JSON 2000 times."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            src_dir = pool_mount / "u10001" / "data" / "ManyExcluded"
            src_dir.mkdir(parents=True)
            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
                require_pool_ready=False,
                require_pool_mount=False,
            )
            try:
                _connect_stub(backend, gw, account_id="acct-batch", account_name="BatchUser", access_token="tok-b")
                task = backend.create_task(
                    name="BatchHistory",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/ManyExcluded",
                    cloud_path="/ManyExcluded",
                    schedule="manual",
                )
                acct_id = "acct-batch"
                h_path = backend._task_history_path(acct_id, task["id"])

                orig_write = cs_mod._write_bounded_private_json
                write_calls = [0]
                written_bytes = [0]

                def _counting_write(path: Path, data: Any, *, max_bytes: int) -> None:
                    if path == h_path:
                        write_calls[0] += 1
                        written_bytes[0] += len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    orig_write(path, data, max_bytes=max_bytes)

                with mock.patch.object(cs_mod, "_write_bounded_private_json", side_effect=_counting_write):
                    for idx in range(2000):
                        backend._append_task_history(
                            acct_id,
                            task["id"],
                            path=f"skip/excluded-{idx:04d}.tmp",
                            direction="upload",
                            status="skipped",
                            bytes_count=64,
                            reason="命中排除扩展名 (.tmp)",
                        )
                    hist = backend.get_task_history(task_id=task["id"], page=1, page_size=20)

                self.assertLessEqual(write_calls[0], 5, f"expected batched writes <= 5, got {write_calls[0]}")
                self.assertLess(written_bytes[0], 2 * 1024 * 1024)
                self.assertEqual(hist["total"], cs_mod.MAX_TRANSFER_HISTORY_ENTRIES)
                self.assertEqual(hist["totalPages"], cs_mod.MAX_TRANSFER_HISTORY_ENTRIES // 20)
                self.assertTrue(hist["hasMore"])
                self.assertEqual(hist["entries"][0]["path"], "skip/excluded-1999.tmp")
            finally:
                backend.close()

    def test_update_task_nas_root_change_cleans_old_managed_partials_only(self) -> None:
        """Changing NAS root in update_task must clean managed partial artifacts in old dir without touching user files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            old_dir = pool_mount / "u10001" / "data" / "OldRoot"
            new_dir = pool_mount / "u10001" / "data" / "NewRoot"
            old_dir.mkdir(parents=True)
            new_dir.mkdir(parents=True)
            user_file = old_dir / "ordinary-user-photo.jpg"
            user_file.write_bytes(b"KEEP-USER-DATA")

            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
                require_pool_ready=False,
                require_pool_mount=False,
            )
            try:
                _connect_stub(backend, gw, account_id="acct-root", account_name="RootUser", access_token="tok-r")
                task = backend.create_task(
                    name="DownloadRoot",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/OldRoot",
                    cloud_path="/Movies",
                    schedule="manual",
                )
                managed_partial = backend.create_tracked_partial_artifact(
                    task_id=task["id"],
                    filename="movie.mkv.part",
                    content=b"PARTIAL-CHUNK-DATA",
                    in_nas_dir=True,
                )
                self.assertTrue(managed_partial.is_file())
                self.assertEqual(managed_partial.parent, old_dir)

                updated = backend.update_task(
                    task_id=task["id"],
                    nas_path="/nas/pool0/u10001/data/NewRoot",
                    expected_account_id="acct-root",
                    expected_session_epoch=backend.current_epoch(),
                    require_expected_identity=True,
                )["task"]
                self.assertEqual(updated["nasPath"], "/nas/pool0/u10001/data/NewRoot")
                self.assertFalse(managed_partial.exists(), "managed partial in old NAS dir should be cleaned up")
                self.assertTrue(user_file.is_file(), "ordinary user file in old NAS dir must remain intact")
                self.assertEqual(user_file.read_bytes(), b"KEEP-USER-DATA")
            finally:
                backend.close()


    def test_save_upload_state_single_pass_json_and_no_per_file_shard_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()

            # Regression: save_upload_state must encode JSON exactly once per call
            real_dumps = cs_mod.json.dumps
            dumps_calls = 0

            def counting_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            with mock.patch.object(cs_mod.json, "dumps", side_effect=counting_dumps):
                self.assertTrue(guard.save_upload_state("single-pass", {"a": 1, "b": "ok"}, upload_state_factory=fac))
            self.assertEqual(dumps_calls, 1)

            # Regression: record_completed must not rewrite shard files or deepcopy partial_files per file
            led_dir = root / "no-rewrite"
            led_dir.mkdir()
            lfac = lambda k: led_dir / f"{k}.upload-session.json"
            completed: dict[str, dict[str, Any]] = {}
            partials: dict[str, dict[str, Any]] = {"in-flight.bin": {"fileId": "f0", "size": 128, "sha1": "0" * 40}}
            ledger = cs_mod._ShardedTransferLedger(
                direction="download",
                guard=guard,
                upload_state_factory=lfac,
                completed_files=completed,
                partial_files=partials,
            )
            shard_saves = 0
            real_save = guard.save_upload_state

            def spy_save(session_key: str, payload: dict[str, Any], *, upload_state_factory: Any) -> bool:
                nonlocal shard_saves
                if session_key.startswith("__transfer_ledger_s"):
                    shard_saves += 1
                return real_save(session_key, payload, upload_state_factory=upload_state_factory)

            deepcopy_calls = 0
            real_deepcopy = cs_mod.copy.deepcopy

            def spy_deepcopy(obj: Any, *args: Any, **kwargs: Any) -> Any:
                nonlocal deepcopy_calls
                deepcopy_calls += 1
                return real_deepcopy(obj, *args, **kwargs)

            with (
                mock.patch.object(guard, "save_upload_state", side_effect=spy_save),
                mock.patch.object(cs_mod.copy, "deepcopy", side_effect=spy_deepcopy),
            ):
                for i in range(200):
                    self.assertTrue(
                        ledger.record_completed(
                            f"dir/file_{i:04d}.jpg",
                            {"size": 1024, "sha1": "A" * 40},
                        )
                    )
                self.assertTrue(ledger.flush())

            self.assertEqual(shard_saves, 0, "record_completed must buffer and journal instead of rewriting shards per file")
            self.assertEqual(deepcopy_calls, 0, "record_completed must not call copy.deepcopy(partial_files) per file")
            replayed = guard.read_transfer_ledger(upload_state_factory=lfac)
            self.assertEqual(len(replayed["completedFiles"]), 200)
            self.assertEqual(replayed["completedFiles"]["dir/file_0199.jpg"]["size"], 1024)

    def test_ledger_journal_replay_truncated_tail_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            with self.subTest("v2_snapshot_plus_set_del_and_truncated_trailing_line"):
                v2_dir = root / "v2-replay"
                v2_dir.mkdir()
                fac = lambda k: v2_dir / f"{k}.upload-session.json"
                base = {
                    "keep.jpg": {"size": 10, "sha1": "1" * 40},
                    "remove.jpg": {"size": 20, "sha1": "2" * 40},
                    "update.jpg": {"size": 30, "sha1": "3" * 40},
                }
                self.assertTrue(
                    guard.save_transfer_ledger(
                        {"direction": "upload", "completedFiles": base, "partialFiles": []},
                        upload_state_factory=fac,
                    )
                )
                completed = {k: dict(v) for k, v in base.items()}
                ledger = cs_mod._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                )
                self.assertTrue(ledger.remove_completed("remove.jpg"))
                self.assertTrue(ledger.record_completed("update.jpg", {"size": 35, "sha1": "4" * 40}))
                self.assertTrue(ledger.record_completed("added.jpg", {"size": 40, "sha1": "5" * 40}))
                self.assertTrue(ledger.flush())

                journal_path = fac(cs_mod.TRANSFER_LEDGER_JOURNAL_KEY)
                self.assertTrue(journal_path.is_file())
                if os.name != "nt":
                    self.assertEqual(stat.S_IMODE(journal_path.stat().st_mode), 0o600)

                # Simulate an unclean shutdown leaving a truncated trailing JSON line
                with open(journal_path, "ab") as jfh:
                    jfh.write(b'{"ops":[["set","partial_crash.jpg",{"size":99')

                loaded = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(loaded["version"], 2)
                self.assertEqual(
                    loaded["completedFiles"],
                    {
                        "keep.jpg": {"size": 10, "sha1": "1" * 40},
                        "update.jpg": {"size": 35, "sha1": "4" * 40},
                        "added.jpg": {"size": 40, "sha1": "5" * 40},
                    },
                )

                # clear_transfer_ledger must remove header, journal, and all shard files
                guard.clear_transfer_ledger(upload_state_factory=fac)
                self.assertFalse(journal_path.exists())
                self.assertEqual(list(v2_dir.glob("*.upload-session.json")), [])

            with self.subTest("v1_snapshot_plus_journal_replay"):
                v1_dir = root / "v1-replay"
                v1_dir.mkdir()
                fac1 = lambda k: v1_dir / f"{k}.upload-session.json"
                v1_doc = {
                    "direction": "upload",
                    "completedFiles": {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "drop.jpg": {"size": 12, "sha1": "B" * 40},
                    },
                    "partialFiles": [],
                }
                self.assertTrue(guard.save_upload_state("__transfer_ledger__", v1_doc, upload_state_factory=fac1))
                journal_bytes = (
                    json.dumps({"op": "del", "k": "drop.jpg"}) + "\n"
                    + json.dumps({"op": "set", "k": "new.jpg", "v": {"size": 13, "sha1": "C" * 40}}) + "\n"
                ).encode("utf-8")
                self.assertIsNotNone(
                    guard.append_upload_state_bytes(
                        cs_mod.TRANSFER_LEDGER_JOURNAL_KEY,
                        journal_bytes,
                        upload_state_factory=fac1,
                    )
                )
                loaded_v1 = guard.read_transfer_ledger(upload_state_factory=fac1)
                self.assertEqual(loaded_v1["version"], 1)
                self.assertEqual(
                    loaded_v1["completedFiles"],
                    {
                        "old.jpg": {"size": 11, "sha1": "A" * 40},
                        "new.jpg": {"size": 13, "sha1": "C" * 40},
                    },
                )

    def test_ledger_journal_compaction_crash_safety_and_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            with self.subTest("compaction_bounds_journal_and_survives_crash_before_truncation"):
                c_dir = root / "compact-crash"
                c_dir.mkdir()
                fac = lambda k: c_dir / f"{k}.upload-session.json"
                guard = TransferIoGuard()
                completed: dict[str, dict[str, Any]] = {}
                ledger = cs_mod._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=completed,
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                journal_path = fac(cs_mod.TRANSFER_LEDGER_JOURNAL_KEY)

                # Record 20 entries: flushed to journal (2 batches), not yet compacted
                for i in range(20):
                    self.assertTrue(ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40}))
                self.assertTrue(journal_path.is_file())
                self.assertLess(journal_path.stat().st_size, 64 * 1024)

                # Simulate crash right before journal truncation during compaction
                real_clear = guard.clear_upload_state
                cleared_journal = False

                def crash_on_journal_clear(session_key: str, *, upload_state_factory: Any) -> None:
                    nonlocal cleared_journal
                    if session_key == cs_mod.TRANSFER_LEDGER_JOURNAL_KEY:
                        cleared_journal = True
                        raise OSError("simulated power loss before journal truncation")
                    real_clear(session_key, upload_state_factory=upload_state_factory)

                with mock.patch.object(guard, "clear_upload_state", side_effect=crash_on_journal_clear):
                    with self.assertRaises(OSError):
                        for i in range(20, 30):
                            ledger.record_completed(f"f_{i:03d}.bin", {"size": 100 + i, "sha1": "D" * 40})
                self.assertTrue(cleared_journal)
                # Both updated shards and un-truncated journal exist on disk; replay must preserve all 30 entries
                self.assertTrue(journal_path.is_file())
                recovered = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(len(recovered["completedFiles"]), 30)
                for i in range(30):
                    self.assertEqual(recovered["completedFiles"][f"f_{i:03d}.bin"]["size"], 100 + i)

                # Resume from recovered state and finish compaction cleanly
                resumed = cs_mod._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files=dict(recovered["completedFiles"]),
                    partial_files=set(),
                    journal_flush_entries=10,
                    compact_max_entries=25,
                    compact_max_bytes=64 * 1024,
                )
                self.assertTrue(resumed.compact())
                self.assertFalse(journal_path.exists())
                after_compact = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(after_compact["completedFiles"], recovered["completedFiles"])

            with self.subTest("enforces_max_state_bytes_file_too_large"):
                cap_dir = root / "cap-dir"
                cap_dir.mkdir()
                sfac = lambda k: cap_dir / f"{k}.json"
                small_guard = TransferIoGuard(max_state_bytes=4096)
                with self.assertRaises(SecurityBoundaryError) as ctx_big:
                    small_guard.append_upload_state_bytes(
                        cs_mod.TRANSFER_LEDGER_JOURNAL_KEY,
                        b"x" * 4097,
                        upload_state_factory=sfac,
                    )
                self.assertEqual(ctx_big.exception.code, "FILE_TOO_LARGE")

    def test_ledger_journal_10k_benchmark_write_reduction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fac = lambda k: root / f"{k}.upload-session.json"
            guard = TransferIoGuard()
            completed: dict[str, dict[str, Any]] = {}
            ledger = cs_mod._ShardedTransferLedger(
                direction="upload",
                guard=guard,
                upload_state_factory=fac,
                completed_files=completed,
                partial_files=set(),
            )

            total_written_bytes = 0
            real_atomic_write = cs_mod.atomic_write_private_bytes
            real_append = cs_mod._append_bounded_private_bytes
            real_dumps = cs_mod.json.dumps
            dumps_calls = 0

            def spy_atomic_write(path: Path, payload: bytes, mode: int = 0o600) -> None:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                real_atomic_write(path, payload, mode=mode)

            def spy_append(path: Path, payload: bytes, *, max_bytes: int, mode: int = 0o600) -> int:
                nonlocal total_written_bytes
                total_written_bytes += len(payload)
                return real_append(path, payload, max_bytes=max_bytes, mode=mode)

            def spy_dumps(*args: Any, **kwargs: Any) -> str:
                nonlocal dumps_calls
                dumps_calls += 1
                return real_dumps(*args, **kwargs)

            n_files = 10_000
            sha1_val = "E" * 40
            # Compute baseline quadratic write volume (rewriting the full shard JSON on every file)
            shard_counts = [0] * cs_mod.TRANSFER_LEDGER_SHARD_COUNT
            baseline_quadratic_bytes = 0
            sample_entry_bytes = len(
                json.dumps(
                    {"DCIM/2026-12/Album_000/IMG_000000.JPG": {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"}},
                    separators=(",", ":"),
                ).encode("utf-8")
            )

            with (
                mock.patch.object(cs_mod, "atomic_write_private_bytes", side_effect=spy_atomic_write),
                mock.patch.object(cs_mod, "_append_bounded_private_bytes", side_effect=spy_append),
                mock.patch.object(cs_mod.json, "dumps", side_effect=spy_dumps),
            ):
                for i in range(n_files):
                    rel = f"DCIM/2026-12/Album_{i // 100:03d}/IMG_{i:06d}.JPG"
                    s_idx = cs_mod._ledger_shard_index(rel)
                    shard_counts[s_idx] += 1
                    baseline_quadratic_bytes += shard_counts[s_idx] * sample_entry_bytes
                    self.assertTrue(
                        ledger.record_completed(
                            rel,
                            {"size": 4096, "sha1": sha1_val, "parentDirId": "cid-123"},
                        )
                    )
                self.assertTrue(ledger.flush())

            reduction_ratio = 1.0 - (total_written_bytes / max(1, baseline_quadratic_bytes))
            self.assertGreater(
                reduction_ratio,
                0.90,
                f"Expected >90% disk write reduction, got {reduction_ratio:.2%} ({total_written_bytes} vs {baseline_quadratic_bytes})",
            )
            # Linear batch writes: ~157 journal batches + a few compactions << 2 * n_files (20,000)
            self.assertLess(dumps_calls, n_files // 10, f"Expected linear batch json.dumps calls, got {dumps_calls}")

            replayed = guard.read_transfer_ledger(upload_state_factory=fac)
            self.assertEqual(len(replayed["completedFiles"]), n_files)
            self.assertEqual(replayed["completedFiles"]["DCIM/2026-12/Album_099/IMG_009999.JPG"]["size"], 4096)

    def test_ledger_journal_truncated_tail_recover_append_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()

            for variant_name, broken_tail in (
                ("truncated_tail_without_newline", b'{"ops":[["set","partial_crash.bin",{"size":99'),
                ("truncated_tail_with_newline", b'{"ops":[["set","partial_crash.bin",{"size":99\n'),
            ):
                with self.subTest(variant_name):
                    vdir = root / variant_name
                    vdir.mkdir()
                    fac = lambda k, d=vdir: d / f"{k}.upload-session.json"

                    # Step 1: Write A and flush to journal
                    ledger1 = cs_mod._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files={},
                        partial_files=set(),
                    )
                    self.assertTrue(ledger1.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                    self.assertTrue(ledger1.flush())

                    journal_path = fac(cs_mod.TRANSFER_LEDGER_JOURNAL_KEY)
                    self.assertTrue(journal_path.is_file())
                    with open(journal_path, "ab") as jfh:
                        jfh.write(broken_tail)

                    # Step 2: Restart #1 recovers A safely despite truncated trailing line
                    recovered_1 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(list(recovered_1["completedFiles"].keys()), ["a.bin"])
                    self.assertEqual(recovered_1["completedFiles"]["a.bin"]["size"], 1)

                    # Step 3: Append B and flush after recovery
                    ledger2 = cs_mod._ShardedTransferLedger(
                        direction="upload",
                        guard=guard,
                        upload_state_factory=fac,
                        completed_files=dict(recovered_1["completedFiles"]),
                        partial_files=set(),
                    )
                    self.assertTrue(ledger2.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                    self.assertTrue(ledger2.flush())

                    # Step 4: Restart #2 must succeed and return both A and B (no CORRUPTED_STATE_JSON)
                    recovered_2 = guard.read_transfer_ledger(upload_state_factory=fac)
                    self.assertEqual(
                        recovered_2["completedFiles"],
                        {
                            "a.bin": {"size": 1, "sha1": "1" * 40},
                            "b.bin": {"size": 2, "sha1": "2" * 40},
                        },
                    )

            with self.subTest("middle_record_corruption_still_rejected"):
                mdir = root / "corrupt-middle"
                mdir.mkdir()
                mfac = lambda k: mdir / f"{k}.upload-session.json"
                jpath = mfac(cs_mod.TRANSFER_LEDGER_JOURNAL_KEY)
                jpath.write_bytes(
                    b'{"ops":[["set","a.bin",{"size":1}]]}\n'
                    b'{"ops":[["set","corrupted_middle\n'
                    b'{"ops":[["set","c.bin",{"size":3}]]}\n'
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_mid:
                    guard.read_transfer_ledger(upload_state_factory=mfac)
                self.assertEqual(ctx_mid.exception.code, "CORRUPTED_STATE_JSON")

    def test_manual_pause_checkpoint_never_leads_persisted_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool"
            data_root = pool_mount / "u10001" / "data" / "sync-src"
            data_root.mkdir(parents=True)
            (data_root / "a.bin").write_bytes(b"a")
            (data_root / "b.bin").write_bytes(b"b")

            def _read_task_ledger(backend: CloudSyncBackend, account_id: str, task_id: str) -> dict[str, Any]:
                acct_slug = backend._account_storage_slug(account_id)
                partials_dir = backend.state_dir / "accounts" / acct_slug / "partials"
                fac = lambda k: partials_dir / f"{task_id}-{k}.upload-session.json"
                return TransferIoGuard().read_transfer_ledger(upload_state_factory=fac)

            tc = self

            with self.subTest("coordinated_pause_flushes_pending_batch_b_before_fencing"):
                st_dir = root / "pause-ok-state"
                b_reported = threading.Event()
                release_worker = threading.Event()

                class CoordinatedPauseGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_mod._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with guard.bind_transfer_ledger(ledger):
                            # Complete A, flush A, report 1 byte
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            # Complete B (buffered in memory, not yet flushed) and advance progress to 2 bytes
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            b_reported.set()
                            release_worker.wait(timeout=3.0)
                        return {"aborted": True, "offsetBytes": 2}

                gw = CoordinatedPauseGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-pause-ok")
                    created = backend.create_task(
                        name="PauseSyncOK",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(b_reported.wait(timeout=3.0))
                    paused = backend.mutate_task(task_id=tid, action="pause")
                    release_worker.set()

                    self.assertEqual(paused["task"]["status"], "paused")
                    self.assertEqual(paused["task"]["lastRunText"], "已手动暂停 · 断点已保存")
                    self.assertEqual(paused["task"]["checkpointOffsetBytes"], 2)

                    persisted_ledger = _read_task_ledger(backend, "acct-pause-ok", tid)
                    ledger_bytes = sum(int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values())
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin", "b.bin"})
                    self.assertEqual(ledger_bytes, paused["task"]["checkpointOffsetBytes"])
                finally:
                    release_worker.set()
                    backend.close()

            with self.subTest("unconfirmed_flush_failure_rolls_back_checkpoint_and_honest_status"):
                st_dir = root / "pause-fail-state"
                b_reported = threading.Event()
                release_worker = threading.Event()

                class FailFlushPauseGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_mod._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with guard.bind_transfer_ledger(ledger):
                            # Complete A, flush A, report 1 byte (confirmed)
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            # Complete B (buffered, not flushed) and report 2 bytes (unconfirmed)
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            b_reported.set()
                            release_worker.wait(timeout=3.0)
                        return {"aborted": True, "offsetBytes": 2}

                gw = FailFlushPauseGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-pause-fail")
                    created = backend.create_task(
                        name="PauseSyncFail",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    self.assertTrue(b_reported.wait(timeout=3.0))

                    # Inject an append I/O failure during pause so B cannot be persisted to the ledger
                    with mock.patch.object(
                        cs_mod,
                        "_append_bounded_private_bytes",
                        side_effect=OSError("simulated disk full during pause"),
                    ):
                        paused = backend.mutate_task(task_id=tid, action="pause")
                    release_worker.set()

                    self.assertEqual(paused["task"]["status"], "paused")
                    self.assertEqual(paused["task"]["checkpointOffsetBytes"], 1)
                    self.assertNotIn("断点已保存", paused["task"]["lastRunText"])

                    persisted_ledger = _read_task_ledger(backend, "acct-pause-fail", tid)
                    ledger_bytes = sum(int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values())
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, paused["task"]["checkpointOffsetBytes"])
                finally:
                    release_worker.set()
                    backend.close()

    def test_ledger_journal_same_process_partial_write_enospc_retry_and_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guard = TransferIoGuard()
            real_os_write = os.write

            with self.subTest("after_saved_a_partial_write_b_enospc_same_process_retry"):
                vdir = root / "partial-b"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_mod._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                self.assertTrue(ledger.flush())
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("b.bin", {"size": 2, "sha1": "2" * 40}))
                write_calls = {"n": 0}

                def _partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_mod.os, "write", side_effect=_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertFalse(ledger._journal_tail_verified)

                # Same-process retry after space recovers must inspect disk tail and compact cleanly
                self.assertTrue(ledger.flush())

                # Reopening the ledger must succeed with both A and B (no CORRUPTED_STATE_JSON)
                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {
                        "a.bin": {"size": 1, "sha1": "1" * 40},
                        "b.bin": {"size": 2, "sha1": "2" * 40},
                    },
                )

            with self.subTest("first_write_partial_enospc_with_zero_cached_bytes"):
                vdir = root / "partial-first"
                vdir.mkdir()
                fac = lambda k, d=vdir: d / f"{k}.upload-session.json"
                ledger = cs_mod._ShardedTransferLedger(
                    direction="upload",
                    guard=guard,
                    upload_state_factory=fac,
                    completed_files={},
                    partial_files=set(),
                )
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertTrue(ledger._journal_tail_verified)

                self.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                # Persist v2 header first so the os.write patch targets the very first journal append
                self.assertTrue(ledger._ensure_header_persisted_locked())
                write_calls = {"n": 0}

                def _first_partial_then_enospc(fd: int, data: bytes) -> int:
                    write_calls["n"] += 1
                    if write_calls["n"] == 1:
                        return real_os_write(fd, data[:8])
                    raise OSError(errno.ENOSPC, "No space left on device")

                with mock.patch.object(cs_mod.os, "write", side_effect=_first_partial_then_enospc):
                    with self.assertRaises(OSError) as ctx_err:
                        ledger.flush()
                self.assertEqual(ctx_err.exception.errno, errno.ENOSPC)
                self.assertEqual(ledger._journal_bytes, 0)
                self.assertFalse(ledger._journal_tail_verified)
                self.assertEqual(fac(cs_mod.TRANSFER_LEDGER_JOURNAL_KEY).stat().st_size, 8)

                # Same-process retry must NOT rely on cached _journal_bytes > 0; must read actual file and recover
                self.assertTrue(ledger.flush())

                reopened = guard.read_transfer_ledger(upload_state_factory=fac)
                self.assertEqual(
                    reopened["completedFiles"],
                    {"a.bin": {"size": 1, "sha1": "1" * 40}},
                )

    def test_error_pause_checkpoint_rolls_back_on_unflushed_ledger_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool"
            data_root = pool_mount / "u10001" / "data" / "sync-src"
            data_root.mkdir(parents=True)
            (data_root / "a.bin").write_bytes(b"a")
            (data_root / "b.bin").write_bytes(b"b")

            def _read_task_ledger(backend: CloudSyncBackend, account_id: str, task_id: str) -> dict[str, Any]:
                acct_slug = backend._account_storage_slug(account_id)
                partials_dir = backend.state_dir / "accounts" / acct_slug / "partials"
                fac = lambda k: partials_dir / f"{task_id}-{k}.upload-session.json"
                return TransferIoGuard().read_transfer_ledger(upload_state_factory=fac)

            def _wait_task_paused(backend: CloudSyncBackend, task_id: str, timeout: float = 3.0) -> dict[str, Any]:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    state = backend.get_status()
                    task = next((t for t in state["tasks"] if t["id"] == task_id), None)
                    if task is not None and task.get("status") == "paused":
                        return task
                    time.sleep(0.02)
                self.fail("task did not transition to paused within timeout")

            tc = self

            with self.subTest("append_failure_and_exit_flush_failure_roll_back_to_confirmed_a"):
                st_dir = root / "err-pause-fail-state"
                real_append = cs_mod._append_bounded_private_bytes
                fail_append = {"on": False}

                def _maybe_fail_append(*args: Any, **kwargs: Any) -> int:
                    if fail_append["on"]:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_append(*args, **kwargs)

                class AutoFlushFailGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_mod._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with mock.patch.object(
                            cs_mod,
                            "_append_bounded_private_bytes",
                            side_effect=_maybe_fail_append,
                        ):
                            with guard.bind_transfer_ledger(ledger):
                                # Complete A, flush A, report confirmed 1 byte
                                tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                                tc.assertTrue(ledger.flush())
                                tc.assertTrue(progress_cb(50, 1, False))
                                # Complete B (buffered) and advance progress to 2 bytes (unconfirmed)
                                tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                                tc.assertTrue(ledger.has_pending_changes())
                                tc.assertTrue(progress_cb(80, 2, False))
                                # Both auto-save flush and bind_transfer_ledger exit flush fail with ENOSPC
                                fail_append["on"] = True
                                ledger.flush()
                        return {"aborted": False, "offsetBytes": 2}

                gw = AutoFlushFailGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-fail")
                    created = backend.create_task(
                        name="ErrPauseFail",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 1)
                    self.assertEqual(paused_task["percent"], 50)
                    self.assertNotIn("已保存断点", paused_task["lastRunText"])
                    self.assertNotIn("断点已保存", paused_task["lastRunText"])
                    self.assertIn("No space left on device", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-fail"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 1)
                    self.assertEqual(ckpt["percent"], 50)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-fail", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, 1)
                finally:
                    backend.close()

            with self.subTest("normal_error_with_successful_exit_flush_keeps_both_at_2"):
                st_dir = root / "err-pause-ok-state"

                class NormalErrorFlushOkGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_mod._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with guard.bind_transfer_ledger(ledger):
                            tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                            tc.assertTrue(ledger.flush())
                            tc.assertTrue(progress_cb(50, 1, False))
                            tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                            tc.assertTrue(ledger.has_pending_changes())
                            tc.assertTrue(progress_cb(80, 2, False))
                            raise CloudProviderError("network_unreachable", "模拟网络波动")
                        return {"aborted": False, "offsetBytes": 2}

                gw = NormalErrorFlushOkGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-ok")
                    created = backend.create_task(
                        name="ErrPauseOK",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 2)
                    self.assertEqual(paused_task["percent"], 80)
                    self.assertIn("同步中断已保存断点", paused_task["lastRunText"])
                    self.assertIn("模拟网络波动", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-ok"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 2)
                    self.assertEqual(ckpt["percent"], 80)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-ok", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin", "b.bin"})
                    self.assertEqual(ledger_bytes, 2)
                finally:
                    backend.close()

            with self.subTest("unexpected_exception_with_unflushed_ledger_rolls_back_to_1"):
                st_dir = root / "err-pause-crash-state"
                real_append = cs_mod._append_bounded_private_bytes
                fail_append = {"on": False}

                def _maybe_fail_append_crash(*args: Any, **kwargs: Any) -> int:
                    if fail_append["on"]:
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_append(*args, **kwargs)

                class UnexpectedCrashFailFlushGw(StubCloudGateway):
                    def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                        guard = kw["io_guard"]
                        ufac = kw["upload_state_factory"]
                        progress_cb = kw["progress_callback"]
                        ledger = cs_mod._ShardedTransferLedger(
                            direction="upload",
                            guard=guard,
                            upload_state_factory=ufac,
                            completed_files={},
                            partial_files=set(),
                        )
                        with mock.patch.object(
                            cs_mod,
                            "_append_bounded_private_bytes",
                            side_effect=_maybe_fail_append_crash,
                        ):
                            with guard.bind_transfer_ledger(ledger):
                                tc.assertTrue(ledger.record_completed("a.bin", {"size": 1, "sha1": "1" * 40}))
                                tc.assertTrue(ledger.flush())
                                tc.assertTrue(progress_cb(50, 1, False))
                                tc.assertTrue(ledger.record_completed("b.bin", {"size": 1, "sha1": "2" * 40}))
                                tc.assertTrue(ledger.has_pending_changes())
                                tc.assertTrue(progress_cb(80, 2, False))
                                fail_append["on"] = True
                                raise RuntimeError("simulated unexpected worker error")
                        return {"aborted": False, "offsetBytes": 2}

                gw = UnexpectedCrashFailFlushGw()
                backend = CloudSyncBackend(
                    provider_id="115sync",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    gateway=gw,
                    start_workers=True,
                )
                try:
                    _connect_stub(backend, gw, account_id="acct-err-crash")
                    created = backend.create_task(
                        name="ErrPauseCrash",
                        direction="upload",
                        nas_path="/nas/pool0/u10001/data/sync-src",
                        cloud_path="/Backup",
                        schedule="manual",
                    )
                    tid = created["id"]
                    backend.mutate_task(task_id=tid, action="run_now")
                    paused_task = _wait_task_paused(backend, tid)

                    self.assertEqual(paused_task["checkpointOffsetBytes"], 1)
                    self.assertEqual(paused_task["percent"], 50)
                    self.assertNotIn("已保存断点", paused_task["lastRunText"])
                    self.assertNotIn("断点已保存", paused_task["lastRunText"])
                    self.assertIn("RuntimeError", paused_task["lastRunText"])

                    ckpt = backend._state["accounts"]["acct-err-crash"]["checkpoints"][tid]
                    self.assertEqual(ckpt["offsetBytes"], 1)
                    self.assertEqual(ckpt["percent"], 50)

                    persisted_ledger = _read_task_ledger(backend, "acct-err-crash", tid)
                    ledger_bytes = sum(
                        int(v.get("size", 0)) for v in (persisted_ledger.get("completedFiles") or {}).values()
                    )
                    self.assertEqual(set((persisted_ledger.get("completedFiles") or {}).keys()), {"a.bin"})
                    self.assertEqual(ledger_bytes, 1)
                finally:
                    backend.close()


if __name__ == "__main__":
    unittest.main()
