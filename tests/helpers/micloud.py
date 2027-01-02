"""Shared MiCloud backup test fixtures, client doubles, and service context managers."""

from __future__ import annotations

import contextlib
import io
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class FakeMiCloudClient:
    """Configurable MiCloud API client double replacing inline _FakeClient classes."""

    def __init__(
        self,
        session: dict[str, Any] | None = None,
        on_change: Any = None,
        *,
        get_json_handler: Callable[[str], tuple[int, dict[str, Any]]] | None = None,
        stream_handler: Callable[[str], Any] | None = None,
        callback_sink: list[Any] | None = None,
        auto_renewal: bool = True,
    ) -> None:
        self.session = session if session is not None else {}
        self.on_change = on_change
        self._get_json_handler = get_json_handler
        self._stream_handler = stream_handler
        self._auto_renewal = auto_renewal
        if callback_sink is not None:
            callback_sink.append(on_change)

    def common_check(self) -> dict[str, Any]:
        return {"http": 200, "code": 0, "result": "ok"}

    def send_auto_renewal(self) -> bool:
        return self._auto_renewal

    def get_json(self, path: str, **_kwargs: Any) -> tuple[int, dict[str, Any]]:
        if self._get_json_handler is not None:
            return self._get_json_handler(path)
        return 404, {"code": 404}

    def open_download_stream(self, url: str, **_kwargs: Any) -> Any:
        if self._stream_handler is not None:
            return self._stream_handler(url)
        return io.BytesIO(b"")


class FakeDriveClient(FakeMiCloudClient):
    """Phased Drive sync client double replacing duplicated _FakeDriveClient classes."""

    def __init__(
        self,
        *,
        phase: dict[str, Any],
        sync_steps: dict[int, tuple[str, list[dict[str, Any]]]],
        sha_by_step: Callable[[int], str],
        file_blobs: dict[str, bytes],
        default_step: int | None = None,
    ) -> None:
        self._phase = phase
        self._sync_steps = sync_steps
        self._sha_by_step = sha_by_step
        self._file_blobs = file_blobs
        self._default_step = default_step if default_step is not None else max(sync_steps)
        super().__init__(
            get_json_handler=self._handle_get_json,
            stream_handler=self._handle_stream,
        )

    def _handle_get_json(self, path: str) -> tuple[int, dict[str, Any]]:
        step = int(self._phase.get("step", 1))
        if "/drive/v2/user/records/sync" in path:
            token, records = self._sync_steps.get(step, self._sync_steps[self._default_step])
            return 200, {
                "code": 0,
                "data": {
                    "hasMore": False,
                    "syncToken": token,
                    "list": records,
                },
            }
        if "/drive/v2/user/files/download" in path:
            if self._phase.get("fail_download"):
                return 500, {"code": 500, "description": "boom"}
            cur_sha = self._sha_by_step(step)
            return 200, {
                "code": 0,
                "data": {
                    "downLoads": [
                        {
                            "kss": {
                                "secure_key": "",
                                "blocks": [
                                    {"sha1": cur_sha, "urls": [f"https://example.invalid/{cur_sha}"]}
                                ],
                            }
                        }
                    ]
                },
            }
        return 404, {"code": 404}

    def _handle_stream(self, url: str) -> io.BytesIO:
        key = url.rsplit("/", 1)[-1]
        return io.BytesIO(self._file_blobs[key])


@dataclass
class MiCloudWorkspace:
    """Structured temporary filesystem + DataPoolSandbox environment."""

    root: Path
    state_dir: Path
    pool_mount: Path
    data_dir: Path
    sandbox: Any

    @contextlib.contextmanager
    def open_service(
        self,
        service_cls: Any,
        *,
        start_scheduler: bool = False,
        retry_backoff_sec: float = 0.0,
        seed_account: tuple[str, str] | None = None,
        **service_kwargs: Any,
    ) -> Iterator[Any]:
        """Construct a MiCloudBackupService bound to this workspace and close it on exit."""
        svc = service_cls(
            self.state_dir,
            self.sandbox,
            start_scheduler=start_scheduler,
            retry_backoff_sec=retry_backoff_sec,
            **service_kwargs,
        )
        try:
            if seed_account is not None:
                aid, cloud_uid = seed_account
                svc._accounts_meta[aid] = {
                    "userId": cloud_uid,
                    "nickname": "fixture",
                    "status": "ok",
                }
                svc._sessions[aid] = {
                    "userId": cloud_uid,
                    "deviceId": "fixture",
                    "cloudCookies": {"serviceToken": "fixture"},
                }
            yield svc
        finally:
            svc.close()


@dataclass
class MiCloudServiceEnv(MiCloudWorkspace):
    """Structured temporary environment for MiCloudBackupService tests."""

    service: Any


@contextlib.contextmanager
def micloud_workspace(
    sandbox_cls: Any,
    *,
    user_id: str = "u10001",
    pool_name: str = "pool0",
    extra_data_dirs: tuple[str, ...] = (),
    require_ready: bool | None = None,
    require_mount: bool = False,
) -> Iterator[MiCloudWorkspace]:
    """Create a temporary DataPoolSandbox workspace and clean it up on exit."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        pool_mount = root / pool_name
        data_dir = pool_mount / user_id / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        for rel in extra_data_dirs:
            (data_dir / rel).mkdir(parents=True, exist_ok=True)

        sb_kwargs: dict[str, Any] = {"require_mount": require_mount}
        if require_ready is not None:
            sb_kwargs["require_ready"] = require_ready
        sandbox = sandbox_cls(pool_mount, user_id, **sb_kwargs)
        yield MiCloudWorkspace(
            root=root,
            state_dir=state_dir,
            pool_mount=pool_mount,
            data_dir=data_dir,
            sandbox=sandbox,
        )


@contextlib.contextmanager
def micloud_service_env(
    service_cls: Any,
    sandbox_cls: Any,
    *,
    user_id: str = "u10001",
    pool_name: str = "pool0",
    extra_data_dirs: tuple[str, ...] = (),
    require_ready: bool | None = None,
    require_mount: bool = False,
    start_scheduler: bool = False,
    retry_backoff_sec: float = 0.0,
    seed_account: tuple[str, str] | None = None,
    **service_kwargs: Any,
) -> Iterator[MiCloudServiceEnv]:
    """Create a temporary DataPoolSandbox + MiCloudBackupService and guarantee clean shutdown."""
    with micloud_workspace(
        sandbox_cls,
        user_id=user_id,
        pool_name=pool_name,
        extra_data_dirs=extra_data_dirs,
        require_ready=require_ready,
        require_mount=require_mount,
    ) as ws:
        service = service_cls(
            ws.state_dir,
            ws.sandbox,
            start_scheduler=start_scheduler,
            retry_backoff_sec=retry_backoff_sec,
            **service_kwargs,
        )
        try:
            if seed_account is not None:
                aid, cloud_uid = seed_account
                service._accounts_meta[aid] = {
                    "userId": cloud_uid,
                    "nickname": "fixture",
                    "status": "ok",
                }
                service._sessions[aid] = {
                    "userId": cloud_uid,
                    "deviceId": "fixture",
                    "cloudCookies": {"serviceToken": "fixture"},
                }
            yield MiCloudServiceEnv(
                root=ws.root,
                state_dir=ws.state_dir,
                pool_mount=ws.pool_mount,
                data_dir=ws.data_dir,
                sandbox=ws.sandbox,
                service=service,
            )
        finally:
            service.close()
