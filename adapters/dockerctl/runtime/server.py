#!/usr/bin/env python3
"""First-party runtime entrypoint for Docker Console (`dockerctl`)."""

from __future__ import annotations

import sys
from pathlib import Path

for candidate in (Path("/data/plugin/plugin-hub/current"), Path(__file__).resolve().parents[3]):
    if (candidate / "hub" / "services" / "dockerctl_service.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

from hub.services.dockerctl_service import run_dockerctl_cli


def main(argv: list[str] | None = None) -> int:
    return run_dockerctl_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
