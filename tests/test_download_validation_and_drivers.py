"""Downloader validation, SSRF, torrent upload, and Motrix/qBittorrent driver tests."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from shared.plugin_families.downloader.driver_protocol import build_default_download_driver
from shared.plugin_families.downloader.http_server import DownloadHTTPServer, run_download_cli
import shared.plugin_families.downloader.reconcile as dl_reconcile
from shared.plugin_families.downloader.validation import (
    _parse_torrent_metadata,
    validate_engine_image_ref,
    validate_rfc1918_bridge_cidr,
)
from shared.plugin_runtime.security_io import (
    SecurityBoundaryError,
    atomic_write_private_bytes,
    atomic_write_private_json,
)
from tests._helpers import MockHTTPRequest, MockHTTPResponse, MockHTTPServer, start_test_server
from tests.helpers.download_fixtures import (
    DownloadBackendTestCase,
    StubDownloadDriver,
    _bootstrap_http_tokens,
    _http_req,
    make_mock_engines_handler,
)
from xmhub_motrix.driver import MotrixServerRpcDriver
from xmhub_qbittorrent.driver import QbittorrentWebApiDriver


class DownloadValidationAndDriversTest(DownloadBackendTestCase):
    def test_motrix_rpc_port_and_cli_collision_guard(self) -> None:
        self.assertEqual(getattr(build_default_download_driver("motrix"), "api_url"), "http://127.0.0.1:8080")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as ctx_collide:
                run_download_cli("motrix", 18123, str(Path(tmp) / "mx.sock"), ["--host", "127.0.0.1", "--port", "8080", "--state-dir", tmp])
            self.assertIn("collides", str(ctx_collide.exception))

    def test_ssrf_guard_sandbox_confirming_progress_filters_and_safe_delete(self) -> None:
        for provider_id in ("qbittorrent", "motrix"):
            with self.subTest(provider=provider_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                pool_mount.mkdir(parents=True, exist_ok=True)
                backend = self._make_backend(provider_id=provider_id, state_dir=root / "dl-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver())
                ui_dir = root / "dl-ui"
                ui_dir.mkdir(parents=True)
                (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                srv = DownloadHTTPServer(("127.0.0.1", 0), backend=backend, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                start_test_server(srv)
                try:
                    base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1], provider_id)
                    for bad_uri in (
                        "file:///etc/shadow", "http://127.0.0.1:18119/api/catalog", "http://192.168.31.1/x",
                        "http://169.254.169.254/latest/meta-data", "http://[::ffff:127.0.0.1]:18080/a",
                        "http://[::ffff:192.168.31.1]/x", "http://[fe80::1%25eth0]/file.iso", "http://127.1/file.iso",
                        "http://2130706433/file.iso", "http://0177.0.0.1/file.iso",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&xs=http://127.0.0.1:9302/x",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&tr=udp://192.168.31.1:6969/announce",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&x.pe=127.0.0.1:6881",
                    ):
                        st, _ = _http_req(f"{base}/api/tasks", post_h, {"sourceUri": bad_uri, "savePath": "/nas/pool0/u10001/data/MediaLibrary"})
                        self.assertIn(st, (400, 403), bad_uri)
                    self.assertEqual(_http_req(f"{base}/api/tasks", post_h, {"sourceUri": "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu.iso", "savePath": "/etc"})[0], 403)

                    self.assertEqual(_http_req(f"{base}/api/limits", post_h, {"downloadLimitMib": 150, "uploadLimitMib": 35})[1]["speedLimits"], {"downloadLimitMib": 150, "uploadLimitMib": 35})
                    source_uri = "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04-arm64.iso"
                    task = _http_req(f"{base}/api/tasks", post_h, {"sourceUri": source_uri, "savePath": "/nas/pool0/u10001/data/MediaLibrary"})[1]["task"]
                    tid = task["id"]
                    self.assertEqual(task["sourceUri"], source_uri)
                    self.assertEqual((task["downloadedBytes"], task["totalBytes"], task["downloadedSizeText"]), (0, 0, "0 B"))

                    p50 = backend.report_engine_progress(task_id=tid, percent=50, size_text="12 B", expected_bytes=12)
                    self.assertEqual((p50["downloadedBytes"], p50["totalBytes"], p50["downloadedSizeText"]), (6, 12, "6 B"))
                    self.assertNotIn("%", p50["etaText"])

                    p100 = backend.report_engine_progress(task_id=tid, percent=100, size_text="12 B", expected_bytes=12)
                    self.assertEqual((p100["status"], p100["serverConfirmedCompleted"]), ("confirming", False))
                    self.assertEqual((p100["downloadedBytes"], p100["totalBytes"], p100["downloadedSizeText"]), (12, 12, "12 B"))
                    self.assertEqual(_http_req(f"{base}/api/tasks/action", post_h, {"taskId": tid, "action": "verify_complete"})[0], 409)

                    media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
                    payload_file, neighbor_file = media_host / "Ubuntu-24.04-arm64.iso", media_host / "KeepMyFamilyMovie.mkv"
                    with mock.patch.object(dl_reconcile, "_dl_log") as log:
                        gid = next(iter(backend.driver.tasks_by_gid))
                        backend.driver.completion_by_gid[gid] = {"engineCompleted": True, "totalBytes": 12, "files": []}
                        for _ in range(2):
                            view = _http_req(f"{base}/api/tasks", get_h)[1]["tasks"][0]
                            self.assertIn("引擎清单无效", view["etaText"])
                            self.assertFalse(view["serverConfirmedCompleted"])
                        del backend.driver.completion_by_gid[gid]
                        view = _http_req(f"{base}/api/tasks", get_h)[1]["tasks"][0]
                        self.assertIn("尚未找到可校验的文件", view["etaText"])
                        self.assertEqual([c.kwargs["error_code"] for c in log.call_args_list],
                                         ["ENGINE_MANIFEST_INVALID", "PAYLOAD_NOT_ON_DISK"])
                        self.assertTrue(all(c.kwargs.get("task_id") == tid for c in log.call_args_list))
                    payload_file.write_bytes(b"iso-bytes-12"); neighbor_file.write_bytes(b"precious-movie")
                    # The engine finished before the service's next verification poll.
                    task_before = next(t for t in backend._state["tasks"] if t["id"] == tid)
                    self.assertFalse(task_before["serverConfirmedCompleted"])
                    status, stale = _http_req(f"{base}/api/tasks/action", post_h, {
                        "taskId": tid, "action": "delete", "deleteWithFiles": True, "expectedCompleted": False,
                    })
                    self.assertEqual((status, stale["errorCode"]), (409, "DELETE_SCOPE_CHANGED"))
                    # Deferred cancellation handles the same late engine result without a modal.
                    with backend._lock:
                        backend._cleanup_task_files_locked(task_before, backend.driver.query_task_completion(gid))
                    self.assertEqual(payload_file.read_bytes(), b"iso-bytes-12")
                    st_v, v_doc = _http_req(f"{base}/api/tasks/action", post_h, {"taskId": tid, "action": "verify_complete"})
                    self.assertEqual((st_v, v_doc["task"]["serverConfirmedCompleted"], v_doc["task"]["status"], v_doc["task"]["category"]), (200, True, "completed", "completed"))
                    self.assertEqual((v_doc["task"]["sourceUri"], v_doc["task"]["downloadedBytes"], v_doc["task"]["totalBytes"], v_doc["task"]["downloadedSizeText"]), (source_uri, 12, 12, "12 B"))
                    self.assertEqual((v_doc["task"]["etaText"], v_doc["task"]["peersText"]), ("已完成落盘校验", ""))
                    self.assertEqual(len(_http_req(f"{base}/api/tasks?filter=completed", get_h)[1]["tasks"]), 1)
                    self.assertEqual(len(_http_req(f"{base}/api/tasks?filter=stopped", get_h)[1]["tasks"]), 0)

                    # Both stale and legacy temporary-file confirmations must preserve completed output.
                    delete_req = {"taskId": tid, "action": "delete", "deleteWithFiles": True}
                    for scope in ({}, {"expectedCompleted": False}):
                        status, error = _http_req(f"{base}/api/tasks/action", post_h, {**delete_req, **scope})
                        self.assertEqual((status, error["errorCode"]), (409, "DELETE_SCOPE_CHANGED"))
                        self.assertEqual(payload_file.read_bytes(), b"iso-bytes-12")
                    self.assertTrue(_http_req(f"{base}/api/tasks/action", post_h, {**delete_req, "expectedCompleted": True})[1]["ok"])
                    self.assertFalse(payload_file.exists())
                    self.assertTrue(neighbor_file.is_file())
                finally:
                    srv.shutdown()
                    srv.server_close()
                    backend.close()

    def test_real_motrix_and_qbittorrent_rpc_auth_correlation_and_rejection_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            big_save = pool_mount / "u10001" / "data" / "BigManifest"
            sel_save = pool_mount / "u10001" / "data" / "QbSelective"
            media_dir.mkdir(parents=True)
            (big_save / "shards").mkdir(parents=True)
            sel_save.mkdir(parents=True)

            with self.subTest("unreachable_driver_fails_closed"):
                with self.assertRaises(SecurityBoundaryError) as ctx_down:
                    self._make_backend(provider_id="motrix", state_dir=root / "u-mx", pool_mount=pool_mount, driver=MotrixServerRpcDriver(api_url="http://127.0.0.1:1", timeout_sec=0.3)).create_task(source_uri="https://mirrors.example.com/debian.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                self.assertEqual(ctx_down.exception.code, "ENGINE_UNAVAILABLE")

            motrix_calls: list[tuple[str, str, list[Any]]] = []
            motrix_tasks: dict[str, dict[str, Any]] = {}
            qb_actions: list[tuple[str, str]] = []
            mx_mode = [""]
            qb_state: dict[str, Any] = {"tags": [], "tag_to_hash": {}, "polls": 0, "delayed": False, "corrupt": False, "fail_add": "", "login_responses": [(200, b"Ok.")]}
            shard_count = 320
            qb_big = [{"index": i, "name": f"shards/part-{i:05d}.bin", "size": 1, "progress": 1.0, "priority": 1, "is_seed": True, "availability": 1.0} for i in range(shard_count)]
            mx_big = [{"path": str(big_save / f"shards/part-{i:05d}.bin"), "size": 1, "completedBytes": 1, "selected": True} for i in range(shard_count)]

            MockEnginesHandler = make_mock_engines_handler(
                qb_state=qb_state,
                qb_actions=qb_actions,
                motrix_calls=motrix_calls,
                motrix_tasks=motrix_tasks,
                mx_mode=mx_mode,
                shard_count=shard_count,
                big_save=big_save,
                sel_save=sel_save,
                qb_big=qb_big,
                mx_big=mx_big,
            )

            srv = ThreadingHTTPServer(("127.0.0.1", 0), MockEnginesHandler)
            start_test_server(srv)
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                tok_file = root / "op.tok"
                atomic_write_private_bytes(tok_file, b"mx-op-tok\n")

                with self.subTest("motrix_rpc_lifecycle_auth_and_error_modes"):
                    mx_drv = MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file)
                    mx = self._make_backend(provider_id="motrix", state_dir=root / "mx-st", pool_mount=pool_mount, driver=mx_drv)
                    t_mx = mx.create_task(source_uri="https://mirrors.example.com/debian.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    mx.mutate_task(task_id=t_mx["id"], action="pause")
                    motrix_tasks["mtx-1"].update(status="error", downloadSpeed=1024)
                    failed = mx.get_status(task_filter="stopped")["tasks"][0]
                    self.assertEqual((failed["status"], failed["category"], failed["downloadSpeedText"]), ("error", "stopped", "0 B/s"))
                    self.assertEqual((failed["errorMessage"], failed["etaText"]), ("下载引擎异常", "下载引擎异常"))
                    resumed = mx.mutate_task(task_id=t_mx["id"], action="resume")["task"]
                    self.assertEqual((resumed["status"], resumed["errorMessage"]), ("transferring", ""))
                    mx.update_speed_limits(download_limit_mib=90, upload_limit_mib=15)
                    (media_dir / "debian.iso").write_bytes(b"debian-14bytes")
                    motrix_tasks["mtx-1"].update({"status": "completed", "downloadedBytes": 14})
                    self.assertTrue(mx.mutate_task(task_id=t_mx["id"], action="verify_complete")["task"]["serverConfirmedCompleted"])
                    mx.mutate_task(task_id=t_mx["id"], action="delete")
                    self.assertEqual(next(a for _, c, a in motrix_calls if c == "command:updateSettings")[0]["speedLimit"], {"turtle": "off", "base": {"download": 90 * 1024 * 1024, "upload": 15 * 1024 * 1024}})

                    bad_tok = root / "bad.tok"; atomic_write_private_bytes(bad_tok, b"wrong")
                    with self.assertRaises(SecurityBoundaryError) as ctx_auth:
                        self._make_backend(provider_id="motrix", state_dir=root / "mx-b", pool_mount=pool_mount, driver=MotrixServerRpcDriver(api_url=base_url, operator_token_file=bad_tok)).create_task(source_uri="https://93.184.216.34/a.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertEqual(ctx_auth.exception.code, "ENGINE_RPC_ERROR")
                    for fail_m in ("invalid_source", "http_500"):
                        mx_mode[0] = fail_m
                        with self.assertRaises(SecurityBoundaryError) as ctx_f:
                            mx.create_task(source_uri="https://93.184.216.34/f.iso", save_path="/nas/pool0/u10001/data/MediaLibrary") if fail_m == "invalid_source" else mx.update_speed_limits(download_limit_mib=10, upload_limit_mib=5)
                        self.assertEqual(ctx_f.exception.code, "ENGINE_RPC_ERROR")

                with self.subTest("motrix_zero_byte_placeholder_requires_disk_entry"):
                    mx_mode[0] = ""
                    z_drv = MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file)
                    z_save = media_dir / "ZeroPack"
                    (z_save / "pkg").mkdir(parents=True)
                    with (
                        mock.patch.object(z_drv, "add_uri", return_value="mtx-z"),
                        mock.patch.object(z_drv, "_call_query", side_effect=lambda ch, _a: {"id": "mtx-z", "kind": "torrent", "status": "completed", "transitionPhase": "idle", "saveDir": str(z_save), "totalBytes": 8, "downloadedBytes": 8} if ch == "query:getTaskDetail" else [{"path": "pkg/payload.bin", "size": 8, "completedBytes": 8, "selected": True}, {"path": "pkg/EMPTY", "size": 0, "completedBytes": 0, "selected": True}]),
                    ):
                        bz = self._make_backend(provider_id="motrix", state_dir=root / "mx-z", pool_mount=pool_mount, driver=z_drv)
                        tz = bz.create_task(source_uri="magnet:?xt=urn:btih:11223344556677889900aabbccddeeff00112233&dn=Z", save_path="/nas/pool0/u10001/data/MediaLibrary/ZeroPack")
                        (z_save / "pkg" / "payload.bin").write_bytes(b"8BYTES!!")
                        with self.assertRaises(SecurityBoundaryError) as ctx_z:
                            bz.mutate_task(task_id=tz["id"], action="verify_complete")
                        self.assertEqual(ctx_z.exception.code, "PAYLOAD_NOT_ON_DISK")
                        (z_save / "pkg" / "EMPTY").write_bytes(b"")
                        self.assertTrue(bz.mutate_task(task_id=tz["id"], action="verify_complete")["task"]["serverConfirmedCompleted"])

                with self.subTest("qbittorrent_login_statuses_tag_correlation_320_selective_and_rejections"):
                    cred_f = root / "qb-creds.json"; atomic_write_private_json(cred_f, {"username": "admin", "password": "pw"})
                    qb_state["login_responses"] = [(204, b""), (200, b"Ok."), (200, b"Fails.")]
                    qb_auth_drv = QbittorrentWebApiDriver(api_url=base_url, credentials_file=cred_f)
                    qb_auth_drv._login_if_configured(); self.assertEqual(qb_auth_drv._login_gen, 1)
                    qb_auth_drv._login_if_configured(); self.assertEqual(qb_auth_drv._login_gen, 2)
                    with self.assertRaises(SecurityBoundaryError) as ctx_lg:
                        qb_auth_drv._login_if_configured()
                    self.assertEqual(ctx_lg.exception.code, "ENGINE_RPC_ERROR")

                    qb_drv = QbittorrentWebApiDriver(api_url=base_url, poll_attempts=3, poll_interval_sec=0.01)
                    qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-real", pool_mount=pool_mount, driver=qb_drv)
                    qb.create_task(source_uri="https://releases.example.com/Fedora-41.torrent", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertEqual(qb._state["tasks"][0]["engineGid"], "bbbb" * 10)

                    qb_drv.poll_attempts = 1
                    qb_state["add_result"] = (202, {
                        "success_count": 0, "failure_count": 0, "pending_count": 1, "added_torrent_ids": [],
                    })
                    t_delay = qb.create_task(source_uri="https://releases.example.com/Debian.torrent", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertTrue(qb._state["tasks"][0]["engineGid"].startswith("pending-tag:xmhub-"))
                    qb_state["delayed"] = True
                    delayed_tasks = qb.get_status()["tasks"]
                    self.assertEqual((delayed_tasks[0]["id"], delayed_tasks[0]["percent"], qb._state["tasks"][0]["engineGid"]), (t_delay["id"], 25, "cccc" * 10))
                    self.assertEqual(delayed_tasks[0]["etaText"], "")
                    qb.mutate_task(task_id=t_delay["id"], action="pause")
                    qb.mutate_task(task_id=t_delay["id"], action="resume")
                    self.assertEqual(qb_actions, [("stop", "cccc" * 10), ("start", "cccc" * 10)])

                    qb_state["add_result"] = (200, {
                        "success_count": 1, "failure_count": 0, "pending_count": 0, "added_torrent_ids": ["3200" * 10],
                    })
                    t_qbig = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{'3200' * 10}&dn=QbBig", save_path="/nas/pool0/u10001/data/BigManifest")
                    del qb_state["add_result"]
                    for i in range(shard_count):
                        (big_save / f"shards/part-{i:05d}.bin").write_bytes(b"x")
                    self.assertTrue(qb.mutate_task(task_id=t_qbig["id"], action="verify_complete")["task"]["serverConfirmedCompleted"])
                    qb_state["corrupt"] = True
                    with self.assertRaises(SecurityBoundaryError) as ctx_corrupt:
                        qb_drv.query_task_completion("3200" * 10)
                    self.assertEqual(ctx_corrupt.exception.code, "ENGINE_RPC_ERROR")
                    qb_state["corrupt"] = False

                    selective_uri = f"magnet:?xt=urn:btih:{'beef' * 10}&dn=QbSel"
                    selective_target = "/nas/pool0/u10001/data/QbSelective"
                    qb_state["selective_state"] = "missingFiles"
                    t_sel = qb.create_task(source_uri=selective_uri, save_path=selective_target)
                    failed = qb.get_status(task_filter="stopped")["tasks"][0]
                    self.assertEqual((failed["id"], failed["status"], failed["etaText"]), (t_sel["id"], "error", "文件缺失"))
                    self.assertEqual(failed["errorMessage"], "文件缺失")
                    self.assertEqual(qb.mutate_task(task_id=t_sel["id"], action="delete")["deletedTaskId"], t_sel["id"])
                    qb_state["selective_state"] = "uploading"
                    t_sel = qb.create_task(source_uri=selective_uri, save_path=selective_target)
                    (sel_save / "selected.bin").write_bytes(b"12BYTES_OK!!")
                    v_sel = qb.mutate_task(task_id=t_sel["id"], action="verify_complete")["task"]
                    self.assertEqual((v_sel["serverConfirmedCompleted"], v_sel["sizeText"]), (True, "12 B"))

                    for bad_m, exp_code in (("http400", "ENGINE_RPC_ERROR"), ("conflict", "ENGINE_RPC_ERROR"), ("fails", "ENGINE_RPC_ERROR")):
                        qb_state["fail_add"] = bad_m
                        before_cp = len(qb._state["cancelledPending"])
                        with self.assertRaises(SecurityBoundaryError) as ctx_rej:
                            qb.create_task(source_uri="https://93.184.216.34/bad.torrent", save_path="/nas/pool0/u10001/data/MediaLibrary")
                        self.assertEqual((ctx_rej.exception.code, len(qb._state["cancelledPending"])), (exp_code, before_cp))
                    qb_drv.timeout_sec = 0.2
                    qb_state["fail_add"] = "timeout"
                    with self.assertRaises(SecurityBoundaryError) as ctx_to:
                        qb.create_task(source_uri="https://93.184.216.34/ambig.torrent", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertEqual((ctx_to.exception.code, len(qb._state["cancelledPending"])), ("ENGINE_UNAVAILABLE", 1))
            finally:
                srv.shutdown(); srv.server_close()

    def test_engine_image_ref_and_rfc1918_cidr_validators(self) -> None:
        for bad_img in ("", "-bad:latest", "alpine;id", "repo/../evil:1"):
            with self.assertRaises(SecurityBoundaryError):
                validate_engine_image_ref(bad_img)
        self.assertEqual(validate_rfc1918_bridge_cidr("172.17.0.1/16"), "172.17.0.0/16")
        for bad_c in ("8.8.8.0/24", "100.64.0.0/10", "172.17.0.1/32"):
            with self.assertRaises(SecurityBoundaryError):
                validate_rfc1918_bridge_cidr(bad_c)

    def test_torrent_upload_validation_and_drivers(self) -> None:
        torrent_a = self._make_valid_torrent("debian-12.iso")
        torrent_b = self._make_valid_torrent("alpine-3.20.iso")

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
            info_hash, embedded = _parse_torrent_metadata(torrent_a)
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


if __name__ == "__main__":
    unittest.main()
