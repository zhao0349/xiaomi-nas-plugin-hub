"""Unit and HTTP integration tests for Hub centralized NotificationCenter."""

from __future__ import annotations

import http.client
import json
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest.mock import patch

from hub import notifications as notif_mod
from hub.installer import HubInstaller
from hub.notifications import (
    DEFAULT_LEASE_MS,
    MAX_LEASE_MS,
    MIN_LEASE_MS,
    NotificationActiveError,
    NotificationCenter,
    NotificationValidationError,
)
from hub.operations import HubOperationCoordinator
from hub.server import HubWebServer
from tests._helpers import FakeClock, build_sample_catalog, json_request, start_test_server


class NotificationCenterTests(unittest.TestCase):
    def test_validation_safe_link_action_lease_clamp_and_cross_owner_guard(self) -> None:
        center = NotificationCenter()

        created = center.upsert(
            {
                "id": "nvr:export:1",
                "ownerPluginId": "nvr",
                "ownerLabel": "摄像头录像",
                "title": "导出录像片段",
                "status": "running",
                "progressMode": "determinate",
                "percent": 150.25,
                "linkAction": {
                    "label": "直链下载 MP4",
                    "href": "/apps/nvr/media/1/file?download=1",
                    "download": "clip.mp4",
                },
                "leaseMs": 1_000,
            }
        )
        self.assertEqual(created["percent"], 100.0)
        self.assertEqual(created["leaseMs"], MIN_LEASE_MS)
        self.assertEqual(
            created["linkAction"],
            {
                "label": "直链下载 MP4",
                "href": "/apps/nvr/media/1/file?download=1",
                "download": "clip.mp4",
            },
        )

        # Default and max lease bounds for plugin-owned notifications
        unleased = center.upsert(
            {
                "id": "dockerctl:op:pull-1",
                "ownerPluginId": "dockerctl",
                "ownerLabel": "Docker 控制台",
                "title": "拉取镜像",
                "status": "queued",
            }
        )
        self.assertEqual(unleased["leaseMs"], DEFAULT_LEASE_MS)

        max_leased = center.upsert(
            {
                "id": "dockerctl:op:pull-2",
                "ownerPluginId": "dockerctl",
                "ownerLabel": "Docker 控制台",
                "title": "拉取大镜像",
                "status": "running",
                "leaseMs": 9_999_999,
            }
        )
        self.assertEqual(max_leased["leaseMs"], MAX_LEASE_MS)

        # Cross-owner overwrite is forbidden
        with self.assertRaises(NotificationValidationError):
            center.upsert(
                {
                    "id": "nvr:export:1",
                    "ownerPluginId": "dockerctl",
                    "title": "hijack",
                    "status": "failed",
                }
            )

        # Invalid linkAction URLs & filenames are rejected
        for bad_href in (
            "https://evil.example/file.mp4",
            "//evil.example/file.mp4",
            "/apps/../etc/passwd",
            "/apps/%2e%2e/secret",
            "/apps/nvr\\evil",
            "/apps/nvr\nInjected",
        ):
            with self.assertRaises(NotificationValidationError):
                center.upsert(
                    {
                        "id": "nvr:bad-link",
                        "ownerPluginId": "nvr",
                        "title": "Bad Link",
                        "status": "succeeded",
                        "linkAction": {"label": "下载", "href": bad_href},
                    }
                )

        with self.assertRaises(NotificationValidationError):
            center.upsert(
                {
                    "id": "nvr:bad-dl",
                    "ownerPluginId": "nvr",
                    "title": "Bad Download Name",
                    "status": "succeeded",
                    "linkAction": {
                        "label": "下载",
                        "href": "/apps/nvr/file.mp4",
                        "download": "subdir/clip.mp4",
                    },
                }
            )

    def test_terminal_recovery_action_validation(self) -> None:
        center = NotificationCenter()

        failed = center.upsert_hub_notification(
            {
                "id": "hub:batch-update:b-fail",
                "title": "批量更新完成（成功 1，失败 1）",
                "status": "failed",
                "actionKind": "hub_open_update_center",
                "actionTarget": "b-fail",
            }
        )
        self.assertEqual(failed["actionKind"], "hub_open_update_center")
        self.assertEqual(failed["actionTarget"], "b-fail")

        interrupted = center.upsert_hub_notification(
            {
                "id": "hub:batch-update:b-int",
                "title": "批量更新已中断",
                "status": "interrupted",
                "actionKind": "hub_open_update_center",
                "actionTarget": "b-int",
            }
        )
        self.assertEqual(interrupted["actionKind"], "hub_open_update_center")
        self.assertEqual(interrupted["actionTarget"], "b-int")

        # hub_open_update_center is stripped on active or succeeded notifications
        for status in ("queued", "running", "succeeded"):
            rec = center.upsert_hub_notification(
                {
                    "id": f"hub:batch-update:b-{status}",
                    "title": "批量更新",
                    "status": status,
                    "actionKind": "hub_open_update_center",
                    "actionTarget": f"b-{status}",
                }
            )
            self.assertIsNone(rec["actionKind"])
            self.assertIsNone(rec["actionTarget"])

        # Cancel actions remain stripped on terminal failed/interrupted notifications
        for status in ("failed", "interrupted", "succeeded"):
            rec = center.upsert_hub_notification(
                {
                    "id": f"hub:batch-update:cancel-{status}",
                    "title": "批量更新",
                    "status": status,
                    "actionKind": "hub_cancel_batch_update",
                    "actionTarget": f"cancel-{status}",
                }
            )
            self.assertIsNone(rec["actionKind"])
            self.assertIsNone(rec["actionTarget"])

    def test_flash_safe_persistence_skips_progress_and_heartbeat_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "notifications-state.json"
            clock = FakeClock(walltime=1_700_000_000.0)
            writes = 0
            orig_write = notif_mod.atomic_write_private_bytes

            def counting_write(path: Path, data: bytes, mode: int = 0o600) -> None:
                nonlocal writes
                writes += 1
                orig_write(path, data, mode=mode)

            with patch.object(notif_mod, "atomic_write_private_bytes", side_effect=counting_write):
                center = NotificationCenter(state_file=state_file, wall_clock=clock.wall)

                # Create active notification -> 1 disk write
                center.upsert(
                    {
                        "id": "dockerctl:op:1",
                        "ownerPluginId": "dockerctl",
                        "ownerLabel": "Docker 控制台",
                        "title": "拉取镜像 alpine",
                        "status": "running",
                        "progressMode": "determinate",
                        "percent": 10,
                    }
                )
                self.assertEqual(writes, 1)

                # Multiple in-progress %/detail updates and heartbeats -> 0 extra disk writes
                for pct in (25, 50, 75, 90):
                    clock.advance(5)
                    center.upsert(
                        {
                            "id": "dockerctl:op:1",
                            "ownerPluginId": "dockerctl",
                            "ownerLabel": "Docker 控制台",
                            "title": "拉取镜像 alpine",
                            "status": "running",
                            "progressMode": "determinate",
                            "percent": pct,
                            "detail": f"已完成 {pct}%",
                        }
                    )
                    self.assertTrue(center.heartbeat("dockerctl:op:1", owner_plugin_id="dockerctl"))
                self.assertEqual(writes, 1)

                # Terminal transition -> 1 disk write
                clock.advance(5)
                center.upsert(
                    {
                        "id": "dockerctl:op:1",
                        "ownerPluginId": "dockerctl",
                        "ownerLabel": "Docker 控制台",
                        "title": "拉取镜像 alpine",
                        "status": "succeeded",
                        "progressMode": "determinate",
                        "percent": 100,
                    }
                )
                self.assertEqual(writes, 2)

                # Dismiss -> 1 disk write
                self.assertEqual(center.dismiss(notification_id="dockerctl:op:1"), 1)
                self.assertEqual(writes, 3)

                # Remove -> 1 disk write
                self.assertTrue(center.remove("dockerctl:op:1", owner_plugin_id="dockerctl"))
                self.assertEqual(writes, 4)

    def test_retention_active_dismiss_error_and_anti_resurrection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "notifications-state.json"
            clock = FakeClock(walltime=1_700_000_000.0)
            center = NotificationCenter(state_file=state_file, wall_clock=clock.wall)

            center.upsert(
                {
                    "id": "nvr:active",
                    "ownerPluginId": "nvr",
                    "title": "下载录像",
                    "status": "running",
                }
            )
            with self.assertRaises(NotificationActiveError):
                center.dismiss(notification_id="nvr:active")

            center.upsert(
                {
                    "id": "nvr:done-ok",
                    "ownerPluginId": "nvr",
                    "title": "清理完成",
                    "status": "succeeded",
                }
            )
            center.upsert(
                {
                    "id": "nvr:done-err",
                    "ownerPluginId": "nvr",
                    "title": "导出失败",
                    "status": "failed",
                }
            )
            center.upsert(
                {
                    "id": "hub:op:interrupted-1",
                    "ownerPluginId": "hub",
                    "title": "重启中断任务",
                    "status": "interrupted",
                }
            )
            center.upsert(
                {
                    "id": "hub:op:orphan-active",
                    "ownerPluginId": "hub",
                    "title": "残留孤立 Hub 任务",
                    "status": "running",
                }
            )

            # Dismiss done-ok and confirm persistence & anti-resurrection on reload
            self.assertEqual(center.dismiss(notification_id="nvr:done-ok"), 1)
            reloaded = NotificationCenter(state_file=state_file, wall_clock=clock.wall)
            visible_ids = {item["id"] for item in reloaded.list_visible()}
            self.assertNotIn("nvr:done-ok", visible_ids)
            self.assertIn("nvr:done-err", visible_ids)
            self.assertIn("hub:op:interrupted-1", visible_ids)
            # Active records (both plugin and orphan Hub) on disk are dropped on Hub restart recovery
            self.assertNotIn("nvr:active", visible_ids)
            self.assertNotIn("hub:op:orphan-active", visible_ids)

            # Stale terminal upsert keeps dismissed=True (no resurrection)
            reloaded.upsert(
                {
                    "id": "nvr:done-ok",
                    "ownerPluginId": "nvr",
                    "title": "清理完成",
                    "status": "succeeded",
                }
            )
            self.assertNotIn("nvr:done-ok", {item["id"] for item in reloaded.list_visible()})

            # Reactivating with running status clears dismissed state
            reloaded.upsert(
                {
                    "id": "nvr:done-ok",
                    "ownerPluginId": "nvr",
                    "title": "清理中",
                    "status": "running",
                }
            )
            self.assertIn("nvr:done-ok", {item["id"] for item in reloaded.list_visible()})

            # Advance past 24 hours: succeeded/failed expire, interrupted remains indefinitely
            clock.advance(25 * 3600)
            after_25h_ids = {item["id"] for item in reloaded.list_visible()}
            self.assertNotIn("nvr:done-err", after_25h_ids)
            self.assertIn("hub:op:interrupted-1", after_25h_ids)

    def test_stateless_plain_text_notice_retention_and_dismissal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "notifications-state.json"
            clock = FakeClock(walltime=1_700_000_000.0)
            owner_states: dict[str, tuple[bool, bool | None]] = {
                "dockerctl": (True, True),
            }

            def probe(plugin_id: str, check_service: bool) -> tuple[bool, bool | None]:
                installed, running = owner_states.get(plugin_id, (False, None))
                return installed, (running if check_service else None)

            center = NotificationCenter(
                state_file=state_file,
                owner_liveness_probe=probe,
                wall_clock=clock.wall,
            )

            notice = center.upsert(
                {
                    "id": "hub:notice:storage-low",
                    "ownerPluginId": "hub",
                    "title": "存储空间提醒",
                    "status": "notice",
                    "detail": "数据池剩余空间不足 10%",
                    "percent": 50,
                    "progressMode": "determinate",
                    "leaseMs": 30_000,
                }
            )
            self.assertEqual(notice["status"], "notice")
            self.assertIsNone(notice["percent"])
            self.assertEqual(notice["progressMode"], "indeterminate")
            self.assertIsNone(notice["leaseMs"])
            self.assertIsNone(notice["finishedAtMs"])
            self.assertFalse(center.heartbeat("hub:notice:storage-low", owner_plugin_id="hub"))

            # Plugin-owned notice survives service stop, unlike active task
            center.upsert(
                {
                    "id": "dockerctl:notice:compose",
                    "ownerPluginId": "dockerctl",
                    "title": "配置提醒",
                    "status": "notice",
                    "detail": "端口 8080 已被占用",
                }
            )
            center.upsert(
                {
                    "id": "dockerctl:op:pull",
                    "ownerPluginId": "dockerctl",
                    "title": "拉取镜像",
                    "status": "running",
                }
            )
            center.upsert(
                {
                    "id": "dockerctl:op:done",
                    "ownerPluginId": "dockerctl",
                    "title": "镜像拉取完成",
                    "status": "succeeded",
                }
            )
            owner_states["dockerctl"] = (True, False)
            center.run_gc(check_services=True)
            visible_after_stop = {item["id"] for item in center.list_visible()}
            self.assertNotIn("dockerctl:op:pull", visible_after_stop)
            self.assertIn("dockerctl:op:done", visible_after_stop)
            self.assertIn("dockerctl:notice:compose", visible_after_stop)
            self.assertIn("hub:notice:storage-low", visible_after_stop)

            # Survives Hub restart AND > 24h while succeeded task expires
            clock.advance(25 * 3600)
            reloaded = NotificationCenter(state_file=state_file, wall_clock=clock.wall)
            visible_after_restart = {item["id"] for item in reloaded.list_visible()}
            self.assertNotIn("dockerctl:op:done", visible_after_restart)
            self.assertIn("hub:notice:storage-low", visible_after_restart)
            self.assertIn("dockerctl:notice:compose", visible_after_restart)

            # Individual dismissal persists and resists stale re-upsert
            self.assertEqual(reloaded.dismiss(notification_id="hub:notice:storage-low"), 1)
            self.assertNotIn("hub:notice:storage-low", {i["id"] for i in reloaded.list_visible()})
            reloaded.upsert(
                {
                    "id": "hub:notice:storage-low",
                    "ownerPluginId": "hub",
                    "title": "存储空间提醒",
                    "status": "notice",
                    "detail": "数据池剩余空间不足 10%",
                }
            )
            self.assertNotIn("hub:notice:storage-low", {i["id"] for i in reloaded.list_visible()})

            # Bulk clearFinished also clears remaining clearable notice
            self.assertEqual(reloaded.dismiss(clear_finished=True), 1)
            self.assertEqual(reloaded.list_visible(), [])

    def test_gc_owner_eviction_stopped_service_and_lease_expiration(self) -> None:
        clock = FakeClock(walltime=1_700_000_000.0)
        owner_states: dict[str, tuple[bool, bool | None]] = {
            "nvr": (True, True),
            "dockerctl": (True, True),
            "webdav": (True, True),
        }

        def probe(plugin_id: str, check_service: bool) -> tuple[bool, bool | None]:
            installed, running = owner_states.get(plugin_id, (False, None))
            return installed, (running if check_service else None)

        center = NotificationCenter(owner_liveness_probe=probe, wall_clock=clock.wall)
        center.upsert({"id": "nvr:run", "ownerPluginId": "nvr", "title": "NVR 下载", "status": "running", "leaseMs": 20_000})
        center.upsert({"id": "nvr:done", "ownerPluginId": "nvr", "title": "NVR 已完成", "status": "succeeded"})
        center.upsert({"id": "dk:run", "ownerPluginId": "dockerctl", "title": "拉取镜像", "status": "running", "leaseMs": 60_000})
        center.upsert({"id": "dk:done", "ownerPluginId": "dockerctl", "title": "已部署栈", "status": "succeeded"})
        center.upsert({"id": "wd:run", "ownerPluginId": "webdav", "title": "同步中", "status": "running", "leaseMs": 15_000})

        # Uninstalled owner ("nvr") loses all active + terminal notifications
        owner_states["nvr"] = (False, None)
        # Stopped service ("dockerctl") loses active notification while keeping terminal one
        owner_states["dockerctl"] = (True, False)
        center.run_gc(check_services=True)

        remaining_ids = {item["id"] for item in center.list_visible()}
        self.assertEqual(remaining_ids, {"dk:done", "wd:run"})

        # Expired lease reaps stale active notification ("wd:run") even without check_services
        clock.advance(20)
        center.run_gc(check_services=False)
        self.assertEqual({item["id"] for item in center.list_visible()}, {"dk:done"})

        # remove_by_owner(ongoing_only=True) vs False
        center.upsert({"id": "dk:active-2", "ownerPluginId": "dockerctl", "title": "升级中", "status": "running"})
        self.assertEqual(center.remove_by_owner("dockerctl", ongoing_only=True), 1)
        self.assertEqual({item["id"] for item in center.list_visible()}, {"dk:done"})
        self.assertEqual(center.remove_by_owner("dockerctl", ongoing_only=False), 1)
        self.assertEqual(center.list_visible(), [])

    def test_coordinator_sync_hub_operation_skips_projection_and_tracks_cancel(self) -> None:
        center = NotificationCenter()
        coord = HubOperationCoordinator(on_change=center.sync_hub_operation)

        # plugin_projection must be ignored by notification center
        coord.run_operation(
            kind="plugin_projection",
            target="nvr",
            resource_key="plugin:nvr",
            lock_scopes=["plugin:nvr"],
            title="固定入口",
            initial_stage="updating",
            runner_fn=lambda _op_id: {"ok": True},
            wait_timeout_sec=5.0,
        )
        self.assertEqual(center.list_visible(), [])

        observed_downloading_action: list[tuple[str | None, str | None]] = []

        def run_install(op_id: str) -> dict[str, object]:
            coord.update_progress(op_id, stage="downloading", progress_mode="determinate", percent=40, detail="正在下载 40%")
            items = {item["id"]: item for item in center.list_visible()}
            item = items[f"hub:op:{op_id}"]
            observed_downloading_action.append((item["actionKind"], item["actionTarget"]))
            return {"ok": True, "stage": "completed", "detail": "安装完成"}

        status_code, res = coord.run_operation(
            kind="plugin_install",
            target="nvr",
            resource_key="plugin:nvr",
            lock_scopes=["plugin:nvr"],
            title="安装 摄像头录像",
            initial_stage="queued",
            runner_fn=run_install,
            wait_timeout_sec=5.0,
        )
        self.assertEqual(status_code, 200)
        op_id = str(res["operationId"])
        self.assertEqual(observed_downloading_action, [("hub_cancel_download", op_id)])
        visible = {item["id"]: item for item in center.list_visible()}
        self.assertEqual(visible[f"hub:op:{op_id}"]["status"], "succeeded")

        # INSTALL_CANCELLED removes notification cleanly
        center.sync_hub_operation(
            {
                "operationId": "hub-op-cancelled",
                "kind": "plugin_install",
                "target": "songloft",
                "operationStatus": "running",
                "stage": "downloading",
                "title": "安装小爱点歌台",
            }
        )
        self.assertTrue(any(i["id"] == "hub:op:hub-op-cancelled" for i in center.list_visible()))
        center.sync_hub_operation(
            {
                "operationId": "hub-op-cancelled",
                "kind": "plugin_install",
                "target": "songloft",
                "operationStatus": "failed",
                "errorCode": "INSTALL_CANCELLED",
                "title": "安装小爱点歌台",
            }
        )
        self.assertFalse(any(i["id"] == "hub:op:hub-op-cancelled" for i in center.list_visible()))


class NotificationServerIntegrationTests(unittest.TestCase):
    def test_http_lifecycle_auto_session_idle_bypass_and_uninstall_eviction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog_dir, pub_key, _ = build_sample_catalog(
                work / "repo",
                plugin_id="devicemanager",
                version="1.0.1",
                first_party_socket_bridge=True,
            )
            nas_root = work / "nas-root"
            inst = HubInstaller(
                catalog_dir,
                pub_key,
                "u10001",
                root=nas_root,
                execute_system=False,
            )
            inst.install("devicemanager")
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_users={"u10001"},
                trusted_proxy=True,
                cgi_proxy_token="hub-cgi-tok",
            )
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_port}/plugin/10001/pluginhub"
                proxy_headers = {
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "X-Xiaomi-Proxy-Token": "hub-cgi-tok",
                }
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor())

                # Passive GET auto-mints session + returns csrfToken without resetting auto-updater idle timer
                assert srv.auto_updater is not None
                srv.auto_updater._last_hub_activity_at = 12345.0
                status, get_data, resp_hdrs = json_request(
                    opener.open,
                    f"{base}/api/notifications",
                    headers=proxy_headers,
                )
                self.assertEqual(status, 200)
                self.assertTrue(get_data["ok"])
                self.assertTrue(get_data.get("sessionToken"))
                self.assertTrue(get_data.get("csrfToken"))
                self.assertIn("Set-Cookie", resp_hdrs)
                self.assertEqual(srv.auto_updater._last_hub_activity_at, 12345.0)

                csrf = str(get_data["csrfToken"])
                sess_tok = str(get_data["sessionToken"])
                authed_headers = {
                    **proxy_headers,
                    "X-Hub-Session": sess_tok,
                    "X-CSRF-Token": csrf,
                }

                # CSRF enforcement on POST upsert
                no_csrf_status, _, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/upsert",
                    {
                        "id": "devicemanager:task-1",
                        "ownerPluginId": "devicemanager",
                        "title": "测试通知",
                        "status": "running",
                    },
                    headers={**proxy_headers, "X-Hub-Session": sess_tok},
                )
                self.assertEqual(no_csrf_status, 403)

                # Reject unsafe linkAction
                bad_link_status, _, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/upsert",
                    {
                        "id": "devicemanager:bad",
                        "ownerPluginId": "devicemanager",
                        "title": "坏链接",
                        "status": "succeeded",
                        "linkAction": {"label": "外链", "href": "https://evil.example/a"},
                    },
                    headers=authed_headers,
                )
                self.assertEqual(bad_link_status, 400)

                # Create active notification -> heartbeat -> 409 dismiss -> complete -> dismiss
                up_status, up_data, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/upsert",
                    {
                        "id": "devicemanager:task-1",
                        "ownerPluginId": "devicemanager",
                        "ownerLabel": "设备管家",
                        "title": "UPS 校核",
                        "status": "running",
                        "leaseMs": 30_000,
                    },
                    headers=authed_headers,
                )
                self.assertEqual(up_status, 200)
                self.assertEqual(up_data["notification"]["status"], "running")

                srv.auto_updater._last_hub_activity_at = 12345.0
                hb_status, hb_data, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/heartbeat",
                    {"id": "devicemanager:task-1", "ownerPluginId": "devicemanager"},
                    headers=authed_headers,
                )
                self.assertEqual((hb_status, hb_data["alive"]), (200, True))
                self.assertEqual(srv.auto_updater._last_hub_activity_at, 12345.0)

                missing_owner_rm_status, _, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/remove",
                    {"id": "devicemanager:task-1"},
                    headers=authed_headers,
                )
                self.assertEqual(missing_owner_rm_status, 400)

                wrong_owner_rm_status, wrong_owner_rm_data, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/remove",
                    {"id": "devicemanager:task-1", "ownerPluginId": "nvr"},
                    headers=authed_headers,
                )
                self.assertEqual((wrong_owner_rm_status, wrong_owner_rm_data["removed"]), (200, False))

                conflict_status, conflict_data, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/dismiss",
                    {"id": "devicemanager:task-1"},
                    headers=authed_headers,
                )
                self.assertEqual(conflict_status, 409)
                self.assertEqual(conflict_data["errorCode"], "NOTIFICATION_ACTIVE")

                # Finish and dismiss
                json_request(
                    opener.open,
                    f"{base}/api/notifications/upsert",
                    {
                        "id": "devicemanager:task-1",
                        "ownerPluginId": "devicemanager",
                        "ownerLabel": "设备管家",
                        "title": "UPS 校核",
                        "status": "succeeded",
                        "percent": 100,
                    },
                    headers=authed_headers,
                )
                dis_status, dis_data, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications/dismiss",
                    {"id": "devicemanager:task-1"},
                    headers=authed_headers,
                )
                self.assertEqual((dis_status, dis_data["dismissedCount"]), (200, 1))
                self.assertEqual(dis_data["notifications"], [])

                # Create another devicemanager notification and uninstall devicemanager -> immediate eviction
                json_request(
                    opener.open,
                    f"{base}/api/notifications/upsert",
                    {
                        "id": "devicemanager:task-2",
                        "ownerPluginId": "devicemanager",
                        "ownerLabel": "设备管家",
                        "title": "等待卸载清理",
                        "status": "succeeded",
                    },
                    headers=authed_headers,
                )
                inst.uninstall("devicemanager", clean_mode="none")
                _, after_uninstall, _ = json_request(
                    opener.open,
                    f"{base}/api/notifications",
                    headers=proxy_headers,
                )
                self.assertFalse(
                    any(n["ownerPluginId"] == "devicemanager" for n in after_uninstall["notifications"])
                )
            finally:
                srv.shutdown()
                srv.server_close()

    def test_health_only_server_rejects_notifications_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog_dir, pub_key, _ = build_sample_catalog(
                work / "repo",
                plugin_id="devicemanager",
                version="1.0.1",
                first_party_socket_bridge=True,
            )
            inst = HubInstaller(
                catalog_dir,
                pub_key,
                "u10001",
                root=work / "nas",
                execute_system=False,
            )
            health_hub = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, health_only=True)
            start_test_server(health_hub)
            try:
                port = health_hub.server_port
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/api/notifications")
                    self.assertEqual(conn.getresponse().status, 403)
                    conn.request(
                        "POST",
                        "/api/notifications/upsert",
                        body=json.dumps({"id": "hub:1", "ownerPluginId": "hub", "title": "t", "status": "running"}),
                        headers={"Content-Type": "application/json"},
                    )
                    self.assertEqual(conn.getresponse().status, 403)
                finally:
                    conn.close()
            finally:
                health_hub.shutdown()
                health_hub.server_close()
