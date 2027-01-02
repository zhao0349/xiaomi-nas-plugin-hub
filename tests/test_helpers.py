"""Synthetic lifecycle tests for shared offline test helpers."""

from __future__ import annotations

import threading
import unittest
from unittest import mock

from tests._helpers import MockHTTPServer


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
