"""PyInstaller windowed GUI launcher (defaults to launching the 4-panel GUI)."""

from __future__ import annotations

import sys

from companion.pcbackup.cli import main

if __name__ == "__main__":
    argv = sys.argv[1:]
    raise SystemExit(main(argv if argv else ["gui"]))
