"""Internal notification channel and reporter delivery tests."""

from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from hub.installer import HubInstaller
from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.server import HubWebServer
from tests._helpers import build_sample_catalog, start_test_server


class InternalNotificationChannelTests(unittest.TestCase):
    def _post_raw(
        self,
        port: int,
        method: str,
        path: str,
        body: bytes | None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object]]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = dict(headers or {})
            if body is not None and "Content-Length" not in hdrs:
                hdrs["Content-Length"] = str(len(body))
            if body is not None and "Content-Type" not in hdrs:
                hdrs["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = json.loads(resp.read().decode("utf-8"))
            return resp.status, data
        finally:
            conn.close()

    def test_internal_server_validation_and_unix_socket_mode(self) -> None:
        center = NotificationCenter()
        srv = InternalNotificationServer(("127.0.0.1", 0), center)
        srv.start()
        try:
            port = srv.server_port
            # Non-POST rejected
            status, _ = self._post_raw(port, "GET", "/internal/notifications/upsert", None)
            self.assertEqual(status, 405)

            # Unknown path rejected
            status, _ = self._post_raw(
                port,
                "POST",
                "/internal/notifications/dismiss",
                json.dumps({"id": "nvr:1"}).encode("utf-8"),
            )
            self.assertEqual(status, 404)

            # Impersonating hub rejected on upsert / heartbeat / remove
            for action in ("upsert", "heartbeat", "remove"):
                payload = (
                    {"id": "hub:op:1", "ownerPluginId": "hub", "title": "fake", "status": "running"}
                    if action == "upsert"
                    else {"id": "hub:op:1", "ownerPluginId": "hub"}
                )
                status, data = self._post_raw(
                    port,
                    "POST",
                    f"/internal/notifications/{action}",
                    json.dumps(payload).encode("utf-8"),
                )
                self.assertEqual(status, 403)
                self.assertEqual(data["errorCode"], "FORBIDDEN_OWNER")

            # actionKind injection rejected
            status, _ = self._post_raw(
                port,
                "POST",
                "/internal/notifications/upsert",
                json.dumps(
                    {
                        "id": "nvr:1",
                        "ownerPluginId": "nvr",
                        "title": "t",
                        "status": "running",
                        "actionKind": "hub_cancel_download",
                        "actionTarget": "op-1",
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(status, 400)

            # Unknown field and oversized body rejected
            status, _ = self._post_raw(
                port,
                "POST",
                "/internal/notifications/upsert",
                json.dumps({"id": "nvr:1", "ownerPluginId": "nvr", "title": "t", "status": "running", "extra": 1}).encode("utf-8"),
            )
            self.assertEqual(status, 400)

            status, _ = self._post_raw(
                port,
                "POST",
                "/internal/notifications/upsert",
                b'{"pad":"' + b"x" * 9000 + b'"}',
            )
            self.assertEqual(status, 400)

            # Non-ASCII digit Content-Length (ISO-8859-1 '\xb2') must not raise unhandled ValueError
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as raw_sock:
                raw_sock.sendall(
                    b"GET /internal/notifications/upsert HTTP/1.1\r\n"
                    b"Host: localhost\r\n"
                    b"Content-Length: \xb2\r\n"
                    b"Connection: close\r\n\r\n"
                )
                raw_resp = b""
                while True:
                    chunk = raw_sock.recv(4096)
                    if not chunk:
                        break
                    raw_resp += chunk
            self.assertTrue(raw_resp.startswith(b"HTTP/1.0 405 ") or raw_resp.startswith(b"HTTP/1.1 405 "), raw_resp[:120])
        finally:
            srv.stop()

        if hasattr(socket, "AF_UNIX") and os.name == "posix":
            with tempfile.TemporaryDirectory() as tmp:
                sock_path = Path(tmp) / "notifications.sock"
                unix_srv = InternalNotificationServer(sock_path, center)
                unix_srv.start()
                try:
                    mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
                    self.assertEqual(mode, 0o600)
                    unix_reporter = HubNotificationReporter("nvr", "摄像头录像", socket_path=sock_path)
                    try:
                        unix_reporter.upsert("nvr:unix-1", title="Unix 测试", status="succeeded", percent=100)
                        self.assertTrue(unix_reporter.flush(timeout=3.0))
                        ids = {i["id"] for i in center.list_visible()}
                        self.assertIn("nvr:unix-1", ids)
                    finally:
                        unix_reporter.close(timeout=2.0)
                finally:
                    unix_srv.stop()
                self.assertFalse(sock_path.exists())

    def test_reporter_coalescing_remove_hub_restart_self_heal_and_outage_retry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "notifications-state.json"
            center1 = NotificationCenter(state_file=state_file)
            srv1 = InternalNotificationServer(("127.0.0.1", 0), center1)
            srv1.start()
            port = srv1.server_port
            reporter = HubNotificationReporter(
                "nvr",
                "摄像头录像",
                tcp_address=("127.0.0.1", port),
                heartbeat_interval_sec=0.15,
                progress_min_interval_sec=0.3,
                retry_backoff_sec=(0.05, 0.05, 0.1, 0.1),
            )
            try:
                # Coalesce multiple same-stage active updates, then send terminal immediately
                reporter.upsert("nvr:job-1", title="清理失效录像记录", status="running", stage="扫描中", detail="已检查 10 条")
                self.assertTrue(reporter.flush(timeout=2.0))
                reporter.upsert("nvr:job-1", title="清理失效录像记录", status="running", stage="扫描中", detail="已检查 20 条")
                reporter.upsert("nvr:job-1", title="清理失效录像记录", status="running", stage="扫描中", detail="已检查 30 条")
                reporter.upsert("nvr:job-1", title="清理失效录像记录", status="succeeded", stage="已完成", percent=100, detail="已清除 3 条失效录像记录")
                self.assertTrue(reporter.flush(timeout=2.0))
                items1 = {i["id"]: i for i in center1.list_visible()}
                self.assertEqual(items1["nvr:job-1"]["status"], "succeeded")
                self.assertEqual(items1["nvr:job-1"]["detail"], "已清除 3 条失效录像记录")

                # Remove works cleanly
                reporter.upsert("nvr:temp-1", title="临时预检", status="running", stage="校验中")
                self.assertTrue(reporter.flush(timeout=2.0))
                self.assertIn("nvr:temp-1", {i["id"] for i in center1.list_visible()})
                reporter.remove("nvr:temp-1")
                self.assertTrue(reporter.flush(timeout=2.0))
                self.assertNotIn("nvr:temp-1", {i["id"] for i in center1.list_visible()})

                # Active notification survives simulated Hub restart via heartbeat alive=false re-push
                reporter.upsert("nvr:heal-1", title="长耗时清理", status="running", stage="正在扫描失效记录", detail="已检查 50 条")
                self.assertTrue(reporter.flush(timeout=2.0))
                srv1.stop()

                # Restart Hub on the same port with reloaded state (active notifications dropped on disk reload)
                center2 = NotificationCenter(state_file=state_file)
                self.assertNotIn("nvr:heal-1", {i["id"] for i in center2.list_visible()})
                srv2 = InternalNotificationServer(("127.0.0.1", port), center2)
                srv2.start()
                try:
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if any(i["id"] == "nvr:heal-1" and i["status"] == "running" for i in center2.list_visible()):
                            break
                        time.sleep(0.03)
                    healed = {i["id"]: i for i in center2.list_visible()}
                    self.assertIn("nvr:heal-1", healed)
                    self.assertEqual(healed["nvr:heal-1"]["detail"], "已检查 50 条")

                    # Finish during Hub outage: observe first real delivery failure,
                    # restore Hub, then release backoff retry and verify real delivery.
                    srv2.stop()
                    orig_call_transport = reporter._call_transport
                    first_outage_failed = threading.Event()
                    allow_retry = threading.Event()

                    def gated_transport(
                        action: str,
                        payload: dict[str, object],
                    ) -> tuple[bool, dict[str, object] | None]:
                        if (
                            action == "upsert"
                            and payload.get("id") == "nvr:heal-1"
                            and payload.get("status") == "succeeded"
                        ):
                            if not first_outage_failed.is_set():
                                result = orig_call_transport(action, payload)
                                if not result[0]:
                                    first_outage_failed.set()
                                return result
                            allow_retry.wait(timeout=5.0)
                        return orig_call_transport(action, payload)

                    with patch.object(reporter, "_call_transport", side_effect=gated_transport):
                        srv3: InternalNotificationServer | None = None
                        try:
                            terminal_gen = reporter.upsert(
                                "nvr:heal-1",
                                title="长耗时清理",
                                status="succeeded",
                                stage="已完成",
                                percent=100,
                                detail="已清除 9 条失效录像记录",
                            )
                            self.assertTrue(first_outage_failed.wait(timeout=2.0))
                            center3 = NotificationCenter(state_file=state_file)
                            srv3 = InternalNotificationServer(("127.0.0.1", port), center3)
                            srv3.start()
                            allow_retry.set()
                            self.assertTrue(
                                reporter.wait_delivered("nvr:heal-1", timeout=3.0, target_gen=terminal_gen)
                            )
                            self.assertTrue(reporter.flush(timeout=3.0))
                            final_items = {i["id"]: i for i in center3.list_visible()}
                            self.assertEqual(final_items["nvr:heal-1"]["status"], "succeeded")
                            self.assertEqual(final_items["nvr:heal-1"]["detail"], "已清除 9 条失效录像记录")
                        finally:
                            allow_retry.set()
                            if srv3 is not None:
                                srv3.stop()
                finally:
                    srv2.stop()
            finally:
                reporter.close(timeout=2.0)
                srv1.stop()

    def test_hub_server_internal_channel_skips_auto_updater_idle_timer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog_dir, pub_key, _ = build_sample_catalog(
                work / "repo",
                plugin_id="devicemanager",
                version="1.0.1",
                first_party_socket_bridge=True,
            )
            inst = HubInstaller(catalog_dir, pub_key, "u10001", root=work / "nas", execute_system=False)
            inst.install("devicemanager")
            srv = HubWebServer(
                ("127.0.0.1", 0),
                installer=inst,
                admin_users={"u10001"},
                trusted_proxy=True,
                cgi_proxy_token="hub-cgi-tok",
                internal_notification_socket=("127.0.0.1", 0),
            )
            start_test_server(srv)
            try:
                assert srv.auto_updater is not None
                assert srv.internal_notification_server is not None
                srv.auto_updater._last_hub_activity_at = 54321.0
                notif_port = srv.internal_notification_server.server_port
                reporter = HubNotificationReporter(
                    "devicemanager",
                    "设备管家",
                    tcp_address=("127.0.0.1", notif_port),
                )
                try:
                    reporter.upsert("devicemanager:idle-check", title="后台清理", status="running", stage="扫描中")
                    self.assertTrue(reporter.flush(timeout=2.0))
                finally:
                    reporter.close(timeout=2.0)
                self.assertEqual(srv.auto_updater._last_hub_activity_at, 54321.0)
                self.assertTrue(any(i["id"] == "devicemanager:idle-check" for i in srv.notification_center.list_visible()))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_reporter_preserves_backoff_on_progress_and_drops_heartbeat_on_close(self) -> None:
        now = [100.0]
        calls: list[tuple[str, dict[str, object], float]] = []
        call_ev = threading.Event()
        fail_active = [True]

        def fake_transport(action: str, payload: dict[str, object]) -> tuple[bool, dict[str, object] | None]:
            calls.append((action, dict(payload), now[0]))
            call_ev.set()
            if fail_active[0] and payload.get("status") != "succeeded":
                return False, None
            return True, {"ok": True, "alive": True}

        reporter = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            progress_min_interval_sec=0.0,
            retry_backoff_sec=(10.0, 10.0),
            mono_clock=lambda: now[0],
            transport=fake_transport,
        )
        try:
            reporter.upsert("nvr:backoff-1", title="清理失效录像记录", status="running", stage="扫描中", detail="step 1")
            self.assertTrue(call_ev.wait(timeout=2.0))
            deadline = time.monotonic() + 2.0
            while reporter._sending and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(calls), 1)

            # Active progress ticks during backoff must not reset attempts or trigger early retry
            call_ev.clear()
            now[0] = 101.0
            reporter.upsert("nvr:backoff-1", title="清理失效录像记录", status="running", stage="扫描中", detail="step 2")
            now[0] = 102.0
            reporter.upsert("nvr:backoff-1", title="清理失效录像记录", status="running", stage="扫描中", detail="step 3")
            self.assertFalse(call_ev.wait(timeout=0.12))
            self.assertEqual(len(calls), 1)

            # Once backoff elapses, the latest coalesced snapshot is sent
            now[0] = 110.5
            with reporter._cond:
                reporter._cond.notify_all()
            self.assertTrue(call_ev.wait(timeout=2.0))
            deadline = time.monotonic() + 2.0
            while reporter._sending and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][1]["detail"], "step 3")

            # Transitioning to a terminal state overrides active backoff immediately
            call_ev.clear()
            fail_active[0] = False
            now[0] = 111.0
            reporter.upsert(
                "nvr:backoff-1",
                title="清理失效录像记录",
                status="succeeded",
                stage="已完成",
                percent=100,
                detail="done",
            )
            self.assertTrue(call_ev.wait(timeout=2.0))
            self.assertTrue(reporter.flush(timeout=2.0))
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[2][1]["status"], "succeeded")
        finally:
            reporter.close(timeout=2.0)

        # Heartbeat returning alive=False during close() must not re-queue a shutdown re-push
        hb_calls: list[str] = []
        hb_entered = threading.Event()
        release_hb = threading.Event()

        def hb_transport(action: str, payload: dict[str, object]) -> tuple[bool, dict[str, object] | None]:
            hb_calls.append(action)
            if action == "upsert":
                return True, {"ok": True}
            if action == "heartbeat":
                hb_entered.set()
                release_hb.wait(timeout=2.0)
                return True, {"ok": True, "alive": False}
            return True, {"ok": True}

        hb_reporter = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            heartbeat_interval_sec=0.05,
            transport=hb_transport,
        )
        hb_reporter.upsert("nvr:hb-close", title="运行中任务", status="running", stage="扫描中")
        self.assertTrue(hb_entered.wait(timeout=2.0))
        closer = threading.Thread(target=hb_reporter.close, kwargs={"timeout": 2.0})
        closer.start()
        deadline = time.monotonic() + 2.0
        while not hb_reporter._closing and time.monotonic() < deadline:
            time.sleep(0.01)
        release_hb.set()
        closer.join(timeout=2.0)
        self.assertFalse(closer.is_alive())
        self.assertEqual(hb_calls.count("upsert"), 1)

        # wait_delivered must compare against monotonic target_gen and return False if dropped after prior running delivery
        wd_fail_terminal = [False]
        wd_allow_finish = [False]

        def wd_transport(action: str, payload: dict[str, object]) -> tuple[bool, dict[str, object] | None]:
            if payload.get("status") == "interrupted" and wd_fail_terminal[0]:
                return False, None
            if payload.get("status") == "succeeded" and not wd_allow_finish[0]:
                return False, None
            return True, {"ok": True}

        wd_reporter = HubNotificationReporter(
            "nvr",
            "摄像头录像",
            progress_min_interval_sec=0.0,
            retry_backoff_sec=(0.01,),
            transport=wd_transport,
        )
        try:
            gen_run = wd_reporter.upsert("nvr:wd-1", title="清理", status="running", stage="扫描中")
            self.assertTrue(wd_reporter.wait_delivered("nvr:wd-1", timeout=2.0, target_gen=gen_run))
            wd_fail_terminal[0] = True
            gen_int = wd_reporter.upsert("nvr:wd-1", title="清理", status="interrupted", stage="服务重启中断")
            self.assertGreater(gen_int, gen_run)
            self.assertFalse(wd_reporter.wait_delivered("nvr:wd-1", timeout=2.0, target_gen=gen_int))
            # Even with default target_gen, dropped interrupted must stay False (never reuse running's gen)
            self.assertFalse(wd_reporter.wait_delivered("nvr:wd-1", timeout=0.2))
            # Re-enqueue with same ID uses strictly greater monotonic gen and waits properly
            gen_reuse = wd_reporter.upsert("nvr:wd-1", title="清理", status="succeeded", stage="已完成", percent=100)
            self.assertGreater(gen_reuse, gen_int)
            self.assertFalse(wd_reporter.wait_delivered("nvr:wd-1", timeout=0.05, target_gen=gen_reuse))
            wd_allow_finish[0] = True
            gen_reuse2 = wd_reporter.upsert("nvr:wd-1", title="清理", status="succeeded", stage="已完成", percent=100)
            self.assertGreater(gen_reuse2, gen_reuse)
            self.assertTrue(wd_reporter.wait_delivered("nvr:wd-1", timeout=2.0, target_gen=gen_reuse2))
        finally:
            wd_reporter.close(timeout=2.0)

    def test_runtime_dir_0750_preserved_and_bind_failure_closes_hub_server(self) -> None:
        from hub.server import HubUnixWebServer

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            catalog_dir, pub_key, _ = build_sample_catalog(
                work / "repo",
                plugin_id="devicemanager",
                version="1.0.1",
                first_party_socket_bridge=True,
            )
            inst = HubInstaller(catalog_dir, pub_key, "u10001", root=work / "nas", execute_system=False)

            # Bind failure on InternalNotificationServer must still clean up parent ThreadingHTTPServer socket
            from http.server import ThreadingHTTPServer

            with patch("hub.server.InternalNotificationServer", side_effect=OSError("simulated bind failure")), \
                    patch.object(ThreadingHTTPServer, "server_close", autospec=True, wraps=ThreadingHTTPServer.server_close) as close_spy:
                with self.assertRaisesRegex(OSError, "simulated bind failure"):
                    HubWebServer(
                        ("127.0.0.1", 0),
                        installer=inst,
                        admin_users={"u10001"},
                        trusted_proxy=True,
                        cgi_proxy_token="hub-cgi-tok",
                        internal_notification_socket=("127.0.0.1", 0),
                    )
                self.assertEqual(close_spy.call_count, 1)

            if os.name == "posix" and hasattr(socket, "AF_UNIX"):
                runtime_dir = work / "runtime"
                runtime_dir.mkdir(mode=0o750)
                os.chmod(runtime_dir, 0o750)
                with patch.dict(os.environ, {"RUNTIME_DIRECTORY": str(runtime_dir)}):
                    center = NotificationCenter()
                    standalone_sock = runtime_dir / "notifications.sock"
                    standalone_srv = InternalNotificationServer(standalone_sock, center)
                    standalone_srv.start()
                    try:
                        self.assertEqual(stat.S_IMODE(os.lstat(runtime_dir).st_mode), 0o750)
                        self.assertEqual(stat.S_IMODE(os.lstat(standalone_sock).st_mode), 0o600)
                    finally:
                        standalone_srv.stop()

                    hub_sock = runtime_dir / "http.sock"
                    hub_srv = HubUnixWebServer(
                        hub_sock,
                        installer=inst,
                        admin_users={"u10001"},
                        cgi_proxy_token="hub-cgi-tok",
                        socket_group=os.getegid(),
                    )
                    try:
                        self.assertEqual(stat.S_IMODE(os.lstat(runtime_dir).st_mode), 0o750)
                        self.assertEqual(stat.S_IMODE(os.lstat(hub_sock).st_mode), 0o660)
                        self.assertEqual(stat.S_IMODE(os.lstat(runtime_dir / "notifications.sock").st_mode), 0o600)
                    finally:
                        hub_srv.server_close()

                    fail_hub_sock = runtime_dir / "fail-http.sock"
                    with patch("hub.server.InternalNotificationServer", side_effect=OSError("simulated bind failure")):
                        with self.assertRaisesRegex(OSError, "simulated bind failure"):
                            HubUnixWebServer(
                                fail_hub_sock,
                                installer=inst,
                                admin_users={"u10001"},
                                cgi_proxy_token="hub-cgi-tok",
                                socket_group=os.getegid(),
                            )
                    self.assertFalse(fail_hub_sock.exists())
