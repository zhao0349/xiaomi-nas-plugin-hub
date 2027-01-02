"""Hub HTTP server operations coordinator, managed plugin lifecycle, logging, and service control tests."""

from __future__ import annotations

from contextlib import ExitStack
import http.client
import http.cookiejar
import io
import json
import logging
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hub import deploy as deploy_mod
from hub import log_utils
from hub.installer import HubError, HubInstaller
from hub.native_entry import hub_log_settings_path
from hub.security import (
    atomic_write_private_json,
)
from hub.server import (
    HubRequestHandler,
    HubWebServer,
)
from tests._helpers import (
    REPO_ROOT,
    build_sample_catalog,
    full_catalog_fixture,
    json_request,
    start_test_server,
)


from tests.helpers.hub_core_fixtures import start_managed_plugin_server


class HubServerOpsTest(unittest.TestCase):
    _full_catalog_dir: Path
    _full_pub_key: Path
    _start_managed_plugin_server = staticmethod(start_managed_plugin_server)

    @classmethod
    def setUpClass(cls) -> None:
        cls._full_catalog_dir, cls._full_pub_key, _ = full_catalog_fixture()

    def test_log_settings_owner_auth_validation_and_restart_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, "u10001", root=root, execute_system=False)
            srv = HubWebServer(("127.0.0.1", 0), installer=inst, admin_users={"u10001"})
            secret = "owner-log-settings-password"
            srv.lan_auth.reset_password(secret)
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}/plugin/u10001/pluginhub"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                url = f"{base}/api/log-settings"
                self.assertEqual(json_request(opener, url)[0], 401)
                status, auth, _ = json_request(
                    opener, f"{base}/api/auth/login", {"userId": "u10001", "password": secret})
                self.assertEqual(status, 200)
                headers = {"X-Hub-Session": auth["sessionToken"], "X-CSRF-Token": auth["csrfToken"]}
                self.assertEqual(json_request(opener, url, headers=headers)[1]["settings"],
                                 {"level": "INFO", "maxFileMiB": 1})
                updated = {"level": "DEBUG", "maxFileMiB": 3}
                self.assertEqual(json_request(opener, url, updated, headers={"X-Hub-Session": auth["sessionToken"]})[0], 403)
                for invalid in (
                    {"level": "TRACE", "maxFileMiB": 1}, {"level": "DEBUG", "maxFileMiB": True},
                    {"level": "DEBUG", "maxFileMiB": 9}, {"level": "DEBUG", "maxFileMiB": 1, "path": "/tmp"},
                ):
                    self.assertEqual(json_request(opener, url, invalid, headers=headers)[0], 400)
                self.assertFalse(hub_log_settings_path(root).exists())
                status, payload, _ = json_request(opener, url, updated, headers=headers)
                self.assertEqual(status, 200)
                self.assertEqual(payload["settings"], updated)
                self.assertEqual(srv.logger.level, logging.DEBUG)
                self.assertEqual(payload["limits"], {"minFileMiB": 1, "maxFileMiB": 8})
                self.assertEqual(json_request(opener, url, headers=headers)[1]["settings"], updated)
                self.assertEqual(log_utils.read_log_settings(hub_log_settings_path(root), strict=True), updated)
                if os.name == "posix":
                    self.assertEqual(hub_log_settings_path(root).stat().st_mode & 0o777, 0o600)
            finally:
                srv.shutdown()
                srv.server_close()
            restored = log_utils.configure_service_logger(
                "hub", root=root, default_log_dir=root / "data/plugin/plugin-hub/logs",
                settings_path=hub_log_settings_path(root))
            self.assertEqual(restored.level, logging.DEBUG)
            log_utils._close_handlers(restored)


    def test_managed_plugin_server_cleanup_on_startup_and_close_failures(self) -> None:
        class _FakeReporter:
            def __init__(self, label: str, events: list[str]) -> None:
                self.label = label
                self.events = events

            def close(self, timeout: float = 2.0) -> None:
                self.events.append(f"{self.label}.reporter_close")

        class _FakeBackend:
            def __init__(self, label: str, events: list[str], *, fail_close: bool = False) -> None:
                self.label = label
                self.events = events
                self.fail_close = fail_close

            def close(self) -> None:
                self.events.append(f"{self.label}.backend_close")
                if self.fail_close:
                    raise RuntimeError(f"{self.label} backend close failure")

        class _FakeServer:
            def __init__(self, label: str, events: list[str], *, fail_shutdown: bool = False) -> None:
                self.label = label
                self.events = events
                self.fail_shutdown = fail_shutdown

            def shutdown(self) -> None:
                self.events.append(f"{self.label}.shutdown")
                if self.fail_shutdown:
                    raise RuntimeError(f"{self.label} shutdown failure")

            def server_close(self) -> None:
                self.events.append(f"{self.label}.server_close")

        events_partial: list[str] = []
        with self.assertRaisesRegex(RuntimeError, "b start failure"):
            with ExitStack() as stack:
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("a", events_partial),
                    make_backend=lambda _rep: _FakeBackend("a", events_partial),
                    make_server=lambda _be: _FakeServer("a", events_partial),
                    starter=lambda _srv: None,
                )

                def _fail_start(_srv: Any) -> None:
                    raise RuntimeError("b start failure")

                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("b", events_partial),
                    make_backend=lambda _rep: _FakeBackend("b", events_partial),
                    make_server=lambda _be: _FakeServer("b", events_partial),
                    starter=_fail_start,
                )
        self.assertEqual(
            events_partial,
            [
                "b.server_close",
                "b.backend_close",
                "b.reporter_close",
                "a.shutdown",
                "a.server_close",
                "a.backend_close",
                "a.reporter_close",
            ],
        )

        events_close: list[str] = []
        with self.assertRaises(RuntimeError):
            with ExitStack() as stack:
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("a", events_close),
                    make_backend=lambda _rep: _FakeBackend("a", events_close),
                    make_server=lambda _be: _FakeServer("a", events_close),
                    starter=lambda _srv: None,
                )
                self._start_managed_plugin_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("b", events_close),
                    make_backend=lambda _rep: _FakeBackend("b", events_close, fail_close=True),
                    make_server=lambda _be: _FakeServer("b", events_close, fail_shutdown=True),
                    starter=lambda _srv: None,
                )
        self.assertEqual(
            events_close,
            [
                "b.shutdown",
                "b.server_close",
                "b.backend_close",
                "b.reporter_close",
                "a.shutdown",
                "a.server_close",
                "a.backend_close",
                "a.reporter_close",
            ],
        )


    def test_hub_operation_coordinator_resource_locks_async_202_and_restart_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            nas_root = work / "nas"
            inst = HubInstaller(self._full_catalog_dir, self._full_pub_key, user_id="u10001", root=nas_root, execute_system=False)
            inst.install("dockerctl")
            pc_dir = nas_root / "data/backup/plugins/dockerctl/state/cache"
            pc_dir.mkdir(parents=True, exist_ok=True)
            (pc_dir / "c.tmp").write_bytes(b"C" * 128)

            entered = threading.Event()
            release = threading.Event()
            orig_install = inst.install

            def gated_install(pkg_id: str, clean_mode: str = "none") -> dict[str, Any]:
                if pkg_id == "devicemanager":
                    entered.set()
                    release.wait(timeout=5.0)
                return orig_install(pkg_id, clean_mode=clean_mode)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, state_dir=work / "hub_state")
            srv.lan_auth.reset_password("test-owner-password")
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())).open
                _, auth, _ = json_request(opener, f"{base}/api/auth/login", {"userId": "u10001", "password": "test-owner-password"})
                get_hdrs = {"X-Hub-Session": auth["sessionToken"]}
                post_hdrs = {**get_hdrs, "X-CSRF-Token": auth["csrfToken"]}

                with patch.object(inst, "install", side_effect=gated_install):
                    st1, b1, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0.05}, headers=post_hdrs)
                    self.assertEqual((st1, b1["accepted"], b1["operationStatus"], b1["kind"]), (202, True, "running", "plugin_install"))
                    self.assertTrue(entered.wait(timeout=2.0))

                    # GET /api/catalog & GET /api/operations expose active operation
                    _, cat_doc, _ = json_request(opener, f"{base}/api/catalog", headers=get_hdrs)
                    _, ops_doc, _ = json_request(opener, f"{base}/api/operations", headers=get_hdrs)
                    self.assertTrue(any(o["operationId"] == b1["operationId"] for o in cat_doc["operations"]))
                    self.assertEqual(cat_doc["operations"], ops_doc["operations"])

                    # Non-conflicting clear-cache on another plugin must NOT be blocked by global lock
                    st_cc, b_cc, _ = json_request(opener, f"{base}/api/plugin/clear-cache", {"id": "dockerctl", "waitTimeoutSec": 1.0}, headers=post_hdrs)
                    self.assertEqual((st_cc, b_cc["ok"], b_cc["freedBytes"]), (200, True, 128))

                    # Conflicting lifecycle install on another plugin returns 409 + activeOperation
                    st_cf, b_cf, _ = json_request(opener, f"{base}/api/install", {"id": "115sync", "waitTimeoutSec": 0.05}, headers=post_hdrs)
                    self.assertEqual((st_cf, b_cf["errorCode"], b_cf["activeOperation"]["operationId"]), (409, "OPERATION_IN_PROGRESS", b1["operationId"]))

                    release.set()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        _, op_detail, _ = json_request(opener, f"{base}/api/operations?id={b1['operationId']}", headers=get_hdrs)
                        if op_detail.get("operationStatus") == "succeeded":
                            break
                        time.sleep(0.02)
                    self.assertEqual(op_detail.get("operationStatus"), "succeeded")

                    # Async failure paths sanitize raw HubError & RuntimeError consistently with sync path
                    def slow_hub_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise HubError("systemctl restart foo failed: /data/secret/key")

                    def slow_runtime_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise RuntimeError("internal boom /etc/shadow")

                    def slow_passthrough_fail(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
                        time.sleep(0.06)
                        raise HubError("容器已存在", code="ENGINE_CONTAINER_EXISTS", status_code=409)

                    def _poll_failed_op(op_id: str) -> dict[str, Any]:
                        end_at = time.monotonic() + 3.0
                        while time.monotonic() < end_at:
                            _, detail_doc, _ = json_request(opener, f"{base}/api/operations?id={op_id}", headers=get_hdrs)
                            if detail_doc.get("operationStatus") == "failed":
                                return detail_doc
                            time.sleep(0.02)
                        self.fail(f"Timed out waiting for operation {op_id} to fail")

                    with patch.object(inst, "install", side_effect=slow_hub_fail):
                        st_fh, b_fh, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fh, b_fh["accepted"]), (202, True))
                        failed_hub = _poll_failed_op(b_fh["operationId"])
                        self.assertEqual(
                            (failed_hub["errorCode"], failed_hub["error"], failed_hub.get("errorStatus")),
                            ("PLUGIN_OPERATION_FAILED", "插件操作未完成，请检查宿主机服务状态后重试", 400),
                        )

                    with patch.object(inst, "install", side_effect=slow_runtime_fail):
                        st_fr, b_fr, _ = json_request(opener, f"{base}/api/install", {"id": "devicemanager", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fr, b_fr["accepted"]), (202, True))
                        failed_rt = _poll_failed_op(b_fr["operationId"])
                        self.assertEqual(
                            (failed_rt["errorCode"], failed_rt["error"], failed_rt.get("errorStatus")),
                            ("INTERNAL_ERROR", "插件操作执行异常，请稍后重试", 500),
                        )

                    with patch.object(inst, "uninstall", side_effect=slow_passthrough_fail):
                        st_fp, b_fp, _ = json_request(opener, f"{base}/api/uninstall", {"id": "dockerctl", "waitTimeoutSec": 0}, headers=post_hdrs)
                        self.assertEqual((st_fp, b_fp["accepted"]), (202, True))
                        failed_pt = _poll_failed_op(b_fp["operationId"])
                        self.assertEqual(
                            (failed_pt["errorCode"], failed_pt["error"], failed_pt.get("errorStatus")),
                            ("ENGINE_CONTAINER_EXISTS", "容器已存在", 409),
                        )

                    persisted_ops_text = (work / "hub_state" / "operations-state.json").read_text(encoding="utf-8")
                    self.assertNotIn("/data/secret", persisted_ops_text)
                    self.assertNotIn("systemctl", persisted_ops_text)
                    self.assertNotIn("/etc/shadow", persisted_ops_text)
            finally:
                release.set()
                srv.shutdown()
                srv.server_close()

            # Restart recovery reconciles running record -> interrupted
            rec_state = work / "hub_state_reconcile"
            rec_state.mkdir(parents=True)
            atomic_write_private_json(
                rec_state / "operations-state.json",
                {
                    "version": 1,
                    "operations": [
                        {
                            "operationId": "hub-op-123456abcdef",
                            "kind": "plugin_install",
                            "target": "dockerctl",
                            "resourceKey": "plugin:dockerctl",
                            "title": "安装 / 更新插件 dockerctl",
                            "operationStatus": "running",
                            "stage": "部署插件",
                            "progressMode": "indeterminate",
                            "startedAtMs": 1000,
                            "updatedAtMs": 2000,
                        }
                    ],
                },
                mode=0o600,
            )
            srv_rec = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False, state_dir=rec_state)
            try:
                ops_rec = srv_rec.operation_coordinator.list_operations()
                self.assertEqual(len(ops_rec), 1)
                self.assertEqual((ops_rec[0]["operationStatus"], ops_rec[0]["errorCode"]), ("interrupted", "INTERRUPTED_BY_RESTART"))
            finally:
                srv_rec.server_close()



class HubServerLoggingTest(unittest.TestCase):
    """Verify HubWebServer structured logging & redaction without requiring PIL full catalog."""

    def test_4xx_and_unhandled_500_logging_redacts_secrets_and_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, _pub, fp = build_sample_catalog(work / "sample", version="1.0.0", plugin_id="dockerctl")
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                root=root,
                public_key_sha256=fp,
                initial_password_reader=lambda: "HubLogTestPassword99!",
            )
            hub_base = root / "data/plugin/plugin-hub"
            inst = HubInstaller(
                catalog_dir=hub_base / "catalog",
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            stream = io.StringIO()
            logger = log_utils.configure_service_logger(
                "hub",
                log_dir=hub_base / "logs",
                root=root,
                stream=stream,
                level="INFO",
            )
            self.addCleanup(log_utils._close_handlers, logger)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            srv.logger = logger
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
                ).open

                # 1. Failed login & 4xx API query must strip query params and never log submitted password
                st_bad_pw, _, _ = json_request(
                    opener,
                    f"{base}/api/auth/login",
                    {"userId": "u10001", "password": "SubmittedBadPassword88!"},
                )
                self.assertEqual(st_bad_pw, 401)

                st_401, _, _ = json_request(
                    opener,
                    f"{base}/api/diagnostics?secret=QuerySecretToken99",
                )
                self.assertEqual(st_401, 401)

                # 2. Unhandled GET exception emits redacted ERROR traceback to stderr and concise summary to hub.log
                with patch.object(
                    HubRequestHandler,
                    "_dispatch_get",
                    side_effect=RuntimeError("crash token=CrashSecretXYZ"),
                ):
                    st_500, body_500, _ = json_request(opener, f"{base}/api/catalog?token=UrlQueryLeak77")
                self.assertEqual(st_500, 500)
                self.assertEqual(body_500.get("errorCode"), "INTERNAL_ERROR")

                # 3. Root /favicon.ico returns Hub PNG icon cleanly (no 404 in browser log)
                with opener(urllib.request.Request(f"{base}/favicon.ico"), timeout=5) as fav_resp:
                    self.assertEqual(fav_resp.status, 200)
                    self.assertEqual(fav_resp.headers.get("Content-Type"), "image/png")
                    self.assertEqual(fav_resp.read(), (REPO_ROOT / "hub/web/icon.png").read_bytes())
            finally:
                srv.shutdown()
                srv.server_close()

            stderr_out = stream.getvalue()
            for handler in logger.handlers:
                handler.flush()
            hub_log = (hub_base / "logs/hub.log").read_text(encoding="utf-8")
            combined = stderr_out + "\n" + hub_log
            for secret in ("HubLogTestPassword99!", "SubmittedBadPassword88!", "QuerySecretToken99", "CrashSecretXYZ", "UrlQueryLeak77"):
                self.assertNotIn(secret, combined)
            self.assertIn("event=http_api_error method=GET path=/api/diagnostics status=401", stderr_out)
            self.assertIn("event=http_unhandled_exception method=GET path=/api/catalog", hub_log)
            self.assertIn("[ERROR] [hub] event=http_unhandled_exception", hub_log)

    def test_plugin_service_control_routes_auth_validation_and_locking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            root = work / "nas"
            root.mkdir()
            cat_dir, _pub, fp = build_sample_catalog(work / "sample", version="1.0.0", plugin_id="dockerctl")
            deploy_mod.deploy_install(
                user_id="u10001",
                catalog_dir=cat_dir,
                root=root,
                public_key_sha256=fp,
                initial_password_reader=lambda: "HubServiceCtrlPass99!",
            )
            hub_base = root / "data/plugin/plugin-hub"
            inst = HubInstaller(
                catalog_dir=cat_dir,
                public_key=hub_base / "trusted-repository-public.pem",
                user_id="u10001",
                root=root,
                execute_system=False,
            )
            self.assertTrue(inst.install("dockerctl")["ok"])
            # Register an external (unmanaged) plugin in the registry
            ext_manifest = json.loads((inst.state_dir / "dockerctl.json").read_text(encoding="utf-8"))["manifest"]
            ext_manifest["id"] = "extapp"
            ext_manifest["pluginId"] = 11099
            ext_manifest["port"] = 18999
            ext_manifest["name"] = "External App"
            ext_manifest["paths"]["uiKey"] = "extapp"
            inst.registry.publish_plugin(ext_manifest, "u10001", remove=False, expected=None)

            srv = HubWebServer(("127.0.0.1", 0), installer=inst, trusted_proxy=False)
            start_test_server(srv)
            try:
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                opener = urllib.request.build_opener(
                    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
                ).open

                # 1. Unauthenticated requests rejected with 401
                for ep in ("/api/plugin/start", "/api/plugin/stop", "/api/plugin/restart"):
                    st_unauth, _, _ = json_request(opener, f"{base}{ep}", {"id": "dockerctl"})
                    self.assertEqual(st_unauth, 401)

                # Login to obtain session + CSRF token
                st_login, login_body, _ = json_request(
                    opener,
                    f"{base}/api/auth/login",
                    {"userId": "u10001", "password": "HubServiceCtrlPass99!"},
                )
                self.assertEqual(st_login, 200)
                csrf = login_body["csrfToken"]
                headers = {
                    "X-Hub-Session": login_body["sessionToken"],
                    "X-CSRF-Token": csrf,
                }

                # 2. Strict JSON validation rejects unknown keys and bad plugin IDs
                st_extra, _, _ = json_request(
                    opener, f"{base}/api/plugin/start", {"id": "dockerctl", "extra": True}, headers=headers
                )
                self.assertEqual(st_extra, 400)
                st_bad_id, body_bad_id, _ = json_request(
                    opener, f"{base}/api/plugin/restart", {"id": "../etc/passwd"}, headers=headers
                )
                self.assertEqual(st_bad_id, 400)
                self.assertEqual(body_bad_id.get("errorCode"), "INVALID_PLUGIN_ID")

                # 3. Unknown and external plugins rejected with PLUGIN_NOT_MANAGED
                for bad_pkg in ("unknownpkg", "extapp"):
                    st_unm, body_unm, _ = json_request(
                        opener, f"{base}/api/plugin/stop", {"id": bad_pkg}, headers=headers
                    )
                    self.assertEqual(st_unm, 400)
                    self.assertEqual(body_unm.get("errorCode"), "PLUGIN_NOT_MANAGED")

                # 4. Managed plugin start/stop/restart succeed and return refreshed serviceStatus
                mock_state = {"val": "active"}

                def fake_control(pkg_id: str, action: str) -> dict[str, Any]:
                    self.assertEqual(pkg_id, "dockerctl")
                    mock_state["val"] = "inactive" if action == "stop" else "active"
                    return {
                        "ok": True,
                        "id": pkg_id,
                        "action": action,
                        "service": "xiaomi-dockerctl.service",
                        "serviceStatus": mock_state["val"],
                    }

                with patch.object(inst, "control_plugin_service", side_effect=fake_control):
                    st_stop, body_stop, _ = json_request(
                        opener, f"{base}/api/plugin/stop", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_stop, 200)
                    self.assertEqual(body_stop.get("serviceStatus"), "inactive")

                    st_start, body_start, _ = json_request(
                        opener, f"{base}/api/plugin/start", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_start, 200)
                    self.assertEqual(body_start.get("serviceStatus"), "active")

                    st_restart, body_restart, _ = json_request(
                        opener, f"{base}/api/plugin/restart", {"id": "dockerctl"}, headers=headers
                    )
                    self.assertEqual(st_restart, 200)
                    self.assertEqual(body_restart.get("serviceStatus"), "active")

                # 5. Per-plugin lock blocks concurrent service control while another op holds plugin:dockerctl
                started_evt = threading.Event()
                release_evt = threading.Event()

                def slow_control(pkg_id: str, action: str) -> dict[str, Any]:
                    started_evt.set()
                    release_evt.wait(timeout=5.0)
                    return {
                        "ok": True,
                        "id": pkg_id,
                        "action": action,
                        "service": "xiaomi-dockerctl.service",
                        "serviceStatus": "active",
                    }

                with patch.object(inst, "control_plugin_service", side_effect=slow_control):
                    st_async, body_async, _ = json_request(
                        opener,
                        f"{base}/api/plugin/restart",
                        {"id": "dockerctl", "waitTimeoutSec": 0.05},
                        headers=headers,
                    )
                    self.assertEqual(st_async, 202)
                    self.assertTrue(body_async.get("accepted"))
                    self.assertTrue(started_evt.wait(timeout=2.0))
                    st_conflict, body_conflict, _ = json_request(
                        opener,
                        f"{base}/api/plugin/stop",
                        {"id": "dockerctl"},
                        headers=headers,
                    )
                    self.assertEqual(st_conflict, 409)
                    self.assertEqual(body_conflict.get("errorCode"), "OPERATION_IN_PROGRESS")
                    release_evt.set()
            finally:
                srv.shutdown()
                srv.server_close()



if __name__ == "__main__":
    unittest.main()
