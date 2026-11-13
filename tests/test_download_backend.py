"""Verification for first-party qbittorrent and motrix zero-trust download backends."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from hub.security import SecurityBoundaryError, atomic_write_private_bytes, atomic_write_private_json
from hub.services.download_service import (
    DownloadBackend,
    DownloadHTTPServer,
    MotrixJsonRpcDriver,
    QbittorrentWebApiDriver,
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
                        "magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&xs=http://127.0.0.1:9302/api/overview",
                    ]
                    for bad_uri in bad_uris:
                        bad_req = urllib.request.Request(
                            f"{base}/api/tasks",
                            data=json.dumps({"sourceUri": bad_uri, "savePath": "/MiShare/MediaLibrary"}).encode("utf-8"),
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
                                "savePath": "/MiShare/MediaLibrary",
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

                    # Write actual payload + unrelated neighbor file in /MiShare/MediaLibrary
                    media_host = pool_mount / "u10001" / "MiShare" / "MediaLibrary"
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

            # 1. Unreachable default drivers MUST fail closed (ENGINE_UNAVAILABLE), NEVER fake GIDs!
            unreachable_mx = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "unreach-mx",
                pool_mount=pool_mount,
                driver=MotrixJsonRpcDriver(rpc_url="http://127.0.0.1:1/jsonrpc", timeout_sec=0.5),
            )
            with self.assertRaises(SecurityBoundaryError) as ctx_mx_down:
                unreachable_mx.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/MiShare/MediaLibrary",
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

            # 2. MotrixJsonRpcDriver real JSON-RPC roundtrip + JSON-RPC error rejection
            rpc_calls: list[tuple[str, list[Any]]] = []
            return_rpc_error = [False]

            class FakeAria2Handler(BaseHTTPRequestHandler):
                def log_message(self, fmt: str, *args: Any) -> None:
                    return

                def do_POST(self) -> None:
                    length = int(self.headers.get("Content-Length", "0"))
                    req_obj = json.loads(self.rfile.read(length).decode("utf-8"))
                    rpc_calls.append((req_obj["method"], req_obj["params"]))
                    if return_rpc_error[0]:
                        resp = {"jsonrpc": "2.0", "id": req_obj["id"], "error": {"code": 1, "message": "Unauthorized"}}
                    elif req_obj["method"] == "aria2.addUri":
                        resp = {"jsonrpc": "2.0", "id": req_obj["id"], "result": "2089b05ecca3d829"}
                    else:
                        resp = {"jsonrpc": "2.0", "id": req_obj["id"], "result": "OK"}
                    raw = json.dumps(resp).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

            aria2_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeAria2Handler)
            threading.Thread(target=aria2_srv.serve_forever, daemon=True).start()
            try:
                tok_file = root / "secrets" / "op.tok"
                atomic_write_private_bytes(tok_file, b"motrix-secret-op-token\n")
                mx_driver = MotrixJsonRpcDriver(
                    rpc_url=f"http://127.0.0.1:{aria2_srv.server_address[1]}/jsonrpc",
                    operator_token_file=tok_file,
                )
                mx_backend = DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "real-mx",
                    pool_mount=pool_mount,
                    driver=mx_driver,
                )
                created = mx_backend.create_task(
                    source_uri="https://mirrors.example.com/debian.iso",
                    save_path="/MiShare/MediaLibrary",
                )
                mx_backend.mutate_task(task_id=created["id"], action="pause")
                mx_backend.mutate_task(task_id=created["id"], action="resume")
                mx_backend.update_speed_limits(download_limit_mib=90, upload_limit_mib=15)
                mx_backend.mutate_task(task_id=created["id"], action="delete")
                called_methods = [m for m, _ in rpc_calls]
                self.assertIn("aria2.addUri", called_methods)
                self.assertIn("aria2.pause", called_methods)
                self.assertIn("aria2.unpause", called_methods)
                self.assertIn("aria2.changeGlobalOption", called_methods)
                self.assertIn("aria2.forceRemove", called_methods)

                # JSON-RPC error payload MUST raise ENGINE_RPC_ERROR, NEVER fake random GID!
                return_rpc_error[0] = True
                with self.assertRaises(SecurityBoundaryError) as ctx_rpc_err:
                    mx_backend.create_task(
                        source_uri="https://mirrors.example.com/fail.iso",
                        save_path="/MiShare/MediaLibrary",
                    )
                self.assertEqual(ctx_rpc_err.exception.code, "ENGINE_RPC_ERROR")
            finally:
                aria2_srv.shutdown()
                aria2_srv.server_close()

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
                    save_path="/MiShare/MediaLibrary",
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
                        save_path="/MiShare/MediaLibrary",
                    )
                self.assertEqual(ctx_qb_fail.exception.code, "ENGINE_RPC_ERROR")
            finally:
                qb_srv.shutdown()
                qb_srv.server_close()

    def test_verify_complete_rejects_uncompleted_engine_preexisting_file_and_partial_multifile_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pool_mount = root / "nas" / "pool0"
            media_host = pool_mount / "u10001" / "MiShare" / "MediaLibrary"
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
                save_path="/MiShare/MediaLibrary",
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
                save_path="/MiShare/MediaLibrary",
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


if __name__ == "__main__":
    unittest.main()
