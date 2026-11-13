#!/usr/bin/env python3
"""First-party runtime entrypoint for qBittorrent Download (`qbittorrent`)."""

from __future__ import annotations

import sys
from pathlib import Path

for candidate in (Path("/data/plugin/plugin-hub/current"), Path(__file__).resolve().parents[3]):
    if (candidate / "hub" / "services" / "download_service.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

from hub.services.download_service import run_download_cli


def main(argv: list[str] | None = None) -> int:
    return run_download_cli(
        provider_id="qbittorrent",
        default_port=18122,
        default_socket="/run/xiaomi-qbittorrent/http.sock",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
