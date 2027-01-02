#!/usr/bin/env python3
"""First-party NAS runtime entrypoint for PC Backup (`pcbackup`)."""

from __future__ import annotations

import sys
from pathlib import Path

_RUNTIME_DIR = Path(__file__).resolve().parent
for _candidate in (_RUNTIME_DIR, _RUNTIME_DIR / "_vendor"):
    _candidate_str = str(_candidate)
    if _candidate.is_dir() and _candidate_str not in sys.path:
        sys.path.insert(0, _candidate_str)

from xmhub_pcbackup.cli import run_pcbackup_cli


def main(argv: list[str] | None = None) -> int:
    return run_pcbackup_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
