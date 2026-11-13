"""Verification for first-party qbittorrent and motrix zero-trust download backends."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from hub.services.download_service import DownloadBackend, DownloadHTTPServer


class StubDownloadDriver:
    def __init__(self) -> None:
        self.added: list[tuple[str, Path, str]] = []
        self.actions: list[tuple[str, str]] = []
        self.limits: list[tuple[int, int]] = []

    def add_uri(self, uri: str, host_save_dir: Path, task_name: str) -> str:
        self.added.append((uri, host_save_dir, task_name))
        return f"gid-{len(self.added)}"

    def apply_action(self, engine_gid: str, action: str) -> None:
        self.actions.append((engine_gid, action))

    def apply_speed_limits(self, download_mib: int, upload_mib: int) -> None:
        self.limits.append((download_mib, upload_mib))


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


if __name__ == "__main__":
    unittest.main()
