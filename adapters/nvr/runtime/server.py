#!/usr/bin/env python3
"""Start the first-party NVR service with the modules shipped in this release."""

import sys
from pathlib import Path

_vendor = Path(__file__).resolve().parent / "_vendor"
if _vendor.is_dir() and str(_vendor) not in sys.path:
    sys.path.insert(0, str(_vendor))

from hub.services.nvr_service import main


if __name__ == "__main__":
    raise SystemExit(main())
