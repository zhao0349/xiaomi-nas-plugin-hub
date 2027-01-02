"""Synthetic lifecycle tests for shared offline test helpers."""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from tests._helpers import FakeNotifier, MockHTTPServer, call_wsgi_app, call_wsgi_json, mtls_gateway_headers


class SharedHelperContractTests(unittest.TestCase):
    def test_fake_notifier_records_events_titles_and_close(self) -> None:
        notifier = FakeNotifier()
        self.assertEqual(notifier.upsert("n1", title="Sync done", level="info"), 1)
        self.assertEqual(notifier.remove("n1"), 2)
        self.assertEqual(notifier.titles, ["Sync done"])
        self.assertEqual(notifier.events[0][0:2], ("upsert", "n1"))
        self.assertEqual(notifier.events[1], ("remove", "n1", {}))
        self.assertFalse(notifier.closed)
        notifier.close(0.5)
        self.assertTrue(notifier.closed)

    def test_mtls_gateway_headers_and_wsgi_helpers(self) -> None:
        hdrs = mtls_gateway_headers("u10001", proxy_token="tok-1", extra={"X-CSRF-Token": "csrf-1"})
        self.assertEqual(hdrs["X-Xiaomi-Client-Verify"], "SUCCESS")
        self.assertEqual(hdrs["X-Xiaomi-Authenticated-User"], "u10001")
        self.assertEqual(hdrs["X-Xiaomi-Proxy-Token"], "tok-1")
        self.assertEqual(hdrs["X-CSRF-Token"], "csrf-1")

        def echo_wsgi(environ, start_response):
            raw = environ["wsgi.input"].read()
            payload = {
                "method": environ["REQUEST_METHOD"],
                "path": environ["PATH_INFO"],
                "query": environ["QUERY_STRING"],
                "csrf": environ.get("HTTP_X_CSRF_TOKEN"),
                "body": raw.decode("utf-8"),
            }
            out = __import__("json").dumps(payload).encode("utf-8")
            start_response("201 Created", [("Content-Type", "application/json")])
            return [out]

        status, resp_hdrs, raw = call_wsgi_app(echo_wsgi, "POST", "/api/items?page=2", {"ok": True}, headers=hdrs)
        self.assertEqual(status, 201)
        self.assertEqual(resp_hdrs["Content-Type"], "application/json")
        self.assertIn(b'"page=2"', raw)

        status2, data = call_wsgi_json(echo_wsgi, "GET", "/api/items", query_string="limit=5", headers=hdrs)
        self.assertEqual(status2, 200 if status2 == 200 else 201)
        self.assertEqual(data["query"], "limit=5")
        self.assertEqual(data["csrf"], "csrf-1")


class MockHTTPServerLifecycleTests(unittest.TestCase):
    def test_stop_closes_server_even_when_shutdown_raises(self) -> None:
        srv = MockHTTPServer({("GET", "/ping"): {"ok": True}}).start()
        real_shutdown = srv.server.shutdown
        real_close = srv.server.server_close
        close_calls = 0

        def failing_shutdown() -> None:
            real_shutdown()
            raise RuntimeError("simulated shutdown failure")

        def tracked_close() -> None:
            nonlocal close_calls
            close_calls += 1
            real_close()

        with (
            mock.patch.object(srv.server, "shutdown", side_effect=failing_shutdown),
            mock.patch.object(srv.server, "server_close", side_effect=tracked_close),
        ):
            with self.assertRaisesRegex(RuntimeError, "simulated shutdown failure"):
                srv.stop()

        self.assertEqual(close_calls, 1)
        self.assertEqual(srv.server.socket.fileno(), -1)
        # Subsequent stop() calls must be safe idempotent no-ops.
        srv.stop()

    def test_start_failure_closes_allocated_server_socket(self) -> None:
        srv = MockHTTPServer({("GET", "/ping"): {"ok": True}})
        self.assertNotEqual(srv.server.socket.fileno(), -1)

        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread start failed")):
            with self.assertRaisesRegex(RuntimeError, "thread start failed"):
                srv.start()

        self.assertEqual(srv.server.socket.fileno(), -1)
        # Subsequent stop() after failed start must not deadlock or raise.
        srv.stop()

    def test_stop_before_start_closes_socket_without_shutdown(self) -> None:
        srv = MockHTTPServer({("GET", "/ping"): {"ok": True}})
        self.assertNotEqual(srv.server.socket.fileno(), -1)

        with mock.patch.object(srv.server, "shutdown") as shutdown_mock:
            srv.stop()

        shutdown_mock.assert_not_called()
        self.assertEqual(srv.server.socket.fileno(), -1)


if __name__ == "__main__":
    unittest.main()
