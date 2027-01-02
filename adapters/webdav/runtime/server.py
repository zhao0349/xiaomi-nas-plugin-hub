#!/usr/bin/env python3
"""First-party runtime entrypoint for WebDAV File Bridge (`webdav`)."""

from __future__ import annotations

import sys
from pathlib import Path

_vendor = Path(__file__).resolve().parent / "_vendor"
if _vendor.is_dir() and str(_vendor) not in sys.path:
    sys.path.insert(0, str(_vendor))

from hub.services.webdav_service import run_webdav_cli


def main(argv: list[str] | None = None) -> int:
    return run_webdav_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
