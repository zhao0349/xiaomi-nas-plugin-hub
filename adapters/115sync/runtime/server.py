#!/usr/bin/env python3
"""First-party runtime entrypoint for 115 Cloud Backup (`115sync`)."""

from __future__ import annotations

import sys
from pathlib import Path

_resolved = Path(__file__).resolve()
_candidates = [_resolved.parent / "_vendor"]
if len(_resolved.parents) > 3:
    _candidates.append(_resolved.parents[3])
for candidate in _candidates:
    if (candidate / "shared" / "plugin_families" / "cloudsync" / "cloudsync_service.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

from shared.plugin_families.cloudsync.cloudsync_service import run_cloudsync_cli


def main(argv: list[str] | None = None) -> int:
    return run_cloudsync_cli(
        provider_id="115sync",
        default_port=18115,
        default_socket="/run/xiaomi-115-sync/http.sock",
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
