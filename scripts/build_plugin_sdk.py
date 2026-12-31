#!/usr/bin/env python3
"""Build the standalone, stdlib-only developer CLI for use outside the Hub checkout."""
import argparse
import json
from pathlib import Path
import subprocess
import zipfile


ROOT = Path(__file__).resolve().parents[1]
VERSION_PATH = "plugin_sdk/VERSION"
MIN_HUB_PATH = "plugin_sdk/MIN_HUB_VERSION"
FILES = (
    "plugin_sdk/__init__.py", "plugin_sdk/cli.py", "plugin_sdk/runtime.py",
    "plugin_sdk/publisher.py", "plugin_sdk/preview.py", "plugin_sdk/scaffold.py",
    VERSION_PATH, MIN_HUB_PATH,
    "plugin_sdk/templates/index.html", "plugin_sdk/templates/static.js", "plugin_sdk/templates/wsgi.js",
    "plugin_sdk/templates/app.py", "plugin_sdk/templates/icon.png",
    "plugin_sdk/templates/gitignore.txt", "plugin_sdk/templates/README.md.tmpl",
    "hub/manifest.py", "hub/signing.py", "scripts/prepare_catalog_branch.py",
)


def build(output: Path, *, source: Path = ROOT, commit: str | None = None) -> None:
    def read(path: str) -> bytes:
        if commit is None:
            return (source / path).read_bytes()
        return subprocess.check_output(["git", "show", f"{commit}:{path}"], cwd=source)

    output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        def write(name: str, data: bytes) -> None:
            # Stable timestamps and modes keep signed drafts reusable across clean checkouts.
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED)

        for name in FILES:
            write(name, read(name))
        for package in ("hub", "scripts"):
            write(package + "/__init__.py", b"")
        write("__main__.py", b"from plugin_sdk.cli import main\nmain()\n")
        write("plugin_sdk/LICENSE", read("LICENSE"))
        write("plugin_sdk/COPYING.md", read("COPYING.md"))


def release_names(version: str) -> tuple[str, str]:
    stem = f"xmhub-plugin-{version}"
    return stem + ".pyz", stem + ".pyz.sig"


def legacy_release_names(version: str) -> tuple[str, str, str]:
    stem = f"xmhub-plugin-{version}"
    return stem + ".pyz", stem + ".json", stem + ".json.sig"


def release_metadata(archive: Path, version: str, commit: str, minimum: str) -> dict[str, str]:
    from hub.signing import sha256_digest
    return {"file": archive.name, "version": version, "sourceCommit": commit,
            "minHubVersion": minimum, "sha256": sha256_digest(archive)}


def _scan_archive_members(archive: Path) -> None:
    from scripts.verify_release import verify_public_member
    with zipfile.ZipFile(archive, "r") as zf:
        for item in zf.infolist():
            if not item.is_dir():
                verify_public_member(item.filename, zf.read(item))


def build_release(output: Path, source: Path, version: str, commit: str, key: Path) -> None:
    from hub.signing import sign_detached
    source_version = subprocess.check_output(["git", "show", f"{commit}:{VERSION_PATH}"], cwd=source, text=True).strip()
    if source_version != version:
        raise ValueError(f"SDK version in {VERSION_PATH} ({source_version}) differs from requested version ({version})")
    archive, signature = (output / name for name in release_names(version))
    build(archive, source=source, commit=commit)
    _scan_archive_members(archive)
    sign_detached(archive, key, signature)


def verify_release(output: Path, version: str, minimum: str, key: Path) -> None:
    from hub.signing import verify_detached
    archive, signature = (output / name for name in release_names(version))
    verify_detached(archive, signature, key)
    with zipfile.ZipFile(archive, "r") as zf:
        actual_version = zf.read(VERSION_PATH).decode("ascii").strip()
        actual_min = zf.read(MIN_HUB_PATH).decode("ascii").strip()
    if actual_version != version or actual_min != minimum:
        raise ValueError("SDK archive version or minHubVersion differs from the release")
    _scan_archive_members(archive)


def _parse_numeric_version(version: str) -> tuple[int, ...] | None:
    parts = version.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    return tuple(int(part) for part in parts)


def check_version_bump(base: str, head: str, *, source: Path = ROOT) -> list[str]:
    changed = {
        path.decode("utf-8", errors="surrogateescape")
        for path in subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, head],
            cwd=source,
        ).split(b"\0")
        if path
    }
    touched = sorted(changed & (set(FILES) - {VERSION_PATH}))
    if not touched:
        return []
    try:
        base_version = subprocess.check_output(
            ["git", "show", f"{base}:{VERSION_PATH}"], cwd=source, text=True, stderr=subprocess.DEVNULL
        ).strip()
    except subprocess.CalledProcessError:
        base_version = ""
    head_version = subprocess.check_output(
        ["git", "show", f"{head}:{VERSION_PATH}"], cwd=source, text=True
    ).strip()
    base_tuple = _parse_numeric_version(base_version) if base_version else None
    head_tuple = _parse_numeric_version(head_version) if head_version else None
    bumped = (
        VERSION_PATH in changed
        and bool(head_version)
        and head_version != base_version
        and (base_tuple is None or head_tuple is None or head_tuple > base_tuple)
    )
    if not bumped:
        raise ValueError(
            f"Packaged SDK files changed ({', '.join(touched)}) without bumping {VERSION_PATH} "
            f"({base_version or '<missing>'} -> {head_version or '<missing>'}). "
            f"Bump {VERSION_PATH} in the same change."
        )
    return touched


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output)
