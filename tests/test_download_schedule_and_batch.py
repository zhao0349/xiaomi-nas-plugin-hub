"""Downloader batch URI/bulk actions, weekly speed schedules, and Motrix successor tests."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest import mock

from shared.plugin_families.downloader.http_server import DownloadHTTPServer
from shared.plugin_families.downloader.validation import _extract_btih_hex
from shared.plugin_runtime.security_io import SecurityBoundaryError, atomic_write_private_bytes
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server
from tests.helpers.download_fixtures import (
    DownloadBackendTestCase,
    StubDownloadDriver,
    _bootstrap_http_tokens,
    _http_req,
)
from xmhub_motrix.driver import MotrixServerRpcDriver


class DownloadScheduleAndBatchTest(DownloadBackendTestCase):
    def test_batch_uri_and_bulk_actions_and_partial_failures(self) -> None:
        for provider_id in ("qbittorrent", "motrix"):
            with self.subTest(provider=provider_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                pool_mount.mkdir(parents=True, exist_ok=True)
                driver = StubDownloadDriver()
                backend = self._make_backend(
                    provider_id=provider_id,
                    state_dir=root / "dl-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=driver,
                )
                ui_dir = root / "dl-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text(
                    '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                    encoding="utf-8",
                )
                srv = DownloadHTTPServer(
                    ("127.0.0.1", 0),
                    backend=backend,
                    ui_dir=ui_dir,
                    user_id="u10001",
                    trusted_proxy=True,
                )
                start_test_server(srv)
                try:
                    base, _, post_h = _bootstrap_http_tokens(srv.server_address[1], provider_id)
                    save_path = "/nas/pool0/u10001/data/Downloads"

                    # Reject > 50 URIs
                    too_many = [
                        f"magnet:?xt=urn:btih:{i:040x}&dn=file-{i}.iso" for i in range(51)
                    ]
                    st_over, body_over = _http_req(
                        f"{base}/api/tasks/batch",
                        post_h,
                        {"sourceUris": too_many, "savePath": save_path},
                    )
                    self.assertEqual(st_over, 400)
                    self.assertEqual(body_over["errorCode"], "BATCH_LIMIT_EXCEEDED")

                    # Partial failure: 2 valid magnets + 1 SSRF internal URI
                    for gid in ("gid-1", "gid-2"):
                        driver.completion_by_gid[gid] = {
                            "engineCompleted": False,
                            "status": "active",
                            "totalBytes": 1000,
                            "downloadedBytes": 100,
                        }
                    st_batch, body_batch = _http_req(
                        f"{base}/api/tasks/batch",
                        post_h,
                        {
                            "sourceUris": [
                                "magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=alpha.iso",
                                "http://127.0.0.1:8080/internal-secret",
                                "magnet:?xt=urn:btih:2222222222222222222222222222222222222222&dn=beta.iso",
                            ],
                            "savePath": save_path,
                        },
                    )
                    self.assertEqual(st_batch, 200)
                    self.assertEqual(body_batch["createdCount"], 2)
                    self.assertEqual(body_batch["failedCount"], 1)
                    self.assertEqual(len(body_batch["tasks"]), 2)
                    self.assertFalse(body_batch["results"][1]["ok"])
                    self.assertEqual(body_batch["results"][1]["errorCode"], "SSRF_INTERNAL_ADDRESS_DENIED")

                    task_ids = [t["id"] for t in body_batch["tasks"]]
                    # Bulk pause with one invalid ID -> partial success
                    st_pause, body_pause = _http_req(
                        f"{base}/api/tasks/bulk-action",
                        post_h,
                        {"taskIds": [*task_ids, "nonexistent-task"], "action": "pause"},
                    )
                    self.assertEqual(st_pause, 200)
                    self.assertEqual(body_pause["succeededCount"], 2)
                    self.assertEqual(body_pause["failedCount"], 1)
                    self.assertTrue(all(t["status"] == "paused" for t in body_pause["tasks"]))

                    # Bulk resume
                    for gid in list(driver.tasks_by_gid):
                        driver.completion_by_gid[gid]["status"] = "active"
                    st_resume, body_resume = _http_req(
                        f"{base}/api/tasks/bulk-action",
                        post_h,
                        {"taskIds": task_ids, "action": "resume"},
                    )
                    self.assertEqual(st_resume, 200)
                    self.assertEqual(body_resume["succeededCount"], 2)
                    self.assertEqual(body_resume["failedCount"], 0)
                    self.assertTrue(all(t["status"] == "transferring" for t in body_resume["tasks"]))

                    # Reject unsupported bulk action
                    st_bad, _ = _http_req(
                        f"{base}/api/tasks/bulk-action",
                        post_h,
                        {"taskIds": task_ids, "action": "delete"},
                    )
                    self.assertEqual(st_bad, 400)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    backend.close()

    def test_weekly_speed_schedule_transitions_and_restart_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            # Pick two deterministic local timestamps on Monday 02:00 and Monday 14:00
            mon_alt_ts = time.mktime((2026, 1, 5, 2, 0, 0, 0, 0, -1))  # Monday 02:00 local
            mon_def_ts = time.mktime((2026, 1, 5, 14, 0, 0, 0, 0, -1))  # Monday 14:00 local
            self.assertEqual(time.localtime(mon_alt_ts).tm_wday, 0)
            self.assertEqual(time.localtime(mon_alt_ts).tm_hour, 2)
            self.assertEqual(time.localtime(mon_def_ts).tm_hour, 14)

            now_box = [mon_def_ts]
            driver = StubDownloadDriver()
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "dl-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
                wall_clock=lambda: now_box[0],
                start_reconciler=True,
                reconcile_poll_sec=0.03,
            )
            try:
                # Out-of-bounds limits are rejected
                with self.assertRaises(SecurityBoundaryError) as ctx_low:
                    backend.update_speed_schedule(
                        enabled=True,
                        alt_download_limit_mib=2,
                        alt_upload_limit_mib=5,
                        windows=[{"day": 0, "startHour": 0, "endHour": 8}],
                    )
                self.assertEqual(ctx_low.exception.code, "LIMIT_OUT_OF_RANGE")

                # Enable schedule while currently outside window (14:00) -> stays default (80, 20)
                res = backend.update_speed_schedule(
                    enabled=True,
                    alt_download_limit_mib=25,
                    alt_upload_limit_mib=6,
                    windows=[{"day": 0, "startHour": 0, "endHour": 8}],
                )
                self.assertEqual(res["activeSpeedMode"], "default")
                self.assertEqual(driver.limits[-1], (80, 20))

                # Advance clock into alternative window (Monday 02:00) -> reconciler applies (25, 6)
                now_box[0] = mon_alt_ts
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (25, 6) not in driver.limits:
                    time.sleep(0.03)
                self.assertEqual(driver.limits[-1], (25, 6))
                status_alt = backend.get_status()
                self.assertEqual(status_alt["activeSpeedMode"], "alternative")
                self.assertEqual(status_alt["effectiveSpeedLimits"], {"downloadLimitMib": 25, "uploadLimitMib": 6})

                # Advance clock back out of window (Monday 14:00) -> reconciler restores (80, 20)
                now_box[0] = mon_def_ts
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and driver.limits[-1] != (80, 20):
                    time.sleep(0.03)
                self.assertEqual(driver.limits[-1], (80, 20))
            finally:
                backend.close()

            # Simulate service restart during alternative window (Monday 02:00) -> immediately reapplies (25, 6)
            driver_restarted = StubDownloadDriver()
            restarted = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "dl-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver_restarted,
                wall_clock=lambda: mon_alt_ts,
                start_reconciler=False,
            )
            try:
                self.assertEqual(driver_restarted.limits, [(25, 6)])
                st_restart = restarted.get_status()
                self.assertTrue(st_restart["speedSchedule"]["enabled"])
                self.assertEqual(st_restart["activeSpeedMode"], "alternative")
                self.assertEqual(st_restart["scheduledSpeedMode"], "alternative")
                self.assertEqual(st_restart["speedScheduleSyncStatus"], "synced")
                self.assertIsNone(st_restart["speedScheduleError"])
            finally:
                restarted.close()

    def test_speed_schedule_boundary_apply_failure_reports_target_vs_confirmed(self) -> None:
        class FlakyLimitDriver(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__()
                self.fail_next = False

            def apply_speed_limits(self, download_limit_mib: int, upload_limit_mib: int) -> None:
                if self.fail_next:
                    raise SecurityBoundaryError("ENGINE_RPC_ERROR", "engine unreachable", 502)
                super().apply_speed_limits(download_limit_mib, upload_limit_mib)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            mon_alt_ts = time.mktime((2026, 1, 5, 2, 0, 0, 0, 0, -1))
            mon_def_ts = time.mktime((2026, 1, 5, 14, 0, 0, 0, 0, -1))
            now_box = [mon_def_ts]
            driver = FlakyLimitDriver()
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "dl-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
                wall_clock=lambda: now_box[0],
                start_reconciler=True,
                reconcile_poll_sec=0.03,
            )
            try:
                res = backend.update_speed_schedule(
                    enabled=True,
                    alt_download_limit_mib=25,
                    alt_upload_limit_mib=6,
                    windows=[{"day": 0, "startHour": 0, "endHour": 8}],
                )
                self.assertEqual(res["activeSpeedMode"], "default")
                self.assertEqual(res["speedScheduleSyncStatus"], "synced")

                # Cross boundary into alternative window while engine rejects limit update
                driver.fail_next = True
                now_box[0] = mon_alt_ts
                deadline = time.monotonic() + 2.0
                st_err = backend.get_status()
                while time.monotonic() < deadline and st_err["speedScheduleSyncStatus"] != "error":
                    time.sleep(0.03)
                    st_err = backend.get_status()
                self.assertEqual(st_err["speedScheduleSyncStatus"], "error")
                self.assertIn("engine unreachable", st_err["speedScheduleError"] or "")
                # Confirmed engine state remains default (80, 20), NOT falsely claiming alternative!
                self.assertEqual(st_err["activeSpeedMode"], "default")
                self.assertEqual(st_err["effectiveSpeedLimits"], {"downloadLimitMib": 80, "uploadLimitMib": 20})
                # Planned target reflects the schedule window (25, 6)
                self.assertEqual(st_err["scheduledSpeedMode"], "alternative")
                self.assertEqual(st_err["scheduledSpeedLimits"], {"downloadLimitMib": 25, "uploadLimitMib": 6})

                # Once engine recovers, reconciler applies alternative limits and clears error
                driver.fail_next = False
                deadline = time.monotonic() + 2.0
                st_ok = backend.get_status()
                while time.monotonic() < deadline and st_ok["speedScheduleSyncStatus"] != "synced":
                    time.sleep(0.03)
                    st_ok = backend.get_status()
                self.assertEqual(st_ok["speedScheduleSyncStatus"], "synced")
                self.assertIsNone(st_ok["speedScheduleError"])
                self.assertEqual(st_ok["activeSpeedMode"], "alternative")
                self.assertEqual(st_ok["effectiveSpeedLimits"], {"downloadLimitMib": 25, "uploadLimitMib": 6})
            finally:
                backend.close()

    def test_speed_schedule_restart_first_apply_failure_reports_unknown_not_default(self) -> None:
        class RestartFlakyDriver(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__()
                self.limits = [(25, 6)]
                self.fail_apply = True

            def apply_speed_limits(self, download_limit_mib: int, upload_limit_mib: int) -> None:
                if self.fail_apply:
                    raise SecurityBoundaryError("ENGINE_RPC_ERROR", "engine starting up", 502)
                super().apply_speed_limits(download_limit_mib, upload_limit_mib)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            mon_alt_ts = time.mktime((2026, 1, 5, 2, 0, 0, 0, 0, -1))
            mon_def_ts = time.mktime((2026, 1, 5, 14, 0, 0, 0, 0, -1))

            # Persist an enabled schedule (default 80/20, alternative 25/6)
            initial_driver = StubDownloadDriver()
            initial = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "dl-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=initial_driver,
                wall_clock=lambda: mon_alt_ts,
                start_reconciler=False,
            )
            try:
                initial.update_speed_schedule(
                    enabled=True,
                    alt_download_limit_mib=25,
                    alt_upload_limit_mib=6,
                    windows=[{"day": 0, "startHour": 0, "endHour": 8}],
                )
            finally:
                initial.close()

            # Plugin restarts in default window while engine still holds old 25/6 and rejects first apply
            restart_driver = RestartFlakyDriver()
            restarted = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "dl-st",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=restart_driver,
                wall_clock=lambda: mon_def_ts,
                start_reconciler=True,
                reconcile_poll_sec=0.03,
            )
            try:
                st_err = restarted.get_status()
                self.assertEqual(st_err["speedScheduleSyncStatus"], "error")
                self.assertIn("engine starting up", st_err["speedScheduleError"] or "")
                # Must NOT falsely report default 80/20 as engine-confirmed
                self.assertEqual(st_err["activeSpeedMode"], "unknown")
                self.assertIsNone(st_err["effectiveSpeedLimits"])
                # Target still reflects the planned default window
                self.assertEqual(st_err["scheduledSpeedMode"], "default")
                self.assertEqual(st_err["scheduledSpeedLimits"], {"downloadLimitMib": 80, "uploadLimitMib": 20})

                # Once engine recovers, reconciler applies 80/20 and confirms it
                restart_driver.fail_apply = False
                deadline = time.monotonic() + 2.0
                st_ok = restarted.get_status()
                while time.monotonic() < deadline and st_ok["speedScheduleSyncStatus"] != "synced":
                    time.sleep(0.03)
                    st_ok = restarted.get_status()
                self.assertEqual(st_ok["speedScheduleSyncStatus"], "synced")
                self.assertIsNone(st_ok["speedScheduleError"])
                self.assertEqual(st_ok["activeSpeedMode"], "default")
                self.assertEqual(st_ok["effectiveSpeedLimits"], {"downloadLimitMib": 80, "uploadLimitMib": 20})
                self.assertEqual(restart_driver.limits[-1], (80, 20))
            finally:
                restarted.close()

    def test_motrix_reconciled_bt_successor_not_reported_as_orphan_or_deleted_twice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            motrix_tasks: dict[str, dict[str, Any]] = {}
            remove_calls: list[str] = []
            seq = [0]

            def _strict_remove_rpc(req: MockHTTPRequest) -> Any:
                args = list(req.json().get("args") or [])
                if req.path.startswith("/rpc/command/"):
                    ch = urllib.parse.unquote(req.path.removeprefix("/rpc/command/"))
                    if ch == "command:createTask":
                        seq[0] += 1
                        sp = args[0]
                        tid = f"mtx-{seq[0]}"
                        payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                        uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                        btih = _extract_btih_hex(uri) or ""
                        motrix_tasks[tid] = {
                            "id": tid,
                            "type": "bt" if btih else "direct",
                            "kind": "bt" if btih else "direct",
                            "infoHash": btih,
                            "saveDir": sp["saveDir"],
                            "finalName": f"item-{seq[0]}",
                            "status": "downloading",
                            "transitionPhase": "idle",
                            "totalBytes": 1000,
                            "downloadedBytes": 100,
                            "downloadSpeed": 50,
                        }
                        return {"outcome": "created", "gid": tid, "taskId": tid}
                    if ch == "command:removeTask":
                        tid = str((args[0] or {}).get("taskId") or "")
                        remove_calls.append(tid)
                        if tid not in motrix_tasks:
                            return (404, {"error": "task not found"})
                        motrix_tasks.pop(tid, None)
                        return {"ok": True}
                    return {"ok": True}
                ch = urllib.parse.unquote(req.path.removeprefix("/rpc/query/"))
                if ch == "query:listTasks":
                    return list(motrix_tasks.values())
                if ch == "query:getTaskDetail":
                    tid = str(args[0]) if args else ""
                    return motrix_tasks.get(tid)
                if ch == "query:getTaskFiles":
                    return []
                return (404, b"")

            eng_srv = MockHTTPServer({("POST", "/rpc/command/*"): _strict_remove_rpc, ("POST", "/rpc/query/*"): _strict_remove_rpc}).start()
            self.addCleanup(eng_srv.stop)

            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-bt-succ-st",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(
                    api_url=eng_srv.url,
                    operator_token_file=tok_file,
                ),
            )

            # Keep one active task so reconciliation always fetches prefetched_tasks
            mx.create_task(
                source_uri="https://downloads.example.com/keep.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            cancelled_btih = "5566" * 10
            t_bt = mx.create_task(
                source_uri=f"magnet:?xt=urn:btih:{cancelled_btih}&dn=CancelledPack",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Delete the BT task -> creates MOTRIX_BTIH_WATCH_PREFIX entry in cancelledPending
            mx.mutate_task(task_id=t_bt["id"], action="delete")

            # Case 1: BT successor appears; get_status deletes it during reconciliation and must NOT report it as orphan
            motrix_tasks["mtx-successor-1"] = {
                "id": "mtx-successor-1",
                "type": "bt",
                "kind": "bt",
                "infoHash": cancelled_btih,
                "saveDir": str(media_dir),
                "finalName": "CancelledPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 2000,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            st = mx.get_status()
            self.assertNotIn("mtx-successor-1", motrix_tasks)
            self.assertEqual(st["orphanTasks"], [])
            self.assertEqual(remove_calls.count("mtx-successor-1"), 1)

            # Case 2: Another BT successor appears; clear_orphan_tasks must NOT attempt to delete it twice
            motrix_tasks["mtx-successor-2"] = {
                "id": "mtx-successor-2",
                "type": "bt",
                "kind": "bt",
                "infoHash": cancelled_btih,
                "saveDir": str(media_dir),
                "finalName": "CancelledPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 2000,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            cleared = mx.clear_orphan_tasks(delete_temp_files=False)
            self.assertTrue(cleared["ok"])
            self.assertEqual(cleared["clearedCount"], 0)
            self.assertEqual(cleared["orphanTasks"], [])
            self.assertNotIn("mtx-successor-2", motrix_tasks)
            self.assertEqual(remove_calls.count("mtx-successor-2"), 1)


if __name__ == "__main__":
    unittest.main()
