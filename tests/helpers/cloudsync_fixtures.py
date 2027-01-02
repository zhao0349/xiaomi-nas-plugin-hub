"""Shared test fixtures and provider loaders for R5 CloudSync test suites."""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Callable

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _rt in (
    _REPO_ROOT / "adapters" / "115sync" / "runtime",
    _REPO_ROOT / "adapters" / "aliyundrivesync" / "runtime",
):
    _rt_str = str(_rt)
    if _rt_str not in sys.path:
        sys.path.insert(0, _rt_str)

import xmhub_115sync  # noqa: E402, F401
import xmhub_aliyundrivesync  # noqa: E402, F401
from xmhub_115sync import (  # noqa: E402
    CloudSyncHTTPServer,
    envelope as xmhub_115sync_envelope,
    transfer_adapter as xmhub_115sync_adapter,
    transfer_upload as xmhub_115sync_upload,
)
from xmhub_115sync.envelope import (  # noqa: E402
    _build_oss_v1_url_and_headers,
    _parse_oss_initiate_upload_id,
    validate_115_api_envelope,
)
from xmhub_115sync.transfer_adapter import Open115TransferAdapter  # noqa: E402
from xmhub_aliyundrivesync import (  # noqa: E402
    envelope as xmhub_alipan_envelope,
    transfer_adapter as xmhub_alipan_adapter,
    transfer_upload as xmhub_alipan_upload,
)
from xmhub_aliyundrivesync.envelope import validate_alipan_api_payload  # noqa: E402
from xmhub_aliyundrivesync.transfer_adapter import AliyunDriveOpenTransferAdapter  # noqa: E402

from shared.plugin_families.cloudsync import (  # noqa: E402
    CloudProviderError,
    CloudProviderGateway,
    CloudSyncBackend,
)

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


def _http_client(
    srv: CloudSyncHTTPServer,
    provider_id: str = "115sync",
    user_id: str = "u10001",
    proxy_token: str = "cs-proxy-tok",
):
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
        resume_offset_bytes: int,
        progress_callback: Callable[[int, int, bool], bool],
        **_kw: Any,
    ) -> dict[str, Any]:
        for _ in range(25):
            if not progress_callback(45, resume_offset_bytes, False):
                return {"aborted": True, "offsetBytes": resume_offset_bytes}
            time.sleep(0.02)
        return {"aborted": True, "offsetBytes": resume_offset_bytes}


def _connect_stub(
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


__all__ = [
    "AliyunDriveOpenTransferAdapter",
    "Open115TransferAdapter",
    "StubCloudGateway",
    "_NO_PROXY_OPEN",
    "_build_oss_v1_url_and_headers",
    "_connect_stub",
    "_http_client",
    "_parse_oss_initiate_upload_id",
    "_run_capture",
    "_send_json_resp",
    "_wait_until",
    "validate_115_api_envelope",
    "validate_alipan_api_payload",
    "xmhub_115sync_adapter",
    "xmhub_115sync_envelope",
    "xmhub_115sync_upload",
    "xmhub_alipan_adapter",
    "xmhub_alipan_envelope",
    "xmhub_alipan_upload",
]
