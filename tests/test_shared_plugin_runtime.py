"""Unit tests for shared/plugin_runtime/* helpers."""

from __future__ import annotations

import argparse
import http.client
import ipaddress
import json
import logging
import os
import socket
import socketserver
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from unittest import mock

from shared.plugin_runtime import atomic_io, cli_runner, http_server, logging_helpers, transport


class AtomicIoTest(unittest.TestCase):
    def test_atomic_write_private_bytes_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_target = root / "secret.bin"
            atomic_io.atomic_write_private_bytes(raw_target, b"hello-secret")
            self.assertEqual(raw_target.read_bytes(), b"hello-secret")
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(raw_target.stat().st_mode), 0o600)

            json_target = root / "state.json"
            atomic_io.atomic_write_private_json(json_target, {"ok": True, "count": 3})
            loaded = json.loads(json_target.read_text(encoding="utf-8"))
            self.assertEqual(loaded, {"ok": True, "count": 3})
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(json_target.stat().st_mode), 0o600)

    def test_atomic_write_refuses_symlink_target(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX symlink test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.txt"
            real.write_text("original", encoding="utf-8")
            link = root / "link.txt"
            link.symlink_to(real)
            with self.assertRaises(OSError):
                atomic_io.atomic_write_private_bytes(link, b"overwrite")
            self.assertEqual(real.read_text(encoding="utf-8"), "original")


class LoggingHelpersTest(unittest.TestCase):
    def test_sanitize_route_path_and_fallback_when_log_utils_missing(self) -> None:
        self.assertEqual(logging_helpers.sanitize_route_path("/api/status?token=abc"), "/api/status")
        with mock.patch.object(logging_helpers, "get_log_utils", return_value=None):
            self.assertIsNone(logging_helpers.get_service_logger("demo"))
            self.assertEqual(logging_helpers.sanitize_route_path("/api/x?a=1"), "/")
            # Should silently no-op without raising
            logging_helpers.log_service_event("demo", logging.INFO, "test_event", ok=True)


class TransportTest(unittest.TestCase):
    def test_ssrf_ip_classification(self) -> None:
        self.assertTrue(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("127.0.0.1")))
        self.assertTrue(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("10.0.0.1")))
        self.assertTrue(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("169.254.169.254")))
        self.assertTrue(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("::1")))
        self.assertTrue(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("::ffff:127.0.0.1")))
        self.assertFalse(transport.is_forbidden_ssrf_ip(ipaddress.ip_address("93.184.216.34")))

    def test_no_redirect_handler_blocks_redirect(self) -> None:
        handler = transport.NoRedirectHandler()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://example.invalid/"))

    def test_unix_http_connection(self) -> None:
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("AF_UNIX not supported")

        class _PingHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b'{"pong":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        class _UnixServer(socketserver.UnixStreamServer):
            allow_reuse_address = True

        with tempfile.TemporaryDirectory() as tmp:
            sock_path = os.path.join(tmp, "test.sock")
            server = _UnixServer(sock_path, _PingHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = transport.UnixHTTPConnection(sock_path, timeout=3.0)
                conn.request("GET", "/ping")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8")), {"pong": True})
                conn.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2.0)


class CliRunnerTest(unittest.TestCase):
    def test_normalize_owner_uid_and_resolve_cli_port(self) -> None:
        self.assertEqual(cli_runner.normalize_owner_uid(" 10001 "), "u10001")
        self.assertEqual(cli_runner.normalize_owner_uid("u10001"), "u10001")
        self.assertEqual(cli_runner.normalize_owner_uid(None), "u10001")
        parser = argparse.ArgumentParser()
        self.assertEqual(cli_runner.resolve_cli_port(parser, 18080, default_port=18080), 18080)
        with self.assertRaises(SystemExit):
            cli_runner.resolve_cli_port(parser, 70000, default_port=18080)

    def test_serve_dual_server_exit_stack_closes_first_server_if_second_fails(self) -> None:
        closed: list[str] = []

        class _FakeServer:
            def __init__(self, name: str) -> None:
                self.name = name

            def shutdown(self) -> None:
                return

            def server_close(self) -> None:
                closed.append(self.name)

            def serve_forever(self, poll_interval: float = 0.2) -> None:
                return

        def _build_unix() -> _FakeServer:
            return _FakeServer("unix")

        def _build_health() -> _FakeServer:
            raise RuntimeError("bind failed")

        with self.assertRaises(RuntimeError):
            cli_runner.serve_dual_or_single_http_server(
                use_unix_socket=True,
                health_thread_name="test-health",
                build_unix_gateway=_build_unix,
                build_tcp_health=_build_health,
                build_tcp_single=lambda: _FakeServer("tcp"),
            )
        self.assertEqual(closed, ["unix"])

    def test_serve_single_tcp_server_runs_and_closes(self) -> None:
        events: list[str] = []

        class _FakeServer:
            def shutdown(self) -> None:
                events.append("shutdown")

            def server_close(self) -> None:
                events.append("close")

            def serve_forever(self, poll_interval: float = 0.2) -> None:
                events.append("serve")

        rc = cli_runner.serve_dual_or_single_http_server(
            use_unix_socket=False,
            health_thread_name="test-health",
            build_unix_gateway=lambda: _FakeServer(),
            build_tcp_health=lambda: _FakeServer(),
            build_tcp_single=lambda: _FakeServer(),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(events, ["serve", "close"])


class SharedHttpServerTest(unittest.TestCase):
    def test_health_and_unauthorized_rejection(self) -> None:
        class _Handler(http_server.SharedPluginRequestHandlerMixin, BaseHTTPRequestHandler):
            service_log_name = "test-shared"

            def do_GET(self) -> None:
                if self.path == "/health":
                    self._send_json(200, {"ok": True})
                    return
                if not self._is_trusted_client():
                    self._send_json(403, {"error": "forbidden"})
                    return
                self._send_json(200, {"secret": True})

            def log_message(self, format: str, *args: object) -> None:
                return

        server = http_server.SharedPluginHTTPServer(
            ("127.0.0.1", 0),
            _Handler,
            plugin_id="test-plugin",
            dev=False,
            user_id="owner-1",
            proxy_token="tok-secret",
        )
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(json.loads(resp.read().decode("utf-8")), {"ok": True})

            conn.request("GET", "/api/private")
            resp2 = conn.getresponse()
            self.assertEqual(resp2.status, 403)
            resp2.read()
            conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
