#!/usr/bin/env python3
"""Start the first-party NVR service with the modules shipped in this release."""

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

from backend.nvr_service import main


if __name__ == "__main__":
    raise SystemExit(main())
