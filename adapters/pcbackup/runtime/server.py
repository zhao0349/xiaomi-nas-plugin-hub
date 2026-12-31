#!/usr/bin/env python3
"""First-party NAS runtime entrypoint for PC Backup (`pcbackup`)."""

from __future__ import annotations

import sys
from pathlib import Path

_resolved = Path(__file__).resolve()
_runtime_dir = _resolved.parent
if str(_runtime_dir) not in sys.path:
    sys.path.insert(0, str(_runtime_dir))
_candidates = [_runtime_dir / "_vendor"]
if len(_resolved.parents) > 3:
    _candidates.append(_resolved.parents[3])
for candidate in _candidates:
    if (candidate / "hub" / "security.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

from backend.pcbackup_service import run_pcbackup_cli


def main(argv: list[str] | None = None) -> int:
    return run_pcbackup_cli(argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
