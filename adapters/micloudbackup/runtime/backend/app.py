"""WSGI entrypoint shim for Xiaomi Cloud Backup unix-http runtime."""

from __future__ import annotations

import sys
from pathlib import Path

_RUNTIME_DIR = str(Path(__file__).resolve().parents[1])
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)

import xmhub_micloudbackup.app as _impl

for _name in ("application", "defer_update", "begin_shutdown", "shutdown"):
    if hasattr(_impl, _name):
        globals()[_name] = getattr(_impl, _name)
