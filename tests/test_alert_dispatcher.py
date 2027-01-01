"""Unit and integration tests for Hub outbound webhook/SMTP alert dispatcher and routing rules."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from hub import diagnostics_v2
from hub.alert_dispatcher import (
    AlertDispatcher,
    AlertValidationError,
    mask_webhook_url,
    redact_delivery_error,
)
from hub.diagnostics import collect_diagnostics
from hub.installer import HubInstaller
from hub.notification_reporter import HubNotificationReporter
from hub.notifications import InternalNotificationServer, NotificationCenter
from hub.server import HubWebServer
from tests._helpers import FakeClock, build_sample_catalog, json_request, start_test_server


class _RecordingWebhookServer:
    """Local HTTP server that records received webhook requests and optional artificial delay/status."""

    def __init__(self, *, delay_sec: float = 0.0, status_sequence: list[int] | None = None) -> None:
        self.requests: list[dict[str, object]] = []
        self.event = threading.Event()
        self.delay_sec = delay_sec
        self.status_sequence = list(status_sequence) if status_sequence else []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                if outer.delay_sec > 0:
                    time.sleep(outer.delay_sec)
                with outer._lock:
                    status = outer.status_sequence.pop(0) if outer.status_sequence else 200
                    outer.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "raw_body": raw_body,
                            "json": json.loads(raw_body.decode("utf-8")) if raw_body else None,
                        }
                    )
                    outer.event.set()
                resp_body = b'{"errcode":0,"ok":true}' if status == 200 else b"temporary error token=supersecret"
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)

            def log_message(self, format: str, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _fake_public_resolver(host: str, port: int, *args: object, **kwargs: object) -> list[object]:
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


def _patch_pinned_http_to_loopback(target_port: int):
    """Redirect _PinnedHTTPConnection to 127.0.0.1:target_port after SSRF validation succeeds."""
    orig_create = socket.create_connection

    def _redirect(address: tuple[str, int], timeout: float | None = None, *args: object, **kwargs: object):
        if address[0] == "93.184.216.34":
            return orig_create(("127.0.0.1", target_port), timeout)
        return orig_create(address, timeout, *args, **kwargs)

    return patch("hub.alert_dispatcher.socket.create_connection", side_effect=_redirect)


class AlertDispatcherUnitTests(unittest.TestCase):
    def test_persistence_0600_secret_masking_and_preservation_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state" / "notification-alerts.json"
            dispatcher = AlertDispatcher(state_file=state_file)

            ding = dispatcher.create_channel(
                {
                    "name": "钉钉告警",
                    "kind": "dingtalk",
                    "url": "https://oapi.dingtalk.com/robot/send?access_token=ding_secret_tok_12345",
                    "secret": "SEC_my_ding_hmac_secret",
                }
            )
            tg = dispatcher.create_channel(
                {
                    "name": "TG 告警",
                    "kind": "telegram",
                    "botToken": "123456:AA_super_secret_bot_token",
                    "chatId": "-100123456",
                }
            )
            smtp = dispatcher.create_channel(
                {
                    "name": "SMTP 邮件",
                    "kind": "smtp",
                    "host": "smtp.example.com",
                    "port": 587,
                    "security": "starttls",
                    "username": "alerts@example.com",
                    "password": "smtp_secret_password_999",
                    "fromAddress": "alerts@example.com",
                    "toAddresses": ["owner@example.com"],
                }
            )

            # File exists and has 0600 permissions on POSIX.
            self.assertTrue(state_file.is_file())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(state_file.stat().st_mode), 0o600)

            # Public GET representation must mask all secrets and URL query tokens.
            public_json = json.dumps(dispatcher.get_public_settings(), ensure_ascii=False)
            for secret in (
                "ding_secret_tok_12345",
                "SEC_my_ding_hmac_secret",
                "AA_super_secret_bot_token",
                "smtp_secret_password_999",
            ):
                self.assertNotIn(secret, public_json)

            self.assertEqual(ding["maskedUrl"], "https://oapi.dingtalk.com/robot/send?***")
            self.assertTrue(ding["hasSecret"])
            self.assertTrue(tg["hasBotToken"])
            self.assertTrue(smtp["hasPassword"])

            # Updating channel name without re-supplying secrets preserves stored secrets.
            dispatcher.update_channel(ding["id"], {"name": "钉钉运维群", "enabled": False})
            reloaded = AlertDispatcher(state_file=state_file)
            stored_ding = reloaded._channels[ding["id"]]
            self.assertEqual(stored_ding["name"], "钉钉运维群")
            self.assertFalse(stored_ding["enabled"])
            self.assertEqual(stored_ding["secret"], "SEC_my_ding_hmac_secret")
            self.assertIn("ding_secret_tok_12345", stored_ding["url"])

    def test_ssrf_and_header_injection_fail_closed(self) -> None:
        dispatcher = AlertDispatcher(state_file=None)

        # Reject loopback, private, link-local/metadata, and IPv6-mapped loopback on save.
        for bad_url in (
            "http://127.0.0.1:8080/hook",
            "http://localhost/hook",
            "http://[::1]/hook",
            "http://[::ffff:127.0.0.1]/hook",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/hook",
            "http://192.168.1.10/hook",
            "https://user:pass@example.com/hook",
            "ftp://example.com/hook",
        ):
            with self.assertRaises(AlertValidationError) as ctx:
                dispatcher.create_channel({"name": "bad", "kind": "webhook", "url": bad_url})
            self.assertTrue(ctx.exception.code in ("SSRF_BLOCKED", "INVALID_ALERT_CONFIG"))

        # Reject private/loopback SMTP hosts on save.
        for bad_host in ("127.0.0.1", "localhost", "10.0.0.1", "169.254.169.254", "::1"):
            with self.assertRaises(AlertValidationError) as ctx:
                dispatcher.create_channel(
                    {
                        "name": "bad-smtp",
                        "kind": "smtp",
                        "host": bad_host,
                        "port": 587,
                        "fromAddress": "a@example.com",
                        "toAddresses": ["b@example.com"],
                    }
                )
            self.assertEqual(ctx.exception.code, "SSRF_BLOCKED")

        # Reject CRLF header injection.
        with self.assertRaises(AlertValidationError):
            dispatcher.create_channel(
                {
                    "name": "crlf",
                    "kind": "webhook",
                    "url": "https://example.com/hook",
                    "customHeaderName": "X-Test",
                    "customHeaderValue": "ok\r\nX-Injected: evil",
                }
            )

        # Reject DNS resolving to private IP at send time.
        def _resolve_private(host: str, port: int, *args: object, **kwargs: object) -> list[object]:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.99", port))]

        dns_dispatcher = AlertDispatcher(state_file=None, resolver=_resolve_private)
        ch = dns_dispatcher.create_channel(
            {"name": "rebind", "kind": "webhook", "url": "http://rebind.example.com/hook"}
        )
        res = dns_dispatcher.send_test_channel(ch["id"])
        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "SSRF_BLOCKED")
        self.assertIn("内网", res["error"])

    def test_webhook_presets_payloads_and_signatures(self) -> None:
        server = _RecordingWebhookServer()
        try:
            dispatcher = AlertDispatcher(state_file=None, resolver=_fake_public_resolver)
            bark = dispatcher.create_channel(
                {
                    "name": "Bark",
                    "kind": "bark",
                    "url": f"http://hooks.example.com:{server.port}/my_bark_key",
                    "group": "NAS",
                }
            )
            ding = dispatcher.create_channel(
                {
                    "name": "Ding",
                    "kind": "dingtalk",
                    "url": f"http://hooks.example.com:{server.port}/ding?access_token=abc123",
                    "secret": "SEC_test_secret",
                }
            )
            feishu = dispatcher.create_channel(
                {
                    "name": "Feishu",
                    "kind": "feishu",
                    "url": f"http://hooks.example.com:{server.port}/open-apis/bot/v2/hook/secret_hook_id",
                    "secret": "feishu_secret",
                }
            )
            wecom = dispatcher.create_channel(
                {
                    "name": "WeCom",
                    "kind": "wecom",
                    "url": f"http://hooks.example.com:{server.port}/wecom?key=wc_key_123",
                }
            )
            tg = dispatcher.create_channel(
                {
                    "name": "Telegram",
                    "kind": "telegram",
                    "botToken": "9999:AA_test_token",
                    "chatId": "424242",
                    "apiBaseUrl": f"http://hooks.example.com:{server.port}",
                }
            )
            custom = dispatcher.create_channel(
                {
                    "name": "Custom",
                    "kind": "webhook",
                    "url": f"http://hooks.example.com:{server.port}/custom",
                    "secret": "hmac_key_xyz",
                    "customHeaderName": "X-Custom-Auth",
                    "customHeaderValue": "Bearer my-token",
                }
            )

            with _patch_pinned_http_to_loopback(server.port):
                for ch in (bark, ding, feishu, wecom, tg, custom):
                    res = dispatcher.send_test_channel(ch["id"])
                    self.assertTrue(res["ok"], f"{ch['kind']} failed: {res}")

            self.assertEqual(len(server.requests), 6)

            # Bark
            self.assertEqual(server.requests[0]["json"]["group"], "NAS")
            self.assertIn("title", server.requests[0]["json"])

            # DingTalk signed query params
            ding_qs = parse_qs(urlsplit(str(server.requests[1]["path"])).query)
            self.assertIn("timestamp", ding_qs)
            self.assertIn("sign", ding_qs)
            self.assertEqual(server.requests[1]["json"]["msgtype"], "markdown")

            # Feishu signed JSON body
            self.assertIn("timestamp", server.requests[2]["json"])
            self.assertIn("sign", server.requests[2]["json"])
            self.assertEqual(server.requests[2]["json"]["msg_type"], "text")

            # WeCom
            self.assertEqual(server.requests[3]["json"]["msgtype"], "markdown")

            # Telegram
            self.assertEqual(server.requests[4]["path"], "/bot9999:AA_test_token/sendMessage")
            self.assertEqual(server.requests[4]["json"]["chat_id"], "424242")

            # Custom Webhook HMAC-SHA256 + custom header
            custom_req = server.requests[5]
            expected_sig = hmac.new(
                b"hmac_key_xyz", custom_req["raw_body"], hashlib.sha256
            ).hexdigest()
            self.assertEqual(custom_req["headers"]["x-hub-signature-256"], f"sha256={expected_sig}")
            self.assertEqual(custom_req["headers"]["x-custom-auth"], "Bearer my-token")
            self.assertEqual(custom_req["json"]["event"], "hub.notification")
        finally:
            server.close()

    def test_smtp_starttls_and_ssl_delivery(self) -> None:
        dispatcher = AlertDispatcher(state_file=None, resolver=_fake_public_resolver)
        ch_tls = dispatcher.create_channel(
            {
                "name": "SMTP TLS",
                "kind": "smtp",
                "host": "smtp.example.com",
                "port": 587,
                "security": "starttls",
                "username": "user@example.com",
                "password": "pw_secret_value",
                "fromAddress": "user@example.com",
                "toAddresses": ["admin@example.com"],
            }
        )
        ch_ssl = dispatcher.create_channel(
            {
                "name": "SMTP SSL",
                "kind": "smtp",
                "host": "smtp.example.com",
                "port": 465,
                "security": "ssl",
                "username": "user@example.com",
                "password": "pw_secret_value",
                "fromAddress": "user@example.com",
                "toAddresses": ["admin@example.com"],
            }
        )

        mock_smtp_tls = MagicMock()
        mock_smtp_ssl = MagicMock()
        with (
            patch("hub.alert_dispatcher._PinnedSMTP", return_value=mock_smtp_tls) as cls_tls,
            patch("hub.alert_dispatcher._PinnedSMTPSSL", return_value=mock_smtp_ssl) as cls_ssl,
        ):
            res_tls = dispatcher.send_test_channel(ch_tls["id"])
            res_ssl = dispatcher.send_test_channel(ch_ssl["id"])

        self.assertTrue(res_tls["ok"])
        self.assertTrue(res_ssl["ok"])
        cls_tls.assert_called_once()
        mock_smtp_tls.starttls.assert_called_once()
        mock_smtp_tls.login.assert_called_once_with("user@example.com", "pw_secret_value")
        mock_smtp_tls.send_message.assert_called_once()

        cls_ssl.assert_called_once()
        mock_smtp_ssl.login.assert_called_once_with("user@example.com", "pw_secret_value")
        mock_smtp_ssl.send_message.assert_called_once()

    def test_routing_rules_dedup_and_transient_retry(self) -> None:
        server = _RecordingWebhookServer(status_sequence=[500, 200, 200])
        clock = FakeClock(1_700_000_000.0)
        try:
            dispatcher = AlertDispatcher(
                state_file=None,
                wall_clock=clock,
                monotonic_clock=clock,
                dedup_cooldown_sec=120.0,
                retry_backoff_secs=(0.05, 0.1),
                resolver=_fake_public_resolver,
            )
            ch_phone = dispatcher.create_channel(
                {"name": "Phone", "kind": "webhook", "url": f"http://hooks.example.com:{server.port}/phone"}
            )
            ch_mail = dispatcher.create_channel(
                {"name": "Mail", "kind": "webhook", "url": f"http://hooks.example.com:{server.port}/mail"}
            )
            dispatcher.create_rule(
                {
                    "name": "Failed to phone",
                    "statuses": ["failed", "interrupted"],
                    "sources": ["all"],
                    "channelIds": [ch_phone["id"]],
                }
            )
            dispatcher.create_rule(
                {
                    "name": "Hub succeeded to mail",
                    "statuses": ["succeeded"],
                    "sources": ["hub"],
                    "channelIds": [ch_mail["id"]],
                }
            )

            center = NotificationCenter(
                wall_clock=clock,
                on_terminal_event=dispatcher.enqueue_notification,
            )
            with _patch_pinned_http_to_loopback(server.port):
                dispatcher.start()
                try:
                    # 1) Plugin failure -> routed ONLY to Phone, first attempt gets 500, retry gets 200.
                    center.upsert(
                        {
                            "id": "dockerctl:op:pull-fail",
                            "ownerPluginId": "dockerctl",
                            "ownerLabel": "Docker 控制台",
                            "title": "拉取镜像失败",
                            "status": "failed",
                            "error": "network timeout",
                        }
                    )
                    deadline = time.monotonic() + 3.0
                    while len(server.requests) < 2 and time.monotonic() < deadline:
                        clock.advance(0.05)
                        time.sleep(0.02)
                    self.assertEqual(len(server.requests), 2)
                    self.assertEqual(server.requests[0]["path"], "/phone")
                    self.assertEqual(server.requests[1]["path"], "/phone")

                    # 2) Duplicate failed event for same notification ID within cooldown -> suppressed.
                    center.upsert(
                        {
                            "id": "dockerctl:op:pull-fail",
                            "ownerPluginId": "dockerctl",
                            "ownerLabel": "Docker 控制台",
                            "title": "拉取镜像失败",
                            "status": "running",
                        }
                    )
                    center.upsert(
                        {
                            "id": "dockerctl:op:pull-fail",
                            "ownerPluginId": "dockerctl",
                            "ownerLabel": "Docker 控制台",
                            "title": "拉取镜像失败",
                            "status": "failed",
                        }
                    )
                    time.sleep(0.1)
                    self.assertEqual(len(server.requests), 2)

                    # 3) Hub succeeded -> routed ONLY to Mail; plugin succeeded -> not routed.
                    center.upsert(
                        {
                            "id": "nvr:export:ok",
                            "ownerPluginId": "nvr",
                            "ownerLabel": "摄像头录像",
                            "title": "导出完成",
                            "status": "succeeded",
                        }
                    )
                    center.upsert_hub_notification(
                        {
                            "id": "hub:batch:1",
                            "title": "批量更新完成",
                            "status": "succeeded",
                        }
                    )
                    deadline = time.monotonic() + 3.0
                    while len(server.requests) < 3 and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertEqual(len(server.requests), 3)
                    self.assertEqual(server.requests[2]["path"], "/mail")
                finally:
                    dispatcher.stop()
        finally:
            server.close()

    def test_slow_endpoint_never_blocks_notification_upsert_or_unix_socket(self) -> None:
        slow_server = _RecordingWebhookServer(delay_sec=1.5)
        with tempfile.TemporaryDirectory() as tmp:
            sock_path = Path(tmp) / "notifications.sock"
            try:
                dispatcher = AlertDispatcher(state_file=None, resolver=_fake_public_resolver)
                ch = dispatcher.create_channel(
                    {"name": "Slow", "kind": "webhook", "url": f"http://hooks.example.com:{slow_server.port}/slow"}
                )
                dispatcher.create_rule(
                    {
                        "name": "All failures",
                        "statuses": ["failed"],
                        "sources": ["all"],
                        "channelIds": [ch["id"]],
                    }
                )
                center = NotificationCenter(on_terminal_event=dispatcher.enqueue_notification)
                internal_server = InternalNotificationServer(sock_path, center=center)
                with _patch_pinned_http_to_loopback(slow_server.port):
                    dispatcher.start()
                    internal_server.start()
                    try:
                        t0 = time.monotonic()
                        center.upsert(
                            {
                                "id": "hub:op:slow-1",
                                "ownerPluginId": "hub",
                                "title": "更新失败",
                                "status": "failed",
                                "error": "boom",
                            }
                        )
                        reporter = HubNotificationReporter(
                            owner_plugin_id="dockerctl",
                            owner_label="Docker 控制台",
                            socket_path=sock_path,
                        )
                        reporter.upsert(
                            "dockerctl:op:slow-2",
                            title="容器启动失败",
                            status="failed",
                            error="exit 1",
                        )
                        self.assertTrue(reporter.flush(timeout=1.0))
                        reporter.close(timeout=1.0)
                        elapsed = time.monotonic() - t0
                        # Both direct upsert and Unix socket reporting must complete far faster than 1.5s webhook delay.
                        self.assertLess(elapsed, 0.5)
                    finally:
                        internal_server.stop()
                        dispatcher.stop()
            finally:
                slow_server.close()

    def test_redaction_helpers_mask_tokens_and_urls(self) -> None:
        raw = "HTTP 500 at https://oapi.dingtalk.com/robot/send?access_token=topsecret999 password=my_pw"
        redacted = redact_delivery_error(raw, extra_secrets=("topsecret999", "my_pw"))
        self.assertNotIn("topsecret999", redacted)
        self.assertNotIn("my_pw", redacted)
        self.assertEqual(mask_webhook_url("https://api.day.app/MyPrivateKey123", kind="bark"), "https://api.day.app/***")
        self.assertEqual(
            mask_webhook_url("https://open.feishu.cn/open-apis/bot/v2/hook/abc123def456", kind="feishu"),
            "https://open.feishu.cn/open-apis/bot/v2/hook/***",
        )

    def test_stop_timeout_keeps_live_worker_and_start_does_not_duplicate(self) -> None:
        dispatcher = AlertDispatcher(state_file=None)
        entered = threading.Event()
        release = threading.Event()
        second_entered = threading.Event()
        started_count = 0

        def fake_worker_loop() -> None:
            nonlocal started_count
            started_count += 1
            if started_count == 1:
                entered.set()
                release.wait(timeout=5.0)
            else:
                second_entered.set()

        with patch.object(dispatcher, "_worker_loop", side_effect=fake_worker_loop):
            dispatcher.start()
            self.assertTrue(entered.wait(timeout=2.0))
            first_worker = dispatcher._worker_thread
            self.assertIsNotNone(first_worker)
            assert first_worker is not None
            self.assertTrue(first_worker.is_alive())
            self.assertEqual(started_count, 1)

            # Stop times out while worker is still alive: reference must remain intact.
            dispatcher.stop(timeout=0.02)
            self.assertTrue(first_worker.is_alive())
            self.assertIs(dispatcher._worker_thread, first_worker)

            # Calling start() while the old worker is still alive must not spawn a second worker.
            dispatcher.start()
            self.assertIs(dispatcher._worker_thread, first_worker)
            self.assertEqual(started_count, 1)

            # Once the old worker exits, stop() clears the reference and a later start() can spawn a fresh worker.
            release.set()
            dispatcher.stop(timeout=2.0)
            self.assertFalse(first_worker.is_alive())
            self.assertIsNone(dispatcher._worker_thread)

            dispatcher.start()
            self.assertTrue(second_entered.wait(timeout=2.0))
            self.assertEqual(started_count, 2)
            self.assertIsNot(dispatcher._worker_thread, first_worker)
            dispatcher.stop(timeout=2.0)
            self.assertIsNone(dispatcher._worker_thread)


class AlertDispatcherHttpAndDiagnosticsTests(unittest.TestCase):
    def test_http_endpoints_auth_csrf_crud_test_and_diagnostics_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nas"
            catalog_dir, pub_key, _ = build_sample_catalog(Path(tmp) / "catalog")
            installer = HubInstaller(
                catalog_dir,
                pub_key,
                "u10001",
                root=root,
                execute_system=False,
            )
            server = HubWebServer(
                ("127.0.0.1", 0),
                installer=installer,
                admin_users={"u10001"},
                trusted_proxy=True,
                cgi_proxy_token="test-proxy-token",
            )
            start_test_server(server)
            webhook = _RecordingWebhookServer()
            try:
                base = f"http://127.0.0.1:{server.server_port}/plugin/10001/pluginhub"
                proxy_headers = {
                    "X-Xiaomi-Authenticated-User": "u10001",
                    "X-Xiaomi-Proxy-Token": "test-proxy-token",
                }

                # Unauthenticated GET /api/notifications/settings must fail with 401.
                status_unauth, _, _ = json_request(urllib.request.urlopen, f"{base}/api/notifications/settings")
                self.assertEqual(status_unauth, 401)

                # Bootstrap trusted session via GET /api/notifications.
                st_boot, boot_body, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications",
                    headers=proxy_headers,
                )
                self.assertEqual(st_boot, 200)
                session_tok = boot_body["sessionToken"]
                csrf_tok = boot_body["csrfToken"]

                # Mutation without CSRF token must fail with 403.
                st_nocsrf, _, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/channels/create",
                    {"name": "NoCSRF", "kind": "bark", "url": "https://api.day.app/secretkey"},
                    headers={**proxy_headers, "X-Hub-Session": session_tok},
                    method="POST",
                )
                self.assertEqual(st_nocsrf, 403)

                auth_headers = {
                    **proxy_headers,
                    "X-Hub-Session": session_tok,
                    "X-CSRF-Token": csrf_tok,
                }

                # Create webhook channel and SMTP channel.
                server.alert_dispatcher._resolver = _fake_public_resolver
                st_create, created, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/channels/create",
                    {
                        "name": "测试 Webhook",
                        "kind": "webhook",
                        "url": f"http://hooks.example.com:{webhook.port}/notify?token=query_secret_abc",
                        "secret": "webhook_hmac_secret_xyz",
                    },
                    headers=auth_headers,
                    method="POST",
                )
                self.assertEqual(st_create, 200, created)
                ch_id = created["channel"]["id"]
                self.assertNotIn("query_secret_abc", json.dumps(created))
                self.assertNotIn("webhook_hmac_secret_xyz", json.dumps(created))

                # SSRF target via HTTP API returns 400 SSRF_BLOCKED.
                st_ssrf, ssrf_body, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/channels/create",
                    {"name": "Bad", "kind": "webhook", "url": "http://127.0.0.1:9999/steal"},
                    headers=auth_headers,
                    method="POST",
                )
                self.assertEqual(st_ssrf, 400)
                self.assertEqual(ssrf_body["errorCode"], "SSRF_BLOCKED")

                # Synchronous test-send via HTTP API.
                with _patch_pinned_http_to_loopback(webhook.port):
                    st_test, test_body, _ = json_request(
                        urllib.request.urlopen,
                        f"{base}/api/notifications/channels/test",
                        {"channelId": ch_id},
                        headers=auth_headers,
                        method="POST",
                    )
                self.assertEqual(st_test, 200, test_body)
                self.assertTrue(test_body["result"]["ok"])
                self.assertEqual(len(webhook.requests), 1)

                # Create routing rule via HTTP API.
                st_rule, rule_body, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/rules/create",
                    {
                        "name": "失败告警",
                        "statuses": ["failed"],
                        "sources": ["hub"],
                        "channelIds": [ch_id],
                    },
                    headers=auth_headers,
                    method="POST",
                )
                self.assertEqual(st_rule, 200, rule_body)
                rule_id = rule_body["rule"]["id"]

                # GET /api/notifications/settings returns masked channel + rule + availableSources.
                st_get, settings_body, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/settings",
                    headers={**proxy_headers, "X-Hub-Session": session_tok},
                )
                self.assertEqual(st_get, 200)
                self.assertEqual(len(settings_body["channels"]), 1)
                self.assertEqual(len(settings_body["rules"]), 1)
                self.assertNotIn("query_secret_abc", json.dumps(settings_body))
                self.assertNotIn("webhook_hmac_secret_xyz", json.dumps(settings_body))

                # Diagnostics v1 JSON and v2 ZIP must NEVER contain channel secrets or notification-alerts.json.
                diag_v1 = collect_diagnostics(installer=installer, include_logs=False)
                diag_v1_text = json.dumps(diag_v1, ensure_ascii=False)
                self.assertNotIn("query_secret_abc", diag_v1_text)
                self.assertNotIn("webhook_hmac_secret_xyz", diag_v1_text)

                zip_path = Path(tmp) / "diag.zip"
                with diagnostics_v2.capture_diagnostics(
                    installer=installer,
                    scope="all",
                    plugin_ids=[],
                    window_minutes=60,
                ) as (report, spool, work):
                    with diagnostics_v2.build_zip(report, spool, work) as source:
                        zip_path.write_bytes(source.read())
                with zipfile.ZipFile(zip_path, "r") as zf:
                    names = zf.namelist()
                    self.assertFalse(any("notification-alerts" in n for n in names))
                    for name in names:
                        content = zf.read(name).decode("utf-8", errors="ignore")
                        self.assertNotIn("query_secret_abc", content)
                        self.assertNotIn("webhook_hmac_secret_xyz", content)

                # Delete rule & channel.
                st_del_r, _, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/rules/delete",
                    {"id": rule_id},
                    headers=auth_headers,
                    method="POST",
                )
                self.assertEqual(st_del_r, 200)
                st_del_c, _, _ = json_request(
                    urllib.request.urlopen,
                    f"{base}/api/notifications/channels/delete",
                    {"id": ch_id},
                    headers=auth_headers,
                    method="POST",
                )
                self.assertEqual(st_del_c, 200)
            finally:
                webhook.close()
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
