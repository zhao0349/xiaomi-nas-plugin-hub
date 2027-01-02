"""CloudSync task lifecycle, scheduler, HTTP server, CLI, throttling, and history tests."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from unittest import mock
from unittest.mock import patch

from hub.deploy import _deploy_lock
from shared.plugin_families.cloudsync import (
    backend as cs_backend,
    backend_storage as cs_storage,
    bidirectional as cs_bidir,
    files as cs_files,
    http_server as cs_http,
    io_guard as cs_io,
    ledger as cs_ledger,
    policy as cs_policy,
    transport as cs_transport,
)
from shared.plugin_families.cloudsync.backend import CloudSyncBackend
from shared.plugin_families.cloudsync.gateway import RealHttpCloudProviderGateway
from shared.plugin_families.cloudsync.http_server import CloudSyncHTTPServer, run_cloudsync_cli
from shared.plugin_families.cloudsync.io_guard import TransferIoGuard
from shared.plugin_families.cloudsync.policy import (
    CloudProviderError,
    _parse_provider_int,
    normalize_cloud_remote_path,
)
from shared.plugin_families.cloudsync.transport import (
    _HttpHttpsOnlyRedirectHandler,
    _build_oss_v1_url_and_headers,
    _build_transfer_opener,
    _map_storage_http_error,
    _stream_download_with_range_and_verify,
    _urlopen_transfer,
    _validate_provider_transfer_url,
)
from shared.plugin_runtime.errors import SecurityBoundaryError
from shared.plugin_runtime.private_io import atomic_write_private_bytes
from tests._helpers import start_test_server
from tests.helpers.cloudsync_fixtures import (
    AliyunDriveOpenTransferAdapter,
    MemTransferIoGuard,
    Open115TransferAdapter,
    StubCloudGateway,
    _NO_PROXY_OPEN,
    _connect_stub,
    _http_client,
    _run_capture,
    _send_json_resp,
    _wait_until,
    make_real_gateway,
    validate_115_api_envelope,
    validate_alipan_api_payload,
)


class CloudSyncTaskLifecycleTest(unittest.TestCase):
    def test_normalize_cloud_remote_path_spaces_and_whitespace_rejection(self) -> None:
        self.assertEqual((normalize_cloud_remote_path("/Photos "), normalize_cloud_remote_path("/ Photos/Sub ")), ("/Photos ", "/ Photos/Sub "))
        with self.assertRaises(SecurityBoundaryError) as ctx_ws:
            normalize_cloud_remote_path("/   ")
        self.assertEqual(ctx_ws.exception.code, "INVALID_CLOUD_PATH")


    def test_pool_staging_coalesced_progress_and_wipe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            flash_st = root / "data-emmc" / "115-state"
            stub_gateway = StubCloudGateway()
            bm = CloudSyncBackend(provider_id="115sync", state_dir=flash_st, pool_mount=pool_mount, owner_id="u10001", gateway=stub_gateway, start_workers=False)
            try:
                ep = _connect_stub(bm, stub_gateway, account_id="uid-100")["sessionEpoch"]
                tm = bm.create_task(name="PoolStage", direction="download", nas_path="/nas/pool0/u10001/data/MediaLibrary", cloud_path="/Archive", schedule="manual")
                part_p = bm.create_tracked_partial_artifact(task_id=tm["id"], filename="large.iso", content=b"partial-iso-payload", in_nas_dir=False)
                self.assertTrue(str(part_p.resolve()).startswith(str((pool_mount / ".xiaomi-plugin-hub-staging" / "u10001").resolve())))
                self.assertEqual(list(flash_st.rglob("*.part")), [])

                p_cnt = [0]
                orig_pm = bm._persist_locked
                with mock.patch.object(bm, "_persist_locked", side_effect=lambda: (p_cnt.__setitem__(0, p_cnt[0] + 1), orig_pm())[1]):
                    for step in range(1, 81):
                        self.assertTrue(bm.update_worker_progress(worker_epoch=ep, account_id="uid-100", task_id=tm["id"], percent=min(95, step), offset_bytes=step * 65536))
                self.assertEqual(bm.get_status()["tasks"][0]["checkpointOffsetBytes"], 80 * 65536)
                self.assertLessEqual(p_cnt[0], 2)
                out_w = bm.logout_active_account(wipe_local_data=True, expected_account_id="uid-100", expected_session_epoch=ep)
                self.assertEqual((out_w["reconciliationStatus"], part_p.exists()), ("confirmed_logged_out", False))
            finally:
                bm.close()


    def test_restart_recovers_zombie_transfers_and_ticks_scheduler(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            for d in ("Photos", "Docs", "Downloads"):
                (data_root / d).mkdir(parents=True)
            (data_root / "Photos" / "keep.jpg").write_bytes(b"img-1")
            now_s = [1_795_100_000.0]
            res_offs: list[int] = []

            class RecGw(StubCloudGateway):
                def execute_resumable_sync(self, **kw: Any) -> dict[str, Any]:
                    res_offs.append(kw["resume_offset_bytes"])
                    kw["progress_callback"](100, kw["resume_offset_bytes"] + 4096, True)
                    return {"completed": True, "transferredBytes": kw["resume_offset_bytes"] + 4096}

            gw1 = StubCloudGateway()
            st_rec = root / "rec-st"
            b1 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=gw1, wall_clock=lambda: now_s[0], start_workers=False)
            try:
                _connect_stub(b1, gw1, account_id="a-rec")
                t_inf = b1.create_task(name="Inf", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/P", schedule="15m")
                t_cnf = b1.create_task(name="Cnf", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/D", schedule="manual")
                t_up = b1.create_task(name="UP", direction="upload", nas_path="/nas/pool0/u10001/data/Downloads", cloud_path="/DL", schedule="1h")
                b1.mutate_task(task_id=t_up["id"], action="pause")
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_inf["id"], percent=45, offset_bytes=65536)
                b1.update_worker_progress(worker_epoch=b1.current_epoch(), account_id="a-rec", task_id=t_cnf["id"], percent=100, offset_bytes=131072, remote_confirmed=False)
            finally:
                b1.close()

            b2 = CloudSyncBackend(provider_id="115sync", state_dir=st_rec, pool_mount=pool_mount, owner_id="u10001", gateway=RecGw(), wall_clock=lambda: now_s[0], start_workers=True, scheduler_poll_sec=0.05)
            try:
                boot_m = {t["id"]: t for t in b2.get_status()["tasks"]}
                self.assertEqual((boot_m[t_inf["id"]]["status"], boot_m[t_inf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["status"], boot_m[t_cnf["id"]]["checkpointOffsetBytes"], boot_m[t_cnf["id"]]["serverConfirmedCompleted"]), ("paused", 65536, "paused", 131072, False))
                now_s[0] += 905.0
                self.assertTrue(_wait_until(lambda: {t["id"]: t for t in b2.get_status()["tasks"]}[t_inf["id"]]["serverConfirmedCompleted"], 3.0))
                self.assertEqual((res_offs, {t["id"]: t for t in b2.get_status()["tasks"]}[t_up["id"]]["status"]), ([65536], "paused"))
            finally:
                b2.close()


    def test_source_missing_task_io_busy_and_offline_pool_cleanup_deferral(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Docs").mkdir(parents=True)
            mounted = [True]
            gw_real = make_real_gateway(timeout_sec=2.0)
            bo = CloudSyncBackend(provider_id="115sync", state_dir=root / "off-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_real, require_pool_ready=True, require_pool_mount=True, mount_checker=lambda _p: mounted[0], start_workers=False)
            try:
                with mock.patch.object(gw_real, "verify_and_start_device_auth", return_value={"qrCodeToken": "qo", "qrUrl": "https://115.example/qo", "expiresInSec": 180}), mock.patch.object(gw_real, "poll_device_auth", return_value={"status": "authorized", "accountId": "a-off", "accountName": "Off", "accessToken": "to"}):
                    bo.verify_and_save_app_id("115-open-884210"); bo.poll_qr_session()
                with self.assertRaises(SecurityBoundaryError) as ctx_miss:
                    bo.create_task(name="Typo", direction="upload", nas_path="/nas/pool0/u10001/data/Typo", cloud_path="/T", schedule="1h")
                self.assertEqual((ctx_miss.exception.code, (data_root / "Typo").exists()), ("SOURCE_DIR_MISSING", False))

                with mock.patch.object(bo.sandbox, "data_owner_ids", return_value=(10001, 10001)), mock.patch.object(bo, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        bo.create_task(name="FailDir", direction="download", nas_path="/nas/pool0/u10001/data/RollbackD/Sub", cloud_path="/RD", schedule="manual")
                self.assertFalse((data_root / "RollbackD").exists())

                td_off = bo.create_task(name="OffPart", direction="download", nas_path="/nas/pool0/u10001/data/Docs", cloud_path="/OffD", schedule="manual")
                p_off = bo.create_tracked_partial_artifact(task_id=td_off["id"], filename="arc.zip", content=b"123", in_nas_dir=True)
                with mock.patch.object(bo, "_wait_for_task_io_quiescence_locked", return_value=False):
                    with self.assertRaises(SecurityBoundaryError) as ctx_busy:
                        bo.mutate_task(task_id=td_off["id"], action="delete")
                    self.assertEqual((ctx_busy.exception.code, ctx_busy.exception.status), ("TASK_IO_BUSY", 409))

                mounted[0] = False
                self.assertEqual(bo.logout_active_account(wipe_local_data=True)["logoutFailure"], "cleanup_incomplete")
                self.assertTrue(p_off.exists())
                mounted[0] = True
                self.assertTrue(bo.logout_active_account(wipe_local_data=True)["ok"])
                self.assertFalse(p_off.exists())
            finally:
                bo.close()


    def test_vanishing_source_persist_rollbacks_and_qr_switch_enospc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "SyncC").mkdir(parents=True)
            gw_v = StubCloudGateway()
            bv = CloudSyncBackend(provider_id="115sync", state_dir=root / "van-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw_v, start_workers=False, scheduler_poll_sec=60.0)
            try:
                _connect_stub(bv, gw_v, account_id="a-van")
                t_v = bv.create_task(name="Van", direction="upload", nas_path="/nas/pool0/u10001/data/Photos", cloud_path="/Van", schedule="6h")
                t_c = bv.create_task(name="Sib", direction="download", nas_path="/nas/pool0/u10001/data/SyncC", cloud_path="/Sib", schedule="manual")

                with self.subTest("vanishing_source_dir_pauses_task_without_recreating_dir"):
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    job_v = bv._job_queue.pop(0)
                    moved = data_root / "PhotosMoved"
                    (data_root / "Photos").rename(moved)
                    bv._execute_transfer_job(*job_v)
                    self.assertEqual(next(t for t in bv.get_status()["tasks"] if t["id"] == t_v["id"])["status"], "paused")
                    self.assertFalse((data_root / "Photos").exists())
                    moved.rename(data_root / "Photos")

                with self.subTest("run_now_and_delete_persist_rollbacks_preserve_sibling_queue"):
                    with mock.patch.object(bv, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="run_now")
                        self.assertEqual(bv._job_queue, [])
                    bv.mutate_task(task_id=t_v["id"], action="run_now")
                    bv.mutate_task(task_id=t_c["id"], action="run_now")
                    with mock.patch.object(bv, "_wait_for_task_io_quiescence_locked", side_effect=lambda *_a, **_k: bv._job_queue.__setitem__(slice(None), [j for j in bv._job_queue if j[2] != t_c["id"]]) or True), mock.patch.object(bv, "_persist_locked", side_effect=OSError("full")):
                        with self.assertRaises(OSError):
                            bv.mutate_task(task_id=t_v["id"], action="delete")
                    with bv._lock:
                        self.assertTrue(any(j[2] == t_v["id"] for j in bv._job_queue))
                        self.assertFalse(any(j[2] == t_c["id"] for j in bv._job_queue))

                with self.subTest("qr_switch_enospc_rolls_back_active_account"):
                    bv.start_qr_session()
                    gw_v.next_poll_result = {"status": "authorized", "accountId": "a-new-fail", "accountName": "B", "accessToken": "tb"}
                    orig_wd = bv._account_work_dir
                    with mock.patch.object(bv, "_account_work_dir", side_effect=lambda aid: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")) if aid == "a-new-fail" else orig_wd(aid)):
                        with self.assertRaises(OSError):
                            bv.poll_qr_session()
                    self.assertEqual(bv._state["activeAccountId"], "a-van")
                    self.assertFalse((root / "van-st" / "accounts" / bv._account_storage_slug("a-new-fail")).exists())
            finally:
                bv.close()


    def test_http_server_health_sandbox_and_boundary_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)
            (data_root / " Photos").mkdir()
            ui_dir = root / "cs-ui"; ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")

            gw = StubCloudGateway()
            b = CloudSyncBackend(provider_id="115sync", state_dir=root / "http-st", pool_mount=pool_mount, owner_id="u10001", gateway=gw, start_workers=False)
            srv = CloudSyncHTTPServer(("127.0.0.1", 0), backend=b, ui_dir=ui_dir, user_id="u10001", dev=False, trusted_proxy=True, proxy_token="cs-proxy-tok")
            start_test_server(srv)
            try:
                _base, hdrs, post = _http_client(srv)
                _connect_stub(b, gw)

                with self.subTest("sandbox_guards_and_leading_space_task"):
                    t_lead = b.create_task(name="Lead", direction="upload", nas_path="/nas/pool0/u10001/data/ Photos", cloud_path="/Lead", schedule="manual")
                    self.assertEqual(t_lead["nasPath"], "/nas/pool0/u10001/data/ Photos")
                    st_sys, d_sys = post("/api/tasks", {"name": "Sys", "direction": "download", "nasPath": "/etc/passwd", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    st_esc, d_esc = post("/api/tasks", {"name": "Esc", "direction": "download", "nasPath": "/nas/pool0/u10002/data/Other", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_sys, d_sys["errorCode"], st_esc, d_esc["errorCode"]), (403, "SYSTEM_PARTITION_DENIED", 403, "CROSS_OWNER_POOL_DENIED"))

                with self.subTest("invalid_field_type_and_content_length"):
                    self.assertEqual(post("/api/appid/verify", {"appId": 999})[1]["errorCode"], "INVALID_FIELD_TYPE")
                    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
                    try:
                        conn.putrequest("POST", "/plugin/u10001/115sync/api/auth/logout", skip_host=True, skip_accept_encoding=True)
                        conn.putheader("Host", f"127.0.0.1:{srv.server_address[1]}")
                        for hk, hv in hdrs.items():
                            conn.putheader(hk, hv)
                        conn.putheader("Content-Length", "bad-int")
                        conn.endheaders()
                        rr = conn.getresponse()
                        self.assertEqual((rr.status, json.loads(rr.read().decode("utf-8"))["errorCode"]), (400, "INVALID_CONTENT_LENGTH"))
                    finally:
                        conn.close()

                with self.subTest("mkdir_cross_platform_guards_and_health_probe"):
                    st_mk, d_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "My Sub"})
                    self.assertEqual((st_mk, d_mk["path"]), (200, "/nas/pool0/u10001/data/ Photos/My Sub"))
                    self.assertIn("/nas/pool0/u10001/data/ Photos/My Sub", d_mk["directories"])
                    for bad_name in (" Sub", "NUL", "a:b", ".hidden"):
                        st_bad_mk, d_bad_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": bad_name})
                        self.assertEqual((st_bad_mk, d_bad_mk["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    st_case_mk, d_case_mk = post("/api/directories/mkdir", {"parentPath": "/nas/pool0/u10001/data/ Photos", "name": "my sub"})
                    self.assertEqual((st_case_mk, d_case_mk["errorCode"]), (409, "SUBFOLDER_CASE_CONFLICT"))
                    st_bad_dl, d_bad_dl = post("/api/tasks", {"name": "NulTask", "direction": "download", "nasPath": "/nas/pool0/u10001/data/NUL", "cloudPath": "/E", "schedule": "manual", "expectedAccountId": "acct-1", "expectedSessionEpoch": b.get_status()["sessionEpoch"]})
                    self.assertEqual((st_bad_dl, d_bad_dl["errorCode"]), (400, "INVALID_SUBFOLDER_NAME"))
                    gw.health_error = "network_error"
                    st_h, d_h = post("/api/auth/health-check", {})
                    self.assertEqual((st_h, d_h["phase"], d_h["exceptionType"]), (200, "exception", "network_unreachable"))
            finally:
                srv.shutdown()
                srv.server_close()
                b.close()


    def test_run_cloudsync_cli_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            captured_ui: list[Path] = []

            class StopSrv:
                def __init__(self, *_a: Any, **kw: Any) -> None:
                    captured_ui.append(Path(kw["ui_dir"]))
                def serve_forever(self) -> None:
                    return
                def server_close(self) -> None:
                    return

            with mock.patch.dict("os.environ", {"PORT": "  ", "STATIC_DIR": "", "NAS_USER_ID": "10001"}, clear=False), mock.patch("shared.plugin_families.cloudsync.http_server.CloudSyncHTTPServer", StopSrv):
                rc = run_cloudsync_cli(provider_id="115sync", default_port=18121, default_socket=str(root / "115.sock"), argv=["--dev", "--state-dir", str(root / "cli-st"), "--pool-mount", str(pool_mount)])
            self.assertEqual((rc, captured_ui[0].as_posix()), (0, "/data/plugin/115-sync/current/ui"))


    def test_existing_task_migration_and_in_place_update_with_checkpoint_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            (data_root / "Photos").mkdir(parents=True)
            (data_root / "Docs").mkdir(parents=True)
            state_dir = root / "state"
            state_dir.mkdir(parents=True)

            # Seed legacy state.json without filters, rate limits, or conflictPolicy.
            legacy_state = {
                "schemaVersion": 1,
                "savedAppId": "legacy-app-1",
                "sessionEpoch": 3,
                "phase": "connected",
                "activeAccountId": "acct-mig",
                "accounts": {
                    "acct-mig": {
                        "accountId": "acct-mig",
                        "accountName": "LegacyUser",
                        "quotaUsedText": "1 GB",
                        "quotaTotalText": "10 GB",
                        "completedPaths": [],
                        "tasks": [
                            {
                                "id": "115sync-task-legacy1",
                                "accountId": "acct-mig",
                                "name": "Legacy Photos",
                                "direction": "download",
                                "nasPath": "/nas/pool0/u10001/data/Photos",
                                "cloudPath": "/Photos",
                                "schedule": "6h",
                                "percent": 42,
                                "offsetBytes": 8192,
                                "serverConfirmedCompleted": False,
                                "status": "paused",
                                "lastRunText": "已暂停",
                            }
                        ],
                    }
                },
            }
            atomic_write_private_bytes(
                state_dir / "cloudsync-state.json",
                (json.dumps(legacy_state) + "\n").encode("utf-8"),
                mode=0o600,
            )

            gw = StubCloudGateway()
            ui_dir = root / "ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text(
                "<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>",
                encoding="utf-8",
            )
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            srv = CloudSyncHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                dev=False,
                trusted_proxy=True,
                proxy_token="cs-proxy-tok",
            )
            start_test_server(srv)
            try:
                _base, _hdrs, post = _http_client(srv)
                # 1. Verify legacy migration defaults & preserved direction
                st = backend.get_status()
                task = st["tasks"][0]
                self.assertEqual(task["direction"], "download")
                self.assertEqual(
                    task["filters"],
                    {"excludeGlobs": [], "excludeExtensions": [], "maxFileSizeBytes": 0},
                )
                self.assertEqual(task["uploadLimitKbps"], 0)
                self.assertEqual(task["downloadLimitKbps"], 0)
                self.assertEqual(task["conflictPolicy"], "conflict_copy")

                # Seed a dummy checkpoint ledger & baseline to test preserve vs reset
                p_dir = state_dir / "accounts" / backend._account_storage_slug("acct-mig") / "partials"
                p_dir.mkdir(parents=True, exist_ok=True)
                ledger_file = p_dir / "115sync-task-legacy1-__transfer_ledger__.upload-session.json"
                ledger_file.write_text('{"completedFiles":{}}', encoding="utf-8")
                baseline_file = backend._task_baseline_path("acct-mig", "115sync-task-legacy1")
                baseline_file.parent.mkdir(parents=True, exist_ok=True)
                baseline_file.write_text('{"schemaVersion":1,"files":{}}', encoding="utf-8")

                # 2. Validation guards on POST /api/tasks/update
                code, err = post(
                    "/api/tasks/update",
                    {"taskId": "115sync-task-legacy1", "name": "Bad"},
                )
                self.assertEqual(code, 400)
                self.assertEqual(err["errorCode"], "MISSING_EXPECTED_ACCOUNT")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadAcct",
                        "expectedAccountId": "wrong-acct",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_CHANGED")

                code, err = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "BadEpoch",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 99,
                    },
                )
                self.assertEqual(code, 409)
                self.assertEqual(err["errorCode"], "ACCOUNT_SESSION_CHANGED")

                # 3. Non-structural update preserves checkpoint, percent, ledger & baseline
                code, resp = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "name": "Legacy Photos Updated",
                        "schedule": "1h",
                        "filters": {
                            "excludeGlobs": ["*.tmp", "@eaDir/**"],
                            "excludeExtensions": ["log", ".PART"],
                            "maxFileSizeBytes": 10485760,
                        },
                        "uploadLimitKbps": 512,
                        "downloadLimitKbps": 1024,
                        "conflictPolicy": "prefer_local",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp["task"]["name"], "Legacy Photos Updated")
                self.assertEqual(resp["task"]["percent"], 42)
                self.assertEqual(resp["task"]["filters"]["excludeExtensions"], [".log", ".part"])
                self.assertEqual(resp["task"]["uploadLimitKbps"], 512)
                self.assertEqual(resp["task"]["downloadLimitKbps"], 1024)
                self.assertEqual(resp["task"]["conflictPolicy"], "prefer_local")
                self.assertTrue(ledger_file.exists())
                self.assertTrue(baseline_file.exists())

                # 4. Structural update (direction -> bidirectional) resets checkpoints & ledgers
                code, resp2 = post(
                    "/api/tasks/update",
                    {
                        "taskId": "115sync-task-legacy1",
                        "direction": "bidirectional",
                        "expectedAccountId": "acct-mig",
                        "expectedSessionEpoch": 3,
                    },
                )
                self.assertEqual(code, 200)
                self.assertEqual(resp2["task"]["direction"], "bidirectional")
                self.assertEqual(resp2["task"]["percent"], 0)
                self.assertFalse(ledger_file.exists())
                self.assertFalse(baseline_file.exists())
            finally:
                srv.shutdown()
                srv.server_close()
                backend.close()

            # 5. Restart persistence check
            backend2 = CloudSyncBackend(
                provider_id="115sync",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
            )
            try:
                t2 = backend2.get_status()["tasks"][0]
                self.assertEqual(t2["name"], "Legacy Photos Updated")
                self.assertEqual(t2["direction"], "bidirectional")
                self.assertEqual(t2["uploadLimitKbps"], 512)
                self.assertEqual(t2["downloadLimitKbps"], 1024)
                self.assertEqual(t2["conflictPolicy"], "prefer_local")
                self.assertEqual(t2["filters"]["excludeGlobs"], ["*.tmp", "@eaDir/**"])
            finally:
                backend2.close()


    def test_bandwidth_throttling_paces_transfers_without_blocking_abort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = os.urandom(64 * 1024)  # 64 KiB
            src = root / "src.bin"
            src.write_bytes(payload)

            # 1. Upload slice reader pacing at 128 KB/s (~0.5s for 64 KiB)
            guard_up = TransferIoGuard(upload_limit_kbps=128)
            reader = cs_files._BoundedFileSliceReader(src, 0, len(payload), guard=guard_up)
            t0 = time.monotonic()
            chunks: list[bytes] = []
            try:
                while True:
                    c = reader.read(32768)
                    if not c:
                        break
                    chunks.append(c)
            finally:
                reader.close()
            elapsed_up = time.monotonic() - t0
            self.assertEqual(b"".join(chunks), payload)
            self.assertGreaterEqual(elapsed_up, 0.30)

            # 2. Abort responsiveness during extreme throttle (1 KB/s)
            live_flag = [True]

            class _AbortableGuard(TransferIoGuard):
                def is_live(self) -> bool:
                    return live_flag[0]

            guard_abort = _AbortableGuard(upload_limit_kbps=1)
            reader2 = cs_files._BoundedFileSliceReader(src, 0, len(payload), guard=guard_abort)

            def _cancel_soon() -> None:
                time.sleep(0.08)
                live_flag[0] = False

            th = threading.Thread(target=_cancel_soon, daemon=True)
            th.start()
            t1 = time.monotonic()
            try:
                with self.assertRaises(cs_policy._TransferJobAborted):
                    while reader2.read(16384):
                        pass
            finally:
                reader2.close()
                th.join(timeout=2.0)
            self.assertLess(time.monotonic() - t1, 0.6)

            # 3. Download streaming pacing at 128 KB/s
            class _DlHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None:
                    return

                def do_GET(self) -> None:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _DlHandler)
            start_test_server(srv)
            try:
                dl_url = f"http://127.0.0.1:{srv.server_address[1]}/file.bin"
                dest_dir = root / "dl_dest"
                dest_dir.mkdir()
                dest_file = dest_dir / "file.bin"
                part_path = root / "dl.part"
                guard_dl = TransferIoGuard(download_limit_kbps=128)
                t2 = time.monotonic()
                dl_res = _stream_download_with_range_and_verify(
                    dl_url=dl_url,
                    dl_headers={},
                    save_root=dest_dir,
                    rel_posix="file.bin",
                    dest_file=dest_file,
                    part_path=part_path,
                    expected_size=len(payload),
                    expected_sha1_lower=hashlib.sha1(payload).hexdigest().lower(),
                    local_start=0,
                    global_cursor=0,
                    total_bytes=len(payload),
                    timeout_sec=5.0,
                    progress_callback=lambda *_a: True,
                    map_http_error=RealHttpCloudProviderGateway._map_http_error,
                    io_guard=guard_dl,
                    allowed_origins=frozenset({("http", "127.0.0.1", srv.server_address[1])}),
                )
                elapsed_dl = time.monotonic() - t2
                self.assertIsNone(dl_res)
                self.assertEqual(dest_file.read_bytes(), payload)
                self.assertGreaterEqual(elapsed_dl, 0.30)
            finally:
                srv.shutdown()
                srv.server_close()


    def test_batched_history_writes_avoid_per_file_full_rewrite(self) -> None:
        """Appending 2000 excluded file history events must batch disk writes instead of rewriting JSON 2000 times."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            src_dir = pool_mount / "u10001" / "data" / "ManyExcluded"
            src_dir.mkdir(parents=True)
            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
                require_pool_ready=False,
                require_pool_mount=False,
            )
            try:
                _connect_stub(backend, gw, account_id="acct-batch", account_name="BatchUser", access_token="tok-b")
                task = backend.create_task(
                    name="BatchHistory",
                    direction="upload",
                    nas_path="/nas/pool0/u10001/data/ManyExcluded",
                    cloud_path="/ManyExcluded",
                    schedule="manual",
                )
                acct_id = "acct-batch"
                h_path = backend._task_history_path(acct_id, task["id"])

                orig_write = cs_policy._write_bounded_private_json
                write_calls = [0]
                written_bytes = [0]

                def _counting_write(path: Path, data: Any, *, max_bytes: int) -> None:
                    if path == h_path:
                        write_calls[0] += 1
                        written_bytes[0] += len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                    orig_write(path, data, max_bytes=max_bytes)

                with mock.patch.object(cs_storage, "_write_bounded_private_json", side_effect=_counting_write):
                    for idx in range(2000):
                        backend._append_task_history(
                            acct_id,
                            task["id"],
                            path=f"skip/excluded-{idx:04d}.tmp",
                            direction="upload",
                            status="skipped",
                            bytes_count=64,
                            reason="命中排除扩展名 (.tmp)",
                        )
                    hist = backend.get_task_history(task_id=task["id"], page=1, page_size=20)

                self.assertLessEqual(write_calls[0], 5, f"expected batched writes <= 5, got {write_calls[0]}")
                self.assertLess(written_bytes[0], 2 * 1024 * 1024)
                self.assertEqual(hist["total"], cs_policy.MAX_TRANSFER_HISTORY_ENTRIES)
                self.assertEqual(hist["totalPages"], cs_policy.MAX_TRANSFER_HISTORY_ENTRIES // 20)
                self.assertTrue(hist["hasMore"])
                self.assertEqual(hist["entries"][0]["path"], "skip/excluded-1999.tmp")
            finally:
                backend.close()


    def test_update_task_nas_root_change_cleans_old_managed_partials_only(self) -> None:
        """Changing NAS root in update_task must clean managed partial artifacts in old dir without touching user files."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            old_dir = pool_mount / "u10001" / "data" / "OldRoot"
            new_dir = pool_mount / "u10001" / "data" / "NewRoot"
            old_dir.mkdir(parents=True)
            new_dir.mkdir(parents=True)
            user_file = old_dir / "ordinary-user-photo.jpg"
            user_file.write_bytes(b"KEEP-USER-DATA")

            gw = StubCloudGateway()
            backend = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                gateway=gw,
                start_workers=False,
                require_pool_ready=False,
                require_pool_mount=False,
            )
            try:
                _connect_stub(backend, gw, account_id="acct-root", account_name="RootUser", access_token="tok-r")
                task = backend.create_task(
                    name="DownloadRoot",
                    direction="download",
                    nas_path="/nas/pool0/u10001/data/OldRoot",
                    cloud_path="/Movies",
                    schedule="manual",
                )
                managed_partial = backend.create_tracked_partial_artifact(
                    task_id=task["id"],
                    filename="movie.mkv.part",
                    content=b"PARTIAL-CHUNK-DATA",
                    in_nas_dir=True,
                )
                self.assertTrue(managed_partial.is_file())
                self.assertEqual(managed_partial.parent, old_dir)

                updated = backend.update_task(
                    task_id=task["id"],
                    nas_path="/nas/pool0/u10001/data/NewRoot",
                    expected_account_id="acct-root",
                    expected_session_epoch=backend.current_epoch(),
                    require_expected_identity=True,
                )["task"]
                self.assertEqual(updated["nasPath"], "/nas/pool0/u10001/data/NewRoot")
                self.assertFalse(managed_partial.exists(), "managed partial in old NAS dir should be cleaned up")
                self.assertTrue(user_file.is_file(), "ordinary user file in old NAS dir must remain intact")
                self.assertEqual(user_file.read_bytes(), b"KEEP-USER-DATA")
            finally:
                backend.close()


if __name__ == "__main__":
    unittest.main()
