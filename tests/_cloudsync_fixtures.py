"""Shared MockHTTPServer-based OAuth/PKCE, transfer, and dual-cloud fixtures for cloudsync tests."""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from hub.services.cloudsync_service import CloudProviderError, CloudSyncBackend, CloudSyncHTTPServer
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, mtls_gateway_headers

NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def run_capture(fn: Any, err_box: list[Exception]) -> None:
    try:
        fn()
    except Exception as exc:
        err_box.append(exc)


def wait_until(pred: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def cloudsync_http_client(
    srv: CloudSyncHTTPServer,
    provider_id: str = "115sync",
    user_id: str = "u10001",
    proxy_token: str = "cs-proxy-tok",
):
    port = srv.server_address[1]
    hdr_name = f"X-{provider_id.capitalize()}-Session"
    mtls_hdrs = mtls_gateway_headers(user_id, proxy_token=proxy_token, client_cn=f"CN=nas.{user_id}.client")
    base = f"http://127.0.0.1:{port}/plugin/{user_id}/{provider_id}"
    with NO_PROXY_OPEN(urllib.request.Request(f"{base}/index.html", headers=mtls_hdrs), timeout=5) as resp:
        csrf_tok, sess_tok = resp.read().decode("utf-8").replace("<html>", "").replace("</html>", "").split(" ", 1)
    api_hdrs = {**mtls_hdrs, "Content-Type": "application/json", hdr_name: sess_tok, "X-CSRF-Token": csrf_tok}

    def post_json(subpath: str, payload: dict[str, Any] | bytes | None) -> tuple[int, dict[str, Any]]:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(f"{base}{subpath}", data=raw, headers=api_hdrs, method="POST")
        try:
            with NO_PROXY_OPEN(req, timeout=5) as resp:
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

    def execute_resumable_sync(
        self, *, resume_offset_bytes: int, progress_callback: Callable[[int, int, bool], bool], **_kw: Any
    ) -> dict[str, Any]:
        for _ in range(25):
            if not progress_callback(45, resume_offset_bytes, False):
                return {"aborted": True, "offsetBytes": resume_offset_bytes}
            time.sleep(0.02)
        return {"aborted": True, "offsetBytes": resume_offset_bytes}


def connect_stub(
    backend: CloudSyncBackend,
    gw: StubCloudGateway,
    *,
    app_id: str = "115-open-884210",
    account_id: str = "acct-1",
    account_name: str = "主账号",
    access_token: str = "tok-1",
    refresh_token: str = "ref-1",
) -> dict[str, Any]:
    backend.verify_and_save_app_id(app_id)
    gw.next_poll_result = {
        "status": "authorized",
        "accountId": account_id,
        "accountName": account_name,
        "accessToken": access_token,
        "refreshToken": refresh_token,
    }
    return backend.poll_qr_session()


def make_qr_pkce_server(state: dict[str, Any]) -> MockHTTPServer:
    def _get_status(req: MockHTTPRequest) -> Any:
        state["queries"].append({k: v[0] for k, v in req.query.items()})
        m = state["m115"]
        if m == "waiting_scan":
            return {"state": 1, "code": 0, "data": {"status": 0}}
        if m == "scanned":
            return {"state": 1, "code": 0, "data": {"status": 1}}
        if m == "expired":
            return {"state": 0, "code": 40199002, "message": "二维码已过期", "data": {}}
        return {"state": 1, "code": 0, "data": {"status": 2}}

    def _ali_qr_status(req: MockHTTPRequest) -> Any:
        if not req.path.endswith("/status"):
            return (404, {"code": "NotFound"})
        m = state["mali"]
        if m == "QRCodeExpired":
            return {"status": "QRCodeExpired"}
        if m == "LoginSuccess":
            return {"status": "LoginSuccess", "authCode": "ali-code-ok"}
        return {"status": m}

    def _auth_device_code(req: MockHTTPRequest) -> Any:
        form = req.form()
        uid = f"u115-uid-{len(state['c115']) + 1}"
        state["c115"][uid] = form.get("code_challenge", [""])[0]
        return {"state": 1, "code": 0, "data": {"uid": uid, "time": 1795000123, "sign": "sig-115", "qrcode": f"https://qrcode.115.com/s/{uid}", "expires_in": 300}}

    def _device_code_to_token(req: MockHTTPRequest) -> Any:
        state["ex_calls"] += 1
        if state["tok115"] == "biz_error_200":
            return {"state": 0, "code": 40101017, "errno": 40101017, "data": {}, "message": "老乡验证失败！", "error": "老乡验证失败！"}
        form = req.form()
        uid, verifier = form.get("uid", [""])[0], form.get("code_verifier", [""])[0]
        expect_c = base64.b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii") if verifier else ""
        if not verifier or expect_c != state["c115"].get(uid):
            return (400, {"state": 0, "code": 40140117, "message": "PKCE mismatch"})
        return {"state": 1, "code": 0, "data": {"access_token": "tok-115-pkce", "refresh_token": "ref-115-pkce", "expires_in": 7200}}

    def _ali_qr_create(req: MockHTTPRequest) -> Any:
        body = req.json()
        sid = f"ali-sid-{len(state['cali']) + 1}"
        state["cali"][sid] = str(body.get("code_challenge") or "")
        return {"sid": sid, "qrCodeUrl": f"https://openapi.alipan.com/qr/{sid}", "expires_in": 300}

    def _ali_access_token(req: MockHTTPRequest) -> Any:
        ver = str(req.json().get("code_verifier") or "")
        if not ver or ver not in state["cali"].values():
            return (400, {"code": "InvalidCodeVerifier"})
        return {"access_token": "tok-ali-pkce", "refresh_token": "ref-ali-pkce", "expires_in": 7200}

    return MockHTTPServer(
        {
            ("GET", "/get/status/"): _get_status,
            ("GET", "/open/user/info"): {"state": 1, "code": 0, "data": {"user_id": "u115-strict", "user_name": "115严格扫码"}},
            ("GET", "/oauth/qrcode/*"): _ali_qr_status,
            ("POST", "/open/authDeviceCode"): _auth_device_code,
            ("POST", "/open/deviceCodeToToken"): _device_code_to_token,
            ("POST", "/oauth/authorize/qrcode"): _ali_qr_create,
            ("POST", "/oauth/access_token"): _ali_access_token,
            ("POST", "/adrive/v1.0/user/getDriveInfo"): {"user_id": "ali-u1", "nick_name": "阿里严格扫码", "default_drive_id": "drv-1"},
        },
        default_not_found=(404, {"code": "NotFound"}),
    )


def make_wipe_race_alipan_server(
    *,
    blob: bytes,
    blob_sha1: str,
    mode_holder: list[str],
    pre_headers_entered: threading.Event,
    pre_headers_release: threading.Event,
    mid_stream_entered: threading.Event,
    mid_stream_release: threading.Event,
    upload_put_entered: threading.Event,
    upload_put_release: threading.Event,
    worker_finished_request: threading.Event,
    srv_url_ref: list[str],
) -> MockHTTPServer:
    def _download(req: MockHTTPRequest) -> None:
        h = req.handler
        try:
            if mode_holder[0] == "block_pre_headers":
                pre_headers_entered.set()
                pre_headers_release.wait(timeout=5.0)
                h.send_response(200)
                h.send_header("Content-Type", "application/octet-stream")
                h.send_header("Content-Length", str(len(blob)))
                h.end_headers()
                h.wfile.write(blob)
                h.wfile.flush()
                return
            h.send_response(200)
            h.send_header("Content-Type", "application/octet-stream")
            h.send_header("Content-Length", str(len(blob)))
            h.end_headers()
            h.wfile.write(blob[:65536])
            h.wfile.flush()
            mid_stream_entered.set()
            mid_stream_release.wait(timeout=5.0)
            try:
                h.wfile.write(blob[65536:])
                h.wfile.flush()
            except OSError:
                pass
        finally:
            worker_finished_request.set()

    def _upload_put(_req: MockHTTPRequest) -> MockHTTPResponse:
        try:
            upload_put_entered.set()
            upload_put_release.wait(timeout=5.0)
            return MockHTTPResponse(200, b"", headers={"ETag": '"etag-race-1"'})
        finally:
            worker_finished_request.set()

    def _create(req: MockHTTPRequest) -> Any:
        body = req.json()
        if body.get("type") == "folder":
            return {"file_id": "fld-race-up", "type": "folder"}
        parts = [
            {"part_number": p["part_number"], "upload_url": f"{srv_url_ref[0]}/oss-race/upload/up-race-1/{p['part_number']}"}
            for p in body.get("part_info_list") or []
        ]
        return {"file_id": "f-up-race-1", "upload_id": "up-race-1", "part_info_list": parts}

    return MockHTTPServer(
        {
            ("GET", "/oauth/qrcode/race-sid-1/status"): {"status": "LoginSuccess", "authCode": "race-code-1"},
            ("GET", "/oss-race/download/file-race-1"): _download,
            ("PUT", "/oss-race/*"): _upload_put,
            ("POST", "/oauth/authorize/qrcode"): {"sid": "race-sid-1", "qrCodeUrl": "https://example.com/qr", "expires_in": 300},
            ("POST", "/oauth/access_token"): {"access_token": "race-tok-1", "refresh_token": "race-ref-1", "expires_in": 7200},
            ("POST", "/adrive/v1.0/user/getDriveInfo"): {"user_id": "race-acct-1", "nick_name": "竞态测试", "default_drive_id": "drv-race"},
            ("POST", "/adrive/v1.0/openFile/get_by_path"): {"file_id": "fld-race-docs", "type": "folder", "name": "Docs"},
            ("POST", "/adrive/v1.0/openFile/list"): {
                "items": [{"file_id": "file-race-1", "parent_file_id": "fld-race-docs", "name": "delayed-stream.bin", "type": "file", "size": len(blob), "content_hash": blob_sha1, "content_hash_name": "sha1"}],
                "next_marker": "",
            },
            ("POST", "/adrive/v1.0/openFile/getDownloadUrl"): lambda _r: {"url": f"{srv_url_ref[0]}/oss-race/download/file-race-1"},
            ("POST", "/adrive/v1.0/openFile/create"): _create,
        },
        default_not_found=(404, {"code": "NotFound"}),
    )


def make_combined_cloud_server(
    st: dict[str, Any],
    blobs: dict[str, bytes],
    *,
    lead_b: bytes,
    plain_b: bytes,
    slash_b: bytes,
    json_doc: bytes,
) -> MockHTTPServer:
    def _put_any(req: MockHTTPRequest) -> MockHTTPResponse:
        if req.path.startswith("/upload/"):
            uid = req.path.rsplit("/", 1)[-1]
            if uid in st["pending_up"]:
                st["pending_up"][uid]["buf"].extend(req.body)
        return MockHTTPResponse(200, b"", headers={"ETag": '"etag&<1>"'})

    def _cdn(req: MockHTTPRequest) -> None:
        h = req.handler
        fid = req.path.rsplit("/", 1)[-1]
        blob = blobs[fid]
        rng = req.headers.get("Range", "")
        st["range_by_fid"].setdefault(fid, []).append(rng)
        start = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
        pay = blob[start:]
        h.send_response(206 if start > 0 else 200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(len(pay)))
        if start > 0:
            h.send_header("Content-Range", f"bytes {start}-{len(blob) - 1}/{len(blob)}")
        h.end_headers()
        if fid == "fid-chunjie" and st["pause_cj"]:
            st["pause_cj"] = False
            h.wfile.write(pay[:65536])
            h.wfile.flush()
            st["mid_ent"].set()
            st["mid_rel"].wait(timeout=5.0)
            return
        h.wfile.write(pay)

    def _files_115(req: MockHTTPRequest) -> Any:
        if st["bad_int"]:
            return {"state": True, "code": 0, "count": "not-an-int", "data": []}
        cid, off, m = req.query_first("cid", "0"), int(req.query_first("offset", "0")), st["115_mode"]
        if cid == "0":
            return {"state": True, "code": 0, "count": 1, "data": [{"fn": "Root", "fc": "0", "fid": "cid-r"}]}
        if cid == "d1":
            return {"state": True, "code": 0, "count": 0, "data": []}
        if m == "spaces":
            items = [
                {"fn": " report.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()},
                {"fn": "report.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()},
            ]
        elif m == "dup":
            items = [
                {"fn": "dup.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()},
                {"fn": "dup.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 4, "sha1": hashlib.sha1(plain_b).hexdigest()},
            ]
        elif m == "fld_vs_file":
            items = [{"fn": "docs", "fc": "0", "fid": "d1"}, {"fn": "docs", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 4, "sha1": hashlib.sha1(lead_b).hexdigest()}]
        elif m in ("bad_count", "empty_zero"):
            return {"state": True, "code": 0, "count": st["115_count"], "data": []}
        elif m == "trunc":
            return {"state": True, "code": 0, "count": 3, "data": ([{"fn": "a.txt", "fc": "1", "fid": "f1", "pc": "pc1", "fs": 10}, {"fn": "b.txt", "fc": "1", "fid": "f2", "pc": "pc2", "fs": 10}] if off == 0 else [])}
        elif m == "bad_entry":
            items = [st["bad_item"]]
        else:
            items = [{"fid": "cid-1", "fn": "Up", "fc": "0"}]
        return {"state": True, "code": 0, "count": len(items), "data": items}

    def _post_fallback(req: MockHTTPRequest) -> Any:
        if req.path.startswith("/open/upload/init"):
            return {"state": True, "code": 0, "data": {"status": 1, "bucket": "bkt", "object": "obj/test.bin", "pick_code": "pc-1", "callback": {"callback": "{}", "callback_var": "{}"}}}
        if "uploads" in req.raw_path:
            return MockHTTPResponse(200, b"<InitiateMultipartUploadResult><UploadId>up-1</UploadId></InitiateMultipartUploadResult>", content_type="application/xml")
        if "uploadId=up-1" in req.raw_path:
            st["xml_bodies"].append(req.body)
            return {"state": True, "code": 0, "data": {"file_id": "fid-1"}}
        if req.path == "/open/folder/get_info":
            return {"state": True, "code": 0, "data": {"file_id": "cid-r"}}
        if req.path == "/open/ufile/downurl":
            suf = "lead" if "pc1" in req.text else "plain"
            fid = "f1" if suf == "lead" else "f2"
            sh = hashlib.sha1(lead_b if suf == "lead" else plain_b).hexdigest()
            return {"state": True, "code": 0, "data": {fid: {"url": f"{st['url']}/cdn/{suf}", "sha1": sh}}}
        body = req.json()
        if req.path == "/oauth/authorize/qrcode":
            return {"sid": "ali-s", "qrCodeUrl": "https://openapi.alipan.com/qr/s", "expires_in": 300}
        if req.path == "/oauth/access_token":
            return {"access_token": "ali-t", "refresh_token": "ali-r", "expires_in": 7200}
        if req.path == "/adrive/v1.0/user/getDriveInfo":
            return {"user_id": "ali-owner", "nick_name": "Combined", "default_drive_id": "drv-1"}
        if req.path == "/adrive/v1.0/openFile/get_by_path":
            return {"file_id": "ali-root", "type": "folder"}
        if req.path == "/adrive/v1.0/openFile/list":
            pid, m = body.get("parent_file_id"), st["ali_mode"]
            if m == "cjk":
                if pid == "ali-root":
                    return {"items": list(st["cjk_items"]), "next_marker": ""}
                if pid == "fld-sub-a":
                    return {"items": [{"file_id": "fid-slash", "name": "b.bin", "type": "file", "size": len(slash_b)}], "next_marker": ""}
                return {"items": [], "next_marker": ""}
            if m == "json":
                return {"items": [{"file_id": "fid-json", "name": "draft.json", "type": "file", "size": len(json_doc), "content_hash_name": "sha1", "content_hash": hashlib.sha1(json_doc).hexdigest()}], "next_marker": ""}
            if m == "autorename":
                return {"items": [{"file_id": "dir-sync", "name": "Sync", "type": "folder"}], "next_marker": ""} if pid == "root" else {"items": list(st["remote_files"]), "next_marker": ""}
            if m == "spaces":
                return {"items": [{"name": " report.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "report.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""}
            if m == "dup":
                return {"items": [{"name": "dup.txt", "file_id": "af1", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(lead_b).hexdigest()}, {"name": "dup.txt", "file_id": "af2", "type": "file", "size": 4, "content_hash_name": "sha1", "content_hash": hashlib.sha1(plain_b).hexdigest()}], "next_marker": ""}
            if m == "bad_entry":
                return {"items": [st["bad_item"]], "next_marker": ""}
        if req.path == "/adrive/v1.0/openFile/getDownloadUrl":
            fid = str(body.get("file_id") or "")
            suf = "lead" if fid == "af1" else ("plain" if fid == "af2" else fid)
            return {"url": f"{st['url']}/cdn/{suf}"}
        if req.path == "/adrive/v1.0/openFile/create":
            if body.get("type") == "folder":
                return {"file_id": "dir-sync", "file_name": body.get("name")}
            req_n = str(body.get("name") or "notes.txt")
            exist = {f["name"] for f in st["remote_files"]}
            act_n = req_n
            if act_n in exist and body.get("check_name_mode") == "auto_rename":
                stem, dot, ext = req_n.partition(".")
                n = 1
                while act_n in exist:
                    act_n = f"{stem} ({n}){dot}{ext}"
                    n += 1
            fid = f"fid-{len(st['remote_files']) + len(st['pending_up']) + 1}"
            uid = f"up-{fid}"
            st["pending_up"][uid] = {"file_id": fid, "name": act_n, "size": int(body.get("size") or 0), "sha1": str(body.get("content_hash") or "").upper(), "buf": bytearray()}
            return {"file_id": fid, "upload_id": uid, "file_name": act_n, "rapid_upload": False, "part_info_list": [{"part_number": 1, "upload_url": f"{st['url']}/upload/{uid}"}]}
        if req.path == "/adrive/v1.0/openFile/complete":
            meta = st["pending_up"].pop(str(body.get("upload_id") or ""))
            entry = {"file_id": meta["file_id"], "name": meta["name"], "type": "file", "size": meta["size"], "content_hash_name": "sha1", "content_hash": meta["sha1"]}
            st["remote_files"].append(entry)
            return entry
        return (404, {"code": "NotFound"})

    return MockHTTPServer(
        {
            ("PUT", "/*"): _put_any,
            ("GET", "/oauth/qrcode/ali-s/status"): {"status": "LoginSuccess", "authCode": "ali-c"},
            ("GET", "/cdn/*"): _cdn,
            ("GET", "/open/upload/get_token"): lambda _r: {"state": True, "code": 0, "data": {"endpoint": st["url"], "AccessKeyId": "ak", "AccessKeySecret": "sk", "SecurityToken": "sts"}},
            ("GET", "/open/ufile/files"): _files_115,
            ("POST", "/*"): _post_fallback,
        },
        default_not_found=(404, {"code": "NotFound"}),
    )


def make_refresh_server(s: dict[str, Any]) -> MockHTTPServer:
    def _post(req: MockHTTPRequest) -> Any:
        if req.path == "/open/authDeviceCode":
            return {"state": 1, "code": 0, "data": {"uid": "u115-r-qr", "time": 1, "sign": "s", "qrcode": "https://qrcode.115.com/r", "expires_in": 300}}
        if req.path == "/open/deviceCodeToToken":
            return {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}}
        if req.path == "/open/refreshToken":
            got = {k: v[0] for k, v in req.form().items()}.get("refresh_token", "")
            s["calls115"].append(got)
            if not s["allow115"] or got != s["ref115"]:
                return {"state": 0, "code": 40140116, "message": "expired", "data": {}}
            s["acc115"], s["ref115"] = "115-t2", "115-r2"
            return {"state": 1, "code": 0, "data": {"access_token": s["acc115"], "refresh_token": s["ref115"], "expires_in": 7200}}
        if req.path in ("/open/folder/get_info", "/open/upload/init"):
            if req.headers.get("Authorization") != f"Bearer {s['acc115']}":
                return {"state": 0, "code": 40140125, "message": "expired"}
            return {"state": True, "code": 0, "data": {"file_id": "cid-r"}} if req.path == "/open/folder/get_info" else {"state": 1, "code": 0, "data": {"status": 2}}
        body = req.json()
        if req.path == "/oauth/authorize/qrcode":
            return {"sid": "ali-r-s", "qrCodeUrl": "https://openapi.alipan.com/qr/r", "expires_in": 300}
        if req.path == "/oauth/access_token":
            if body.get("grant_type") == "refresh_token":
                rt = str(body.get("refresh_token") or "")
                s["ali_calls"].append(rt)
                if s["ali_outage"]:
                    return (503, {"message": "down"})
                if rt in s["consumed_ali"] or rt != "ali-r1":
                    return (401, {"code": "AccessTokenInvalid", "message": "replayed"})
                s["consumed_ali"].add(rt)
                if s["use_gate"]:
                    s["gate_ent"].set()
                    s["gate_rel"].wait(timeout=4.0)
                s["accali"] = "ali-t2"
                return {"access_token": "ali-t2", "refresh_token": "ali-r2", "expires_in": 7200}
            return {"access_token": s["accali"], "refresh_token": "ali-r1", "expires_in": 7200}
        if req.path == "/adrive/v1.0/user/getDriveInfo":
            if req.headers.get("Authorization") != f"Bearer {s['accali']}":
                return (401, {"code": "AccessTokenInvalid"})
            return {"user_id": "uali-r", "nick_name": "阿里续期", "default_drive_id": "drv-r"}
        if req.path == "/adrive/v1.0/openFile/create":
            if req.headers.get("Authorization") != f"Bearer {s['accali']}":
                return (401, {"code": "AccessTokenInvalid"})
            return {"file_id": "fld-r", "type": "folder"} if body.get("type") == "folder" else {"file_id": "fid-r", "rapid_upload": True}
        return (404, {})

    return MockHTTPServer(
        {
            ("GET", "/get/status/"): {"state": 1, "code": 0, "data": {"status": 2}},
            ("GET", "/open/user/info"): lambda r: (401, {"state": 0, "code": 40140125, "message": "expired"}) if r.headers.get("Authorization") != f"Bearer {s['acc115']}" else {"state": 1, "code": 0, "data": {"user_id": "u115-r", "user_name": "115续期"}},
            ("GET", "/oauth/qrcode/*"): lambda r: {"status": "LoginSuccess", "authCode": "ali-c"} if r.path.endswith("/status") else (404, {}),
            ("POST", "/*"): _post,
        },
        default_not_found=(404, {}),
    )


def make_cdn_server(
    *,
    get_act_f: Callable[[], dict[str, Any]],
    mode: list[str],
    ranges: list[str],
    mid_ent: threading.Event,
    rel_st: threading.Event,
    srv_u: list[str],
) -> MockHTTPServer:
    def _cdn_big(req: MockHTTPRequest) -> None:
        h = req.handler
        act_f = get_act_f()
        data = act_f["pay"]
        rng = req.headers.get("Range", "")
        ranges.append(rng)
        st_off = int(rng.split("=", 1)[1].split("-", 1)[0]) if rng.startswith("bytes=") else 0
        sl = data[st_off:]
        h.send_response(206 if st_off > 0 else 200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Content-Length", str(len(sl)))
        if st_off > 0:
            h.send_header("Content-Range", f"bytes {st_off}-{len(data) - 1}/{len(data)}")
        h.end_headers()
        if mode[0] == "fast":
            h.wfile.write(sl)
            return
        sent = 0
        while sent < len(sl):
            try:
                h.wfile.write(sl[sent : sent + 65536])
                h.wfile.flush()
            except OSError:
                break
            sent += 65536
            if sent >= 512 * 1024:
                mid_ent.set()
                rel_st.wait(timeout=3.0)
                time.sleep(0.02)

    return MockHTTPServer(
        {
            ("GET", "/open/ufile/files"): lambda _r: {"state": True, "code": 0, "count": 1, "data": [{"fid": "fb", "fc": "1", "fn": get_act_f()["name"], "fs": len(get_act_f()["pay"]), "pc": "pc1", "sha1": get_act_f()["sha1"], "fta": "1"}]},
            ("GET", "/cdn/big"): _cdn_big,
            ("POST", "/open/folder/get_info"): {"state": True, "code": 0, "data": {"file_id": "cid-b"}},
            ("POST", "/open/ufile/downurl"): lambda _r: {"state": True, "code": 0, "data": {"fb": {"file_name": get_act_f()["name"], "file_size": len(get_act_f()["pay"]), "pick_code": "pc1", "sha1": get_act_f()["sha1"], "url": {"url": f"{srv_u[0]}/cdn/big"}}}},
        },
        default_not_found=(404, {}),
    )


def make_ledger_resume_server(
    *,
    long_drv: str,
    long_fld: str,
    sub2: str,
    dl_f1: bytes,
    dl_f2: bytes,
    dl_s1: str,
    dl_s2: str,
    fail_dl2: list[bool],
    up_names: list[str],
    up_blobs: dict[str, bytes],
    up_bufs: dict[str, dict[int, bytes]],
    up_n: dict[str, str],
    up_p: dict[str, str],
    lg_by_p: dict[str, list[dict[str, Any]]],
    tail_ent: threading.Event,
    tail_rel: threading.Event,
    block_tail: list[bool],
    seq: list[int],
    srv_u: list[str],
) -> MockHTTPServer:
    def _put(req: MockHTTPRequest) -> MockHTTPResponse:
        _, _, _, uid, ps = req.path.split("/", 4)
        up_bufs.setdefault(uid, {})[int(ps)] = req.body
        return MockHTTPResponse(200, b"")

    def _cdn(req: MockHTTPRequest) -> Any:
        if req.path == "/cdn/f2" and fail_dl2[0]:
            return MockHTTPResponse(503, b"")
        return dl_f1 if req.path == "/cdn/f1" else dl_f2

    def _post(req: MockHTTPRequest) -> Any:
        if req.path == "/open/folder/get_info":
            return {"state": True, "code": 0, "data": {"file_id": "cid-dl"}}
        if req.path == "/open/ufile/downurl":
            p1 = "pc1" in req.text
            fid = "115-f1" if p1 else "115-f2"
            sh = dl_s1 if p1 else dl_s2
            return {"state": True, "code": 0, "data": {fid: {"url": {"url": f"{srv_u[0]}/cdn/{'f1' if p1 else 'f2'}"}, "sha1": sh}}}
        body = req.json()
        if req.path == "/oauth/authorize/qrcode":
            return {"sid": "lg-s", "qrCodeUrl": "https://openapi.alipan.com/qr/lg", "expires_in": 300}
        if req.path == "/oauth/access_token":
            return {"access_token": "lg-tok", "refresh_token": "lg-ref", "expires_in": 7200}
        if req.path == "/adrive/v1.0/user/getDriveInfo":
            return {"user_id": "lg-owner", "nick_name": "LG", "default_drive_id": long_drv}
        if req.path == "/adrive/v1.0/openFile/get_by_path":
            return {"file_id": "ali-dir", "type": "folder"}
        if req.path == "/adrive/v1.0/openFile/list":
            pid = str(body.get("parent_file_id") or "")
            if pid in ("ali-dir", "root"):
                return {"items": [{"file_id": "af1", "name": "a.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s1.upper()}, {"file_id": "af2", "name": "b.bin", "type": "file", "size": 8, "content_hash_name": "sha1", "content_hash": dl_s2.upper()}], "next_marker": ""}
            items = lg_by_p.get(pid, [])
            off = int(body.get("marker") or "0")
            lim = int(body.get("limit") or 200)
            return {"items": items[off : off + lim], "next_marker": str(off + lim) if off + lim < len(items) else ""}
        if req.path == "/adrive/v1.0/openFile/getDownloadUrl":
            return {"url": f"{srv_u[0]}/cdn/{'f1' if body.get('file_id') == 'af1' else 'f2'}"}
        if req.path == "/adrive/v1.0/openFile/create":
            if body.get("type") == "folder":
                return {"file_id": f"fld-{body.get('name')}" if body.get("name") != sub2 else long_fld, "type": "folder"}
            fn = str(body.get("name") or "")
            if fn == "zzz-tail.arw" and block_tail[0]:
                block_tail[0] = False
                tail_ent.set()
                tail_rel.wait(timeout=5.0)
            seq[0] += 1
            fid, uid = f"f-{seq[0]}", f"u-{seq[0]}"
            up_n[uid], up_p[uid] = fn, str(body.get("parent_file_id") or "")
            return {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": [{"part_number": p["part_number"], "upload_url": f"{srv_u[0]}/oss-lg/up/{uid}/{p['part_number']}"} for p in body.get("part_info_list", [])]}
        if req.path == "/adrive/v1.0/openFile/complete":
            uid = str(body.get("upload_id") or "")
            fn = up_n[uid]
            blob = b"".join(v for _, v in sorted(up_bufs[uid].items()))
            up_names.append(fn)
            up_blobs[fn] = blob
            lg_by_p.setdefault(up_p[uid], []).append({"file_id": str(body["file_id"]), "parent_file_id": up_p[uid], "name": fn, "type": "file", "size": len(blob), "content_hash_name": "sha1", "content_hash": hashlib.sha1(blob).hexdigest()})
            return {"file_id": body["file_id"], "name": fn}
        return (404, {})

    return MockHTTPServer(
        {
            ("PUT", "/*"): _put,
            ("GET", "/oauth/qrcode/lg-s/status"): {"status": "LoginSuccess", "authCode": "lg-c"},
            ("GET", "/open/ufile/files"): {"state": True, "code": 0, "count": 2, "data": [{"fid": "115-f1", "fn": "a.bin", "fc": "1", "fs": 8, "pc": "pc1", "sha1": dl_s1.upper()}, {"fid": "115-f2", "fn": "b.bin", "fc": "1", "fs": 8, "pc": "pc2", "sha1": dl_s2.upper()}]},
            ("GET", "/cdn/f1"): _cdn,
            ("GET", "/cdn/f2"): _cdn,
            ("POST", "/*"): _post,
        },
        default_not_found=(404, {}),
    )


def make_dual_cloud_server(
    *,
    cloud_lock: threading.Lock,
    cloud_files: dict[str, dict[str, Any]],
    folder_id_to_prefix: dict[str, str],
    up_pending: dict[str, dict[str, Any]],
    seq: list[int],
    srv_url: list[str],
    cloud_children: Callable[[str], tuple[list[str], list[tuple[str, dict[str, Any]]]]],
    ensure_folder_id: Callable[[str], str],
    put_cloud: Callable[..., str],
) -> MockHTTPServer:
    def _cdn(req: MockHTTPRequest) -> Any:
        fid = req.path.rsplit("/", 1)[-1]
        with cloud_lock:
            target = next((m for m in cloud_files.values() if m["fid"] == fid), None)
        if not target:
            return MockHTTPResponse(404, b"")
        return target["content"]

    def _files_115(req: MockHTTPRequest) -> Any:
        cid = req.query_first("cid", "sync-root")
        prefix = folder_id_to_prefix.get(cid, "")
        dirs, files = cloud_children(prefix)
        rows: list[dict[str, Any]] = []
        for d in dirs:
            sub_p = f"{prefix}/{d}" if prefix else d
            rows.append({"fid": ensure_folder_id(sub_p), "fn": d, "fc": "0", "fs": 0})
        for name, meta in files:
            rows.append({"fid": meta["fid"], "fn": name, "fc": "1", "fs": len(meta["content"]), "sha1": hashlib.sha1(meta["content"]).hexdigest().upper(), "pc": f"pc-{meta['fid']}", "upt": meta["mtime"]})
        return {"state": True, "count": len(rows), "data": rows}

    def _put(req: MockHTTPRequest) -> Any:
        if req.path.startswith("/bkt/"):
            obj_key = urllib.parse.unquote(req.path[len("/bkt/") :])
            info = up_pending.setdefault(obj_key, {"rel": obj_key, "parts": {}})
            if "partNumber" in req.query or "uploadId" in req.query:
                pno = int(req.query_first("partNumber", "1"))
                info.setdefault("parts", {})[pno] = req.body
                return MockHTTPResponse(200, b"", headers={"ETag": f'"e{pno}"'})
            fid = put_cloud(info.get("rel", obj_key), req.body, int(time.time()))
            return {"state": True, "data": {"file_id": fid}}
        if req.path.startswith("/ali-oss/"):
            parts = req.path.split("/")
            uid, pno = parts[2], int(parts[3])
            up_pending.setdefault(uid, {}).setdefault("parts", {})[pno] = req.body
            return MockHTTPResponse(200, b"", headers={"ETag": f'"p{pno}"'})
        return MockHTTPResponse(404, b"")

    def _post(req: MockHTTPRequest) -> Any:
        if req.path.startswith("/bkt/"):
            obj_key = urllib.parse.unquote(req.path[len("/bkt/") :])
            if "uploads" in req.raw_path and "uploadId" not in req.query:
                xml_body = f"<InitiateMultipartUploadResult><UploadId>up-{seq[0]}</UploadId></InitiateMultipartUploadResult>".encode("utf-8")
                seq[0] += 1
                return MockHTTPResponse(200, xml_body, content_type="application/xml")
            info = up_pending.get(obj_key, {})
            blob = b"".join(v for _, v in sorted(info.get("parts", {}).items()))
            fid = put_cloud(info.get("rel", obj_key), blob, int(time.time()))
            return {"state": True, "data": {"file_id": fid}}
        if req.path.startswith("/open/"):
            form = {k: v[0] for k, v in req.form().items()}
            if req.path == "/open/folder/get_info":
                return {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}}
            if req.path == "/open/folder/add":
                parent_p = folder_id_to_prefix.get(form.get("pid", "sync-root"), "")
                name = form.get("file_name", "")
                if form.get("pid") in ("0", "root") and name == "CloudRoot":
                    return {"state": True, "data": {"file_id": "sync-root"}}
                sub_p = f"{parent_p}/{name}" if parent_p else name
                return {"state": True, "data": {"file_id": ensure_folder_id(sub_p)}}
            if req.path == "/open/ufile/downurl":
                pc = form.get("pick_code", "")
                fid = pc[3:] if pc.startswith("pc-") else pc
                return {"state": True, "data": {fid: {"url": {"url": f"{srv_url[0]}/cdn/{fid}"}}}}
            if req.path == "/open/upload/init":
                cid = form.get("target", "U_1_sync-root").split("_", 2)[-1]
                parent_p = folder_id_to_prefix.get(cid, "")
                fname = form.get("file_name", "")
                rel = f"{parent_p}/{fname}" if parent_p else fname
                obj_key = f"obj-{seq[0]}-{rel}"
                seq[0] += 1
                up_pending[obj_key] = {"rel": rel, "parts": {}}
                return {"state": True, "data": {"status": 1, "bucket": "bkt", "object": obj_key, "callback": {"callback": "cb", "callback_var": "cv"}}}
            return (404, {})
        body = req.json()
        if req.path == "/adrive/v1.0/user/getDriveInfo":
            return {"user_id": "u-ali", "nick_name": "UAli", "default_drive_id": "drv-1"}
        if req.path == "/adrive/v1.0/openFile/get_by_path":
            return {"file_id": "sync-root", "type": "folder"}
        if req.path == "/adrive/v1.0/openFile/list":
            pid = str(body.get("parent_file_id") or "sync-root")
            prefix = folder_id_to_prefix.get(pid, "")
            dirs, files = cloud_children(prefix)
            items: list[dict[str, Any]] = []
            for d in dirs:
                sub_p = f"{prefix}/{d}" if prefix else d
                items.append({"file_id": ensure_folder_id(sub_p), "name": d, "type": "folder", "size": 0})
            for name, meta in files:
                items.append({"file_id": meta["fid"], "name": name, "type": "file", "size": len(meta["content"]), "content_hash_name": "sha1", "content_hash": hashlib.sha1(meta["content"]).hexdigest().upper(), "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(meta["mtime"]))})
            return {"items": items, "next_marker": ""}
        if req.path == "/adrive/v1.0/openFile/getDownloadUrl":
            return {"url": f"{srv_url[0]}/cdn/{body.get('file_id') or ''}"}
        if req.path == "/adrive/v1.0/openFile/create":
            parent_id = str(body.get("parent_file_id") or "sync-root")
            name = str(body.get("name") or "")
            if body.get("type") == "folder" and parent_id == "root" and name == "CloudRoot":
                return {"file_id": "sync-root", "type": "folder"}
            parent_p = folder_id_to_prefix.get(parent_id, "")
            rel = f"{parent_p}/{name}" if parent_p else name
            if body.get("type") == "folder":
                return {"file_id": ensure_folder_id(rel), "type": "folder"}
            seq[0] += 1
            uid, fid = f"u-{seq[0]}", f"fid-{seq[0]}"
            up_pending[uid] = {"rel": rel, "fid": fid, "parts": {}}
            return {"file_id": fid, "upload_id": uid, "rapid_upload": False, "part_info_list": [{"part_number": p["part_number"], "upload_url": f"{srv_url[0]}/ali-oss/{uid}/{p['part_number']}"} for p in body.get("part_info_list", [])]}
        if req.path == "/adrive/v1.0/openFile/complete":
            info = up_pending[str(body.get("upload_id") or "")]
            blob = b"".join(v for _, v in sorted(info["parts"].items()))
            fid = put_cloud(info["rel"], blob, int(time.time()), fid=info["fid"])
            return {"file_id": fid, "name": info["rel"].rsplit("/", 1)[-1]}
        return (404, {})

    return MockHTTPServer(
        {
            ("GET", "/cdn/*"): _cdn,
            ("GET", "/open/user/info"): {"state": True, "data": {"user_id": "u-115", "user_name": "U115"}},
            ("GET", "/open/folder/get_info"): {"state": True, "data": {"file_id": "sync-root", "file_name": "CloudRoot", "file_category": "0"}},
            ("GET", "/open/ufile/files"): _files_115,
            ("GET", "/open/upload/get_token"): lambda _r: {"state": True, "data": {"endpoint": srv_url[0], "AccessKeyId": "ak", "AccessKeySecret": "sk", "SecurityToken": "st"}},
            ("PUT", "/*"): _put,
            ("POST", "/*"): _post,
        },
        default_not_found=(404, {}),
    )
