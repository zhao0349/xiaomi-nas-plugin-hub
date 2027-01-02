"""Shared test helpers and module loader for Device Manager backend tests."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from tests._helpers import FakeClock, REPO_ROOT, UnixHTTPHandler, start_test_server

SERVER_PATH = REPO_ROOT / "adapters" / "devicemanager" / "runtime" / "server.py"


def load_dm_module():
    """Load and cache the Device Manager runtime server module."""
    existing = sys.modules.get("devicemanager_server")
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location("devicemanager_server", SERVER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["devicemanager_server"] = module
    spec.loader.exec_module(module)
    return module


dm = load_dm_module()


def mountinfo_entry(path: Path, mount_id: int = 36) -> str:
    """Format a synthetic /proc/self/mountinfo line for *path*."""
    escaped = str(path.absolute())
    for char, octal in (("\\", "\\134"), (" ", "\\040"), ("\t", "\\011"), ("\n", "\\012")):
        escaped = escaped.replace(char, octal)
    return f"{mount_id} 1 0:39 / {escaped} rw shared:1 - fuse.cfs cfs rw\n"


__all__ = [
    "FakeClock",
    "REPO_ROOT",
    "SERVER_PATH",
    "UnixHTTPHandler",
    "dm",
    "load_dm_module",
    "mountinfo_entry",
    "start_test_server",
]
