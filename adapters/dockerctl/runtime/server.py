#!/usr/bin/env python3
"""First-party runtime entrypoint for Docker Console (`dockerctl`)."""

from __future__ import annotations

import sys
from pathlib import Path

_resolved = Path(__file__).resolve()
_runtime_dir = str(_resolved.parent)
if _runtime_dir not in sys.path:
    sys.path.insert(0, _runtime_dir)
_candidates = [_resolved.parent / "_vendor"]
if len(_resolved.parents) > 3:
    _candidates.append(_resolved.parents[3])
for candidate in _candidates:
    if (candidate / "hub" / "services" / "dockerctl_service.py").is_file():
        if str(candidate) not in sys.path:
            sys.path.insert(0, str(candidate))
        break

from backend.standalone_ops import StandaloneContainerController
from hub.services.dockerctl_service import run_dockerctl_cli


def main(argv: list[str] | None = None) -> int:
    return run_dockerctl_cli(argv=argv, standalone_factory=StandaloneContainerController)


if __name__ == "__main__":
    raise SystemExit(main())
