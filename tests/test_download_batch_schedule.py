"""Download batch URI/bulk actions, torrent upload validation, and speed schedule tests."""

from __future__ import annotations

import base64
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from http import HTTPStatus
from pathlib import Path
from typing import Any
from unittest import mock

import hub.services.download_service as dl_mod
from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json
from hub.services.download_service import (
    MANAGED_CONTAINER_LABEL_KEY,
    MANAGED_PROVIDER_LABEL_KEY,
    MAX_CANCELLED_PENDING_ENTRIES,
    DownloadBackend,
    DownloadHTTPServer,
    MotrixServerRpcDriver,
    QbittorrentWebApiDriver,
    build_default_download_driver,
    run_download_cli,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)
from tests._download_fixtures import (
    DownloadTestCase,
    MotrixRpcMock,
    StubDownloadDriver,
    bootstrap_http_tokens as _bootstrap_http_tokens,
    fake_container_command as _fake_container_command,
    http_req as _http_req,
    make_valid_torrent as _make_valid_torrent,
)
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class DownloadBatchScheduleTest(DownloadTestCase):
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

    def test_torrent_upload_validation_and_drivers(self) -> None:
        torrent_a = _make_valid_torrent("debian-12.iso")
        torrent_b = _make_valid_torrent("alpine-3.20.iso")

        # 1. Verify QbittorrentWebApiDriver multipart upload to /api/v2/torrents/add
        qb_received: list[tuple[str, str, bytes]] = []

        def _qb_post(req: MockHTTPRequest) -> bytes:
            qb_received.append((req.raw_path, req.headers.get("Content-Type", ""), req.body))
            return b"Ok."

        with MockHTTPServer(fallback=_qb_post) as qb_srv:
            qb_drv = QbittorrentWebApiDriver(
                api_url=qb_srv.url,
                poll_attempts=1,
                poll_interval_sec=0.0,
            )
            info_hash, embedded = dl_mod._parse_torrent_metadata(torrent_a)
            self.assertIsNotNone(info_hash)
            self.assertEqual(embedded, "debian-12.iso")
            gid = qb_drv.add_torrent(
                torrent_a,
                "debian-12.torrent",
                Path("/tmp/dl"),
                "debian-12.iso",
                correlation_tag="xmhub-testtag",
                info_hash=info_hash,
            )
            self.assertEqual(gid, info_hash)
            self.assertEqual(len(qb_received), 1)
            path, ctype, raw = qb_received[0]
            self.assertEqual(path, "/api/v2/torrents/add")
            self.assertIn("multipart/form-data; boundary=", ctype)
            self.assertIn(b'name="torrents"; filename="debian-12.torrent"', raw)
            self.assertIn(torrent_a, raw)
            self.assertIn(b'name="tags"\r\n\r\nxmhub-testtag', raw)

        # 2. Verify MotrixServerRpcDriver base64 BT payload creation
        mx_received: list[dict[str, Any]] = []

        def _mx_post(req: MockHTTPRequest) -> dict[str, Any]:
            mx_received.append(req.json())
            return {"outcome": "created", "taskId": "mx-bt-1"}

        with MockHTTPServer(fallback=_mx_post) as mx_srv:
            mx_drv = MotrixServerRpcDriver(api_url=mx_srv.url)
            gid = mx_drv.add_torrent(torrent_b, "alpine.torrent", Path("/tmp/dl"), "alpine-3.20.iso")
            self.assertEqual(gid, "mx-bt-1")
            self.assertEqual(len(mx_received), 1)
            req_arg = mx_received[0]["args"][0]
            self.assertEqual(req_arg["type"], "bt")
            self.assertEqual(req_arg["payload"]["kind"], "torrent")
            self.assertEqual(base64.b64decode(req_arg["payload"]["torrentBase64"]), torrent_b)

        # 3. End-to-end HTTP /api/tasks/torrent validation & partial failure
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            driver = StubDownloadDriver()
            backend = self._make_backend(
                provider_id="qbittorrent",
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
                base, _, post_h = _bootstrap_http_tokens(srv.server_address[1], "qbittorrent")
                st, body = _http_req(
                    f"{base}/api/tasks/torrent",
                    post_h,
                    {
                        "savePath": "/nas/pool0/u10001/data/Downloads",
                        "torrents": [
                            {"filename": "debian-12.torrent", "contentBase64": base64.b64encode(torrent_a).decode("ascii")},
                            {"filename": "corrupt.torrent", "contentBase64": base64.b64encode(b"not-bencode").decode("ascii")},
                            {"filename": "dup-debian.torrent", "contentBase64": base64.b64encode(torrent_a).decode("ascii")},
                        ],
                    },
                )
                self.assertEqual(st, 200)
                self.assertEqual(body["createdCount"], 1)
                self.assertEqual(body["failedCount"], 2)
                self.assertEqual(body["tasks"][0]["name"], "debian-12.iso")
                self.assertEqual(body["results"][1]["errorCode"], "INVALID_TORRENT_FILE")
                self.assertEqual(body["results"][2]["errorCode"], "DUPLICATE_DOWNLOAD_TASK")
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


if __name__ == "__main__":
    unittest.main()
