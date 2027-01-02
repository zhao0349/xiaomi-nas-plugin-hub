"""Shared fixtures, stubs, and provider gateway helpers for CloudSync tests."""

from __future__ import annotations

import contextlib
import copy
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from shared.plugin_families.cloudsync.http_server import CloudSyncHTTPServer
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import CloudProviderError
from tests._helpers import REPO_ROOT, start_test_server

for _rt in (
    REPO_ROOT / "adapters" / "115sync" / "runtime",
    REPO_ROOT / "adapters" / "aliyundrivesync" / "runtime",
):
    if str(_rt) not in sys.path:
        sys.path.insert(0, str(_rt))

from xmhub_115sync.adapter import Open115ProviderDriver, Open115TransferAdapter
from xmhub_115sync.envelope import validate_115_api_envelope
from xmhub_aliyundrivesync.adapter import AliyunDriveOpenTransferAdapter, AliyunDriveProviderDriver
from xmhub_aliyundrivesync.envelope import validate_alipan_api_payload

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def make_real_gateway(
    *,
    timeout_sec: float = 8.0,
    api_base_overrides: dict[str, str] | None = None,
    upload_part_bytes: int | None = None,
    provider_id: str | None = None,
    **kwargs: Any,
) -> RealHttpCloudProviderGateway:
    """Create a RealHttpCloudProviderGateway wired with isolated provider driver(s)."""
    if provider_id == "115sync":
        drivers: dict[str, Any] = {"115sync": Open115ProviderDriver()}
    elif provider_id == "aliyundrivesync":
        drivers = {"aliyundrivesync": AliyunDriveProviderDriver()}
    else:
        drivers = {
            "115sync": Open115ProviderDriver(),
            "aliyundrivesync": AliyunDriveProviderDriver(),
        }
    return RealHttpCloudProviderGateway(
        timeout_sec=timeout_sec,
        api_base_overrides=api_base_overrides,
        upload_part_bytes=upload_part_bytes,
        drivers=drivers,
        **kwargs,
    )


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


@contextlib.contextmanager
def start_http_handler_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> Iterator[tuple[ThreadingHTTPServer, str]]:
    """Start a local ThreadingHTTPServer for a test handler and return `(server, base_url)`."""
    with start_test_server(ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)) as srv:
        yield srv, f"http://127.0.0.1:{srv.server_address[1]}"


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


class MemTransferIoGuard(TransferIoGuard):
    """In-memory baseline TransferIoGuard fixture shared across bidirectional sync tests."""

    def __init__(
        self,
        *,
        baseline_store: dict[str, dict[str, Any]] | None = None,
        events: list[dict[str, Any]] | None = None,
        conflict_policy: str = "conflict_copy",
        **kwargs: Any,
    ) -> None:
        super().__init__(conflict_policy=conflict_policy, **kwargs)
        self.baseline_store: dict[str, dict[str, Any]] = baseline_store if baseline_store is not None else {}
        self.events: list[dict[str, Any]] = events if events is not None else []

    def read_baseline_ledger(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
        _ = kwargs
        return copy.deepcopy(self.baseline_store)

    def save_baseline_ledger(self, files_map: dict[str, dict[str, Any]], **kwargs: Any) -> bool:
        _ = kwargs
        self.baseline_store.clear()
        self.baseline_store.update(copy.deepcopy(files_map))
        return True

    def record_transfer_event(self, **kwargs: Any) -> None:
        self.events.append(dict(kwargs))


__all__ = [
    "AliyunDriveOpenTransferAdapter",
    "AliyunDriveProviderDriver",
    "MemTransferIoGuard",
    "Open115ProviderDriver",
    "Open115TransferAdapter",
    "StubCloudGateway",
    "_NO_PROXY_OPEN",
    "_connect_stub",
    "_http_client",
    "_run_capture",
    "_send_json_resp",
    "_wait_until",
    "make_real_gateway",
    "start_http_handler_server",
    "validate_115_api_envelope",
    "validate_alipan_api_payload",
]
