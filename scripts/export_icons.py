"""Render the original market and plugin SVGs with the development tool resvg-py."""

from pathlib import Path

import resvg_py


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    for source in sorted((root / "assets" / "icons").glob("*.svg")):
        plugin = source.stem
        target = (
            root / "hub/web/icon.png"
            if plugin == "hub-store"
            else root / "adapters" / plugin / "assets" / f"{plugin}.png"
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(resvg_py.svg_to_bytes(svg_path=str(source), skip_system_fonts=True))


if __name__ == "__main__":
    main()
