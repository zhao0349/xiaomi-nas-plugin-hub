#!/usr/bin/env python3
"""First-party runtime entrypoint for AliyunDrive Backup (`aliyundrivesync`)."""

from __future__ import annotations

import sys
from pathlib import Path

_runtime_dir = Path(__file__).resolve().parent
_vendor_dir = _runtime_dir / "_vendor"
for candidate in (_runtime_dir, _vendor_dir):
    if candidate.is_dir() and str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from xmhub_aliyundrivesync import run_aliyundrivesync_cli


def main(argv: list[str] | None = None) -> int:
    return run_aliyundrivesync_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
