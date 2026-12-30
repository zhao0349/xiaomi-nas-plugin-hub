"""Hub release version shared by the installed service and the native market entry."""

from __future__ import annotations

import re
from pathlib import Path


def parse_version(value: str) -> tuple[int, int, int]:
    if not isinstance(value, str):
        raise ValueError("Expected a Hub version in major.minor.patch format")
    number = r"(0|[1-9][0-9]*)"
    match = re.fullmatch(rf"{number}\.{number}\.{number}", value)
    if match is None:
        raise ValueError("Expected a Hub version in major.minor.patch format")
    return int(match[1]), int(match[2]), int(match[3])


HUB_VERSION = Path(__file__).with_name("VERSION").read_text(encoding="ascii").strip()
