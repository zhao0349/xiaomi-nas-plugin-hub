#!/usr/bin/env python3
"""First-party runtime entrypoint for 115 Cloud Backup (`115sync`)."""

from __future__ import annotations

import sys
from pathlib import Path

_runtime_dir = Path(__file__).resolve().parent
for _path in (_runtime_dir / "_vendor", _runtime_dir):
    if _path.is_dir() and str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from shared.plugin_families.cloudsync.http_server import run_cloudsync_cli
from xmhub_115sync.adapter import create_115_driver


def main(argv: list[str] | None = None) -> int:
    return run_cloudsync_cli(
        provider_id="115sync",
        default_port=18115,
        default_socket="/run/xiaomi-115-sync/http.sock",
        argv=argv,
        driver_factory=create_115_driver,
    )


if __name__ == "__main__":
    raise SystemExit(main())
