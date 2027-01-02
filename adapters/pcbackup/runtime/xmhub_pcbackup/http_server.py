"""Zero-trust HTTP and Unix-socket server for PC Backup (`xmhub_pcbackup`)."""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import (
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    leaf_certificate_sha256,
    read_regular_file_bytes,
)

from .backend import PcBackupBackend
from .constants import (
    PCBACKUP_COMPANION_ALLOWED_ROUTES,
    PCBACKUP_PROTOCOL_VERSION,
    SHA256_HEX_RE,
    _safe_int,
)

class _CompanionFailureLimiter:
    """Bounded sliding-window failure rate limiter (valid requests are never throttled)."""

    def __init__(
        self,
        *,
        max_failures: int = 8,
        window_sec: float = 60.0,
        cooldown_sec: float = 30.0,
        max_buckets: int = 64,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.cooldown_sec = cooldown_sec
        self.max_buckets = max_buckets
        self.clock = clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[list[float], float]] = {}

    def check_allowed(self, bucket_key: str) -> tuple[bool, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                return True, 0
            failures, cooldown_until = entry
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999))
            pruned = [ts for ts in failures if (now - ts) <= self.window_sec]
            if pruned:
                self._buckets[key] = (pruned, 0.0)
            else:
                self._buckets.pop(key, None)
            return True, 0

    def record_failure(self, bucket_key: str) -> int:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            pruned = [ts for ts in failures if (now - ts) <= self.window_sec]
            pruned.append(now)
            if len(pruned) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
            self._buckets.pop(key, None)
            self._buckets[key] = (pruned, cooldown_until)
            while len(self._buckets) > self.max_buckets:
                evict = next((k for k in self._buckets if k != key), next(iter(self._buckets)))
                self._buckets.pop(evict, None)
            return max(0, int(cooldown_until - now + 0.999)) if cooldown_until > now else 0

    def record_success(self, bucket_key: str) -> None:
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._buckets.pop(key, None)


class PcBackupHTTPServer(ZeroTrustPluginHTTPServer):
    """Zero-trust HTTP/Unix-socket server for NAS-side pcbackup."""

    MAX_CONCURRENT_CHUNK_DECODES = 4

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: PcBackupBackend,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        default_dedicated_socket: str | Path | None = "/run/xiaomi-pcbackup/http.sock",
        max_concurrent_requests: int = ZeroTrustPluginHTTPServer.DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = ZeroTrustPluginHTTPServer.DEFAULT_REQUEST_TIMEOUT_SEC,
        lan_tls_cert_path: Path | None = None,
        lan_tls_cert_sha256: str | None = None,
        lan_tls_port: int = 18443,
        companion_release_manifest_path: Path | None = None,
    ) -> None:
        self.backend = backend
        self._chunk_decode_slots = threading.BoundedSemaphore(self.MAX_CONCURRENT_CHUNK_DECODES)
        self.pairing_limiter = _CompanionFailureLimiter(max_failures=6, window_sec=60.0, cooldown_sec=30.0)
        self.companion_auth_limiter = _CompanionFailureLimiter(max_failures=12, window_sec=60.0, cooldown_sec=30.0)
        self.lan_tls_cert_path = Path(lan_tls_cert_path) if lan_tls_cert_path is not None else None
        self.lan_tls_cert_sha256 = (lan_tls_cert_sha256 or "").strip().lower() or None
        self.lan_tls_port = int(lan_tls_port)
        self.companion_release_manifest_path = (
            Path(companion_release_manifest_path) if companion_release_manifest_path is not None else None
        )
        super().__init__(
            address,
            PcBackupRequestHandler,
            plugin_id="pcbackup",
            ui_key="pcbackup",
            cookie_name="xiaomi_pcbackup_session",
            session_header_name="X-Pcbackup-Session",
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz", "/api/health"),
            default_dedicated_socket=default_dedicated_socket,
            max_concurrent_requests=max_concurrent_requests,
            request_timeout_sec=request_timeout_sec,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )


class PcBackupRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 12 * 1024 * 1024

    @property
    def pb_server(self) -> PcBackupHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    def _resolve_lan_tls_cert_info(self) -> tuple[str | None, int]:
        port = self.pb_server.lan_tls_port
        raw_port_hdr = (self.headers.get("X-Xiaomi-LAN-TLS-Port") or "").strip()
        if raw_port_hdr.isdigit() and 1 <= int(raw_port_hdr) <= 65535 and (
            self.pb_server.dev or self._has_valid_cgi_proxy_token()
        ):
            port = int(raw_port_hdr)

        raw_fp_hdr = (self.headers.get("X-Xiaomi-LAN-TLS-Cert-SHA256") or "").strip().lower()
        if SHA256_HEX_RE.fullmatch(raw_fp_hdr) and (self.pb_server.dev or self._has_valid_cgi_proxy_token()):
            return raw_fp_hdr, port

        if self.pb_server.lan_tls_cert_sha256 and SHA256_HEX_RE.fullmatch(self.pb_server.lan_tls_cert_sha256):
            return self.pb_server.lan_tls_cert_sha256, port

        cert_path = self.pb_server.lan_tls_cert_path
        if cert_path is not None:
            try:
                if not cert_path.parent.is_symlink() and not cert_path.is_symlink() and cert_path.is_file():
                    pem_text = read_regular_file_bytes(cert_path, max_bytes=65536).decode("utf-8")
                    return leaf_certificate_sha256(pem_text), port
            except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                pass
        return None, port

    def _companion_release_info(self) -> dict[str, Any]:
        default_info: dict[str, Any] = {
            "available": False,
            "version": "0.1.0",
            "protocolVersion": PCBACKUP_PROTOCOL_VERSION,
            "arch": "win-x64",
            "packaging": "pyinstaller-onedir-zip",
            "authenticodeSigned": False,
            "signatureType": "project-p256-detached",
            "downloadUrl": None,
            "sha256": None,
            "filename": None,
        }
        m_path = self.pb_server.companion_release_manifest_path
        if m_path is None or m_path.is_symlink() or not m_path.is_file():
            return default_info
        try:
            doc = json.loads(read_regular_file_bytes(m_path, max_bytes=65536).decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
            return default_info
        if not isinstance(doc, dict):
            return default_info
        art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
        raw_url = doc.get("downloadUrl")
        safe_url = None
        if isinstance(raw_url, str):
            try:
                candidate = raw_url.strip()
                parsed = urllib.parse.urlsplit(candidate)
                if (parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
                        and not any(c.isspace() or ord(c) < 32 for c in candidate)
                        and (parsed.port is None or 0 < parsed.port < 65536)):
                    safe_url = candidate
            except ValueError:
                pass
        sha256 = art.get("sha256")
        verified_digest_format = sha256.lower() if isinstance(sha256, str) and re.fullmatch(r"[a-fA-F0-9]{64}", sha256) else None
        return {
            "available": bool(safe_url and verified_digest_format),
            "version": str(doc.get("version") or "0.1.0")[:40],
            "protocolVersion": _safe_int(doc.get("protocolVersion"), PCBACKUP_PROTOCOL_VERSION)
            or PCBACKUP_PROTOCOL_VERSION,
            "arch": str(doc.get("arch") or "win-x64")[:32],
            "packaging": str(doc.get("packaging") or "pyinstaller-onedir-zip")[:48],
            "authenticodeSigned": bool(doc.get("authenticodeSigned", False)),
            "signatureType": str(doc.get("signatureType") or "project-p256-detached")[:48],
            "downloadUrl": safe_url,
            "sha256": verified_digest_format,
            "filename": str(art.get("filename") or "").strip() or None,
        }

    def _is_companion_gateway_request(self) -> bool:
        if (self.headers.get("X-Xiaomi-Companion-Gateway") or "").strip() == "1":
            return True
        auth_vals = self._header_values("Authorization")
        return bool(auth_vals and auth_vals[0].strip().lower().startswith("bearer "))

    def _verify_companion_channel_and_origin(self, method: str, sub_path: str) -> bool:
        if (method, sub_path) not in PCBACKUP_COMPANION_ALLOWED_ROUTES:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "伴侣令牌仅允许访问受限 PC 备份接口"},
            )
            return False
        if (self.headers.get("Origin") or "").strip() or (
            self.headers.get("Sec-Fetch-Site") or ""
        ).strip().lower() == "cross-site":
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "BROWSER_ORIGIN_FORBIDDEN", "error": "拒绝浏览器跨源调用伴侣接口"},
            )
            return False
        if self.pb_server.dev:
            return True
        if self.headers.get("X-Xiaomi-Proxy-Token") is not None:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "禁止从 App 代理通道进入伴侣认证模式"},
            )
            return False
        if self.pb_server.cgi_proxy_token:
            if (self.headers.get("X-Xiaomi-Companion-Gateway") or "").strip() != "1":
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "GATEWAY_REQUIRED", "error": "缺少网关认证头"})
                return False
            if not self._has_valid_cgi_proxy_token():
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "INVALID_GATEWAY_TOKEN", "error": "网关凭证校验失败"})
                return False
            acct = (self.headers.get("X-Xiaomi-Authenticated-User") or "").strip()
            if not acct or acct not in {self.pb_server.user_id, self.pb_server.uid_num}:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "IDENTITY_FORBIDDEN", "error": "账号不匹配"})
                return False
            return True
        if not self.pb_server.trusted_proxy:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "errorCode": "UNTRUSTED_CHANNEL", "error": "非可信通道禁止调用"})
            return False
        return True

    def _require_companion_device(self, method: str, sub_path: str) -> dict[str, Any] | None:
        if not self._verify_companion_channel_and_origin(method, sub_path):
            return None
        auth_vals = self._header_values("Authorization")
        if len(auth_vals) > 1:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.BAD_REQUEST, {"ok": False, "errorCode": "DUPLICATE_HEADER"})
            return None
        raw_auth = auth_vals[0].strip() if auth_vals else ""
        token = ""
        if raw_auth.lower().startswith("bearer "):
            token = raw_auth[7:].strip()
        client_bucket = self._effective_client_ip()
        if not token:
            allowed, retry_after = self.pb_server.companion_auth_limiter.check_allowed(client_bucket)
            if not allowed:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "COMPANION_RATE_LIMITED", "retryAfterSec": retry_after, "error": "认证失败过多，请稍后重试"},
                )
                return None
            self.pb_server.companion_auth_limiter.record_failure(client_bucket)
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "errorCode": "MISSING_COMPANION_TOKEN", "error": "缺少伴侣认证令牌"})
            return None
        try:
            dev = self.pb_server.backend.authenticate_device_token(token)
        except SecurityBoundaryError as exc:
            err_bucket = f"{client_bucket}:{exc.code}"
            allowed, retry_after = self.pb_server.companion_auth_limiter.check_allowed(err_bucket)
            if not allowed:
                if method == "POST":
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "COMPANION_RATE_LIMITED", "retryAfterSec": retry_after, "error": "认证失败过多，请稍后重试"},
                )
                return None
            self.pb_server.companion_auth_limiter.record_failure(err_bucket)
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(exc.status, {"ok": False, "errorCode": exc.code, "error": exc.message})
            return None
        return dev

    def _reject_if_companion_bearer_on_admin_route(self, method: str) -> bool:
        if self._is_companion_gateway_request() and self._extract_session_token() is None:
            if method == "POST":
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "COMPANION_ROUTE_FORBIDDEN", "error": "伴侣令牌无权访问管理端接口"},
            )
            return True
        return False

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-pcbackup"})
            return
        if sub_path == "/api/select-folder":
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "deviceScope": "nas",
                    "errorCode": "NAS_SELECT_FOLDER_FORBIDDEN",
                    "error": "NAS 服务端禁止提供本机源目录选择接口，请在 Windows 伴侣客户端本机界面中授权目录",
                },
            )
            return
        if sub_path == "/api/companion/jobs":
            dev = self._require_companion_device("GET", sub_path)
            if dev is None:
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "deviceId": dev["deviceId"],
                    "jobs": self.pb_server.backend.list_jobs_for_device(dev["deviceId"]),
                },
            )
            return
        if sub_path == "/api/jobs/session":
            dev = self._require_companion_device("GET", sub_path)
            if dev is None:
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            res = self.pb_server.backend.get_resumable_session(
                job_id=job_id,
                auth_device_id=dev["deviceId"],
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if self._reject_if_companion_bearer_on_admin_route("GET"):
            return
        if sub_path == "/api/companion/devices":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "devices": self.pb_server.backend.list_devices()},
            )
            return
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self._build_full_status_payload())
            return
        if sub_path == "/api/jobs":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query, keep_blank_values=True)
            raw_modes = params.get("mode")
            if raw_modes is not None and len(raw_modes) > 1:
                raise SecurityBoundaryError(
                    "INVALID_MODE",
                    "mode 参数仅支持 light 或 full",
                    int(HTTPStatus.BAD_REQUEST),
                )
            mode = (raw_modes[0] if raw_modes else "").strip()
            if mode == "light":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "jobs": self.pb_server.backend.list_jobs(),
                        "devices": self.pb_server.backend.list_devices(),
                    },
                )
                return
            if mode not in ("", "full"):
                raise SecurityBoundaryError(
                    "INVALID_MODE",
                    "mode 参数仅支持 light 或 full",
                    int(HTTPStatus.BAD_REQUEST),
                )
            self._send_json(HTTPStatus.OK, self._build_full_status_payload())
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            parent = params.get("parent", [""])[0]
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "directories": self.pb_server.backend.sandbox.list_directories(parent)},
            )
            return
        if sub_path == "/api/jobs/browse":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_dir = (params.get("path") or [""])[0]
            inc_raw = (params.get("includeDeleted") or ["0"])[0].strip().lower()
            include_deleted = inc_raw in ("1", "true", "yes")
            res = self.pb_server.backend.browse_job_files(
                job_id=job_id,
                rel_dir=rel_dir,
                include_deleted=include_deleted,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/versions":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_path = (params.get("relPath") or [""])[0]
            res = self.pb_server.backend.list_file_versions(
                job_id=job_id,
                rel_path=rel_path,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/download":
            if not self._require_auth(mutate=False):
                return
            params = urllib.parse.parse_qs(query)
            job_id = (params.get("jobId") or [""])[0].strip()
            rel_path = (params.get("relPath") or [""])[0]
            version_id = (params.get("versionId") or [""])[0].strip() or None
            fd, file_size, download_name = self.pb_server.backend.open_download_file(
                job_id=job_id,
                rel_path=rel_path,
                version_id=version_id,
            )
            try:
                ascii_fallback = re.sub(r'[^A-Za-z0-9._-]', "_", download_name) or "download.bin"
                encoded_name = urllib.parse.quote(download_name, safe="")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(file_size))
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header(
                    "Content-Disposition",
                    f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_name}',
                )
                self.end_headers()
                if self.command != "HEAD":
                    remaining = file_size
                    while remaining > 0:
                        chunk = os.read(fd, min(PcBackupBackend.STREAM_BUFFER_BYTES, remaining))
                        if not chunk:
                            self.close_connection = True
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
            finally:
                os.close(fd)
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def _build_full_status_payload(self) -> dict[str, Any]:
        pool_ready = self.pb_server.backend.sandbox.is_pool_ready()
        cert_fp, tls_port = self._resolve_lan_tls_cert_info()
        return {
            "ok": True,
            "poolReady": pool_ready,
            "jobs": self.pb_server.backend.list_jobs(),
            "devices": self.pb_server.backend.list_devices(),
            "lanTlsCertSha256": cert_fp,
            "lanTlsPort": tls_port,
            "companionRelease": self._companion_release_info(),
            "directories": (
                self.pb_server.backend.sandbox.list_directories()
                if pool_ready
                else []
            ),
        }

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/select-folder":
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {
                    "ok": False,
                    "deviceScope": "nas",
                    "errorCode": "NAS_SELECT_FOLDER_FORBIDDEN",
                    "error": "NAS 服务端禁止实现或代理 /api/select-folder",
                },
            )
            return
        if sub_path == "/api/companion/exchange":
            if not self._verify_companion_channel_and_origin("POST", sub_path):
                return
            client_bucket = self._effective_client_ip()
            allowed, retry_after = self.pb_server.pairing_limiter.check_allowed(client_bucket)
            if not allowed:
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.TOO_MANY_REQUESTS,
                    {"ok": False, "errorCode": "PAIRING_RATE_LIMITED", "retryAfterSec": retry_after, "error": "配对请求过于频繁，请稍后重试"},
                )
                return
            body = self._read_json_object(
                max_bytes=16384,
                allowed_keys={"pairCode", "deviceName", "clientVersion", "protocolVersion", "authorizedSources"},
            )
            proto_ver = body.get("protocolVersion", PCBACKUP_PROTOCOL_VERSION)
            if not isinstance(proto_ver, int) or isinstance(proto_ver, bool):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "protocolVersion 必须为整数", int(HTTPStatus.BAD_REQUEST))
            try:
                res = self.pb_server.backend.exchange_pairing(
                    pair_code=self._opt_str(body, "pairCode"),
                    device_name=self._opt_str(body, "deviceName"),
                    client_version=self._opt_str(body, "clientVersion", default="0.1.0"),
                    protocol_version=proto_ver,
                    authorized_sources=body.get("authorizedSources"),
                )
            except SecurityBoundaryError as exc:
                if exc.status == int(HTTPStatus.UNAUTHORIZED):
                    self.pb_server.pairing_limiter.record_failure(client_bucket)
                raise
            self.pb_server.pairing_limiter.record_success(client_bucket)
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/heartbeat":
            dev = self._require_companion_device("POST", sub_path)
            if dev is None:
                return
            body = self._read_json_object(
                max_bytes=262144,
                allowed_keys={"deviceName", "clientVersion", "authorizedSources"},
            )
            res = self.pb_server.backend.companion_heartbeat(
                device_id=dev["deviceId"],
                device_name=self._opt_str(body, "deviceName") or None,
                client_version=self._opt_str(body, "clientVersion") or None,
                authorized_sources=body.get("authorizedSources") if "authorizedSources" in body else None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/job-state":
            dev = self._require_companion_device("POST", sub_path)
            if dev is None:
                return
            body = self._read_json_object(
                max_bytes=131072,
                allowed_keys={
                    "jobId",
                    "phase",
                    "localPaused",
                    "percent",
                    "transferredBytesText",
                    "lastSyncAt",
                    "commandAck",
                    "reportSummary",
                    "runId",
                },
            )
            local_paused_raw = body.get("localPaused")
            if local_paused_raw is not None and not isinstance(local_paused_raw, bool):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "localPaused 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            pct_raw = body.get("percent")
            if pct_raw is not None and (not isinstance(pct_raw, int) or isinstance(pct_raw, bool)):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "percent 必须为整数", int(HTTPStatus.BAD_REQUEST))
            cmd_ack_raw = body.get("commandAck")
            if cmd_ack_raw is not None and not isinstance(cmd_ack_raw, dict):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "commandAck 必须为对象", int(HTTPStatus.BAD_REQUEST))
            rep_sum_raw = body.get("reportSummary")
            if rep_sum_raw is not None and not isinstance(rep_sum_raw, dict):
                raise SecurityBoundaryError("INVALID_FIELD_TYPE", "reportSummary 必须为对象", int(HTTPStatus.BAD_REQUEST))
            res = self.pb_server.backend.report_job_state(
                job_id=self._opt_str(body, "jobId"),
                auth_device_id=dev["deviceId"],
                phase=self._opt_str(body, "phase"),
                local_paused=local_paused_raw,
                percent=pct_raw,
                transferred_bytes_text=self._opt_str(body, "transferredBytesText") or None,
                last_sync_at=self._opt_str(body, "lastSyncAt") or None,
                command_ack=cmd_ack_raw,
                report_summary=rep_sum_raw,
                run_id=self._opt_str(body, "runId") or None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/plan":
            auth_device_id: str | None = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=10 * 1024 * 1024,
                allowed_keys={"jobId", "files", "mode", "runId", "fullVerify"},
            )
            files = body.get("files")
            if not isinstance(files, list):
                raise SecurityBoundaryError("INVALID_MANIFEST", "files 字段必须为数组", int(HTTPStatus.BAD_REQUEST))
            if "fullVerify" in body:
                full_verify_raw = body["fullVerify"]
                if not isinstance(full_verify_raw, bool):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "fullVerify 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
                full_verify = full_verify_raw
            else:
                full_verify = False
            res = self.pb_server.backend.plan_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                files=files,
                mode=self._opt_str(body, "mode", default="full"),
                run_id=self._opt_str(body, "runId") or None,
                auth_device_id=auth_device_id,
                full_verify=full_verify,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/chunk":
            auth_device_id = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            if not self.pb_server._chunk_decode_slots.acquire(timeout=30.0):
                self._drain_small_request_body()
                raise SecurityBoundaryError(
                    "UPLOAD_QUEUE_BUSY",
                    "大文件分片上传并发已达内存保护上限，请稍后重试",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            try:
                body = self._read_json_object(
                    allowed_keys={"jobId", "sessionId", "relPath", "offset", "dataBase64", "chunkSha256", "fileSha256"}
                )
                offset = body.get("offset")
                if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
                    raise SecurityBoundaryError("INVALID_OFFSET", "offset 必须为非负整数", int(HTTPStatus.BAD_REQUEST))
                try:
                    raw_chunk = base64.b64decode(self._opt_str(body, "dataBase64"), validate=True)
                except SecurityBoundaryError:
                    raise
                except Exception as exc:
                    raise SecurityBoundaryError(
                        "INVALID_BASE64",
                        "dataBase64 不是有效的 Base64 编码",
                        int(HTTPStatus.BAD_REQUEST),
                    ) from exc
                del body["dataBase64"]
                res = self.pb_server.backend.upload_chunk(
                    job_id=self._opt_str(body, "jobId"),
                    session_id=self._opt_str(body, "sessionId"),
                    rel_path=body.get("relPath"),
                    offset=offset,
                    chunk_bytes=raw_chunk,
                    chunk_sha256=self._opt_str(body, "chunkSha256") or None,
                    file_sha256=self._opt_str(body, "fileSha256") or None,
                    auth_device_id=auth_device_id,
                )
            finally:
                self.pb_server._chunk_decode_slots.release()
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/commit":
            auth_device_id = None
            if self._is_companion_gateway_request():
                dev = self._require_companion_device("POST", sub_path)
                if dev is None:
                    return
                auth_device_id = dev["deviceId"]
            elif not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=65536,
                allowed_keys={"jobId", "sessionId", "excludeRelPaths"},
            )
            if "excludeRelPaths" in body:
                raw_excludes = body.get("excludeRelPaths")
                if not isinstance(raw_excludes, list):
                    raise SecurityBoundaryError(
                        "INVALID_EXCLUDE_PATHS",
                        "excludeRelPaths 必须是字符串相对路径数组",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                exclude_rel_paths: list[str] | None = raw_excludes
            else:
                exclude_rel_paths = None
            res = self.pb_server.backend.commit_incremental_sync(
                job_id=self._opt_str(body, "jobId"),
                session_id=self._opt_str(body, "sessionId"),
                exclude_rel_paths=exclude_rel_paths,
                auth_device_id=auth_device_id,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if self._reject_if_companion_bearer_on_admin_route("POST"):
            return
        if sub_path == "/api/companion/pairings":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"nasUrl", "label"})
            cert_fp, tls_port = self._resolve_lan_tls_cert_info()
            if not cert_fp:
                raise SecurityBoundaryError(
                    "LAN_TLS_CERT_UNAVAILABLE",
                    "未检测到 NAS 局域网 HTTPS 证书指纹，无法生成可信配对串",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )
            raw_nas_url = self._opt_str(body, "nasUrl")
            if not raw_nas_url.strip():
                host_hdr = (self.headers.get("Host") or "").strip()
                if not host_hdr or any(ord(c) < 32 or ord(c) == 127 for c in host_hdr):
                    raise SecurityBoundaryError("INVALID_NAS_URL", "请提供有效的 NAS HTTPS 访问地址", int(HTTPStatus.BAD_REQUEST))
                if host_hdr.startswith("["):
                    host_only = host_hdr.split("]", 1)[0] + "]"
                else:
                    host_only = host_hdr.split(":", 1)[0]
                raw_nas_url = f"https://{host_only}:{tls_port}"
            res = self.pb_server.backend.create_pairing(
                nas_url=raw_nas_url,
                cert_sha256=cert_fp,
                label=self._opt_str(body, "label"),
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/companion/devices/revoke":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"deviceId"})
            res = self.pb_server.backend.revoke_device(device_id=self._opt_str(body, "deviceId"))
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"parentPath", "name"})
            parent = self._opt_str(body, "parentPath") or self.pb_server.backend.sandbox.default_logical_root
            created = self.pb_server.backend.sandbox.create_subdirectory(
                parent,
                self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "path": created,
                    "directories": self.pb_server.backend.sandbox.list_directories(parent),
                },
            )
            return
        if sub_path == "/api/jobs":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"deviceId", "sourceId", "nasTargetPath", "schedule", "retentionPolicy"},
            )
            job = self.pb_server.backend.create_job(
                device_id=self._opt_str(body, "deviceId"),
                source_id=self._opt_str(body, "sourceId"),
                nas_target_path=self._opt_str(body, "nasTargetPath"),
                schedule=self._opt_str(body, "schedule", default="6h"),
                retention_policy=body.get("retentionPolicy") if "retentionPolicy" in body else None,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "job": job})
            return
        if sub_path == "/api/jobs/retention":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=4096,
                allowed_keys={"jobId", "retentionPolicy"},
            )
            res = self.pb_server.backend.update_job_retention(
                job_id=self._opt_str(body, "jobId"),
                retention_policy=body.get("retentionPolicy"),
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/restore":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"jobId", "relPath", "versionId", "targetMode", "targetDir"},
            )
            res = self.pb_server.backend.restore_file_version(
                job_id=self._opt_str(body, "jobId"),
                rel_path=body.get("relPath"),
                version_id=self._opt_str(body, "versionId") or None,
                target_mode=self._opt_str(body, "targetMode", default="original"),
                target_dir=self._opt_str(body, "targetDir") or None,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        if sub_path == "/api/jobs/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"jobId", "action"})
            job_id_val = self._opt_str(body, "jobId")
            action_val = self._opt_str(body, "action")
            res = self.pb_server.backend.mutate_job(
                job_id=job_id_val,
                action=action_val,
            )
            self._send_json(HTTPStatus.OK, res)
            return
        super().handle_api_post(base_prefix, sub_path)
