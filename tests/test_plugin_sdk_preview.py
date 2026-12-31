"""Exercise local `xmhub-plugin.pyz dev` health probes, origin guards, and signal draining."""

from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from urllib.parse import urlparse

from scripts.build_plugin_sdk import build


_WSGI_BACKEND = """
import json
import os
from pathlib import Path
import time

state_dir = Path(os.environ["XMHUB_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)


def _record(event: str) -> None:
    with (state_dir / "events").open("a", encoding="utf-8") as stream:
        stream.write(event + "\\n")


def defer_update():
    if (state_dir / "clear-defer").exists():
        return False, ""
    return True, "busy exporting"


def begin_shutdown():
    _record("begin")
    if (state_dir / "release-on-begin").exists():
        (state_dir / "finish-request").touch()


def shutdown():
    _record("shutdown")


def application(environ, start_response):
    path = environ["PATH_INFO"]
    if path == "/api/hold":
        _record("request-start")
        deadline = time.monotonic() + 8
        while not (state_dir / "finish-request").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        _record("request-finished")
        body = b"drained"
        start_response("200 OK", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
        return [body]
    if path == "/api/ping":
        body = json.dumps({
            "ok": True,
            "user": environ.get("REMOTE_USER"),
            "multithread": environ.get("wsgi.multithread"),
        }).encode("utf-8")
        start_response("200 OK", [("Content-Type", "application/json"), ("Content-Length", str(len(body)))])
        return [body]
    body = b"not found"
    start_response("404 Not Found", [("Content-Type", "text/plain"), ("Content-Length", str(len(body)))])
    return [body]
"""


@unittest.skipUnless(os.name == "posix", "requires POSIX subprocess signals")
class PluginSdkPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.sdk = Path(cls._tmp.name) / "xmhub-plugin.pyz"
        build(cls.sdk)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def _wait_for(self, predicate, message: str) -> None:
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(0.01)

    @staticmethod
    def _events(project: Path) -> list[str]:
        path = project / ".xmhub-dev" / "state" / "events"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def _init_project(self, root: Path, *, template: str, plugin_id: str = "demo-preview") -> Path:
        project = root / plugin_id
        project.mkdir()
        subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(self.sdk),
                "init",
                ".",
                "--template",
                template,
                "--id",
                plugin_id,
                "--plugin-id",
                "59021",
                "--port",
                "19891",
                "--author",
                "Example",
                "--source",
                f"https://github.com/example/{plugin_id}",
            ],
            cwd=project,
            check=True,
            capture_output=True,
        )
        return project

    @contextmanager
    def _dev_server(self, project: Path):
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", str(self.sdk), "dev", str(project), "--port", "0"],
            cwd=project,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            url = proc.stdout.readline().strip()
            if not url:
                _, stderr = proc.communicate(timeout=5)
                self.fail(f"dev server exited without printing preview URL: {stderr}")
            parsed = urlparse(url)
            self.assertEqual(parsed.scheme, "http")
            self.assertEqual(parsed.hostname, "127.0.0.1")
            self.assertIsNotNone(parsed.port)
            yield parsed.netloc, proc
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

    @staticmethod
    def _request(host: str, method: str, path: str, *, headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(host, timeout=5)
        try:
            req_headers = dict(headers or {})
            conn.request(method, path, headers=req_headers)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def test_wsgi_preview_healthz_defer_update_security_and_sigint_drain(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            project = self._init_project(Path(scratch), template="wsgi", plugin_id="wsgi-preview")
            (project / "backend" / "app.py").write_text(textwrap.dedent(_WSGI_BACKEND), encoding="utf-8")
            state_dir = project / ".xmhub-dev" / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "release-on-begin").touch()

            with self._dev_server(project) as (host, proc):
                # 1. GET /healthz returns 200 JSON with defer_update() state before any user activity.
                status, body = self._request(host, "GET", "/healthz")
                self.assertEqual(status, 200)
                health = json.loads(body.decode("utf-8"))
                self.assertEqual(
                    health,
                    {
                        "ok": True,
                        "service": "xmhub-wsgi-preview",
                        "deferUpdate": True,
                        "deferReason": "busy exporting",
                        "lastUserActivityAt": None,
                    },
                )

                # 2. Local preview Host and POST Origin security checks remain enforced.
                bad_host_status, _ = self._request(host, "GET", "/healthz", headers={"Host": "evil.example"})
                self.assertEqual(bad_host_status, 403)
                bad_origin_status, _ = self._request(
                    host, "POST", "/api/ping", headers={"Origin": "http://evil.example"}
                )
                self.assertEqual(bad_origin_status, 403)
                good_post_status, good_post_body = self._request(
                    host, "POST", "/api/ping", headers={"Origin": f"http://{host}"}
                )
                self.assertEqual(good_post_status, 200)
                self.assertEqual(
                    json.loads(good_post_body.decode("utf-8")),
                    {"ok": True, "user": "u10001", "multithread": True},
                )
                get_api_status, get_api_body = self._request(host, "GET", "/api/ping")
                self.assertEqual(get_api_status, 200)
                get_api_payload = json.loads(get_api_body.decode("utf-8"))
                self.assertEqual(get_api_payload, {"ok": True, "user": "u10001", "multithread": True})
                self.assertIs(get_api_payload["multithread"], True)

                # 3. GET / and GET /api/... update lastUserActivityAt and reflect cleared defer_update().
                ui_status, _ = self._request(host, "GET", "/")
                self.assertEqual(ui_status, 200)
                (state_dir / "clear-defer").touch()
                status, body = self._request(host, "GET", "/healthz")
                self.assertEqual(status, 200)
                health_after = json.loads(body.decode("utf-8"))
                self.assertTrue(health_after["ok"])
                self.assertEqual(health_after["service"], "xmhub-wsgi-preview")
                self.assertFalse(health_after["deferUpdate"])
                self.assertNotIn("deferReason", health_after)
                self.assertIsInstance(health_after["lastUserActivityAt"], int)

                # 4. In-flight request drains cleanly on SIGINT: begin_shutdown -> request finishes -> shutdown.
                hold_conn = http.client.HTTPConnection(host, timeout=5)
                try:
                    hold_conn.request("GET", "/api/hold")
                    self._wait_for(
                        lambda: "request-start" in self._events(project),
                        "backend did not accept /api/hold request",
                    )
                    proc.send_signal(signal.SIGINT)
                    hold_resp = hold_conn.getresponse()
                    self.assertEqual(hold_resp.status, 200)
                    self.assertEqual(hold_resp.read(), b"drained")
                finally:
                    hold_conn.close()

                _, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertNotIn("KeyboardInterrupt", stderr)
                self.assertIn("event=service_started", stderr)
                self.assertIn("event=service_stopped", stderr)
                self.assertEqual(
                    self._events(project),
                    ["request-start", "begin", "request-finished", "shutdown"],
                )

    def test_wsgi_preview_sigterm_drains_and_exits_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            project = self._init_project(Path(scratch), template="wsgi", plugin_id="wsgi-sigterm")
            (project / "backend" / "app.py").write_text(textwrap.dedent(_WSGI_BACKEND), encoding="utf-8")
            state_dir = project / ".xmhub-dev" / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "release-on-begin").touch()

            with self._dev_server(project) as (host, proc):
                hold_conn = http.client.HTTPConnection(host, timeout=5)
                try:
                    hold_conn.request("GET", "/api/hold")
                    self._wait_for(
                        lambda: "request-start" in self._events(project),
                        "backend did not accept /api/hold request",
                    )
                    proc.send_signal(signal.SIGTERM)
                    hold_resp = hold_conn.getresponse()
                    self.assertEqual(hold_resp.status, 200)
                    self.assertEqual(hold_resp.read(), b"drained")
                finally:
                    hold_conn.close()

                _, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertIn("event=service_started", stderr)
                self.assertIn("event=service_stopped", stderr)
                self.assertEqual(
                    self._events(project),
                    ["request-start", "begin", "request-finished", "shutdown"],
                )

    def test_static_preview_healthz_and_clean_sigint_exit(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            project = self._init_project(Path(scratch), template="static", plugin_id="static-preview")

            with self._dev_server(project) as (host, proc):
                ui_status, ui_body = self._request(host, "GET", "/")
                self.assertEqual(ui_status, 200)
                self.assertIn(b"<html", ui_body.lower())

                status, body = self._request(host, "GET", "/healthz")
                self.assertEqual(status, 200)
                health = json.loads(body.decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["service"], "xmhub-static-preview")
                self.assertFalse(health["deferUpdate"])
                self.assertNotIn("deferReason", health)
                self.assertIsInstance(health["lastUserActivityAt"], int)

                proc.send_signal(signal.SIGINT)
                _, stderr = proc.communicate(timeout=5)
                self.assertEqual(proc.returncode, 0, stderr)
                self.assertNotIn("Traceback", stderr)
                self.assertNotIn("KeyboardInterrupt", stderr)
                self.assertIn("event=service_started", stderr)
                self.assertIn("event=service_stopped", stderr)
