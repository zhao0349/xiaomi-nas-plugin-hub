"""Verification for first-party qbittorrent and motrix zero-trust download backends."""

from __future__ import annotations

import base64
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from hub.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json
from hub.services.download_service import (
    DownloadBackend,
    DownloadHTTPServer,
    MotrixServerRpcDriver,
    QbittorrentWebApiDriver,
    build_default_download_driver,
)


class StubDownloadDriver:
    def __init__(self) -> None:
        self.added: list[tuple[str, Path, str]] = []
        self.actions: list[tuple[str, str]] = []
        self.limits: list[tuple[int, int]] = []
        self.tasks_by_gid: dict[str, tuple[Path, str]] = {}
        self.completion_by_gid: dict[str, dict[str, Any]] = {}

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self.added.append((uri, host_save_dir, task_name))
        gid = f"gid-{len(self.added)}"
        self.tasks_by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, engine_gid: str, action: str) -> None:
        self.actions.append((engine_gid, action))

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self.limits.append((download_mib, upload_mib))

    def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
        if engine_gid in self.completion_by_gid:
            return self.completion_by_gid[engine_gid]
        save_dir, name = self.tasks_by_gid[engine_gid]
        return {
            "engineCompleted": True,
            "totalBytes": 12,
            "files": [{"path": str(save_dir / name), "size": 12}],
        }


class DownloadBackendTest(unittest.TestCase):
    def test_ssrf_guard_sandbox_type_b_confirming_filters_and_safe_delete(self) -> None:
        for provider_id, sess_hdr in (
            ("qbittorrent", "X-Qbittorrent-Session"),
            ("motrix", "X-Motrix-Session"),
        ):
            with self.subTest(provider=provider_id), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                pool_mount = root / "nas" / "pool0"
                pool_mount.mkdir(parents=True, exist_ok=True)
                driver = StubDownloadDriver()
                backend = DownloadBackend(
                    provider_id=provider_id,
                    state_dir=root / "dl-state",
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
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/{provider_id}"
                    idx_req = urllib.request.Request(
                        f"{base}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                    )
                    with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                        html = r_idx.read().decode("utf-8")
                    csrf = html.split('name="csrf" content="')[1].split('"')[0]
                    sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                    hdrs = {
                        "Content-Type": "application/json",
                        sess_hdr: sess_tok,
                        "X-CSRF-Token": csrf,
                    }

                    # 1. SSRF & scheme allowlist: reject file://, loopback, RFC1918 LAN, cloud metadata, and magnet xs= SSRF
                    bad_uris = [
                        "file:///etc/shadow",
                        "http://127.0.0.1:18119/api/catalog",
                        "http://192.168.31.1/cgi-bin/luci",
                        "http://169.254.169.254/latest/meta-data",
                        "http://[::ffff:127.0.0.1]:18080/api/live",
                        "http://[::ffff:192.168.31.1]/cgi-bin/luci",
                        "http://[::ffff:169.254.169.254]/latest/meta-data",
                        "http://[fe80::1%25eth0]/file.iso",
                        "http://127.1/file.iso",
                        "http://2130706433/file.iso",
                        "http://0177.0.0.1/file.iso",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&xs=http://127.0.0.1:9302/api/overview",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&tr=udp://127.0.0.1:6969/announce",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&tr=udp://192.168.31.1:6969/announce",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&tr=ws://localhost:8080/announce",
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&x.pe=127.0.0.1:6881",
                    ]
                    for bad_uri in bad_uris:
                        bad_req = urllib.request.Request(
                            f"{base}/api/tasks",
                            data=json.dumps({"sourceUri": bad_uri, "savePath": "/nas/pool0/u10001/data/MediaLibrary"}).encode("utf-8"),
                            headers=hdrs,
                            method="POST",
                        )
                        with self.assertRaises(urllib.error.HTTPError) as ctx_bad:
                            urllib.request.urlopen(bad_req, timeout=5)
                        self.assertIn(ctx_bad.exception.code, (400, 403))
                        ctx_bad.exception.close()

                    # Reject savePath escaping DataPoolSandbox
                    esc_req = urllib.request.Request(
                        f"{base}/api/tasks",
                        data=json.dumps(
                            {
                                "sourceUri": "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu.iso",
                                "savePath": "/etc",
                            }
                        ).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_esc:
                        urllib.request.urlopen(esc_req, timeout=5)
                    self.assertEqual(ctx_esc.exception.code, 403)
                    ctx_esc.exception.close()

                    # 2. Valid magnet task + speed limit update
                    lim_req = urllib.request.Request(
                        f"{base}/api/limits",
                        data=json.dumps({"downloadLimitMib": 150, "uploadLimitMib": 35}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(lim_req, timeout=5) as r_lim:
                        lim_res = json.loads(r_lim.read().decode("utf-8"))["speedLimits"]
                    self.assertEqual(lim_res, {"downloadLimitMib": 150, "uploadLimitMib": 35})

                    add_req = urllib.request.Request(
                        f"{base}/api/tasks",
                        data=json.dumps(
                            {
                                "sourceUri": "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04-arm64.iso",
                                "savePath": "/nas/pool0/u10001/data/MediaLibrary",
                            }
                        ).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(add_req, timeout=5) as r_add:
                        task = json.loads(r_add.read().decode("utf-8"))["task"]
                    tid = task["id"]
                    self.assertEqual(task["name"], "Ubuntu-24.04-arm64.iso")

                    # 3. Type B progress: 100% engine progress -> `confirming` (NOT completed until file verified on disk!)
                    p100 = backend.report_engine_progress(
                        task_id=tid,
                        percent=100,
                        size_text="12 B",
                        expected_bytes=12,
                    )
                    self.assertEqual(p100["status"], "confirming")
                    self.assertFalse(p100["serverConfirmedCompleted"])

                    # Verify complete BEFORE file exists on disk -> 409 PAYLOAD_NOT_ON_DISK
                    ver_early = urllib.request.Request(
                        f"{base}/api/tasks/action",
                        data=json.dumps({"taskId": tid, "action": "verify_complete"}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx_early:
                        urllib.request.urlopen(ver_early, timeout=5)
                    self.assertEqual(ctx_early.exception.code, 409)
                    ctx_early.exception.close()

                    # Write actual payload + unrelated neighbor file in /nas/pool0/u10001/data/MediaLibrary
                    media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
                    payload_file = media_host / "Ubuntu-24.04-arm64.iso"
                    neighbor_file = media_host / "KeepMyFamilyMovie.mkv"
                    payload_file.write_bytes(b"iso-bytes-12")
                    neighbor_file.write_bytes(b"precious-movie")

                    ver_ok = urllib.request.Request(
                        f"{base}/api/tasks/action",
                        data=json.dumps({"taskId": tid, "action": "verify_complete"}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(ver_ok, timeout=5) as r_ver:
                        verified_task = json.loads(r_ver.read().decode("utf-8"))["task"]
                    self.assertTrue(verified_task["serverConfirmedCompleted"])
                    self.assertEqual(verified_task["status"], "completed")
                    self.assertEqual(verified_task["category"], "completed")

                    # 4. 4-state filter check (`completed` vs `stopped`)
                    with urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/tasks?filter=completed", headers={sess_hdr: sess_tok}),
                        timeout=5,
                    ) as r_flt:
                        self.assertEqual(len(json.loads(r_flt.read().decode("utf-8"))["tasks"]), 1)
                    with urllib.request.urlopen(
                        urllib.request.Request(f"{base}/api/tasks?filter=stopped", headers={sess_hdr: sess_tok}),
                        timeout=5,
                    ) as r_flt_stop:
                        self.assertEqual(len(json.loads(r_flt_stop.read().decode("utf-8"))["tasks"]), 0)

                    # 5. Delete task with `deleteWithFiles=True` removes ONLY the task payload, preserving neighbor file!
                    del_req = urllib.request.Request(
                        f"{base}/api/tasks/action",
                        data=json.dumps({"taskId": tid, "action": "delete", "deleteWithFiles": True}).encode("utf-8"),
                        headers=hdrs,
                        method="POST",
                    )
                    with urllib.request.urlopen(del_req, timeout=5) as r_del:
                        self.assertTrue(json.loads(r_del.read().decode("utf-8"))["ok"])
                    self.assertFalse(payload_file.exists())
                    self.assertTrue(neighbor_file.is_file())
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_real_motrix_and_qbittorrent_drivers_execute_rpc_and_fail_closed_on_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)

            # 1. Unreachable default drivers MUST fail closed (ENGINE_UNAVAILABLE), NEVER fake GIDs!
            unreachable_mx = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "unreach-mx",
                pool_mount=pool_mount,
                driver=MotrixServerRpcDriver(api_url="http://127.0.0.1:1", timeout_sec=0.5),
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_mx_down:
                unreachable_mx.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
            self.assertEqual(ctx_mx_down.exception.code, "ENGINE_UNAVAILABLE")
            self.assertEqual(unreachable_mx.get_status()["tasks"], [])

            unreachable_qb = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "unreach-qb",
                pool_mount=pool_mount,
                driver=QbittorrentWebApiDriver(api_url="http://127.0.0.1:1", timeout_sec=0.5),
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_qb_down:
                unreachable_qb.update_speed_limits(download_limit_mib=100, upload_limit_mib=25)
            self.assertEqual(ctx_qb_down.exception.code, "ENGINE_UNAVAILABLE")

            # 2. MotrixServerRpcDriver (`motrix-server:2.0.0-beta.40` `/rpc/command/:channel` & `/rpc/query/:channel`)
            motrix_calls: list[tuple[str, str, list[Any]]] = []
            motrix_tasks: dict[str, dict[str, Any]] = {}
            failure_mode = [""]  # "", "invalid_source", "http_500"
            expected_bearer = "Bearer motrix-secret-op-token"

            class FakeMotrixServerHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def _send_json_bytes(self, status: int, obj: Any) -> None:
                    raw = json.dumps(obj).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:
                    raw_path = self.path.split("?", 1)[0]
                    # Authentic `motrix-server:2.0.0-beta.40` has NO `/jsonrpc` endpoint!
                    if raw_path == "/jsonrpc":
                        self._send_json_bytes(404, {"error": "not found"})
                        return
                    length = int(self.headers.get("Content-Length", "0"))
                    raw_req = self.rfile.read(length)
                    if self.headers.get("Authorization") != expected_bearer:
                        self._send_json_bytes(401, {"error": "unauthorized"})
                        return
                    if self.headers.get("Origin"):
                        self._send_json_bytes(403, {"error": "cross-origin forbidden"})
                        return

                    req_obj = json.loads(raw_req.decode("utf-8"))
                    args = list(req_obj.get("args") or [])

                    if raw_path.startswith("/rpc/command/"):
                        channel = urllib.parse.unquote(raw_path.removeprefix("/rpc/command/"))
                        motrix_calls.append(("command", channel, args))
                        if failure_mode[0] == "http_500":
                            self._send_json_bytes(500, {"error": "Engine supervisor unavailable"})
                            return
                        if channel == "command:createTask":
                            if failure_mode[0] == "invalid_source":
                                self._send_json_bytes(
                                    200,
                                    {
                                        "outcome": "invalid-source",
                                        "failure": {"code": "unsupportedScheme"},
                                    },
                                )
                                return
                            spec = args[0]
                            tid = f"mtx-id-{len(motrix_tasks) + 1}"
                            save_dir = spec["saveDir"]
                            fname = spec.get("filename") or spec.get("displayName") or "download.bin"
                            motrix_tasks[tid] = {
                                "id": tid,
                                "engineTaskId": f"gid-{len(motrix_tasks) + 1}",
                                "name": fname,
                                "finalName": fname,
                                "finalPath": str(Path(save_dir) / fname),
                                "saveDir": save_dir,
                                "kind": "bt" if spec["type"] == "bt" else "direct",
                                "type": spec["type"],
                                "status": "downloading",
                                "transitionPhase": "idle",
                                "totalBytes": 14,
                                "downloadedBytes": 0,
                            }
                            self._send_json_bytes(
                                200,
                                {
                                    "outcome": "created",
                                    "gid": motrix_tasks[tid]["engineTaskId"],
                                    "taskId": tid,
                                },
                            )
                            return
                        if channel in ("command:pauseTask", "command:resumeTask"):
                            self._send_json_bytes(200, {"ok": True})
                            return
                        if channel == "command:removeTask":
                            payload = args[0]
                            assert isinstance(payload, dict) and payload.get("deleteWithFiles") is False
                            motrix_tasks.pop(str(payload.get("taskId") or ""), None)
                            self._send_json_bytes(200, {"ok": True})
                            return
                        if channel == "command:updateSettings":
                            self._send_json_bytes(
                                200,
                                {
                                    "saved": True,
                                    "requiresRestart": False,
                                    "changedRestartKeys": [],
                                    "requiresAppRestart": False,
                                    "changedAppRestartKeys": [],
                                },
                            )
                            return
                        self._send_json_bytes(404, {"error": "unknown channel"})
                        return

                    if raw_path.startswith("/rpc/query/"):
                        channel = urllib.parse.unquote(raw_path.removeprefix("/rpc/query/"))
                        motrix_calls.append(("query", channel, args))
                        tid = str(args[0]) if args else ""
                        t_rec = motrix_tasks.get(tid)
                        if channel == "query:getTaskDetail":
                            self._send_json_bytes(200, t_rec)
                            return
                        if channel == "query:getTaskFiles":
                            if not t_rec:
                                self._send_json_bytes(200, [])
                                return
                            # `get-task-files.ts` returns relative display paths under `task.saveDir`
                            self._send_json_bytes(
                                200,
                                [
                                    {
                                        "index": 0,
                                        "path": t_rec["finalName"],
                                        "size": t_rec["totalBytes"],
                                        "selected": True,
                                        "completedBytes": t_rec["downloadedBytes"],
                                    }
                                ],
                            )
                            return
                        self._send_json_bytes(404, {"error": "unknown channel"})
                        return

                    self._send_json_bytes(404, {"error": "not found"})

            motrix_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeMotrixServerHandler)
            threading.Thread(target=motrix_srv.serve_forever, daemon=True).start()
            try:
                tok_file = root / "secrets" / "op.tok"
                atomic_write_private_bytes(tok_file, b"motrix-secret-op-token\n")
                mx_driver = MotrixServerRpcDriver(
                    api_url=f"http://127.0.0.1:{motrix_srv.server_address[1]}",
                    operator_token_file=tok_file,
                )
                mx_backend = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "real-mx",
                    pool_mount=pool_mount,
                    driver=mx_driver,
                )
                created_http = mx_backend.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                created_bt = mx_backend.create_task(
                    source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=ArchLinux.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                mx_backend.mutate_task(task_id=created_http["id"], action="pause")
                mx_backend.mutate_task(task_id=created_http["id"], action="resume")
                mx_backend.update_speed_limits(download_limit_mib=90, upload_limit_mib=15)

                # Mark engine task completed on Motrix Server + write 14-byte payload -> verify_complete via query channels!
                media_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
                (media_dir / "debian.iso").write_bytes(b"debian-14bytes")
                motrix_tasks["mtx-id-1"]["status"] = "completed"
                motrix_tasks["mtx-id-1"]["downloadedBytes"] = 14
                verified = mx_backend.mutate_task(task_id=created_http["id"], action="verify_complete")["task"]
                self.assertTrue(verified["serverConfirmedCompleted"])

                mx_backend.mutate_task(task_id=created_http["id"], action="delete")
                mx_backend.mutate_task(task_id=created_bt["id"], action="delete")

                called_channels = [(kind, ch) for kind, ch, _ in motrix_calls]
                self.assertIn(("command", "command:createTask"), called_channels)
                self.assertIn(("command", "command:pauseTask"), called_channels)
                self.assertIn(("command", "command:resumeTask"), called_channels)
                self.assertIn(("command", "command:updateSettings"), called_channels)
                self.assertIn(("query", "query:getTaskDetail"), called_channels)
                self.assertIn(("query", "query:getTaskFiles"), called_channels)
                self.assertIn(("command", "command:removeTask"), called_channels)

                # Verify speedLimit payload uses bytes/sec in `speedLimit.base.{download, upload}`
                speed_call = next(args for _, ch, args in motrix_calls if ch == "command:updateSettings")
                self.assertEqual(
                    speed_call[0]["speedLimit"],
                    {"turtle": "off", "base": {"download": 90 * 1024 * 1024, "upload": 15 * 1024 * 1024}},
                )

                # Missing/wrong operator token MUST fail closed with ENGINE_RPC_ERROR (HTTP 401)
                bad_tok_file = root / "secrets" / "wrong.tok"
                atomic_write_private_bytes(bad_tok_file, b"wrong-token\n")
                unauth_mx = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "unauth-mx",
                    pool_mount=pool_mount,
                    driver=MotrixServerRpcDriver(
                        api_url=f"http://127.0.0.1:{motrix_srv.server_address[1]}",
                        operator_token_file=bad_tok_file,
                    ),
                )
                with self.assertRaises(SecurityBoundaryError) as ctx_unauth:
                    unauth_mx.create_task(
                        source_uri="https://mirrors.example.com/unauth.iso",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
                self.assertEqual(ctx_unauth.exception.code, "ENGINE_RPC_ERROR")

                # `outcome: "invalid-source"` on HTTP 200 MUST raise ENGINE_RPC_ERROR, NEVER fake taskId!
                failure_mode[0] = "invalid_source"
                with self.assertRaises(SecurityBoundaryError) as ctx_inv_src:
                    mx_backend.create_task(
                        source_uri="https://mirrors.example.com/fail.iso",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
                self.assertEqual(ctx_inv_src.exception.code, "ENGINE_RPC_ERROR")

                # HTTP 500 RPC failure MUST raise ENGINE_RPC_ERROR!
                failure_mode[0] = "http_500"
                with self.assertRaises(SecurityBoundaryError) as ctx_500:
                    mx_backend.update_speed_limits(download_limit_mib=60, upload_limit_mib=10)
                self.assertEqual(ctx_500.exception.code, "ENGINE_RPC_ERROR")
            finally:
                motrix_srv.shutdown()
                motrix_srv.server_close()

            # 3. QbittorrentWebApiDriver real Web API v2 roundtrip + "Fails." rejection
            qb_calls: list[tuple[str, str]] = []
            fail_qb_add = [False]

            class FakeQbHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    qb_calls.append(("GET", self.path))
                    raw = b"[]"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    body_str = self.rfile.read(length).decode("utf-8")
                    qb_calls.append((self.path, body_str))
                    if self.path == "/api/v2/auth/login":
                        raw = b"Ok."
                        self.send_response(200)
                        self.send_header("Set-Cookie", "SID=test-sid; Path=/")
                    elif self.path == "/api/v2/torrents/add" and fail_qb_add[0]:
                        raw = b"Fails."
                        self.send_response(200)
                    else:
                        raw = b"Ok."
                        self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            qb_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeQbHandler)
            threading.Thread(target=qb_srv.serve_forever, daemon=True).start()
            try:
                cred_file = root / "secrets" / "qb-creds.json"
                atomic_write_private_json(cred_file, {"username": "admin", "password": "qb-password"})
                qb_driver = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{qb_srv.server_address[1]}",
                    credentials_file=cred_file,
                )
                qb_backend = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=root / "real-qb",
                    pool_mount=pool_mount,
                    driver=qb_driver,
                )
                qb_task = qb_backend.create_task(
                    source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                qb_backend.mutate_task(task_id=qb_task["id"], action="pause")
                qb_backend.mutate_task(task_id=qb_task["id"], action="resume")
                qb_backend.update_speed_limits(download_limit_mib=75, upload_limit_mib=20)
                qb_backend.mutate_task(task_id=qb_task["id"], action="delete")

                qb_paths = [p for p, _ in qb_calls]
                self.assertIn("/api/v2/auth/login", qb_paths)
                self.assertIn("/api/v2/torrents/add", qb_paths)
                self.assertIn("/api/v2/torrents/stop", qb_paths)
                self.assertIn("/api/v2/torrents/start", qb_paths)
                self.assertIn("/api/v2/transfer/setDownloadLimit", qb_paths)
                self.assertIn("/api/v2/transfer/setUploadLimit", qb_paths)
                self.assertIn("/api/v2/torrents/delete", qb_paths)

                fail_qb_add[0] = True
                with self.assertRaises(SecurityBoundaryError) as ctx_qb_fail:
                    qb_backend.create_task(
                        source_uri="magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=Bad.iso",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
                self.assertEqual(ctx_qb_fail.exception.code, "ENGINE_RPC_ERROR")
            finally:
                qb_srv.shutdown()
                qb_srv.server_close()

    def test_verify_complete_rejects_uncompleted_engine_preexisting_file_and_partial_multifile_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_host.mkdir(parents=True, exist_ok=True)

            # Pre-existing same-name file already sitting on disk BEFORE create_task!
            stale_file = media_host / "SameNameRelease.iso"
            stale_file.write_bytes(b"stale-16-bytes!!")

            driver = StubDownloadDriver()
            backend = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "verify-guard",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )
            t1 = backend.create_task(
                source_uri="https://mirrors.example.com/SameNameRelease.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            tid1 = t1["id"]

            # 1. Task at 0% (engineCompleted=False) MUST be rejected with ENGINE_NOT_COMPLETED even though SameNameRelease.iso exists!
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": False,
                "totalBytes": 16,
                "files": [{"path": str(stale_file), "size": 16}],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_0pct:
                backend.mutate_task(task_id=tid1, action="verify_complete")
            self.assertEqual(ctx_0pct.exception.code, "ENGINE_NOT_COMPLETED")
            self.assertFalse(backend.get_status()["tasks"][0]["serverConfirmedCompleted"])

            # 2. Even if engine erroneously reports completed, an untouched pre-existing file from before create_task is rejected!
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": True,
                "totalBytes": 16,
                "files": [{"path": str(stale_file), "size": 16}],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_stale:
                backend.mutate_task(task_id=tid1, action="verify_complete")
            self.assertEqual(ctx_stale.exception.code, "PREEXISTING_FILE_UNMODIFIED")

            # 3. Empty manifest from engine is rejected!
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": True,
                "totalBytes": 16,
                "files": [],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_empty_manifest:
                backend.mutate_task(task_id=tid1, action="verify_complete")
            self.assertEqual(ctx_empty_manifest.exception.code, "ENGINE_MANIFEST_INVALID")

            # 4. Multi-file torrent manifest: requires EVERY file in manifest to exist in sandbox with exact size!
            t2 = backend.create_task(
                source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=SeasonPack",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            tid2 = t2["id"]
            pack_dir = media_host / "SeasonPack"
            pack_dir.mkdir(parents=True, exist_ok=True)
            ep1 = pack_dir / "ep01.mkv"
            ep2 = pack_dir / "ep02.mkv"
            ep1.write_bytes(b"episode-01")  # 10 B
            # ep2 missing at first
            driver.completion_by_gid["gid-2"] = {
                "engineCompleted": True,
                "totalBytes": 20,
                "files": [
                    {"path": str(ep1), "size": 10},
                    {"path": str(ep2), "size": 10},
                ],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_missing_ep2:
                backend.mutate_task(task_id=tid2, action="verify_complete")
            self.assertEqual(ctx_missing_ep2.exception.code, "PAYLOAD_NOT_ON_DISK")

            # ep2 present with truncated size -> PAYLOAD_SIZE_MISMATCH
            ep2.write_bytes(b"short")
            with self.assertRaises(SecurityBoundaryError) as ctx_trunc_ep2:
                backend.mutate_task(task_id=tid2, action="verify_complete")
            self.assertEqual(ctx_trunc_ep2.exception.code, "PAYLOAD_SIZE_MISMATCH")

            # Path outside sandbox reported by engine -> SANDBOX_VIOLATION
            driver.completion_by_gid["gid-2"] = {
                "engineCompleted": True,
                "totalBytes": 10,
                "files": [{"path": str(root / "outside.bin"), "size": 10}],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_escape:
                backend.mutate_task(task_id=tid2, action="verify_complete")
            self.assertEqual(ctx_escape.exception.code, "SANDBOX_VIOLATION")

            # Once all manifest files are present inside sandbox with exact byte sizes -> confirmed!
            ep2.write_bytes(b"episode-02")  # 10 B
            driver.completion_by_gid["gid-2"] = {
                "engineCompleted": True,
                "totalBytes": 20,
                "files": [
                    {"path": str(ep1), "size": 10},
                    {"path": str(ep2), "size": 10},
                ],
            }
            confirmed = backend.mutate_task(task_id=tid2, action="verify_complete")["task"]
            self.assertTrue(confirmed["serverConfirmedCompleted"])
            self.assertEqual(confirmed["status"], "completed")

            # Delete with files removes verified multi-file payloads while preserving unrelated files
            backend.mutate_task(task_id=tid2, action="delete", delete_with_files=True)
            self.assertFalse(ep1.exists())
            self.assertFalse(ep2.exists())
            self.assertTrue(stale_file.is_file())

    def test_motrix_entrypoint_uses_distinct_health_port_and_cli_rejects_engine_port_collision(self) -> None:
        import inspect
        import adapters.motrix.runtime.server as mx_entry
        from hub.services.download_service import build_default_download_driver, run_download_cli

        src = inspect.getsource(mx_entry.main)
        self.assertIn("default_port=18123", src)
        default_mx_driver = build_default_download_driver("motrix")
        self.assertEqual(getattr(default_mx_driver, "api_url"), "http://127.0.0.1:8080")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(SystemExit) as ctx_collide:
                run_download_cli(
                    provider_id="motrix",
                    default_port=18123,
                    default_socket=str(Path(tmp) / "mx.sock"),
                    argv=["--host", "127.0.0.1", "--port", "8080", "--state-dir", tmp],
                )
            self.assertIn("collides", str(ctx_collide.exception))

    def test_qbittorrent_http_torrent_correlates_by_unique_request_tag_despite_concurrent_foreign_torrent(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            submitted_tags: list[str] = []
            info_polls = [0]

            class ConcurrentQbHandler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    if self.path.startswith("/api/v2/torrents/info"):
                        info_polls[0] += 1
                        # Poll #1: engine still fetching .torrent asynchronously, while another client's torrent ALREADY appeared!
                        if info_polls[0] == 1:
                            rows = [
                                {"hash": "aaaa" * 10, "name": "OtherClient.iso", "tags": "external-client"},
                            ]
                        else:
                            # Poll #2: list contains foreign torrent FIRST, then our tagged torrent SECOND!
                            rows = [
                                {"hash": "aaaa" * 10, "name": "OtherClient.iso", "tags": "external-client"},
                                {"hash": "bbbb" * 10, "name": "Fedora.torrent", "tags": submitted_tags[-1]},
                            ]
                        raw = json.dumps(rows).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
                    if self.path == "/api/v2/torrents/add":
                        submitted_tags.append((form.get("tags") or [""])[0])
                    raw = b"Ok."
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), ConcurrentQbHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                drv = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    poll_attempts=4,
                    poll_interval_sec=0.01,
                )
                pool_mount = root / "nas" / "pool0"
                pool_mount.mkdir(parents=True, exist_ok=True)
                qb_backend = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=root / "qb-tag-state",
                    pool_mount=pool_mount,
                    driver=drv,
                )
                created = qb_backend.create_task(
                    source_uri="https://releases.example.com/Fedora-41.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertTrue(submitted_tags[0].startswith("xmhub-"))
                self.assertGreaterEqual(info_polls[0], 2)
                # Verify stored engineGid bound to `"bbbb" * 10` (our tagged torrent), NOT `"aaaa" * 10`!
                internal_task = qb_backend._state["tasks"][0]
                self.assertEqual(internal_task["id"], created["id"])
                self.assertEqual(internal_task["engineGid"], "bbbb" * 10)

                # Delayed HTTP .torrent ingestion beyond poll_attempts MUST still create local task
                # with `pending-tag:<tag>`, then auto-bind to real hash once qBittorrent finishes fetching!
                delayed_visible = [False]
                orig_do_get = ConcurrentQbHandler.do_GET

                def delayed_get(handler_self: BaseHTTPRequestHandler) -> None:
                    if handler_self.path.startswith("/api/v2/torrents/info"):
                        rows = (
                            [
                                {
                                    "hash": "cccc" * 10,
                                    "name": "DelayedDebian.iso",
                                    "tags": submitted_tags[-1],
                                    "progress": 0.25,
                                    "size": 1000,
                                    "amount_left": 750,
                                    "state": "downloading",
                                }
                            ]
                            if delayed_visible[0]
                            else []
                        )
                        raw = json.dumps(rows).encode("utf-8")
                        handler_self.send_response(200)
                        handler_self.send_header("Content-Type", "application/json")
                        handler_self.send_header("Content-Length", str(len(raw)))
                        handler_self.end_headers()
                        handler_self.wfile.write(raw)
                        return
                    if handler_self.path.startswith("/api/v2/torrents/files"):
                        raw = b'[{"name":"DelayedDebian.iso","size":1000,"progress":0.25}]'
                        handler_self.send_response(200)
                        handler_self.send_header("Content-Type", "application/json")
                        handler_self.send_header("Content-Length", str(len(raw)))
                        handler_self.end_headers()
                        handler_self.wfile.write(raw)
                        return
                    orig_do_get(handler_self)

                ConcurrentQbHandler.do_GET = delayed_get  # type: ignore[method-assign]
                delayed_task = qb_backend.create_task(
                    source_uri="https://releases.example.com/Debian-13-Delayed.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                self.assertTrue(qb_backend._state["tasks"][0]["engineGid"].startswith("pending-tag:xmhub-"))
                # Once qBittorrent materializes the torrent, `get_status()` binds `engineGid` to real hash `"cccc" * 10`!
                delayed_visible[0] = True
                live_tasks = qb_backend.get_status()["tasks"]
                self.assertEqual(qb_backend._state["tasks"][0]["engineGid"], "cccc" * 10)
                self.assertEqual(live_tasks[0]["id"], delayed_task["id"])
                self.assertEqual(live_tasks[0]["percent"], 25)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_delete_with_files_preserves_unmodified_preexisting_file_and_cleans_unverified_engine_manifest(
        self,
    ) -> None:
        class WipeOnDeleteDriver(StubDownloadDriver):
            def apply_action(self, engine_gid: str, action: str) -> None:
                super().apply_action(engine_gid, action)
                if action == "delete":
                    # Real engines discard task metadata on delete; backend MUST query manifest BEFORE delete!
                    self.completion_by_gid.pop(engine_gid, None)
                    self.tasks_by_gid.pop(engine_gid, None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_host.mkdir(parents=True, exist_ok=True)

            # 1. Pre-existing `existing.txt` created BEFORE `create_task`
            existing_file = media_host / "existing.txt"
            existing_file.write_bytes(b"user-original-document-do-not-delete")

            driver = WipeOnDeleteDriver()
            backend = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "del-guard-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )
            t_zero = backend.create_task(
                source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=existing.txt",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": False,
                "totalBytes": 36,
                "downloadedBytes": 0,
                "files": [{"path": str(existing_file), "size": 36, "completedBytes": 0, "progress": 0.0}],
            }
            backend.mutate_task(task_id=t_zero["id"], action="delete", delete_with_files=True)
            # Unmodified pre-existing file MUST survive `deleteWithFiles=True` on a 0% task!
            self.assertTrue(existing_file.is_file())
            self.assertEqual(existing_file.read_bytes(), b"user-original-document-do-not-delete")

            # 2. Magnet WITHOUT `dn=` (placeholder name) + unverified multi-file torrent deleted mid-download
            t_nodn = backend.create_task(
                source_uri="magnet:?xt=urn:btih:11223344556677889900aabbccddeeff00112233",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            self.assertTrue(t_nodn["name"].startswith("新建下载任务-"))
            album_dir = media_host / "LosslessAlbum"
            album_dir.mkdir(parents=True, exist_ok=True)
            track1 = album_dir / "01-intro.flac"
            track2 = album_dir / "02-finale.flac"
            track2_qb = album_dir / "02-finale.flac.!qB"
            track1.write_bytes(b"flac-part-1")
            track2.write_bytes(b"flac-part-2")
            track2_qb.write_bytes(b"temp-qb")
            driver.completion_by_gid["gid-2"] = {
                "engineCompleted": False,
                "totalBytes": 100,
                "downloadedBytes": 22,
                "files": [
                    {"path": str(track1), "size": 50, "completedBytes": 11, "progress": 0.22},
                    {"path": str(track2), "size": 50, "completedBytes": 11, "progress": 0.22},
                ],
            }
            # Note: `verify_complete` was NEVER called (`verifiedFiles == []`)!
            backend.mutate_task(task_id=t_nodn["id"], action="delete", delete_with_files=True)
            self.assertFalse(track1.exists())
            self.assertFalse(track2.exists())
            self.assertFalse(track2_qb.exists())
            self.assertFalse(album_dir.exists())
            # And unrelated pre-existing file STILL remains untouched!
            self.assertTrue(existing_file.is_file())

            # 3. Pre-existing `.!qB` / `.aria2` sidecar from another task MUST survive deleting a 0% task with matching display name!
            foreign_qb_sidecar = media_host / "report.!qB"
            foreign_aria2_sidecar = media_host / "report.aria2"
            foreign_qb_sidecar.write_bytes(b"other-task-partial-pieces")
            foreign_aria2_sidecar.write_bytes(b"other-task-aria2-control")
            t_report = backend.create_task(
                source_uri="magnet:?xt=urn:btih:223344556677889900aabbccddeeff0011223344&dn=report",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            driver.completion_by_gid["gid-3"] = {
                "engineCompleted": False,
                "totalBytes": 0,
                "downloadedBytes": 0,
                "files": [],
            }
            backend.mutate_task(task_id=t_report["id"], action="delete", delete_with_files=True)
            self.assertTrue(foreign_qb_sidecar.is_file())
            self.assertTrue(foreign_aria2_sidecar.is_file())

            # 4. Magnet WITHOUT `dn=` (mismatch between `task["name"]` and manifest filename) MUST NOT confirm or delete unmodified pre-existing files!
            preexisting_archive = media_host / "UserArchive.zip"
            preexisting_archive.write_bytes(b"important-preexisting-zip-29b")
            t_nodn_collide = backend.create_task(
                source_uri="magnet:?xt=urn:btih:3344556677889900aabbccddeeff001122334455",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            self.assertNotEqual(t_nodn_collide["name"], "UserArchive.zip")
            new_readme = media_host / "BundleReadme.txt"
            new_readme.write_bytes(b"fresh-10-b")
            driver.completion_by_gid["gid-4"] = {
                "engineCompleted": True,
                "totalBytes": 39,
                "downloadedBytes": 39,
                "files": [
                    {"path": str(preexisting_archive), "size": 29, "completedBytes": 29, "progress": 1.0},
                    {"path": str(new_readme), "size": 10, "completedBytes": 10, "progress": 1.0},
                ],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_nodn_pre:
                backend.mutate_task(task_id=t_nodn_collide["id"], action="verify_complete")
            self.assertEqual(ctx_nodn_pre.exception.code, "PREEXISTING_FILE_UNMODIFIED")
            backend.mutate_task(task_id=t_nodn_collide["id"], action="delete", delete_with_files=True)
            self.assertTrue(preexisting_archive.is_file())
            self.assertEqual(preexisting_archive.read_bytes(), b"important-preexisting-zip-29b")
            self.assertFalse(new_readme.exists())

    def test_get_status_reconciles_live_engine_progress_speed_and_type_b_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            driver = StubDownloadDriver()
            backend = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "live-status-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )
            created = backend.create_task(
                source_uri="https://mirrors.example.com/LiveImage.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            tid = created["id"]
            target_file = media_host / "LiveImage.iso"

            # 1. Engine at 50% (50 / 100 B, 2 MiB/s) -> get_status() reflects live progress & speed!
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": False,
                "status": "downloading",
                "totalBytes": 100,
                "downloadedBytes": 50,
                "downloadSpeed": 2 * 1024 * 1024,
                "uploadSpeed": 256 * 1024,
                "files": [{"path": str(target_file), "size": 100, "completedBytes": 50}],
            }
            st_mid = backend.get_status()["tasks"][0]
            self.assertEqual(st_mid["id"], tid)
            self.assertEqual(st_mid["percent"], 50)
            self.assertEqual(st_mid["status"], "transferring")
            self.assertEqual(st_mid["downloadSpeedText"], "2.0 MiB/s")
            self.assertFalse(st_mid["serverConfirmedCompleted"])

            # 2. Engine reports 100% completed BEFORE file is flushed on disk -> enters `confirming`!
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": True,
                "status": "completed",
                "totalBytes": 10,
                "downloadedBytes": 10,
                "downloadSpeed": 0,
                "uploadSpeed": 0,
                "files": [{"path": str(target_file), "size": 10, "completedBytes": 10}],
            }
            st_confirming = backend.get_status()["tasks"][0]
            self.assertEqual(st_confirming["percent"], 100)
            self.assertEqual(st_confirming["status"], "confirming")
            self.assertFalse(st_confirming["serverConfirmedCompleted"])

            # 3. Once verified payload is on disk -> get_status() transitions to `completed` automatically!
            target_file.write_bytes(b"0123456789")
            st_done = backend.get_status(task_filter="completed")["tasks"]
            self.assertEqual(len(st_done), 1)
            self.assertEqual(st_done[0]["percent"], 100)
            self.assertEqual(st_done[0]["status"], "completed")
            self.assertTrue(st_done[0]["serverConfirmedCompleted"])

    def test_populated_save_dir_multiple_tasks_split_snapshots_and_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_host.mkdir(parents=True, exist_ok=True)
            for idx in range(1800):
                (media_host / f"existing-media-{idx:04d}.mkv").write_bytes(b"m")

            state_dir = root / "qb-large-dir-state"
            driver = StubDownloadDriver()
            b1 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )
            created_ids: list[str] = []
            for t_idx in range(6):
                created = b1.create_task(
                    source_uri=f"https://93.184.216.34/release-{t_idx}.iso",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                created_ids.append(created["id"])

            # Main state file stays compact (<32 KiB) and restarts cleanly without FILE_TOO_LARGE!
            self.assertLess((state_dir / "qbittorrent-state.json").stat().st_size, 32 * 1024)
            self.assertEqual(len(list((state_dir / "snapshots").glob("*.json"))), 6)

            b2 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )
            self.assertEqual([t["id"] for t in b2.get_status()["tasks"]], list(reversed(created_ids)))

            # Pre-existing protection still works across restart from per-task snapshot file
            first_gid = b2._state["tasks"][-1]["engineGid"]
            existing_zero = media_host / "existing-media-0000.mkv"
            driver.completion_by_gid[first_gid] = {
                "engineCompleted": True,
                "totalBytes": 1,
                "files": [{"path": str(existing_zero), "size": 1, "completedBytes": 1}],
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_pre:
                b2.mutate_task(task_id=created_ids[0], action="verify_complete")
            self.assertEqual(ctx_pre.exception.code, "PREEXISTING_FILE_UNMODIFIED")

            # Deleting task removes its per-task snapshot file immediately
            b2.mutate_task(task_id=created_ids[0], action="delete", delete_with_files=True)
            self.assertFalse((state_dir / "snapshots" / f"{created_ids[0]}.json").exists())
            self.assertTrue(existing_zero.exists())

    def test_completed_delete_preserves_preexisting_sidecars_and_display_name_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_host.mkdir(parents=True, exist_ok=True)

            # Pre-existing `.!qB` sidecar and `.torrent` file with names matching task display names
            pre_qb = media_host / "report.!qB"
            pre_torrent = media_host / "download.torrent"
            pre_qb.write_bytes(b"other-task-partial-checkpoint")
            pre_torrent.write_bytes(b"user-saved-torrent-metafile")

            driver = StubDownloadDriver()
            backend = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "qb-completed-del-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=driver,
            )

            # Case 1: magnet display name `report`, actual downloaded payload `actual.bin`
            t_report = backend.create_task(
                source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=report",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            actual_bin = media_host / "actual.bin"
            actual_bin.write_bytes(b"actual-downloaded-payload")
            driver.completion_by_gid["gid-1"] = {
                "engineCompleted": True,
                "totalBytes": len(b"actual-downloaded-payload"),
                "files": [
                    {
                        "path": str(actual_bin),
                        "size": len(b"actual-downloaded-payload"),
                        "completedBytes": len(b"actual-downloaded-payload"),
                    }
                ],
            }
            done_report = backend.mutate_task(task_id=t_report["id"], action="verify_complete")["task"]
            self.assertTrue(done_report["serverConfirmedCompleted"])
            backend.mutate_task(task_id=t_report["id"], action="delete", delete_with_files=True)
            self.assertFalse(actual_bin.exists())
            self.assertEqual(pre_qb.read_bytes(), b"other-task-partial-checkpoint")

            # Case 2: HTTP `.torrent` URL named `download.torrent`, actual downloaded payload `sub/actual_payload.bin`
            t_tor = backend.create_task(
                source_uri="https://93.184.216.34/download.torrent",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            nested_payload = media_host / "sub" / "actual_payload.bin"
            nested_payload.parent.mkdir(parents=True, exist_ok=True)
            nested_payload.write_bytes(b"nested-torrent-payload-bytes")
            driver.completion_by_gid["gid-2"] = {
                "engineCompleted": True,
                "totalBytes": len(b"nested-torrent-payload-bytes"),
                "files": [
                    {
                        "path": str(nested_payload),
                        "size": len(b"nested-torrent-payload-bytes"),
                        "completedBytes": len(b"nested-torrent-payload-bytes"),
                    }
                ],
            }
            done_tor = backend.mutate_task(task_id=t_tor["id"], action="verify_complete")["task"]
            self.assertTrue(done_tor["serverConfirmedCompleted"])
            backend.mutate_task(task_id=t_tor["id"], action="delete", delete_with_files=True)
            self.assertFalse(nested_payload.exists())
            self.assertEqual(pre_torrent.read_bytes(), b"user-saved-torrent-metafile")

            # Case 3: After verifying an 8-byte completed download, move it away and place an independent file at the original path;
            # `delete(delete_with_files=True)` MUST preserve the replacement file AND the moved download!
            t_move = backend.create_task(
                source_uri="https://93.184.216.34/eight-byte.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            dl_eight = media_host / "eight-byte.bin"
            dl_eight.write_bytes(b"12345678")
            driver.completion_by_gid["gid-3"] = {
                "engineCompleted": True,
                "totalBytes": 8,
                "files": [{"path": str(dl_eight), "size": 8, "completedBytes": 8}],
            }
            done_move = backend.mutate_task(task_id=t_move["id"], action="verify_complete")["task"]
            self.assertTrue(done_move["serverConfirmedCompleted"])

            moved_archive = media_host / "archived-eight-byte.bin"
            dl_eight.replace(moved_archive)
            dl_eight.write_bytes(b"brand-new-independent-file-placed-later")
            backend.mutate_task(task_id=t_move["id"], action="delete", delete_with_files=True)
            self.assertEqual(dl_eight.read_bytes(), b"brand-new-independent-file-placed-later")
            self.assertEqual(moved_archive.read_bytes(), b"12345678")

    def test_deleting_pending_tag_torrent_persists_deferred_cancel_and_cleans_delayed_engine_orphan(self) -> None:
        class PendingTagDriver(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__()
                self.resolved_map: dict[str, str] = {}
                self.pending_gids: list[str] = []

            def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
                self.added.append((uri, host_save_dir, task_name))
                corr = f"pending-tag:xmhub-delay-{len(self.added)}"
                self.pending_gids.append(corr)
                return corr

            def resolve_pending_gid(self, engine_gid: str) -> str:
                return self.resolved_map.get(engine_gid, engine_gid)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "data" / "MediaLibrary"
            media_host.mkdir(parents=True, exist_ok=True)
            preexisting = media_host / "keep-user-file.iso"
            preexisting.write_bytes(b"preexisting-user-iso")

            state_dir = root / "qb-pending-cancel-state"
            drv = PendingTagDriver()
            b1 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            created = b1.create_task(
                source_uri="https://93.184.216.34/delayed-archive.torrent",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            pending_gid = drv.pending_gids[0]
            del_res = b1.mutate_task(task_id=created["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_res["deferredEngineCancel"])
            self.assertEqual(b1.get_status()["tasks"], [])

            # Restart backend before qBittorrent finishes ingesting the remote .torrent
            b2 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            # Now qBittorrent materializes the delayed torrent and starts writing a partial file
            real_hash = "dddd" * 10
            drv.resolved_map[pending_gid] = real_hash
            orphan_payload = media_host / "delayed-payload.bin"
            orphan_sidecar = media_host / "delayed-payload.bin.!qB"
            orphan_payload.write_bytes(b"partial-bytes")
            orphan_sidecar.write_bytes(b"qb-sidecar")
            drv.completion_by_gid[real_hash] = {
                "engineCompleted": False,
                "downloadedBytes": 13,
                "totalBytes": 1000,
                "files": [
                    {
                        "path": str(orphan_payload),
                        "size": 1000,
                        "completedBytes": 13,
                    },
                    {
                        "path": str(preexisting),
                        "size": len(b"preexisting-user-iso"),
                        "completedBytes": len(b"preexisting-user-iso"),
                    },
                ],
            }

            st = b2.get_status()
            self.assertEqual(st["tasks"], [])
            self.assertIn((real_hash, "delete"), drv.actions)
            self.assertFalse(orphan_payload.exists())
            self.assertFalse(orphan_sidecar.exists())
            self.assertEqual(preexisting.read_bytes(), b"preexisting-user-iso")
            self.assertEqual(b2._state["cancelledPending"], [])
            self.assertFalse((state_dir / "snapshots" / f"{created['id']}.json").exists())

            # Case B: Two pending `.torrent` URLs later resolve to the SAME infohash; deleting the first pending task
            # MUST NOT cancel the active second task sharing that infohash!
            shared_hash = "eeee" * 10
            t_dup_1 = b2.create_task(
                source_uri="https://93.184.216.34/mirror-a.torrent",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            t_dup_2 = b2.create_task(
                source_uri="https://93.184.216.34/mirror-b.torrent",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            p_gid_1, p_gid_2 = drv.pending_gids[-2], drv.pending_gids[-1]
            b2.mutate_task(task_id=t_dup_1["id"], action="delete", delete_with_files=False)
            drv.actions.clear()
            drv.resolved_map[p_gid_1] = shared_hash
            drv.resolved_map[p_gid_2] = shared_hash
            st_shared = b2.get_status()
            self.assertEqual([t["id"] for t in st_shared["tasks"]], [t_dup_2["id"]])
            self.assertNotIn((shared_hash, "delete"), drv.actions)

            # Case C: Advancing clock > 24h BEFORE first status poll MUST STILL cancel an ingested torrent,
            # AND background reaper (`start_reconciler=True`) cancels delayed torrents with ZERO UI polling!
            now_clock = [1_800_000_000.0]
            b3 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "qb-bg-reaper-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
                wall_clock=lambda: now_clock[0],
                start_reconciler=True,
                reconcile_poll_sec=0.03,
            )
            try:
                t_long = b3.create_task(
                    source_uri="https://93.184.216.34/overnight.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                p_gid_long = drv.pending_gids[-1]
                b3.mutate_task(task_id=t_long["id"], action="delete", delete_with_files=False)
                now_clock[0] += 86405.0
                overnight_hash = "ffff" * 10
                drv.resolved_map[p_gid_long] = overnight_hash
                # Wait for background reaper WITHOUT calling `get_status()`!
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if (overnight_hash, "delete") in drv.actions:
                        break
                    time.sleep(0.02)
                self.assertIn((overnight_hash, "delete"), drv.actions)
            finally:
                b3.close()

    def test_duplicate_magnet_and_duplicate_engine_gid_rejected_without_dual_ownership(self) -> None:
        import base64

        class SameHashDriver(StubDownloadDriver):
            def __init__(self) -> None:
                super().__init__()
                self.next_gid = "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"

            def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
                self.added.append((uri, host_save_dir, task_name))
                gid = self.next_gid
                self.tasks_by_gid[gid] = (host_save_dir, task_name)
                return gid

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            drv = SameHashDriver()
            backend = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "qb-dedup-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            hex_hash = "8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1"
            b32_hash = base64.b32encode(bytes.fromhex(hex_hash)).decode("ascii")

            first = backend.create_task(
                source_uri=f"magnet:?xt=urn:btih:{hex_hash}&dn=First.iso",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            self.assertEqual(len(drv.added), 1)

            # Re-adding the same magnet (even with Base32 encoding, different dn=, and different savePath)
            # fails closed with 409 DUPLICATE_DOWNLOAD_TASK BEFORE calling driver.add_uri!
            for dup_uri in (
                f"magnet:?xt=urn:btih:{hex_hash}&dn=SecondCopy.iso",
                f"magnet:?xt=urn:btih:{b32_hash}&dn=Base32Copy.iso",
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                    backend.create_task(
                        source_uri=dup_uri,
                        save_path="/nas/pool0/u10001/data/OtherFolder",
                    )
                self.assertEqual(ctx_dup.exception.code, "DUPLICATE_DOWNLOAD_TASK")
                self.assertEqual(ctx_dup.exception.status, 409)
            self.assertEqual(len(drv.added), 1)

            # HTTP .torrent URL resolving to the same engine hash is also rejected without creating a second task
            with self.assertRaises(SecurityBoundaryError) as ctx_tor_dup:
                backend.create_task(
                    source_uri="https://93.184.216.34/same-infohash.torrent",
                    save_path="/nas/pool0/u10001/data/OtherFolder",
                )
            self.assertEqual(ctx_tor_dup.exception.code, "DUPLICATE_DOWNLOAD_TASK")
            self.assertEqual([t["id"] for t in backend.get_status()["tasks"]], [first["id"]])
            self.assertEqual(drv.actions, [])

    def test_create_task_prechecks_state_capacity_and_safely_rolls_back_newly_owned_engine_task(self) -> None:
        from unittest import mock
        import hub.services.download_service as dl_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            pool_mount.mkdir(parents=True, exist_ok=True)
            state_dir = root / "mx-cap-state"
            drv = StubDownloadDriver()
            backend = DownloadBackend(
                provider_id="motrix",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            t1 = backend.create_task(
                source_uri="https://93.184.216.34/keep-active.bin",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            self.assertEqual(len(drv.added), 1)
            cur_state_size = (state_dir / "motrix-state.json").stat().st_size

            # 1. Pre-check rejects BEFORE calling `driver.add_uri(...)` when capacity would be exceeded!
            with mock.patch.object(dl_mod, "MAX_DOWNLOAD_STATE_BYTES", cur_state_size + 50):
                with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                    backend.create_task(
                        source_uri="https://93.184.216.34/exceeds-cap.bin",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
            self.assertEqual(ctx_cap.exception.code, "STATE_CAPACITY_EXCEEDED")
            self.assertEqual(ctx_cap.exception.status, 409)
            self.assertEqual(len(drv.added), 1)
            self.assertEqual(drv.actions, [])
            self.assertEqual([t["id"] for t in backend.get_status()["tasks"]], [t1["id"]])

            # 2. If `_persist_locked` fails AFTER `driver.add_uri(...)` creates a brand-new `gid-2`,
            # compensating `apply_action("gid-2", "delete")` MUST clean up the newly created engine task
            # while leaving existing `gid-1` untouched!
            real_persist = backend._persist_locked
            persist_calls = [0]

            def fail_after_add() -> None:
                persist_calls[0] += 1
                if len(drv.added) >= 2:
                    raise OSError("disk write error after add_uri")
                real_persist()

            with mock.patch.object(backend, "_persist_locked", side_effect=fail_after_add):
                with self.assertRaises(OSError):
                    backend.create_task(
                        source_uri="https://93.184.216.34/persist-fail.bin",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
            self.assertEqual(len(drv.added), 2)
            self.assertEqual(drv.actions, [("gid-2", "delete")])
            self.assertEqual([t["id"] for t in backend.get_status()["tasks"]], [t1["id"]])
            self.assertEqual(len(list((state_dir / "snapshots").glob("*.json"))), 1)

    def test_multifile_download_with_zero_byte_placeholder_verifies_and_enforces_disk_presence(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "MultiBundle"
            save_dir.mkdir(parents=True)
            tok_file = root / "op.tok"
            atomic_write_private_bytes(tok_file, b"motrix-tok\n")

            mx_drv = MotrixServerRpcDriver(api_url="http://127.0.0.1:8080", operator_token_file=tok_file)
            completed_flag = [False]

            def fake_query(channel: str, _args: list[Any]) -> Any:
                if channel == "query:getTaskDetail":
                    return {
                        "id": "mtx-zero",
                        "kind": "torrent",
                        "status": "completed" if completed_flag[0] else "downloading",
                        "transitionPhase": "idle",
                        "saveDir": str(save_dir),
                        "totalBytes": 8,
                        "downloadedBytes": 8 if completed_flag[0] else 0,
                        "downloadSpeed": 0,
                        "uploadSpeed": 0,
                    }
                if channel == "query:getTaskFiles":
                    return [
                        {
                            "path": "pkg/payload.bin",
                            "size": 8,
                            "completedBytes": 8 if completed_flag[0] else 0,
                            "selected": True,
                        },
                        {"path": "pkg/EMPTY_PLACEHOLDER", "size": 0, "completedBytes": 0, "selected": True},
                    ]
                return {}

            with mock.patch.object(mx_drv, "_call_query", side_effect=fake_query):
                with mock.patch.object(mx_drv, "add_uri", return_value="mtx-zero"):
                    backend = DownloadBackend(
                        provider_id="motrix",
                        state_dir=root / "mx-zero-state",
                        pool_mount=pool_mount,
                        owner_id="u10001",
                        driver=mx_drv,
                    )
                    created = backend.create_task(
                        source_uri="magnet:?xt=urn:btih:11223344556677889900aabbccddeeff00112233&dn=Bundle",
                        save_path="/nas/pool0/u10001/data/MultiBundle",
                    )
                    completed_flag[0] = True
                    (save_dir / "pkg").mkdir(parents=True)
                    (save_dir / "pkg" / "payload.bin").write_bytes(b"8BYTES!!")
                    # Missing 0-byte placeholder on disk MUST still fail `PAYLOAD_NOT_ON_DISK`
                    with self.assertRaises(SecurityBoundaryError) as ctx_missing_zero:
                        backend.mutate_task(task_id=created["id"], action="verify_complete")
                    self.assertEqual(ctx_missing_zero.exception.code, "PAYLOAD_NOT_ON_DISK")

                    # Once 0-byte placeholder exists on disk, both Motrix driver and backend verify cleanly!
                    (save_dir / "pkg" / "EMPTY_PLACEHOLDER").write_bytes(b"")
                    verified = backend.mutate_task(task_id=created["id"], action="verify_complete")["task"]
                    self.assertTrue(verified["serverConfirmedCompleted"])
                    self.assertEqual(verified["status"], "completed")

    def test_large_multifile_download_offloads_verified_stats_and_rolls_back_memory_on_persist_failure(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "Dataset4500"
            (save_dir / "shards").mkdir(parents=True)
            state_dir = root / "qb-4500-state"
            drv = StubDownloadDriver()
            b1 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            created = b1.create_task(
                source_uri="magnet:?xt=urn:btih:22334455667788990011aabbccddeeff00112233&dn=Dataset4500",
                save_path="/nas/pool0/u10001/data/Dataset4500",
            )
            gid = b1._state["tasks"][0]["engineGid"]

            manifest_entries: list[dict[str, Any]] = []
            for idx in range(4500):
                rel = f"shards/part-{idx:05d}.bin"
                fpath = save_dir / rel
                fpath.write_bytes(b"x")
                manifest_entries.append({"path": str(fpath), "size": 1, "completedBytes": 1})

            drv.completion_by_gid[gid] = {
                "engineCompleted": True,
                "totalBytes": 4500,
                "downloadedBytes": 4500,
                "files": manifest_entries,
            }

            # 1. Inject `_persist_locked` failure during `get_status()` auto-finalize:
            # in-memory state MUST roll back so a subsequent query does NOT falsely report `completed`!
            with mock.patch.object(
                b1,
                "_persist_locked",
                side_effect=SecurityBoundaryError("STATE_CAPACITY_EXCEEDED", "simulated cap", 409),
            ):
                with self.assertRaises(SecurityBoundaryError) as ctx1:
                    b1.get_status()
                self.assertEqual(ctx1.exception.code, "STATE_CAPACITY_EXCEEDED")
                self.assertFalse(b1._state["tasks"][0]["serverConfirmedCompleted"])
                self.assertEqual(b1._state["tasks"][0]["status"], "transferring")
                with self.assertRaises(SecurityBoundaryError) as ctx2:
                    b1.get_status()
                self.assertEqual(ctx2.exception.code, "STATE_CAPACITY_EXCEEDED")

            # 2. Without fault injection, 4,500-file download finalizes cleanly with compact main state (< 8 KiB)!
            st = b1.get_status()
            self.assertEqual(st["tasks"][0]["status"], "completed")
            self.assertTrue(st["tasks"][0]["serverConfirmedCompleted"])
            self.assertLess((state_dir / "qbittorrent-state.json").stat().st_size, 8192)
            self.assertTrue((state_dir / "verified" / f"{created['id']}.json").is_file())

            # Restart preserves `completed` and `delete_with_files=True` cleans up verified files + sidecar metadata!
            b2 = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            self.assertTrue(b2.get_status()["tasks"][0]["serverConfirmedCompleted"])
            # Replace shard 00000 with user file -> must survive delete_with_files while owned shards are removed!
            (save_dir / "shards" / "part-00000.bin").unlink()
            (save_dir / "shards" / "part-00000.bin").write_bytes(b"user-edited")
            b2.mutate_task(task_id=created["id"], action="delete", delete_with_files=True)
            self.assertEqual((save_dir / "shards" / "part-00000.bin").read_bytes(), b"user-edited")
            self.assertFalse((save_dir / "shards" / "part-00001.bin").exists())
            self.assertFalse((state_dir / "verified" / f"{created['id']}.json").exists())

    def test_repeat_verify_complete_preserves_original_fingerprint_and_protects_foreign_sidecars(self) -> None:
        import os

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "MediaBox"
            save_dir.mkdir(parents=True)
            drv = StubDownloadDriver()
            backend = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "mx-idemp-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )

            # 1. Replace confirmed 8-byte file with a newer 8-byte file, call `verify_complete` again, then delete_with_files:
            # repeat `verify_complete` MUST keep original stat fingerprint so newer 8-byte file survives!
            t1 = backend.create_task(
                source_uri="https://93.184.216.34/file-a.bin",
                save_path="/nas/pool0/u10001/data/MediaBox",
            )
            gid1 = backend._state["tasks"][0]["engineGid"]
            file_a = save_dir / "file-a.bin"
            file_a.write_bytes(b"ORIG8BYT")
            drv.completion_by_gid[gid1] = {
                "engineCompleted": True,
                "totalBytes": 8,
                "downloadedBytes": 8,
                "files": [{"path": str(file_a), "size": 8, "completedBytes": 8}],
            }
            v1 = backend.mutate_task(task_id=t1["id"], action="verify_complete")["task"]
            self.assertTrue(v1["serverConfirmedCompleted"])

            file_a.unlink()
            file_a.write_bytes(b"LATER8BY")
            os.utime(file_a, ns=(time.time_ns() + 10_000_000, time.time_ns() + 10_000_000))
            v1_again = backend.mutate_task(task_id=t1["id"], action="verify_complete")["task"]
            self.assertTrue(v1_again["serverConfirmedCompleted"])
            backend.mutate_task(task_id=t1["id"], action="delete", delete_with_files=True)
            self.assertEqual(file_a.read_bytes(), b"LATER8BY")

            # 2. Completed task followed by newly created `file-b.bin.aria2` and `file-b.bin.!qB` in same dir:
            # `delete_with_files=True` removes owned `file-b.bin` while preserving BOTH later sidecar files!
            t2 = backend.create_task(
                source_uri="https://93.184.216.34/file-b.bin",
                save_path="/nas/pool0/u10001/data/MediaBox",
            )
            gid2 = next(t["engineGid"] for t in backend._state["tasks"] if t["id"] == t2["id"])
            file_b = save_dir / "file-b.bin"
            file_b.write_bytes(b"DONE8BYT")
            drv.completion_by_gid[gid2] = {
                "engineCompleted": True,
                "totalBytes": 8,
                "downloadedBytes": 8,
                "files": [{"path": str(file_b), "size": 8, "completedBytes": 8}],
            }
            backend.mutate_task(task_id=t2["id"], action="verify_complete")
            later_aria2 = save_dir / "file-b.bin.aria2"
            later_qb = save_dir / "file-b.bin.!qB"
            later_aria2.write_bytes(b"active-other-aria2-ctrl")
            later_qb.write_bytes(b"active-other-qb-part")
            backend.mutate_task(task_id=t2["id"], action="delete", delete_with_files=True)
            self.assertFalse(file_b.exists())
            self.assertEqual(later_aria2.read_bytes(), b"active-other-aria2-ctrl")
            self.assertEqual(later_qb.read_bytes(), b"active-other-qb-part")

            # 3. Incomplete task sharing filename with another active sibling task in same savePath:
            # deleting first incomplete task MUST NOT delete sibling's active payload or `.aria2` sidecar!
            t_sib1 = backend.create_task(
                source_uri="https://93.184.216.34/mirror1/shared.iso",
                save_path="/nas/pool0/u10001/data/MediaBox",
            )
            t_sib2 = backend.create_task(
                source_uri="https://93.184.216.34/mirror2/shared.iso",
                save_path="/nas/pool0/u10001/data/MediaBox",
            )
            gid_sib1 = next(t["engineGid"] for t in backend._state["tasks"] if t["id"] == t_sib1["id"])
            gid_sib2 = next(t["engineGid"] for t in backend._state["tasks"] if t["id"] == t_sib2["id"])
            shared_iso = save_dir / "shared.iso"
            shared_ctrl = save_dir / "shared.iso.aria2"
            shared_iso.write_bytes(b"partial-shared")
            shared_ctrl.write_bytes(b"ctrl-shared")
            for g in (gid_sib1, gid_sib2):
                drv.completion_by_gid[g] = {
                    "engineCompleted": False,
                    "totalBytes": 100,
                    "downloadedBytes": 14,
                    "files": [{"path": str(shared_iso), "size": 100, "completedBytes": 14}],
                }
            backend.mutate_task(task_id=t_sib1["id"], action="delete", delete_with_files=True)
            self.assertTrue(shared_iso.exists())
            self.assertTrue(shared_ctrl.exists())

            # 4. Parent/child savePath tasks pointing to the same active `sub/file.bin`:
            # Task A in `/nas/pool0/u10001/data/MediaBox` and Task B in `/nas/pool0/u10001/data/MediaBox/sub`
            (save_dir / "sub").mkdir(parents=True, exist_ok=True)
            t_parent = backend.create_task(
                source_uri="https://93.184.216.34/pkg/bundle.tar",
                save_path="/nas/pool0/u10001/data/MediaBox",
            )
            t_child = backend.create_task(
                source_uri="https://93.184.216.34/pkg/file.bin",
                save_path="/nas/pool0/u10001/data/MediaBox/sub",
            )
            gid_parent = next(t["engineGid"] for t in backend._state["tasks"] if t["id"] == t_parent["id"])
            gid_child = next(t["engineGid"] for t in backend._state["tasks"] if t["id"] == t_child["id"])
            sub_file = save_dir / "sub" / "file.bin"
            sub_ctrl = save_dir / "sub" / "file.bin.aria2"
            sub_file.write_bytes(b"active-sub-payload")
            sub_ctrl.write_bytes(b"active-sub-aria2")
            drv.completion_by_gid[gid_parent] = {
                "engineCompleted": False,
                "totalBytes": 200,
                "downloadedBytes": 18,
                "files": [{"path": "sub/file.bin", "size": 200, "completedBytes": 18}],
            }
            drv.completion_by_gid[gid_child] = {
                "engineCompleted": False,
                "totalBytes": 200,
                "downloadedBytes": 18,
                "files": [{"path": "file.bin", "size": 200, "completedBytes": 18}],
            }
            backend.mutate_task(task_id=t_parent["id"], action="delete", delete_with_files=True)
            self.assertTrue(sub_file.exists())
            self.assertTrue(sub_ctrl.exists())

    def test_qbittorrent_staggered_shared_hash_post_24h_late_tag_and_persist_failure_recovery(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from unittest import mock
        from urllib.parse import parse_qs, urlparse
        from hub.services.download_service import QbittorrentWebApiDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "MediaLibrary").mkdir(parents=True)

            # Live mock qBittorrent Web API v2 server
            added_tags: list[str] = []
            deleted_hashes: list[str] = []
            tag_to_hash: dict[str, str] = {}

            class MockQbHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    parsed = urlparse(self.path)
                    qs = parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        q_tag = (qs.get("tag") or [""])[0]
                        if q_tag and q_tag in tag_to_hash:
                            payload = json.dumps([{"hash": tag_to_hash[q_tag], "tags": q_tag}]).encode("utf-8")
                        elif "hashes" in qs:
                            h = qs["hashes"][0]
                            payload = json.dumps(
                                [{"hash": h, "progress": 0.2, "amount_left": 80, "size": 100, "state": "downloading"}]
                            ).encode("utf-8")
                        else:
                            payload = b"[]"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if parsed.path == "/api/v2/torrents/files":
                        payload = b"[]"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    form = parse_qs(raw)
                    if self.path == "/api/v2/torrents/add":
                        added_tags.append((form.get("tags") or [""])[0])
                        self.send_response(200)
                        self.send_header("Content-Length", "3")
                        self.end_headers()
                        self.wfile.write(b"Ok.")
                        return
                    if self.path == "/api/v2/torrents/delete":
                        deleted_hashes.append((form.get("hashes") or [""])[0])
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), MockQbHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            now_clock = [1_800_000_000.0]
            try:
                qb_drv = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    poll_attempts=1,
                    poll_interval_sec=0.0,
                )
                state_dir = root / "qb-item6-state"
                b1 = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=qb_drv,
                    wall_clock=lambda: now_clock[0],
                )

                # 1. Staggered shared hash: Cancel A, keep B; A's tag resolves FIRST while B is still pending -> 0 deletes!
                t_a = b1.create_task(
                    source_uri="https://93.184.216.34/stagger-a.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                t_b = b1.create_task(
                    source_uri="https://93.184.216.34/stagger-b.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                tag_a, tag_b = added_tags[0], added_tags[1]
                b1.mutate_task(task_id=t_a["id"], action="delete")

                shared_h = "aaaa" * 10
                tag_to_hash[tag_a] = shared_h  # A resolves first; B not yet resolved!
                st_poll1 = b1.get_status()
                self.assertEqual([t["id"] for t in st_poll1["tasks"]], [t_b["id"]])
                self.assertEqual(deleted_hashes, [])

                tag_to_hash[tag_b] = shared_h  # Now B resolves to the SAME hash!
                st_poll2 = b1.get_status()
                self.assertEqual([t["id"] for t in st_poll2["tasks"]], [t_b["id"]])
                self.assertEqual(deleted_hashes, [])
                self.assertEqual(b1._state["cancelledPending"], [])
                b1.mutate_task(task_id=t_b["id"], action="delete")
                deleted_hashes.clear()

                # 2. >24h poll BEFORE tag appears MUST NOT drop `cancelledPending`; when tag appears later -> 1 delete!
                t_late = b1.create_task(
                    source_uri="https://93.184.216.34/very-slow.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                tag_late = added_tags[-1]
                b1.mutate_task(task_id=t_late["id"], action="delete")
                now_clock[0] += 90_000.0
                b1.get_status()  # >24h and tag still absent!
                self.assertEqual(len(b1._state["cancelledPending"]), 1)
                late_h = "bbbb" * 10
                tag_to_hash[tag_late] = late_h
                b1.get_status()
                self.assertEqual(deleted_hashes, [late_h])
                deleted_hashes.clear()

                # 3. State write failure AFTER `/api/v2/torrents/add` succeeds:
                # pre-persisted `pendingSubmissions` survives even a cold restart -> 1 add, 0 tasks, 1 delete!
                added_before = len(added_tags)
                real_persist = b1._persist_locked

                def fail_post_add_persist() -> None:
                    if len(added_tags) > added_before:
                        raise OSError("disk full right after torrents/add")
                    real_persist()

                with mock.patch.object(b1, "_persist_locked", side_effect=fail_post_add_persist):
                    with self.assertRaises(OSError):
                        b1.create_task(
                            source_uri="https://93.184.216.34/crash-after-add.torrent",
                            save_path="/nas/pool0/u10001/data/MediaLibrary",
                        )
                self.assertEqual(len(added_tags), added_before + 1)
                orphan_tag = added_tags[-1]
                orphan_h = "cccc" * 10
                tag_to_hash[orphan_tag] = orphan_h

                # Cold restart from disk (simulating crash before in-memory state could flush)
                b2 = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=qb_drv,
                    wall_clock=lambda: now_clock[0],
                )
                self.assertEqual(b2.get_status()["tasks"], [])
                self.assertEqual(deleted_hashes, [orphan_h])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_real_drivers_read_4500_file_manifests_and_qbittorrent_selective_priority_zero(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlparse
        from hub.services.download_service import MotrixServerRpcDriver, QbittorrentWebApiDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            big_save = pool_mount / "u10001" / "data" / "Big4500"
            sel_save = pool_mount / "u10001" / "data" / "QbSelective"
            (big_save / "shards").mkdir(parents=True)
            sel_save.mkdir(parents=True)

            qb_files_json: list[dict[str, Any]] = []
            mx_files_json: list[dict[str, Any]] = []
            for idx in range(4500):
                rel = f"shards/part-{idx:05d}.bin"
                qb_files_json.append(
                    {
                        "index": idx,
                        "name": rel,
                        "size": 1,
                        "progress": 1.0,
                        "priority": 1,
                        "is_seed": True,
                        "availability": 1.0,
                    }
                )
                mx_files_json.append(
                    {"path": str(big_save / rel), "size": 1, "completedBytes": 1, "selected": True}
                )

            qb_corrupt_mode = [False]

            class RealDriversHttpHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    parsed = urlparse(self.path)
                    qs = parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        h = (qs.get("hashes") or [""])[0]
                        if h == "4500" * 10:
                            doc = [
                                {
                                    "hash": h,
                                    "progress": 1.0,
                                    "amount_left": 0,
                                    "size": 4500,
                                    "save_path": str(big_save),
                                    "state": "uploading",
                                }
                            ]
                        else:
                            doc = [
                                {
                                    "hash": h,
                                    "progress": 1.0,
                                    "amount_left": 0,
                                    "size": 12,
                                    "total_size": 1012,
                                    "save_path": str(sel_save),
                                    "state": "uploading",
                                }
                            ]
                        payload = json.dumps(doc).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if parsed.path == "/api/v2/torrents/files":
                        h = (qs.get("hash") or [""])[0]
                        if qb_corrupt_mode[0]:
                            payload = b'[{"name": "truncated"'
                        elif h == "4500" * 10:
                            payload = json.dumps(qb_files_json).encode("utf-8")
                            assert len(payload) > 400_000
                        else:
                            payload = json.dumps(
                                [
                                    {"name": "selected.bin", "size": 12, "progress": 1.0, "priority": 1},
                                    {"name": "unselected.bin", "size": 1000, "progress": 0.0, "priority": 0},
                                ]
                            ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    _ = self.rfile.read(length) if length > 0 else b""
                    if self.path == "/api/v2/torrents/add":
                        self.send_response(200)
                        self.send_header("Content-Length", "3")
                        self.end_headers()
                        self.wfile.write(b"Ok.")
                        return
                    if self.path == "/rpc/command/command%3AcreateTask":
                        payload = json.dumps(
                            {"protocol": "motrix-rpc-v1", "ok": True, "value": {"outcome": "created", "taskId": "mx-4500"}}
                        ).encode("utf-8")
                    elif self.path == "/rpc/query/query%3AgetTaskDetail":
                        payload = json.dumps(
                            {
                                "protocol": "motrix-rpc-v1",
                                "ok": True,
                                "value": {
                                    "status": "completed",
                                    "transitionPhase": "idle",
                                    "totalBytes": 4500,
                                    "downloadedBytes": 4500,
                                    "saveDir": str(big_save),
                                },
                            }
                        ).encode("utf-8")
                    elif self.path == "/rpc/query/query%3AgetTaskFiles":
                        payload = json.dumps(
                            {"protocol": "motrix-rpc-v1", "ok": True, "value": mx_files_json}
                        ).encode("utf-8")
                        assert len(payload) > 550_000
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), RealDriversHttpHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base_url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                qb_drv = QbittorrentWebApiDriver(api_url=base_url, poll_attempts=1, poll_interval_sec=0.0)
                qb_backend = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=root / "qb-real-4500-state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=qb_drv,
                )
                mx_drv = MotrixServerRpcDriver(api_url=base_url)
                mx_backend = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "mx-real-4500-state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=mx_drv,
                )
                t_qb4500 = qb_backend.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{'4500' * 10}&dn=QbBig4500",
                    save_path="/nas/pool0/u10001/data/Big4500",
                )
                t_mx4500 = mx_backend.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{'9999' * 10}&dn=MxBig4500",
                    save_path="/nas/pool0/u10001/data/Big4500",
                )
                for idx in range(4500):
                    (big_save / f"shards/part-{idx:05d}.bin").write_bytes(b"x")

                # 1. Real QbittorrentWebApiDriver reads >450 KiB 4,500-file JSON and verifies completion
                v_qb = qb_backend.mutate_task(task_id=t_qb4500["id"], action="verify_complete")["task"]
                self.assertTrue(v_qb["serverConfirmedCompleted"])
                self.assertEqual(v_qb["status"], "completed")

                # Invalid JSON from qBittorrent converts to structured `ENGINE_RPC_ERROR`
                qb_corrupt_mode[0] = True
                with self.assertRaises(SecurityBoundaryError) as ctx_corrupt:
                    qb_drv.query_task_completion("4500" * 10)
                self.assertEqual(ctx_corrupt.exception.code, "ENGINE_RPC_ERROR")
                qb_corrupt_mode[0] = False

                # 2. Real QbittorrentWebApiDriver selective download (`priority=0` unselected file skipped)
                t_sel = qb_backend.create_task(
                    source_uri=f"magnet:?xt=urn:btih:{'beef' * 10}&dn=QbSelective",
                    save_path="/nas/pool0/u10001/data/QbSelective",
                )
                (sel_save / "selected.bin").write_bytes(b"12BYTES_OK!!")
                v_sel = qb_backend.mutate_task(task_id=t_sel["id"], action="verify_complete")["task"]
                self.assertTrue(v_sel["serverConfirmedCompleted"])
                self.assertEqual(v_sel["sizeText"], "12 B")

                # 3. Real MotrixServerRpcDriver reads >600 KiB 4,500-file JSON and verifies completion
                v_mx = mx_backend.mutate_task(task_id=t_mx4500["id"], action="verify_complete")["task"]
                self.assertTrue(v_mx["serverConfirmedCompleted"])
                self.assertEqual(v_mx["status"], "completed")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_resolved_delete_defers_for_pending_sibling_post_add_503_and_offline_pool_file_cleanup(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlparse
        from hub.services.download_service import QbittorrentWebApiDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "MediaLibrary"
            save_dir.mkdir(parents=True)

            added_tags: list[str] = []
            deleted_hashes: list[str] = []
            tag_to_hash: dict[str, str] = {}
            info_503_flag = [False]

            class MockQbHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    parsed = urlparse(self.path)
                    qs = parse_qs(parsed.query)
                    if parsed.path == "/api/v2/torrents/info":
                        if info_503_flag[0]:
                            self.send_response(503)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        q_tag = (qs.get("tag") or [""])[0]
                        if q_tag and q_tag in tag_to_hash:
                            payload = json.dumps([{"hash": tag_to_hash[q_tag], "tags": q_tag}]).encode("utf-8")
                        elif "hashes" in qs:
                            h = qs["hashes"][0]
                            payload = json.dumps(
                                [{"hash": h, "progress": 0.4, "amount_left": 60, "size": 100, "state": "downloading"}]
                            ).encode("utf-8")
                        else:
                            payload = b"[]"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if parsed.path == "/api/v2/torrents/files":
                        payload = b"[]"
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(length).decode("utf-8") if length > 0 else ""
                    form = parse_qs(raw)
                    if self.path == "/api/v2/torrents/add":
                        added_tags.append((form.get("tags") or [""])[0])
                        self.send_response(200)
                        self.send_header("Content-Length", "3")
                        self.end_headers()
                        self.wfile.write(b"Ok.")
                        return
                    if self.path == "/api/v2/torrents/delete":
                        deleted_hashes.append((form.get("hashes") or [""])[0])
                        self.send_response(200)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = ThreadingHTTPServer(("127.0.0.1", 0), MockQbHandler)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                qb_drv = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{srv.server_address[1]}",
                    poll_attempts=1,
                    poll_interval_sec=0.0,
                )
                state_dir = root / "qb-r6-state"
                b1 = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=qb_drv,
                )

                # 1. P1 #5: Queue A and B; let A's tag resolve BEFORE deleting A while B is still pending ->
                # deleting A MUST NOT immediately delete the engine hash; when B resolves to the same hash, 0 deletes!
                t_a = b1.create_task(
                    source_uri="https://93.184.216.34/normal-del-a.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                t_b = b1.create_task(
                    source_uri="https://93.184.216.34/normal-del-b.torrent",
                    save_path="/nas/pool0/u10001/data/MediaLibrary",
                )
                tag_a, tag_b = added_tags[0], added_tags[1]
                shared_hash = "1122" * 10
                tag_to_hash[tag_a] = shared_hash  # A resolves before `mutate_task(A, "delete")`!
                b1.mutate_task(task_id=t_a["id"], action="delete")
                self.assertEqual(deleted_hashes, [])

                tag_to_hash[tag_b] = shared_hash  # Now B resolves to `shared_hash`
                st_b = b1.get_status()
                self.assertEqual([t["id"] for t in st_b["tasks"]], [t_b["id"]])
                self.assertEqual(deleted_hashes, [])
                b1.mutate_task(task_id=t_b["id"], action="delete")
                self.assertEqual(deleted_hashes, [shared_hash])
                deleted_hashes.clear()

                # 2. P2 #6 ①: `/api/v2/torrents/add` returns `Ok.`, then `/api/v2/torrents/info` returns HTTP 503
                # (`ENGINE_RPC_ERROR`) -> after recovery and restart: 1 add, 0 active tasks, 1 engine delete!
                adds_before_503 = len(added_tags)
                info_503_flag[0] = True
                with self.assertRaises(SecurityBoundaryError) as ctx_503:
                    b1.create_task(
                        source_uri="https://93.184.216.34/add-ok-info-503.torrent",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
                self.assertEqual(ctx_503.exception.code, "ENGINE_RPC_ERROR")
                self.assertEqual(len(added_tags), adds_before_503 + 1)
                tag_503 = added_tags[-1]
                hash_503 = "5030" * 10
                info_503_flag[0] = False
                tag_to_hash[tag_503] = hash_503

                b_restarted = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=state_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=qb_drv,
                )
                self.assertEqual(b_restarted.get_status()["tasks"], [])
                self.assertEqual(deleted_hashes, [hash_503])
                deleted_hashes.clear()

                # 3. P2 #6 ②: Cancel 129 unresolved tasks in a row; earliest tag must NOT be evicted and must trigger delete!
                cancelled_tags: list[str] = []
                for idx in range(129):
                    t_c = b_restarted.create_task(
                        source_uri=f"https://93.184.216.34/batch-{idx}.torrent",
                        save_path="/nas/pool0/u10001/data/MediaLibrary",
                    )
                    cancelled_tags.append(added_tags[-1])
                    b_restarted.mutate_task(task_id=t_c["id"], action="delete")
                self.assertEqual(len(b_restarted._state["cancelledPending"]), 129)
                earliest_hash = "0001" * 10
                tag_to_hash[cancelled_tags[0]] = earliest_hash
                b_restarted.get_status()
                self.assertEqual(deleted_hashes, [earliest_hash])
            finally:
                srv.shutdown()
                srv.server_close()

            # 4. P2 #7: Move away simulated data pool before `delete_with_files=True`;
            # restore data pool and restart -> queue is empty AND payload + sidecar files are deleted!
            offline_state_dir = root / "mx-offline-del-state"
            mx_stub = StubDownloadDriver()
            mx_b1 = DownloadBackend(
                provider_id="motrix",
                state_dir=offline_state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=mx_stub,
            )
            t_off = mx_b1.create_task(
                source_uri="https://93.184.216.34/offline-movie.mkv",
                save_path="/nas/pool0/u10001/data/MediaLibrary",
            )
            gid_off = mx_b1._state["tasks"][0]["engineGid"]
            payload_file = save_dir / "offline-movie.mkv"
            sidecar_file = save_dir / "offline-movie.mkv.aria2"
            payload_file.write_bytes(b"incomplete-payload-bytes")
            sidecar_file.write_bytes(b"aria2-control-data")
            mx_stub.completion_by_gid[gid_off] = {
                "engineCompleted": False,
                "totalBytes": 1000,
                "downloadedBytes": 24,
                "files": [{"path": str(payload_file), "size": 1000, "completedBytes": 24}],
            }

            moved_pool = root / "nas_pool0_offline"
            pool_mount.rename(moved_pool)
            del_res = mx_b1.mutate_task(task_id=t_off["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_res["ok"])
            self.assertTrue(del_res.get("deferredFileCleanup"))

            # Restore simulated data pool and restart backend
            moved_pool.rename(pool_mount)
            mx_b2 = DownloadBackend(
                provider_id="motrix",
                state_dir=offline_state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=mx_stub,
            )
            self.assertEqual(mx_b2.get_status()["tasks"], [])
            self.assertFalse(payload_file.exists())
            self.assertFalse(sidecar_file.exists())

    def test_cleanup_manifest_offload_legacy_migration_and_deferred_artifact_purge(self) -> None:
        import errno
        from unittest import mock
        from hub.services import download_service as dl_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "BigMedia"
            save_dir.mkdir(parents=True)

            # 1. >256-file (420 files) incomplete task deleted while pool is offline ->
            #    offloaded to `cleanup_manifests/<task_id>.json`, state JSON stays compact, and ALL 420 files cleaned on remount!
            state_dir = root / "dl-cleanup-offload"
            stub = StubDownloadDriver()
            b1 = DownloadBackend(
                provider_id="motrix",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=stub,
            )
            t_big = b1.create_task(
                source_uri="https://93.184.216.34/big-pack",
                save_path="/nas/pool0/u10001/data/BigMedia",
            )
            gid_big = b1._state["tasks"][0]["engineGid"]
            files_420: list[dict[str, Any]] = []
            for idx in range(420):
                fpath = save_dir / "pack" / f"part-{idx:03d}.bin"
                fpath.parent.mkdir(parents=True, exist_ok=True)
                fpath.write_bytes(b"chunk-data")
                files_420.append({"path": str(fpath), "size": 100, "completedBytes": 10})
            stub.completion_by_gid[gid_big] = {
                "engineCompleted": False,
                "totalBytes": 42000,
                "downloadedBytes": 4200,
                "files": files_420,
            }

            offline_mount = root / "pool_away"
            pool_mount.rename(offline_mount)
            # First simulate `_persist_locked()` failure during `mutate_task(delete)` ->
            # `cleanup_manifests` MUST be rolled back if new, and snapshot MUST survive!
            with mock.patch.object(b1, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    b1.mutate_task(task_id=t_big["id"], action="delete", delete_with_files=True)
            self.assertTrue((state_dir / "snapshots" / f"{t_big['id']}.json").exists())
            self.assertFalse((state_dir / "cleanup_manifests" / f"{t_big['id']}.json").exists())
            self.assertEqual(len(b1._state["tasks"]), 1)

            # Now `mutate_task(delete)` succeeds while pool offline -> offloads 420-file manifest cleanly
            del_res = b1.mutate_task(task_id=t_big["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_res.get("deferredFileCleanup"))
            cm_path = state_dir / "cleanup_manifests" / f"{t_big['id']}.json"
            self.assertTrue(cm_path.is_file())
            self.assertLess((state_dir / "motrix-state.json").stat().st_size, 16 * 1024)
            cm_doc = json.loads(cm_path.read_text(encoding="utf-8"))
            self.assertEqual(len(cm_doc["files"]), 420)

            # Remount pool & restart: if `_persist_locked()` fails during `reconcile_pending_file_cleanup`,
            # artifacts MUST NOT be unlinked prematurely; on recovery, all 420 files & artifacts vanish!
            offline_mount.rename(pool_mount)
            with mock.patch.object(b1, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    b1.get_status()
            self.assertTrue((state_dir / "snapshots" / f"{t_big['id']}.json").exists())
            self.assertTrue(cm_path.exists())

            b2 = DownloadBackend(
                provider_id="motrix",
                state_dir=state_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=stub,
            )
            self.assertEqual(b2._state["pendingFileCleanup"], [])
            self.assertFalse(cm_path.exists())
            self.assertFalse((state_dir / "snapshots" / f"{t_big['id']}.json").exists())
            self.assertFalse((save_dir / "pack").exists())

            # 2. Legacy inline `preDeleteManifest` in state JSON migrates to `cleanup_manifests/` on load
            legacy_dir = root / "dl-legacy-cm"
            legacy_file = save_dir / "legacy-leftover.bin"
            b_leg_seed = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=legacy_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
            )
            t_leg = b_leg_seed.create_task(
                source_uri="https://93.184.216.34/legacy-leftover.bin",
                save_path="/nas/pool0/u10001/data/BigMedia",
            )
            legacy_file.write_bytes(b"old-partial")
            raw_leg = {
                "downloadLimitMib": 80,
                "uploadLimitMib": 20,
                "tasks": [],
                "cancelledPending": [],
                "pendingFileCleanup": [
                    {
                        "id": t_leg["id"],
                        "name": "legacy-leftover.bin",
                        "savePath": "/nas/pool0/u10001/data/BigMedia",
                        "createdAtNs": 1,
                        "serverConfirmedCompleted": False,
                        "percent": 20,
                        "preDeleteManifest": {
                            "engineCompleted": False,
                            "downloadedBytes": 11,
                            "files": [{"path": str(legacy_file), "size": 100, "completedBytes": 11}],
                        },
                    }
                ],
            }
            atomic_write_private_json(legacy_dir / "qbittorrent-state.json", raw_leg, mode=0o600)
            b_leg = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=legacy_dir,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
            )
            self.assertFalse(legacy_file.exists())
            self.assertEqual(b_leg._state["pendingFileCleanup"], [])
            persisted_leg = json.loads((legacy_dir / "qbittorrent-state.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted_leg["pendingFileCleanup"], [])

            # 3. Oversized manifest truncation keeps `cleanup_manifests/<id>.json` <= MAX_CLEANUP_MANIFEST_BYTES
            with mock.patch.object(dl_mod, "MAX_CLEANUP_MANIFEST_BYTES", 512):
                b2._save_task_cleanup_manifest_locked(
                    "qb-task-bounded01",
                    {
                        "engineCompleted": False,
                        "downloadedBytes": 100,
                        "files": [{"path": f"item-{i:03d}.bin", "size": 10, "completedBytes": 5} for i in range(40)],
                    },
                )
                trunc_doc = json.loads((state_dir / "cleanup_manifests" / "qb-task-bounded01.json").read_text(encoding="utf-8"))
                self.assertLessEqual(
                    (state_dir / "cleanup_manifests" / "qb-task-bounded01.json").stat().st_size,
                    512,
                )
                self.assertGreater(len(trunc_doc["files"]), 0)
                self.assertLess(len(trunc_doc["files"]), 40)

    def test_mounted_missing_save_dir_sibling_protection_reconciler_circuit_break_and_rollbacks(self) -> None:
        import errno
        from unittest import mock
        from hub.services import download_service as dl_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            parent_dir = data_dir / "ParentDir"
            child_dir = parent_dir / "SubDir"
            parent_dir.mkdir(parents=True)
            child_dir.mkdir(parents=True)

            # 1. Mounted pool with deleted/symlink `host_save_dir` completes immediately (not wedged),
            #    while offline pool defers!
            mounted_flag = [True]
            stub = StubDownloadDriver()
            b1 = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "dl-edge-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=stub,
                require_pool_mount=True,
                mount_checker=lambda _p: mounted_flag[0],
            )
            t_gone = b1.create_task(
                source_uri="https://93.184.216.34/gone.iso",
                save_path="/nas/pool0/u10001/data/ParentDir/SubDir",
            )
            gid_gone = b1._state["tasks"][0]["engineGid"]
            (child_dir / "gone.iso").write_bytes(b"partial")
            stub.completion_by_gid[gid_gone] = {
                "engineCompleted": False,
                "totalBytes": 100,
                "downloadedBytes": 7,
                "files": [{"path": str(child_dir / "gone.iso"), "size": 100, "completedBytes": 7}],
            }
            (child_dir / "gone.iso").unlink()
            child_dir.rmdir()
            del_gone = b1.mutate_task(task_id=t_gone["id"], action="delete", delete_with_files=True)
            self.assertFalse(del_gone.get("deferredFileCleanup", False))
            self.assertEqual(b1._state["pendingFileCleanup"], [])

            # 2. Overlapping sibling with failed `query_task_completion` defers cleanup instead of deleting!
            child_dir.mkdir(parents=True, exist_ok=True)
            shared_file = child_dir / "shared-episode.mkv"

            class FlakySiblingDriver(StubDownloadDriver):
                def __init__(self) -> None:
                    super().__init__()
                    self.fail_gid: str | None = None
                    self.query_calls: list[str] = []
                    self.resolve_calls: list[str] = []
                    self.supports_correlation_tag = True

                def resolve_pending_gid(self, engine_gid: str) -> str:
                    self.resolve_calls.append(engine_gid)
                    if self.fail_gid == "__UNAVAIL__":
                        raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "down", 503)
                    return engine_gid

                def query_task_completion(self, engine_gid: str) -> dict[str, Any]:
                    self.query_calls.append(engine_gid)
                    if self.fail_gid == "__UNAVAIL__":
                        raise SecurityBoundaryError("ENGINE_UNAVAILABLE", "down", 503)
                    if self.fail_gid == engine_gid:
                        raise SecurityBoundaryError("ENGINE_RPC_ERROR", "sibling metadata error", 502)
                    return super().query_task_completion(engine_gid)

                def add_uri(
                    self, uri: str, host_save_dir: Path, task_name: str, *, correlation_tag: str | None = None
                ) -> str:
                    return super().add_uri(uri, host_save_dir, task_name)

            flaky = FlakySiblingDriver()
            b_sib = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-sib-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=flaky,
            )
            t_parent = b_sib.create_task(
                source_uri="https://93.184.216.34/shared-episode.mkv",
                save_path="/nas/pool0/u10001/data/ParentDir",
            )
            t_child = b_sib.create_task(
                source_uri="https://93.184.216.34/shared-episode.mkv",
                save_path="/nas/pool0/u10001/data/ParentDir/SubDir",
            )
            shared_file.write_bytes(b"shared-partial-bytes")
            gid_p = b_sib._state["tasks"][1]["engineGid"]
            gid_c = b_sib._state["tasks"][0]["engineGid"]
            flaky.completion_by_gid[gid_c] = {
                "engineCompleted": False,
                "totalBytes": 1000,
                "downloadedBytes": 20,
                "files": [{"path": str(shared_file), "size": 1000, "completedBytes": 20}],
            }
            flaky.fail_gid = gid_p
            del_c = b_sib.mutate_task(task_id=t_child["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_c.get("deferredFileCleanup"))
            self.assertTrue(shared_file.exists())

            # Once parent sibling reports its own non-overlapping file, child's deferred cleanup completes!
            flaky.fail_gid = None
            flaky.completion_by_gid[gid_p] = {
                "engineCompleted": False,
                "totalBytes": 500,
                "downloadedBytes": 10,
                "files": [{"path": str(parent_dir / "other-only.iso"), "size": 500, "completedBytes": 10}],
            }
            b_sib.get_status()
            self.assertFalse(shared_file.exists())
            self.assertEqual(b_sib._state["pendingFileCleanup"], [])

            # 3. Reconciler circuit-breaks on 1st ENGINE_UNAVAILABLE instead of polling all N tasks!
            t_extra1 = b_sib.create_task(
                source_uri="https://93.184.216.34/e1.iso",
                save_path="/nas/pool0/u10001/data/ParentDir",
            )
            t_extra2 = b_sib.create_task(
                source_uri="https://93.184.216.34/e2.iso",
                save_path="/nas/pool0/u10001/data/ParentDir",
            )
            flaky.query_calls.clear()
            flaky.fail_gid = "__UNAVAIL__"
            # `get_status()` MUST stop on the 1st ENGINE_UNAVAILABLE and still return cached task views cleanly!
            st_down = b_sib.get_status()
            self.assertEqual(len(st_down["tasks"]), 3)
            self.assertEqual(len(flaky.query_calls), 1)

            # Offline `delete_with_files=True` MUST NOT wipe engine torrent if `query_task_completion` fails with ENGINE_UNAVAILABLE
            actions_before = list(flaky.actions)
            with self.assertRaises(SecurityBoundaryError) as ctx_unavail_del:
                b_sib.mutate_task(task_id=t_extra1["id"], action="delete", delete_with_files=True)
            self.assertEqual(ctx_unavail_del.exception.code, "ENGINE_UNAVAILABLE")
            self.assertEqual(flaky.actions, actions_before)
            flaky.fail_gid = None

            # 4. Offline `mutate_task` on `pending-tag:` task: `delete` defers offline, `pause` raises ENGINE_UNAVAILABLE
            pending_task_id = "qb-task-offlinepend1"
            b_sib._state["tasks"].insert(
                0,
                {
                    "id": pending_task_id,
                    "engineGid": "pending-tag:xmhub-offlinetag1",
                    "name": "offline.torrent",
                    "sourceUri": "https://93.184.216.34/offline.torrent",
                    "sizeText": "待解析",
                    "expectedBytes": 0,
                    "createdAtNs": 1,
                    "preexistingTarget": None,
                    "downloadSpeedText": "0 B/s",
                    "uploadSpeedText": "0 B/s",
                    "etaText": "待解析",
                    "percent": 0,
                    "serverConfirmedCompleted": False,
                    "status": "transferring",
                    "category": "downloading",
                    "savePath": "/nas/pool0/u10001/data/ParentDir",
                    "peersText": "",
                },
            )
            flaky.fail_gid = "__UNAVAIL__"
            with self.assertRaises(SecurityBoundaryError):
                b_sib.mutate_task(task_id=pending_task_id, action="pause")
            del_pend_res = b_sib.mutate_task(task_id=pending_task_id, action="delete", delete_with_files=False)
            self.assertTrue(del_pend_res.get("deferredEngineCancel"))
            flaky.fail_gid = None
            b_sib._state["cancelledPending"] = []

            # 4b. Deleting a resolved task with `files: []` (metadata empty) while another `pending-tag:` task exists
            #     MUST NOT cache an empty cleanup manifest; once files arrive & pending sibling resolves, reconciler
            #     re-queries `query_task_completion` and cleans up the downloaded file!
            late_file = parent_dir / "late-meta-pack.bin"
            t_meta_wait = b_sib.create_task(
                source_uri="https://93.184.216.34/late-meta-pack.bin",
                save_path="/nas/pool0/u10001/data/ParentDir",
            )
            gid_meta = next(t for t in b_sib._state["tasks"] if t["id"] == t_meta_wait["id"])["engineGid"]
            late_file.write_bytes(b"late-arrived-payload")
            flaky.completion_by_gid[gid_meta] = {"engineCompleted": False, "status": "metaDL", "files": []}
            other_pend_id = "qb-task-waitother1"
            b_sib._state["tasks"].insert(
                0,
                {
                    "id": other_pend_id,
                    "engineGid": "pending-tag:xmhub-waitother1",
                    "name": "waitother.torrent",
                    "sourceUri": "https://93.184.216.34/waitother.torrent",
                    "sizeText": "待解析",
                    "expectedBytes": 0,
                    "createdAtNs": 1,
                    "preexistingTarget": None,
                    "downloadSpeedText": "0 B/s",
                    "uploadSpeedText": "0 B/s",
                    "etaText": "待解析",
                    "percent": 0,
                    "serverConfirmedCompleted": False,
                    "status": "transferring",
                    "category": "downloading",
                    "savePath": "/nas/pool0/u10001/data/ParentDir",
                    "peersText": "",
                },
            )
            del_meta_res = b_sib.mutate_task(task_id=t_meta_wait["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_meta_res.get("deferredEngineCancel"))
            self.assertFalse((b_sib.cleanup_manifests_dir / f"{t_meta_wait['id']}.json").exists())
            # Now metadata files arrive and the other pending-tag task is removed
            flaky.completion_by_gid[gid_meta] = {
                "engineCompleted": False,
                "totalBytes": 100,
                "downloadedBytes": 20,
                "files": [{"path": str(late_file), "size": 100, "completedBytes": 20}],
            }
            b_sib._state["tasks"] = [t for t in b_sib._state["tasks"] if t["id"] != other_pend_id]
            b_sib.get_status()
            self.assertFalse(late_file.exists())
            self.assertEqual(b_sib._state["cancelledPending"], [])

            # 5. `create_task` pre-check on `MAX_CANCELLED_PENDING_ENTRIES` prevents calling `driver.add_uri` when queue stays full
            with mock.patch.object(dl_mod, "MAX_CANCELLED_PENDING_ENTRIES", 2):
                b_sib._state["cancelledPending"] = [
                    {"id": "c1", "pendingGid": "pending-tag:t1", "savePath": "/nas/pool0/u10001/data/ParentDir", "deleteWithFiles": False, "cancelledAt": 1},
                    {"id": "c2", "pendingGid": "pending-tag:t2", "savePath": "/nas/pool0/u10001/data/ParentDir", "deleteWithFiles": False, "cancelledAt": 2},
                ]
                added_before_full = len(flaky.added)
                with self.assertRaises(SecurityBoundaryError) as ctx_full:
                    b_sib.create_task(
                        source_uri="https://93.184.216.34/blocked-by-queue.iso",
                        save_path="/nas/pool0/u10001/data/ParentDir",
                    )
                self.assertEqual(ctx_full.exception.code, "CANCEL_QUEUE_FULL")
                self.assertEqual(len(flaky.added), added_before_full)
                b_sib._state["cancelledPending"] = []

            # 6. `_persist_locked()` failure rollbacks on `update_speed_limits`, `report_engine_progress`, and `mutate_task`
            t_e2_mem = next(t for t in b_sib._state["tasks"] if t["id"] == t_extra2["id"])
            flaky.completion_by_gid[t_e2_mem["engineGid"]] = {
                "engineCompleted": False,
                "totalBytes": 1000,
                "downloadedBytes": 100,
                "files": [],
            }
            b_sib.get_status()
            t_e2_mem = next(t for t in b_sib._state["tasks"] if t["id"] == t_extra2["id"])
            before_e2 = dict(t_e2_mem)
            with mock.patch.object(b_sib, "_persist_locked", side_effect=OSError(errno.ENOSPC, "disk full")):
                with self.assertRaises(OSError):
                    b_sib.update_speed_limits(download_limit_mib=150, upload_limit_mib=50)
                self.assertEqual(b_sib._state["downloadLimitMib"], 80)
                self.assertEqual(b_sib._state["uploadLimitMib"], 20)

                with self.assertRaises(OSError):
                    b_sib.report_engine_progress(task_id=t_extra2["id"], percent=75, size_text="100 MiB")
                t_e2_after_prog = next(t for t in b_sib._state["tasks"] if t["id"] == t_extra2["id"])
                self.assertEqual(t_e2_after_prog, before_e2)

                with self.assertRaises(OSError):
                    b_sib.mutate_task(task_id=t_extra2["id"], action="pause")
                t_e2_after_pause = next(t for t in b_sib._state["tasks"] if t["id"] == t_extra2["id"])
                self.assertEqual(t_e2_after_pause, before_e2)

                with self.assertRaises(OSError):
                    b_sib.mutate_task(task_id=t_extra2["id"], action="resume")
                t_e2_after_resume = next(t for t in b_sib._state["tasks"] if t["id"] == t_extra2["id"])
                self.assertEqual(t_e2_after_resume, before_e2)

                with self.assertRaises(OSError):
                    b_sib.mutate_task(task_id=t_extra2["id"], action="delete")
                self.assertTrue(any(t["id"] == t_extra2["id"] for t in b_sib._state["tasks"]))

            # 7. `QbittorrentWebApiDriver`: pre-connect ConnectionRefusedError / HTTP 400 / `"Fails."` sets `add_rejected=True`
            #    (no `cancelledPending`), whereas post-connect TimeoutError keeps conservative `cancelledPending`!
            import socket as _sock
            with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as closed_s:
                closed_s.bind(("127.0.0.1", 0))
                closed_port = closed_s.getsockname()[1]
            down_qb = QbittorrentWebApiDriver(
                api_url=f"http://127.0.0.1:{closed_port}",
                timeout_sec=5.0,
                poll_attempts=1,
                poll_interval_sec=0.0,
            )
            b_qb_reject = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-qb-reject",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=down_qb,
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_refused:
                b_qb_reject.create_task(
                    source_uri="https://93.184.216.34/refused.torrent",
                    save_path="/nas/pool0/u10001/data/ParentDir",
                )
            self.assertEqual(ctx_refused.exception.code, "ENGINE_UNAVAILABLE")
            self.assertEqual(b_qb_reject._state["cancelledPending"], [])
            self.assertNotIn("pendingSubmissions", b_qb_reject._state)

            # HTTP 400 / `"Fails."` -> `add_rejected=True`, no `cancelledPending`
            qb_mode = ["http400"]

            class RejectHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or 0)
                    if length > 0:
                        self.rfile.read(length)
                    if qb_mode[0] == "http400":
                        self.send_response(400)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if qb_mode[0] == "fails":
                        self.send_response(200)
                        self.send_header("Content-Length", "6")
                        self.end_headers()
                        self.wfile.write(b"Fails.")
                        return
                    # Post-connect timeout / drop: read request, sleep past socket timeout
                    time.sleep(0.5)

            rej_srv = ThreadingHTTPServer(("127.0.0.1", 0), RejectHandler)
            threading.Thread(target=rej_srv.serve_forever, daemon=True).start()
            try:
                live_qb = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{rej_srv.server_address[1]}",
                    timeout_sec=2.0,
                    poll_attempts=1,
                    poll_interval_sec=0.0,
                )
                b_qb_reject.driver = live_qb

                for mode in ("http400", "fails"):
                    qb_mode[0] = mode
                    with self.assertRaises(SecurityBoundaryError) as ctx_r:
                        b_qb_reject.create_task(
                            source_uri="https://93.184.216.34/bad.torrent",
                            save_path="/nas/pool0/u10001/data/ParentDir",
                        )
                    self.assertEqual(ctx_r.exception.code, "ENGINE_RPC_ERROR")
                    self.assertEqual(b_qb_reject._state["cancelledPending"], [])

                # Post-connect timeout MUST keep conservative `cancelledPending` entry!
                live_qb.timeout_sec = 0.2
                qb_mode[0] = "timeout"
                with self.assertRaises(SecurityBoundaryError) as ctx_to:
                    b_qb_reject.create_task(
                        source_uri="https://93.184.216.34/ambiguous.torrent",
                        save_path="/nas/pool0/u10001/data/ParentDir",
                    )
                self.assertEqual(ctx_to.exception.code, "ENGINE_UNAVAILABLE")
                self.assertEqual(len(b_qb_reject._state["cancelledPending"]), 1)
            finally:
                rej_srv.shutdown()
                rej_srv.server_close()

    def test_self_audit_download_ssrf_naming_qb_auth_reconcile_and_delete_protections(self) -> None:
        from unittest import mock
        from hub.services.download_service import (
            DownloadRequestHandler,
            infer_download_task_name,
            validate_download_source_uri,
        )

        # 1. Invalid / out-of-range URL port rejected cleanly as SecurityBoundaryError
        for bad_uri in ("https://93.184.216.34:99999/file.iso", "https://93.184.216.34:notaport/file.iso"):
            with self.assertRaises(SecurityBoundaryError) as ctx_port:
                validate_download_source_uri(bad_uri)
            self.assertEqual(ctx_port.exception.code, "UNSUPPORTED_DOWNLOAD_SCHEME")

        # 2. infer_download_task_name rejects "." / ".." and truncates multi-byte UTF-8 without exceeding 180 bytes
        self.assertEqual(infer_download_task_name("https://93.184.216.34/.", fallback_index=7), "新建下载任务-7")
        self.assertEqual(infer_download_task_name("https://93.184.216.34/..", fallback_index=8), "新建下载任务-8")
        long_cjk = "测试" * 80
        inferred_cjk = infer_download_task_name(f"https://93.184.216.34/{long_cjk}.iso", fallback_index=1)
        self.assertLessEqual(len(inferred_cjk.encode("utf-8")), 180)
        inferred_cjk.encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "ParentDir").mkdir(parents=True)

            # 3. QbittorrentWebApiDriver: amount_left=None does NOT complete, and concurrent 403 serializes login
            qb_login_count = [0]
            qb_cookie_expired = [True]
            qb_lock = threading.Lock()

            class QbAuthAndTelemetryHandler(BaseHTTPRequestHandler):
                def log_message(self, _fmt: str, *args: Any) -> None:
                    return

                def do_POST(self) -> None:
                    ln = int(self.headers.get("Content-Length") or 0)
                    if ln > 0:
                        self.rfile.read(ln)
                    if self.path == "/api/v2/auth/login":
                        with qb_lock:
                            qb_login_count[0] += 1
                            qb_cookie_expired[0] = False
                        self.send_response(200)
                        self.send_header("Set-Cookie", "SID=fresh-sid; Path=/")
                        self.send_header("Content-Length", "3")
                        self.end_headers()
                        self.wfile.write(b"Ok.")
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_GET(self) -> None:
                    if self.path.startswith("/api/v2/torrents/info"):
                        if qb_cookie_expired[0] or "SID=fresh-sid" not in self.headers.get("Cookie", ""):
                            self.send_response(403)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        payload = json.dumps([
                            {
                                "hash": "hash-none-left",
                                "progress": 1.0,
                                "amount_left": None,
                                "size": 1024,
                                "save_path": str(pool_mount / "u10001" / "data" / "ParentDir"),
                                "state": "downloading",
                            }
                        ]).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    if self.path.startswith("/api/v2/torrents/files"):
                        if qb_cookie_expired[0] or "SID=fresh-sid" not in self.headers.get("Cookie", ""):
                            self.send_response(403)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        payload = json.dumps([
                            {
                                "name": "file.bin",
                                "size": 1024,
                                "progress": 1.0,
                                "priority": 1,
                            }
                        ]).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                        self.wfile.write(payload)
                        return
                    self.send_response(404)
                    self.end_headers()

            qb_srv = ThreadingHTTPServer(("127.0.0.1", 0), QbAuthAndTelemetryHandler)
            threading.Thread(target=qb_srv.serve_forever, daemon=True).start()
            try:
                cred_file = root / "qb-creds.json"
                atomic_write_private_json(cred_file, {"username": "admin", "password": "pw"}, mode=0o600)
                qb_drv = QbittorrentWebApiDriver(
                    api_url=f"http://127.0.0.1:{qb_srv.server_address[1]}",
                    credentials_file=cred_file,
                )
                # Initial login + 403 re-login test under concurrency
                qb_drv._authenticated = True
                qb_drv._login_gen = 1
                results_comp: list[dict[str, Any]] = []
                barrier = threading.Barrier(2)

                def _call_query() -> None:
                    barrier.wait(timeout=3.0)
                    results_comp.append(qb_drv.query_task_completion("hash-none-left"))

                th1 = threading.Thread(target=_call_query)
                th2 = threading.Thread(target=_call_query)
                th1.start()
                th2.start()
                th1.join(timeout=5.0)
                th2.join(timeout=5.0)
                self.assertEqual(qb_login_count[0], 1)
                self.assertEqual(len(results_comp), 2)
                self.assertFalse(results_comp[0]["engineCompleted"])
            finally:
                qb_srv.shutdown()
                qb_srv.server_close()

            # 4. DownloadBackend: pre-mkdir cap check, cancelledPending missing-in-engine prune, live pause override,
            #    deferred delete cleanup on unlink OSError, and completed sibling file protection
            drv = StubDownloadDriver()
            b = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "dl-audit-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            # Capacity rejection happens BEFORE creating BrandNewSaveDir
            with mock.patch("hub.services.download_service.MAX_DOWNLOAD_STATE_BYTES", 0):
                with self.assertRaises(SecurityBoundaryError) as ctx_cap:
                    with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                        b.create_task(
                            source_uri="https://93.184.216.34/a.bin",
                            save_path="/nas/pool0/u10001/data/BrandNewSaveDir",
                        )
                self.assertEqual(ctx_cap.exception.code, "STATE_CAPACITY_EXCEEDED")
            self.assertFalse((pool_mount / "u10001" / "data" / "BrandNewSaveDir").exists())

            # Create two tasks sharing ParentDir and test live status override (paused -> transferring) + sibling protection
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                t_done = b.create_task(
                    source_uri="https://93.184.216.34/shared.bin",
                    save_path="/nas/pool0/u10001/data/ParentDir",
                )
                t_active = b.create_task(
                    source_uri="https://93.184.216.34/other.bin",
                    save_path="/nas/pool0/u10001/data/ParentDir",
                )

            shared_file = pool_mount / "u10001" / "data" / "ParentDir" / "shared.bin"
            other_file = pool_mount / "u10001" / "data" / "ParentDir" / "other.bin"
            shared_file.write_bytes(b"completed-sibling-data")
            other_file.write_bytes(b"other-payload")

            raw_done = next(t for t in b._state["tasks"] if t["id"] == t_done["id"])
            raw_active = next(t for t in b._state["tasks"] if t["id"] == t_active["id"])
            done_gid = str(raw_done["engineGid"])
            active_gid = str(raw_active["engineGid"])

            drv.completion_by_gid[done_gid] = {
                "engineCompleted": True,
                "totalBytes": len(b"completed-sibling-data"),
                "files": [{"path": str(shared_file), "size": len(b"completed-sibling-data")}],
            }
            b.mutate_task(task_id=t_done["id"], action="verify_complete")

            # Live reconcile overrides local "paused" when engine reports active "downloading"
            with b._lock:
                raw_active = next(t for t in b._state["tasks"] if t["id"] == t_active["id"])
                raw_active["status"] = "paused"
            drv.completion_by_gid[active_gid] = {
                "engineCompleted": False,
                "status": "downloading",
                "totalBytes": 100,
                "downloadedBytes": 40,
                "downloadSpeed": 10,
                "uploadSpeed": 0,
                "files": [
                    {
                        "path": str(other_file),
                        "size": len(b"other-payload"),
                        "completedBytes": len(b"other-payload"),
                        "progress": 1.0,
                    },
                    {
                        "path": str(shared_file),
                        "size": len(b"completed-sibling-data"),
                        "completedBytes": len(b"completed-sibling-data"),
                        "progress": 1.0,
                    },
                ],
            }
            live_view = next(t for t in b.get_status()["tasks"] if t["id"] == t_active["id"])
            self.assertEqual(live_view["status"], "transferring")

            # Deleting t_active with deleteWithFiles=True protects completed sibling shared.bin & handles unlink OSError via deferred cleanup
            with mock.patch.object(Path, "unlink", side_effect=OSError("EBUSY")):
                del_res = b.mutate_task(task_id=t_active["id"], action="delete", delete_with_files=True)
            self.assertTrue(del_res["deferredFileCleanup"])
            self.assertTrue(shared_file.exists())
            self.assertTrue(other_file.exists())
            # Once unlink recovers, reconciling pendingFileCleanup deletes other.bin while STILL preserving completed sibling shared.bin!
            b.get_status()
            self.assertTrue(shared_file.exists())
            self.assertFalse(other_file.exists())

            # cancelledPending prunes missing-in-engine entries when delete fails + probe raises KeyError, retains when still present
            b._state["cancelledPending"] = [
                {"pendingGid": "gid-missing", "resolvedGid": "gid-missing", "deleteWithFiles": False, "cancelledAt": 1},
                {"pendingGid": "gid-present", "resolvedGid": "gid-present", "deleteWithFiles": False, "cancelledAt": 1},
            ]
            with (
                mock.patch.object(drv, "apply_action", side_effect=RuntimeError("delete failed")),
                mock.patch.object(
                    drv,
                    "query_task_completion",
                    side_effect=lambda gid: (_ for _ in ()).throw(KeyError(gid))
                    if gid == "gid-missing"
                    else {"status": "paused", "totalBytes": 100},
                ),
            ):
                with b._lock:
                    b._reconcile_cancelled_pending_locked(poll_unresolved=True)
            self.assertEqual([c["pendingGid"] for c in b._state["cancelledPending"]], ["gid-present"])

            # 5. DownloadRequestHandler: non-str field returns 400 INVALID_FIELD_TYPE, destructive delete records weight=5
            dl_ui = root / "dl-ui"
            dl_ui.mkdir()
            (dl_ui / "index.html").write_text("<html>__CSRF_TOKEN__ __SESSION_TOKEN__</html>", encoding="utf-8")
            dl_srv = DownloadHTTPServer(
                ("127.0.0.1", 0),
                backend=b,
                ui_dir=dl_ui,
                user_id="u10001",
                trusted_proxy=True,
            )
            t_dl = threading.Thread(target=dl_srv.serve_forever, daemon=True)
            t_dl.start()
            try:
                dl_base = f"http://127.0.0.1:{dl_srv.server_address[1]}/plugin/u10001/motrix"
                with urllib.request.urlopen(
                    urllib.request.Request(
                        f"{dl_base}/index.html",
                        headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.dl"},
                    ),
                    timeout=5,
                ) as r_dl:
                    dl_html = r_dl.read().decode("utf-8")
                dl_csrf, dl_sess = dl_html.replace("<html>", "").replace("</html>", "").split(" ", 1)

                with self.assertRaises(urllib.error.HTTPError) as ctx_non_str:
                    urllib.request.urlopen(
                        urllib.request.Request(
                            f"{dl_base}/api/tasks",
                            data=json.dumps({"sourceUri": 123, "savePath": "/nas/pool0/u10001/data/ParentDir"}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-Motrix-Session": dl_sess,
                                "X-CSRF-Token": dl_csrf,
                            },
                            method="POST",
                        ),
                        timeout=5,
                    )
                self.assertEqual(ctx_non_str.exception.code, 400)
                self.assertEqual(json.loads(ctx_non_str.exception.read().decode("utf-8"))["errorCode"], "INVALID_FIELD_TYPE")
                ctx_non_str.exception.close()

                recorded_weights: list[tuple[int, bool]] = []
                orig_eval = dl_srv.risk_controller.evaluate_and_record

                def spy_eval(*, source_fingerprint: str, weight: int, destructive: bool = False) -> None:
                    recorded_weights.append((weight, destructive))
                    orig_eval(source_fingerprint=source_fingerprint, weight=weight, destructive=destructive)

                with mock.patch.object(dl_srv.risk_controller, "evaluate_and_record", side_effect=spy_eval):
                    with urllib.request.urlopen(
                        urllib.request.Request(
                            f"{dl_base}/api/tasks/action",
                            data=json.dumps({"taskId": t_done["id"], "action": "delete", "deleteWithFiles": True}).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-Motrix-Session": dl_sess,
                                "X-CSRF-Token": dl_csrf,
                            },
                            method="POST",
                        ),
                        timeout=5,
                    ) as r_del:
                        self.assertEqual(r_del.status, 200)
                self.assertEqual(recorded_weights, [(5, True)])
            finally:
                dl_srv.shutdown()
                dl_srv.server_close()

    def test_round3_ssrf_magnet_case_spaces_dir_rollback_flush_and_pause_completed(self) -> None:
        import os
        from unittest import mock
        from hub.services.download_service import _extract_btih_hex, validate_download_source_uri

        # 1. SSRF: CGNAT (100.64.0.0/10), site-local (fec0::/10), *.localhost, ip6-loopback, 0.0.0.0/8, ::/96, Teredo, DEL
        for bad_uri in (
            "https://100.64.0.1/file.iso",
            "https://[fec0::1]/file.iso",
            "https://sub.localhost/file.iso",
            "https://ip6-loopback/file.iso",
            "https://0.1.2.3/file.iso",
            "https://[::ffff:100.64.0.1]/file.iso",
            "https://[::127.0.0.1]/file.iso",
            "https://[64:ff9b:1::7f00:1]/file.iso",
            "https://[64:ff9b:1::a9fe:a9fe]/file.iso",
            "https://[2001:0000:7f00:0001:0000:0000:aabb:ccdd]/file.iso",
            "https://93.184.216.34/bad\x7f.iso",
        ):
            with self.assertRaises(SecurityBoundaryError):
                validate_download_source_uri(bad_uri)

        # 2. Case-insensitive & numbered magnet keys (`XT.1`, `TR.1`, `X.PE.1`)
        btih_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        numbered_magnet = f"magnet:?XT.1=urn:btih:{btih_hex}&DN=Numbered"
        self.assertEqual(validate_download_source_uri(numbered_magnet), numbered_magnet)
        self.assertEqual(_extract_btih_hex(numbered_magnet), btih_hex)
        for bad_magnet in (
            f"magnet:?XT.1=urn:btih:{btih_hex}&TR.1=http://100.64.0.5:8080/announce",
            f"magnet:?xt=urn:btih:{btih_hex}&X.PE.1=127.0.0.1:6881",
            f"magnet:?xt=urn:btih:{btih_hex}&WS.1=https://sub.localhost/seed.iso",
        ):
            with self.assertRaises(SecurityBoundaryError):
                validate_download_source_uri(bad_magnet)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            data_root = pool_mount / "u10001" / "data"
            data_root.mkdir(parents=True)

            class CorrStubDriver(StubDownloadDriver):
                supports_correlation_tag = True

                def add_uri(
                    self, uri: str, host_save_dir: Path, task_name: str, *, correlation_tag: str | None = None
                ) -> str:
                    return super().add_uri(uri, host_save_dir, task_name)

            drv = CorrStubDriver()
            b = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-r3-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )

            # 3. `create_task` rolls back newly created `save_path` directories on add failure & tracks `_needs_persist_flush`
            class RejectingErr(SecurityBoundaryError):
                add_rejected = True

            with mock.patch.object(drv, "add_uri", side_effect=RejectingErr("ENGINE_RPC_ERROR", "bad torrent", 502)):
                with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                    real_persist = b._persist_locked
                    persist_calls = [0]

                    def fail_second_persist() -> None:
                        persist_calls[0] += 1
                        if persist_calls[0] == 2:
                            raise OSError("ENOSPC on rollback persist")
                        real_persist()

                    with mock.patch.object(b, "_persist_locked", side_effect=fail_second_persist):
                        with self.assertRaises(SecurityBoundaryError):
                            b.create_task(
                                source_uri="https://93.184.216.34/fail.torrent",
                                save_path="/nas/pool0/u10001/data/AutoRollback/Nested",
                            )
            self.assertFalse((data_root / "AutoRollback").exists())
            self.assertTrue(b._needs_persist_flush)
            # On-disk state still held stale `pendingSubmissions` until `get_status()` flushes it cleanly
            b.get_status()
            self.assertFalse(b._needs_persist_flush)
            disk_state = json.loads(b.state_file.read_text(encoding="utf-8"))
            self.assertNotIn("pendingSubmissions", disk_state)

            # 4. Duplicate magnet via `XT.1` rejected, and `pause` on `serverConfirmedCompleted` raises 409 TASK_ALREADY_COMPLETED
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                t_mag = b.create_task(source_uri=numbered_magnet, save_path="/nas/pool0/u10001/data/ SpacedSave")
            with self.assertRaises(SecurityBoundaryError) as ctx_dup:
                b.create_task(source_uri=f"magnet:?xt=urn:btih:{btih_hex}", save_path="/nas/pool0/u10001/data/ SpacedSave")
            self.assertEqual(ctx_dup.exception.code, "DUPLICATE_DOWNLOAD_TASK")

            spaced_file = data_root / " SpacedSave" / " movie.mkv"
            spaced_file.write_bytes(b"movie-bytes")
            gid_mag = b._state["tasks"][0]["engineGid"]
            drv.completion_by_gid[gid_mag] = {
                "engineCompleted": True,
                "totalBytes": len(b"movie-bytes"),
                "saveDir": str(data_root / " SpacedSave"),
                "files": [{"path": str(spaced_file), "size": len(b"movie-bytes")}],
            }
            done_view = b.mutate_task(task_id=t_mag["id"], action="verify_complete")["task"]
            self.assertTrue(done_view["serverConfirmedCompleted"])

            with self.assertRaises(SecurityBoundaryError) as ctx_pause_done:
                b.mutate_task(task_id=t_mag["id"], action="pause")
            self.assertEqual(ctx_pause_done.exception.code, "TASK_ALREADY_COMPLETED")
            self.assertEqual(ctx_pause_done.exception.status, 409)

            if os.name != "nt":
                with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                    t_trail = b.create_task(
                        source_uri="https://93.184.216.34/trail.bin",
                        save_path="/nas/pool0/u10001/data/TrailSave ",
                    )
                trail_file = data_root / "TrailSave " / "trail.bin "
                trail_file.write_bytes(b"trail-bytes")
                gid_trail = next(t for t in b._state["tasks"] if t["id"] == t_trail["id"])["engineGid"]
                drv.completion_by_gid[gid_trail] = {
                    "engineCompleted": True,
                    "totalBytes": len(b"trail-bytes"),
                    "saveDir": str(data_root / "TrailSave "),
                    "files": [{"path": str(trail_file), "size": len(b"trail-bytes")}],
                }
                v_trail = b.mutate_task(task_id=t_trail["id"], action="verify_complete")["task"]
                self.assertTrue(v_trail["serverConfirmedCompleted"])
                b.mutate_task(task_id=t_trail["id"], action="delete", delete_with_files=True)
                self.assertFalse(trail_file.exists())

    def test_round2_audit_nan_inf_non_numeric_engine_fields_and_per_task_isolation(self) -> None:
        from unittest import mock
        from hub.services.download_service import MotrixServerRpcDriver, QbittorrentWebApiDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            # 1. QbittorrentWebApiDriver handles NaN / Inf / bad strings safely without amplifying NaN to 1.0
            qb = QbittorrentWebApiDriver(api_url="http://127.0.0.1:18088")
            with mock.patch.object(
                qb,
                "_request",
                side_effect=[
                    (200, json.dumps([{"progress": float("nan"), "size": "bad", "amount_left": None, "dlspeed": float("inf"), "upspeed": True, "state": "downloading"}]).encode("utf-8")),
                    (200, json.dumps([{"name": "movie.mkv", "size": 1000, "progress": float("nan"), "priority": "bad"}]).encode("utf-8")),
                ],
            ):
                res_qb = qb.query_task_completion("a" * 40)
            self.assertFalse(res_qb["engineCompleted"])
            self.assertEqual(res_qb["progress"], 0.0)
            self.assertEqual(res_qb["downloadedBytes"], 0)
            self.assertEqual(res_qb["downloadSpeed"], 0)
            self.assertEqual(res_qb["uploadSpeed"], 0)
            self.assertEqual(res_qb["files"][0]["completedBytes"], 0)

            # 2. MotrixServerRpcDriver handles non-numeric / Inf / bool fields safely
            mot = MotrixServerRpcDriver(api_url="http://127.0.0.1:8080")
            with mock.patch.object(
                mot,
                "_call_query",
                side_effect=[
                    {"status": "active", "totalBytes": "abc", "downloadedBytes": float("inf"), "downloadSpeed": "fast", "uploadSpeed": None},
                    [{"path": "a.bin", "size": "bad", "completedBytes": float("nan"), "selected": True}],
                ],
            ):
                res_mot = mot.query_task_completion("gid-1")
            self.assertFalse(res_mot["engineCompleted"])
            self.assertEqual(res_mot["totalBytes"], 0)
            self.assertEqual(res_mot["downloadedBytes"], 0)
            self.assertEqual(res_mot["downloadSpeed"], 0)
            self.assertEqual(res_mot["files"][0]["completedBytes"], 0)

            # 3. _reconcile_live_tasks_locked isolates a bad task & guards NaN progress without crashing get_status()
            drv = StubDownloadDriver()
            b = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-r2-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                t_bad = b.create_task(source_uri="https://93.184.216.34/bad.bin", save_path="/nas/pool0/u10001/data/Bad")
                t_good = b.create_task(source_uri="https://93.184.216.34/good.bin", save_path="/nas/pool0/u10001/data/Good")
            gid_bad = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_bad["id"])
            gid_good = next(t["engineGid"] for t in b._state["tasks"] if t["id"] == t_good["id"])
            drv.completion_by_gid[gid_bad] = {
                "engineCompleted": False,
                "status": "downloading",
                "progress": float("nan"),
                "totalBytes": float("inf"),
                "downloadedBytes": "bad",
                "downloadSpeed": "bad",
                "uploadSpeed": None,
            }
            drv.completion_by_gid[gid_good] = {
                "engineCompleted": False,
                "status": "downloading",
                "progress": 0.5,
                "totalBytes": 1000,
                "downloadedBytes": 500,
                "downloadSpeed": 100,
                "uploadSpeed": 10,
            }
            st = b.get_status()
            self.assertTrue(st["ok"])
            good_view = next(t for t in st["tasks"] if t["id"] == t_good["id"])
            self.assertEqual(good_view["percent"], 50)

    def test_round1_audit_download_idna_proxy_bypass_and_deferred_delete_merge(self) -> None:
        import socket
        import urllib.request
        from unittest import mock
        from hub.services.download_service import (
            MotrixServerRpcDriver,
            PENDING_TAG_PREFIX,
            QbittorrentWebApiDriver,
            _assert_public_host,
        )

        # 1. _assert_public_host rejects backslashes & malformed IDN labels, normalizes valid IDN
        with self.assertRaises(SecurityBoundaryError):
            _assert_public_host("https://93.184.216.34\\@127.0.0.1/file.bin")
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            _assert_public_host("https://xn--bcher-kva.example/file.bin")

        # 2. MotrixServerRpcDriver and QbittorrentWebApiDriver openers disable env proxies (no ProxyHandler installed)
        mot = MotrixServerRpcDriver(api_url="http://127.0.0.1:8080")
        qb = QbittorrentWebApiDriver(api_url="http://127.0.0.1:18088")
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in mot._opener.handlers))
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in qb._opener.handlers))

        # 3. Deferred deleteWithFiles=True pauses running task and merges fresh query_task_completion progress
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            save_dir = pool_mount / "u10001" / "data" / "MergedDel"
            save_dir.mkdir(parents=True)

            drv = StubDownloadDriver()
            b = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-merge-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=drv,
            )
            with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]):
                t_del = b.create_task(source_uri="https://93.184.216.34/movie.mkv", save_path="/nas/pool0/u10001/data/MergedDel")
            partial_file = save_dir / "movie.mkv"
            partial_file.write_bytes(b"0123456789")
            gid = b._state["tasks"][0]["engineGid"]
            # Add a second unresolved pending task so deleting t_del enters cancelledPending (deferred engine cleanup)
            b._state["tasks"].append({
                "id": "pending-blocker",
                "engineGid": f"{PENDING_TAG_PREFIX}blocker",
                "sourceUri": "magnet:?xt=urn:btih:" + "b" * 40,
                "savePath": "/nas/pool0/u10001/data/MergedDel",
                "name": "Blocker",
                "createdAtNs": 2,
                "percent": 0,
                "status": "downloading",
                "serverConfirmedCompleted": False,
            })
            b._persist_locked()
            drv.completion_by_gid[gid] = {"engineCompleted": False, "files": [{"path": str(partial_file), "size": 10, "completedBytes": 2, "progress": 0.2}]}
            actions_seen: list[tuple[str, str]] = []
            orig_apply = drv.apply_action

            def _apply_spy(tgid: str, act: str) -> None:
                actions_seen.append((tgid, act))
                orig_apply(tgid, act)

            with mock.patch.object(drv, "apply_action", side_effect=_apply_spy):
                res_del = b.mutate_task(task_id=t_del["id"], action="delete", delete_with_files=True)
            self.assertTrue(res_del["ok"])
            self.assertIn((gid, "pause"), actions_seen)
            self.assertEqual(len(b._state["cancelledPending"]), 1)
            # Clear blocker pending task and reconcile once engine returns higher progress -> merges pre-delete manifest & deletes partial file
            b._state["tasks"] = [t for t in b._state["tasks"] if t["id"] != "pending-blocker"]
            drv.completion_by_gid[gid] = {
                "engineCompleted": True,
                "saveDir": str(save_dir),
                "files": [{"path": str(partial_file), "size": 10, "completedBytes": 10, "progress": 1.0}],
            }
            b._reconcile_cancelled_pending_locked()
            self.assertEqual(b._state["cancelledPending"], [])
            self.assertFalse(partial_file.exists())

    def test_round2_audit_dangling_symlinks_and_qb_concurrent_login_gen(self) -> None:
        from unittest import mock
        from hub.services.download_service import MotrixServerRpcDriver, QbittorrentWebApiDriver

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data").mkdir(parents=True)

            # 1. Dangling symlinks on operator_token_file / credentials_file fail closed instead of skipping auth
            dangling_tok = root / "dangling-token"
            dangling_cred = root / "dangling-creds.json"
            try:
                dangling_tok.symlink_to(root / "missing-token-target")
                dangling_cred.symlink_to(root / "missing-cred-target")
                can_symlink = True
            except OSError:
                can_symlink = False

            if can_symlink:
                mot_sym = MotrixServerRpcDriver(api_url="http://127.0.0.1:8080", operator_token_file=dangling_tok)
                with self.assertRaises(SecurityBoundaryError):
                    mot_sym._read_operator_token()

                qb_sym = QbittorrentWebApiDriver(api_url="http://127.0.0.1:18088", credentials_file=dangling_cred)
                with self.assertRaises(SecurityBoundaryError):
                    qb_sym._request("GET", "/api/v2/torrents/info")

                # 2. DownloadBackend._load_state survives dangling symlink at cleanup_manifests/<id>.json
                #    and purges orphaned symlinks in snapshots/verified/cleanup_manifests
                st_dir = root / "dl-sym-state"
                (st_dir / "snapshots").mkdir(parents=True)
                (st_dir / "verified").mkdir(parents=True)
                (st_dir / "cleanup_manifests").mkdir(parents=True)
                orphan_snap = st_dir / "snapshots" / "orphan.json"
                orphan_snap.symlink_to(root / "never-touched-target")
                retained_cm = st_dir / "cleanup_manifests" / "qb-task-ret01.json"
                retained_cm.symlink_to(root / "never-touched-cm-target")
                state_payload = {
                    "downloadLimitMib": 80,
                    "uploadLimitMib": 20,
                    "tasks": [],
                    "cancelledPending": [],
                    "pendingFileCleanup": [
                        {
                            "id": "qb-task-ret01",
                            "savePath": "/nas/pool0/u10001/data/Ret",
                            "preDeleteManifest": {"files": [{"path": "x.bin", "size": 1}]},
                        }
                    ],
                }
                (st_dir / "qbittorrent-state.json").write_text(json.dumps(state_payload), encoding="utf-8")
                drv = StubDownloadDriver()
                b_sym = DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=st_dir,
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=drv,
                    require_pool_mount=True,
                    mount_checker=lambda _p: False,
                )
                self.assertFalse(orphan_snap.is_symlink())
                self.assertTrue(retained_cm.is_symlink())
                loaded_cm = b_sym._load_task_cleanup_manifest_locked(b_sym._state["pendingFileCleanup"][0])
                self.assertEqual(loaded_cm, {"files": [{"path": "x.bin", "size": 1}]})

            # 3. QbittorrentWebApiDriver concurrent initial login increments _login_gen before _authenticated=True
            cred_ok = root / "qb-creds.json"
            cred_ok.write_text(json.dumps({"username": "admin", "password": "pw"}), encoding="utf-8")
            qb = QbittorrentWebApiDriver(api_url="http://127.0.0.1:18088", credentials_file=cred_ok)

            class _FakeResp:
                def __init__(self, status: int, body: bytes) -> None:
                    self.status = status
                    self._body = body

                def read(self, _n: int = -1) -> bytes:
                    return self._body

                def __enter__(self) -> "_FakeResp":
                    return self

                def __exit__(self, *_args: Any) -> None:
                    return None

            def fake_open(req: Any, timeout: float = 8.0) -> _FakeResp:
                if req.full_url.endswith("/api/v2/auth/login"):
                    return _FakeResp(200, b"Ok.")
                return _FakeResp(200, b"[]")

            with mock.patch.object(qb._opener, "open", side_effect=fake_open):
                status, body = qb._request("GET", "/api/v2/torrents/info")
            self.assertEqual(status, 200)
            self.assertEqual(body, b"[]")
            self.assertTrue(qb._authenticated)
            self.assertEqual(qb._login_gen, 1)

    def test_round3_download_cli_shutdown_order(self) -> None:
        import socket
        from unittest import mock
        from hub.services import download_service as dl_mod

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "dl-ui"
            ui_dir.mkdir()
            (ui_dir / "index.html").write_text("<html></html>", encoding="utf-8")
            pool_dir = root / "dl-pool0"
            (pool_dir / "u10001" / "data").mkdir(parents=True)
            events: list[str] = []

            class _OrderDownloadBackend(dl_mod.DownloadBackend):
                def close(self) -> None:
                    events.append("backend.close")
                    super().close()

            class _OrderDownloadSrv:
                def __init__(self, _addr: Any, *, health_only: bool = False, **_kw: Any) -> None:
                    self.health_only = health_only
                    events.append("health.init" if health_only else "srv.init")

                def serve_forever(self) -> None:
                    events.append("health.serve" if self.health_only else "srv.serve")

                def shutdown(self) -> None:
                    events.append("health.shutdown" if self.health_only else "srv.shutdown")

                def server_close(self) -> None:
                    events.append("health.close" if self.health_only else "srv.close")

            with (
                mock.patch.object(dl_mod, "DownloadBackend", _OrderDownloadBackend),
                mock.patch.object(dl_mod, "DownloadHTTPServer", _OrderDownloadSrv),
            ):
                rc = dl_mod.run_download_cli(
                    "qbittorrent",
                    19305,
                    str(root / "qb.sock"),
                    [
                        "--host", "127.0.0.1", "--port", "0", "--dev", "--user-id", "u10001",
                        "--ui-dir", str(ui_dir), "--state-dir", str(root / "dl-st"), "--pool-mount", str(pool_dir),
                    ],
                )
            self.assertEqual(rc, 0)
            self.assertLess(events.index("srv.close"), events.index("backend.close"))

            if hasattr(socket, "AF_UNIX"):
                events.clear()
                with (
                    mock.patch.dict("os.environ", {"NATIVE_ACCESS_FILE": str(root / "missing-na.json")}, clear=False),
                    mock.patch("os.path.ismount", return_value=True),
                    mock.patch.object(dl_mod, "DownloadBackend", _OrderDownloadBackend),
                    mock.patch.object(dl_mod, "DownloadHTTPServer", _OrderDownloadSrv),
                ):
                    rc_u = dl_mod.run_download_cli(
                        "qbittorrent",
                        19305,
                        str(root / "qb.sock"),
                        [
                            "--host", "127.0.0.1", "--port", "0",
                            "--unix-socket", str(root / "qb.sock"),
                            "--user-id", "u10001", "--ui-dir", str(ui_dir),
                            "--state-dir", str(root / "dl-st-u"), "--pool-mount", str(pool_dir),
                        ],
                    )
                self.assertEqual(rc_u, 0)
                self.assertLess(events.index("srv.close"), events.index("health.close"))
                self.assertLess(events.index("health.shutdown"), events.index("health.close"))
                self.assertLess(events.index("health.close"), events.index("backend.close"))

            events.clear()

            class _FailDownloadSrv:
                def __init__(self, *_a: Any, **_kw: Any) -> None:
                    raise OSError("bind failed")

            with (
                mock.patch.object(dl_mod, "DownloadBackend", _OrderDownloadBackend),
                mock.patch.object(dl_mod, "DownloadHTTPServer", _FailDownloadSrv),
            ):
                with self.assertRaises(OSError):
                    dl_mod.run_download_cli(
                        "qbittorrent",
                        19305,
                        str(root / "qb.sock"),
                        [
                            "--host", "127.0.0.1", "--port", "0", "--dev", "--user-id", "u10001",
                            "--ui-dir", str(ui_dir), "--state-dir", str(root / "dl-st-fail"), "--pool-mount", str(pool_dir),
                        ],
                    )
            self.assertEqual(events, ["backend.close"])


    def test_get_status_does_not_rewrite_state_when_polled_task_is_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            (pool_mount / "u10001" / "data" / "Downloads").mkdir(parents=True)

            engine_snapshot: dict[str, Any] = {
                "engineCompleted": False,
                "status": "paused",
                "totalBytes": 1024,
                "downloadedBytes": 256,
                "downloadSpeed": 0,
                "uploadSpeed": 0,
            }

            class _StaticPollDriver(StubDownloadDriver):
                def query_task_completion(self, gid: str) -> dict[str, Any]:
                    return dict(engine_snapshot)

            backend = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=_StaticPollDriver(),
            )
            try:
                created = backend.create_task(
                    source_uri="https://example.com/archive.iso",
                    save_path="/nas/pool0/u10001/data/Downloads",
                )
                self.assertEqual(created["status"], "transferring")

                # First poll transitions queued -> paused and persists once
                real_persist = backend._persist_locked
                persist_calls = 0

                def _counting_persist() -> None:
                    nonlocal persist_calls
                    persist_calls += 1
                    real_persist()

                from unittest import mock
                with mock.patch.object(backend, "_persist_locked", side_effect=_counting_persist):
                    first = backend.get_status()["tasks"][0]
                    self.assertEqual(first["status"], "paused")
                    self.assertEqual(persist_calls, 1)

                    # 5 repeated polls with identical paused state MUST trigger 0 extra persists / fsyncs
                    for _ in range(5):
                        polled = backend.get_status()["tasks"][0]
                        self.assertEqual(polled["status"], "paused")
                    self.assertEqual(persist_calls, 1)

                    # Transition to confirming (engineCompleted=True without on-disk file) persists once, then stays clean
                    engine_snapshot.update({"engineCompleted": True, "status": "complete", "downloadedBytes": 1024})
                    confirming = backend.get_status()["tasks"][0]
                    self.assertEqual(confirming["status"], "confirming")
                    self.assertEqual(persist_calls, 2)
                    for _ in range(3):
                        self.assertEqual(backend.get_status()["tasks"][0]["status"], "confirming")
                    self.assertEqual(persist_calls, 2)

                    # Real progress change back to transferring persists again
                    engine_snapshot.update(
                        {"engineCompleted": False, "status": "downloading", "downloadedBytes": 512, "downloadSpeed": 128}
                    )
                    active = backend.get_status()["tasks"][0]
                    self.assertEqual(active["status"], "transferring")
                    self.assertEqual(persist_calls, 3)
            finally:
                backend.close()



    def test_hw06_managed_download_engine_lifecycle_least_privilege_and_uac_bridge_nat(self) -> None:
        from collections import namedtuple
        from http import HTTPStatus
        from hub.services.download_service import (
            MANAGED_CONTAINER_LABEL_KEY,
            MANAGED_PROVIDER_LABEL_KEY,
            validate_engine_image_ref,
            validate_rfc1918_bridge_cidr,
        )

        DiskUsage = namedtuple("DiskUsage", ["total", "used", "free"])

        # 1. Image ref & RFC1918 CIDR validation
        for bad_img in ("", "-bad:latest", "alpine;id", "repo/../evil:1", "foo bar:1"):
            with self.assertRaises(SecurityBoundaryError):
                validate_engine_image_ref(bad_img)
        self.assertEqual(
            validate_engine_image_ref("ghcr.io/agalwood/motrix-server:2.0.0-beta.40"),
            "ghcr.io/agalwood/motrix-server:2.0.0-beta.40",
        )
        self.assertEqual(validate_rfc1918_bridge_cidr("172.17.0.1/16"), "172.17.0.0/16")
        for bad_cidr in ("8.8.8.0/24", "100.64.0.0/10", "172.17.0.1/32", "not-a-cidr"):
            with self.assertRaises(SecurityBoundaryError):
                validate_rfc1918_bridge_cidr(bad_cidr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_dir = pool_mount / "u10001" / "data"
            data_dir.mkdir(parents=True)
            downloaded_file = data_dir / "Ubuntu-24.04.iso"
            downloaded_file.write_bytes(b"precious-user-download")

            daemon_json = root / "daemon.json"
            daemon_json.write_text(json.dumps({"iptables": False}), encoding="utf-8")
            ip_fwd = root / "ip_forward"
            ip_fwd.write_text("1\n", encoding="utf-8")
            nat_state = root / "xiaomi-docker-bridge-nat.json"

            containers: dict[str, dict[str, Any]] = {}
            nat_rules: list[tuple[str, ...]] = []
            cmd_log: list[list[str]] = []
            free_bytes_box = [512 * 1024 * 1024]

            def fake_cmd(argv: list[str], _timeout: float) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                exe = argv[0]
                if exe == "/data/docker/docker":
                    sub = argv[1] if len(argv) > 1 else ""
                    if sub == "version":
                        return 0, "20.10.17\n", ""
                    if sub == "inspect":
                        cname = argv[2]
                        if cname not in containers:
                            return 1, "", f"Error: No such object: {cname}"
                        return 0, json.dumps([containers[cname]]), ""
                    if sub == "pull":
                        return 0, "Downloaded newer image\n", ""
                    if sub == "run":
                        cname = argv[argv.index("--name") + 1]
                        img = argv[-1]
                        labels: dict[str, str] = {}
                        for idx, tok in enumerate(argv):
                            if tok == "--label" and idx + 1 < len(argv) and "=" in argv[idx + 1]:
                                k, v = argv[idx + 1].split("=", 1)
                                labels[k] = v
                        containers[cname] = {
                            "State": {"Running": True, "Status": "running"},
                            "Config": {"Image": img, "Labels": labels},
                        }
                        return 0, "container-id-123\n", ""
                    if sub == "stop":
                        cname = argv[2]
                        containers[cname]["State"] = {"Running": False, "Status": "exited"}
                        return 0, cname + "\n", ""
                    if sub == "start":
                        cname = argv[2]
                        containers[cname]["State"] = {"Running": True, "Status": "running"}
                        return 0, cname + "\n", ""
                    if sub == "rm":
                        cname = argv[-1]
                        containers.pop(cname, None)
                        return 0, cname + "\n", ""
                    if sub == "network":
                        return 0, "172.17.0.0/16\n", ""
                if exe == "/usr/sbin/ip":
                    return 0, "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n", ""
                if exe == "/usr/sbin/iptables":
                    if argv[1:4] == ["-t", "nat", "-S"]:
                        lines = ["-P POSTROUTING ACCEPT"]
                        for r in nat_rules:
                            lines.append("-A POSTROUTING " + " ".join(r))
                        return 0, "\n".join(lines) + "\n", ""
                    if argv[1:3] == ["-S", "FORWARD"]:
                        return 0, "-P FORWARD ACCEPT\n", ""
                    if argv[1:4] == ["-t", "nat", "-C"]:
                        rule = tuple(argv[5:])
                        return (0, "", "") if rule in nat_rules else (1, "", "No chain/target/match")
                    if argv[1:4] == ["-t", "nat", "-A"]:
                        rule = tuple(argv[5:])
                        nat_rules.append(rule)
                        return 0, "", ""
                    if argv[1:4] == ["-t", "nat", "-D"]:
                        rule = tuple(argv[5:])
                        if rule in nat_rules:
                            nat_rules.remove(rule)
                            return 0, "", ""
                        return 1, "", "Bad rule"
                return 1, "", f"unexpected cmd: {argv}"

            def fake_disk(_p: Path) -> Any:
                return DiskUsage(total=4 * 1024 * 1024 * 1024, used=0, free=free_bytes_box[0])

            mx_cfg = root / "plugin-motrix-config"
            mx = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "mx-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
                engine_config_dir=mx_cfg,
                data_partition_probe_path=root,
                nat_state_file=nat_state,
                docker_daemon_json=daemon_json,
                ip_forward_file=ip_fwd,
                cmd_runner=fake_cmd,
                disk_usage_fn=fake_disk,
            )

            # 2. Disk < 768 MiB blocks pull before docker pull is invoked
            cmd_log.clear()
            with self.assertRaises(SecurityBoundaryError) as ctx_sp:
                mx.deploy_managed_engine()
            self.assertEqual(ctx_sp.exception.code, "INSUFFICIENT_DATA_SPACE")
            self.assertEqual(ctx_sp.exception.status, int(HTTPStatus.INSUFFICIENT_STORAGE))
            self.assertFalse(any(len(c) > 1 and c[1] == "pull" for c in cmd_log))

            free_bytes_box[0] = 2 * 1024 * 1024 * 1024

            # 3. Deploy Motrix: verify exact U4b least-privilege flags, loopback bind, ownership labels, no bak/
            cmd_log.clear()
            res_mx = mx.deploy_managed_engine()
            self.assertTrue(res_mx["ok"])
            run_cmds = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]]
            self.assertEqual(len(run_cmds), 1)
            mx_run = run_cmds[0]
            self.assertIn("--read-only", mx_run)
            self.assertIn("--tmpfs", mx_run)
            self.assertIn("/tmp:rw,noexec,nosuid,size=64m", mx_run)
            self.assertIn("127.0.0.1:8080:8080", mx_run)
            self.assertIn("no-new-privileges:true", mx_run)
            self.assertIn("--cap-drop", mx_run)
            self.assertIn("ALL", mx_run)
            self.assertNotIn("--cap-add", mx_run)
            self.assertNotIn("--privileged", mx_run)
            self.assertIn(f"{MANAGED_CONTAINER_LABEL_KEY}=true", mx_run)
            self.assertIn(f"{MANAGED_PROVIDER_LABEL_KEY}=motrix", mx_run)
            self.assertIn("384m", mx_run)
            self.assertIn("192", mx_run)
            self.assertFalse(any("/bak" in tok for tok in mx_run))

            mx_cfg_file = mx_cfg / "motrix.conf"
            mx_cfg_file.write_text("rpc-secret=keepme\n", encoding="utf-8")

            stop_res = mx.managed_engine_action(action="stop")
            self.assertFalse(stop_res["engineStatus"]["managedEngine"]["running"])
            start_res = mx.managed_engine_action(action="start")
            self.assertTrue(start_res["engineStatus"]["managedEngine"]["running"])
            un_res = mx.uninstall_managed_engine()
            self.assertTrue(un_res["removed"])
            self.assertNotIn("xiaomi-hub-motrix", containers)
            self.assertTrue(downloaded_file.is_file())
            self.assertTrue(mx_cfg_file.is_file())

            # 4. External unmanaged container with same name MUST be protected
            containers["xiaomi-hub-motrix"] = {
                "State": {"Running": True, "Status": "running"},
                "Config": {"Image": "user/custom-motrix:1", "Labels": {}},
            }
            with self.assertRaises(SecurityBoundaryError) as ctx_unm_dep:
                mx.deploy_managed_engine()
            self.assertEqual(ctx_unm_dep.exception.code, "UNMANAGED_CONTAINER_CONFLICT")
            with self.assertRaises(SecurityBoundaryError) as ctx_unm_act:
                mx.managed_engine_action(action="stop")
            self.assertEqual(ctx_unm_act.exception.code, "CONTAINER_NOT_MANAGED")
            with self.assertRaises(SecurityBoundaryError) as ctx_unm_un:
                mx.uninstall_managed_engine()
            self.assertEqual(ctx_unm_un.exception.code, "CONTAINER_NOT_MANAGED")
            self.assertIn("xiaomi-hub-motrix", containers)

            # 5. Deploy qBittorrent with mirror prefix: verify s6-overlay minimal caps & loopback 18088
            qb_cfg = root / "plugin-qb-config"
            qb = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "qb-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
                engine_config_dir=qb_cfg,
                data_partition_probe_path=root,
                nat_state_file=nat_state,
                docker_daemon_json=daemon_json,
                ip_forward_file=ip_fwd,
                cmd_runner=fake_cmd,
                disk_usage_fn=fake_disk,
            )
            cmd_log.clear()
            res_qb = qb.deploy_managed_engine(mirror_prefix="docker.m.daocloud.io")
            self.assertTrue(res_qb["ok"])
            self.assertTrue(res_qb["image"].startswith("docker.m.daocloud.io/lscr.io/linuxserver/qbittorrent:"))
            qb_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
            self.assertNotIn("--read-only", qb_run)
            self.assertNotIn("--privileged", qb_run)
            self.assertIn("127.0.0.1:18088:18088", qb_run)
            self.assertIn("WEBUI_PORT=18088", qb_run)
            self.assertIn("512m", qb_run)
            self.assertIn("256", qb_run)
            for cap in ("CHOWN", "SETUID", "SETGID", "DAC_OVERRIDE"):
                self.assertIn(cap, qb_run)
            self.assertIn(f"{MANAGED_PROVIDER_LABEL_KEY}=qbittorrent", qb_run)

            # 6. Bridge NAT preflight + UAC opt-in enable/disable (NEVER touches FORWARD, no xt_comment)
            pf0 = qb.probe_bridge_nat_preflight()
            self.assertTrue(pf0["daemonIptablesFalse"])
            self.assertTrue(pf0["ipForwardEnabled"])
            self.assertEqual(pf0["docker0Cidr"], "172.17.0.0/16")
            self.assertFalse(pf0["masqueradeRuleActive"])
            self.assertTrue(pf0["natNeeded"])
            self.assertEqual(pf0["forwardPolicy"], "ACCEPT")

            cmd_log.clear()
            with self.assertRaises(SecurityBoundaryError) as ctx_no_conf:
                qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=False)
            self.assertEqual(ctx_no_conf.exception.code, "NAT_CONFIRMATION_REQUIRED")
            self.assertEqual(cmd_log, [])

            cmd_log.clear()
            nat_on = qb.set_bridge_nat_enabled(enabled=True, confirm_nat_mutation=True)
            self.assertTrue(nat_on["ok"])
            self.assertTrue(nat_on["bridgeNat"]["masqueradeRuleActive"])
            self.assertTrue(nat_on["bridgeNat"]["persistedEnabled"])
            self.assertEqual(nat_state.stat().st_mode & 0o777, 0o600)
            persisted_doc = json.loads(nat_state.read_text(encoding="utf-8"))
            self.assertTrue(persisted_doc["enabled"])
            self.assertEqual(persisted_doc["docker0Cidr"], "172.17.0.0/16")
            ipt_writes = [c for c in cmd_log if c[0] == "/usr/sbin/iptables" and any(f in c for f in ("-A", "-I", "-D", "-P"))]
            self.assertTrue(len(ipt_writes) >= 1)
            for c in ipt_writes:
                self.assertNotIn("FORWARD", c)
                self.assertNotIn("comment", c)

            nat_off = qb.set_bridge_nat_enabled(enabled=False, confirm_nat_mutation=True)
            self.assertTrue(nat_off["ok"])
            self.assertFalse(nat_off["bridgeNat"]["masqueradeRuleActive"])
            self.assertFalse(nat_off["bridgeNat"]["persistedEnabled"])
            self.assertEqual(nat_rules, [])

            # 7. HTTP routes integration via DownloadHTTPServer
            ui_dir = root / "qb-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            srv = DownloadHTTPServer(
                ("127.0.0.1", 0),
                backend=qb,
                ui_dir=ui_dir,
                user_id="u10001",
                trusted_proxy=True,
            )
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/qbittorrent"
                idx_req = urllib.request.Request(
                    f"{base}/index.html",
                    headers={"X-Xiaomi-Client-Verify": "SUCCESS", "X-Xiaomi-Client-DN": "CN=nas.10001.pc"},
                )
                with urllib.request.urlopen(idx_req, timeout=5) as r_idx:
                    html = r_idx.read().decode("utf-8")
                csrf = html.split('name="csrf" content="')[1].split('"')[0]
                sess_tok = html.split('name="sess" content="')[1].split('"')[0]
                hdrs = {
                    "X-CSRF-Token": csrf,
                    "X-Qbittorrent-Session": sess_tok,
                    "Content-Type": "application/json",
                }
                req_st = urllib.request.Request(
                    f"{base}/api/engine/status",
                    headers={"X-Qbittorrent-Session": sess_tok},
                )
                with urllib.request.urlopen(req_st, timeout=5) as resp:
                    st_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(st_body["ok"])
                self.assertTrue(st_body["managedEngine"]["running"])

                req_bad_nat = urllib.request.Request(
                    f"{base}/api/engine/bridge-nat",
                    data=json.dumps({"enabled": True, "confirmNatMutation": False}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx_400:
                    urllib.request.urlopen(req_bad_nat, timeout=5)
                self.assertEqual(ctx_400.exception.code, 400)
                ctx_400.exception.close()

                req_ok_nat = urllib.request.Request(
                    f"{base}/api/engine/bridge-nat",
                    data=json.dumps({"enabled": True, "confirmNatMutation": True}).encode("utf-8"),
                    headers=hdrs,
                    method="POST",
                )
                with urllib.request.urlopen(req_ok_nat, timeout=5) as resp:
                    ok_nat_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(ok_nat_body["ok"])
                self.assertTrue(ok_nat_body["bridgeNat"]["masqueradeRuleActive"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3.0)
                qb.close()
                mx.close()

    def test_container_mounts_credentials_owner_and_bidirectional_download_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "pool0"
            data_root = pool_mount / "u10001" / "data"
            dl_sub = data_root / "movies"
            dl_sub.mkdir(parents=True)
            (dl_sub / "sample.iso").write_bytes(b"0123456789")

            # 1. Default driver path/credential wiring
            mx_cfg = root / "motrix-cfg"
            qb_state = root / "qb-state"
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MOTRIX_OPERATOR_TOKEN_FILE", None)
                os.environ.pop("QBITTORRENT_CREDENTIALS_FILE", None)
                d_mx = build_default_download_driver("motrix", engine_config_dir=mx_cfg, host_data_root=data_root)
                d_qb = build_default_download_driver("qbittorrent", state_dir=qb_state, host_data_root=data_root)
            self.assertIsInstance(d_mx, MotrixServerRpcDriver)
            self.assertEqual(d_mx.operator_token_file, mx_cfg / "operator-token")
            self.assertEqual(d_mx.host_data_root, data_root)
            self.assertIsInstance(d_qb, QbittorrentWebApiDriver)
            self.assertEqual(d_qb.credentials_file, qb_state / "qbittorrent-webui-credentials.json")
            self.assertEqual(d_qb.host_data_root, data_root)

            # 2. Deploy Motrix & qBittorrent with 911:911 owner IDs -> mount targets, --user, PUID/PGID, PBKDF2 INI
            cmd_log: list[list[str]] = []

            def fake_cmd(argv: list[str], _timeout: float = 10.0) -> tuple[int, str, str]:
                cmd_log.append(list(argv))
                if len(argv) >= 2 and argv[1] == "inspect":
                    return 1, "", "No such object"
                return 0, "", ""

            class FakeDisk:
                total = 8 * 1024 * 1024 * 1024
                used = 0
                free = 4 * 1024 * 1024 * 1024

            mx = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "mx-state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=StubDownloadDriver(),
                engine_config_dir=mx_cfg,
                data_partition_probe_path=root,
                cmd_runner=fake_cmd,
                disk_usage_fn=lambda _p: FakeDisk(),
            )
            with mock.patch.object(mx, "_detect_host_data_owner_ids", return_value=(911, 911)):
                mx.deploy_managed_engine()
            mx_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
            self.assertIn(f"{mx_cfg.as_posix()}:/data", mx_run)
            self.assertNotIn(f"{mx_cfg.as_posix()}:/config", mx_run)
            u_idx = mx_run.index("--user")
            self.assertEqual(mx_run[u_idx + 1], "911:911")

            qb_cfg = root / "qb-cfg"
            cmd_log.clear()
            qb = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=qb_state,
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=QbittorrentWebApiDriver(
                    credentials_file=qb_state / "qbittorrent-webui-credentials.json",
                    host_data_root=data_root,
                ),
                engine_config_dir=qb_cfg,
                data_partition_probe_path=root,
                cmd_runner=fake_cmd,
                disk_usage_fn=lambda _p: FakeDisk(),
            )
            with mock.patch.object(qb, "_detect_host_data_owner_ids", return_value=(900, 10001)):
                qb.deploy_managed_engine()
            qb_run = [c for c in cmd_log if c[:2] == ["/data/docker/docker", "run"]][0]
            self.assertIn(f"{qb_cfg.as_posix()}:/config", qb_run)
            self.assertIn(f"{data_root.as_posix()}:/nas-data", qb_run)
            self.assertNotIn(f"{data_root.as_posix()}:/downloads", qb_run)
            self.assertIn("PUID=900", qb_run)
            self.assertIn("PGID=10001", qb_run)
            self.assertIn("UMASK=007", qb_run)

            # Fail-closed when running as POSIX root if host data_root UID/GID cannot be determined safely
            with mock.patch("hub.services.download_service.os.name", "posix"), mock.patch(
                "hub.services.download_service.os.geteuid", create=True, return_value=0
            ), mock.patch.object(qb, "_detect_host_data_owner_ids", return_value=None):
                with self.assertRaises(SecurityBoundaryError) as ctx_unknown_qb:
                    qb.deploy_managed_engine()
                self.assertEqual(ctx_unknown_qb.exception.code, "DATA_POOL_OWNER_UNKNOWN")
            with mock.patch("hub.services.download_service.os.name", "posix"), mock.patch(
                "hub.services.download_service.os.geteuid", create=True, return_value=0
            ), mock.patch.object(mx, "_detect_host_data_owner_ids", return_value=None):
                with self.assertRaises(SecurityBoundaryError) as ctx_unknown_mx:
                    mx.deploy_managed_engine()
                self.assertEqual(ctx_unknown_mx.exception.code, "DATA_POOL_OWNER_UNKNOWN")

            creds_file = qb_state / "qbittorrent-webui-credentials.json"
            self.assertTrue(creds_file.is_file())
            if os.name != "nt":
                self.assertEqual(creds_file.stat().st_mode & 0o777, 0o600)
            creds_doc = json.loads(creds_file.read_text(encoding="utf-8"))
            self.assertEqual(creds_doc["username"], "admin")
            qb_ini = (qb_cfg / "qBittorrent" / "qBittorrent.conf").read_text(encoding="utf-8")
            self.assertIn("Accepted=true", qb_ini)
            self.assertIn("Downloads\\SavePath=/nas-data/", qb_ini)
            self.assertIn("WebUI\\Username=admin", qb_ini)
            pb_line = [ln for ln in qb_ini.splitlines() if ln.startswith("WebUI\\Password_PBKDF2=")][0]
            encoded = pb_line.split("=", 1)[1].strip().strip('"')
            self.assertTrue(encoded.startswith("@ByteArray(") and encoded.endswith(")"))
            salt_b64, dk_b64 = encoded[len("@ByteArray(") : -1].split(":", 1)
            calc_dk = hashlib.pbkdf2_hmac(
                "sha512",
                creds_doc["password"].encode("utf-8"),
                base64.b64decode(salt_b64),
                100000,
                dklen=64,
            )
            self.assertEqual(base64.b64encode(calc_dk).decode("ascii"), dk_b64)

            # 3. Bidirectional host <-> /downloads (motrix) and /nas-data (qbittorrent) mapping
            tok_file = mx_cfg / "operator-token"
            tok_file.write_text("op-secret-token\n", encoding="utf-8")
            captured_mx_rpc: list[tuple[str, Any]] = []

            class MockEngineHandler(BaseHTTPRequestHandler):
                def log_message(self, *_args: Any) -> None:
                    return

                def do_GET(self) -> None:
                    if self.path.startswith("/api/v2/torrents/info"):
                        body = json.dumps([
                            {
                                "hash": "0123456789abcdef0123456789abcdef01234567",
                                "progress": 1.0,
                                "amount_left": 0,
                                "size": 10,
                                "save_path": "/nas-data/movies",
                                "state": "uploading",
                            }
                        ]).encode("utf-8")
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path.startswith("/api/v2/torrents/files"):
                        body = json.dumps([{"name": "sample.iso", "size": 10, "progress": 1.0, "priority": 1}]).encode("utf-8")
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_response(404)
                    self.end_headers()

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or "0")
                    raw = self.rfile.read(length)
                    if self.path == "/api/v2/torrents/add":
                        parsed = urllib.parse.parse_qs(raw.decode("utf-8"))
                        captured_mx_rpc.append(("qb_add", parsed))
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"Ok.")
                        return
                    if self.path == "/rpc/command/command%3AcreateTask":
                        body = json.loads(raw.decode("utf-8"))
                        captured_mx_rpc.append(("mx_add", body))
                        resp = {"protocol": "motrix-rpc-v1", "ok": True, "value": {"outcome": "created", "taskId": "mx-1"}}
                    elif self.path == "/rpc/query/query%3AgetTaskDetail":
                        resp = {
                            "protocol": "motrix-rpc-v1",
                            "ok": True,
                            "value": {
                                "status": "completed",
                                "transitionPhase": "idle",
                                "kind": "direct",
                                "totalBytes": 10,
                                "downloadedBytes": 10,
                                "saveDir": "/downloads/movies",
                                "finalPath": "/downloads/movies/sample.iso",
                            },
                        }
                    elif self.path == "/rpc/query/query%3AgetTaskFiles":
                        resp = {
                            "protocol": "motrix-rpc-v1",
                            "ok": True,
                            "value": [{"path": "/downloads/movies/sample.iso", "size": 10, "completedBytes": 10}],
                        }
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    out = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(out)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), MockEngineHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                mx_drv = MotrixServerRpcDriver(api_url=base_url, operator_token_file=tok_file, host_data_root=data_root)
                tid = mx_drv.add_uri("https://example.com/sample.iso", dl_sub, "sample.iso")
                self.assertEqual(tid, "mx-1")
                self.assertEqual(captured_mx_rpc[-1][1]["args"][0]["saveDir"], "/downloads/movies")
                mx_comp = mx_drv.query_task_completion("mx-1")
                self.assertEqual(Path(mx_comp["files"][0]["path"]), dl_sub / "sample.iso")

                qb_drv = QbittorrentWebApiDriver(api_url=base_url, credentials_file=None, host_data_root=data_root)
                qb_drv.add_uri("magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", dl_sub, "sample.iso")
                self.assertEqual(captured_mx_rpc[-1][1]["savepath"], ["/nas-data/movies"])
                qb_comp = qb_drv.query_task_completion("0123456789abcdef0123456789abcdef01234567")
                self.assertEqual(Path(qb_comp["files"][0]["path"]), dl_sub / "sample.iso")
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3.0)
                qb.close()
                mx.close()

    def test_qbittorrent_login_accepts_204_and_200_ok_rejects_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            creds_file = root / "qb-creds.json"
            atomic_write_private_json(creds_file, {"username": "admin", "password": "secret-password"})
            responses: list[tuple[int, bytes]] = [
                (204, b""),
                (200, b"Ok."),
                (200, b"Fails."),
            ]

            class LoginMockHandler(BaseHTTPRequestHandler):
                def log_message(self, format: str, *args: Any) -> None:
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length") or "0")
                    _ = self.rfile.read(length)
                    if self.path != "/api/v2/auth/login":
                        self.send_response(404)
                        self.end_headers()
                        return
                    status, body = responses.pop(0)
                    self.send_response(status)
                    if status == 204 or body == b"Ok.":
                        self.send_header("Set-Cookie", f"SID=sid-{len(responses)}; HttpOnly; Path=/")
                    self.end_headers()
                    if body:
                        self.wfile.write(body)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), LoginMockHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                base_url = f"http://127.0.0.1:{srv.server_address[1]}"
                drv = QbittorrentWebApiDriver(api_url=base_url, credentials_file=creds_file)
                drv._login_if_configured()
                self.assertTrue(drv._authenticated)
                self.assertEqual(drv._login_gen, 1)

                drv._login_if_configured()
                self.assertTrue(drv._authenticated)
                self.assertEqual(drv._login_gen, 2)

                with self.assertRaises(SecurityBoundaryError) as ctx:
                    drv._login_if_configured()
                self.assertEqual(ctx.exception.code, "ENGINE_RPC_ERROR")
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
