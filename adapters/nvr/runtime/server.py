#!/usr/bin/env python3
"""Start the first-party NVR service with the modules shipped in this release."""

import sys
from pathlib import Path

_runtime_dir = Path(__file__).resolve().parent
sys.path.insert(0, str(_runtime_dir))
sys.path.insert(0, str(_runtime_dir / "_vendor"))

from hub.services.nvr_service import main


if __name__ == "__main__":
    raise SystemExit(main())
