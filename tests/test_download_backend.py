"""First-party qbittorrent and motrix zero-trust download backend tests."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import namedtuple
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
from tests._helpers import start_test_server

_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def _bootstrap_http_tokens(port: int, provider_id: str) -> tuple[str, dict[str, str], dict[str, str]]:
    base = f"http://127.0.0.1:{port}/plugin/u10001/{provider_id}"
    hdr_name = "X-Qbittorrent-Session" if provider_id == "qbittorrent" else "X-Motrix-Session"
    idx_req = urllib.request.Request(
        f"{base}/index.html",
        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
    )
    with _NO_PROXY_OPEN(idx_req, timeout=5) as r_idx:
        html = r_idx.read().decode("utf-8")
    csrf = html.split('name="csrf" content="')[1].split('"')[0]
    sess = html.split('name="sess" content="')[1].split('"')[0]
    get_h = {hdr_name: sess}
    return base, get_h, {**get_h, "X-CSRF-Token": csrf}


def _http_req(url: str, hdrs: dict[str, str], payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers=({"Content-Type": "application/json", **hdrs} if payload is not None else hdrs),
        method="POST" if payload is not None else "GET",
    )
    try:
        with _NO_PROXY_OPEN(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


def _fake_container_command(argv, containers):
    """Model name reuse and immutable Docker IDs; never invoke a real Docker daemon."""
    op = argv[1]
    if op not in ("inspect", "run", "stop", "start", "rename", "rm"):
        return None
    for name, obj in containers.items():
        if "Id" not in obj:
            obj["Id"] = uuid.uuid4().hex
        obj["Name"] = "/" + name
    if op == "run":
        name = argv[argv.index("--name") + 1]
        if name in containers:
            return 1, "", "name already in use"
        labels = dict(argv[i+1].split("=", 1) for i, arg in enumerate(argv) if arg == "--label")
        mounts = dict(argv[i+1].split(":", 1) for i, arg in enumerate(argv) if arg == "--tmpfs")
        cid = uuid.uuid4().hex
        containers[name] = {"Id": cid, "Name": "/" + name, "State": {"Running": True, "Status": "running"},
                            "Config": {"Labels": labels, "Image": argv[-1]}, "HostConfig": {"Tmpfs": mounts}}
        return 0, cid + "\n", ""
    ref = argv[-1] if op == "rm" else argv[2]
    name = next((n for n, obj in containers.items() if ref in (n, obj["Id"])), None)
    if name is None:
        return 1, "", "No such object"
    if op == "inspect":
        return 0, json.dumps([containers[name]]), ""
    if op in ("stop", "start"):
        containers[name]["State"] = {"Running": op == "start", "Status": "running" if op == "start" else "exited"}
    elif op == "rm":
        del containers[name]
    elif op == "rename":
        if argv[3] in containers:
            return 1, "", "name already in use"
        containers[argv[3]] = containers.pop(name)
    return 0, "", ""


class StubDownloadDriver:
    def __init__(self) -> None:
        self.added: list[tuple[str, Path, str]] = []
        self.added_torrents: list[tuple[bytes, str, Path, str]] = []
        self.actions: list[tuple[str, str]] = []
        self.limits: list[tuple[int, int]] = []
        self.tasks_by_gid: dict[str, tuple[Path, str]] = {}
        self.completion_by_gid: dict[str, dict[str, Any]] = {}

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self.added.append((uri, host_save_dir, task_name))
        gid = f"gid-{len(self.added)}"
        self.tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def add_torrent(self, torrent_bytes: bytes, filename: str, host_save_dir: Path, task_name: str) -> str:
        self.added_torrents.append((torrent_bytes, filename, host_save_dir, task_name))
        gid = f"tgid-{len(self.added_torrents)}"
        self.tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, engine_gid: str, action: str) -> None:
        self.actions.append((engine_gid, action))
        if action == "pause" and engine_gid in self.completion_by_gid:
            self.completion_by_gid[engine_gid]["status"] = "paused"

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self.limits.append((download_mib, upload_mib))

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if engine_gid in self.completion_by_gid:
            return self.completion_by_gid[engine_gid]
        save_dir, name = self.tasks_by_gid[engine_gid]
        return {"engineCompleted": True, "totalBytes": 12, "files": [{"path": str(save_dir / name), "size": 12}]}


class DownloadBackendTest(unittest.TestCase):
    def _make_backend(self, **kwargs: Any) -> DownloadBackend:
        # Only the dedicated notification test supplies an active reporter.
        provider_id = str(kwargs.get("provider_id") or "motrix")
        owner_label = "qBittorrent" if provider_id == "qbittorrent" else "Motrix"
        reporter = kwargs.get("notification_reporter")
        if reporter is None:
            reporter = HubNotificationReporter(provider_id, owner_label, enabled=False)
            kwargs["notification_reporter"] = reporter
        self.addCleanup(reporter.close, 2.0)
        backend = DownloadBackend(**kwargs)
        self.addCleanup(backend.close)
        return backend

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

    def test_cancel_checks_after_pausing_and_never_widens_file_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state",
                                      pool_mount=pool, driver=driver)
            task = backend.create_task(source_uri="https://93.184.216.34/test.bin",
                                       save_path="/nas/pool0/u10001/data/files")
            gid = backend._state["tasks"][0]["engineGid"]
            payload = save / "test.bin"
            payload.write_bytes(b"first")
            lone = save / "report.aria2"
            lone.write_bytes(b"unrelated")
            raw = save / "report.aria2 "
            raw.write_bytes(b"other")
            doc = {"engineCompleted": False, "status": "downloading", "diskPath": str(raw),
                   "files": [{"path": str(payload), "size": 10, "completedBytes": 5}]}
            driver.completion_by_gid[gid] = doc
            def finish_on_pause(_gid, action):
                self.assertEqual(action, "pause")
                doc.update(engineCompleted=True, status="completed")
                doc["files"][0]["completedBytes"] = 10

            def delete():
                return backend.mutate_task(task_id=task["id"], action="delete",
                                           delete_with_files=True, expected_completed=False)

            with mock.patch.object(driver, "apply_action", side_effect=finish_on_pause):
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    delete()
            self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
            self.assertTrue(any(t["id"] == task["id"] for t in backend._state["tasks"]))
            self.assertTrue(payload.exists())

            doc.update(engineCompleted=False, status="downloading")
            doc["files"][0]["completedBytes"] = 5
            sidecar = save / "test.bin.aria2"
            sidecar.write_bytes(b"old")
            def change_on_remove(_gid, action):
                if action == "pause":
                    doc["status"] = "paused"
                elif action == "delete":
                    # A finishing write after the last engine query changes the fingerprint.
                    payload.write_bytes(b"first-last")
                    old = sidecar.stat()
                    replacement = save / "replacement"
                    replacement.write_bytes(b"new")
                    replacement.replace(sidecar)
                    os.utime(sidecar, ns=(old.st_atime_ns, old.st_mtime_ns))
            with mock.patch.object(driver, "apply_action", side_effect=change_on_remove):
                reply = delete()
            self.assertEqual(payload.read_bytes(), b"first-last")
            self.assertEqual(sidecar.read_bytes(), b"new")
            self.assertEqual(reply.get("unverifiedFilesKept"), 2)
            self.assertEqual(lone.read_bytes(), b"unrelated")
            self.assertEqual(raw.read_bytes(), b"other")
            # Even unchanged partial bytes are not ours to delete when the
            # initial directory snapshot did not fit. Do not report full cleanup.
            with mock.patch.object(dl_mod, "MAX_TASK_SNAPSHOT_BYTES", 64):
                second = backend.create_task(source_uri="https://93.184.216.34/other.bin", save_path=task["savePath"])
            part = save / "other.bin"
            part.write_bytes(b"first")
            driver.completion_by_gid["gid-2"] = {"status": "paused",
                "files": [{"path": str(part), "size": 10, "completedBytes": 5}]}
            reply = backend.mutate_task(task_id=second["id"], action="delete", delete_with_files=True)
            self.assertEqual(part.read_bytes(), b"first")
            self.assertEqual(reply.get("unverifiedFilesKept"), 1)

    def test_motrix_handoff_after_primary_removal_keeps_watch_until_paused(self) -> None:
        class FollowingDriver(StubDownloadDriver):
            finished_primary = False
            def find_related_task_ids(self, gid, **_kwargs):
                if self.finished_primary:
                    return ["late"] if "late" in self.completion_by_gid else []
                return [gid] if gid else []

            def apply_action(self, gid, action):
                self.actions.append((gid, action))
                if action == "delete":
                    self.completion_by_gid.pop(gid, None)
                    if gid == "gid-1":
                        self.finished_primary = True
                # A pause response is not proof of quiescence. Simulate a pending pause.

        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            drv = FollowingDriver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri="magnet:?xt=urn:btih:" + "1" * 40 + "&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            drv.completion_by_gid.update({
                "gid-1": {"status": "paused", "engineCompleted": False,
                          "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]},
                "late": {"status": "downloading", "engineCompleted": False,
                         "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]},
            })
            reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True, expected_completed=False)
            self.assertTrue(reply.get("deferredEngineCancel"))
            self.assertFalse(backend._state["tasks"])
            self.assertFalse(backend._state["pendingFileCleanup"])
            self.assertTrue(backend._state["cancelledPending"])
            backend.get_status()
            self.assertIn("late", drv.completion_by_gid)
            self.assertTrue(payload.exists())
            drv.completion_by_gid["late"]["status"] = "paused"
            backend.get_status()
            self.assertNotIn("late", drv.completion_by_gid)
            self.assertFalse(payload.exists())

    def test_returning_pool_does_not_unlink_before_followup_stops(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool, offline = root / "pool", root / "offline"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            class Driver(StubDownloadDriver):
                late = False
                def find_related_task_ids(self, gid, **kwargs):
                    return [gid] if gid else (["late"] if self.late else [])

                def apply_action(self, gid, action):
                    if (gid, action) == ("gid-1", "delete"):
                        pool.rename(offline)
                    if (gid, action) == ("late", "delete"):
                        self.late = False

            drv = Driver()
            backend = self._make_backend(provider_id="motrix", state_dir=root / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri="magnet:?xt=urn:btih:" + "1"*40 + "&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            doc = {"status": "paused", "files": [{"path": str(payload), "size": 8, "completedBytes": 4}]}
            drv.completion_by_gid["gid-1"] = doc
            self.assertTrue(backend.mutate_task(task_id=task["id"], action="delete",
                                                delete_with_files=True)["deferredFileCleanup"])
            offline.rename(pool)
            drv.late = True
            drv.completion_by_gid["late"] = {**doc, "status": "downloading"}
            backend.get_status()
            self.assertEqual(payload.read_bytes(), b"half")
            drv.completion_by_gid["late"]["status"] = "paused"
            backend.get_status()
            self.assertFalse(payload.exists())

    def test_motrix_watcher_owns_current_cancel_not_stale_same_hash(self) -> None:
        ih = "1" * 40
        other = "2" * 40
        class Driver(StubDownloadDriver):
            available = False
            def find_related_task_ids(self, gid, *, info_hash="", **_kw):
                if info_hash == other and not self.available:
                    raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "temporarily offline", 503)
                if info_hash and info_hash != ih:
                    return []
                return [gid] if gid else ["late"]

        with tempfile.TemporaryDirectory() as tmp:
            pool = Path(tmp) / "pool"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            drv = Driver()
            backend = self._make_backend(provider_id="motrix", state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv)
            task = backend.create_task(source_uri=f"magnet:?xt=urn:btih:{ih}&dn=show",
                                       save_path="/nas/pool0/u10001/data/files")
            # A preceding lookup can fail before reconcile reaches a stale watcher.
            old_path = "/nas/pool0/u10001/data/old"
            watch = dl_mod.MOTRIX_BTIH_WATCH_PREFIX
            backend._state["cancelledPending"] = [
                {"id":"mx-other", "pendingGid":watch+other, "deleteWithFiles":False},
                {"id":"mx-prior", "pendingGid":watch+ih, "deleteWithFiles":False, "savePath":old_path},
            ]
            old = save.parent / "old" / "show.bin"
            old.parent.mkdir()
            old.write_bytes(b"old")
            payload = save / "show.bin"
            payload.write_bytes(b"half")
            drv.completion_by_gid["gid-1"] = {"status":"paused", "files":[
                {"path":str(payload), "size":8, "completedBytes":4}]}
            with mock.patch.object(dl_mod, "MAX_CANCELLED_PENDING_ENTRIES", 1):
                with self.assertRaises(SecurityBoundaryError) as err:
                    backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                self.assertEqual(err.exception.code, "CANCEL_QUEUE_FULL")
                self.assertNotIn(("gid-1", "delete"), drv.actions)
            # Over four watches: the fast pass skips remote polls. On capacity
            # pressure, reclaim expired watches before refusing the live task.
            backend._state["cancelledPending"].extend(
                {"id": f"mx-old-{n}", "pendingGid": watch + str(n)*40, "expiresAt": 0} for n in (3, 4, 5)
            )
            drv.available = True
            with mock.patch.object(dl_mod, "MAX_CANCELLED_PENDING_ENTRIES", 4):
                reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
            self.assertTrue(reply["deferredFileCleanup"])
            saved = json.loads(backend.state_file.read_text())["cancelledPending"]
            (entry,) = [row for row in saved if row["pendingGid"] == watch+ih]
            self.assertEqual((entry["id"], entry["savePath"], entry["watchCleanupPending"]),
                             (task["id"], task["savePath"], True))
            self.assertEqual(old.read_bytes(), b"old")
            self.assertEqual(payload.read_bytes(), b"half")

    def test_deferred_pause_timeout_releases_only_hub_artifacts(self) -> None:
        for watch in (True, False):
            with self.subTest(watch=watch), tempfile.TemporaryDirectory() as tmp:
                pool = Path(tmp) / "pool"
                save = pool / "u10001/data/files"
                save.mkdir(parents=True)
                clock = [100]
                drv = StubDownloadDriver()
                drv.find_related_task_ids = lambda *_a, **_kw: ["busy"]
                def act(gid, action):
                    drv.actions.append((gid, action))
                    if action == "delete" and watch:
                        raise OSError("simulated missing engine response")

                drv.apply_action = act
                backend = self._make_backend(provider_id="motrix" if watch else "qbittorrent",
                    state_dir=Path(tmp) / "state", pool_mount=pool, driver=drv, wall_clock=lambda: clock[0])
                payload = save / "show"
                payload.write_bytes(b"still writing")
                drv.completion_by_gid["busy"] = {"status":"downloading", "files":[
                    {"path":str(payload),"size":20,"completedBytes":5}]}
                entry = {"id":"mx-deferred","savePath":"/nas/pool0/u10001/data/files","deleteWithFiles":True,
                         "pendingGid":dl_mod.PENDING_TAG_PREFIX + "tag","resolvedGid":"busy","cancelledAt":90}
                if watch:
                    entry.update(pendingGid=dl_mod.MOTRIX_BTIH_WATCH_PREFIX + "1"*40, expiresAt=120)
                backend._state["cancelledPending"] = [entry]
                backend._save_task_cleanup_manifest_locked(entry["id"], drv.completion_by_gid["busy"])
                backend.get_status()
                self.assertTrue(backend._state["cancelledPending"])
                clock[0] = 200
                with mock.patch.object(dl_mod, "_dl_log") as log:
                    backend.get_status()
                self.assertIn(mock.call(backend.provider_id, dl_mod.logging.WARNING, "cancel_scope_expired_files_kept",
                                        persist=True, task_id=entry["id"], unconfirmed=int(watch)), log.call_args_list)
                self.assertFalse(json.loads(backend.state_file.read_text())["cancelledPending"])
                self.assertFalse(backend._task_cleanup_manifest_file(entry["id"]).exists())
                self.assertEqual(drv.actions.count(("busy", "delete")), 1)
                self.assertEqual(payload.read_bytes(), b"still writing")

    def test_deferred_cleanup_rechecks_saved_identity_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool = root / "pool"
            offline = root / "offline"
            save = pool / "u10001/data/files"
            save.mkdir(parents=True)
            driver = StubDownloadDriver()
            kwargs = {"provider_id": "qbittorrent", "state_dir": root / "state", "pool_mount": pool, "driver": driver}
            backend = self._make_backend(**kwargs)
            task = backend.create_task(source_uri="https://93.184.216.34/show",
                                       save_path="/nas/pool0/u10001/data/files")
            gid = backend._state["tasks"][0]["engineGid"]
            keep, remove = save / "changed", save / "unchanged"
            sidecar = save / "changed.!qB"
            late = save / "unchanged.!qB"
            for target in (keep, remove, sidecar):
                target.write_bytes(b"old")
            driver.completion_by_gid[gid] = {
                "status": "paused", "engineCompleted": False,
                "files": [{"path": str(target), "size": 10, "completedBytes": 3} for target in (keep, remove)],
            }
            def unplug(_gid, action):
                self.assertEqual(action, "delete")
                pool.rename(offline)
            with mock.patch.object(driver, "apply_action", side_effect=unplug):
                reply = backend.mutate_task(task_id=task["id"], action="delete", delete_with_files=True,
                                            expected_completed=False)
            self.assertTrue(reply["deferredFileCleanup"])
            backend.close()
            for original in (keep, sidecar):
                elsewhere = offline / original.relative_to(pool)
                before = elsewhere.stat()
                elsewhere.with_suffix(".new").write_bytes(b"new")
                elsewhere.with_suffix(".new").replace(elsewhere)
                os.utime(elsewhere, ns=(before.st_atime_ns, before.st_mtime_ns))
            (offline / late.relative_to(pool)).write_bytes(b"new")
            offline.rename(pool)
            after_restart = self._make_backend(**kwargs)
            self.assertEqual(keep.read_bytes(), b"new")
            self.assertFalse(remove.exists())
            self.assertEqual(sidecar.read_bytes(), b"new")
            self.assertEqual(late.read_bytes(), b"new")
            self.assertFalse(after_restart._state["pendingFileCleanup"])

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

    def test_engine_image_ref_and_rfc1918_cidr_validators(self) -> None:
        for bad_img in ("", "-bad:latest", "alpine;id", "repo/../evil:1"):
            with self.assertRaises(SecurityBoundaryError):
                validate_engine_image_ref(bad_img)
        self.assertEqual(validate_rfc1918_bridge_cidr("172.17.0.1/16"), "172.17.0.0/16")
        for bad_c in ("8.8.8.0/24", "100.64.0.0/10", "172.17.0.1/32"):
            with self.assertRaises(SecurityBoundaryError):
                validate_rfc1918_bridge_cidr(bad_c)

    def test_managed_engine_lifecycle_credentials_mounts_and_bridge_nat(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            dl_sub = data_dir / "movies"
            dl_sub.mkdir(parents=True)
            (dl_sub / "sample.iso").write_bytes(b"0123456789")

            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")
            containers: dict[str, dict[str, Any]] = {}
            nat_rules: list[tuple[str, ...]] = []
            cmd_log: list[list[str]] = []
            free_b = [512 * 1024 * 1024]

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version": return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                    if sub == "network": return 0, "172.17.0.0/16\n", ""
                if argv[0] == "/usr/sbin/ip": return 0, "3: docker0 inet 172.17.0.1/16 scope global docker0\n", ""
                if argv[0] == "/usr/sbin/iptables":
                    if argv[1:4] == ["-t", "nat", "-S"]: return 0, "\n".join(["-P POSTROUTING ACCEPT", *("-A POSTROUTING " + " ".join(r) for r in nat_rules)]) + "\n", ""
                    if argv[1:3] == ["-S", "FORWARD"]: return 0, "-P FORWARD ACCEPT\n", ""
                    if argv[1:4] == ["-t", "nat", "-C"]: return (0, "", "") if tuple(argv[5:]) in nat_rules else (1, "", "No")
                    if argv[1:4] == ["-t", "nat", "-A"]: nat_rules.append(tuple(argv[5:])); return 0, "", ""
                    if argv[1:4] == ["-t", "nat", "-D"]: nat_rules.remove(tuple(argv[5:])); return 0, "", ""
                return 0, "", ""

            mx_cfg, qb_cfg, qb_state = root / "mx-cfg", root / "qb-cfg", root / "qb-st"
            mx = self._make_backend(provider_id="motrix", state_dir=root / "mx-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=mx_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, free_b[0]))
            qb = self._make_backend(provider_id="qbittorrent", state_dir=qb_state, pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=qb_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, free_b[0]))
            try:
                with self.subTest("space_gate_and_motrix_qbittorrent_deploy_credentials"):
                    with self.assertRaises(SecurityBoundaryError) as ctx_sp:
                        mx.deploy_managed_engine()
                    self.assertEqual((ctx_sp.exception.code, ctx_sp.exception.status), ("INSUFFICIENT_DATA_SPACE", int(HTTPStatus.INSUFFICIENT_STORAGE)))
                    free_b[0] = 2 * 1024 * 1024 * 1024

                    # The previous engine left private session files in its config mount.
                    session_dir = mx_cfg / "sessions"
                    session_dir.mkdir(parents=True)
                    session = session_dir / "state"
                    session.write_bytes(b"saved task")
                    session.chmod(0o600)
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)) as owner:
                        self.assertTrue(mx.deploy_managed_engine()["ok"])
                        owner.assert_called_once_with(data_dir)
                    mx_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
                    for flag in ("--read-only", "127.0.0.1:8080:8080", "no-new-privileges:true", "ALL", f"{MANAGED_CONTAINER_LABEL_KEY}=true", f"{MANAGED_PROVIDER_LABEL_KEY}=motrix", f"{dl_mod.MANAGED_IDLE_IO_LABEL_KEY}=v1", f"{mx_cfg.as_posix()}:/data", "10002:10001"):
                        self.assertIn(flag, mx_run)
                    self.assertFalse(any("/bak" in tok for tok in mx_run))
                    self.assertEqual(session.read_bytes(), b"saved task")
                    mx_settings = json.loads((mx_cfg / "settings.json").read_text(encoding="utf-8"))
                    self.assertEqual(mx_settings["engine"]["sessionSaveInterval"], dl_mod.MOTRIX_IDLE_SESSION_SAVE_INTERVAL_SEC)
                    self.assertTrue(mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
                    if hasattr(os, "geteuid") and os.geteuid() == 0:
                        for entry in (mx_cfg, session_dir, session):
                            self.assertEqual((entry.stat().st_uid, entry.stat().st_gid), (10002, 10001))
                        self.assertEqual(session.stat().st_mode & 0o777, 0o600)

                    cmd_log.clear()
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                        self.assertTrue(qb.deploy_managed_engine(mirror_prefix="docker.m.daocloud.io")["ok"])
                    qb_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
                    for flag in ("--cap-drop", "CHOWN", "SETUID", "127.0.0.1:18088:18088", f"{data_dir.resolve().as_posix()}:/nas-data", f"{dl_mod.QB_IDLE_SAVE_PATH}:ro,noexec,nosuid,size=1m", f"{dl_mod.MANAGED_IDLE_IO_LABEL_KEY}=v1", "PUID=10002", "PGID=10001", "UMASK=007"):
                        self.assertIn(flag, qb_run)
                    self.assertNotIn("--read-only", qb_run)

                    creds_doc = json.loads((qb_state / "qbittorrent-webui-credentials.json").read_text(encoding="utf-8"))
                    qb_ini = (qb_cfg / "qBittorrent" / "qBittorrent.conf").read_text(encoding="utf-8")
                    self.assertIn(f"Session\\DefaultSavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_ini)
                    self.assertIn("Session\\SaveStatisticsInterval=0", qb_ini)
                    self.assertIn(f"Downloads\\SavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_ini)
                    self.assertTrue(qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
                    pb_line = [ln for ln in qb_ini.splitlines() if ln.startswith("WebUI\\Password_PBKDF2=")][0].split("=", 1)[1].strip().strip('"')
                    salt_b64, dk_b64 = pb_line[len("@ByteArray("):-1].split(":", 1)
                    self.assertEqual(base64.b64encode(hashlib.pbkdf2_hmac("sha512", creds_doc["password"].encode("utf-8"), base64.b64decode(salt_b64), 100000, dklen=64)).decode("ascii"), dk_b64)

                with self.subTest("preserve_container_when_redeploy_cannot_prepare_config"):
                    cname = "xiaomi-hub-qbittorrent"
                    creds_file = qb_state / "qbittorrent-webui-credentials.json"
                    original_creds = creds_file.read_bytes()
                    creds_file.write_bytes(b"{")
                    with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10003, 10001)):
                        for was_running in (True, False):
                            containers[cname]["State"] = {"Running": was_running, "Status": "running" if was_running else "exited"}
                            cmd_log.clear()
                            with self.assertRaises(SecurityBoundaryError) as failed:
                                qb.deploy_managed_engine()
                            self.assertEqual(failed.exception.code, "CORRUPTED_STATE_JSON")
                            changes = [c[1] for c in cmd_log if c[1] in ("stop", "rm", "run", "start")]
                            self.assertEqual(changes, ["stop", "start"] if was_running else [])
                            self.assertEqual(containers[cname]["State"]["Running"], was_running)
                        creds_file.write_bytes(original_creds)
                        containers[cname]["State"] = {"Running": True, "Status": "running"}
                        cmd_log.clear()
                        self.assertTrue(qb.deploy_managed_engine()["ok"])
                        changes = [c[1] for c in cmd_log if c[1] in ("stop", "rm", "run", "start")]
                        self.assertEqual(changes, ["stop", "run", "rm"])
                        # If the replacement run fails, keep the working engine and
                        # its current state rather than requiring a fresh reinstall.
                        original_runner = qb.cmd_runner
                        old_id = containers[cname]["Id"]
                        def run_failure(argv, timeout):
                            if argv[1] == "run" and not paused:
                                return 1, "", "synthetic start failure"
                            result = original_runner(argv, timeout)
                            if argv[1] == "run":
                                containers[cname]["State"] = {"Running": True, "Status": "paused", "Paused": True}
                            return result
                        for paused in (False, True):
                            with mock.patch.object(qb, "cmd_runner", side_effect=run_failure):
                                with self.assertRaises(SecurityBoundaryError) as failed:
                                    qb.deploy_managed_engine()
                            self.assertEqual(failed.exception.code, "ENGINE_DEPLOY_FAILED")
                            self.assertEqual(containers[cname]["Id"], old_id)
                            self.assertTrue(containers[cname]["State"]["Running"])
                            self.assertFalse(any("-previous-" in n for n in containers))

                with self.subTest("unknown_owner_fail_closed_and_unmanaged_container_protected"):
                    for b_inst in (qb, mx):
                        with mock.patch("hub.services.download_service.os.name", "posix"), mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=None):
                            with self.assertRaises(SecurityBoundaryError) as ctx_ow:
                                b_inst.deploy_managed_engine()
                            self.assertEqual(ctx_ow.exception.code, "DATA_POOL_OWNER_UNKNOWN")
                    mx.uninstall_managed_engine()
                    self.assertTrue((dl_sub / "sample.iso").is_file())
                    containers["xiaomi-hub-motrix"] = {"State": {"Running": True, "Status": "running"}, "Config": {"Image": "custom:1", "Labels": {}}}
                    with self.assertRaises(SecurityBoundaryError) as ctx_unm:
                        mx.uninstall_managed_engine()
                    self.assertEqual(ctx_unm.exception.code, "CONTAINER_NOT_MANAGED")

                with self.subTest("bridge_nat_preflight_opt_in_and_http_routes"):
                    self.assertTrue(qb.probe_bridge_nat_preflight()["natNeeded"])
                    with self.assertRaises(SecurityBoundaryError) as ctx_nat:
                        qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=False)
                    self.assertEqual(ctx_nat.exception.code, "NAT_CONFIRMATION_REQUIRED")
                    self.assertTrue(qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=True)["bridgeNat"]["masqueradeRuleActive"])
                    for c in cmd_log:
                        if c[0] == "/usr/sbin/iptables" and any(f in c for f in ("-A", "-D", "-P")):
                            self.assertNotIn("FORWARD", c); self.assertNotIn("comment", c)

                    ui_dir = root / "qb-ui"
                    ui_dir.mkdir(parents=True)
                    (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
                    srv = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
                    start_test_server(srv)
                    try:
                        base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1], "qbittorrent")
                        self.assertTrue(_http_req(f"{base}/api/engine/status", get_h)[1]["managedEngine"]["running"])
                        self.assertEqual(_http_req(f"{base}/api/engine/bridge-nat", post_h, {"enabled": True, "confirmNatMutation": False})[0], 400)
                        self.assertEqual(_http_req(f"{base}/api/engine/bridge-nat", post_h, {"enabled": False, "confirmNatMutation": True})[1]["bridgeNat"]["masqueradeRuleActive"], False)
                    finally:
                        srv.shutdown(); srv.server_close()
            finally:
                qb.close(); mx.close()

    def test_managed_engine_identity_and_transaction_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10001, 10001)):
            root = Path(tmp)
            pool = root / "pool"
            (pool / "u10001/data").mkdir(parents=True)
            containers = {}
            fault = [""]
            cname = "xiaomi-hub-motrix"
            def runner(argv, _timeout):
                if argv[0] != "/data/docker/docker":
                    return 1, "", "not present"
                if argv[1] == "pull" and fault[0] == "swap_name":
                    containers["moved-by-owner"] = containers.pop(cname)
                    containers[cname] = {"State": {"Running": True}, "Config": {"Labels": {}}}
                result = _fake_container_command(argv, containers)
                if argv[1] == "run" and fault[0] == "exited":
                    containers[cname]["State"] = {"Running": False, "Status": "exited"}
                if (argv[1] == "run" and fault[0] in ("restarting", "bad_rollback")
                        or argv[1] == "start" and fault[0] == "bad_rollback"):
                    containers[cname]["State"] = {"Running": True, "Status": "restarting", "Restarting": True, "ExitCode": 1}
                if argv[1] == "run" and fault[0] == "stdout_notice":
                    return result[0], "notice from wrapper\n" + result[1], result[2]
                return result if result is not None else (0, "ok", "")
            backend = self._make_backend(provider_id="motrix", state_dir=root / "state", pool_mount=pool,
                                      driver=StubDownloadDriver(), engine_config_dir=root / "config",
                                      data_partition_probe_path=root, cmd_runner=runner)
            with mock.patch.object(backend, "_probe_data_partition_space", return_value={"available":True, "sufficient":True}):
                fault[0] = "exited"
                with self.assertRaises(SecurityBoundaryError):
                    backend.deploy_managed_engine()
                self.assertFalse(containers)
                self.assertFalse(backend.managed_engine_meta_file.exists())
                fault[0] = "stdout_notice"
                self.assertTrue(backend.deploy_managed_engine()["ok"])
                old_id = containers[cname]["Id"]
                old_meta = backend.managed_engine_meta_file.read_bytes()
                fault[0] = "restarting"
                with self.assertRaises(SecurityBoundaryError) as failed:
                    backend.deploy_managed_engine()
                self.assertEqual(failed.exception.code, "ENGINE_DEPLOY_FAILED")
                self.assertEqual(containers[cname]["Id"], old_id)
                self.assertEqual(backend.managed_engine_meta_file.read_bytes(), old_meta)
                fault[0] = ""
                get_status = backend.get_managed_engine_status
                def late_pause():
                    # A later inspect can read "running" again; the state returned
                    # as the deployment result must itself be fit to commit.
                    with mock.patch.dict(containers[cname]["State"], {"Paused": True}):
                        return get_status()
                def fail_write(path, value):
                    if path == backend.managed_engine_meta_file:
                        path.write_bytes(b'{"partiallyCommitted": true}')
                        raise OSError("simulated metadata commit failure")
                    return write(path, value)
                write = dl_mod._atomic_write_json_0600_fsync
                for trigger, error in ((mock.patch.object(backend, "get_managed_engine_status", side_effect=late_pause), SecurityBoundaryError),
                                       (mock.patch.object(dl_mod, "_atomic_write_json_0600_fsync", side_effect=fail_write), OSError)):
                    with trigger, self.assertRaises(error):
                        backend.deploy_managed_engine()
                    self.assertEqual(set(containers), {cname})
                    self.assertTrue(containers[cname]["State"]["Running"])
                    self.assertEqual(containers[cname]["Id"], old_id)
                    self.assertEqual(backend.managed_engine_meta_file.read_bytes(), old_meta)
                with mock.patch.dict(containers[cname], State={"Running": True, "Status": "paused", "Paused": True}):
                    with self.assertRaises(SecurityBoundaryError) as paused:
                        backend.deploy_managed_engine()
                    self.assertEqual(paused.exception.code, "ENGINE_STATE_CONFLICT")
                    self.assertEqual((containers[cname]["Id"], containers[cname]["State"]["Status"]), (old_id, "paused"))
                fault[0] = "bad_rollback"
                with self.assertRaises(SecurityBoundaryError) as recovery:
                    backend.deploy_managed_engine()
                self.assertEqual(recovery.exception.code, "ENGINE_RECOVERY_REQUIRED")
                self.assertEqual(containers[cname]["Id"], old_id)
                fault[0] = "swap_name"
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    backend.deploy_managed_engine()
                self.assertEqual(conflict.exception.code, "UNMANAGED_CONTAINER_CONFLICT")
                self.assertTrue(containers[cname]["State"]["Running"])
                self.assertEqual(containers[cname]["Config"]["Labels"], {})
                self.assertEqual(containers["moved-by-owner"]["Id"], old_id)

    def test_managed_engine_progress_conflict_active_op_and_restart_recovery(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")

            pull_entered = threading.Event()
            pull_release = threading.Event()
            containers: dict[str, dict[str, Any]] = {}

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version":
                        return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                    if sub == "pull":
                        pull_entered.set()
                        pull_release.wait(timeout=5.0)
                        return 0, "l1: Downloading 5MB/10MB\nl1: Pull complete\n", ""
                return 0, "", ""

            qb_st = root / "qb-st"
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=qb_st,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
                engine_config_dir=root / "qb-cfg",
                data_partition_probe_path=root,
                nat_state_file=nat_state,
                docker_daemon_json=daemon_json,
                ip_forward_file=ip_fwd,
                cmd_runner=fake_cmd,
                disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3),
                http_long_op_wait_sec=0.05,
            )
            ui_dir = root / "qb-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">', encoding="utf-8")
            srv = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(srv)
            try:
                base, get_h, post_h = _bootstrap_http_tokens(srv.server_address[1], "qbittorrent")
                with mock.patch.object(
                    dl_mod,
                    "save_operation_state_snapshot",
                    wraps=dl_mod.save_operation_state_snapshot,
                ) as save_spy:
                    op_id, _ev = qb._create_engine_operation(kind="engine_deploy", target="img:1")
                    self.assertEqual(save_spy.call_count, 1)
                    for step in range(12):
                        qb._update_engine_operation_progress(op_id, stage="拉取镜像", progress_mode="determinate", percent=float(step * 8), detail="tick")
                    self.assertEqual(save_spy.call_count, 1)
                    qb._finish_engine_operation_success(op_id, {"ok": True})
                    self.assertEqual(save_spy.call_count, 2)

                with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                    st1, b1 = _http_req(f"{base}/api/engine/deploy", post_h, {"image": "lscr.io/linuxserver/qbittorrent:latest", "waitTimeoutSec": 0.05})
                    self.assertTrue(pull_entered.wait(timeout=2.0))
                self.assertEqual((st1, b1["accepted"], b1["operationStatus"]), (202, True, "running"))

                with mock.patch.object(
                    dl_mod,
                    "save_operation_state_snapshot",
                    wraps=dl_mod.save_operation_state_snapshot,
                ) as dl_conflict_spy:
                    st2, b2 = _http_req(f"{base}/api/engine/deploy", post_h, {"image": "lscr.io/linuxserver/qbittorrent:latest", "waitTimeoutSec": 0.05})
                    self.assertEqual(dl_conflict_spy.call_count, 0)
                self.assertEqual((st2, b2["errorCode"], b2["activeOperation"]["operationId"]), (429, "ENGINE_OP_BUSY", b1["operationId"]))
                self.assertFalse(any(o.get("operationStatus") == "failed" for o in qb.list_engine_operations()))

                st_status, b_status = _http_req(f"{base}/api/status?filter=all", get_h)
                self.assertEqual(st_status, 200)
                self.assertTrue(any(o["operationId"] == b1["operationId"] for o in b_status["operations"]))
                pull_release.set()

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st_op, b_op = _http_req(f"{base}/api/engine/operations?id={b1['operationId']}", get_h)
                    if st_op == 200 and b_op.get("operationStatus") == "succeeded":
                        break
                    time.sleep(0.02)
                self.assertEqual(b_op.get("operationStatus"), "succeeded")
            finally:
                pull_release.set()
                srv.shutdown()
                srv.server_close()
                qb.close()

            # Startup reconciliation marks prior running records as interrupted
            rec_st = root / "rec-st"
            rec_st.mkdir(parents=True)
            atomic_write_private_json(
                rec_st / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "dl-op-123456abcdef",
                            "kind": "engine_deploy",
                            "target": "img:1",
                            "operationStatus": "running",
                            "stage": "拉取受管引擎镜像",
                            "progressMode": "determinate",
                            "percent": 33.0,
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                        }
                    ],
                },
                mode=0o600,
            )
            qb_rec = self._make_backend(provider_id="qbittorrent", state_dir=rec_st, pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), cmd_runner=fake_cmd)
            try:
                ops = qb_rec.list_engine_operations()
                self.assertEqual(len(ops), 1)
                self.assertEqual((ops[0]["operationStatus"], ops[0]["errorCode"], ops[0]["percent"]), ("interrupted", "INTERRUPTED_BY_RESTART", None))
            finally:
                qb_rec.close()

    def test_idle_io_hardening_legacy_detection_and_motrix_settings_preservation(self) -> None:
        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            daemon_json, ip_fwd, nat_state = root / "daemon.json", root / "ip_forward", root / "nat.json"
            daemon_json.write_text('{"iptables": false}', encoding="utf-8")
            ip_fwd.write_text("1\n", encoding="utf-8")

            containers: dict[str, dict[str, Any]] = {
                "xiaomi-hub-qbittorrent": {
                    "State": {"Running": True, "Status": "running"},
                    "Config": {"Image": "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474", "Labels": {MANAGED_CONTAINER_LABEL_KEY: "true", MANAGED_PROVIDER_LABEL_KEY: "qbittorrent"}},
                    "HostConfig": {"Tmpfs": {}},
                },
                "xiaomi-hub-motrix": {
                    "State": {"Running": True, "Status": "running"},
                    "Config": {"Image": "ghcr.io/agalwood/motrix-server:2.0.0-beta.40", "Labels": {MANAGED_CONTAINER_LABEL_KEY: "true", MANAGED_PROVIDER_LABEL_KEY: "motrix"}},
                    "HostConfig": {"Tmpfs": {"/tmp": "rw,noexec,nosuid,size=64m"}},
                },
            }
            cmd_log: list[list[str]] = []

            def fake_cmd(argv: list[str], _t: float = 10.0) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                if argv[0] == "/data/docker/docker":
                    sub = argv[1]
                    if sub == "version":
                        return 0, "20.10.17\n", ""
                    reply = _fake_container_command(argv, containers)
                    if reply is not None:
                        return reply
                return 0, "", ""

            qb_cfg, mx_cfg = root / "qb-cfg", root / "mx-cfg"
            (qb_cfg / "qBittorrent").mkdir(parents=True)
            (qb_cfg / "qBittorrent" / "qBittorrent.conf").write_text(
                "[BitTorrent]\nSession\\DefaultSavePath=/nas-data/\nSession\\Port=7309\n\n[LegalNotice]\nAccepted=true\n\n[Preferences]\nDownloads\\SavePath=/nas-data/\n",
                encoding="utf-8",
            )
            mx_cfg.mkdir(parents=True)
            original_mx_settings = {
                "version": 13,
                "engine": {"rpcSecret": "keep-secret", "listenPort": 6881, "sessionSaveInterval": 15, "sqlite3Persistence": True},
                "app": {"defaultSaveDir": "/downloads", "theme": "system"},
                "bridge": {"instanceId": "inst-keep"},
            }
            (mx_cfg / "settings.json").write_text(json.dumps(original_mx_settings), encoding="utf-8")

            qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=qb_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3))
            mx = self._make_backend(provider_id="motrix", state_dir=root / "mx-st", pool_mount=pool_mount, owner_id="u10001", driver=StubDownloadDriver(), engine_config_dir=mx_cfg, data_partition_probe_path=root, nat_state_file=nat_state, docker_daemon_json=daemon_json, ip_forward_file=ip_fwd, cmd_runner=fake_cmd, disk_usage_fn=lambda _p: DiskUsage(4 * 1024**3, 0, 2 * 1024**3))
            try:
                # Read-only status detects legacy containers without stopping/recreating them
                cmd_log.clear()
                qb_idle = qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]
                mx_idle = mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]
                self.assertEqual((qb_idle["applied"], qb_idle["needsRedeploy"], qb_idle["configSynced"], qb_idle["containerHardened"]), (False, True, False, False))
                self.assertEqual((mx_idle["applied"], mx_idle["needsRedeploy"], mx_idle["configSynced"], mx_idle["containerHardened"]), (False, True, False, False))
                self.assertFalse(any(c[1] in ("stop", "rm", "run") for c in cmd_log if c[0] == "/data/docker/docker"))

                with mock.patch.object(dl_mod, "resolve_data_owner_ids", return_value=(10002, 10001)):
                    # Corrupt settings.json aborts safely and restarts running Motrix container
                    (mx_cfg / "settings.json").write_text("{broken", encoding="utf-8")
                    cmd_log.clear()
                    with self.assertRaises(SecurityBoundaryError) as bad_mx:
                        mx.deploy_managed_engine()
                    self.assertEqual(bad_mx.exception.code, "CORRUPTED_ENGINE_CONFIG")
                    self.assertEqual([c[1] for c in cmd_log if c[0] == "/data/docker/docker" and c[1] in ("stop", "rm", "run", "start")], ["stop", "start"])
                    self.assertTrue(containers["xiaomi-hub-motrix"]["State"]["Running"])

                    # Valid redeploy updates only sessionSaveInterval=3600 and preserves all other Motrix fields
                    (mx_cfg / "settings.json").write_text(json.dumps(original_mx_settings), encoding="utf-8")
                    self.assertTrue(mx.deploy_managed_engine()["ok"])
                    mx_after = json.loads((mx_cfg / "settings.json").read_text(encoding="utf-8"))
                    self.assertEqual(mx_after["engine"]["sessionSaveInterval"], 3600)
                    self.assertEqual(mx_after["engine"]["rpcSecret"], "keep-secret")
                    self.assertEqual(mx_after["engine"]["listenPort"], 6881)
                    self.assertEqual(mx_after["app"]["defaultSaveDir"], "/downloads")
                    self.assertEqual(mx_after["bridge"]["instanceId"], "inst-keep")
                    self.assertTrue(mx.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])

                    # Redeploy qBittorrent preserves existing Session\Port while applying idle paths & disabling stats interval
                    self.assertTrue(qb.deploy_managed_engine()["ok"])
                    qb_after = (qb_cfg / "qBittorrent" / "qBittorrent.conf").read_text(encoding="utf-8")
                    self.assertIn("Session\\Port=7309", qb_after)
                    self.assertIn(f"Session\\DefaultSavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_after)
                    self.assertIn("Session\\SaveStatisticsInterval=0", qb_after)
                    self.assertIn(f"Downloads\\SavePath={dl_mod.QB_IDLE_SAVE_PATH}", qb_after)
                    self.assertTrue(qb.get_managed_engine_status()["managedEngine"]["idleIoHardening"]["applied"])
            finally:
                qb.close()
                mx.close()

    def test_motrix_magnet_followedby_cleanup_and_rebind(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            existing = media_dir / "existing.mkv"
            existing.write_bytes(b"keep-me")
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            rpc_actions: list[tuple[str, Any]] = []
            seq = [0]

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, st: int, body: bytes) -> None:
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    if self.headers.get("Authorization") != "Bearer mx-op-tok":
                        return self._send(401, b'{"error":"unauthorized"}')
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    req_obj = json.loads(raw_body.decode("utf-8"))
                    args = list(req_obj.get("args") or [])
                    if raw_p.startswith("/rpc/command/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                        rpc_actions.append((ch, args[0] if args else None))
                        if ch == "command:createTask":
                            seq[0] += 1
                            sp = args[0]
                            tid = f"mtx-{seq[0]}"
                            payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                            uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                            btih = dl_mod._extract_btih_hex(uri) or ""
                            motrix_tasks[tid] = {
                                "id": tid,
                                "type": "magnet" if btih else "direct",
                                "kind": "bt" if btih else "direct",
                                "infoHash": btih,
                                "saveDir": sp["saveDir"],
                                "status": "downloading",
                                "transitionPhase": "following" if btih else "idle",
                                "totalBytes": 0 if btih else 1024,
                                "downloadedBytes": 0,
                                "downloadSpeed": 0,
                            }
                            return self._send(200, json.dumps({"outcome": "created", "gid": tid, "taskId": tid}).encode("utf-8"))
                        if ch == "command:pauseTask" and args[0] in motrix_tasks:
                            motrix_tasks[args[0]]["status"] = "paused"
                        if ch == "command:removeTask":
                            motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                        return self._send(200, b'{"ok":true}')
                    if raw_p.startswith("/rpc/query/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                        if ch == "query:listTasks":
                            return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                        tid = str(args[0])
                        if ch == "query:getTaskDetail":
                            return self._send(200, json.dumps(motrix_tasks.get(tid)).encode("utf-8"))
                        if ch == "query:getTaskFiles":
                            return self._send(200, json.dumps(motrix_files.get(tid, [])).encode("utf-8"))
                    self._send(404, b"")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            now = [1000]
            mx_drv = MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file)
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-st",
                pool_mount=pool_mount,
                driver=mx_drv,
                wall_clock=lambda: now[0],
            )

            with self.subTest("direct_delete_removes_split_bt_task_and_partial_files"):
                btih1 = "aa11" * 10
                t1 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih1}&dn=MoviePack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                bt_dir = media_dir / btih1
                bt_dir.mkdir()
                (bt_dir / "meta.dat").write_bytes(b"tmp")
                unrelated = bt_dir / "personal.txt"
                unrelated.write_bytes(b"personal file")
                torrent_meta = media_dir / f"{btih1}.torrent"
                torrent_meta.write_bytes(b"d8:announce0:e")
                pack_dir = media_dir / "MoviePack"
                pack_dir.mkdir()
                part_file = pack_dir / "part.mkv"
                part_aria2 = pack_dir / "part.mkv.aria2"
                part_file.write_bytes(b"partial-bt")
                part_aria2.write_bytes(b"aria2-ctrl")
                motrix_tasks["mtx-bt-1"] = {
                    "id": "mtx-bt-1",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih1,
                    "saveDir": str(media_dir),
                    "diskPath": str(bt_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 2048,
                    "downloadedBytes": 512,
                    "downloadSpeed": 128,
                }
                (pack_dir / "done").write_bytes(b"complete")
                (pack_dir / "unknown").write_bytes(b"unknown")
                motrix_files["mtx-bt-1"] = [
                    {"path": "MoviePack/done", "size": 8, "completedBytes": 8},
                    {"path": "MoviePack/unknown", "size": 8},
                    {"index": 0, "path": "MoviePack/part.mkv", "size": 2048, "selected": True, "completedBytes": 512}
                ]

                rpc_actions.clear()
                del_res = mx.mutate_task(task_id=t1["id"], action="delete", delete_with_files=True)
                self.assertEqual(del_res["deletedTaskId"], t1["id"])
                self.assertEqual(motrix_tasks, {})
                removed_ids = {p["taskId"] for ch, p in rpc_actions if ch == "command:removeTask"}
                self.assertEqual(removed_ids, {"mtx-1", "mtx-bt-1"})
                self.assertFalse(part_file.exists())
                self.assertFalse(part_aria2.exists())
                self.assertEqual((pack_dir / "done").read_bytes(), b"complete")
                self.assertEqual((pack_dir / "unknown").read_bytes(), b"unknown")
                self.assertFalse(torrent_meta.exists())
                self.assertEqual(unrelated.read_bytes(), b"personal file")
                self.assertTrue((bt_dir / "meta.dat").exists())
                self.assertEqual(existing.read_bytes(), b"keep-me")

            with self.subTest("status_rebinds_followed_bt_task_and_routes_actions"):
                now[0] += 60
                btih2 = "bb22" * 10
                t2 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih2}&dn=FollowedPack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertEqual(mx._state["tasks"][0]["engineGid"], "mtx-2")
                motrix_tasks["mtx-bt-2"] = {
                    "id": "mtx-bt-2",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih2,
                    "saveDir": str(media_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 4096,
                    "downloadedBytes": 1024,
                    "downloadSpeed": 512,
                }
                motrix_files["mtx-bt-2"] = [
                    {"index": 0, "path": "FollowedPack/video.bin", "size": 4096, "selected": True, "completedBytes": 1024}
                ]
                rpc_actions.clear()
                status = mx.get_status()
                self.assertEqual(status["tasks"][0]["percent"], 25)
                self.assertEqual(mx._state["tasks"][0]["engineGid"], "mtx-bt-2")
                self.assertNotIn("mtx-2", motrix_tasks)
                self.assertIn("mtx-bt-2", motrix_tasks)
                rpc_actions.clear()
                mx.mutate_task(task_id=t2["id"], action="pause")
                mx.mutate_task(task_id=t2["id"], action="resume")
                self.assertIn(("command:pauseTask", "mtx-bt-2"), rpc_actions)
                self.assertIn(("command:resumeTask", "mtx-bt-2"), rpc_actions)
                mx.mutate_task(task_id=t2["id"], action="delete", delete_with_files=False)

            with self.subTest("post_delete_watch_catches_late_bt_task_and_readd_clears_watch"):
                now[0] += 60
                btih3 = "cc33" * 10
                t3 = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih3}&dn=LateAdopted",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                mx.mutate_task(task_id=t3["id"], action="delete", delete_with_files=True)
                watch_gid = f"{dl_mod.MOTRIX_BTIH_WATCH_PREFIX}{btih3}"
                self.assertTrue(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))

                late_dir = media_dir / "LateAdopted"
                late_dir.mkdir()
                late_file = late_dir / "late.bin"
                late_aria2 = late_dir / "late.bin.aria2"
                late_file.write_bytes(b"")
                late_aria2.write_bytes(b"aria")
                motrix_tasks["mtx-bt-late"] = {
                    "id": "mtx-bt-late",
                    "type": "bt",
                    "kind": "bt",
                    "infoHash": btih3,
                    "saveDir": str(media_dir),
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "totalBytes": 1024,
                    "downloadedBytes": 0,
                    "downloadSpeed": 0,
                }
                motrix_files["mtx-bt-late"] = [
                    {"index": 0, "path": "LateAdopted/late.bin", "size": 1024, "selected": True, "completedBytes": 0}
                ]
                mx.get_status()
                self.assertNotIn("mtx-bt-late", motrix_tasks)
                self.assertFalse(late_file.exists())
                self.assertFalse(late_aria2.exists())
                self.assertFalse(late_dir.exists())

                t3_readd = mx.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{btih3}&dn=LateAdopted",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertFalse(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))
                readd_gid = mx._state["tasks"][0]["engineGid"]
                motrix_tasks[readd_gid]["type"] = "bt"
                motrix_tasks[readd_gid]["downloadedBytes"] = 256
                motrix_tasks[readd_gid]["totalBytes"] = 1024
                after_readd = mx.get_status()
                self.assertEqual(len(after_readd["tasks"]), 1)
                self.assertEqual(after_readd["tasks"][0]["id"], t3_readd["id"])
                self.assertIn(readd_gid, motrix_tasks)

    def test_motrix_http_incomplete_temp_and_dedup_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            existing_iso = media_dir / "file.iso"
            existing_iso.write_bytes(b"existing-iso")
            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            seq = [0]

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, st: int, body: bytes) -> None:
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    req_obj = json.loads(raw_body.decode("utf-8"))
                    args = list(req_obj.get("args") or [])
                    if raw_p.startswith("/rpc/command/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                        if ch == "command:createTask":
                            seq[0] += 1
                            sp = args[0]
                            tid = f"mx-http-{seq[0]}"
                            dedup_name = f"file ({seq[0]}).iso"
                            dedup_disk = Path(sp["saveDir"]) / f"{dedup_name}.motrix"
                            motrix_tasks[tid] = {
                                "id": tid,
                                "type": "direct",
                                "kind": "direct",
                                "saveDir": sp["saveDir"],
                                "diskPath": str(dedup_disk),
                                "finalName": dedup_name,
                                "status": "downloading",
                                "transitionPhase": "idle",
                                "totalBytes": 4096,
                                "downloadedBytes": 0,
                                "downloadSpeed": 0,
                            }
                            # Motrix strips `.motrix` in query:getTaskFiles display paths.
                            motrix_files[tid] = [
                                {"index": 0, "path": dedup_name, "size": 4096, "selected": True, "completedBytes": 0}
                            ]
                            return self._send(200, json.dumps({"outcome": "created", "gid": tid, "taskId": tid}).encode("utf-8"))
                        if ch == "command:pauseTask" and args[0] in motrix_tasks:
                            motrix_tasks[args[0]]["status"] = "paused"
                        if ch == "command:removeTask":
                            motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                        return self._send(200, b'{"ok":true}')
                    if raw_p.startswith("/rpc/query/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                        if ch == "query:listTasks":
                            return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                        tid = str(args[0])
                        if ch == "query:getTaskDetail":
                            return self._send(200, json.dumps(motrix_tasks.get(tid)).encode("utf-8"))
                        if ch == "query:getTaskFiles":
                            return self._send(200, json.dumps(motrix_files.get(tid, [])).encode("utf-8"))
                    self._send(404, b"")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-http",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file),
            )

            temp_motrix = media_dir / "file (1).iso.motrix"
            temp_aria2 = media_dir / "file (1).iso.motrix.aria2"

            t_keep = mx.create_task(
                source_uri="https://93.184.216.34/file.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            temp_motrix.write_bytes(b"")
            temp_aria2.write_bytes(b"aria-seg")
            mx.mutate_task(task_id=t_keep["id"], action="delete", delete_with_files=False)
            self.assertTrue(temp_motrix.exists())
            self.assertTrue(temp_aria2.exists())
            self.assertEqual(existing_iso.read_bytes(), b"existing-iso")

            t_del = mx.create_task(
                source_uri="https://93.184.216.34/file.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            temp_motrix_2 = media_dir / "file (2).iso.motrix"
            temp_aria2_2 = media_dir / "file (2).iso.motrix.aria2"
            temp_motrix_2.write_bytes(b"")
            temp_aria2_2.write_bytes(b"aria-seg-2")
            mx.mutate_task(task_id=t_del["id"], action="delete", delete_with_files=True)
            self.assertFalse(temp_motrix_2.exists())
            self.assertFalse(temp_aria2_2.exists())
            self.assertTrue(temp_motrix.exists())
            self.assertEqual(existing_iso.read_bytes(), b"existing-iso")
            self.assertFalse(mx._task_cleanup_manifest_file(t_del["id"]).exists())
            self.assertFalse(mx._task_snapshot_file(t_del["id"]).exists())

    def test_qbittorrent_async_magnet_pending_and_multifile_partial_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            keep_existing = media_dir / "keep.mkv"
            keep_existing.write_bytes(b"keep-existing")

            async_btih = "dd44" * 10
            multi_btih = "ee55" * 10
            qb_state: dict[str, Any] = {
                "pending": {async_btih},
                "ready": set(),
                "torrents": {},
                "files": {},
                "deleted_hashes": [],
            }

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, st: int, body: bytes, ctype: str = "application/json") -> None:
                    self.send_response(st)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        tag_q = (qs.get("tag") or [""])[0]
                        h_q = (qs.get("hashes") or [""])[0]
                        if tag_q:
                            rows = [r for h, r in qb_state["torrents"].items()
                                    if h in qb_state["ready"] and tag_q == r.get("tags")]
                            return self._send(200, json.dumps(rows).encode("utf-8"))
                        if h_q:
                            requested = [p.lower() for p in h_q.split("|") if p]
                            if qb_state.get("unreachable_hash") in requested:
                                self.close_connection = True
                                return
                            rows = []
                            for h_norm in requested:
                                if h_norm in qb_state["pending"] - qb_state["ready"]:
                                    continue
                                row = qb_state["torrents"].get(h_norm)
                                if row:
                                    rows.append(row)
                            return self._send(200, json.dumps(rows).encode("utf-8"))
                        return self._send(200, json.dumps(list(qb_state["torrents"].values())).encode("utf-8"))
                    if parsed.path == "/api/v2/torrents/files":
                        h = (qs.get("hash") or [""])[0].lower()
                        return self._send(200, json.dumps(qb_state["files"].get(h, [])).encode("utf-8"))
                    self._send(404, b"")

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    form = urllib.parse.parse_qs(raw_body.decode("utf-8"))
                    if raw_p == "/api/v2/torrents/add":
                        urls = (form.get("urls") or [""])[0]
                        tag = (form.get("tags") or [""])[0]
                        pending = next((h for h in qb_state["pending"] if h in urls.lower()), None)
                        if pending:
                            qb_state["torrents"][pending] = {
                                "hash": pending,
                                "name": "AsyncMagnet",
                                "tags": tag,
                                "progress": 0.0,
                                "size": 1000,
                                "amount_left": 1000,
                                "save_path": str(media_dir),
                                "state": "metaDL",
                            }
                            return self._send(
                                202,
                                json.dumps({
                                    "success_count": 0,
                                    "failure_count": 0,
                                    "pending_count": 1,
                                    "added_torrent_ids": [],
                                }).encode("utf-8"),
                            )
                        return self._send(
                            200,
                            json.dumps({
                                "success_count": 1,
                                "failure_count": 0,
                                "pending_count": 0,
                                "added_torrent_ids": [multi_btih],
                            }).encode("utf-8"),
                        )
                    if raw_p == "/api/v2/torrents/stop":
                        for h in (form.get("hashes") or [""])[0].split("|"):
                            if h in qb_state["torrents"] and qb_state.get("honor_stop", True):
                                qb_state["torrents"][h]["state"] = "stoppedDL"
                                if "at_stop" in qb_state:
                                    qb_state["files"][h] = qb_state.pop("at_stop")
                                if qb_state.pop("complete_at_stop", False):
                                    qb_state["torrents"][h].update(state="stoppedUP", progress=1, amount_left=0)
                                if qb_state.get("disconnect_after_stop"):
                                    qb_state["unreachable_hash"] = h
                        return self._send(200, b"Ok.", "text/plain")
                    if raw_p == "/api/v2/torrents/delete":
                        if qb_state.get("refuse_delete"):
                            return self._send(503, b"busy")
                        for h in (form.get("hashes") or [""])[0].split("|"):
                            if h:
                                qb_state["deleted_hashes"].append(h)
                                qb_state["torrents"].pop(h.lower(), None)
                                if qb_state.pop("lose_delete_ack", False):
                                    qb_state["unreachable_hash"] = h
                                    self.close_connection = True
                                    return
                        return self._send(200, b"Ok.", "text/plain")
                    self._send(404, b"")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            qb_drv = QbittorrentWebApiDriver(api_url=base_url, poll_attempts=1, poll_interval_sec=0.0)
            qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)

            with self.subTest("async_magnet_returns_pending_tag_and_cancels_after_arrival"):
                t_async = qb.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{async_btih}&dn=AsyncMagnet",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertTrue(qb._state["tasks"][0]["engineGid"].startswith("pending-tag:xmhub-"))
                # A known hash is still fetching metadata, and the pending sibling
                # could resolve to it. Stop A before hiding it; do not delete the shared hash yet.
                meta = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}&dn=Meta",
                                      save_path="/nas/pool0/u10001/data/MediaLibrary")
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "metaDL",
                                                    "save_path": str(media_dir)}
                qb_state["honor_stop"] = False
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    qb.mutate_task(task_id=meta["id"], action="delete", delete_with_files=True)
                self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
                self.assertIn(meta["id"], [t["id"] for t in qb.get_status()["tasks"]])
                qb_state["honor_stop"] = True
                deferred = qb.mutate_task(task_id=meta["id"], action="delete", delete_with_files=False)
                self.assertTrue(deferred["deferredEngineCancel"])
                self.assertNotIn("fileCleanupSkipped", deferred)
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "stoppedDL")
                self.assertNotIn(multi_btih, qb_state["deleted_hashes"])
                del_async = qb.mutate_task(task_id=t_async["id"], action="delete", delete_with_files=True)
                self.assertTrue(del_async.get("deferredEngineCancel"))
                self.assertNotIn("fileCleanupSkipped", del_async)

                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertIn(async_btih, qb_state["deleted_hashes"])
                self.assertNotIn(async_btih, qb_state["torrents"])
                self.assertEqual(qb._state.get("cancelledPending") or [], [])

            # Same delete request, with only the cleanup manifest write failing.
            # The API distinguishes a known downgrade from a still-pending cleanup.
            ui = root / "delete-ui"
            ui.mkdir()
            (ui / "index.html").write_text('<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">')
            api = DownloadHTTPServer(("127.0.0.1", 0), backend=qb, ui_dir=ui, user_id="u10001", trusted_proxy=True)
            start_test_server(api)
            self.addCleanup(api.server_close)
            self.addCleanup(api.shutdown)
            base, _, headers = _bootstrap_http_tokens(api.server_address[1], "qbittorrent")
            target = "/nas/pool0/u10001/data/MediaLibrary"
            for fault in (errno.ENOSPC, errno.EACCES, None):
                with self.subTest(cleanup_manifest_write=fault):
                    qb_state["ready"].discard(async_btih)
                    pending = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}", save_path="/nas/pool0/u10001/data/Elsewhere")
                    known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                    part = media_dir / f"partial-{fault}.bin"
                    part.write_bytes(b"half")
                    qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading",
                        "save_path": str(media_dir), "progress": .5, "size": 8, "amount_left": 4}
                    qb_state["files"][multi_btih] = [{"name": part.name, "size": 8, "progress": .5}]
                    def write(path, *args, **kwargs):
                        if fault and path == qb._task_cleanup_manifest_file(known["id"]):
                            raise OSError(fault, "synthetic manifest write failure")
                        return atomic_write_private_bytes(path, *args, **kwargs)
                    with mock.patch.object(dl_mod, "atomic_write_private_bytes", write):
                        status, result = _http_req(f"{base}/api/tasks/action", headers, {
                            "taskId": known["id"], "action": "delete", "deleteWithFiles": True, "expectedCompleted": False})
                    qb_state["ready"].add(async_btih)
                    qb.get_status()
                    qb.mutate_task(task_id=pending["id"], action="delete")
                    self.assertEqual(status, 200)
                    self.assertTrue(result["deferredEngineCancel"])
                    self.assertNotIn(multi_btih, qb_state["torrents"])
                    self.assertEqual(part.read_bytes() if part.exists() else None, b"half" if fault else None)
                    if fault:
                        self.assertIs(result.get("fileCleanupSkipped"), True)
                    else:
                        self.assertNotIn("fileCleanupSkipped", result)

            # Deleting a second local record for the same torrent keeps the owner's files, too.
            qb_state["ready"].discard(async_btih)
            owner = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
            shared = media_dir / "shared-by-alias.bin"
            shared.write_bytes(b"half")
            qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading",
                "save_path": str(media_dir), "progress": .5, "size": 8, "amount_left": 4}
            qb_state["files"][multi_btih] = [{"name": shared.name, "size": 8, "progress": .5}]
            duplicate = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent", save_path=target)
            qb_state["torrents"][async_btih]["hash"] = multi_btih
            qb_state["ready"].add(async_btih)
            _, result = _http_req(f"{base}/api/tasks/action", headers, {
                "taskId": duplicate["id"], "action": "delete", "deleteWithFiles": True})
            self.assertIs(result.get("fileCleanupSkipped"), True)
            self.assertIn(owner["id"], [row["id"] for row in qb.get_status()["tasks"]])
            self.assertEqual(shared.read_bytes(), b"half")
            self.assertIn(multi_btih, qb_state["torrents"])
            qb.mutate_task(task_id=owner["id"], action="delete")

            with self.subTest("late_hash_stops_before_sibling_and_retry_uses_first_file_identities"):
                qb_state["pending"].add(multi_btih)
                qb_state["ready"].clear()
                qb_state["deleted_hashes"].clear()
                target = "/nas/pool0/u10001/data/MediaLibrary"
                first = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}", save_path=target)
                (media_dir.parent / "Sibling").mkdir()
                sibling = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}",
                                         save_path="/nas/pool0/u10001/data/Sibling")
                qb.mutate_task(task_id=first["id"], action="delete", delete_with_files=True)
                names = ("changed", "unchanged", "later-sidecar", "stop-changed")
                for name in names:
                    (media_dir / name).write_bytes(b"first")
                sidecar = media_dir / "changed.!qB"
                sidecar.write_bytes(b"first")
                stop_sidecar = media_dir / "stop-changed.!qB"
                stop_sidecar.write_bytes(b"first")
                qb_state["files"][async_btih] = [{"name": n, "size": 10, "progress": 0.5} for n in names]
                qb_state["ready"].add(async_btih)
                # Resolving the hash doesn't imply an engine is still reachable,
                # nor does a successful stop response imply the engine has stopped.
                qb_state["unreachable_hash"] = async_btih
                qb.get_status()
                del qb_state["unreachable_hash"]
                qb_state["honor_stop"] = False
                qb.get_status()
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "metaDL")
                self.assertFalse(qb_state["deleted_hashes"])
                qb_state["honor_stop"] = True
                qb_state["disconnect_after_stop"] = True
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "stoppedDL")
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "metaDL")
                self.assertFalse(qb_state["deleted_hashes"])
                del qb_state["disconnect_after_stop"], qb_state["unreachable_hash"]
                for path in (media_dir / "stop-changed", stop_sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                qb_state["refuse_delete"] = True
                qb_state["ready"].add(multi_btih)
                qb.get_status()
                for path in (media_dir / "changed", sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                (media_dir / "later-sidecar.!qB").write_bytes(b"new")
                qb_state["refuse_delete"] = False
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertEqual(qb_state["deleted_hashes"], [async_btih])
                self.assertEqual([(media_dir / "changed").read_bytes(), sidecar.read_bytes(),
                                  (media_dir / "later-sidecar.!qB").read_bytes()], [b"later", b"later", b"new"])
                self.assertEqual((media_dir / "stop-changed").read_bytes(), b"later")
                self.assertEqual(stop_sidecar.read_bytes(), b"later")
                self.assertFalse((media_dir / "unchanged").exists())
                self.assertFalse((media_dir / "later-sidecar").exists())
                qb.mutate_task(task_id=sibling["id"], action="delete")
                qb_state["pending"].discard(multi_btih)

            # The engine removed the record before the network dropped. Retrying
            # (including startup) must use the stopped selection, not the first read.
            for restart, whole_done in ((False, False), (True, False), (True, True)):
                with self.subTest(lost_delete_ack=True, restart=restart, complete=whole_done):
                    qb_state["ready"].discard(async_btih)
                    task = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}",
                                          save_path="/nas/pool0/u10001/data/MediaLibrary")
                    qb.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                    names = [f"{task['id']}-{suffix}" for suffix in ("done", "unknown", "absent", "off", "partial", "collision")]
                    for name in names:
                        for leaf in (name, name + ".!qB"):
                            (media_dir / leaf).write_bytes(b"unchanged!")
                    rows = [{"name": n, "size": 10, "progress": .5} for n in names]
                    # A torrent payload can have the exact name of another file's inferred sidecar.
                    collision = {"name": names[-1] + ".!qB", "size": 10}
                    if restart:
                        (media_dir / names[-1]).write_bytes(b"")
                        rows[-1]["progress"] = 0  # no independent evidence the task wrote this placeholder
                    excluded = {"name": names[-2] + ".!qB", "size": 10, "progress": 1, "priority": 0}
                    qb_state["files"][async_btih] = [*rows, {**collision, "priority": 0}, excluded]
                    qb_state["at_stop"] = ([{**row, "progress": 1} for row in rows] if whole_done else
                        [{**rows[0], "progress": 1}, {"name": names[1], "size": 10},
                         {**rows[3], "priority": 0}, *rows[4:], collision if restart else {**collision, "progress": 1}])
                    qb_state["at_stop"].append(excluded)
                    qb_state.update(lose_delete_ack=True, complete_at_stop=whole_done)
                    qb_state["ready"].add(async_btih)
                    qb.get_status()
                    self.assertNotIn(async_btih, qb_state["torrents"])
                    self.assertTrue(qb._state["cancelledPending"])
                    if restart:
                        qb.close()
                    del qb_state["unreachable_hash"]
                    if restart:
                        qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st",
                                             pool_mount=pool_mount, driver=qb_drv)
                    else:
                        qb.get_status()
                    self.assertFalse(qb._state["cancelledPending"])
                    for n in names:
                        for leaf in (n, n + ".!qB"):
                            keep = (whole_done or n in names[:4] or leaf in (collision["name"], excluded["name"])
                                    or (restart and leaf == names[-1]))
                            self.assertEqual((media_dir / leaf).exists(), keep, leaf)

            # A genuine sidecar can attest to a new empty placeholder; a torrent
            # payload with that name cannot, whether selected or not, in either order.
            for priority, reverse in ((0, False), (1, False), (1, True)):
                with self.subTest(explicit_sidecar_priority=priority, reversed_rows=reverse):
                    task = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}",
                                          save_path="/nas/pool0/u10001/data/MediaLibrary")
                    base = media_dir / task["id"]
                    named = base.with_suffix(".!qB")
                    base.write_bytes(b"")
                    named.write_bytes(b"explicit")
                    rows = [{"name": base.name, "size": 10, "progress": 0},
                            {"name": named.name, "size": 16, "progress": .5 if priority else 1, "priority": priority}]
                    qb_state["files"][multi_btih] = rows[::-1] if reverse else rows
                    qb_state["torrents"][multi_btih] = {"state": "stoppedDL", "save_path": str(media_dir)}
                    self.assertEqual(qb_drv.query_task_completion(multi_btih)["totalBytes"], 26 if priority else 10)
                    reply = qb.mutate_task(task_id=task["id"], action="delete", delete_with_files=True)
                    self.assertEqual(reply.get("unverifiedFilesKept"), 1)
                    self.assertEqual(base.read_bytes(), b"")
                    self.assertEqual(named.exists(), not priority)
                    if not priority:
                        self.assertEqual(named.read_bytes(), b"explicit")

            with self.subTest("unresolved_url_preserves_known_task_scope_and_completion_confirmation"):
                target = "/nas/pool0/u10001/data/MediaLibrary"
                known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                payload = media_dir / "shared-part"
                sidecar = media_dir / "shared-part.!qB"
                payload.write_bytes(b"first"); sidecar.write_bytes(b"first")
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "uploading",
                                                     "size": 10, "amount_left": 0, "progress": 1,
                                                     "save_path": str(media_dir)}
                qb_state["files"][multi_btih] = [{"name": payload.name, "size": 10, "progress": 1}]
                qb_state["ready"].discard(async_btih)
                qb_state["deleted_hashes"].clear()
                alias = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent",
                                       save_path="/nas/pool0/u10001/data/Sibling")
                with self.assertRaises(SecurityBoundaryError) as conflict:
                    qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True,
                                   expected_completed=False)
                self.assertEqual(conflict.exception.code, "DELETE_SCOPE_CHANGED")
                self.assertIn(known["id"], [t["id"] for t in qb.get_status()["tasks"]])
                qb_state["torrents"][multi_btih].update(state="downloading", amount_left=5, progress=.5)
                qb_state["files"][multi_btih][0]["progress"] = .5
                for name in ("keep-off", "remove-on"):
                    qb_state["files"][multi_btih].append({"name": name, "size": 10, "progress": .5})
                    for leaf in (name, name + ".!qB"):
                        (media_dir / leaf).write_bytes(b"first")
                qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True)
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "downloading")
                qb_state["files"][multi_btih][1]["priority"] = 0
                for path in (payload, sidecar):
                    old = path.stat()
                    temp = media_dir / "replacement"
                    temp.write_bytes(b"later")
                    os.utime(temp, ns=(old.st_atime_ns, old.st_mtime_ns))
                    temp.replace(path)
                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertIn(multi_btih, qb_state["deleted_hashes"])
                self.assertEqual((payload.read_bytes(), sidecar.read_bytes()), (b"later", b"later"))
                for name in ("keep-off", "remove-on"):
                    for leaf in (name, name + ".!qB"):
                        self.assertEqual((media_dir / leaf).exists(), name == "keep-off")
                qb.mutate_task(task_id=alias["id"], action="delete")

            with self.subTest("unwritable_capture_slot_downgrades_to_record_only"):
                qb_state["ready"].discard(async_btih)
                t = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{async_btih}",
                                   save_path="/nas/pool0/u10001/data/MediaLibrary")
                qb.mutate_task(task_id=t["id"], action="delete", delete_with_files=True)
                part = media_dir / "denied-part"
                part.write_bytes(b"first")
                qb_state["files"][async_btih] = [{"name": part.name, "size": 10, "progress": .5}]
                qb_state["ready"].add(async_btih)
                permit = qb._task_cleanup_manifest_file(t["id"])
                real_unlink = Path.unlink
                def deny_unlink(path, *args, **kwargs):
                    if path == permit:
                        raise OSError(errno.EACCES, "manifest directory temporarily unwritable")
                    return real_unlink(path, *args, **kwargs)
                with mock.patch.object(Path, "unlink", deny_unlink):
                    qb.get_status()
                self.assertEqual(qb_state["torrents"][async_btih]["state"], "metaDL")
                qb.close()
                qb = self._make_backend(provider_id="qbittorrent", state_dir=root / "qb-st", pool_mount=pool_mount, driver=qb_drv)
                self.assertNotIn(async_btih, qb_state["torrents"])
                self.assertEqual(part.read_bytes(), b"first")

            with self.subTest("unresolved_torrent_url_can_share_the_cancelled_gid"):
                target = "/nas/pool0/u10001/data/MediaLibrary"
                known = qb.create_task(source_uri=f"magnet:?xt=urn:btih:{multi_btih}", save_path=target)
                qb_state["torrents"][multi_btih] = {"hash": multi_btih, "state": "downloading"}
                qb_state["ready"].discard(async_btih)
                qb_state["deleted_hashes"].clear()
                alias = qb.create_task(source_uri=f"https://93.184.216.34/{async_btih}.torrent", save_path=target)
                qb.mutate_task(task_id=known["id"], action="delete", delete_with_files=True)
                qb_state["torrents"][async_btih]["hash"] = multi_btih
                qb_state["ready"].add(async_btih)
                qb.get_status()
                self.assertEqual(qb_state["torrents"][multi_btih]["state"], "downloading")
                self.assertFalse(qb_state["deleted_hashes"])
                qb.mutate_task(task_id=alias["id"], action="delete")

            with self.subTest("multifile_incomplete_cleanup_removes_zero_percent_sidecars_and_parts"):
                t_multi = qb.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{multi_btih}&dn=ShowPack",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                show_dir = media_dir / "ShowPack"
                show_dir.mkdir()
                ep1 = show_dir / "ep1.mkv"
                ep1_qb = show_dir / "ep1.mkv.!qB"
                ep2 = show_dir / "ep2.mkv"
                ep2_qb = show_dir / "ep2.mkv.!qB"
                parts_file = media_dir / f".{multi_btih}.parts"
                ep1.write_bytes(b"ep1-partial")
                ep1_qb.write_bytes(b"ep1-qb")
                ep2.write_bytes(b"")
                ep2_qb.write_bytes(b"")
                parts_file.write_bytes(b"parts-boundary")

                qb_state["torrents"][multi_btih] = {
                    "hash": multi_btih,
                    "name": "ShowPack",
                    "progress": 0.2,
                    "size": 2000,
                    "amount_left": 1600,
                    "save_path": str(media_dir),
                    "state": "downloading",
                }
                (show_dir / "done").write_bytes(b"complete")
                (show_dir / "unknown").write_bytes(b"unknown")
                qb_state["files"][multi_btih] = [
                    {"name": "ShowPack/done", "size": 8, "progress": 1},
                    {"name": "ShowPack/unknown", "size": 8},
                    {"name": "ShowPack/unknown", "size": 8},
                    {"name": "missing", "size": 8},
                    {"name": "keep.mkv", "size": 13},
                    {"name": "ShowPack/ep1.mkv", "size": 1000, "progress": 0.2, "priority": 1},
                    {"name": "ShowPack/ep2.mkv", "size": 1000, "progress": 0.0, "priority": 1},
                ]
                reply = qb.mutate_task(task_id=t_multi["id"], action="delete", delete_with_files=True)
                self.assertEqual(reply.get("unverifiedFilesKept"), 1)
                self.assertFalse(ep1.exists())
                self.assertFalse(ep1_qb.exists())
                self.assertFalse(ep2.exists())
                self.assertFalse(ep2_qb.exists())
                self.assertFalse(parts_file.exists())
                self.assertEqual((show_dir / "done").read_bytes(), b"complete")
                self.assertEqual((show_dir / "unknown").read_bytes(), b"unknown")
                self.assertEqual(keep_existing.read_bytes(), b"keep-existing")

    def test_motrix_orphan_detection_and_one_click_clear(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)
            user_keep = media_dir / "user-keep.mkv"
            user_keep.write_bytes(b"user-keep")
            pre_leftover_iso = media_dir / "leftover.iso"
            pre_leftover_iso.write_bytes(b"user-complete-iso")
            finished_mkv = media_dir / "finished.mkv"
            finished_mkv.write_bytes(b"orphan-completed-file")

            tok_file = root / "mx.tok"
            atomic_write_private_bytes(tok_file, b"mx-op-tok")

            motrix_tasks: dict[str, dict[str, Any]] = {}
            motrix_files: dict[str, list[dict[str, Any]]] = {}
            seq = [0]

            class Handler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, st: int, body: bytes) -> None:
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    if self.headers.get("Authorization") != "Bearer mx-op-tok":
                        return self._send(401, b'{"error":"unauthorized"}')
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    req_obj = json.loads(raw_body.decode("utf-8"))
                    args = list(req_obj.get("args") or [])
                    if raw_p.startswith("/rpc/command/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                        if ch == "command:createTask":
                            seq[0] += 1
                            sp = args[0]
                            tid = f"mtx-tracked-{seq[0]}"
                            payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                            uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                            btih = dl_mod._extract_btih_hex(uri) or ""
                            motrix_tasks[tid] = {
                                "id": tid,
                                "type": "bt" if btih else "direct",
                                "kind": "bt" if btih else "direct",
                                "infoHash": btih,
                                "saveDir": sp["saveDir"],
                                "finalName": "ActivePack",
                                "status": "downloading",
                                "transitionPhase": "idle",
                                "totalBytes": 2048,
                                "downloadedBytes": 256,
                                "downloadSpeed": 64,
                            }
                            return self._send(200, json.dumps({"outcome": "created", "gid": tid, "taskId": tid}).encode("utf-8"))
                        if ch == "command:pauseTask" and args[0] in motrix_tasks:
                            motrix_tasks[args[0]]["status"] = "paused"
                        if ch == "command:removeTask":
                            motrix_tasks.pop(str(args[0].get("taskId") or ""), None)
                        return self._send(200, b'{"ok":true}')
                    if raw_p.startswith("/rpc/query/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                        if ch == "query:listTasks":
                            return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                        tid = str(args[0])
                        if ch == "query:getTaskDetail":
                            return self._send(200, json.dumps(motrix_tasks.get(tid)).encode("utf-8"))
                        if ch == "query:getTaskFiles":
                            return self._send(200, json.dumps(motrix_files.get(tid, [])).encode("utf-8"))
                    self._send(404, b"")

            eng_srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            start_test_server(eng_srv)
            self.addCleanup(eng_srv.server_close)
            self.addCleanup(eng_srv.shutdown)
            eng_url = f"http://127.0.0.1:{eng_srv.server_address[1]}"

            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-orphan-st",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(api_url=eng_url, operator_token_file=tok_file),
            )

            ui_dir = root / "mx-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            http_srv = DownloadHTTPServer(("127.0.0.1", 0), backend=mx, ui_dir=ui_dir, user_id="u10001", trusted_proxy=True)
            start_test_server(http_srv)
            self.addCleanup(http_srv.server_close)
            self.addCleanup(http_srv.shutdown)
            base, get_h, post_h = _bootstrap_http_tokens(http_srv.server_address[1], "motrix")

            # Clean state -> orphanTasks must be empty
            st_empty, payload_empty = _http_req(f"{base}/api/status?filter=all", get_h)
            self.assertEqual(st_empty, 200)
            self.assertEqual(payload_empty["orphanTasks"], [])

            # Tracked active Hub task
            active_btih = "9988" * 10
            mx.create_task(
                source_uri=f"magnet:?xt=urn:btih:{active_btih}&dn=ActivePack",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            active_dir = media_dir / "ActivePack"
            active_dir.mkdir()
            active_ep = active_dir / "ep.mkv"
            active_ep_aria2 = active_dir / "ep.mkv.aria2"
            active_ep.write_bytes(b"active-data")
            active_ep_aria2.write_bytes(b"active-ctrl")
            motrix_files["mtx-tracked-1"] = [
                {"index": 0, "path": "ActivePack/ep.mkv", "size": 2048, "selected": True, "completedBytes": 256}
            ]

            # Untracked orphans (incomplete BT, incomplete HTTP, completed, and soft-removed)
            orphan_btih = "1234" * 10
            orphan_dir = media_dir / "OrphanPack"
            orphan_dir.mkdir()
            orphan_part = orphan_dir / "part.mkv"
            orphan_part_aria2 = orphan_dir / "part.mkv.aria2"
            orphan_part.write_bytes(b"orphan-partial")
            orphan_part_aria2.write_bytes(b"orphan-aria2")
            orphan_torrent = media_dir / f"{orphan_btih}.torrent"
            orphan_torrent.write_bytes(b"d8:announce0:e")
            motrix_tasks["orphan-bt-1"] = {
                "id": "orphan-bt-1",
                "type": "bt",
                "kind": "bt",
                "infoHash": orphan_btih,
                "saveDir": str(media_dir),
                "finalName": "OrphanPack",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 4096,
                "downloadedBytes": 512,
                "downloadSpeed": 1024,
            }
            motrix_files["orphan-bt-1"] = [
                {"index": 0, "path": "OrphanPack/part.mkv", "size": 4096, "selected": True, "completedBytes": 512}
            ]

            orphan_iso_motrix = media_dir / "leftover.iso.motrix"
            orphan_iso_motrix_aria2 = media_dir / "leftover.iso.motrix.aria2"
            orphan_iso_motrix.write_bytes(b"")
            orphan_iso_motrix_aria2.write_bytes(b"http-aria2")
            motrix_tasks["orphan-http-1"] = {
                "id": "orphan-http-1",
                "type": "direct",
                "kind": "direct",
                "infoHash": "",
                "saveDir": str(media_dir),
                "diskPath": str(orphan_iso_motrix),
                "finalName": "leftover.iso",
                "status": "downloading",
                "transitionPhase": "idle",
                "totalBytes": 8192,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }
            motrix_files["orphan-http-1"] = [
                {"index": 0, "path": "leftover.iso", "size": 8192, "selected": True, "completedBytes": 0}
            ]

            motrix_tasks["orphan-done-1"] = {
                "id": "orphan-done-1",
                "type": "direct",
                "kind": "direct",
                "infoHash": "",
                "saveDir": str(media_dir),
                "finalName": "finished.mkv",
                "status": "completed",
                "transitionPhase": "idle",
                "totalBytes": 21,
                "downloadedBytes": 21,
                "downloadSpeed": 0,
            }
            motrix_files["orphan-done-1"] = [
                {"index": 0, "path": "finished.mkv", "size": 21, "selected": True, "completedBytes": 21}
            ]

            motrix_tasks["orphan-gone"] = {
                "id": "orphan-gone",
                "type": "bt",
                "kind": "bt",
                "infoHash": "abcd" * 10,
                "saveDir": str(media_dir),
                "finalName": "RemovedItem",
                "status": "removed",
                "transitionPhase": "idle",
                "totalBytes": 100,
                "downloadedBytes": 0,
                "downloadSpeed": 0,
            }

            st_detected, payload_detected = _http_req(f"{base}/api/status?filter=all", get_h)
            self.assertEqual(st_detected, 200)
            detected_ids = [item["engineTaskId"] for item in payload_detected["orphanTasks"]]
            self.assertEqual(detected_ids, ["orphan-bt-1", "orphan-http-1", "orphan-done-1"])

            st_bad, _ = _http_req(f"{base}/api/tasks/orphans/clear", post_h, {"deleteTempFiles": "yes"})
            self.assertEqual(st_bad, 400)

            st_clr, clr_body = _http_req(f"{base}/api/tasks/orphans/clear", post_h, {"deleteTempFiles": True})
            self.assertEqual(st_clr, 200)
            self.assertTrue(clr_body["ok"])
            self.assertEqual(clr_body["clearedCount"], 3)
            self.assertEqual(clr_body["orphanTasks"], [])
            self.assertEqual(clr_body["cleanedFilesCount"], 4)
            self.assertFalse(clr_body["tempCleanupSkipped"])

            # Tracked task remains active on both Motrix and disk
            self.assertIn("mtx-tracked-1", motrix_tasks)
            self.assertNotIn("orphan-bt-1", motrix_tasks)
            self.assertNotIn("orphan-http-1", motrix_tasks)
            self.assertNotIn("orphan-done-1", motrix_tasks)
            self.assertEqual(active_ep.read_bytes(), b"active-data")
            self.assertEqual(active_ep_aria2.read_bytes(), b"active-ctrl")

            # Orphan temps cleaned while preexisting/completed files stay intact
            self.assertEqual(orphan_part.read_bytes(), b"orphan-partial")
            self.assertFalse(orphan_part_aria2.exists())
            self.assertTrue(orphan_dir.exists())
            self.assertFalse(orphan_torrent.exists())
            self.assertFalse(orphan_iso_motrix.exists())
            self.assertFalse(orphan_iso_motrix_aria2.exists())
            self.assertEqual(user_keep.read_bytes(), b"user-keep")
            self.assertEqual(pre_leftover_iso.read_bytes(), b"user-complete-iso")
            self.assertEqual(finished_mkv.read_bytes(), b"orphan-completed-file")

            # Post-clear 30s watch registered for BT orphan hash
            watch_gid = f"{dl_mod.MOTRIX_BTIH_WATCH_PREFIX}{orphan_btih}"
            self.assertTrue(any(c.get("pendingGid") == watch_gid for c in mx._state.get("cancelledPending") or []))

            # qBittorrent backend without list_engine_tasks reports empty orphanTasks
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-st",
                pool_mount=pool_mount,
                driver=StubDownloadDriver(),
            )
            self.assertEqual(qb.get_status()["orphanTasks"], [])

            # Task API rejects Windows-illegal or case-conflicting new destination segments
            with self.assertRaises(SecurityBoundaryError) as ctx_dl_nul:
                qb.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/NUL",
                )
            self.assertEqual((ctx_dl_nul.exception.code, ctx_dl_nul.exception.status), ("INVALID_SUBFOLDER_NAME", 400))
            with self.assertRaises(SecurityBoundaryError) as ctx_dl_case:
                qb.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/medialibrary",
                )
            self.assertEqual((ctx_dl_case.exception.code, ctx_dl_case.exception.status), ("SUBFOLDER_CASE_CONFLICT", 409))

    def test_backend_notification_reporter_lifecycle_and_restart(self) -> None:
        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        self.addCleanup(srv.stop)
        port = srv.server_port

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            state_dir = root / "qb-state"
            state_dir.mkdir(parents=True)
            atomic_write_private_json(
                state_dir / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "dl-op-old-done",
                            "kind": "engine_deploy",
                            "target": "old:1",
                            "title": "部署受管 qBittorrent 引擎",
                            "operationStatus": "succeeded",
                            "stage": "已完成",
                            "progressMode": "determinate",
                            "percent": 100.0,
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                            "finishedAtMs": 2000,
                        },
                        {
                            "operationId": "dl-op-interrupted",
                            "kind": "engine_deploy",
                            "target": "new:1",
                            "title": "部署受管 qBittorrent 引擎",
                            "operationStatus": "running",
                            "stage": "拉取镜像",
                            "progressMode": "indeterminate",
                            "startedAtMs": 3000,
                            "updatedAtMs": 3500,
                        },
                    ],
                },
                mode=0o600,
            )
            rep = HubNotificationReporter(
                "qbittorrent",
                "qBittorrent",
                tcp_address=("127.0.0.1", port),
                progress_min_interval_sec=0.0,
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                driver=StubDownloadDriver(),
                notification_reporter=rep,
                require_pool_ready=False,
            )

            self.assertTrue(rep.flush(timeout=2.0))
            boot = {i["id"]: i for i in center.list_visible()}
            self.assertNotIn("qbittorrent:op:dl-op-old-done", boot)
            self.assertEqual(boot["qbittorrent:op:dl-op-interrupted"]["status"], "interrupted")

            op_id, _ = qb._create_engine_operation(kind="engine_deploy", target="img:latest")
            self.assertTrue(rep.flush(timeout=2.0))
            qb._update_engine_operation_progress(op_id, stage="下载镜像", progress_mode="determinate", percent=60, detail="60%")
            self.assertTrue(rep.flush(timeout=2.0))
            mid = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(mid[f"qbittorrent:op:{op_id}"]["percent"], 60.0)
            qb._finish_engine_operation_success(op_id, {"ok": True})
            self.assertTrue(rep.flush(timeout=2.0))
            done = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(done[f"qbittorrent:op:{op_id}"]["status"], "succeeded")

            fail_op_id, _ = qb._create_engine_operation(kind="engine_deploy", target="bad:img")
            qb._finish_engine_operation_error(fail_op_id, SecurityBoundaryError("PULL_FAILED", "部署失败", 502))
            self.assertTrue(rep.flush(timeout=2.0))
            failed = {i["id"]: i for i in center.list_visible()}
            self.assertEqual(failed[f"qbittorrent:op:{fail_op_id}"]["status"], "failed")

    @staticmethod
    def _make_valid_torrent(name: str = "ubuntu-24.04.iso") -> bytes:
        ann = b"http://tracker.test/ann"
        name_b = name.encode("utf-8")
        info_dict = (
            b"d6:lengthi1024e4:name"
            + str(len(name_b)).encode("ascii")
            + b":"
            + name_b
            + b"12:piece lengthi16384e6:pieces20:"
            + (b"A" * 20)
            + b"e"
        )
        return b"d8:announce" + str(len(ann)).encode("ascii") + b":" + ann + b"4:info" + info_dict + b"e"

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
        torrent_a = self._make_valid_torrent("debian-12.iso")
        torrent_b = self._make_valid_torrent("alpine-3.20.iso")

        # 1. Verify QbittorrentWebApiDriver multipart upload to /api/v2/torrents/add
        qb_received: list[tuple[str, str, bytes]] = []

        class _QbHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(cl)
                qb_received.append((self.path, self.headers.get("Content-Type", ""), body))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"Ok.")

            def log_message(self, format: str, *args: Any) -> None:
                pass

        qb_srv = ThreadingHTTPServer(("127.0.0.1", 0), _QbHandler)
        start_test_server(qb_srv)
        try:
            qb_drv = QbittorrentWebApiDriver(
                api_url=f"http://127.0.0.1:{qb_srv.server_address[1]}",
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
        finally:
            qb_srv.shutdown()
            qb_srv.server_close()

        # 2. Verify MotrixServerRpcDriver base64 BT payload creation
        mx_received: list[dict[str, Any]] = []

        class _MxHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(cl).decode("utf-8"))
                mx_received.append(payload)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"outcome": "created", "taskId": "mx-bt-1"}).encode("utf-8"))

            def log_message(self, format: str, *args: Any) -> None:
                pass

        mx_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MxHandler)
        start_test_server(mx_srv)
        try:
            mx_drv = MotrixServerRpcDriver(api_url=f"http://127.0.0.1:{mx_srv.server_address[1]}")
            gid = mx_drv.add_torrent(torrent_b, "alpine.torrent", Path("/tmp/dl"), "alpine-3.20.iso")
            self.assertEqual(gid, "mx-bt-1")
            self.assertEqual(len(mx_received), 1)
            req_arg = mx_received[0]["args"][0]
            self.assertEqual(req_arg["type"], "bt")
            self.assertEqual(req_arg["payload"]["kind"], "torrent")
            self.assertEqual(base64.b64decode(req_arg["payload"]["torrentBase64"]), torrent_b)
        finally:
            mx_srv.shutdown()
            mx_srv.server_close()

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

    @staticmethod
    def _bencode_for_test(value: Any) -> bytes:
        if isinstance(value, bool):
            raise TypeError("bencode does not support bool")
        if isinstance(value, int):
            return f"i{value}e".encode("ascii")
        if isinstance(value, bytes):
            return str(len(value)).encode("ascii") + b":" + value
        if isinstance(value, list):
            return b"l" + b"".join(DownloadBackendTest._bencode_for_test(item) for item in value) + b"e"
        if isinstance(value, dict):
            parts = [b"d"]
            for k in sorted(value.keys()):
                parts.append(DownloadBackendTest._bencode_for_test(k))
                parts.append(DownloadBackendTest._bencode_for_test(value[k]))
            parts.append(b"e")
            return b"".join(parts)
        raise TypeError(f"unsupported bencode type: {type(value)!r}")

    @classmethod
    def _make_custom_torrent(cls, extra_fields: dict[bytes, Any], name: str = "sample.iso") -> bytes:
        payload: dict[bytes, Any] = {
            b"info": {
                b"length": 1024,
                b"name": name.encode("utf-8"),
                b"piece length": 16384,
                b"pieces": b"01234567890123456789",
            },
            **extra_fields,
        }
        return cls._bencode_for_test(payload)

    def test_torrent_embedded_endpoints_ssrf_and_malformed_validation(self) -> None:
        # 1. Unit tests on _parse_torrent_metadata for blocked internal targets across all 5 fields
        blocked_cases: list[tuple[str, dict[bytes, Any], set[str]]] = [
            ("announce_loopback", {b"announce": b"http://127.0.0.1:18125/ssrf-announce"}, {"SSRF_INTERNAL_ADDRESS_DENIED"}),
            ("announce_metadata", {b"announce": b"http://169.254.169.254/latest/meta-data/"}, {"SSRF_INTERNAL_ADDRESS_DENIED"}),
            ("announce_rfc1918_10", {b"announce": b"udp://10.0.0.1:6969/announce"}, {"SSRF_INTERNAL_ADDRESS_DENIED"}),
            ("announce_rfc1918_172", {b"announce": b"http://172.16.0.1:8080/announce"}, {"SSRF_INTERNAL_ADDRESS_DENIED"}),
            ("announce_rfc1918_192", {b"announce": b"http://192.168.31.1/announce"}, {"SSRF_INTERNAL_ADDRESS_DENIED"}),
            ("announce_localhost", {b"announce": b"http://localhost:8080/announce"}, {"SSRF_INTERNAL_HOST_DENIED"}),
            ("announce_scheme_file", {b"announce": b"file:///etc/passwd"}, {"UNSUPPORTED_DOWNLOAD_SCHEME"}),
            (
                "announce_list_loopback_and_metadata",
                {
                    b"announce-list": [
                        [b"https://93.184.216.34/announce"],
                        [b"http://169.254.169.254/latest/meta-data/"],
                    ]
                },
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "announce_list_localhost",
                {b"announce-list": [[b"ws://localhost:9000/announce"]]},
                {"SSRF_INTERNAL_HOST_DENIED"},
            ),
            (
                "url_list_single_bytes_loopback",
                {b"url-list": b"http://127.0.0.1:18125/ssrf-webseed"},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "url_list_single_bytes_localhost",
                {b"url-list": b"http://localhost/seed.iso"},
                {"SSRF_INTERNAL_HOST_DENIED"},
            ),
            (
                "url_list_list_rfc1918",
                {b"url-list": [b"https://93.184.216.34/ok.iso", b"http://192.168.1.50/lan.iso"]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "url_list_udp_disallowed",
                {b"url-list": [b"udp://93.184.216.34:6969/seed"]},
                {"UNSUPPORTED_DOWNLOAD_SCHEME"},
            ),
            (
                "httpseeds_metadata",
                {b"httpseeds": [b"http://169.254.169.254/ssrf-httpseed"]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "httpseeds_localhost",
                {b"httpseeds": [b"http://localhost:8000/seed"]},
                {"SSRF_INTERNAL_HOST_DENIED"},
            ),
            (
                "nodes_loopback_v4",
                {b"nodes": [[b"127.0.0.1", 6881]]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "nodes_loopback_v6",
                {b"nodes": [[b"::1", 6881]]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "nodes_metadata",
                {b"nodes": [[b"169.254.169.254", 80]]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "nodes_rfc1918",
                {b"nodes": [[b"10.0.0.5", 6881]]},
                {"SSRF_INTERNAL_ADDRESS_DENIED"},
            ),
            (
                "nodes_localhost",
                {b"nodes": [[b"localhost", 6881]]},
                {"SSRF_INTERNAL_HOST_DENIED"},
            ),
        ]
        for label, fields, expected_codes in blocked_cases:
            with self.subTest(blocked=label):
                raw = self._make_custom_torrent(fields)
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    dl_mod._parse_torrent_metadata(raw)
                self.assertIn(ctx.exception.code, expected_codes, label)

        # 2. Malformed types, invalid UTF-8, control characters, duplicate keys, and endpoint cap
        malformed_cases: list[tuple[str, bytes]] = [
            ("announce_wrong_type", self._make_custom_torrent({b"announce": 123})),
            ("announce_invalid_utf8", self._make_custom_torrent({b"announce": b"http://93.184.216.34/\xff"})),
            ("announce_control_char", self._make_custom_torrent({b"announce": b"http://93.184.216.34/ann\r\n"})),
            ("announce_list_not_list", self._make_custom_torrent({b"announce-list": b"http://93.184.216.34/ann"})),
            ("announce_list_tier_not_list", self._make_custom_torrent({b"announce-list": [b"http://93.184.216.34/ann"]})),
            ("url_list_wrong_type", self._make_custom_torrent({b"url-list": 42})),
            ("httpseeds_not_list", self._make_custom_torrent({b"httpseeds": b"http://93.184.216.34/seed"})),
            ("nodes_not_list", self._make_custom_torrent({b"nodes": b"1.1.1.1"})),
            ("nodes_bad_tuple_len", self._make_custom_torrent({b"nodes": [[b"1.1.1.1"]]})),
            ("nodes_bad_port_zero", self._make_custom_torrent({b"nodes": [[b"1.1.1.1", 0]]})),
            ("nodes_bad_port_high", self._make_custom_torrent({b"nodes": [[b"1.1.1.1", 70000]]})),
            ("nodes_bad_port_type", self._make_custom_torrent({b"nodes": [[b"1.1.1.1", b"6881"]]})),
            ("nodes_host_path_smuggle", self._make_custom_torrent({b"nodes": [[b"1.1.1.1/foo", 6881]]})),
            (
                "too_many_endpoints",
                self._make_custom_torrent(
                    {
                        b"announce-list": [
                            [f"http://93.184.216.34/{i}".encode("ascii")]
                            for i in range(dl_mod.MAX_TORRENT_EMBEDDED_ENDPOINTS + 1)
                        ]
                    }
                ),
            ),
            (
                "duplicate_top_level_key",
                b"d8:announce27:http://127.0.0.1:18125/ssrf8:announce24:http://93.184.216.34/ok4:info"
                + self._bencode_for_test(
                    {b"length": 1, b"name": b"dup", b"piece length": 16384, b"pieces": b"01234567890123456789"}
                )
                + b"e",
            ),
        ]
        for label, raw in malformed_cases:
            with self.subTest(malformed=label):
                with self.assertRaises(SecurityBoundaryError) as ctx:
                    dl_mod._parse_torrent_metadata(raw)
                self.assertEqual(ctx.exception.code, "INVALID_TORRENT_FILE", label)

        # 3. DNS resolution blocks private IP targets when resolve_dns=True
        dns_torrent = self._make_custom_torrent({b"announce": b"http://rebind.example.test/announce"})
        with mock.patch.object(
            dl_mod.socket,
            "getaddrinfo",
            return_value=[(dl_mod.socket.AF_INET, dl_mod.socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))],
        ):
            with self.assertRaises(SecurityBoundaryError) as ctx_dns:
                dl_mod._parse_torrent_metadata(dns_torrent, resolve_dns=True)
            self.assertEqual(ctx_dns.exception.code, "SSRF_INTERNAL_ADDRESS_DENIED")

        # 4. Valid control cases: public trackers/webseeds/nodes, single-bytes url-list, DHT-only, empty strings
        valid_cases: list[tuple[str, dict[bytes, Any]]] = [
            (
                "full_public_endpoints",
                {
                    b"announce": b"https://93.184.216.34/announce",
                    b"announce-list": [
                        [b"udp://93.184.216.34:6969/announce", b"wss://93.184.216.34/announce"],
                        [b"ws://1.1.1.1:8000/announce"],
                    ],
                    b"url-list": [b"https://93.184.216.34/files/"],
                    b"httpseeds": [b"http://93.184.216.34/seed.php"],
                    b"nodes": [[b"1.1.1.1", 6881]],
                },
            ),
            ("url_list_single_bytes_public", {b"url-list": b"https://93.184.216.34/direct.iso"}),
            ("dht_only_no_announce", {}),
            ("empty_string_entries_safe", {b"announce": b"", b"url-list": b""}),
        ]
        for label, fields in valid_cases:
            with self.subTest(valid=label):
                raw = self._make_custom_torrent(fields, name=f"{label}.iso")
                info_hash, embedded = dl_mod._parse_torrent_metadata(raw, resolve_dns=True)
                self.assertIsNotNone(info_hash)
                self.assertEqual(embedded, f"{label}.iso")

        # 5. End-to-end HTTP POST /api/tasks/torrent for both qbittorrent and motrix
        probe_torrent = self._make_custom_torrent(
            {
                b"announce": b"http://127.0.0.1:18125/ssrf-announce",
                b"announce-list": [
                    [b"http://127.0.0.1:18125/ssrf-announce-list"],
                    [b"http://169.254.169.254/latest/meta-data/"],
                ],
                b"url-list": [b"http://127.0.0.1:18125/ssrf-webseed"],
                b"httpseeds": [b"http://169.254.169.254/ssrf-httpseed"],
                b"nodes": [[b"127.0.0.1", 6881]],
            },
            name="ssrf-probe",
        )
        localhost_node_torrent = self._make_custom_torrent(
            {b"nodes": [[b"localhost", 6881]]},
            name="localhost-node-probe",
        )
        public_torrent = self._make_custom_torrent(
            {
                b"announce": b"https://93.184.216.34/announce",
                b"url-list": b"https://93.184.216.34/ubuntu.iso",
                b"nodes": [[b"1.1.1.1", 6881]],
            },
            name="public-ubuntu.iso",
        )

        for provider_id in ("qbittorrent", "motrix"):
            with self.subTest(http_provider=provider_id), tempfile.TemporaryDirectory() as tmp:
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
                    # Reject malicious torrent with 0 calls to driver.add_torrent
                    st_bad, body_bad = _http_req(
                        f"{base}/api/tasks/torrent",
                        post_h,
                        {
                            "savePath": "/nas/pool0/u10001/data/downloads",
                            "torrents": [
                                {
                                    "filename": "probe.torrent",
                                    "contentBase64": base64.b64encode(probe_torrent).decode("ascii"),
                                },
                                {
                                    "filename": "localhost.torrent",
                                    "contentBase64": base64.b64encode(localhost_node_torrent).decode("ascii"),
                                },
                            ],
                        },
                    )
                    self.assertEqual(st_bad, 200)
                    self.assertEqual(body_bad["createdCount"], 0)
                    self.assertEqual(body_bad["failedCount"], 2)
                    self.assertEqual(body_bad["results"][0]["errorCode"], "SSRF_INTERNAL_ADDRESS_DENIED")
                    self.assertEqual(body_bad["results"][1]["errorCode"], "SSRF_INTERNAL_HOST_DENIED")
                    self.assertEqual(len(driver.added_torrents), 0)

                    # Valid public-tracker torrent succeeds alongside a blocked item
                    st_mix, body_mix = _http_req(
                        f"{base}/api/tasks/torrent",
                        post_h,
                        {
                            "savePath": "/nas/pool0/u10001/data/downloads",
                            "torrents": [
                                {
                                    "filename": "probe.torrent",
                                    "contentBase64": base64.b64encode(probe_torrent).decode("ascii"),
                                },
                                {
                                    "filename": "public.torrent",
                                    "contentBase64": base64.b64encode(public_torrent).decode("ascii"),
                                },
                            ],
                        },
                    )
                    self.assertEqual(st_mix, 200)
                    self.assertEqual(body_mix["createdCount"], 1)
                    self.assertEqual(body_mix["failedCount"], 1)
                    self.assertEqual(body_mix["results"][0]["errorCode"], "SSRF_INTERNAL_ADDRESS_DENIED")
                    self.assertTrue(body_mix["results"][1]["ok"])
                    self.assertEqual(body_mix["tasks"][0]["name"], "public-ubuntu.iso")
                    self.assertEqual(len(driver.added_torrents), 1)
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

    def test_batch_reconciliation_rpc_counts_and_lazy_completion_for_30_tasks(self) -> None:
        task_count = 30
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbBatch"
            mx_save = data_dir / "MxBatch"
            qb_save.mkdir(parents=True)
            mx_save.mkdir(parents=True)

            # 1) qBittorrent batch reconciliation: 1 /torrents/info call + 0 /torrents/files for 30 active tasks
            qb_hashes = [f"{i:040x}" for i in range(1, task_count + 1)]
            qb_torrents: dict[str, dict[str, Any]] = {
                h: {
                    "hash": h,
                    "name": f"file-{idx}.bin",
                    "progress": 0.4,
                    "size": 1000,
                    "amount_left": 600,
                    "dlspeed": 1024,
                    "upspeed": 128,
                    "state": "downloading",
                    "save_path": str(qb_save),
                }
                for idx, h in enumerate(qb_hashes, start=1)
            }
            qb_files_map: dict[str, list[dict[str, Any]]] = {
                h: [{"name": f"file-{idx}.bin", "size": 1000, "progress": 0.4, "priority": 1}]
                for idx, h in enumerate(qb_hashes, start=1)
            }
            qb_rpc_counts = {"info": 0, "files": 0}
            qb_delay_sec = 0.015

            class QbBatchHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, code: int, body: bytes) -> None:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or "0")
                    if length:
                        self.rfile.read(length)
                    self._send(200, b"Ok.")

                def do_GET(self) -> None:
                    time.sleep(qb_delay_sec)
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        qb_rpc_counts["info"] += 1
                        h_q = (qs.get("hashes") or [""])[0]
                        rows = [qb_torrents[p.lower()] for p in h_q.split("|") if p.lower() in qb_torrents]
                        return self._send(200, json.dumps(rows).encode("utf-8"))
                    if parsed.path == "/api/v2/torrents/files":
                        qb_rpc_counts["files"] += 1
                        h = (qs.get("hash") or [""])[0].lower()
                        return self._send(200, json.dumps(qb_files_map.get(h, [])).encode("utf-8"))
                    self._send(404, b"")

            qb_srv = ThreadingHTTPServer(("127.0.0.1", 0), QbBatchHandler)
            start_test_server(qb_srv)
            self.addCleanup(qb_srv.server_close)
            self.addCleanup(qb_srv.shutdown)

            qb_drv = QbittorrentWebApiDriver(
                api_url=f"http://127.0.0.1:{qb_srv.server_address[1]}",
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-batch-st",
                pool_mount=pool_mount,
                driver=qb_drv,
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, h in enumerate(qb_hashes, start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-task-{idx:012x}",
                            "engineGid": h,
                            "name": f"file-{idx}.bin",
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn=file-{idx}.bin",
                            "sizeText": "待解析",
                            "expectedBytes": 0,
                            "totalBytes": 0,
                            "downloadedBytes": 0,
                            "downloadedSizeText": "0 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 0,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "",
                            "savePath": "/nas/pool0/u10001/data/QbBatch",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            t0 = time.monotonic()
            st_qb = qb.get_status()
            elapsed_qb = time.monotonic() - t0
            self.assertEqual(qb_rpc_counts["info"], 1)
            self.assertEqual(qb_rpc_counts["files"], 0)
            self.assertEqual(st_qb["totalCount"], task_count)
            self.assertTrue(all(t["percent"] == 40 and t["status"] == "transferring" for t in st_qb["tasks"]))
            # 1 batch RPC @ 15ms vs 60 sequential RPCs (~900ms): must stay well below sequential waterfall
            self.assertLess(elapsed_qb, 0.45)

            # Promote 1 task to completion candidate with real file on disk, and 1 without file on disk
            done_hash = qb_hashes[0]
            confirming_hash = qb_hashes[1]
            (qb_save / "file-1.bin").write_bytes(b"a" * 1000)
            qb_torrents[done_hash].update(progress=1.0, amount_left=0, state="uploading", dlspeed=0)
            qb_files_map[done_hash] = [{"name": "file-1.bin", "size": 1000, "progress": 1.0, "priority": 1}]
            qb_torrents[confirming_hash].update(progress=1.0, amount_left=0, state="uploading", dlspeed=0)
            qb_files_map[confirming_hash] = [{"name": "file-2.bin", "size": 1000, "progress": 1.0, "priority": 1}]
            qb_rpc_counts["info"] = 0
            qb_rpc_counts["files"] = 0

            st_qb2 = qb.get_status()
            self.assertEqual(qb_rpc_counts["info"], 1)
            self.assertEqual(qb_rpc_counts["files"], 2)
            by_name_qb = {t["name"]: t for t in st_qb2["tasks"]}
            self.assertEqual(by_name_qb["file-1.bin"]["status"], "completed")
            self.assertTrue(by_name_qb["file-1.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_qb["file-2.bin"]["status"], "confirming")
            self.assertFalse(by_name_qb["file-2.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_qb["file-3.bin"]["status"], "transferring")

            # 2) Motrix batch reconciliation: 1 query:listTasks RPC + 0 detail/files RPCs for 30 active tasks + orphan detection
            mx_tasks_store: dict[str, dict[str, Any]] = {}
            mx_files_store: dict[str, list[dict[str, Any]]] = {}
            for idx in range(1, task_count + 1):
                tid = f"mtx-{idx:03d}"
                is_bt = idx <= 15
                ih = f"{(100 + idx):040x}" if is_bt else ""
                mx_tasks_store[tid] = {
                    "id": tid,
                    "type": "bt" if is_bt else "http",
                    "kind": "bt" if is_bt else "direct",
                    "status": "downloading",
                    "transitionPhase": "idle",
                    "infoHash": ih,
                    "totalBytes": 2000,
                    "downloadedBytes": 1000,
                    "downloadSpeed": 2048,
                    "uploadSpeed": 256,
                    "saveDir": str(mx_save),
                    "finalName": f"mx-{idx}.bin",
                    "finalPath": str(mx_save / f"mx-{idx}.bin"),
                }
                mx_files_store[tid] = [
                    {"path": f"mx-{idx}.bin", "size": 2000, "completedBytes": 1000, "selected": True}
                ]
            # Add an untracked orphan task in Motrix to confirm single-listTasks reuse for orphan detection
            mx_tasks_store["mtx-orphan-1"] = {
                "id": "mtx-orphan-1",
                "type": "http",
                "status": "downloading",
                "totalBytes": 500,
                "downloadedBytes": 100,
                "downloadSpeed": 50,
                "finalName": "stray.bin",
            }
            mx_rpc_counts = {"listTasks": 0, "getTaskDetail": 0, "getTaskFiles": 0}
            mx_delay_sec = 0.015

            class MxBatchHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_POST(self) -> None:
                    time.sleep(mx_delay_sec)
                    length = int(self.headers.get("Content-Length") or "0")
                    payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    channel = urllib.parse.unquote(self.path.split("/", 3)[-1])
                    args = payload.get("args") or []
                    if channel == "query:listTasks":
                        mx_rpc_counts["listTasks"] += 1
                        val: Any = list(mx_tasks_store.values())
                    elif channel == "query:getTaskDetail":
                        mx_rpc_counts["getTaskDetail"] += 1
                        val = mx_tasks_store.get(str(args[0])) if args else None
                    elif channel == "query:getTaskFiles":
                        mx_rpc_counts["getTaskFiles"] += 1
                        val = mx_files_store.get(str(args[0]), []) if args else []
                    else:
                        val = {"ok": True}
                    body = json.dumps({"protocol": "motrix-rpc-v1", "ok": True, "value": val}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            mx_srv = ThreadingHTTPServer(("127.0.0.1", 0), MxBatchHandler)
            start_test_server(mx_srv)
            self.addCleanup(mx_srv.server_close)
            self.addCleanup(mx_srv.shutdown)

            mx_drv = MotrixServerRpcDriver(
                api_url=f"http://127.0.0.1:{mx_srv.server_address[1]}",
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-batch-st",
                pool_mount=pool_mount,
                driver=mx_drv,
                require_pool_ready=False,
            )

            with mx._lock:
                for idx in range(1, task_count + 1):
                    tid = f"mtx-{idx:03d}"
                    is_bt = idx <= 15
                    ih = f"{(100 + idx):040x}"
                    src = (
                        f"magnet:?xt=urn:btih:{ih}&dn=mx-{idx}.bin"
                        if is_bt
                        else f"https://downloads.example.com/mx-{idx}.bin"
                    )
                    mx._state["tasks"].append(
                        {
                            "id": f"mx-task-{idx:012x}",
                            "engineGid": tid,
                            "name": f"mx-{idx}.bin",
                            "sourceUri": src,
                            "sizeText": "待解析",
                            "expectedBytes": 0,
                            "totalBytes": 0,
                            "downloadedBytes": 0,
                            "downloadedSizeText": "0 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 0,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "",
                            "savePath": "/nas/pool0/u10001/data/MxBatch",
                            "peersText": "",
                        }
                    )
                mx._persist_locked()

            t0_mx = time.monotonic()
            st_mx = mx.get_status()
            elapsed_mx = time.monotonic() - t0_mx
            self.assertEqual(mx_rpc_counts["listTasks"], 1)
            self.assertEqual(mx_rpc_counts["getTaskDetail"], 0)
            self.assertEqual(mx_rpc_counts["getTaskFiles"], 0)
            self.assertEqual(st_mx["totalCount"], task_count)
            self.assertTrue(all(t["percent"] == 50 and t["status"] == "transferring" for t in st_mx["tasks"]))
            self.assertEqual([o["engineTaskId"] for o in st_mx["orphanTasks"]], ["mtx-orphan-1"])
            # 1 batch listTasks RPC @ 15ms vs 76+ sequential RPCs (>1.1s)
            self.assertLess(elapsed_mx, 0.45)

            # Promote 1 Motrix task to completed on engine + write payload on disk -> lazy detail+files fetch
            (mx_save / "mx-1.bin").write_bytes(b"b" * 2000)
            mx_tasks_store["mtx-001"].update(status="completed", downloadedBytes=2000, downloadSpeed=0)
            mx_files_store["mtx-001"] = [
                {"path": "mx-1.bin", "size": 2000, "completedBytes": 2000, "selected": True}
            ]
            mx_rpc_counts["listTasks"] = 0
            mx_rpc_counts["getTaskDetail"] = 0
            mx_rpc_counts["getTaskFiles"] = 0

            st_mx2 = mx.get_status()
            self.assertEqual(mx_rpc_counts["listTasks"], 1)
            self.assertEqual(mx_rpc_counts["getTaskDetail"], 1)
            self.assertEqual(mx_rpc_counts["getTaskFiles"], 1)
            by_name_mx = {t["name"]: t for t in st_mx2["tasks"]}
            self.assertEqual(by_name_mx["mx-1.bin"]["status"], "completed")
            self.assertTrue(by_name_mx["mx-1.bin"]["serverConfirmedCompleted"])
            self.assertEqual(by_name_mx["mx-2.bin"]["status"], "transferring")

    def test_lock_free_get_status_allows_concurrent_mutations_and_prevents_stale_overwrite(self) -> None:
        in_fetch = threading.Event()
        allow_finish = threading.Event()
        block_enabled = threading.Event()

        class SlowBatchDriver(StubDownloadDriver):
            def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
                if block_enabled.is_set():
                    in_fetch.set()
                    allow_finish.wait(timeout=5.0)
                return {
                    gid: dict(self.completion_by_gid[gid])
                    for gid in engine_gids
                    if gid in self.completion_by_gid
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            drv = SlowBatchDriver()
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "conc-st",
                pool_mount=pool_mount,
                driver=drv,
                require_pool_ready=False,
            )

            t_del = backend.create_task(
                source_uri="https://downloads.example.com/del.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_pause = backend.create_task(
                source_uri="https://downloads.example.com/pause.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_resume = backend.create_task(
                source_uri="https://downloads.example.com/resume.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_keep = backend.create_task(
                source_uri="https://downloads.example.com/keep.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Pause t_resume first so we can concurrently resume it during in-flight fetch
            backend.mutate_task(task_id=t_resume["id"], action="pause")

            # Prepare stale snapshot responses that SlowBatchDriver will return after mutations happen
            gid_by_id = {t["id"]: t["engineGid"] for t in backend._state["tasks"]}
            drv.completion_by_gid[gid_by_id[t_del["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 500, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_pause["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 500, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_resume["id"]]] = {
                "engineCompleted": False, "status": "pausedDL", "totalBytes": 1000, "downloadedBytes": 200, "downloadSpeed": 0, "uploadSpeed": 0, "files": [],
            }
            drv.completion_by_gid[gid_by_id[t_keep["id"]]] = {
                "engineCompleted": False, "status": "downloading", "totalBytes": 1000, "downloadedBytes": 600, "downloadSpeed": 100, "uploadSpeed": 0, "files": [],
            }
            block_enabled.set()

            status_box: dict[str, Any] = {}
            status_err: list[BaseException] = []

            def _run_poll() -> None:
                try:
                    status_box["res"] = backend.get_status()
                except BaseException as exc:
                    status_err.append(exc)

            poll_thread = threading.Thread(target=_run_poll, daemon=True)
            poll_thread.start()
            try:
                self.assertTrue(in_fetch.wait(timeout=2.0), "get_status did not enter batch driver fetch")

                # Concurrent speed-limit update and task mutations MUST complete while get_status is blocked in I/O
                t0 = time.monotonic()
                limits = backend.update_speed_limits(download_limit_mib=120, upload_limit_mib=25)
                self.assertEqual(limits, {"downloadLimitMib": 120, "uploadLimitMib": 25})
                backend.mutate_task(task_id=t_del["id"], action="delete")
                backend.mutate_task(task_id=t_pause["id"], action="pause")
                backend.mutate_task(task_id=t_resume["id"], action="resume")
                self.assertLess(time.monotonic() - t0, 1.0, "Concurrent mutations blocked behind slow status RPC")
            finally:
                allow_finish.set()
                poll_thread.join(timeout=3.0)
            self.assertFalse(poll_thread.is_alive())
            self.assertEqual(status_err, [])

            final_tasks = {t["id"]: t for t in status_box["res"]["tasks"]}
            # Deleted task must NOT be resurrected
            self.assertNotIn(t_del["id"], final_tasks)
            # Paused task must NOT be overwritten by stale downloading snapshot
            self.assertEqual(final_tasks[t_pause["id"]]["status"], "paused")
            self.assertEqual(final_tasks[t_pause["id"]]["category"], "stopped")
            # Resumed task must NOT be overwritten by stale paused snapshot
            self.assertEqual(final_tasks[t_resume["id"]]["status"], "transferring")
            self.assertEqual(final_tasks[t_resume["id"]]["category"], "downloading")
            # Unmodified task MUST receive the merged batch progress update
            self.assertEqual(final_tasks[t_keep["id"]]["percent"], 60)
            self.assertEqual(final_tasks[t_keep["id"]]["status"], "transferring")

    def test_concurrent_get_status_rejects_stale_poll_overwrite(self) -> None:
        poll1_entered = threading.Event()
        release_poll1 = threading.Event()
        call_num = [0]
        call_lock = threading.Lock()

        class OutOfOrderBatchDriver(StubDownloadDriver):
            def query_tasks_batch(self, engine_gids: list[str]) -> dict[str, dict[str, Any]]:
                with call_lock:
                    call_num[0] += 1
                    seq = call_num[0]
                if seq == 1:
                    poll1_entered.set()
                    release_poll1.wait(timeout=5.0)
                    pct_bytes = 200
                else:
                    pct_bytes = 800
                return {
                    gid: {
                        "engineCompleted": False,
                        "status": "downloading",
                        "totalBytes": 1000,
                        "downloadedBytes": pct_bytes,
                        "downloadSpeed": 100,
                        "uploadSpeed": 0,
                        "files": [],
                    }
                    for gid in engine_gids
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)
            backend = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "ooo-st",
                pool_mount=pool_mount,
                driver=OutOfOrderBatchDriver(),
                require_pool_ready=False,
            )

            task = backend.create_task(
                source_uri="https://downloads.example.com/progress.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )

            poll1_box: dict[str, Any] = {}
            poll1_err: list[BaseException] = []

            def _run_poll1() -> None:
                try:
                    poll1_box["res"] = backend.get_status()
                except BaseException as exc:
                    poll1_err.append(exc)

            t1 = threading.Thread(target=_run_poll1, daemon=True)
            t1.start()
            try:
                self.assertTrue(poll1_entered.wait(timeout=2.0), "first get_status did not enter driver")

                # Second poll starts later and finishes first with 80%
                st2 = backend.get_status()
                self.assertEqual(st2["tasks"][0]["percent"], 80)
            finally:
                # Release first poll returning stale 20%; it must NOT overwrite saved 80%
                release_poll1.set()
                t1.join(timeout=3.0)
            self.assertFalse(t1.is_alive())
            self.assertEqual(poll1_err, [])
            self.assertEqual(poll1_box["res"]["tasks"][0]["percent"], 80)

            with backend._lock:
                saved = next(t for t in backend._state["tasks"] if t["id"] == task["id"])
                self.assertEqual(saved["percent"], 80)
                self.assertEqual(saved["downloadedBytes"], 800)

    def test_qbittorrent_batch_preserves_succeeded_tasks_when_files_request_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbPartial"
            qb_save.mkdir(parents=True)

            hash_a = "a" * 40
            hash_b = "b" * 40
            hash_c = "c" * 40
            torrents = {
                hash_a: {
                    "hash": hash_a,
                    "name": "task-a.bin",
                    "progress": 0.6,
                    "size": 1000,
                    "amount_left": 400,
                    "dlspeed": 512,
                    "upspeed": 0,
                    "state": "downloading",
                    "save_path": str(qb_save),
                },
                hash_b: {
                    "hash": hash_b,
                    "name": "task-b.bin",
                    "progress": 1.0,
                    "size": 1000,
                    "amount_left": 0,
                    "dlspeed": 0,
                    "upspeed": 0,
                    "state": "uploading",
                    "save_path": str(qb_save),
                },
                hash_c: {
                    "hash": hash_c,
                    "name": "task-c.bin",
                    "progress": 1.0,
                    "size": 1000,
                    "amount_left": 0,
                    "dlspeed": 0,
                    "upspeed": 0,
                    "state": "uploading",
                    "save_path": str(qb_save),
                },
            }
            files_requested: list[str] = []

            class PartialTimeoutQbDriver(QbittorrentWebApiDriver):
                def _request(
                    self,
                    method: str,
                    path: str,
                    form_fields: dict[str, Any] | None = None,
                    *,
                    allow_404_fallback: bool = False,
                    mark_add_rejected: bool = False,
                ) -> tuple[int, bytes]:
                    parsed = urllib.parse.urlparse(path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        h_q = (qs.get("hashes") or [""])[0]
                        rows = [torrents[p.lower()] for p in h_q.split("|") if p.lower() in torrents]
                        return 200, json.dumps(rows).encode("utf-8")
                    if parsed.path == "/api/v2/torrents/files":
                        h = (qs.get("hash") or [""])[0].lower()
                        files_requested.append(h)
                        raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "files request timed out", 503)
                    return 200, b"Ok."

            qb_drv = PartialTimeoutQbDriver(
                api_url="http://127.0.0.1:18088",
                host_data_root=data_dir,
                container_download_root=str(data_dir),
            )
            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-partial-st",
                pool_mount=pool_mount,
                driver=qb_drv,
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, (h, name) in enumerate([(hash_a, "task-a.bin"), (hash_b, "task-b.bin"), (hash_c, "task-c.bin")], start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-part-{idx:012x}",
                            "engineGid": h,
                            "name": name,
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn={name}",
                            "sizeText": "待解析",
                            "expectedBytes": 0,
                            "totalBytes": 0,
                            "downloadedBytes": 0,
                            "downloadedSizeText": "0 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 0,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "",
                            "savePath": "/nas/pool0/u10001/data/QbPartial",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            st = qb.get_status()
            pct_by_name = {t["name"]: t["percent"] for t in st["tasks"]}
            # Task A must retain its 60% from batch info; B and C remain at 0%
            self.assertEqual(pct_by_name["task-a.bin"], 60)
            self.assertEqual(pct_by_name["task-b.bin"], 0)
            self.assertEqual(pct_by_name["task-c.bin"], 0)
            # After B's files request fails with ENGINE_UNAVAILABLE, C must NOT trigger another files request
            self.assertEqual(files_requested, [hash_b])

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

            class StrictRemoveHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, st: int, body: bytes) -> None:
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:
                    raw_p = self.path.split("?", 1)[0]
                    raw_body = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                    req_obj = json.loads(raw_body.decode("utf-8"))
                    args = list(req_obj.get("args") or [])
                    if raw_p.startswith("/rpc/command/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/command/"))
                        if ch == "command:createTask":
                            seq[0] += 1
                            sp = args[0]
                            tid = f"mtx-{seq[0]}"
                            payload = sp.get("payload") if isinstance(sp.get("payload"), dict) else {}
                            uri = str(payload.get("uri") or (sp.get("uris") or [""])[0])
                            btih = dl_mod._extract_btih_hex(uri) or ""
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
                            return self._send(200, json.dumps({"outcome": "created", "gid": tid, "taskId": tid}).encode("utf-8"))
                        if ch == "command:removeTask":
                            tid = str((args[0] or {}).get("taskId") or "")
                            remove_calls.append(tid)
                            if tid not in motrix_tasks:
                                return self._send(404, b'{"error":"task not found"}')
                            motrix_tasks.pop(tid, None)
                            return self._send(200, b'{"ok":true}')
                        return self._send(200, b'{"ok":true}')
                    if raw_p.startswith("/rpc/query/"):
                        ch = urllib.parse.unquote(raw_p.removeprefix("/rpc/query/"))
                        if ch == "query:listTasks":
                            return self._send(200, json.dumps(list(motrix_tasks.values())).encode("utf-8"))
                        if ch == "query:getTaskDetail":
                            tid = str(args[0]) if args else ""
                            return self._send(200, json.dumps(motrix_tasks.get(tid)).encode("utf-8"))
                        if ch == "query:getTaskFiles":
                            return self._send(200, b"[]")
                    self._send(404, b"")

            eng_srv = ThreadingHTTPServer(("127.0.0.1", 0), StrictRemoveHandler)
            start_test_server(eng_srv)
            self.addCleanup(eng_srv.server_close)
            self.addCleanup(eng_srv.shutdown)

            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-bt-succ-st",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(
                    api_url=f"http://127.0.0.1:{eng_srv.server_address[1]}",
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

    def test_qbittorrent_batch_preserves_succeeded_chunk_when_second_chunk_response_is_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            qb_save = data_dir / "QbChunk"
            qb_save.mkdir(parents=True)

            task_count = 101
            qb_hashes = [f"{i:040x}" for i in range(1, task_count + 1)]
            hash_101 = qb_hashes[-1]
            second_chunk_body = [b'[{"hash": "truncated']

            class ChunkedBadSecondHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def _send(self, code: int, body: bytes) -> None:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self) -> None:
                    parsed = urllib.parse.urlparse(self.path)
                    qs = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        req_hashes = [p.lower() for p in (qs.get("hashes") or [""])[0].split("|") if p]
                        if hash_101 in req_hashes and len(req_hashes) == 1:
                            return self._send(200, second_chunk_body[0])
                        rows = [
                            {
                                "hash": h,
                                "name": f"chunk-{idx}.bin",
                                "progress": 0.6,
                                "size": 1000,
                                "amount_left": 400,
                                "dlspeed": 2048,
                                "upspeed": 0,
                                "state": "downloading",
                                "save_path": str(qb_save),
                            }
                            for idx, h in enumerate(req_hashes, start=1)
                        ]
                        return self._send(200, json.dumps(rows).encode("utf-8"))
                    self._send(404, b"")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), ChunkedBadSecondHandler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            qb = self._make_backend(
                provider_id="qbittorrent",
                state_dir=root / "qb-chunk-st",
                pool_mount=pool_mount,
                driver=QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    host_data_root=data_dir,
                    container_download_root=str(data_dir),
                ),
                require_pool_ready=False,
            )

            with qb._lock:
                for idx, h in enumerate(qb_hashes, start=1):
                    qb._state["tasks"].append(
                        {
                            "id": f"qb-c-{idx:012x}",
                            "engineGid": h,
                            "name": f"chunk-{idx}.bin",
                            "sourceUri": f"magnet:?xt=urn:btih:{h}&dn=chunk-{idx}.bin",
                            "sizeText": "1000 B",
                            "expectedBytes": 1000,
                            "totalBytes": 1000,
                            "downloadedBytes": 150,
                            "downloadedSizeText": "150 B",
                            "createdAtNs": time.time_ns(),
                            "preexistingTarget": None,
                            "downloadSpeedText": "0 B/s",
                            "uploadSpeedText": "0 B/s",
                            "etaText": "",
                            "percent": 15,
                            "serverConfirmedCompleted": False,
                            "status": "transferring",
                            "category": "downloading",
                            "engineStatus": "downloading",
                            "savePath": "/nas/pool0/u10001/data/QbChunk",
                            "peersText": "",
                        }
                    )
                qb._persist_locked()

            # 1) Second chunk returns truncated/incomplete JSON: first 100 update to 60%, 101st stays at 15%
            st = qb.get_status()
            by_id = {t["id"]: t for t in st["tasks"]}
            for idx in range(1, 101):
                t = by_id[f"qb-c-{idx:012x}"]
                self.assertEqual(t["percent"], 60)
                self.assertEqual(t["status"], "transferring")
            t101 = by_id[f"qb-c-{task_count:012x}"]
            self.assertEqual(t101["percent"], 15)
            self.assertEqual(t101["status"], "transferring")
            self.assertNotEqual(t101.get("engineStatus"), "missing")

            # 2) Second chunk returns empty or non-list JSON: still NOT treated as valid empty list / engineMissing
            for bad_payload in (b"", b"{}"):
                second_chunk_body[0] = bad_payload
                st_bad = qb.get_status()
                t101_bad = {t["id"]: t for t in st_bad["tasks"]}[f"qb-c-{task_count:012x}"]
                self.assertEqual(t101_bad["percent"], 15)
                self.assertEqual(t101_bad["status"], "transferring")
                self.assertNotEqual(t101_bad.get("engineStatus"), "missing")

    def test_motrix_concurrent_delete_and_orphan_clear_do_not_expose_stale_orphans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_dir.mkdir(parents=True)

            class GatedMotrixDriver(StubDownloadDriver):
                def __init__(self) -> None:
                    super().__init__()
                    self.tasks_lock = threading.Lock()
                    self.engine_tasks: dict[str, dict[str, Any]] = {}
                    self.gate_first_list = False
                    self.list_started = threading.Event()
                    self.list_release = threading.Event()
                    self.list_calls = 0

                def list_engine_tasks(self) -> list[dict[str, Any]]:
                    with self.tasks_lock:
                        self.list_calls += 1
                        snapshot = [dict(v) for v in self.engine_tasks.values()]
                        should_gate = self.gate_first_list
                        if should_gate:
                            self.gate_first_list = False
                    if should_gate:
                        self.list_started.set()
                        self.list_release.wait(timeout=5.0)
                    return snapshot

                def query_tasks_batch(
                    self,
                    engine_gids: list[str],
                    *,
                    prefetched_tasks: list[dict[str, Any]] | None = None,
                ) -> dict[str, dict[str, Any]]:
                    listed = prefetched_tasks if prefetched_tasks is not None else self.list_engine_tasks()
                    by_id = {str(item["id"]): item for item in listed if isinstance(item, dict)}
                    out: dict[str, dict[str, Any]] = {}
                    for gid in engine_gids:
                        item = by_id.get(gid)
                        if item is None:
                            continue
                        out[gid] = {
                            "engineCompleted": False,
                            "status": str(item.get("status") or "downloading"),
                            "totalBytes": int(item.get("totalBytes") or 0),
                            "downloadedBytes": int(item.get("downloadedBytes") or 0),
                            "downloadSpeed": int(item.get("downloadSpeed") or 0),
                            "uploadSpeed": 0,
                            "files": [],
                        }
                    return out

                def add_uri(self, uri: str, save_dir: str, task_name: str) -> str:
                    gid = super().add_uri(uri, save_dir, task_name)
                    with self.tasks_lock:
                        self.engine_tasks[gid] = {
                            "id": gid,
                            "type": "http",
                            "status": "downloading",
                            "totalBytes": 1000,
                            "downloadedBytes": 150,
                            "downloadSpeed": 100,
                            "finalName": task_name,
                        }
                    return gid

                def apply_action(self, engine_gid: str, action: str) -> None:
                    super().apply_action(engine_gid, action)
                    if action == "delete":
                        with self.tasks_lock:
                            self.engine_tasks.pop(engine_gid, None)

            drv = GatedMotrixDriver()
            mx = self._make_backend(
                provider_id="motrix",
                state_dir=root / "mx-stale-orphan-st",
                pool_mount=pool_mount,
                driver=drv,
            )

            t1 = mx.create_task(
                source_uri="https://downloads.example.com/one.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t2 = mx.create_task(
                source_uri="https://downloads.example.com/two.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            # Advance t2 to 60% in engine
            with mx._lock:
                t2_gid = next(str(t["engineGid"]) for t in mx._state["tasks"] if t["id"] == t2["id"])
            with drv.tasks_lock:
                drv.engine_tasks[t2_gid]["downloadedBytes"] = 600

            # Case 1: Concurrent normal HTTP task deletion while get_status is mid-flight
            drv.gate_first_list = True
            drv.list_started.clear()
            drv.list_release.clear()
            poll_result: dict[str, Any] = {}
            poll_errors: list[BaseException] = []

            def run_poll() -> None:
                try:
                    poll_result["status"] = mx.get_status()
                except BaseException as exc:  # pragma: no cover
                    poll_errors.append(exc)

            th = threading.Thread(target=run_poll)
            th.start()
            try:
                self.assertTrue(drv.list_started.wait(timeout=3.0))

                # Delete t1 while poll holds the pre-delete engine list snapshot
                mx.mutate_task(task_id=t1["id"], action="delete")
            finally:
                drv.list_release.set()
                th.join(timeout=5.0)
            self.assertFalse(th.is_alive())
            self.assertEqual(poll_errors, [])
            st1 = poll_result["status"]
            self.assertEqual(st1["orphanTasks"], [])
            self.assertEqual([t["id"] for t in st1["tasks"]], [t2["id"]])
            self.assertEqual(st1["tasks"][0]["percent"], 60)

            # Case 2: Concurrent clear_orphan_tasks while get_status is mid-flight
            with drv.tasks_lock:
                drv.engine_tasks["mtx-orphan-99"] = {
                    "id": "mtx-orphan-99",
                    "type": "http",
                    "status": "downloading",
                    "totalBytes": 500,
                    "downloadedBytes": 100,
                    "downloadSpeed": 50,
                    "finalName": "orphan.bin",
                }
            drv.gate_first_list = True
            drv.list_started.clear()
            drv.list_release.clear()
            poll_result.clear()

            th2 = threading.Thread(target=run_poll)
            th2.start()
            try:
                self.assertTrue(drv.list_started.wait(timeout=3.0))

                cleared = mx.clear_orphan_tasks(delete_temp_files=False)
                self.assertTrue(cleared["ok"])
                self.assertEqual(cleared["clearedCount"], 1)
                self.assertEqual(cleared["orphanTasks"], [])
            finally:
                drv.list_release.set()
                th2.join(timeout=5.0)
            self.assertFalse(th2.is_alive())
            self.assertEqual(poll_errors, [])
            st2 = poll_result["status"]
            self.assertEqual(st2["orphanTasks"], [])

    def test_fixture_isolates_notification_socket_and_close_reaps_backend_threads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)
            with mock.patch("hub.notification_reporter._send_http_post", return_value=(False, None)) as send_spy:
                isolated = self._make_backend(
                    provider_id="qbittorrent",
                    state_dir=root / "iso-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=StubDownloadDriver(),
                    start_reconciler=True,
                    reconcile_poll_sec=0.05,
                )
                try:
                    op_id, _ = isolated._create_engine_operation(kind="engine_deploy", target="img:iso")
                    isolated._finish_engine_operation_success(op_id, {"ok": True})
                    self.assertIsNone(isolated._notifier._thread)
                    self.assertIsNotNone(isolated._reconciler_thread)
                    self.assertTrue(isolated._reconciler_thread.is_alive())
                finally:
                    isolated.close()
                send_spy.assert_not_called()
                self.assertFalse(isolated._reconciler_thread.is_alive())

                default_backend = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "raw-st",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=StubDownloadDriver(),
                    start_reconciler=True,
                    reconcile_poll_sec=0.05,
                )
                try:
                    default_backend._create_engine_operation(kind="engine_deploy", target="img:raw")
                    self.assertIsNotNone(default_backend._notifier._thread)
                    self.assertTrue(default_backend._notifier._thread.is_alive())
                    self.assertIsNotNone(default_backend._reconciler_thread)
                    self.assertTrue(default_backend._reconciler_thread.is_alive())
                finally:
                    default_backend.close()
                self.assertFalse(default_backend._notifier._thread.is_alive())
                self.assertFalse(default_backend._reconciler_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
