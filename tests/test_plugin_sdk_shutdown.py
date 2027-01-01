"""Exercise real SDK worker draining and legacy atexit hooks in child processes."""

from contextlib import contextmanager
from pathlib import Path
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest.mock import patch

from plugin_sdk import runtime as sdk_runtime
from plugin_sdk.cli import service_unit


_BACKEND = '''
import atexit
from concurrent.futures import ThreadPoolExecutor
import os
import threading
from pathlib import Path
import time

root = Path(os.environ["XMHUB_PLUGIN_ROOT"])

def record(event):
    with (root / "events").open("a") as stream:
        stream.write(event + "\\n")

atexit.register(record, "cleanup")

def failing_close():
    raise RuntimeError("synthetic callback failure")

if os.environ["SDK_TEST_FAIL_CLOSE"] == "1":
    # Python must still run hooks registered earlier.
    atexit.register(failing_close)

if os.environ["SDK_TEST_SHUTDOWN"] == "pool":
    gate = threading.Event()
    pool = ThreadPoolExecutor(max_workers=1)
    def worker():
        record("worker-start")
        gate.wait(60)
        record("worker-finished")
    pool.submit(worker)
    while not (root / "events").exists() or "worker-start" not in (root / "events").read_text():
        time.sleep(0.01)

    def shutdown():
        record("shutdown")
        gate.set()
        pool.shutdown(wait=True)
        record("shutdown-done")

elif os.environ["SDK_TEST_SHUTDOWN"] == "begin":
    def begin_shutdown():
        record("begin")
        (root / "finish-request").touch()

    def shutdown():
        record("shutdown")
        return False

elif os.environ["SDK_TEST_SHUTDOWN"] == "fail":
    def shutdown():
        record("shutdown")
        raise RuntimeError("synthetic-secret-in-shutdown-error")

if os.environ["SDK_TEST_INIT_GATE"] == "1":
    record("importing")
    while not (root / "finish-import").exists():
        time.sleep(0.01)

def application(environ, start_response):
    if environ["wsgi.multithread"] is not True:
        raise AssertionError("threaded request reported as single-threaded")
    record("request-start")
    deadline = time.monotonic() + 8
    while not (root / "finish-request").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    record("request-finished")
    start_response("200 OK", [("Content-Length", "2")])
    return [b"ok"]
'''

# Run the same packaged runtime on a real loopback listener when the test
# executor prohibits AF_UNIX. No HTTP lifecycle or signal logic is mocked.
_TCP_LAUNCHER = '''
from pathlib import Path
import socket
import sdk_http

class TcpForTest(sdk_http.UnixServer):
    def __init__(self, path, handler):
        self.address_family = socket.AF_INET
        super().__init__(("127.0.0.1", 0), handler)
        Path(path).write_text(str(self.socket.getsockname()[1]))

sdk_http.UnixServer = TcpForTest
sdk_http.main()
'''


class PluginSdkInterruptTests(unittest.TestCase):
    def test_keyboard_interrupt_begins_shutdown_before_draining(self):
        events = []

        class InterruptedServer:
            def handle_request(self):
                raise KeyboardInterrupt

        @contextmanager
        def create_server(backend, defer_update):
            server = InterruptedServer()
            try:
                yield server
            finally:
                self.assertTrue(server.stopping)
                events.append("drain")

        hooks = (None, None, lambda: events.append("begin"), lambda: events.append("shutdown"))
        with (patch.object(sdk_runtime, "load_backend", return_value=hooks),
              patch.object(signal, "signal", side_effect=ValueError)):
            sdk_runtime.run_server("demo", Path("."), create_server)
        self.assertEqual(events, ["begin", "drain", "shutdown"])


@unittest.skipUnless(os.name == "posix", "requires POSIX subprocess signals")
class PluginSdkShutdownTests(unittest.TestCase):
    def _wait_for(self, predicate, message):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(0.01)

    @staticmethod
    def _events(root):
        path = root / "events"
        return path.read_text().splitlines() if path.exists() else []

    @contextmanager
    def _process(self, *, unix=False, fail_close=False, init_gate=False, shutdown=""):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            (root / "backend").mkdir()
            (root / "backend/app.py").write_text(textwrap.dedent(_BACKEND), encoding="utf-8")
            shutil.copyfile(sdk_runtime.__file__, root / "sdk_http.py")
            (root / "serve.py").write_text(textwrap.dedent(_TCP_LAUNCHER), encoding="utf-8")
            (root / "gateway-proxy-token").write_text("synthetic-token")
            path = root / "listen.sock"
            proc = subprocess.Popen(
                [sys.executable, str(root / ("sdk_http.py" if unix else "serve.py"))],
                cwd=root,
                env={**os.environ, "XMHUB_PLUGIN_ID": "demo", "XMHUB_PLUGIN_ROOT": str(root),
                     "XMHUB_PLUGIN_SOCKET": str(path), "NAS_USER_ID": "u10001",
                     "SDK_TEST_FAIL_CLOSE": "1" if fail_close else "0",
                     "SDK_TEST_INIT_GATE": "1" if init_gate else "0",
                     "SDK_TEST_SHUTDOWN": shutdown},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                yield root, path, proc
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.communicate(timeout=5)

    @staticmethod
    def _connect(path, unix):
        if not unix:
            return socket.create_connection(("127.0.0.1", int(path.read_text())), timeout=2)
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(2)
            sock.connect(str(path))
        except BaseException:
            sock.close()
            raise
        return sock

    def _closed(self, path, unix):
        try:
            with self._connect(path, unix):
                return False
        except ConnectionRefusedError:
            return True

    def _wait_listening(self, path, proc, unix):
        self._wait_for(lambda: path.exists() or proc.poll() is not None, "SDK did not bind listener")
        self.assertIsNone(proc.poll(), "SDK exited before binding listener")
        if not unix:
            self._wait_for(lambda: bool(path.read_text()), "missing test port")
        self._wait_for(lambda: not self._closed(path, unix), "listener did not activate")

    def _exercise_drain(self, *, unix=False):
        with self._process(unix=unix, fail_close=True) as (root, path, proc):
            self._wait_listening(path, proc, unix)
            with self._connect(path, unix) as client:
                client.sendall(
                    b"POST /plugin/u10001/demo/api/hold HTTP/1.0\r\n"
                    b"Host: localhost\r\nContent-Length: 0\r\n"
                    b"X-Xiaomi-Authenticated-User: u10001\r\n"
                    b"X-Xiaomi-Proxy-Token: synthetic-token\r\n\r\n"
                )
                self._wait_for(lambda: "request-start" in self._events(root), "backend did not accept request")
                proc.send_signal(signal.SIGTERM)
                self._wait_for(lambda: self._closed(path, unix), "listener still accepting after stop")
                proc.send_signal(signal.SIGTERM)
                proc.send_signal(signal.SIGINT)
                self.assertEqual(self._events(root), ["request-start"])
                self.assertIsNone(proc.poll(), "active request did not drain")
                (root / "finish-request").touch()
                with client.makefile("rb") as body:
                    self.assertTrue(body.read().endswith(b"ok"))
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(self._events(root), ["request-start", "request-finished", "cleanup"])
            self.assertIn(b"synthetic callback failure", stderr)
            self.assertIn(b"event=service_stopped", stderr)

    def test_sigterm_drains_existing_request_and_legacy_atexit_even_with_repeated_signals(self):
        self._exercise_drain()

    def test_real_unix_socket_drains(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("Unix sockets unavailable")
        try:
            with socket.socket(socket.AF_UNIX):
                pass
        except PermissionError:
            self.skipTest("test environment prevents Unix socket creation")
        self._exercise_drain(unix=True)

    def test_sigterm_during_backend_initialization_does_not_start_listener(self):
        with self._process(init_gate=True, shutdown="pool") as (root, path, proc):
            self._wait_for(lambda: "importing" in self._events(root), "backend did not begin importing")
            proc.send_signal(signal.SIGTERM)
            (root / "finish-import").touch()
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertFalse(path.exists())
            self.assertEqual(self._events(root), [
                "worker-start", "importing", "shutdown", "worker-finished", "shutdown-done", "cleanup"
            ])

    def test_sigint_idle_and_no_callbacks_new_api_required(self):
        with self._process() as (root, path, proc):
            self._wait_listening(path, proc, False)
            proc.send_signal(signal.SIGINT)
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(self._events(root), ["cleanup"])

    def test_explicit_shutdown_runs_before_interpreter_waits_for_thread_pool(self):
        with self._process(shutdown="pool") as (root, path, proc):
            self._wait_listening(path, proc, False)
            self._wait_for(lambda: "worker-start" in self._events(root), "executor not running")
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(self._events(root), [
                "worker-start", "shutdown", "worker-finished", "shutdown-done", "cleanup"
            ])

    def test_shutdown_failure_does_not_block_legacy_cleanup_or_log_exception_text(self):
        with self._process(shutdown="fail") as (root, path, proc):
            self._wait_listening(path, proc, False)
            proc.send_signal(signal.SIGTERM)
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(self._events(root), ["shutdown", "cleanup"])
            self.assertIn(b"event=backend_shutdown_failed exc_type=RuntimeError", stderr)
            self.assertNotIn(b"synthetic-secret-in-shutdown-error", stderr)

    def test_early_shutdown_hook_releases_inflight_request_before_final_cleanup(self):
        with self._process(shutdown="begin") as (root, path, proc):
            self._wait_listening(path, proc, False)
            with self._connect(path, False) as client:
                client.sendall(
                    b"POST /plugin/u10001/demo/api/hold HTTP/1.0\r\n"
                    b"Host: localhost\r\nContent-Length: 0\r\n"
                    b"X-Xiaomi-Authenticated-User: u10001\r\n"
                    b"X-Xiaomi-Proxy-Token: synthetic-token\r\n\r\n"
                )
                self._wait_for(lambda: "request-start" in self._events(root), "request not accepted")
                proc.send_signal(signal.SIGTERM)
                with client.makefile("rb") as body:
                    self.assertTrue(body.read().endswith(b"ok"))
            _, stderr = proc.communicate(timeout=5)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(self._events(root), ["request-start", "begin", "request-finished", "shutdown", "cleanup"])
            self.assertIn(b"event=service_stopped clean=false", stderr)

    def test_force_killed_during_hung_request_does_not_claim_cleanup(self):
        with self._process(shutdown="fail") as (root, path, proc):
            self._wait_listening(path, proc, False)
            with self._connect(path, False) as client:
                client.sendall(
                    b"POST /plugin/u10001/demo/api/hold HTTP/1.0\r\n"
                    b"Host: localhost\r\nContent-Length: 0\r\n"
                    b"X-Xiaomi-Authenticated-User: u10001\r\n"
                    b"X-Xiaomi-Proxy-Token: synthetic-token\r\n\r\n"
                )
                self._wait_for(lambda: "request-start" in self._events(root), "request not accepted")
                proc.send_signal(signal.SIGTERM)
                self._wait_for(lambda: self._closed(path, False), "listener still open")
                self.assertEqual(self._events(root), ["request-start"])
                self.assertIsNone(proc.poll())
                # Reproduce a stop deadline expiring on this isolated child only.
                proc.kill()
                _, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, -signal.SIGKILL)
                self.assertEqual(self._events(root), ["request-start"])
                self.assertNotIn(b"event=service_stopped", stderr)

    def test_new_unit_has_bounded_stop_deadline(self):
        self.assertIn("TimeoutStopSec=30s\n", service_unit("demo"))
