"""Browser regression tests for DownloadWorkbench inline load error banners and retry recovery."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
import http.client
import json
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from shared.plugin_runtime.notification_reporter import HubNotificationReporter
from hub.services.download_service import DownloadBackend, DownloadHTTPServer
from scripts.chromium_cdp import CDPClient, find_chromium_binary

REPO_ROOT = Path(__file__).resolve().parents[1]
_NO_PROXY_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


class _StubDownloadDriver:
    def __init__(self) -> None:
        self._seq = 0
        self._by_gid: dict[str, tuple[Path, str]] = {}

    def add_uri(self, _uri: str, host_save_dir: Path, task_name: str) -> str:
        self._seq += 1
        gid = f"err-test-gid-{self._seq}"
        self._by_gid[gid] = (host_save_dir, task_name)
        return gid

    def apply_action(self, _gid: str, _action: str) -> None:
        return None

    def apply_speed_limits(self, _dl: int, _ul: int) -> None:
        return None

    def query_task_completion(self, gid: str) -> dict[str, Any]:
        save_dir, name = self._by_gid[gid]
        return {
            "status": "downloading",
            "downloadedBytes": 128_000_000,
            "totalBytes": 512_000_000,
            "downloadSpeed": 12_000_000,
            "uploadSpeed": 1_000_000,
            "engineCompleted": False,
            "files": [{"path": str(save_dir / name), "size": 128_000_000}],
        }


class _FaultProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        server: _FaultProxyServer = self.server  # type: ignore[assignment]
        for suffix, code in server.faults.items():
            if parsed.path.endswith(suffix):
                body = json.dumps(
                    {"ok": False, "error": f"模拟后端异常 ({code})"},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) < 3 or parts[0] != "plugin" or parts[1] != "u10001":
            self.send_response(404)
            self.end_headers()
            return
        pid = parts[2]
        port = server.plugin_ports.get(pid)
        if not port:
            self.send_response(404)
            self.end_headers()
            return

        req_body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        fwd_headers = {
            "Host": f"127.0.0.1:{port}",
            "X-Xiaomi-Proxy-Token": server.proxy_token,
            "X-Xiaomi-Authenticated-User": "u10001",
            "X-Xiaomi-Client-Verify": "SUCCESS",
            "X-Xiaomi-Client-DN": "CN=u10001",
        }
        for h in (
            "Cookie",
            "Content-Type",
            "Accept",
            "X-CSRF-Token",
            "X-Qbittorrent-Session",
            "X-Motrix-Session",
            "Origin",
            "Sec-Fetch-Site",
        ):
            if self.headers.get(h):
                fwd_headers[h] = self.headers[h]

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(self.command, self.path, body=req_body or None, headers=fwd_headers)
            resp = conn.getresponse()
            data = resp.read()
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass
        finally:
            conn.close()

    do_GET = _handle
    do_POST = _handle


class _FaultProxyServer(ThreadingHTTPServer):
    def __init__(self, plugin_ports: dict[str, int], proxy_token: str) -> None:
        super().__init__(("127.0.0.1", 0), _FaultProxyHandler)
        self.plugin_ports = plugin_ports
        self.proxy_token = proxy_token
        self.faults: dict[str, int] = {}


def _launch_cdp(root: Path, stack: ExitStack) -> tuple[subprocess.Popen[bytes], CDPClient]:
    chrome_bin = find_chromium_binary()
    prof = root / "chrome-prof"
    prof.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [
            chrome_bin,
            "--headless=new",
            "--remote-debugging-port=0",
            "--remote-allow-origins=*",
            f"--user-data-dir={prof}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-dev-shm-usage",
            "--password-store=basic",
            "--use-mock-keychain",
            "--disable-sync",
            "--disable-extensions",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    stack.callback(_stop_proc, proc)
    port_f = prof / "DevToolsActivePort"
    deadline = time.time() + 30.0
    cdp_port: int | None = None
    ws_url = ""
    while time.time() < deadline and proc.poll() is None:
        if cdp_port is None and port_f.is_file():
            lines = port_f.read_text(encoding="utf-8").splitlines()
            if lines and lines[0].strip().isdigit():
                cdp_port = int(lines[0].strip())
        if cdp_port is not None:
            try:
                with _NO_PROXY_OPEN(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0) as resp:
                    targets = [
                        t
                        for t in json.loads(resp.read().decode("utf-8"))
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                    ]
                    if targets:
                        ws_url = str(targets[0]["webSocketDebuggerUrl"])
                        break
            except Exception:
                pass
        time.sleep(0.15)
    if not ws_url:
        raise RuntimeError("Timed out waiting for headless Chromium CDP target")
    cdp = CDPClient(ws_url)
    stack.callback(cdp.close)
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("DOM.enable")
    cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1280, "height": 900, "deviceScaleFactor": 1.0, "mobile": False, "screenWidth": 1280, "screenHeight": 900},
    )
    return proc, cdp


def _stop_proc(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


class DownloadWorkbenchLoadErrorsTest(unittest.TestCase):
    @staticmethod
    def _start_managed_server(
        stack: ExitStack,
        *,
        make_server: Callable[[Any], Any],
        make_reporter: Callable[[], Any] | None = None,
        make_backend: Callable[[Any], Any] | None = None,
        after_backend: Callable[[Any], Any] | None = None,
        starter: Callable[[Any], Any] | None = None,
    ) -> Any:
        reporter = None
        if make_reporter is not None:
            reporter = make_reporter()
            stack.callback(reporter.close, timeout=2.0)
        backend = None
        if make_backend is not None:
            backend = make_backend(reporter)
            stack.callback(backend.close)
        if after_backend is not None:
            after_backend(backend)
        server = make_server(backend)
        stack.callback(server.server_close)
        start_fn = starter or (lambda srv: threading.Thread(target=srv.serve_forever, daemon=True).start())
        start_fn(server)
        stack.callback(server.shutdown)
        return server

    def test_managed_server_cleanup_on_startup_and_close_failures(self) -> None:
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
        with self.assertRaisesRegex(RuntimeError, "mx start failure"):
            with ExitStack() as stack:
                self._start_managed_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("qb", events_partial),
                    make_backend=lambda _rep: _FakeBackend("qb", events_partial),
                    make_server=lambda _be: _FakeServer("qb", events_partial),
                    starter=lambda _srv: None,
                )

                def _fail_start(_srv: Any) -> None:
                    raise RuntimeError("mx start failure")

                self._start_managed_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("mx", events_partial),
                    make_backend=lambda _rep: _FakeBackend("mx", events_partial),
                    make_server=lambda _be: _FakeServer("mx", events_partial),
                    starter=_fail_start,
                )
        self.assertEqual(
            events_partial,
            [
                "mx.server_close",
                "mx.backend_close",
                "mx.reporter_close",
                "qb.shutdown",
                "qb.server_close",
                "qb.backend_close",
                "qb.reporter_close",
            ],
        )

        events_close: list[str] = []
        with self.assertRaises(RuntimeError):
            with ExitStack() as stack:
                self._start_managed_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("qb", events_close),
                    make_backend=lambda _rep: _FakeBackend("qb", events_close),
                    make_server=lambda _be: _FakeServer("qb", events_close),
                    starter=lambda _srv: None,
                )
                self._start_managed_server(
                    stack,
                    make_reporter=lambda: _FakeReporter("mx", events_close),
                    make_backend=lambda _rep: _FakeBackend("mx", events_close, fail_close=True),
                    make_server=lambda _be: _FakeServer("mx", events_close, fail_shutdown=True),
                    starter=lambda _srv: None,
                )
        self.assertEqual(
            events_close,
            [
                "mx.shutdown",
                "mx.server_close",
                "mx.backend_close",
                "mx.reporter_close",
                "qb.shutdown",
                "qb.server_close",
                "qb.backend_close",
                "qb.reporter_close",
            ],
        )

    def test_inline_load_error_banners_and_retry_recovery_across_providers(self) -> None:
        try:
            find_chromium_binary()
        except RuntimeError as exc:
            self.skipTest(str(exc))

        with tempfile.TemporaryDirectory(prefix="dl-load-err-") as tmp, ExitStack() as stack:
            root = Path(tmp)
            pool_mount = root / "nas_pool0"
            (pool_mount / "u10001" / "data" / "Downloads").mkdir(parents=True, exist_ok=True)
            proxy_token = "test-download-load-error-token"
            kw_proxy = {
                "user_id": "u10001",
                "admin_users": {"u10001", "10001"},
                "dev": False,
                "trusted_proxy": True,
                "proxy_token": proxy_token,
                "require_account_header": True,
            }

            qb_srv = self._start_managed_server(
                stack,
                make_reporter=lambda: HubNotificationReporter("qbittorrent", "qBittorrent", enabled=False),
                make_backend=lambda rep: DownloadBackend(
                    provider_id="qbittorrent",
                    state_dir=root / "qb_state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=_StubDownloadDriver(),
                    notification_reporter=rep,
                ),
                after_backend=lambda be: be.create_task(
                    source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.iso",
                    save_path="/nas/pool0/u10001/data/Downloads",
                ),
                make_server=lambda be: DownloadHTTPServer(
                    ("127.0.0.1", 0),
                    backend=be,
                    ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui",
                    **kw_proxy,
                ),
            )
            mx_srv = self._start_managed_server(
                stack,
                make_reporter=lambda: HubNotificationReporter("motrix", "Motrix", enabled=False),
                make_backend=lambda rep: DownloadBackend(
                    provider_id="motrix",
                    state_dir=root / "mx_state",
                    pool_mount=pool_mount,
                    owner_id="u10001",
                    driver=_StubDownloadDriver(),
                    notification_reporter=rep,
                ),
                after_backend=lambda be: be.create_task(
                    source_uri="https://example.org/releases/Debian-12.iso",
                    save_path="/nas/pool0/u10001/data/Downloads",
                ),
                make_server=lambda be: DownloadHTTPServer(
                    ("127.0.0.1", 0),
                    backend=be,
                    ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui",
                    **kw_proxy,
                ),
            )
            proxy = self._start_managed_server(
                stack,
                make_server=lambda _be: _FaultProxyServer(
                    plugin_ports={"qbittorrent": qb_srv.server_port, "motrix": mx_srv.server_port},
                    proxy_token=proxy_token,
                ),
            )

            _, cdp = _launch_cdp(root, stack)

            def wait_until(expr: str, timeout: float = 10.0) -> None:
                dl = time.monotonic() + timeout
                while time.monotonic() < dl:
                    if cdp.eval_js(expr):
                        return
                    time.sleep(0.1)
                raise AssertionError(f"Timed out waiting for: {expr}")

            def navigate(url: str) -> None:
                cdp.call("Page.navigate", {"url": "about:blank"})
                wait_until("location.href === 'about:blank'", 5.0)
                cdp.call("Page.navigate", {"url": url})
                wait_until(
                    f"location.href === {json.dumps(url)} && document.readyState === 'complete' "
                    "&& Boolean(document.querySelector('[data-testid=\"download-managed-engine-panel\"]'))",
                )

            for provider_id, expected_limit in (("qbittorrent", "80 MiB/s"), ("motrix", "120 MiB/s")):
                with self.subTest(provider=provider_id):
                    url = f"http://127.0.0.1:{proxy.server_port}/plugin/u10001/{provider_id}/"

                    # 1) /api/engine/status returns HTTP 500 -> engine panel exits probing copy and shows alert + Retry
                    proxy.faults.clear()
                    proxy.faults["/api/engine/status"] = 500
                    navigate(url)
                    wait_until(
                        "Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-engine-retry-btn\"]')?.disabled",
                    )
                    engine_state = cdp.eval_js(
                        """(() => {
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            const alert = document.querySelector('[data-testid="download-engine-load-error"]');
                            const btn = document.querySelector('[data-testid="download-engine-retry-btn"]');
                            return {
                                heading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                role: alert?.getAttribute('role') || '',
                                text: alert?.textContent?.trim() || '',
                                btnText: btn?.textContent?.trim() || '',
                                btnDisabled: Boolean(btn?.disabled),
                                hasStatusError: Boolean(document.querySelector('[data-testid="download-status-load-error"]')),
                                taskCards: document.querySelectorAll('[data-testid^="download-task-card-"]').length,
                            };
                        })()""",
                    )
                    self.assertEqual(engine_state["heading"], "受管下载引擎 · 状态探测失败")
                    self.assertEqual(engine_state["role"], "alert")
                    self.assertIn("500", engine_state["text"])
                    self.assertEqual(engine_state["btnText"], "重试探测")
                    self.assertFalse(engine_state["btnDisabled"])
                    self.assertFalse(engine_state["hasStatusError"])
                    self.assertGreaterEqual(engine_state["taskCards"], 1)

                    # Clear fault and click Retry -> engine alert clears and snapshot chips render
                    proxy.faults.clear()
                    cdp.eval_js("document.querySelector('[data-testid=\"download-engine-retry-btn\"]').click()")
                    wait_until(
                        "!document.querySelector('[data-testid=\"download-engine-load-error\"]') "
                        "&& Boolean(document.querySelector('[data-testid=\"download-idle-io-chip\"]'))",
                    )

                    # 2) Mixed failure: /api/engine/status returns 200 while /api/status returns 503
                    # -> task list shows 503 alert + Retry, while engine panel preserves the 200 snapshot without error
                    proxy.faults.clear()
                    proxy.faults["/api/status"] = 503
                    navigate(url)
                    wait_until(
                        "Boolean(document.querySelector('[data-testid=\"download-status-load-error\"]')) "
                        "&& Boolean(document.querySelector('[data-testid=\"download-idle-io-chip\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-status-retry-btn\"]')?.disabled",
                    )
                    mixed_status_fail = cdp.eval_js(
                        """(() => {
                            const statusAlert = document.querySelector('[data-testid="download-status-load-error"]');
                            const statusBtn = document.querySelector('[data-testid="download-status-retry-btn"]');
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {
                                heading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                statusRole: statusAlert?.getAttribute('role') || '',
                                statusText: statusAlert?.textContent?.trim() || '',
                                statusBtnText: statusBtn?.textContent?.trim() || '',
                                statusBtnDisabled: Boolean(statusBtn?.disabled),
                                hasEngineError: Boolean(document.querySelector('[data-testid="download-engine-load-error"]')),
                                hasEngineChip: Boolean(document.querySelector('[data-testid="download-idle-io-chip"]')),
                                hasEmptyBox: Boolean(document.querySelector('[data-testid="download-live-empty-state"]')),
                            };
                        })()""",
                    )
                    self.assertNotIn("状态探测失败", mixed_status_fail["heading"])
                    self.assertNotIn("正在探测", mixed_status_fail["heading"])
                    self.assertEqual(mixed_status_fail["statusRole"], "alert")
                    self.assertIn("503", mixed_status_fail["statusText"])
                    self.assertEqual(mixed_status_fail["statusBtnText"], "重新加载")
                    self.assertFalse(mixed_status_fail["statusBtnDisabled"])
                    self.assertFalse(mixed_status_fail["hasEngineError"])
                    self.assertTrue(mixed_status_fail["hasEngineChip"])
                    self.assertFalse(mixed_status_fail["hasEmptyBox"])

                    # Clear fault and click 重新加载 -> status banner clears and tasks + speed limit restore
                    proxy.faults.clear()
                    cdp.eval_js("document.querySelector('[data-testid=\"download-status-retry-btn\"]').click()")
                    wait_until(
                        "!document.querySelector('[data-testid=\"download-status-load-error\"]') "
                        "&& !document.querySelector('[data-testid=\"download-engine-load-error\"]') "
                        "&& document.querySelectorAll('[data-testid^=\"download-task-card-\"]').length >= 1 "
                        "&& Boolean(document.querySelector('[data-testid=\"download-idle-io-chip\"]'))",
                    )
                    limit_text = cdp.eval_js(
                        "document.querySelector('[data-testid=\"download-limit-value\"]')?.textContent?.trim() || ''",
                    )
                    self.assertEqual(limit_text, expected_limit)

                    # 3) Dual failure: both /api/status (503) and /api/engine/status (500) fail
                    # -> each panel independently reports its own HTTP error with Retry controls
                    proxy.faults.clear()
                    proxy.faults["/api/status"] = 503
                    proxy.faults["/api/engine/status"] = 500
                    navigate(url)
                    wait_until(
                        "Boolean(document.querySelector('[data-testid=\"download-status-load-error\"]')) "
                        "&& Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-status-retry-btn\"]')?.disabled "
                        "&& !document.querySelector('[data-testid=\"download-engine-retry-btn\"]')?.disabled",
                    )
                    both_fail_state = cdp.eval_js(
                        """(() => {
                            const statusAlert = document.querySelector('[data-testid="download-status-load-error"]');
                            const statusBtn = document.querySelector('[data-testid="download-status-retry-btn"]');
                            const engineAlert = document.querySelector('[data-testid="download-engine-load-error"]');
                            const engineBtn = document.querySelector('[data-testid="download-engine-retry-btn"]');
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {
                                heading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                statusRole: statusAlert?.getAttribute('role') || '',
                                statusText: statusAlert?.textContent?.trim() || '',
                                statusBtnText: statusBtn?.textContent?.trim() || '',
                                statusBtnDisabled: Boolean(statusBtn?.disabled),
                                engineRole: engineAlert?.getAttribute('role') || '',
                                engineText: engineAlert?.textContent?.trim() || '',
                                engineBtnText: engineBtn?.textContent?.trim() || '',
                                engineBtnDisabled: Boolean(engineBtn?.disabled),
                                hasEmptyBox: Boolean(document.querySelector('[data-testid="download-live-empty-state"]')),
                            };
                        })()""",
                    )
                    self.assertEqual(both_fail_state["heading"], "受管下载引擎 · 状态探测失败")
                    self.assertEqual(both_fail_state["statusRole"], "alert")
                    self.assertIn("503", both_fail_state["statusText"])
                    self.assertEqual(both_fail_state["statusBtnText"], "重新加载")
                    self.assertFalse(both_fail_state["statusBtnDisabled"])
                    self.assertEqual(both_fail_state["engineRole"], "alert")
                    self.assertIn("500", both_fail_state["engineText"])
                    self.assertNotIn("503", both_fail_state["engineText"])
                    self.assertEqual(both_fail_state["engineBtnText"], "重试探测")
                    self.assertFalse(both_fail_state["engineBtnDisabled"])
                    self.assertFalse(both_fail_state["hasEmptyBox"])

                    # Clear faults and click 重新加载 -> both banners clear and tasks + engine snapshot restore
                    proxy.faults.clear()
                    cdp.eval_js("document.querySelector('[data-testid=\"download-status-retry-btn\"]').click()")
                    wait_until(
                        "!document.querySelector('[data-testid=\"download-status-load-error\"]') "
                        "&& !document.querySelector('[data-testid=\"download-engine-load-error\"]') "
                        "&& document.querySelectorAll('[data-testid^=\"download-task-card-\"]').length >= 1 "
                        "&& Boolean(document.querySelector('[data-testid=\"download-idle-io-chip\"]'))",
                    )

                    # 4) Manual refresh failure after earlier load keeps existing task cards and engine snapshot visible
                    proxy.faults["/api/status"] = 503
                    cdp.eval_js("document.querySelector('[data-testid=\"download-refresh-btn\"]').click()")
                    wait_until(
                        "Boolean(document.querySelector('[data-testid=\"download-status-load-error\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-status-retry-btn\"]')?.disabled",
                    )
                    refresh_fail_state = cdp.eval_js(
                        """(() => ({
                            taskCards: document.querySelectorAll('[data-testid^="download-task-card-"]').length,
                            hasEngineChip: Boolean(document.querySelector('[data-testid="download-idle-io-chip"]')),
                            hasEngineError: Boolean(document.querySelector('[data-testid="download-engine-load-error"]')),
                        }))()""",
                    )
                    self.assertGreaterEqual(refresh_fail_state["taskCards"], 1)
                    self.assertTrue(refresh_fail_state["hasEngineChip"])
                    self.assertFalse(refresh_fail_state["hasEngineError"])

                    # Recover again via Retry button
                    proxy.faults.clear()
                    cdp.eval_js("document.querySelector('[data-testid=\"download-status-retry-btn\"]').click()")
                    wait_until("!document.querySelector('[data-testid=\"download-status-load-error\"]')")


if __name__ == "__main__":
    unittest.main()
