"""Windowed launcher for direct starts and the Windows URL protocol."""

from __future__ import annotations

import sys

from companion.pcbackup.cli import main as companion_main
from companion.pcbackup.web_launch import OPEN_URI


def main(argv: list[str]) -> int:
    if argv[:1] == ["--open-uri"]:
        # Only a window activation can originate from a web page.
        if len(argv) != 2 or argv[1].lower() not in (OPEN_URI, OPEN_URI + "/"):
            return 2
        return companion_main(["gui"])
    return companion_main(argv or ["gui"])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
