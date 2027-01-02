#!/usr/bin/env python3
"""First-party runtime entrypoint for Docker Console (`dockerctl`)."""

from __future__ import annotations

import sys
from pathlib import Path

_runtime_dir = Path(__file__).resolve().parent
for _path in (_runtime_dir / "_vendor", _runtime_dir):
    if _path.is_dir() and str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from xmhub_dockerctl.http_server import run_dockerctl_cli


def main(argv: list[str] | None = None) -> int:
    return run_dockerctl_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
