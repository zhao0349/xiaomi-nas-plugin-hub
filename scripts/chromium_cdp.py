"""Chromium DevTools client shared by the browser walkthroughs."""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import socket
import struct
import tempfile
import time
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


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
