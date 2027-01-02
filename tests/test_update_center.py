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
from shared.plugin_runtime.operations import HubOperationCoordinator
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


class UpdateCenterTest(unittest.TestCase):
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

    def test_ignore_rules_version_supersede_manual_install_and_uninstall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, installer, hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            next_hub = _bump_patch(HUB_VERSION)
            next_hub_2 = _bump_patch(HUB_VERSION, 2)
            hub_updater.latest_version = next_hub
            hub_updater.status_val = "available"

            snap = uc.snapshot()
            self.assertEqual(snap["badgeCount"], 3)

            # Ignore specific version for nvr and permanent ignore for webdav + hub
            snap = uc.set_ignore("plugin:nvr", "version", "1.2.0")
            self.assertEqual(snap["badgeCount"], 2)
            nvr_item = next(p for p in snap["plugins"] if p["id"] == "nvr")
            self.assertTrue(nvr_item["ignored"])
            self.assertEqual(nvr_item["ignoreRule"]["mode"], "version")

            snap = uc.set_ignore("plugin:webdav", "all")
            self.assertEqual(snap["badgeCount"], 1)

            # check_all skips permanently ignored third-party source
            dist.refresh_calls.clear()
            uc.check_all()
            self.assertIn(OFFICIAL, dist.refresh_calls)
            self.assertNotIn("third", dist.refresh_calls)

            # Higher version automatically supersedes version ignore
            dist.packages[0]["version"] = "1.3.0"
            snap = uc.snapshot()
            nvr_item = next(p for p in snap["plugins"] if p["id"] == "nvr")
            self.assertFalse(nvr_item["ignored"])
            self.assertIsNone(nvr_item["ignoreRule"])
            self.assertEqual(snap["badgeCount"], 2)

            # Hub version ignore superseded by higher Hub version
            uc.set_ignore("hub", "version", next_hub)
            self.assertEqual(uc.snapshot()["badgeCount"], 1)
            hub_updater.latest_version = next_hub_2
            snap = uc.snapshot()
            self.assertFalse(snap["hub"]["ignored"])
            self.assertIsNone(snap["hub"]["ignoreRule"])
            self.assertEqual(snap["badgeCount"], 2)

            # Manual install clears version ignore >= target, preserves permanent ignore
            uc.set_ignore("plugin:nvr", "version", "1.3.0")
            uc.on_plugin_installed("nvr", "1.3.0")
            self.assertIsNone(uc.get_ignore_rules().get("plugin:nvr"))

            uc.set_ignore("plugin:webdav", "all")
            uc.on_plugin_installed("webdav", "2.5.0")
            self.assertEqual(uc.get_ignore_rules()["plugin:webdav"]["mode"], "all")

            # Uninstall clears permanent ignore
            uc.on_plugin_uninstalled("webdav")
            self.assertNotIn("plugin:webdav", uc.get_ignore_rules())

            # AutoUpdater skips ignored Hub and plugin targets and defers during active batch
            au = AutoUpdater(
                installer=installer,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=_ops,
                online_catalog=True,
                update_center=uc,
            )
            uc.set_ignore("hub", "all")
            hub_updater.check_calls = 0
            self.assertEqual(au._evaluate_hub_update(now=time.time(), sample=None), (False, False))
            self.assertEqual(hub_updater.check_calls, 0)

            uc.set_ignore("plugin:nvr", "version", "1.3.0")
            cands, _ = au._eligible_plugin_candidates(include_third_party=True, now=time.time())
            self.assertFalse(any(c["id"] == "nvr" for c in cands))
            uc.stop()

    def test_single_plugin_check_permanent_and_version_ignore_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)

            # Permanent ignore blocks check without clearPermanentIgnore=True
            uc.set_ignore("plugin:nvr", "all")
            with self.assertRaises(HubError) as ctx:
                uc.check_target("plugin:nvr", clear_permanent_ignore=False)
            self.assertEqual(ctx.exception.code, "PERMANENT_IGNORE_ACTIVE")
            self.assertEqual(ctx.exception.status_code, 409)

            res = uc.check_target("plugin:nvr", clear_permanent_ignore=True)
            self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            self.assertEqual(res["checkOutcome"]["kind"], "update_available")
            self.assertEqual(res["checkOutcome"]["latestVersion"], "1.2.0")
            self.assertIn(OFFICIAL, dist.refresh_calls)

            # Version ignore reports ignored_version toast payload when latest still matches
            uc.set_ignore("plugin:nvr", "version", "1.2.0")
            res = uc.check_target("plugin:nvr")
            self.assertEqual(res["checkOutcome"]["kind"], "ignored_version")
            self.assertEqual(res["checkOutcome"]["message"], "最新版本为 1.2.0，已配置为忽略该版本")

            # New higher version clears old ignore automatically
            dist.packages[0]["version"] = "1.2.5"
            res = uc.check_target("plugin:nvr")
            self.assertEqual(res["checkOutcome"]["kind"], "update_available")
            self.assertEqual(res["checkOutcome"]["latestVersion"], "1.2.5")
            self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            uc.stop()

    def test_batch_plugins_aggregate_notification_and_continue_on_single_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, notif, _ops, uc = self._make_env(tmp)

            def _handler(pid, _src, op_id, progress, _ev):
                if pid == "nvr":
                    if progress:
                        progress(op_id, stage="downloading", progress_mode="determinate", percent=40, detail="下载 NVR")
                    raise HubError("网络中断", code="PLUGIN_DOWNLOAD_FAILED", status_code=502)
                if progress:
                    progress(op_id, stage="downloading", progress_mode="determinate", percent=80, detail="下载 WebDAV")
                return {"ok": True, "id": pid, "version": "2.0.0"}

            dist.install_handler = _handler
            res = uc.start_batch(["plugin:nvr", "plugin:webdav"])
            self.assertEqual(res["batch"]["status"], "running")

            batch = self._wait_batch_terminal(uc)
            self.assertEqual(batch["status"], "completed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["plugin:nvr"]["status"], "failed")
            self.assertEqual(by_key["plugin:webdav"]["status"], "succeeded")

            # Only one aggregate notification, no separate hub:op:* notifications
            visible = notif.list_visible()
            self.assertEqual(len(visible), 1)
            self.assertTrue(visible[0]["id"].startswith("hub:batch-update:"))
            self.assertEqual(visible[0]["status"], "failed")
            self.assertEqual(visible[0]["actionKind"], "hub_open_update_center")
            self.assertEqual(visible[0]["actionTarget"], batch["batchId"])
            self.assertIn("成功 1", visible[0]["title"])
            self.assertIn("失败 1", visible[0]["title"])
            uc.stop()

    def test_batch_hub_first_cross_restart_resume_and_min_hub_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_hub = _bump_patch(HUB_VERSION)
            packages = [
                {
                    "id": "nvr",
                    "name": "NVR 录像",
                    "version": "1.2.0",
                    "pluginId": 1001,
                    "port": 18124,
                    "category": "media",
                    "sourceId": OFFICIAL,
                    "sourceName": "内置第一方源",
                    "sourceFingerprint": "fp-official",
                    "extension": {
                        "author": "test",
                        "source": "https://example.com",
                        "license": "GPL-3.0-only",
                        "minHubVersion": target_hub,
                        "architecture": "any",
                    },
                },
            ]
            hub_root, installer, hub_updater, dist, notif, ops, uc = self._make_env(tmp, packages=packages)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"

            # Selecting plugin requiring newer Hub WITHOUT Hub must fail
            with self.assertRaises(HubError) as ctx:
                uc.start_batch(["plugin:nvr"])
            self.assertEqual(ctx.exception.code, "PLUGIN_INCOMPATIBLE")

            # Selecting Hub + plugin queues Hub first and persists waiting_hub_restart
            res = uc.start_batch(["plugin:nvr", "hub"])
            self.assertEqual(res["batch"]["status"], "waiting_hub_restart")
            self.assertEqual([it["targetKey"] for it in res["batch"]["items"]], ["hub", "plugin:nvr"])
            self.assertEqual(hub_updater.install_calls, [(target_hub, "a" * 64)])
            uc.stop()

            # Simulate Hub process restart on target_hub version
            notif2 = NotificationCenter(state_file=hub_root / "notifications-state.json")
            ops2 = HubOperationCoordinator(state_file=hub_root / "operations-state.json", on_change=notif2.sync_hub_operation)
            hub_updater2 = _FakeHubUpdater(target_hub)
            uc2 = UpdateCenter(
                installer=installer,
                hub_updater=hub_updater2,
                distribution=dist,
                operation_coordinator=ops2,
                notification_center=notif2,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                hub_watch_interval_sec=0.05,
            )
            with patch.object(uc_mod, "HUB_VERSION", target_hub):
                uc2.reconcile_on_boot()
                batch = self._wait_batch_terminal(uc2)
            self.assertEqual(batch["status"], "completed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["hub"]["status"], "succeeded")
            self.assertEqual(by_key["plugin:nvr"]["status"], "succeeded")
            uc2.stop()

    def test_batch_hub_failure_aborts_remaining_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target_hub = _bump_patch(HUB_VERSION)
            _, _installer, hub_updater, dist, notif, _ops, uc = self._make_env(tmp)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"
            hub_updater.fail_install_exc = HubUpdateError("UPDATE_SERVICE_UNAVAILABLE", "更新服务不可用", 503)

            with self.assertRaises(HubError):
                uc.start_batch(["hub", "plugin:nvr"])

            batch = uc.snapshot()["batch"]
            self.assertEqual(batch["status"], "failed")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["hub"]["status"], "failed")
            self.assertEqual(by_key["plugin:nvr"]["status"], "skipped")
            self.assertEqual(dist.install_calls, [])
            self.assertEqual(notif.list_visible()[0]["status"], "failed")
            uc.stop()

    def test_batch_cancel_during_download_and_queued_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            started = threading.Event()

            def _blocking_download(pid, _src, op_id, progress, cancel_ev):
                started.set()
                if progress:
                    progress(op_id, stage="downloading", progress_mode="determinate", percent=25, detail="下载中")
                if cancel_ev.wait(timeout=3.0):
                    raise HubError("已取消安装。", code="INSTALL_CANCELLED", status_code=409)
                return {"ok": True, "id": pid, "version": "1.2.0"}

            dist.install_handler = _blocking_download
            uc.start_batch(["plugin:nvr", "plugin:webdav"])
            self.assertTrue(started.wait(timeout=3.0))
            time.sleep(0.05)

            uc.cancel_batch()
            batch = self._wait_batch_terminal(uc)
            self.assertEqual(batch["status"], "cancelled")
            by_key = {it["targetKey"]: it for it in batch["items"]}
            self.assertEqual(by_key["plugin:nvr"]["status"], "cancelled")
            self.assertEqual(by_key["plugin:webdav"]["status"], "cancelled")
            uc.stop()

    def test_http_updates_routes_auth_csrf_ignore_check_and_batch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, pub_key, _fp = build_sample_catalog(work / "repo", plugin_id="dockerctl", version="1.0.0")
            deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                trusted_public_key=pub_key,
                root=root,
                initial_password_reader=lambda: "http-update-center-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )
            # Install dockerctl 1.0.0 via the offline repo catalog fixture into the same root
            offline_installer = HubInstaller(
                cat_dir,
                pub_key,
                "u10001",
                root=root,
                execute_system=False,
            )
            offline_installer.install("dockerctl", clean_mode="none")
            with HubWebServer(("127.0.0.1", 0), installer=installer, trusted_proxy=False) as srv:
                start_test_server(srv)
                try:
                    base = f"http://127.0.0.1:{srv.server_port}"
                    st_u401, _, _ = json_request(urllib.request.urlopen, base + "/api/updates")
                    self.assertEqual(st_u401, 401)
                    st_c401, _, _ = json_request(urllib.request.urlopen, base + "/api/updates/check", {})
                    self.assertEqual(st_c401, 401)

                    _, auth, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/auth/login",
                        {"userId": "u10001", "password": "http-update-center-pass"},
                    )
                    sess_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                    mut_hdrs = {**sess_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                    # A failed update-service probe must not hide the signed plugin catalog.
                    with (patch.object(srv.distribution, "_start_catalog_refresh", return_value=False),
                          patch.object(srv.hub_updater, "_update_unit_active", side_effect=OSError("systemd unavailable"))):
                        cat_status, catalog, _ = json_request(urllib.request.urlopen, base + "/api/catalog", headers=sess_hdrs)
                        self.assertEqual(cat_status, 200, catalog)
                        self.assertEqual([(p["id"], p["marketPackageAvailable"]) for p in catalog["catalog"]["packages"]],
                                         [("dockerctl", True)])
                        update_status, update, _ = json_request(urllib.request.urlopen, base + "/api/hub-update", headers=sess_hdrs)
                        self.assertEqual((update_status, update["errorCode"]), (503, "UPDATE_SERVICE_UNAVAILABLE"))

                    # Missing CSRF rejected on /api/updates/ignore
                    st403, _, _ = json_request(
                        urllib.request.urlopen,
                        base + "/api/updates/ignore",
                        {"target": "plugin:dockerctl", "mode": "all"},
                        headers=sess_hdrs,
                    )
                    self.assertEqual(st403, 403)

                    assert srv.update_center is not None
                    fake_pkg = {
                        "id": "dockerctl",
                        "name": "Docker 控制台",
                        "version": "1.0.1",
                        "pluginId": 9302,
                        "port": 9302,
                        "category": "container",
                        "categoryLabel": "容器服务",
                        "sourceId": OFFICIAL,
                        "sourceName": "内置第一方源",
                        "sourceFingerprint": installer._key_fingerprint(installer.public_key),
                        "icon": "icons/dockerctl.png",
                    }
                    # Patch catalog_status & online source views to expose 1.0.1 cleanly without Pillow
                    orig_catalog_status = installer.catalog_status

                    def _patched_catalog_status(**kwargs):
                        cat_doc = orig_catalog_status(**kwargs)
                        for p in cat_doc["packages"]:
                            if p["id"] == "dockerctl":
                                p["version"] = "1.0.1"
                        return cat_doc

                    with (
                        patch.object(srv.update_center, "_raw_catalog_packages", return_value=({"dockerctl": fake_pkg}, None, False)),
                        patch.object(srv.distribution, "refresh_source_by_id", return_value=({"packages": [fake_pkg]}, None)) as mock_refresh_src,
                        patch.object(srv.hub_updater, "check", return_value={"currentVersion": HUB_VERSION, "status": "up_to_date"}) as mock_hub_check,
                    ):
                        # GET on mutation endpoints must return 404 and never mutate state
                        st_get_chk, _, _ = json_request(
                            urllib.request.urlopen, base + "/api/updates/check", headers=mut_hdrs
                        )
                        self.assertEqual(st_get_chk, 404)
                        st_get_cancel, _, _ = json_request(
                            urllib.request.urlopen, base + "/api/updates/batch/cancel", headers=mut_hdrs
                        )
                        self.assertEqual(st_get_cancel, 404)
                        mock_refresh_src.assert_not_called()
                        mock_hub_check.assert_not_called()

                        # Ignore version 1.0.1 and verify /api/updates badgeCount drops and /api/catalog hides update
                        st_ign, doc_ign, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/ignore",
                            {"target": "plugin:dockerctl", "mode": "version", "version": "1.0.1"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_ign, 200)
                        self.assertEqual(doc_ign["badgeCount"], 0)
                        dk_item = next(p for p in doc_ign["plugins"] if p["id"] == "dockerctl")
                        self.assertTrue(dk_item["ignored"])

                        with patch.object(
                            installer,
                            "catalog_status",
                            side_effect=lambda **kw: orig_catalog_status(
                                **{
                                    **kw,
                                    "verified_catalog": {
                                        "schemaVersion": 1,
                                        "packages": [fake_pkg],
                                    },
                                }
                            ),
                        ):
                            st_cat, doc_cat, _ = json_request(
                                urllib.request.urlopen, base + "/api/catalog", headers=sess_hdrs
                            )
                            self.assertEqual(st_cat, 200)
                            dk_cat = next(p for p in doc_cat["catalog"]["packages"] if p["id"] == "dockerctl")
                            self.assertEqual(dk_cat["status"], "installed")
                            self.assertTrue(dk_cat["updateIgnored"])

                        # Single check on version-ignored plugin returns ignored_version
                        st_chk_v, doc_chk_v, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_chk_v, 200)
                        self.assertEqual(doc_chk_v["checkOutcome"]["kind"], "ignored_version")

                        # Permanent ignore blocks check without clearPermanentIgnore=True
                        json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/ignore",
                            {"target": "plugin:dockerctl", "mode": "all"},
                            headers=mut_hdrs,
                        )
                        st_blk, doc_blk, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_blk, 409)
                        self.assertEqual(doc_blk["errorCode"], "PERMANENT_IGNORE_ACTIVE")

                        st_clr, doc_clr, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/updates/check",
                            {"target": "plugin:dockerctl", "clearPermanentIgnore": True},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_clr, 200)
                        self.assertEqual(doc_clr["checkOutcome"]["kind"], "update_available")
                        self.assertEqual(doc_clr["badgeCount"], 1)

                        # Batch start & cancel
                        started = threading.Event()
                        release = threading.Event()

                        def _slow_install_online(_pid, **_kw):
                            started.set()
                            release.wait(timeout=2.0)
                            return {"ok": True, "id": "dockerctl", "version": "1.0.1"}

                        with patch.object(srv.distribution, "install_online", side_effect=_slow_install_online):
                            st_bs, doc_bs, _ = json_request(
                                urllib.request.urlopen,
                                base + "/api/updates/batch/start",
                                {"targets": ["plugin:dockerctl"]},
                                headers=mut_hdrs,
                            )
                            self.assertEqual(st_bs, 202)
                            self.assertEqual(doc_bs["batch"]["status"], "running")
                            self.assertTrue(started.wait(timeout=2.0))

                            # Reverse mutual exclusion while batch is active
                            for path, payload in (
                                ("/api/install", {"id": "dockerctl"}),
                                ("/api/uninstall", {"id": "dockerctl"}),
                            ):
                                st_cf, doc_cf, _ = json_request(
                                    urllib.request.urlopen,
                                    base + path,
                                    payload,
                                    headers=mut_hdrs,
                                )
                                self.assertEqual(st_cf, 409, path)
                                self.assertEqual(doc_cf["errorCode"], "OPERATION_IN_PROGRESS", path)

                            st_bc, doc_bc, _ = json_request(
                                urllib.request.urlopen,
                                base + "/api/updates/batch/cancel",
                                {},
                                headers=mut_hdrs,
                            )
                            self.assertEqual(st_bc, 200)
                            self.assertTrue(doc_bc["batch"]["cancelRequested"])
                            release.set()
                            srv.update_center._worker_thread.join(timeout=2.0)

                        # Legacy /api/hub-update/install has been retired
                        st_legacy, _, _ = json_request(
                            urllib.request.urlopen,
                            base + "/api/hub-update/install",
                            {"version": "9.9.9"},
                            headers=mut_hdrs,
                        )
                        self.assertEqual(st_legacy, 404)
                finally:
                    srv.shutdown()

    def test_eligibility_with_target_hub_version_checks_arch_signer_and_data_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, pub_key, fp = build_sample_catalog(work / "repo", plugin_id="demoext", version="1.0.0")
            deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                trusted_public_key=pub_key,
                root=root,
                initial_password_reader=lambda: "compat-test-pass",
            )
            hub_base = root / "data/plugin/plugin-hub"
            installer = HubInstaller(
                hub_base / "catalog",
                hub_base / "trusted-repository-public.pem",
                "u10001",
                root=root,
                execute_system=False,
            )
            offline_installer = HubInstaller(cat_dir, pub_key, "u10001", root=root, execute_system=False)
            offline_installer.install("demoext", clean_mode="none")

            target_hub = _bump_patch(HUB_VERSION)
            hub_updater = _FakeHubUpdater(HUB_VERSION)
            hub_updater.latest_version = target_hub
            hub_updater.status_val = "available"
            notif = NotificationCenter(state_file=hub_base / "notifications-state.json")
            ops = HubOperationCoordinator(state_file=hub_base / "operations-state.json", on_change=notif.sync_hub_operation)
            dist = _FakeDistribution([], [
                Source(OFFICIAL, "内置第一方源", "https://example.com/official/catalog.json", fp, enabled=True),
            ])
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
            base_pkg = {
                "id": "demoext",
                "name": "示例扩展",
                "version": "1.0.1",
                "pluginId": 12001,
                "port": 19001,
                "category": "container",
                "categoryLabel": "容器服务",
                "sourceId": OFFICIAL,
                "sourceName": "内置第一方源",
                "sourceFingerprint": fp,
                "extension": {
                    "author": "test",
                    "source": "https://example.com",
                    "license": "GPL-3.0-only",
                    "minHubVersion": target_hub,
                    "architecture": "any",
                },
            }
            try:
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": base_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertTrue(item["eligible"])
                    self.assertTrue(item["requiresHubUpgrade"])

                bad_data_pkg = {**base_pkg, "dataVersion": 3, "minDataVersion": 3}
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": bad_data_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertFalse(item["eligible"])
                    self.assertIn("数据版本", item["ineligibleReason"])

                bad_signer_pkg = {**base_pkg, "sourceFingerprint": "f" * 64}
                with patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": bad_signer_pkg}, None, False)):
                    item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                    self.assertFalse(item["eligible"])
                    self.assertIn("签名", item["ineligibleReason"])

                arm_only_pkg = {
                    **base_pkg,
                    "extension": {**base_pkg["extension"], "architecture": "linux-arm64"},
                }
                installer.execute_system = True
                try:
                    with (
                        patch("sys.platform", "win32"),
                        patch.object(uc, "_raw_catalog_packages", return_value=({"demoext": arm_only_pkg}, None, False)),
                    ):
                        item = next(p for p in uc.snapshot()["plugins"] if p["id"] == "demoext")
                        self.assertFalse(item["eligible"])
                        self.assertIn("Linux ARM64", item["ineligibleReason"])
                finally:
                    installer.execute_system = False
            finally:
                uc.stop()

    def test_start_batch_concurrent_requests_prevent_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, _dist, _notif, _ops, uc = self._make_env(tmp)
            orig_snapshot = uc.snapshot
            barrier = threading.Barrier(2)
            gate_lock = threading.Lock()
            entered = 0

            def _synchronized_snapshot(*args, **kwargs):
                nonlocal entered
                should_wait = False
                with gate_lock:
                    if entered < 2:
                        entered += 1
                        should_wait = True
                if should_wait:
                    barrier.wait(timeout=3.0)
                return orig_snapshot(*args, **kwargs)

            results: list[dict | Exception] = []
            res_lock = threading.Lock()

            def _worker() -> None:
                try:
                    out = uc.start_batch(["plugin:nvr"])
                    with res_lock:
                        results.append(out)
                except Exception as exc:  # noqa: BLE001
                    with res_lock:
                        results.append(exc)

            try:
                with patch.object(uc, "snapshot", side_effect=_synchronized_snapshot):
                    t1 = threading.Thread(target=_worker)
                    t2 = threading.Thread(target=_worker)
                    t1.start()
                    t2.start()
                    t1.join(timeout=5.0)
                    t2.join(timeout=5.0)

                ok_results = [r for r in results if isinstance(r, dict)]
                err_results = [r for r in results if isinstance(r, HubError)]
                self.assertEqual(len(ok_results), 1)
                self.assertEqual(len(err_results), 1)
                self.assertEqual(err_results[0].code, "OPERATION_IN_PROGRESS")
                self.assertEqual(err_results[0].status_code, 409)

                batch = self._wait_batch_terminal(uc)
                self.assertEqual(batch["status"], "completed")
            finally:
                uc.stop()

    def test_target_key_normalization_hub_installing_check_and_hub_only_cancel_on_boot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_root, installer, hub_updater, dist, notif, ops, uc = self._make_env(tmp)
            try:
                # 6.1 target_key normalization
                uc.set_ignore(" plugin:nvr ", "all")
                self.assertIn("plugin:nvr", uc.get_ignore_rules())
                self.assertNotIn(" plugin:nvr ", uc.get_ignore_rules())
                self.assertTrue(uc.is_ignored(" plugin:nvr ", "1.2.0"))
                chk = uc.check_target(" plugin:nvr ", clear_permanent_ignore=True)
                self.assertEqual(chk["checkOutcome"]["targetKey"], "plugin:nvr")
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())

                # 6.2 Hub installing single-check outcome
                hub_updater.status_val = "installing"
                hub_updater.message = ""
                inst_res = uc.check_target("hub")
                self.assertEqual(inst_res["checkOutcome"]["kind"], "installing")
                self.assertEqual(inst_res["checkOutcome"]["message"], "Hub 更新正在进行中")

                # 6.3 Hub-only batch cancelled during restart converges to completed after upgrade succeeds
                target_hub = _bump_patch(HUB_VERSION)
                hub_updater.status_val = "available"
                hub_updater.latest_version = target_hub
                res = uc.start_batch(["hub"])
                self.assertEqual(res["batch"]["status"], "waiting_hub_restart")
                uc.cancel_batch()
            finally:
                uc.stop()

            notif2 = NotificationCenter(state_file=hub_root / "notifications-state.json")
            ops2 = HubOperationCoordinator(state_file=hub_root / "operations-state.json", on_change=notif2.sync_hub_operation)
            hub_updater2 = _FakeHubUpdater(target_hub)
            uc2 = UpdateCenter(
                installer=installer,
                hub_updater=hub_updater2,
                distribution=dist,
                operation_coordinator=ops2,
                notification_center=notif2,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                hub_watch_interval_sec=0.05,
            )
            try:
                with patch.object(uc_mod, "HUB_VERSION", target_hub):
                    uc2.reconcile_on_boot()
                batch = uc2.snapshot()["batch"]
                self.assertEqual(batch["status"], "completed")
                self.assertEqual(batch["items"][0]["status"], "succeeded")
                visible = notif2.list_visible()
                self.assertEqual(len(visible), 1)
                self.assertNotIn("已取消", visible[0]["title"])
            finally:
                uc2.stop()

    def test_batch_uses_actual_installed_version_for_item_and_ignore_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)

            def _install_newer(pid, _src, _op_id, _progress, _ev):
                uc.set_ignore(f"plugin:{pid}", "version", "1.2.1")
                return {"ok": True, "id": pid, "version": "1.2.1"}

            dist.install_handler = _install_newer
            try:
                uc.start_batch(["plugin:nvr"])
                batch = self._wait_batch_terminal(uc)
                self.assertEqual(batch["status"], "completed")
                item = batch["items"][0]
                self.assertEqual(item["toVersion"], "1.2.1")
                self.assertEqual(item["detail"], "已更新至 1.2.1")
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
            finally:
                uc.stop()

    def test_check_target_uses_refresh_source_return_value_without_snapshots_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, _installer, _hub_updater, dist, _notif, _ops, uc = self._make_env(tmp)
            try:
                with patch.object(dist, "refresh_source_by_id", return_value=({"packages": []}, "源拉取失败")):
                    res = uc.check_target("plugin:nvr")
                self.assertEqual(res["checkOutcome"]["kind"], "failed")
                self.assertEqual(res["checkOutcome"]["message"], "源拉取失败")
                self.assertEqual(dist.sources.snapshots, {})
            finally:
                uc.stop()

    def test_auto_updater_clears_version_ignore_immediately_on_plugin_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub_root, installer, hub_updater, dist, _notif, ops, uc = self._make_env(tmp)
            au = AutoUpdater(
                installer=installer,
                hub_updater=hub_updater,
                distribution=dist,
                operation_coordinator=ops,
                online_catalog=True,
                deploy_lock_factory=lambda _root: nullcontext(),
                plugin_health_prober=lambda _pid: {"deferUpdate": False, "lastUserActivityAt": None},
                update_center=uc,
            )

            def _install_newer(pid, _src, _op_id, _progress, _ev):
                uc.set_ignore(f"plugin:{pid}", "version", "1.2.1")
                return {"ok": True, "id": pid, "version": "1.2.1"}

            dist.install_handler = _install_newer
            au._state["pendingExecutionNotBefore"] = 0
            try:
                with patch.object(au, "_current_idle_evaluation", return_value=(True, "", 0.0)):
                    au._evaluate_plugin_updates(now=time.time(), sample=None, include_third_party=True)
                self.assertNotIn("plugin:nvr", uc.get_ignore_rules())
                persisted = json.loads((hub_root / "update" / "update-ignores.json").read_text(encoding="utf-8"))
                self.assertNotIn("plugin:nvr", persisted.get("rules", {}))
            finally:
                uc.stop()


if __name__ == "__main__":
    unittest.main()
