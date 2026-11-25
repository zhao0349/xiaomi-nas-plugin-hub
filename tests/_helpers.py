"""Shared offline test fixtures and helpers for Xiaomi NAS Plugin Hub tests."""

from __future__ import annotations

import http.client
import json
import socket
from pathlib import Path
from typing import Any
from urllib.request import HTTPHandler, Request

REPO_ROOT = Path(__file__).resolve().parents[1]


class UnixHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass connecting to an AF_UNIX socket."""

    def __init__(self, sock_path: Path, host: str = "localhost", timeout: float = 5.0) -> None:
        super().__init__(host, timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(str(self._sock_path))
        self.sock = sock


class UnixHTTPHandler(HTTPHandler):
    """urllib handler routing HTTP requests over an AF_UNIX socket."""

    def __init__(self, sock_path: Path) -> None:
        super().__init__()
        self._sock_path = sock_path

    def http_open(self, req: Request):
        return self.do_open(
            lambda host, timeout=5.0, **kwargs: UnixHTTPConnection(
                self._sock_path, host=host, timeout=timeout
            ),
            req,
        )


def create_fake_minas_checkout(base: Path) -> Path:
    """Create a minimal fake minas_plugin checkout covering dockerctl, pcbackup, and motrix."""
    minas = base / "minas-fixture"

    dockerctl = minas / "xiaomi-nas-plugin-dockerctl"
    (dockerctl / "src" / "files").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (dockerctl / "scripts").mkdir(parents=True, exist_ok=True)
    (dockerctl / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# dockerctl\n", encoding="utf-8")
    (dockerctl / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho dockerctl\n", encoding="utf-8")
    (dockerctl / "scripts" / "skopeo-container").write_text("#!/bin/sh\necho skopeo\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "index.html").write_text("<html>dockerctl</html>\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "app.js").write_text("console.log('dockerctl');\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "config").write_text("{}\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "dockerctl.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (dockerctl / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    pcbackup = minas / "xiaomi-nas-plugin-pcbackup"
    (pcbackup / "src" / "files").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "ui").mkdir(parents=True, exist_ok=True)
    (pcbackup / "src" / "files" / "httpd.py").write_text("#!/usr/bin/env python3\n# pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "files" / "server.sh").write_text("#!/bin/sh\necho pcbackup\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "index.html").write_text("<html>pcbackup</html>\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "app.js").write_text("console.log('pcbackup');\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "style.css").write_text("body{}\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "config").write_text('{"name":"pcbackup"}\n', encoding="utf-8")
    (pcbackup / "src" / "ui" / "pcbackup.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (pcbackup / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    motrix = minas / "xiaomi-nas-plugin-motrix"
    (motrix / "src" / "files").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "ui" / "assets").mkdir(parents=True, exist_ok=True)
    (motrix / "deploy").mkdir(parents=True, exist_ok=True)
    (motrix / "scripts").mkdir(parents=True, exist_ok=True)
    (motrix / "licenses").mkdir(parents=True, exist_ok=True)
    (motrix / "src" / "files" / "web_proxy.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "deploy" / "ensure-egress.sh").write_text("#!/bin/sh\necho egress\n", encoding="utf-8")
    (motrix / "deploy" / "patch-web-assets.py").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (motrix / "scripts" / "control").write_text("#!/bin/sh\necho control\n", encoding="utf-8")
    (motrix / "licenses" / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (motrix / "src" / "ui" / "index.html").write_text("<html><body>motrix</body></html>\n", encoding="utf-8")
    (motrix / "src" / "ui" / "assets" / "window-chrome-CZCTzY6z.js").write_text("console.log('motrix');\n", encoding="utf-8")
    (motrix / "src" / "ui" / "config").write_text('{"title":"Motrix 下载"}\n', encoding="utf-8")
    (motrix / "src" / "ui" / "motrix.cgi").write_text("#!/bin/sh\necho cgi\n", encoding="utf-8")
    (motrix / "src" / "ui" / "icon.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    return minas


class FakeClock:
    """Deterministic monotonic + wall-clock test helper."""

    def __init__(self, boottime: float = 100.0, walltime: float = 1700000000.0) -> None:
        self.boottime = boottime
        self.walltime = walltime

    def advance(self, sec: float) -> None:
        self.boottime += sec
        self.walltime += sec

    def __call__(self) -> float:
        return self.boottime

    def wall(self) -> float:
        return self.walltime
