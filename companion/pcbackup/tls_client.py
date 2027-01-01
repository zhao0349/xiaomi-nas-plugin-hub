"""Strict TLS fingerprint-pinned HTTPS client (pins leaf DER SHA-256 BEFORE sending any byte)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import socket
import ssl
from typing import Any
from urllib.parse import quote, urlparse

from . import __version__, PROTOCOL_VERSION
from .config import SHA256_HEX_RE, validate_https_nas_url


class TlsPinMismatchError(RuntimeError):
    """Raised immediately after TLS handshake (before any HTTP bytes are sent) on cert mismatch."""

    def __init__(self, *, expected: str, actual: str) -> None:
        super().__init__(
            f"NAS TLS 证书指纹不匹配（已中止连接且未发送凭据）：预期 {expected[:16]}...，实际 {actual[:16]}..."
        )
        self.expected = expected
        self.actual = actual


class RedirectDisallowedError(RuntimeError):
    """Raised if NAS attempts an HTTP redirect (prevents leaking Authorization across origins)."""


class NasApiError(RuntimeError):
    """Structured HTTP/JSON error returned by NAS pcbackup endpoint."""

    def __init__(self, *, status: int, error_code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.message = message


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection verifying leaf certificate DER SHA-256 on EVERY new TLS connection."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        expected_cert_sha256: str,
        timeout: float = 30.0,
    ) -> None:
        norm_fp = (expected_cert_sha256 or "").strip().lower()
        if not SHA256_HEX_RE.fullmatch(norm_fp):
            raise ValueError("Invalid expected_cert_sha256")
        self.expected_cert_sha256 = norm_fp
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        if hasattr(ssl, "OP_NO_COMPRESSION"):
            ctx.options |= ssl.OP_NO_COMPRESSION
        super().__init__(host, port=port, timeout=timeout, context=ctx)

    def connect(self) -> None:
        raw_sock = socket.create_connection((self.host, self.port), self.timeout, self.source_address)
        tls_sock: ssl.SSLSocket | None = None
        try:
            tls_sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
            der = tls_sock.getpeercert(binary_form=True)
            actual_fp = hashlib.sha256(der).hexdigest() if der else ""
            if not der or not secrets.compare_digest(actual_fp, self.expected_cert_sha256):
                try:
                    tls_sock.close()
                except OSError:
                    pass
                self.sock = None
                raise TlsPinMismatchError(expected=self.expected_cert_sha256, actual=actual_fp or "none")
            self.sock = tls_sock
        except Exception:
            if tls_sock is not None:
                try:
                    tls_sock.close()
                except OSError:
                    pass
            try:
                raw_sock.close()
            except OSError:
                pass
            self.sock = None
            raise


class PinnedNasClient:
    """Outbound-only HTTPS client talking exclusively to allowlisted /apps/pcbackup/api/* endpoints."""

    def __init__(
        self,
        *,
        nas_url: str,
        cert_sha256: str,
        device_token: str | None = None,
        base_path_prefix: str = "/apps/pcbackup",
        timeout: float = 45.0,
    ) -> None:
        self.nas_url = validate_https_nas_url(nas_url)
        parsed = urlparse(self.nas_url)
        assert parsed.hostname
        self.host = parsed.hostname
        self.port = parsed.port or 443
        norm_fp = (cert_sha256 or "").strip().lower()
        if not SHA256_HEX_RE.fullmatch(norm_fp):
            raise ValueError("Invalid cert_sha256 pin")
        self.cert_sha256 = norm_fp
        self.device_token = device_token
        self.base_path_prefix = base_path_prefix.rstrip("/")
        self.timeout = float(timeout)

    def _request_json(
        self,
        method: str,
        subpath: str,
        *,
        payload: dict[str, Any] | None = None,
        include_bearer: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {
            "Accept": "application/json",
            "User-Agent": f"XiaomiPCBackupCompanion/{__version__}",
        }
        if include_bearer:
            if not self.device_token:
                raise NasApiError(status=401, error_code="MISSING_COMPANION_TOKEN", message="缺少伴侣设备同步令牌")
            headers["Authorization"] = f"Bearer {self.device_token}"

        body_bytes: bytes | None = None
        if payload is not None:
            body_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"

        conn = PinnedHTTPSConnection(
            self.host,
            self.port,
            expected_cert_sha256=self.cert_sha256,
            timeout=timeout or self.timeout,
        )
        try:
            conn.request(method, f"{self.base_path_prefix}{subpath}", body=body_bytes, headers=headers)
            resp = conn.getresponse()
            raw_resp = resp.read()
        finally:
            conn.close()

        if 300 <= resp.status < 400:
            raise RedirectDisallowedError(f"NAS 返回重定向 ({resp.status})，出于安全策略拒绝跟随并中止发送凭据")

        try:
            parsed = json.loads(raw_resp.decode("utf-8")) if raw_resp else {}
        except (UnicodeDecodeError, ValueError):
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}

        if resp.status >= 400:
            code = str(parsed.get("errorCode") or f"HTTP_{resp.status}")
            msg = str(parsed.get("error") or f"NAS 请求失败 (HTTP {resp.status})")
            raise NasApiError(status=resp.status, error_code=code, message=msg)
        return parsed

    def exchange_pairing(
        self,
        *,
        pair_code: str,
        device_name: str,
        authorized_sources: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/companion/exchange",
            payload={
                "pairCode": pair_code,
                "deviceName": device_name,
                "clientVersion": __version__,
                "protocolVersion": PROTOCOL_VERSION,
                "authorizedSources": authorized_sources,
            },
            include_bearer=False,
            timeout=20.0,
        )

    def heartbeat(
        self,
        *,
        device_name: str,
        authorized_sources: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            "/api/companion/heartbeat",
            payload={
                "deviceName": device_name,
                "clientVersion": __version__,
                "authorizedSources": authorized_sources,
            },
            timeout=20.0,
        )

    def get_jobs(self) -> list[dict[str, Any]]:
        doc = self._request_json("GET", "/api/companion/jobs", timeout=20.0)
        jobs = doc.get("jobs")
        return jobs if isinstance(jobs, list) else []

    def get_resumable_session(self, job_id: str) -> dict[str, Any] | None:
        doc = self._request_json("GET", f"/api/jobs/session?jobId={quote(job_id, safe='')}", timeout=20.0)
        sess = doc.get("session")
        return sess if isinstance(sess, dict) else None

    def plan_batch(
        self,
        *,
        job_id: str,
        files: list[dict[str, Any]],
        run_id: str,
        full_verify: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "jobId": job_id,
            "files": files,
            "mode": "batch",
            "runId": run_id,
        }
        if full_verify:
            payload["fullVerify"] = True
        try:
            return self._request_json(
                "POST",
                "/api/jobs/plan",
                payload=payload,
                timeout=300.0 if full_verify else 60.0,
            )
        except NasApiError as exc:
            if full_verify and exc.status == 400 and exc.error_code == "UNEXPECTED_FIELDS":
                raise NasApiError(
                    status=exc.status,
                    error_code=exc.error_code,
                    message="当前 NAS 端 PC 增量备份插件版本不支持完整校验（fullVerify），请先升级 NAS 端插件后重试",
                ) from exc
            raise

    def upload_chunk(
        self,
        *,
        job_id: str,
        session_id: str,
        rel_path: str,
        offset: int,
        chunk_bytes: bytes,
        file_sha256: str,
    ) -> dict[str, Any]:
        chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()
        return self._request_json(
            "POST",
            "/api/jobs/chunk",
            payload={
                "jobId": job_id,
                "sessionId": session_id,
                "relPath": rel_path,
                "offset": offset,
                "dataBase64": base64.b64encode(chunk_bytes).decode("ascii"),
                "chunkSha256": chunk_sha,
                "fileSha256": file_sha256,
            },
            timeout=60.0,
        )

    def commit_session(
        self,
        *,
        job_id: str,
        session_id: str,
        exclude_rel_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jobId": job_id, "sessionId": session_id}
        if exclude_rel_paths is not None:
            payload["excludeRelPaths"] = list(exclude_rel_paths)
        return self._request_json(
            "POST",
            "/api/jobs/commit",
            payload=payload,
            timeout=60.0,
        )

    def report_job_state(
        self,
        *,
        job_id: str,
        phase: str,
        local_paused: bool | None = None,
        percent: int | None = None,
        transferred_bytes_text: str | None = None,
        last_sync_at: str | None = None,
        command_ack: dict[str, Any] | None = None,
        report_summary: dict[str, Any] | None = None,
        run_id: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"jobId": job_id, "phase": phase}
        if local_paused is not None:
            payload["localPaused"] = local_paused
        if percent is not None:
            payload["percent"] = int(percent)
        if transferred_bytes_text:
            payload["transferredBytesText"] = transferred_bytes_text
        if last_sync_at:
            payload["lastSyncAt"] = last_sync_at
        if command_ack is not None:
            payload["commandAck"] = command_ack
        if report_summary is not None:
            payload["reportSummary"] = report_summary
        if run_id:
            payload["runId"] = run_id
        return self._request_json("POST", "/api/companion/job-state", payload=payload, timeout=20.0)
