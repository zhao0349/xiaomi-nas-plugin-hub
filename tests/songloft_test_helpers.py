"""Shared WSGI, fake engine, and package-import fixtures for Songloft tests."""

from __future__ import annotations

import json
import shutil
import sys
from io import BytesIO
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SONGLOFT_RUNTIME = REPO_ROOT / "adapters/songloft/runtime"
PATCHES = REPO_ROOT / "adapters/songloft/patches"
for _path in (str(SONGLOFT_RUNTIME), str(REPO_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from hub import log_utils  # noqa: E402
from hub.security import DataPoolSandbox  # noqa: E402
from xmhub_songloft import app as songloft_app  # noqa: E402
from xmhub_songloft import engine as songloft_engine  # noqa: E402
from xmhub_songloft import library as _songloft_library  # noqa: E402, F401
from xmhub_songloft import local_music as _songloft_local_music  # noqa: E402, F401
from xmhub_songloft.dlna import Device, DlnaError, _index_devices  # noqa: E402
from xmhub_songloft.engine import Engine  # noqa: E402
from xmhub_songloft.local_player import LocalPlayer  # noqa: E402
from xmhub_songloft.songloft_api import ApiError, Songloft  # noqa: E402

_songloft_engine = songloft_engine


def _find_node() -> str:
    node = shutil.which("node")
    if node:
        return node
    toolcache = Path("/opt/hostedtoolcache/node")
    if toolcache.is_dir():
        for cand in sorted(toolcache.glob("*/*/bin/node"), reverse=True):
            if cand.is_file():
                return str(cand)
    raise AssertionError("node executable is required for MIoT patch tests")


def _wsgi_call(application, method: str, path: str, *, query: str = "", body: dict | None = None):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    captured = {}

    def start_response(status, headers):
        captured["status"] = int(status.split(" ", 1)[0])
        captured["headers"] = dict(headers)

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "REMOTE_USER": "u10001",
        "CONTENT_TYPE": "application/json" if body is not None else "",
        "CONTENT_LENGTH": str(len(raw)) if body is not None else "",
        "wsgi.input": BytesIO(raw),
    }
    chunks = b"".join(application(environ, start_response))
    return captured["status"], json.loads(chunks.decode("utf-8"))


class _FakeEngine:
    base_url = "http://127.0.0.1:18126"

    @staticmethod
    def state():
        return {"running": True}

    @staticmethod
    def local_media_url(base, song_id, peer):
        return f"{base}/api/v1/songs/{song_id}/play?hub_ticket=test"


class _FakeSandbox:
    owner_id = "u10001"

    @staticmethod
    def normalize_logical_and_host_path(path):
        return path, Path(path)


__all__ = [
    "ApiError",
    "DataPoolSandbox",
    "Device",
    "DlnaError",
    "Engine",
    "LocalPlayer",
    "PATCHES",
    "REPO_ROOT",
    "SONGLOFT_RUNTIME",
    "Songloft",
    "_FakeEngine",
    "_FakeSandbox",
    "_find_node",
    "_index_devices",
    "_songloft_engine",
    "_songloft_library",
    "_songloft_local_music",
    "_wsgi_call",
    "log_utils",
    "songloft_app",
    "songloft_engine",
]
