"""CloudProviderGateway, CloudSyncProviderDriver, and RealHttpCloudProviderGateway."""

from __future__ import annotations

import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

from .io_guard import TransferIoGuard
from .policy import VALID_DIRECTIONS, CloudProviderError, _invalid_client_code
from .transport import (
    _build_transfer_opener,
    _extract_loopback_test_origins,
    _read_http_error_body_safe,
)


class CloudProviderGateway(Protocol):
    """Pluggable OAuth device-flow, health probe, and resumable transfer gateway (never fakes OAuth/transfer)."""

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        """Verify candidate App ID with official OAuth device endpoint and return QR session metadata.

        Must return `{"qrCodeToken": str, "qrUrl": str, "expiresInSec": int}` or raise `CloudProviderError`
        with `reason="invalid_app_id"` or `reason="network_error"`.
        """

    def poll_device_auth(
        self,
        provider_id: str,
        app_id: str,
        qr_code_token: str,
    ) -> dict[str, Any]:
        """Poll pending device QR session.

        Returns one of:
        - `{"status": "pending"}`
        - `{"status": "expired"}`
        - `{"status": "authorized", "accountId": str, "accountName": str, "quotaUsedText": str,
            "quotaTotalText": str, "accessToken": str, "refreshToken": str}`
        or raises `CloudProviderError`.
        """

    def probe_account_health(
        self,
        provider_id: str,
        app_id: str,
        access_token: str,
    ) -> dict[str, Any]:
        """Verify active account token & App ID validity against provider API."""

    def refresh_access_token(
        self,
        provider_id: str,
        app_id: str,
        refresh_token: str,
    ) -> dict[str, str]:
        """Exchange a valid refresh token for a fresh `{accessToken, refreshToken}` pair."""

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
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        """Execute a real resumable upload or download batch with 64 KiB streaming buffers.

        Regular incremental uploads (verify_content=False) may fast-skip re-reading unchanged local
        files when persisted stat identity and live remote confirmation match. Callers requesting
        explicit full content verification (verify_content=True) bypass the stat cache and always
        read local file bytes.
        """



class CloudSyncProviderDriver(Protocol):
    """Provider-specific OAuth, account profile, and transfer adapter driver."""

    provider_id: str

    def evict_qr_session_meta(self, qr_code_token: str) -> None: ...
    def seed_qr_session_meta(self, qr_code_token: str, meta: dict[str, Any]) -> None: ...
    def verify_and_start_device_auth(
        self,
        app_id: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        map_http_error: Callable[..., CloudProviderError],
    ) -> dict[str, Any]: ...
    def poll_device_auth(
        self,
        app_id: str,
        qr_code_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> dict[str, Any]: ...
    def probe_account_health(
        self,
        app_id: str,
        access_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> dict[str, Any]: ...
    def refresh_access_token(
        self,
        app_id: str,
        refresh_token: str,
        *,
        opener: urllib.request.OpenerDirector,
        timeout_sec: float,
        api_base_overrides: dict[str, str],
        map_http_error: Callable[..., CloudProviderError],
    ) -> dict[str, Any]: ...
    def create_transfer_adapter(
        self,
        *,
        api_base_overrides: dict[str, str],
        timeout_sec: float,
        upload_part_bytes: int | None,
        map_http_error: Callable[..., CloudProviderError],
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector],
    ) -> Any: ...


class RealHttpCloudProviderGateway:
    """Provider-agnostic HTTPS gateway delegating protocol details to an injected driver."""

    def __init__(
        self,
        timeout_sec: float = 8.0,
        api_base_overrides: dict[str, str] | None = None,
        upload_part_bytes: int | None = None,
        opener_factory: Callable[[frozenset[tuple[str, str, int]]], urllib.request.OpenerDirector] = _build_transfer_opener,
        driver: CloudSyncProviderDriver | None = None,
        drivers: dict[str, CloudSyncProviderDriver] | None = None,
    ) -> None:
        self.timeout_sec = timeout_sec
        self.api_base_overrides = {
            k: v.rstrip("/") for k, v in (api_base_overrides or {}).items() if v
        }
        self.upload_part_bytes = upload_part_bytes
        allowed_origins: set[tuple[str, str, int]] = set()
        for override_base in self.api_base_overrides.values():
            allowed_origins.update(_extract_loopback_test_origins(override_base))
        self._allowed_test_origins = frozenset(allowed_origins)
        self._opener_factory = opener_factory
        self._transfer_opener = opener_factory(self._allowed_test_origins)
        self._drivers: dict[str, CloudSyncProviderDriver] = dict(drivers or {})
        if driver is not None:
            self._drivers[driver.provider_id] = driver

    def register_driver(self, driver: CloudSyncProviderDriver) -> None:
        self._drivers[driver.provider_id] = driver

    def _require_driver(self, provider_id: str) -> CloudSyncProviderDriver:
        drv = self._drivers.get(provider_id)
        if drv is None:
            raise CloudProviderError("provider_error", f"不支持的云盘提供商: {provider_id}")
        return drv

    def evict_qr_session_meta(self, qr_code_token: str) -> None:
        for drv in self._drivers.values():
            drv.evict_qr_session_meta(qr_code_token)

    def seed_qr_session_meta(self, qr_code_token: str, meta: dict[str, Any]) -> None:
        for drv in self._drivers.values():
            drv.seed_qr_session_meta(qr_code_token, meta)

    @staticmethod
    def _map_http_error(exc: Exception, *, err_body_bytes: bytes | None = None) -> CloudProviderError:
        if isinstance(exc, CloudProviderError):
            return exc
        if isinstance(exc, urllib.error.HTTPError):
            raw_bytes = (
                err_body_bytes
                if err_body_bytes is not None
                else _read_http_error_body_safe(exc, max_bytes=8192)
            )
            err_body = raw_bytes.decode("utf-8", errors="ignore").lower()
            if exc.code in (400, 401, 403) and _invalid_client_code(err_body):
                return CloudProviderError("invalid_app_id", "此 App ID 不可用，请核对后重新输入")
            if exc.code in (401, 403):
                return CloudProviderError("auth_expired", "登录授权已过期，请重新扫码授权")
            return CloudProviderError("network_error", f"远端云盘接口响应异常 (HTTP {exc.code})")
        return CloudProviderError("network_error", "暂时无法连接远端云盘服务")

    def verify_and_start_device_auth(self, provider_id: str, app_id: str) -> dict[str, Any]:
        drv = self._require_driver(provider_id)
        return drv.verify_and_start_device_auth(
            app_id,
            opener=self._transfer_opener,
            timeout_sec=self.timeout_sec,
            api_base_overrides=self.api_base_overrides,
            map_http_error=self._map_http_error,
        )

    def poll_device_auth(self, provider_id: str, app_id: str, qr_code_token: str) -> dict[str, Any]:
        drv = self._require_driver(provider_id)
        return drv.poll_device_auth(
            app_id,
            qr_code_token,
            opener=self._transfer_opener,
            timeout_sec=self.timeout_sec,
            api_base_overrides=self.api_base_overrides,
            upload_part_bytes=self.upload_part_bytes,
            map_http_error=self._map_http_error,
            opener_factory=self._opener_factory,
        )

    def probe_account_health(self, provider_id: str, app_id: str, access_token: str) -> dict[str, Any]:
        drv = self._require_driver(provider_id)
        return drv.probe_account_health(
            app_id,
            access_token,
            opener=self._transfer_opener,
            timeout_sec=self.timeout_sec,
            api_base_overrides=self.api_base_overrides,
            upload_part_bytes=self.upload_part_bytes,
            map_http_error=self._map_http_error,
            opener_factory=self._opener_factory,
        )

    def refresh_access_token(self, provider_id: str, app_id: str, refresh_token: str) -> dict[str, Any]:
        drv = self._require_driver(provider_id)
        return drv.refresh_access_token(
            app_id,
            refresh_token,
            opener=self._transfer_opener,
            timeout_sec=self.timeout_sec,
            api_base_overrides=self.api_base_overrides,
            map_http_error=self._map_http_error,
        )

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
        io_guard: TransferIoGuard | None = None,
        verify_content: bool = False,
    ) -> dict[str, Any]:
        if not app_id or not access_token:
            raise CloudProviderError("auth_expired", "登录授权已失效，无法执行同步任务")
        if direction not in VALID_DIRECTIONS:
            raise CloudProviderError("provider_error", f"不支持的同步方向: {direction}")
        drv = self._require_driver(provider_id)
        adapter = drv.create_transfer_adapter(
            api_base_overrides=self.api_base_overrides,
            timeout_sec=self.timeout_sec,
            upload_part_bytes=self.upload_part_bytes,
            map_http_error=self._map_http_error,
            opener_factory=self._opener_factory,
        )
        if direction == "bidirectional":
            from .bidirectional import _execute_bidirectional_sync

            return _execute_bidirectional_sync(
                adapter=adapter,
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                partial_file_factory=partial_file_factory,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
            )
        if direction == "upload":
            return adapter.execute_upload(
                access_token=access_token,
                host_nas_dir=host_nas_dir,
                cloud_path=cloud_path,
                resume_offset_bytes=resume_offset_bytes,
                progress_callback=progress_callback,
                upload_state_factory=upload_state_factory,
                io_guard=io_guard,
                verify_content=verify_content,
            )
        return adapter.execute_download(
            access_token=access_token,
            host_nas_dir=host_nas_dir,
            cloud_path=cloud_path,
            resume_offset_bytes=resume_offset_bytes,
            partial_file_factory=partial_file_factory,
            progress_callback=progress_callback,
            upload_state_factory=upload_state_factory,
            io_guard=io_guard,
        )
