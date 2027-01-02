"""Shared test helpers and runtime sys.path registration for NVR backend tests."""

from __future__ import annotations

import io
import sqlite3
import sys
import threading
from pathlib import Path

from hub.security import DataPoolSandbox, SecurityBoundaryError

REPO_ROOT = Path(__file__).resolve().parents[1]
NVR_RUNTIME_DIR = REPO_ROOT / "adapters" / "nvr" / "runtime"


def ensure_nvr_runtime_path() -> None:
    runtime_str = str(NVR_RUNTIME_DIR)
    if runtime_str not in sys.path:
        sys.path.insert(0, runtime_str)


ensure_nvr_runtime_path()

from xmhub_nvr.service import NvrHTTPServer as NvrHTTPServer  # noqa: E402


class FakeMediaResponse:
    def __init__(self, method="GET", headers=None):
        self.command = method
        self.headers = headers or {}
        self.sent = {}
        self.wfile = io.BytesIO()
        self.writes = []
        self.wfile.write = self._write

    def _write(self, data):
        self.writes.append(len(data))
        return io.BytesIO.write(self.wfile, data)

    def send_response(self, status):
        self.status = status

    def send_header(self, name, value):
        self.sent[name] = value

    def end_headers(self):
        pass


class FakeRecordingIndex:
    def __init__(self, work):
        self.lock = threading.RLock()
        self.state_dir = work
        self.device_time_zone = "UTC"
        self.sandbox = DataPoolSandbox(work / "pool", "100")
        self.directory = self.sandbox.data_root / "Cameras"
        self.directory.mkdir(parents=True)
        self.database_path = work / "nvr.db"
        self.db = sqlite3.connect(self.database_path)
        self.db.execute(
            "CREATE TABLE recordings(id TEXT PRIMARY KEY,camera_id TEXT,file_path TEXT,format TEXT,"
            "started_at TEXT,ended_at TEXT,duration REAL,file_size INTEGER)"
        )

    def camera(self, cam):
        if cam == "cam":
            return {"enabled": True, "audioEnabled": True, "subUrlMasked": "rtsp://camera.test/sub"}
        raise SecurityBoundaryError("CAMERA_NOT_FOUND", "unknown", 404)

    def recording_root(self):
        return self.directory

    def running(self):
        return True

    def api_headers(self):
        return {"X-Test-Auth": "ok"}

    def add(self, rid, file, *, cam="cam", start="2026-01-01 00:00:00", end="2026-01-01 00:00:30"):
        self.db.execute(
            "INSERT INTO recordings(id,camera_id,file_path,format,started_at,ended_at,duration,file_size)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (rid, cam, str(file), "h264", start, end, 30.0, file.stat().st_size),
        )
        self.db.commit()
