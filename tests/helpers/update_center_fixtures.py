"""Tests for unified UpdateCenter: TTL checks, ignore rules, single-plugin checks, and resumable batch updates."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from hub import update_center as uc_mod
from hub.auto_updater import AutoUpdater
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.market_sources import OFFICIAL, Source
from hub.notifications import NotificationCenter
from hub.operations import HubOperationCoordinator
from hub.server import HubWebServer
from hub.update_center import UpdateCenter
from hub.updater import HubUpdateError
from hub.version import HUB_VERSION
from tests._helpers import build_sample_catalog, json_request, start_test_server
import urllib.request


def _bump_patch(ver: str, delta: int = 1) -> str:
    parts = [int(p) for p in ver.split(".")]
    parts[-1] += delta
    return ".".join(str(p) for p in parts)


class _FakeHubUpdater:
    def __init__(self, current_version: str) -> None:
        self.current_version = current_version
        self.latest_version: str | None = None
        self.digest = "a" * 64
        self.status_val = "idle"
        self.message = ""
        self.error: str | None = None
        self.checked_at: int | None = None
        self.suppressed = False
        self.auto_allowed = True
        self.check_calls = 0
        self.install_calls: list[tuple[str, str]] = []
        self.fail_install_exc: Exception | None = None
        self.refreshing = False

    def status(self) -> dict:
        return {
            "currentVersion": self.current_version,
            "latestVersion": self.latest_version,
            "status": self.status_val,
            "message": self.message,
        }

    def cached_release_status(self, *, start_background_refresh: bool = False, skip_refresh: bool = False) -> dict:
        if start_background_refresh and not skip_refresh and self.checked_at is None:
            self.refreshing = False
        return {
            "currentVersion": self.current_version,
            "latestVersion": self.latest_version,
            "status": self.status_val,
            "message": self.message,
            "checkedAt": self.checked_at,
            "refreshing": self.refreshing,
            "manifestSha256": self.digest if self.status_val == "available" and self.latest_version else None,
            "suppressed": self.suppressed,
            "autoUpdateAllowed": self.auto_allowed,
            "error": self.error,
        }

    def check(self) -> dict:
        self.check_calls += 1
        if self.status_val == "installing":
            return self.status()
        self.checked_at = int(time.time())
        if self.error:
            raise HubUpdateError("UPDATE_RELEASE_UNAVAILABLE", self.error, 502)
        if self.suppressed or not self.latest_version or self.latest_version == self.current_version:
            self.status_val = "up_to_date"
        else:
            self.status_val = "available"
        return self.status()

    def inspect_release(self) -> dict | None:
        self.check_calls += 1
        if not self.latest_version:
            return None
        return {
            "manifest": {"version": self.latest_version},
            "digest": self.digest,
            "version": self.latest_version,
            "hasUpdate": self.latest_version != self.current_version,
            "autoUpdateAllowed": self.auto_allowed,
            "suppressed": self.suppressed,
        }

    def install_for_batch(self, version: str, manifest_sha256: str) -> dict:
        self.install_calls.append((version, manifest_sha256))
        if self.fail_install_exc is not None:
            self.status_val = "failed"
            self.message = str(self.fail_install_exc)
            raise self.fail_install_exc
        self.status_val = "installing"
        self.latest_version = version
        self.message = "正在安装 Hub 更新…"
        return self.status()

    def stop_background_refresh(self) -> None:
        return


class _FakeSources:
    def __init__(self, sources: list[Source]) -> None:
        self._sources = sources
        self.snapshots: dict[str, tuple[float, dict, str | None]] = {}
        self.last_checked_at: dict[str, int] = {}

    def list(self) -> list[Source]:
        return list(self._sources)


class _FakeDistribution:
    def __init__(self, packages: list[dict], sources: list[Source]) -> None:
        self.packages = packages
        self.sources = _FakeSources(sources)
        self.refresh_calls: list[str] = []
        self.refresh_error_by_source: dict[str, str] = {}
        self.install_calls: list[tuple[str, str]] = []
        self.install_handler = None
        self.cancel_calls: list[str] = []
        self.cancel_event_by_op: dict[str, threading.Event] = {}
        self.allow_cancel = True

    def catalog(self, *, cached: bool = False) -> tuple[dict, str | None]:
        return {"schemaVersion": 1, "packages": list(self.packages), "sourcesRefreshing": False}, None

    def refresh_source_by_id(self, source_id: str, *, force: bool = True) -> tuple[dict, str | None]:
        src = next((s for s in self.sources.list() if s.id == source_id), None)
        if src is None or not src.enabled:
            raise HubError("绑定的软件源已停用或移除。", code="SOURCE_UNAVAILABLE", status_code=409)
        self.refresh_calls.append(source_id)
        err = self.refresh_error_by_source.get(source_id)
        self.sources.last_checked_at[source_id] = int(time.time())
        self.sources.snapshots[source_id] = (time.monotonic() + 120, {"packages": list(self.packages)}, err)
        return {"packages": list(self.packages)}, err

    def refresh_all_enabled_sources(
        self,
        *,
        force: bool = True,
        skip_source_ids: set[str] | frozenset[str] = frozenset(),
    ) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for src in self.sources.list():
            if not src.enabled or src.id in skip_source_ids:
                continue
            _, err = self.refresh_source_by_id(src.id, force=force)
            out[src.id] = err
        return out

    def last_source_check_at(self) -> int | None:
        return max(self.sources.last_checked_at.values()) if self.sources.last_checked_at else None

    def is_refreshing(self) -> bool:
        return False

    def cancel(self, op_id: str) -> None:
        self.cancel_calls.append(op_id)
        if not self.allow_cancel:
            raise HubError("当前操作已离开下载阶段，无法取消。", code="INSTALL_NOT_CANCELLABLE", status_code=409)
        ev = self.cancel_event_by_op.get(op_id)
        if ev is not None:
            ev.set()

    def install_online(
        self,
        package_id: str,
        *,
        source_id: str = OFFICIAL,
        clean_mode: str = "none",
        operation_id: str = "",
        progress=None,
    ) -> dict:
        self.install_calls.append((package_id, source_id))
        ev = threading.Event()
        if operation_id:
            self.cancel_event_by_op[operation_id] = ev
        try:
            if self.install_handler is not None:
                return self.install_handler(package_id, source_id, operation_id, progress, ev)
            if progress:
                progress(operation_id, stage="downloading", progress_mode="determinate", percent=50, detail="下载中")
                progress(operation_id, stage="installing", progress_mode="indeterminate", detail="安装中")
            pkg = next(p for p in self.packages if p["id"] == package_id)
            return {"ok": True, "id": package_id, "version": pkg["version"]}
        finally:
            if operation_id:
                self.cancel_event_by_op.pop(operation_id, None)


class _FakeInstaller:
    def __init__(self, hub_root: Path, managed: dict[str, tuple[dict, dict]]) -> None:
        self.root = hub_root.parent
        self.hub_root = hub_root
        self.public_key = hub_root / "fake.pub"
        self.managed = managed
        self.compat_overrides: dict[str, tuple[HubError | None, dict]] = {}

    def _load_valid_managed_states(self) -> dict[str, tuple[dict, dict]]:
        return dict(self.managed)

    def _key_fingerprint(self, _path) -> str:
        return "fp-official"

    def installed_source(self, state: dict) -> str:
        return str(state.get("sourceId") or OFFICIAL)

    def installed_signer(self, state: dict) -> tuple[str, str]:
        return str(state.get("signatureStatus") or "official"), str(state.get("signerFingerprint") or "fp-official")

    def evaluate_install_compatibility(
        self,
        manifest: dict,
        fingerprint: str | None,
        *,
        channel: str = "manual",
        source_id: str | None = None,
        clean_mode: str = "none",
        hub_version: str | None = None,
    ) -> tuple[dict | None, dict]:
        pid = manifest["id"]
        if pid in self.compat_overrides:
            err, compat = self.compat_overrides[pid]
            if err is not None:
                raise err
            return self.managed.get(pid, (None, None))[0], compat
        ext = manifest.get("extension")
        if isinstance(ext, dict) and isinstance(ext.get("minHubVersion"), str):
            min_hub = ext["minHubVersion"]
            eff_hub = hub_version or HUB_VERSION
            if tuple(int(x) for x in eff_hub.split(".")) < tuple(int(x) for x in min_hub.split(".")):
                raise HubError(
                    f"此插件需要 Hub {min_hub} 或更高版本。",
                    code="PLUGIN_INCOMPATIBLE",
                    status_code=409,
                )
        return self.managed.get(pid, (None, None))[0], {"status": "compatible", "message": ""}


class UpdateCenterTestBase(unittest.TestCase):
    def _make_env(self, tmpdir: str, *, packages=None, managed=None, sources=None):
        hub_root = Path(tmpdir) / "plugin-hub"
        hub_root.mkdir(parents=True, exist_ok=True)
        sources = sources or [
            Source(OFFICIAL, "内置第一方源", "https://example.com/official/catalog.json", "fp-official", enabled=True),
            Source("third", "第三方签名源", "https://example.com/third/catalog.json", "fp-third", enabled=True),
        ]
        packages = packages if packages is not None else [
            {
                "id": "nvr",
                "name": "NVR 录像",
                "version": "1.2.0",
                "pluginId": 1001,
                "port": 18124,
                "category": "media",
                "categoryLabel": "影音",
                "sourceId": OFFICIAL,
                "sourceName": "内置第一方源",
                "sourceFingerprint": "fp-official",
                "icon": "icons/nvr.png",
            },
            {
                "id": "webdav",
                "name": "WebDAV 文件桥",
                "version": "2.0.0",
                "pluginId": 1002,
                "port": 18120,
                "category": "files",
                "categoryLabel": "文件",
                "sourceId": "third",
                "sourceName": "第三方签名源",
                "sourceFingerprint": "fp-third",
                "icon": "icons/webdav.png",
            },
        ]
        managed = managed if managed is not None else {
            "nvr": (
                {"sourceId": OFFICIAL, "sourceName": "内置第一方源", "signatureStatus": "official"},
                {"id": "nvr", "name": "NVR 录像", "version": "1.1.0", "pluginId": 1001, "port": 18124, "category": "media"},
            ),
            "webdav": (
                {"sourceId": "third", "sourceName": "第三方签名源", "signatureStatus": "thirdParty"},
                {"id": "webdav", "name": "WebDAV 文件桥", "version": "1.9.0", "pluginId": 1002, "port": 18120, "category": "files"},
            ),
        }
        installer = _FakeInstaller(hub_root, managed)
        hub_updater = _FakeHubUpdater(HUB_VERSION)
        dist = _FakeDistribution(packages, sources)
        notif = NotificationCenter(state_file=hub_root / "notifications-state.json")
        ops = HubOperationCoordinator(state_file=hub_root / "operations-state.json", on_change=notif.sync_hub_operation)
        uc = UpdateCenter(
            installer=installer,
            hub_updater=hub_updater,
            distribution=dist,
            operation_coordinator=ops,
            notification_center=notif,
            online_catalog=True,
            deploy_lock_factory=lambda _root: nullcontext(),
            hub_watch_interval_sec=0.05,
        )
        return hub_root, installer, hub_updater, dist, notif, ops, uc

    def _wait_batch_terminal(self, uc: UpdateCenter, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = uc.snapshot().get("batch")
            if batch and batch["status"] in ("completed", "cancelled", "failed"):
                return batch
            time.sleep(0.02)
        self.fail("Batch update did not reach terminal state in time")
