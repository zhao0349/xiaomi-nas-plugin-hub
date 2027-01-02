#!/usr/bin/env python3
"""Start the first-party NVR service with the modules shipped in this release."""

import sys
from pathlib import Path

_RUNTIME_DIR = Path(__file__).resolve().parent
for _entry in (str(_RUNTIME_DIR / "_vendor"), str(_RUNTIME_DIR)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from xmhub_nvr.service import main


if __name__ == "__main__":
    raise SystemExit(main())
