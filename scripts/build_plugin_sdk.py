#!/usr/bin/env python3
"""Build the standalone, stdlib-only developer CLI for use outside the Hub checkout."""
import argparse
from pathlib import Path
import zipfile


ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "plugin_sdk/__init__.py", "plugin_sdk/cli.py", "plugin_sdk/runtime.py",
    "plugin_sdk/publisher.py", "plugin_sdk/preview.py",
    "hub/manifest.py", "hub/signing.py", "scripts/prepare_catalog_branch.py",
)


def build(output):
    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name in FILES:
            archive.writestr(name, (ROOT / name).read_bytes())
        for package in ("hub", "scripts"):
            archive.writestr(package + "/__init__.py", "")
        archive.writestr("__main__.py", "from plugin_sdk.cli import main\nmain()\n")
        archive.write(ROOT / "LICENSE", "plugin_sdk/LICENSE")
        archive.write(ROOT / "COPYING.md", "plugin_sdk/COPYING.md")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output)
