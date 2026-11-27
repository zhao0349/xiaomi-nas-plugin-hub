"""PyInstaller console CLI launcher (automation & CI verification entrypoint)."""

from __future__ import annotations

import sys

from companion.pcbackup.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
