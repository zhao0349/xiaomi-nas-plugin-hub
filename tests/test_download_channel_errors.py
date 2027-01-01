"""Browser component verification for DownloadWorkbench independent status/engine error channels."""

from __future__ import annotations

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
        gid = f"chan-test-gid-{self._seq}"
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


def _running_engine_payload(provider_id: str) -> dict[str, Any]:
    port = 18080 if provider_id == "qbittorrent" else 16800
    image = (
        "lscr.io/linuxserver/qbittorrent:5.2.3_v2.0.14-ls474"
        if provider_id == "qbittorrent"
        else "ghcr.io/agalwood/motrix-server:2.0.0-beta.40"
    )
    return {
        "ok": True,
        "providerId": provider_id,
        "managedEngine": {
            "containerName": f"xmhub-{provider_id}",
            "image": image,
            "defaultImage": image,
            "exists": True,
            "running": True,
            "status": "running",
            "loopbackBind": f"127.0.0.1:{port}",
            "canStart": False,
            "canStop": True,
            "canUninstall": True,
            "idleIoHardening": {
                "applied": True,
                "needsRedeploy": False,
                "summary": "",
            },
        },
        "diskSpace": {
            "freeMiB": 20480,
            "minRequiredMiB": 512,
            "sufficient": True,
        },
        "bridgeNat": {
            "docker0Cidr": "172.17.0.0/16",
            "masqueradeRuleActive": True,
            "natNeeded": False,
        },
        "operations": [],
    }


class _ChannelProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _handle(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        server: _ChannelProxyServer = self.server  # type: ignore[assignment]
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

        if parsed.path.endswith("/api/engine/status"):
            entered = server.engine_request_entered
            gate = server.engine_request_gate
            if entered is not None:
                entered.set()
            if gate is not None:
                gate.wait(timeout=10.0)

        for suffix, code in server.faults.items():
            if parsed.path.endswith(suffix):
                self._send_json(code, {"ok": False, "error": f"模拟接口异常 ({suffix} HTTP {code})"})
                return

        if server.mock_running_engine and parsed.path.endswith("/api/engine/status"):
            self._send_json(200, _running_engine_payload(pid))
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


class _ChannelProxyServer(ThreadingHTTPServer):
    def __init__(self, plugin_ports: dict[str, int], proxy_token: str) -> None:
        super().__init__(("127.0.0.1", 0), _ChannelProxyHandler)
        self.plugin_ports = plugin_ports
        self.proxy_token = proxy_token
        self.faults: dict[str, int] = {}
        self.mock_running_engine = True
        self.engine_request_entered: threading.Event | None = None
        self.engine_request_gate: threading.Event | None = None


def _launch_cdp(root: Path) -> tuple[subprocess.Popen[bytes], CDPClient]:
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
        proc.terminate()
        proc.wait(timeout=5)
        raise RuntimeError("Timed out waiting for headless Chromium CDP target")
    cdp = CDPClient(ws_url)
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("DOM.enable")
    cdp.call(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1280, "height": 900, "deviceScaleFactor": 1.0, "mobile": False, "screenWidth": 1280, "screenHeight": 900},
    )
    return proc, cdp


class DownloadWorkbenchChannelErrorsTest(unittest.TestCase):
    def _with_env(self, callback: Any) -> None:
        try:
            find_chromium_binary()
        except RuntimeError as exc:
            self.skipTest(str(exc))

        with tempfile.TemporaryDirectory(prefix="dl-chan-err-") as tmp:
            root = Path(tmp)
            pool_mount = root / "nas_pool0"
            (pool_mount / "u10001" / "data" / "Downloads").mkdir(parents=True, exist_ok=True)
            proxy_token = "test-download-channel-error-token"

            kw_proxy = {
                "user_id": "u10001",
                "admin_users": {"u10001", "10001"},
                "dev": False,
                "trusted_proxy": True,
                "proxy_token": proxy_token,
                "require_account_header": True,
            }
            qb_backend = DownloadBackend(
                provider_id="qbittorrent",
                state_dir=root / "qb_state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=_StubDownloadDriver(),
            )
            qb_backend.create_task(
                source_uri="magnet:?xt=urn:btih:8a9f40c21b3e7741a9c0021b88f1e45d9910a2c1&dn=Ubuntu-24.04.iso",
                save_path="/nas/pool0/u10001/data/Downloads",
            )
            qb_srv = DownloadHTTPServer(
                ("127.0.0.1", 0),
                backend=qb_backend,
                ui_dir=REPO_ROOT / "adapters" / "qbittorrent" / "ui",
                **kw_proxy,
            )

            mx_backend = DownloadBackend(
                provider_id="motrix",
                state_dir=root / "mx_state",
                pool_mount=pool_mount,
                owner_id="u10001",
                driver=_StubDownloadDriver(),
            )
            mx_backend.create_task(
                source_uri="https://example.org/releases/Debian-12.iso",
                save_path="/nas/pool0/u10001/data/Downloads",
            )
            mx_srv = DownloadHTTPServer(
                ("127.0.0.1", 0),
                backend=mx_backend,
                ui_dir=REPO_ROOT / "adapters" / "motrix" / "ui",
                **kw_proxy,
            )

            proxy = _ChannelProxyServer(
                plugin_ports={"qbittorrent": qb_srv.server_port, "motrix": mx_srv.server_port},
                proxy_token=proxy_token,
            )
            servers = (qb_srv, mx_srv, proxy)
            for srv in servers:
                threading.Thread(target=srv.serve_forever, daemon=True).start()

            proc: subprocess.Popen[bytes] | None = None
            cdp: CDPClient | None = None
            try:
                proc, cdp = _launch_cdp(root)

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

                callback(proxy, cdp, wait_until, navigate)
            finally:
                if cdp is not None:
                    cdp.close()
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                for srv in servers:
                    srv.shutdown()
                    srv.server_close()

    def test_tasks_503_with_engine_200_running_preserves_engine_card(self) -> None:
        def run(proxy: _ChannelProxyServer, cdp: CDPClient, wait_until: Any, navigate: Any) -> None:
            for provider_id, expected_bind in (
                ("qbittorrent", "127.0.0.1:18080"),
                ("motrix", "127.0.0.1:16800"),
            ):
                with self.subTest(provider=provider_id):
                    url = f"http://127.0.0.1:{proxy.server_port}/plugin/u10001/{provider_id}/"
                    proxy.faults.clear()
                    proxy.faults["/api/status"] = 503
                    navigate(url)
                    wait_until(
                        f"Boolean(document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]')) "
                        f"&& !document.querySelector('[data-testid=\"download-error-retry-{provider_id}\"]')?.disabled "
                        "&& (document.querySelector('[data-testid=\"download-engine-status-pill\"]')?.textContent || '').includes('运行中')",
                    )
                    state = cdp.eval_js(
                        f"""(() => {{
                            const banner = document.querySelector('[data-testid="download-error-banner-{provider_id}"]');
                            const retry = document.querySelector('[data-testid="download-error-retry-{provider_id}"]');
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {{
                                bannerRole: banner?.getAttribute('role') || '',
                                bannerText: banner?.textContent?.trim() || '',
                                retryDisabled: Boolean(retry?.disabled),
                                enginePill: panel?.querySelector('[data-testid="download-engine-status-pill"]')?.textContent?.trim() || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                                hasEngineError: Boolean(document.querySelector('[data-testid="download-engine-load-error"]')),
                                hasToggle: Boolean(document.querySelector('[data-testid="download-engine-panel-toggle"]')),
                            }};
                        }})()""",
                    )
                    self.assertEqual(state["bannerRole"], "alert")
                    self.assertIn("503", state["bannerText"])
                    self.assertFalse(state["retryDisabled"])
                    self.assertEqual(state["enginePill"], "● 运行中")
                    self.assertEqual(state["engineHeading"], "受管下载引擎")
                    self.assertEqual(state["engineMeta"], expected_bind)
                    self.assertFalse(state["hasEngineError"])
                    self.assertTrue(state["hasToggle"])

                    # Expanding the healthy engine bar reveals the preserved engine status chips
                    cdp.eval_js("document.querySelector('[data-testid=\"download-engine-panel-toggle\"]').click()")
                    wait_until("Boolean(document.querySelector('[data-testid=\"download-idle-io-chip\"]'))")

                    # Clear 503 fault and click retry -> banner clears and tasks load
                    proxy.faults.clear()
                    cdp.eval_js(
                        f"document.querySelector('[data-testid=\"download-error-retry-{provider_id}\"]').click()",
                    )
                    wait_until(
                        f"!document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]') "
                        "&& document.querySelectorAll('[data-testid^=\"download-task-card-\"]').length >= 1",
                    )

        self._with_env(run)

    def test_tasks_200_with_engine_503_preserves_task_list(self) -> None:
        def run(proxy: _ChannelProxyServer, cdp: CDPClient, wait_until: Any, navigate: Any) -> None:
            for provider_id, expected_bind, expected_limit in (
                ("qbittorrent", "127.0.0.1:18080", "80 MiB/s"),
                ("motrix", "127.0.0.1:16800", "120 MiB/s"),
            ):
                with self.subTest(provider=provider_id):
                    url = f"http://127.0.0.1:{proxy.server_port}/plugin/u10001/{provider_id}/"
                    proxy.faults.clear()
                    proxy.faults["/api/engine/status"] = 503
                    navigate(url)
                    wait_until(
                        f"Boolean(document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]')) "
                        f"&& !document.querySelector('[data-testid=\"download-error-retry-{provider_id}\"]')?.disabled "
                        "&& document.querySelectorAll('[data-testid^=\"download-task-card-\"]').length >= 1",
                    )
                    state = cdp.eval_js(
                        f"""(() => {{
                            const banner = document.querySelector('[data-testid="download-error-banner-{provider_id}"]');
                            const retry = document.querySelector('[data-testid="download-error-retry-{provider_id}"]');
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {{
                                bannerRole: banner?.getAttribute('role') || '',
                                bannerText: banner?.textContent?.trim() || '',
                                retryDisabled: Boolean(retry?.disabled),
                                enginePill: panel?.querySelector('[data-testid="download-engine-status-pill"]')?.textContent?.trim() || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                taskCards: document.querySelectorAll('[data-testid^="download-task-card-"]').length,
                                limitText: document.querySelector('[data-testid="download-limit-value"]')?.textContent?.trim() || '',
                            }};
                        }})()""",
                    )
                    self.assertEqual(state["bannerRole"], "alert")
                    self.assertIn("503", state["bannerText"])
                    self.assertFalse(state["retryDisabled"])
                    self.assertEqual(state["enginePill"], "探测失败")
                    self.assertEqual(state["engineHeading"], "受管下载引擎 · 状态探测失败")
                    self.assertGreaterEqual(state["taskCards"], 1)
                    self.assertEqual(state["limitText"], expected_limit)

                    # Clear 503 fault and click retry -> banner clears and engine header recovers to running
                    proxy.faults.clear()
                    cdp.eval_js(
                        f"document.querySelector('[data-testid=\"download-error-retry-{provider_id}\"]').click()",
                    )
                    wait_until(
                        f"!document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]') "
                        "&& (document.querySelector('[data-testid=\"download-engine-status-pill\"]')?.textContent || '').includes('运行中')",
                    )
                    recovered = cdp.eval_js(
                        """(() => {
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {
                                enginePill: panel?.querySelector('[data-testid="download-engine-status-pill"]')?.textContent?.trim() || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                            };
                        })()""",
                    )
                    self.assertEqual(recovered["enginePill"], "● 运行中")
                    self.assertEqual(recovered["engineHeading"], "受管下载引擎")
                    self.assertEqual(recovered["engineMeta"], expected_bind)

        self._with_env(run)

    def test_engine_refresh_200_503_200_marks_stale_snapshot_and_recovers(self) -> None:
        def run(proxy: _ChannelProxyServer, cdp: CDPClient, wait_until: Any, navigate: Any) -> None:
            for provider_id, expected_bind, expected_limit in (
                ("qbittorrent", "127.0.0.1:18080", "80 MiB/s"),
                ("motrix", "127.0.0.1:16800", "120 MiB/s"),
            ):
                with self.subTest(provider=provider_id):
                    url = f"http://127.0.0.1:{proxy.server_port}/plugin/u10001/{provider_id}/"
                    # Step 1: initial 200 (both tasks and engine healthy)
                    proxy.faults.clear()
                    navigate(url)
                    wait_until(
                        f"!document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]') "
                        "&& (document.querySelector('[data-testid=\"download-engine-status-pill\"]')?.textContent || '').includes('运行中') "
                        "&& document.querySelectorAll('[data-testid^=\"download-task-card-\"]').length >= 1 "
                        "&& !document.querySelector('[data-testid=\"download-refresh-btn\"]')?.disabled",
                    )
                    initial = cdp.eval_js(
                        """(() => {
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            return {
                                enginePill: panel?.querySelector('[data-testid="download-engine-status-pill"]')?.textContent?.trim() || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                            };
                        })()""",
                    )
                    self.assertEqual(initial["enginePill"], "● 运行中")
                    self.assertEqual(initial["engineHeading"], "受管下载引擎")
                    self.assertEqual(initial["engineMeta"], expected_bind)

                    # Step 2: keep /api/status 200, flip /api/engine/status to 503, click「刷新状态」
                    proxy.faults["/api/engine/status"] = 503
                    cdp.eval_js("document.querySelector('[data-testid=\"download-refresh-btn\"]').click()")
                    wait_until(
                        f"Boolean(document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]')) "
                        "&& Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-refresh-btn\"]')?.disabled",
                    )
                    degraded = cdp.eval_js(
                        f"""(() => {{
                            const banner = document.querySelector('[data-testid="download-error-banner-{provider_id}"]');
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            const pill = panel?.querySelector('[data-testid="download-engine-status-pill"]');
                            const retryBtn = document.querySelector('[data-testid="download-engine-retry-btn"]');
                            return {{
                                bannerRole: banner?.getAttribute('role') || '',
                                bannerText: banner?.textContent?.trim() || '',
                                enginePill: pill?.textContent?.trim() || '',
                                enginePillClass: pill?.className || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                                retryBtnText: retryBtn?.textContent?.trim() || '',
                                retryBtnDisabled: Boolean(retryBtn?.disabled),
                                hasEngineChip: Boolean(document.querySelector('[data-testid="download-idle-io-chip"]')),
                                taskCards: document.querySelectorAll('[data-testid^="download-task-card-"]').length,
                                limitText: document.querySelector('[data-testid="download-limit-value"]')?.textContent?.trim() || '',
                            }};
                        }})()""",
                    )
                    self.assertEqual(degraded["bannerRole"], "alert")
                    self.assertIn("503", degraded["bannerText"])
                    self.assertEqual(degraded["enginePill"], "上次：运行中")
                    self.assertIn("hg-pill-warn", degraded["enginePillClass"])
                    self.assertNotIn("hg-pill-ok", degraded["enginePillClass"])
                    self.assertEqual(degraded["engineHeading"], "受管下载引擎 · 本次探测失败")
                    self.assertEqual(degraded["engineMeta"], f"上次状态：{expected_bind}")
                    self.assertEqual(degraded["retryBtnText"], "重试探测")
                    self.assertFalse(degraded["retryBtnDisabled"])
                    self.assertTrue(degraded["hasEngineChip"])
                    self.assertGreaterEqual(degraded["taskCards"], 1)
                    self.assertEqual(degraded["limitText"], expected_limit)

                    # Step 2.5: click「重试探测」while /api/engine/status is held in-flight (still failing 503)
                    # -> panel stays open, pill stays non-green 上次：运行中, retry button disabled with「探测中…」
                    entered = threading.Event()
                    gate = threading.Event()
                    proxy.engine_request_entered = entered
                    proxy.engine_request_gate = gate
                    try:
                        cdp.eval_js("document.querySelector('[data-testid=\"download-engine-retry-btn\"]').click()")
                        self.assertTrue(entered.wait(timeout=5.0), "expected /api/engine/status retry request")
                        wait_until(
                            "Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                            "&& Boolean(document.querySelector('[data-testid=\"download-engine-retry-btn\"]')?.disabled)",
                        )
                        retrying_fail = cdp.eval_js(
                            """(() => {
                                const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                                const pill = panel?.querySelector('[data-testid="download-engine-status-pill"]');
                                const retryBtn = document.querySelector('[data-testid="download-engine-retry-btn"]');
                                return {
                                    hasEngineError: Boolean(document.querySelector('[data-testid="download-engine-load-error"]')),
                                    enginePill: pill?.textContent?.trim() || '',
                                    enginePillClass: pill?.className || '',
                                    engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                    engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                                    retryBtnText: retryBtn?.textContent?.trim() || '',
                                    retryBtnDisabled: Boolean(retryBtn?.disabled),
                                };
                            })()""",
                        )
                        self.assertTrue(retrying_fail["hasEngineError"])
                        self.assertEqual(retrying_fail["enginePill"], "上次：运行中")
                        self.assertIn("hg-pill-warn", retrying_fail["enginePillClass"])
                        self.assertNotIn("hg-pill-ok", retrying_fail["enginePillClass"])
                        self.assertEqual(retrying_fail["engineHeading"], "受管下载引擎 · 本次探测失败")
                        self.assertEqual(retrying_fail["engineMeta"], f"上次状态：{expected_bind}")
                        self.assertEqual(retrying_fail["retryBtnText"], "探测中…")
                        self.assertTrue(retrying_fail["retryBtnDisabled"])
                    finally:
                        gate.set()
                        proxy.engine_request_entered = None
                        proxy.engine_request_gate = None

                    wait_until(
                        "Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                        "&& !document.querySelector('[data-testid=\"download-engine-retry-btn\"]')?.disabled",
                    )

                    # Step 3: restore /api/engine/status to 200 and hold in-flight while clicking「重试探测」
                    # -> stays stale & disabled during in-flight, then clears error and restores green「● 运行中」
                    proxy.faults.clear()
                    entered2 = threading.Event()
                    gate2 = threading.Event()
                    proxy.engine_request_entered = entered2
                    proxy.engine_request_gate = gate2
                    try:
                        cdp.eval_js("document.querySelector('[data-testid=\"download-engine-retry-btn\"]').click()")
                        self.assertTrue(entered2.wait(timeout=5.0), "expected /api/engine/status recovery request")
                        wait_until(
                            "Boolean(document.querySelector('[data-testid=\"download-engine-load-error\"]')) "
                            "&& Boolean(document.querySelector('[data-testid=\"download-engine-retry-btn\"]')?.disabled)",
                        )
                        retrying_recover = cdp.eval_js(
                            """(() => {
                                const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                                const pill = panel?.querySelector('[data-testid="download-engine-status-pill"]');
                                const retryBtn = document.querySelector('[data-testid="download-engine-retry-btn"]');
                                return {
                                    hasEngineError: Boolean(document.querySelector('[data-testid="download-engine-load-error"]')),
                                    enginePill: pill?.textContent?.trim() || '',
                                    enginePillClass: pill?.className || '',
                                    retryBtnText: retryBtn?.textContent?.trim() || '',
                                    retryBtnDisabled: Boolean(retryBtn?.disabled),
                                };
                            })()""",
                        )
                        self.assertTrue(retrying_recover["hasEngineError"])
                        self.assertEqual(retrying_recover["enginePill"], "上次：运行中")
                        self.assertNotIn("hg-pill-ok", retrying_recover["enginePillClass"])
                        self.assertEqual(retrying_recover["retryBtnText"], "探测中…")
                        self.assertTrue(retrying_recover["retryBtnDisabled"])
                    finally:
                        gate2.set()
                        proxy.engine_request_entered = None
                        proxy.engine_request_gate = None

                    wait_until(
                        f"!document.querySelector('[data-testid=\"download-error-banner-{provider_id}\"]') "
                        "&& !document.querySelector('[data-testid=\"download-engine-load-error\"]') "
                        "&& !document.querySelector('[data-testid=\"download-refresh-btn\"]')?.disabled",
                    )
                    recovered = cdp.eval_js(
                        """(() => {
                            const panel = document.querySelector('[data-testid="download-managed-engine-panel"]');
                            const pill = panel?.querySelector('[data-testid="download-engine-status-pill"]');
                            return {
                                enginePill: pill?.textContent?.trim() || '',
                                enginePillClass: pill?.className || '',
                                engineHeading: panel?.querySelector('h3')?.textContent?.trim() || '',
                                engineMeta: panel?.querySelector('.hg-engine-bar-meta')?.textContent?.trim() || '',
                                taskCards: document.querySelectorAll('[data-testid^="download-task-card-"]').length,
                            };
                        })()""",
                    )
                    self.assertEqual(recovered["enginePill"], "● 运行中")
                    self.assertIn("hg-pill-ok", recovered["enginePillClass"])
                    self.assertEqual(recovered["engineHeading"], "受管下载引擎")
                    self.assertEqual(recovered["engineMeta"], expected_bind)
                    self.assertNotIn("本次探测失败", recovered["engineHeading"])
                    self.assertGreaterEqual(recovered["taskCards"], 1)

        self._with_env(run)


if __name__ == "__main__":
    unittest.main()
