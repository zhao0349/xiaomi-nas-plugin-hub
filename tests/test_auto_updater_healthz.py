"""Tests for smart idle auto-update engine, release/catalog policy flags, and plugin /healthz contract."""

from __future__ import annotations

from contextlib import closing
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hub import auto_updater as auto_mod
from hub import diagnostics as diag_mod
from hub import distribution as dist_mod
from hub import stable_release, updater
from hub.auto_updater import AutoUpdater, HostLoadSampler, IdleProfile, probe_plugin_healthz
from hub.deploy import deploy_install
from hub.installer import HubError, HubInstaller
from hub.manifest import load_verified_catalog, validate_manifest
from hub.notification_reporter import HubNotificationReporter
from hub.operations import HubOperationCoordinator
from hub.security import ZeroTrustPluginHTTPServer, ZeroTrustPluginRequestHandler
from hub.server import HubRequestHandler, HubWebServer
from hub.services.cloudsync_service import CloudSyncBackend
from adapters.dockerctl.runtime.xmhub_dockerctl import DockerCtlBackend
from hub.services.download_service import DownloadBackend
from adapters.nvr.runtime.xmhub_nvr import NvrHTTPServer
from adapters.pcbackup.runtime.xmhub_pcbackup import PcBackupBackend, PcBackupHTTPServer
from adapters.webdav.runtime.xmhub_webdav import WebdavBackend
from hub.signing import ensure_signing_key, pack_deterministic_zip, sha256_digest, sign_detached
from hub.version import HUB_VERSION, parse_version
from plugin_sdk import runtime as sdk_runtime
from scripts import prepare_catalog_branch, publish_signed_release
from scripts.build_bootstrap import BOOTSTRAP_PATHS, build_archive
from tests._helpers import (
    FakeClock,
    REPO_ROOT,
    UnixHTTPHandler,
    build_sample_catalog,
    json_request,
    start_test_server,
)


from tests.helpers.auto_updater_fixtures import (
    _build_plugin_release,
    _load_dm_module,
    _sample_icon_bytes,
    _write_signed_repo_catalog,
)


class PluginHealthzContractTests(unittest.TestCase):
    def test_probe_plugin_healthz_variants_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sock_dir = root / "run/xmhub-demoplugin"
            sock_dir.mkdir(parents=True)
            sock_path = sock_dir / "http.sock"
            payload_box: list[tuple[int, bytes, str]] = [
                (200, json.dumps({"ok": True, "deferUpdate": False, "lastUserActivityAt": 12345.0}).encode(), "application/json")
            ]

            class _UnixServer(ThreadingHTTPServer):
                address_family = socket.AF_UNIX

            class _Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    code, body, ctype = payload_box[0]
                    self.send_response(code)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_):
                    pass

            srv = _UnixServer(str(sock_path), _Handler)
            start_test_server(srv)
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)

            res = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res, {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": 12345.0})

            payload_box[0] = (
                200,
                json.dumps({"ok": True, "deferUpdate": True, "deferReason": "正在播放"}).encode("utf-8"),
                "application/json",
            )
            res2 = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res2, {"reachable": True, "deferUpdate": True, "deferReason": "正在播放", "lastUserActivityAt": None})

            # Legacy plain "ok" response degrades cleanly to non-blocking.
            payload_box[0] = (200, b"ok\n", "text/plain")
            res3 = probe_plugin_healthz("demoplugin", root=root)
            self.assertEqual(res3, {"reachable": True, "deferUpdate": False, "deferReason": "", "lastUserActivityAt": None})

            # 503 fails closed with deferUpdate=True.
            payload_box[0] = (503, b"starting", "text/plain")
            res4 = probe_plugin_healthz("demoplugin", root=root)
            self.assertTrue(res4["deferUpdate"])

            # Missing socket degrades cleanly without deferring.
            self.assertFalse(probe_plugin_healthz("notinstalled", root=root)["deferUpdate"])

    def test_zero_trust_unix_vs_health_only_and_service_readiness_providers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            defer_flag = [False, ""]

            class _Handler(ZeroTrustPluginRequestHandler):
                def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
                    if sub_path == "/api/ping":
                        if self._require_auth() is not None:
                            self._send_json(200, {"ok": True})
                        return
                    self._send_json(404, {"ok": False})

                def handle_api_post(self, base_prefix: str, sub_path: str, query: str) -> None:
                    self._send_json(404, {"ok": False})

            sock_path = root / "run/xiaomi-testsvc/http.sock"
            sock_path.parent.mkdir(parents=True)
            unix_srv = ZeroTrustPluginHTTPServer(
                sock_path,
                _Handler,
                plugin_id="testsvc",
                ui_key="testsvc",
                cookie_name="t_sess",
                session_header_name="X-Test-Session",
                ui_dir=ui_dir,
                user_id="u10001",
                state_dir=root / "state",
                proxy_token="tok-secret",
                cgi_proxy_token="tok-secret",
                update_readiness_provider=lambda: tuple(defer_flag),
            )
            health_srv = ZeroTrustPluginHTTPServer(
                ("127.0.0.1", 0),
                _Handler,
                plugin_id="testsvc",
                ui_key="testsvc",
                cookie_name="t_sess",
                session_header_name="X-Test-Session",
                ui_dir=ui_dir,
                user_id="u10001",
                state_dir=root / "state",
                health_only=True,
                update_readiness_provider=lambda: (True, "should-not-leak"),
            )
            start_test_server(unix_srv)
            start_test_server(health_srv)
            self.addCleanup(unix_srv.server_close)
            self.addCleanup(unix_srv.shutdown)
            self.addCleanup(health_srv.server_close)
            self.addCleanup(health_srv.shutdown)

            # health_only loopback TCP /healthz stays minimal.
            with urllib.request.urlopen(f"http://127.0.0.1:{health_srv.server_port}/healthz", timeout=3) as resp:
                h_doc = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(h_doc, {"ok": True, "service": "xiaomi-testsvc"})

            # Unix socket /healthz returns full readiness + None activity before user request.
            unix_open = urllib.request.build_opener(UnixHTTPHandler(sock_path)).open
            st, body, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertEqual((st, body["ok"], body["deferUpdate"], body["lastUserActivityAt"]), (200, True, False, None))

            # /healthz query alone does not bump activity.
            _, body2, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertIsNone(body2["lastUserActivityAt"])

            # Authenticated UI/API request bumps lastUserActivityAt, and defer flag reflects provider.
            with unix_open(
                urllib.request.Request(
                    "http://localhost/plugin/u10001/testsvc/index.html",
                    headers={
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-LAN-Proxy-Token": "tok-secret",
                    },
                ),
                timeout=3,
            ) as resp:
                self.assertEqual(resp.status, 200)
            defer_flag[:] = [True, "正在同步任务"]
            _, body3, _ = json_request(unix_open, "http://localhost/healthz")
            self.assertTrue(body3["deferUpdate"])
            self.assertEqual(body3["deferReason"], "正在同步任务")
            self.assertIsInstance(body3["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(body3["lastUserActivityAt"], bool)

            # PcBackup: heartbeat does not bump lastUserActivityAt; active transfer call sets deferUpdate.
            pool = root / "nas/pool0"
            (pool / "u10001/data").mkdir(parents=True)
            pc_backend = PcBackupBackend(state_dir=root / "pcb-state", pool_mount=pool, owner_id="u10001")
            self.assertEqual(pc_backend.update_readiness(), (False, ""))
            pc_sock = root / "run/xiaomi-pcbackup/http.sock"
            pc_sock.parent.mkdir(parents=True)
            pc_srv = PcBackupHTTPServer(
                pc_sock,
                backend=pc_backend,
                ui_dir=ui_dir,
                user_id="u10001",
                proxy_token="pc-tok",
            )
            start_test_server(pc_srv)
            self.addCleanup(pc_srv.server_close)
            self.addCleanup(pc_srv.shutdown)
            pc_open = urllib.request.build_opener(UnixHTTPHandler(pc_sock)).open
            # Companion heartbeat (401 on invalid token still hits heartbeat route without bumping owner activity).
            json_request(pc_open, "http://localhost/plugin/u10001/pcbackup/api/companion/heartbeat", {"device": "pc"})
            self.assertIsNone(pc_srv.last_user_activity_at)
            with pc_backend._transfer_guard_lock:
                pc_backend._active_transfer_calls = 1
            self.assertTrue(pc_backend.update_readiness()[0])

            # DockerCtl / Download / CloudSync / WebDAV / NVR readiness checks.
            dk_rep = HubNotificationReporter("dockerctl", "Docker 控制台", enabled=False)
            self.addCleanup(dk_rep.close, 2.0)
            dk = DockerCtlBackend(
                state_dir=root / "dk-state",
                pool_mount=pool,
                compose_dir=root / "dk-compose",
                owner_id="u10001",
                cmd_runner=lambda *a, **k: (0, "", ""),
                notification_reporter=dk_rep,
            )
            self.addCleanup(dk.close)
            self.assertFalse(dk.update_readiness()[0])
            with dk._ops_lock:
                dk._operations["dk-op-1"] = {"status": "running"}
            self.assertTrue(dk.update_readiness()[0])

            dl_rep = HubNotificationReporter("qbittorrent", "qBittorrent", enabled=False)
            self.addCleanup(dl_rep.close, 2.0)
            dl = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "dl-state",
                pool_mount=pool,
                owner_id="u10001",
                cmd_runner=lambda *a, **k: (0, "", ""),
                notification_reporter=dl_rep,
            )
            self.addCleanup(dl.close)
            self.assertFalse(dl.update_readiness()[0])
            with dl._engine_ops_lock:
                dl._engine_operations["dl-op-1"] = {
                    "opId": "dl-op-1",
                    "kind": "install",
                    "target": "qbittorrent",
                    "engineLabel": "qBittorrent",
                    "status": "running",
                    "stage": "running",
                    "progressMode": "indeterminate",
                    "percent": 0,
                    "detail": "",
                    "updatedAt": 1,
                }
                dl._engine_op_order.append("dl-op-1")
            self.assertTrue(dl.update_readiness()[0])

            cs = CloudSyncBackend(
                provider_id="115sync",
                state_dir=root / "cs-state",
                pool_mount=pool,
                owner_id="u10001",
                gateway=Mock(),
                start_workers=False,
            )
            self.addCleanup(cs.close)
            self.assertFalse(cs.update_readiness()[0])
            with cs._lock:
                cs._active_job = {"id": "job-1"}
            self.assertTrue(cs.update_readiness()[0])

            wd = WebdavBackend(
                state_dir=root / "wd-state",
                pool_mount=pool,
                owner_id="u10001",
                rclone_runner=lambda *a, **k: (0, "", ""),
                auto_start_scheduler=False,
            )
            self.addCleanup(wd.close)
            self.assertFalse(wd.update_readiness()[0])
            with wd._lock:
                wd._running_task_ids.add("t-1")
            self.assertTrue(wd.update_readiness()[0])

            # NVR active media streams defer update.
            nvr_prep = SimpleNamespace(lock=threading.Lock(), jobs={"j1": SimpleNamespace(state="running", cancel=threading.Event())})
            nvr_media = SimpleNamespace(preparations=nvr_prep, missing_cleanup=SimpleNamespace(status=lambda: {"job": None}))
            nvr_engine = SimpleNamespace(state_dir=root / "nvr-state")
            nvr_sock = root / "run/xiaomi-nvr/http.sock"
            nvr_sock.parent.mkdir(parents=True)
            nvr_srv = NvrHTTPServer(
                nvr_sock,
                engine=nvr_engine,
                media=nvr_media,
                install_state=root / "nvr-state/install.json",
                proxy_token="nvr-tok",
                ui_dir=ui_dir,
                user_id="u10001",
            )
            self.addCleanup(nvr_srv.server_close)
            self.assertTrue(nvr_srv.update_readiness()[0])
            nvr_prep.jobs.clear()
            self.assertFalse(nvr_srv.update_readiness()[0])

    def test_devicemanager_plugin_sdk_and_songloft_readiness(self) -> None:
        dm = _load_dm_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ui_dir = root / "dm-ui"
            ui_dir.mkdir(parents=True)
            (ui_dir / "index.html").write_text(
                '<meta name="csrf" content="__CSRF_TOKEN__"><meta name="sess" content="__SESSION_TOKEN__">',
                encoding="utf-8",
            )
            backend = dm.DeviceMonitorBackend(
                state_dir=root / "dm-state",
                proc_root=root / "proc",
                sys_root=root / "sys",
                pool_mount=root / "nas/pool0",
                cmd_runner=lambda cmd, timeout=5.0: (1, "", "offline"),
                boot_id_reader=lambda: "boot-1",
                shutdown_executor=lambda: None,
            )
            dm_sock = root / "run/xiaomi-devicemanager/http.sock"
            dm_sock.parent.mkdir(parents=True)
            dm_srv = dm.DeviceManagerHTTPServer(
                dm_sock,
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                cgi_proxy_token="dm-tok",
            )
            dm_health = dm.DeviceManagerHTTPServer(
                ("127.0.0.1", 0),
                backend=backend,
                ui_dir=ui_dir,
                user_id="u10001",
                health_only=True,
            )
            start_test_server(dm_srv)
            start_test_server(dm_health)
            self.addCleanup(dm_srv.server_close)
            self.addCleanup(dm_srv.shutdown)
            self.addCleanup(dm_health.server_close)
            self.addCleanup(dm_health.shutdown)

            with urllib.request.urlopen(f"http://127.0.0.1:{dm_health.server_port}/healthz", timeout=3) as resp:
                dm_h_doc = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(set(dm_h_doc.keys()), {"ok", "service", "version"})

            dm_open = urllib.request.build_opener(UnixHTTPHandler(dm_sock)).open
            # UPS shutdown countdown sets deferUpdate=True.
            with backend.ups._lock:
                backend.ups._policy_enabled = True
                backend.ups._last_state = "UPS"
                backend.ups._started_boottime = 100.0
                backend.ups._shutdown_request = None
            _, health_doc, _ = json_request(dm_open, "http://localhost/healthz")
            self.assertTrue(health_doc["deferUpdate"])
            self.assertIsNone(health_doc["lastUserActivityAt"])

            # Authenticated UI load bumps lastUserActivityAt.
            with dm_open(
                urllib.request.Request(
                    "http://localhost/plugin/u10001/devicemanager/index.html",
                    headers={
                        "X-Xiaomi-Authenticated-User": "u10001",
                        "X-Xiaomi-LAN-Proxy-Token": "dm-tok",
                    },
                ),
                timeout=3,
            ) as resp:
                self.assertEqual(resp.status, 200)
            _, health_doc2, _ = json_request(dm_open, "http://localhost/healthz")
            self.assertIsInstance(health_doc2["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(health_doc2["lastUserActivityAt"], bool)

            # plugin_sdk WSGI runtime tracks activity & defer_update hook.
            sdk_busy = [False]
            app = sdk_runtime.plugin_application(
                "sampleext",
                "u10001",
                "sdk-tok",
                ui_dir,
                backend=lambda env, start: (start("200 OK", [("Content-Type", "application/json")]), [b"{}"])[1],
                defer_update=lambda: (sdk_busy[0], "扩展任务进行中"),
            )

            def _call_wsgi(path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
                captured: dict = {}
                env = {
                    "REQUEST_METHOD": "GET",
                    "PATH_INFO": path,
                    "QUERY_STRING": "",
                    "wsgi.input": io.BytesIO(b""),
                }
                for k, v in (headers or {}).items():
                    env["HTTP_" + k.upper().replace("-", "_")] = v
                body = b"".join(app(env, lambda st, hdr: captured.update(status=int(st.split()[0]))))
                return captured["status"], json.loads(body.decode("utf-8"))

            st0, d0 = _call_wsgi("/healthz")
            self.assertEqual((st0, d0["deferUpdate"], d0["lastUserActivityAt"]), (200, False, None))
            sdk_busy[0] = True
            _call_wsgi(
                "/plugin/u10001/sampleext/api/ping",
                {"X-Xiaomi-Authenticated-User": "u10001", "X-Xiaomi-LAN-Proxy-Token": "sdk-tok"},
            )
            _, d1 = _call_wsgi("/healthz")
            self.assertTrue(d1["deferUpdate"])
            self.assertEqual(d1["deferReason"], "扩展任务进行中")
            self.assertIsInstance(d1["lastUserActivityAt"], (int, float))
            self.assertNotIsInstance(d1["lastUserActivityAt"], bool)

            # Songloft local playing queue sets deferUpdate=True without network blocking.
            backend_dir = str(REPO_ROOT / "adapters" / "songloft" / "runtime" / "backend")
            with patch.object(sys, "path", [backend_dir, str(REPO_ROOT), *sys.path]):
                from songloft_api import Songloft  # type: ignore

                engine = SimpleNamespace(base_url="http://127.0.0.1:18126", state=lambda: {"running": False})
                sg = Songloft(engine, SimpleNamespace(owner_id="u10001"))
                sg.local.players["dev1"] = Mock(snapshot=Mock(return_value={"state": "playing"}))
                self.assertEqual(sg.update_readiness(), (True, "正在使用局域网音箱播放音乐"))


if __name__ == "__main__":
    unittest.main()
