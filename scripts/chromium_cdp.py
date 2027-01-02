"""Chromium DevTools client and browser harness shared by browser verification scripts."""

from __future__ import annotations

import base64
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
import errno
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any
import urllib.parse
import urllib.request

no_proxy_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

DEFAULT_CHROMIUM_ARGS: tuple[str, ...] = (
    "--headless=new",
    "--remote-debugging-port=0",
    "--remote-allow-origins=*",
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
)

_KEY_CODES: dict[str, int] = {
    "Tab": 9,
    "Enter": 13,
    "Escape": 27,
    " ": 32,
    "End": 35,
    "Home": 36,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
}

WAIT_FOR_JS = """window.__waitFor = (predicate, timeoutMs) => new Promise((resolve, reject) => {
  const deadline = Date.now() + timeoutMs;
  const evalCond = () => {
    const r = document.body?.shadowRoot || document;
    const q = s => r.querySelector(s);
    return Boolean(predicate(r, q));
  };
  try {
    if (evalCond()) { resolve(true); return; }
  } catch (err) {
    reject(err);
    return;
  }
  let done = false;
  let rafId = 0;
  let scheduledTimer = 0;
  let observedShadow = null;
  const docObserver = new MutationObserver(() => scheduleCheck());
  const shadowObserver = new MutationObserver(() => scheduleCheck());
  const cleanup = () => {
    if (done) return;
    done = true;
    docObserver.disconnect();
    shadowObserver.disconnect();
    document.removeEventListener('focusin', scheduleCheck, true);
    if (rafId) cancelAnimationFrame(rafId);
    if (scheduledTimer) clearTimeout(scheduledTimer);
    clearTimeout(timerId);
  };
  const attachShadowObserver = () => {
    const sr = document.body?.shadowRoot;
    if (sr && sr !== observedShadow) {
      shadowObserver.disconnect();
      observedShadow = sr;
      shadowObserver.observe(sr, {subtree: true, childList: true, attributes: true, characterData: true});
    }
  };
  const check = () => {
    if (done) return;
    attachShadowObserver();
    try {
      if (evalCond()) { cleanup(); resolve(true); return; }
    } catch (err) {
      cleanup();
      reject(err);
      return;
    }
    if (Date.now() >= deadline) {
      cleanup();
      resolve(false);
    }
  };
  const scheduleCheck = () => {
    if (done || scheduledTimer) return;
    scheduledTimer = setTimeout(() => {
      scheduledTimer = 0;
      check();
    }, 0);
  };
  const rootNode = document.documentElement || document;
  if (rootNode) {
    docObserver.observe(rootNode, {subtree: true, childList: true, attributes: true, characterData: true});
  }
  attachShadowObserver();
  document.addEventListener('focusin', scheduleCheck, true);
  const tick = () => {
    if (done) return;
    check();
    if (!done) rafId = requestAnimationFrame(tick);
  };
  rafId = requestAnimationFrame(tick);
  const timerId = setTimeout(() => {
    if (done) return;
    check();
    if (!done) { cleanup(); resolve(false); }
  }, timeoutMs);
});"""


def find_chromium_binary() -> str:
    env_bin = os.environ.get("CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "msedge", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    for cand in (
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ):
        if cand.is_file():
            return str(cand)
    raise RuntimeError("No Chromium/Chrome/Edge executable found on this machine")


@contextmanager
def chrome_profile_dir(parent: Path | None = None, *, prefix: str = "chrome-") -> Iterator[Path]:
    directory = tempfile.TemporaryDirectory(prefix=prefix, dir=parent)
    try:
        yield Path(directory.name)
    finally:
        # A Chrome helper can still write between scandir and rmdir after the
        # browser process has been reaped. Retry only removal of this profile.
        for delay in (0.05, 0.1, 0.2, None):
            try:
                directory.cleanup()
                break
            except OSError as exc:
                if exc.errno != errno.ENOTEMPTY or delay is None:
                    raise
                time.sleep(delay)


class CDPClient:
    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
        path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self._sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode("ascii")
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed unexpectedly")
            buf += chunk
        hdr, self._rx_buf = buf.split(b"\r\n\r\n", 1)
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest())
        if b" 101 " not in hdr.splitlines()[0] or expected not in hdr:
            raise RuntimeError("CDP WebSocket handshake invalid")
        self._next_id = 0
        self.console_errors: list[str] = []
        self.page_errors: list[str] = []

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass

    def _recv_exact(self, n: int) -> bytes:
        while len(self._rx_buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise RuntimeError("CDP WebSocket closed mid-frame")
            self._rx_buf += chunk
        out, self._rx_buf = self._rx_buf[:n], self._rx_buf[n:]
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        ln = len(payload)
        if ln < 126:
            hdr.append(0x80 | ln)
        elif ln < 65536:
            hdr.append(0x80 | 126); hdr.extend(struct.pack("!H", ln))
        else:
            hdr.append(0x80 | 127); hdr.extend(struct.pack("!Q", ln))
        hdr.extend(mask)
        self._sock.sendall(bytes(hdr) + bytes(b ^ mask[i & 3] for i, b in enumerate(payload)))

    def _recv_message(self) -> dict[str, Any]:
        frags = bytearray()
        while True:
            b0, b1 = self._recv_exact(2)
            fin, op, masked, ln = bool(b0 & 0x80), b0 & 0x0F, bool(b1 & 0x80), b1 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._recv_exact(8))[0]
            mk = self._recv_exact(4) if masked else b""
            data = self._recv_exact(ln)
            if masked:
                data = bytes(b ^ mk[i & 3] for i, b in enumerate(data))
            if op == 0x8:
                raise RuntimeError("CDP WebSocket closed by browser")
            if op == 0x9:
                self._send_frame(0xA, data); continue
            if op == 0xA:
                continue
            frags.extend(data)
            if fin:
                return json.loads(frags.decode("utf-8"))

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next_id += 1
        rid = self._next_id
        self._send_frame(0x1, json.dumps({"id": rid, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            inc = self._recv_message()
            if inc.get("id") == rid:
                if "error" in inc:
                    raise RuntimeError(f"CDP {method} failed: {inc['error']}")
                return inc.get("result", {})
            ev, ep = inc.get("method", ""), inc.get("params", {})
            if ev == "Runtime.exceptionThrown":
                self.page_errors.append(str(ep.get("exceptionDetails", {}).get("text") or ep.get("exceptionDetails")))
            elif ev == "Runtime.consoleAPICalled" and ep.get("type") == "error":
                self.console_errors.append(" ".join(str(a.get("value") or a.get("description") or "") for a in ep.get("args", [])))

    def eval_js(self, expr: str, await_promise: bool = True) -> Any:
        res = self.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": await_promise})
        if "exceptionDetails" in res:
            raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
        return res.get("result", {}).get("value")

    def screenshot(self, out_path: Path, full_page: bool = False) -> None:
        params: dict[str, Any] = {"format": "png"}
        if full_page:
            self.eval_js("window.scrollTo(0, 0); for (const r of [document, document.getElementById('managedPluginView')?.shadowRoot]) { const tb = r?.querySelector?.('.hg-topbar'); if (tb) { tb.dataset.prevPos = tb.style.position || ''; tb.style.position = 'relative'; } }")
            cs = self.call("Page.getLayoutMetrics").get("cssContentSize") or {}
            params["clip"] = {"x": 0, "y": 0, "width": max(320, int(cs.get("width", 1280))), "height": min(4200, max(480, int(cs.get("height", 800)))), "scale": 1}
            params["captureBeyondViewport"] = True
        try:
            res = self.call("Page.captureScreenshot", params)
        finally:
            if full_page:
                self.eval_js("for (const r of [document, document.getElementById('managedPluginView')?.shadowRoot]) { const tb = r?.querySelector?.('.hg-topbar'); if (tb) tb.style.position = tb.dataset.prevPos || ''; }")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(base64.b64decode(res["data"]))

    def set_device_metrics(
        self,
        width: int,
        height: int,
        *,
        dpr: float = 1.0,
        mobile: bool = False,
        touch: bool | None = None,
        color_scheme: str | None = None,
    ) -> None:
        self.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": height,
                "deviceScaleFactor": dpr,
                "mobile": mobile,
                "screenWidth": width,
                "screenHeight": height,
            },
        )
        enable_touch = mobile if touch is None else touch
        self.call(
            "Emulation.setTouchEmulationEnabled",
            {"enabled": True, "maxTouchPoints": 5} if enable_touch else {"enabled": False},
        )
        if color_scheme is not None:
            self.call(
                "Emulation.setEmulatedMedia",
                {"features": [{"name": "prefers-color-scheme", "value": color_scheme}]},
            )

    def wait_until(
        self,
        predicate_js: str,
        timeout: float = 12.0,
        *,
        poll_interval: float = 0.02,
        description: str | None = None,
    ) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.eval_js(predicate_js):
                return True
            time.sleep(poll_interval)
        raise TimeoutError(f"Timed out waiting for: {description or predicate_js}")

    def wait_for_js(
        self,
        expr: str,
        timeout: float = 5.0,
        *,
        label: str = "",
    ) -> None:
        deadline = time.monotonic() + timeout
        while True:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            script = (
                f"(typeof window.__waitFor === 'function' "
                f"? window.__waitFor((r, q) => ({expr}), {remaining_ms}) "
                f": '__not_ready__')"
            )
            try:
                res = self.eval_js(script)
                if res is True:
                    return
                if res == "__not_ready__" and time.monotonic() < deadline:
                    time.sleep(0.015)
                    continue
                suffix = f" ({label})" if label else ""
                raise AssertionError(f"Condition failed{suffix}: {expr}")
            except RuntimeError as exc:
                msg = str(exc)
                if (
                    "Execution context was destroyed" in msg
                    or "Cannot find context" in msg
                ) and time.monotonic() < deadline:
                    time.sleep(0.01)
                    continue
                raise

    def press_key(
        self,
        key: str,
        *,
        virtual_key_code: int | None = None,
        shift: bool = False,
    ) -> None:
        code = virtual_key_code if virtual_key_code is not None else _KEY_CODES[key]
        for event_type in ("keyDown", "keyUp"):
            event: dict[str, Any] = {
                "type": event_type,
                "key": key,
                "code": "Space" if key == " " else key,
                "windowsVirtualKeyCode": code,
                "modifiers": 8 if shift else 0,
            }
            # With no text, CDP keyDown does not synthesize Enter's
            # native button activation (Chromium's keypress event).
            if key == "Enter" and event_type == "keyDown":
                event["text"] = "\r"
                event["unmodifiedText"] = "\r"
            self.call("Input.dispatchKeyEvent", event)


class _QuietFixtureHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return


def terminate_process(proc: subprocess.Popen[Any], timeout: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        finally:
            proc.wait(timeout=timeout)
    except ProcessLookupError:
        pass


def serve_fixture_dir(
    directory: Path,
    stack: ExitStack,
    *,
    quiet: bool = True,
) -> str:
    """Serve a local directory over 127.0.0.1 with ExitStack-managed teardown."""
    handler_cls = _QuietFixtureHandler if quiet else SimpleHTTPRequestHandler
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0),
        partial(handler_cls, directory=str(directory)),
    )
    stack.callback(srv.server_close)
    server_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    server_thread.start()
    stack.callback(server_thread.join, 5.0)
    stack.callback(srv.shutdown)
    return f"http://127.0.0.1:{srv.server_port}"


def launch_chromium(
    profile_root: Path | None,
    stack: ExitStack,
    *,
    chrome_bin: str | None = None,
    extra_args: Sequence[str] = (),
    enable_domains: Sequence[str] = ("Page", "Runtime", "DOM"),
    startup_timeout: float = 45.0,
    retries: int = 2,
    terminate_timeout: float = 5.0,
    cwd: Path | str | None = None,
) -> CDPClient:
    """Launch an isolated headless Chromium instance and return a CDPClient."""
    binary = chrome_bin or find_chromium_binary()
    for idx in range(max(1, retries)):
        with ExitStack() as attempt_stack:
            prof = attempt_stack.enter_context(
                chrome_profile_dir(parent=profile_root, prefix=f"chrome-prof-{idx}-")
            )
            cmd = [
                binary,
                *DEFAULT_CHROMIUM_ARGS,
                f"--user-data-dir={prof}",
                *extra_args,
                "about:blank",
            ]
            popen_kwargs: dict[str, Any] = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if cwd is not None:
                popen_kwargs["cwd"] = cwd
            proc = subprocess.Popen(cmd, **popen_kwargs)
            attempt_stack.callback(terminate_process, proc, terminate_timeout)
            port_f = prof / "DevToolsActivePort"
            deadline = time.time() + startup_timeout
            cdp_port: int | None = None
            ws_url = ""
            while time.time() < deadline and proc.poll() is None:
                if cdp_port is None and port_f.is_file():
                    lines = port_f.read_text(encoding="utf-8").splitlines()
                    cdp_port = int(lines[0].strip()) if lines and lines[0].strip().isdigit() else None
                if cdp_port is not None:
                    try:
                        with no_proxy_open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0) as resp:
                            pages = [
                                target
                                for target in json.loads(resp.read().decode("utf-8"))
                                if target.get("type") == "page" and target.get("webSocketDebuggerUrl")
                            ]
                            if pages:
                                ws_url = str(pages[0]["webSocketDebuggerUrl"])
                                break
                    except Exception:
                        pass
                time.sleep(0.05)
            if not ws_url:
                continue
            cdp = CDPClient(ws_url)
            attempt_stack.callback(cdp.close)
            for domain in enable_domains:
                cdp.call(f"{domain}.enable")
            stack.push(attempt_stack.pop_all())
            return cdp
    raise RuntimeError("Timed out waiting for headless Chromium CDP target")
