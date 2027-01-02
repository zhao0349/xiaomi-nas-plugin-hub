"""Download backend security, sandbox, RPC auth, verify guard, and pool tests."""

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


class DownloadBackendSecurityTest(DownloadTestCase):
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
                    with mock.patch.object(dl_mod, "_dl_log") as log:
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

            class MockEnginesHandler(BaseHTTPRequestHandler):
                def log_message(self, *_a: Any) -> None: return
                def _send(self, code: int, raw: bytes, ctype: str = "application/json", extra_hdrs: dict[str, str] | None = None) -> None:
                    self.send_response(code)
                    if ctype:
                        self.send_header("Content-Type", ctype)
                    for k, v in (extra_hdrs or {}).items():
                        self.send_header(k, v)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    if raw:
                        self.wfile.write(raw)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        qb_state["polls"] += 1
                        tag_q = (qs.get("tag") or [""])[0]
                        h_q = (qs.get("hashes") or [""])[0]
                        if tag_q and tag_q in qb_state["tag_to_hash"]:
                            rows = [{"hash": qb_state["tag_to_hash"][tag_q], "tags": tag_q}]
                        elif h_q:
                            rows = []
                            for h_part in h_q.split("|"):
                                if h_part == "3200" * 10:
                                    rows.append({"hash": h_part, "progress": 1.0, "amount_left": 0, "size": shard_count, "save_path": str(big_save), "state": "uploading"})
                                elif h_part == "beef" * 10:
                                    rows.append({"hash": h_part, "progress": 1.0, "amount_left": 0, "size": 12, "total_size": 1012, "save_path": str(sel_save), "state": qb_state["selective_state"]})
                                elif h_part == "cccc" * 10:
                                    rows.append({"hash": h_part, "name": "Delayed.iso", "tags": qb_state["tags"][-1] if qb_state["tags"] else "", "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"})
                                elif h_part == "bbbb" * 10:
                                    rows.append({"hash": h_part, "name": "Fedora.torrent", "tags": qb_state["tags"][0] if qb_state["tags"] else "", "progress": 0.5, "size": 1000, "amount_left": 500, "state": "downloading"})
                            if not rows and "|" not in h_q:
                                rows = (
                                    [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                                    if qb_state["polls"] == 1
                                    else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}, {"hash": "bbbb" * 10, "name": "Fedora.torrent", "tags": qb_state["tags"][0]}]
                                )
                        elif len(qb_state["tags"]) >= 2 and tag_q == qb_state["tags"][1]:
                            rows = (
                                [{"hash": "cccc" * 10, "name": "Delayed.iso", "tags": tag_q, "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"}]
                                if qb_state["delayed"]
                                else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                            )
                        elif qb_state["delayed"] and not h_q:
                            rows = [{"hash": "cccc" * 10, "name": "Delayed.iso", "tags": qb_state["tags"][-1], "progress": 0.25, "size": 1000, "amount_left": 750, "state": "downloading"}]
                        else:
                            rows = (
                                [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}]
                                if qb_state["polls"] == 1
                                else [{"hash": "aaaa" * 10, "name": "Foreign.iso", "tags": "ext"}, {"hash": "bbbb" * 10, "name": "Fedora.torrent", "tags": qb_state["tags"][0]}]
                            )
                        return self._send(200, json.dumps(rows).encode("utf-8"))
                    if parsed.path == "/api/v2/torrents/files":
                        h = (qs.get("hash") or [""])[0]
                        if qb_state["corrupt"]:
                            return self._send(200, b'[{"name":"bad"')
                        if h == "3200" * 10:
                            return self._send(200, json.dumps(qb_big).encode("utf-8"))
                        if h == "beef" * 10:
                            return self._send(200, json.dumps([{"name": "selected.bin", "size": 12, "progress": 1.0, "priority": 1}, {"name": "unselected.bin", "size": 1000, "progress": 0.0, "priority": 0}]).encode("utf-8"))
                        return self._send(200, json.dumps([{"name": "Delayed.iso", "size": 1000, "progress": 0.25}]).encode("utf-8"))
                    self._send(404, b"")

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    if raw_p.startswith("/api/v2/"):
                        if raw_p == "/api/v2/auth/login":
                            st, body = qb_state["login_responses"].pop(0) if qb_state["login_responses"] else (200, b"Ok.")
                            hdr = {"Set-Cookie": "SID=sid-ok; Path=/"} if (st == 204 or body == b"Ok.") else {}
                            return self._send(st, body, "text/plain", hdr)
                        if raw_p == "/api/v2/torrents/add":
                            form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
                            qb_state["tags"].append((form.get("tags") or [""])[0])
                            if qb_state["fail_add"] == "http400":
                                return self._send(400, b"", "text/plain")
                            if qb_state["fail_add"] == "conflict":
                                return self._send(409, b"", "text/plain")
                            if qb_state["fail_add"] == "fails":
                                return self._send(200, b"Fails.", "text/plain")
                            if qb_state["fail_add"] == "timeout":
                                time.sleep(0.45); return
                            if "add_result" in qb_state:
                                status, result = qb_state["add_result"]
                                return self._send(status, json.dumps(result).encode("utf-8"))
                            return self._send(200, b"Ok.", "text/plain")
                        if raw_p in ("/api/v2/torrents/stop", "/api/v2/torrents/start"):
                            form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
                            qb_actions.append((raw_p.rsplit("/", 1)[1], form["hashes"][0]))
                        return self._send(200, b"Ok.", "text/plain")
                    if self.headers.get("Authorization") != "Bearer mx-op-tok":
                        return self._send(401, json.dumps({"error": "unauthorized"}).encode("utf-8"))
                    req_obj = json.loads(raw_body.decode("utf-8"))
                    args = list(req_obj.get("args") or [])
                    if raw_p.startswith("/rpc/command/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                        motrix_calls.append(("command", ch, args))
                        if mx_mode[0] == "http_500":
                            return self._send(500, b'{"error":"down"}')
                        if ch == "command:createTask":
                            if mx_mode[0] == "invalid_source":
                                return self._send(200, b'{"outcome":"invalid-source","failure":{"code":"unsupportedScheme"}}')
                            sp = args[0]
                            tid = f"mtx-{len(motrix_tasks) + 1}"
                            fname = sp.get("filename") or sp.get("displayName") or "dl.bin"
                            motrix_tasks[tid] = {"id": tid, "engineTaskId": f"gid-{tid}", "name": fname, "finalName": fname, "saveDir": sp["saveDir"], "status": "downloading", "transitionPhase": "idle", "totalBytes": 14, "downloadedBytes": 0}
                            return self._send(200, json.dumps({"outcome": "created", "gid": f"gid-{tid}", "taskId": tid}).encode("utf-8"))
                        if ch == "command:pauseTask" and args[0] in motrix_tasks:
                            motrix_tasks[args[0]]["status"] = "paused"
                        if ch == "command:removeTask":
                            motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                        if ch == "command:updateSettings":
                            return self._send(200, json.dumps({"saved": True}).encode("utf-8"))
                        return self._send(200, json.dumps({"ok": True}).encode("utf-8"))
                    if raw_p.startswith("/rpc/query/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                        motrix_calls.append(("query", ch, args))
                        if ch == "query:listTasks":
                            return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                        tid = str(args[0])
                        if mx_mode[0] == "big_mx":
                            return self._send(200, json.dumps({"protocol": "motrix-rpc-v1", "ok": True, "value": ({"status": "completed", "transitionPhase": "idle", "totalBytes": shard_count, "downloadedBytes": shard_count, "saveDir": str(big_save)} if ch == "query:getTaskDetail" else mx_big)}).encode("utf-8"))
                        rec = motrix_tasks.get(tid)
                        if ch == "query:getTaskDetail":
                            return self._send(200, json.dumps(rec).encode("utf-8"))
                        return self._send(200, json.dumps([] if not rec else [{"index": 0, "path": rec["finalName"], "size": rec["totalBytes"], "selected": True, "completedBytes": rec["downloadedBytes"]}]).encode("utf-8"))
                    self._send(404, b"")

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

    def test_verify_guards_fingerprints_sidecars_and_siblings(self) -> None:
        class WipeOnDelDriver(StubDownloadDriver):
            def apply_action(self, engine_gid: str, action: str) -> None:
                super().apply_action(engine_gid, action)
                if action == "delete":
                    self.completion_by_gid.pop(engine_gid, None); self.tasks_by_gid.pop(engine_gid, None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaBox"
            (media_host / "sub").mkdir(parents=True)
            drv = WipeOnDelDriver()
            b = self._make_backend(provider_id="motrix", state_dir=root / "dl-guard", pool_mount=pool_mount, driver=drv)

            with self.subTest("preexisting_stale_file_and_manifest_guards"):
                stale_f = media_host / "SameName.iso"
                stale_f.write_bytes(b"stale-16-bytes!!")
                t1 = b.create_task(source_uri="https://93.184.216.34/SameName.iso", save_path="/nas/pool0/u10001/data/MediaBox")
                g1 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t1["id"])
                for comp, exp_c in (
                    ({"engineCompleted": False, "totalBytes": 16, "files": [{"path": str(stale_f), "size": 16}]}, "ENGINE_NOT_COMPLETED"),
                    ({"engineCompleted": True, "totalBytes": 16, "files": [{"path": str(stale_f), "size": 16}]}, "PREEXISTING_FILE_UNMODIFIED"),
                    ({"engineCompleted": True, "totalBytes": 16, "files": []}, "ENGINE_MANIFEST_INVALID"),
                    ({"engineCompleted": True, "totalBytes": 10, "files": [{"path": str(root / "escape.bin"), "size": 10}]}, "SANDBOX_VIOLATION"),
                ):
                    drv.completion_by_gid[g1] = comp
                    with self.assertRaises(SecurityBoundaryError) as ctx_g:
                        b.mutate_task(task_id=t1["id"], action="verify_complete")
                    self.assertEqual(ctx_g.exception.code, exp_c)
                b.mutate_task(task_id=t1["id"], action="delete", delete_with_files=True)
                self.assertTrue(stale_f.is_file())

            with self.subTest("repeat_verify_keeps_original_fingerprint_on_replacement"):
                tf = media_host / "file-a.bin"
                t2 = b.create_task(source_uri="https://93.184.216.34/file-a.bin", save_path="/nas/pool0/u10001/data/MediaBox")
                g2 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t2["id"])
                tf.write_bytes(b"ORIG8BYT")
                drv.completion_by_gid[g2] = {"engineCompleted": True, "totalBytes": 8, "files": [{"path": str(tf), "size": 8}]}
                b.mutate_task(task_id=t2["id"], action="verify_complete")
                tf.unlink(); tf.write_bytes(b"LATER8BY")
                os.utime(tf, ns=(time.time_ns() + 10_000_000, time.time_ns() + 10_000_000))
                b.mutate_task(task_id=t2["id"], action="verify_complete")
                reply = b.mutate_task(task_id=t2["id"], action="delete", delete_with_files=True)
                self.assertEqual(tf.read_bytes(), b"LATER8BY")
                self.assertEqual(reply.get("unverifiedFilesKept"), 1)

            with self.subTest("delete_preserves_later_sidecars_and_active_sibling_files"):
                later_a = media_host / "file-a.bin.aria2"; later_a.write_bytes(b"keep-aria2")
                t_sib1 = b.create_task(source_uri="https://93.184.216.34/p/file.bin", save_path="/nas/pool0/u10001/data/MediaBox")
                t_sib2 = b.create_task(source_uri="https://93.184.216.34/c/file.bin", save_path="/nas/pool0/u10001/data/MediaBox/sub")
                g3 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_sib1["id"])
                g4 = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_sib2["id"])
                sub_f, sub_ctrl = media_host / "sub/file.bin", media_host / "sub/file.bin.aria2"
                sub_f.write_bytes(b"part"); sub_ctrl.write_bytes(b"ctrl")
                drv.completion_by_gid[g3] = {"engineCompleted": False, "totalBytes": 200, "downloadedBytes": 4, "files": [{"path": "sub/file.bin", "size": 200, "completedBytes": 4}]}
                drv.completion_by_gid[g4] = {"engineCompleted": False, "totalBytes": 200, "downloadedBytes": 4, "files": [{"path": "file.bin", "size": 200, "completedBytes": 4}]}
                b.mutate_task(task_id=t_sib1["id"], action="delete", delete_with_files=True)
                self.assertTrue(later_a.is_file() and sub_f.is_file() and sub_ctrl.is_file())

    def test_completed_selective_sibling_protects_files_offline_without_blocking_unrelated_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pool = Path(td) / "pool"
            save = pool / "u10001/data/downloads"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            backend = self._make_backend(provider_id="qbittorrent", state_dir=Path(td) / "state",
                                      pool_mount=pool, driver=driver)
            def add(name):
                return backend.create_task(source_uri=f"https://93.184.216.34/{name}.torrent",
                                           save_path="/nas/pool0/u10001/data/downloads")["id"]

            sibling, target = add("sibling"), add("target")
            selected, unused, placeholder, partial = [save / n for n in ("done", "empty.!qB", "empty", "partial")]
            selected.write_bytes(b"ok")
            unused.write_bytes(b"sibling")
            placeholder.touch()
            partial.write_bytes(b"partial")
            driver.completion_by_gid["gid-1"] = {"engineCompleted": True, "totalBytes": 2,
                "files": [{"path": str(selected), "size": 2}], "unselectedPaths": [str(unused)]}
            backend.mutate_task(task_id=sibling, action="verify_complete")
            del driver.completion_by_gid["gid-1"], driver.tasks_by_gid["gid-1"]
            driver.completion_by_gid["gid-2"] = {"status": "stoppedDL", "files": [
                {"path": str(placeholder), "size": 10, "progress": 0},
                {"path": str(partial), "size": 10, "progress": .7}]}
            reply = backend.mutate_task(task_id=target, action="delete", delete_with_files=True)
            self.assertFalse(reply.get("deferredFileCleanup"))
            self.assertFalse(partial.exists())
            self.assertEqual((unused.read_bytes(), placeholder.read_bytes()), (b"sibling", b""))

    def test_duplicate_magnet_and_torrent_409_rejected(self) -> None:
        class SameHashDrv(StubDownloadDriver):
            def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
                self.added.append((uri, host_save_dir, task_name))
                return "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaBox" / "sub").mkdir(parents=True)
            hex_h = "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"
            b32_h = base64.b32encode(bytes.fromhex(hex_h)).decode("ascii")
            b_ded = self._make_backend(provider_id="qbittorrent", state_dir=root / "dl-dedup", pool_mount=pool_mount, driver=SameHashDrv())
            b_ded.create_task(source_uri=f"magnet:?xt=urn:btih:{hex_h}&dn=First.iso", save_path="/nas/pool0/u10001/data/MediaBox")
            for dup_u in (f"magnet:?xt=urn:btih:{hex_h}&dn=Copy2", f"magnet:?xt=urn:btih:{b32_h}&dn=B32", "https://93.184.216.34/same.torrent"):
                with self.assertRaises(SecurityBoundaryError) as ctx_d:
                    b_ded.create_task(source_uri=dup_u, save_path="/nas/pool0/u10001/data/MediaBox/sub")
                self.assertEqual((ctx_d.exception.code, ctx_d.exception.status), ("DUPLICATE_DOWNLOAD_TASK", 409))

    def test_unmounted_pool_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            unmounted_stub = root / "unmounted-pool0"
            unmounted_stub.mkdir()
            b_unm = self._make_backend(provider_id="motrix", state_dir=root / "unm-st", pool_mount=unmounted_stub, driver=StubDownloadDriver(), require_pool_mount=True, mount_checker=lambda _p: False)
            self.assertFalse(b_unm.get_status()["poolReady"])
            with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                b_unm.create_task(source_uri="https://93.184.216.34/a.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
            self.assertEqual((ctx_unm.exception.code, ctx_unm.exception.status, list(unmounted_stub.iterdir())), ("DATA_POOL_NOT_READY", 503, []))

    def test_snapshots_offload_and_persist_rollbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            (media_dir / "shards").mkdir(parents=True)
            snap_st = root / "snap-st"
            drv = StubDownloadDriver()
            b1 = self._make_backend(provider_id="qbittorrent", state_dir=snap_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            t1 = b1.create_task(source_uri="https://93.184.216.34/rel-1.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
            self.assertTrue((snap_st / "snapshots" / f"{t1['id']}.json").is_file())
            self.assertLess((snap_st / "qbittorrent-state.json").stat().st_size, 32 * 1024)

            with self.subTest("unchanged_polled_task_skips_redundant_persists"):
                p_calls = [0]
                real_p = b1._persist_locked
                with mock.patch.object(b1, "_persist_locked", side_effect=lambda: (p_calls.__setitem__(0, p_calls[0] + 1), real_p())[1]):
                    drv.completion_by_gid["gid-1"] = {"engineCompleted": False, "status": "paused", "totalBytes": 100, "downloadedBytes": 20}
                    b1.get_status()
                    for _ in range(4):
                        b1.get_status()
                self.assertEqual(p_calls[0], 1)

            with self.subTest("capacity_precheck_and_post_add_delete_compensation"):
                cur_sz = (snap_st / "qbittorrent-state.json").stat().st_size
                with mock.patch.object(dl_mod, "MAX_DOWNLOAD_STATE_BYTES", cur_sz + 10):
                    with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                        b1.create_task(source_uri="https://93.184.216.34/over.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                    self.assertEqual(ctx_cap.exception.code, "STATE_CAPACITY_EXCEEDED")
                with mock.patch.object(b1, "_persist_locked", side_effect=OSError("disk full")):
                    with self.assertRaises(OSError):
                        b1.create_task(source_uri="https://93.184.216.34/fail.iso", save_path="/nas/pool0/u10001/data/MediaLibrary")
                self.assertEqual(drv.actions[-1], ("gid-2", "delete"))

            with self.subTest("verified_265_file_offload_and_persist_rollback"):
                t_big = b1.create_task(source_uri="magnet:?xt=urn:btih:22334455667788990011aabbccddeeff00112233&dn=Big265", save_path="/nas/pool0/u10001/data/MediaLibrary")
                files_265 = [{"path": str(media_dir / "shards" / f"part-{i:04d}.bin"), "size": 1, "completedBytes": 1} for i in range(265)]
                for idx in range(265):
                    (media_dir / "shards" / f"part-{idx:04d}.bin").write_bytes(b"m")
                gid_big = next(t["engineGid"] for t in b1._state["tasks"] if t["id"] == t_big["id"])
                drv.completion_by_gid[gid_big] = {"engineCompleted": True, "totalBytes": 265, "downloadedBytes": 265, "files": files_265}
                with mock.patch.object(b1, "_persist_locked", side_effect=SecurityBoundaryError("STATE_CAPACITY_EXCEEDED", "cap", 409)):
                    with self.assertRaises(SecurityBoundaryError):
                        b1.get_status()
                self.assertTrue(next(t for t in b1.get_status()["tasks"] if t["id"] == t_big["id"])["serverConfirmedCompleted"])
                self.assertTrue((snap_st / "verified" / f"{t_big['id']}.json").is_file())
                self.assertLess((snap_st / "qbittorrent-state.json").stat().st_size, 16 * 1024)

            with self.subTest("enospc_rolls_back_limits_pause_and_delete"):
                with mock.patch.object(b1, "_persist_locked", side_effect=OSError(errno.ENOSPC, "full")):
                    with self.assertRaises(OSError):
                        b1.update_speed_limits(download_limit_mib=120, upload_limit_mib=40)
                    with self.assertRaises(OSError):
                        b1.mutate_task(task_id=t1["id"], action="pause")
                    with self.assertRaises(OSError):
                        b1.mutate_task(task_id=t1["id"], action="delete")

    def test_pending_tag_reaper_over_24h(self) -> None:
        self.assertGreaterEqual(MAX_CANCELLED_PENDING_ENTRIES, 1024)

        class PendDrv(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__(); self.resolved: dict[str, str] = {}; self.p_gids: list[str] = []
            def add_uri(self, uri: str, d: Path, n: str) -> str:
                self.added.append((uri, d, n)); g = f"pending-tag:xmhub-{len(self.added)}"; self.p_gids.append(g); return g
            def resolve_pending_gid(self, g: str) -> str:
                return self.resolved.get(g, g)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            p_drv, now_c = PendDrv(), [1_800_000_000.0]
            def open_backend():
                return self._make_backend(provider_id="qbittorrent", state_dir=root / "reap-st", pool_mount=pool_mount,
                                       driver=p_drv, wall_clock=lambda: now_c[0], start_reconciler=True,
                                       reconcile_poll_sec=0.03)

            def wait_deleted(gid):
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and (gid, "delete") not in p_drv.actions:
                    time.sleep(0.02)
                self.assertIn((gid, "delete"), p_drv.actions)

            target = "/nas/pool0/u10001/data/MediaLibrary"
            b_reap = open_backend()
            first = b_reap.create_task(source_uri="https://93.184.216.34/partial.torrent", save_path=target)
            b_reap.mutate_task(task_id=first["id"], action="delete", delete_with_files=True)
            marker = b_reap.cleanup_manifests_dir / f"{first['id']}.json"
            unlink = Path.unlink

            def deny_marker(path, *args, **kwargs):
                if path == marker:
                    raise PermissionError(errno.EACCES, "read-only artifact")
                return unlink(path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", deny_marker):
                p_drv.resolved[p_drv.p_gids[0]] = "eeee" * 10
                wait_deleted("eeee" * 10)
                second = b_reap.create_task(source_uri="https://93.184.216.34/overnight.torrent", save_path=target)
                b_reap.mutate_task(task_id=second["id"], action="delete")
                now_c[0] += 90_000.0
                p_drv.resolved[p_drv.p_gids[-1]] = "ffff" * 10
                wait_deleted("ffff" * 10)
                b_reap.close()
                open_backend().close()
                self.assertTrue(marker.is_file())
            open_backend().close()
            self.assertFalse(marker.exists())

    def test_offline_pool_deferred_cleanup_manifest_and_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            off_st = root / "off-cm-st"
            off_dir = pool_mount / "u10001" / "data" / "OffPack"
            (off_dir / "shards").mkdir(parents=True)
            drv = StubDownloadDriver()
            b_off = self._make_backend(provider_id="motrix", state_dir=off_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            t_off = b_off.create_task(source_uri="https://93.184.216.34/big-pack", save_path="/nas/pool0/u10001/data/OffPack")
            files_off = [{"path": str(off_dir / "shards" / f"part-{i:04d}.bin"), "size": 1, "completedBytes": 1} for i in range(265)]
            files_off[0].update(size=32, completedBytes=1)
            for idx in range(265):
                (off_dir / "shards" / f"part-{idx:04d}.bin").write_bytes(b"m")
            gid_o = next(t["engineGid"] for t in b_off._state["tasks"] if t["id"] == t_off["id"])
            drv.completion_by_gid[gid_o] = {"engineCompleted": False, "totalBytes": 265, "downloadedBytes": 20, "files": files_off}
            pool_away = root / "pool_away"
            pool_mount.rename(pool_away)
            self.assertTrue(b_off.mutate_task(task_id=t_off["id"], action="delete", delete_with_files=True).get("deferredFileCleanup"))
            self.assertTrue((off_st / "cleanup_manifests" / f"{t_off['id']}.json").is_file())
            # No identity could be captured offline, even for an incomplete file.
            (pool_away / "u10001/data/OffPack/shards/part-0000.bin").write_bytes(b"replacement")
            pool_away.rename(pool_mount)
            b_rem = self._make_backend(provider_id="motrix", state_dir=off_st, pool_mount=pool_mount, owner_id="u10001", driver=drv)
            self.assertEqual(b_rem._state["pendingFileCleanup"], [])
            self.assertEqual((off_dir / "shards" / "part-0001.bin").read_bytes(), b"m")
            self.assertEqual((off_dir / "shards" / "part-0000.bin").read_bytes(), b"replacement")

            with mock.patch.object(dl_mod, "MAX_CLEANUP_MANIFEST_BYTES", 512):
                b_rem._save_task_cleanup_manifest_locked("qb-task-trunc01", {"engineCompleted": False, "downloadedBytes": 10, "files": [{"path": f"i-{i:03d}.bin", "size": 10, "completedBytes": 5} for i in range(40)]})
                self.assertLessEqual((off_st / "cleanup_manifests" / "qb-task-trunc01.json").stat().st_size, 512)


if __name__ == "__main__":
    unittest.main()
