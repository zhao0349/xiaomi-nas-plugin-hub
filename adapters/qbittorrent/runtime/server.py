#!/usr/bin/env python3
"""First-party runtime entrypoint for qBittorrent Download (`qbittorrent`)."""

from __future__ import annotations

import sys
from pathlib import Path

_runtime_dir = Path(__file__).resolve().parent
for _path in (_runtime_dir / "_vendor", _runtime_dir):
    if _path.is_dir() and str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from shared.plugin_families.downloader.http_server import run_download_cli
from xmhub_qbittorrent.driver import QBITTORRENT_ENGINE_SPEC, build_qbittorrent_driver


def main(argv: list[str] | None = None) -> int:
    return run_download_cli(
        provider_id="qbittorrent",
        default_port=18122,
        default_socket="/run/xiaomi-qbittorrent/http.sock",
        argv=argv,
        driver_factory=build_qbittorrent_driver,
        engine_spec=QBITTORRENT_ENGINE_SPEC,
    )


if __name__ == "__main__":
    raise SystemExit(main())
