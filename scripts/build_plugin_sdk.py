#!/usr/bin/env python3
"""Build the standalone, stdlib-only developer CLI for use outside the Hub checkout."""
import argparse
from pathlib import Path
import shutil
import subprocess
import zipfile


ROOT = Path(__file__).resolve().parents[1]
VERSION_PATH = "plugin_sdk/VERSION"
MIN_HUB_PATH = "plugin_sdk/MIN_HUB_VERSION"
FIRST_WORKFLOW_VERSION = (1, 6, 2)
PUBLISH_WORKFLOW = ".github/workflows/publish-extension.yml"
CALLER_TEMPLATE = "plugin_sdk/templates/release.yml.tmpl"
CALLER_MEMBER = CALLER_TEMPLATE.removesuffix(".tmpl")
FILES = (
    "plugin_sdk/__init__.py", "plugin_sdk/cli.py", "plugin_sdk/runtime.py", "plugin_sdk/media.js",
    "plugin_sdk/publisher.py", "plugin_sdk/preview.py", "plugin_sdk/scaffold.py",
    VERSION_PATH, MIN_HUB_PATH,
    "plugin_sdk/templates/index.html", "plugin_sdk/templates/static.js", "plugin_sdk/templates/wsgi.js",
    "plugin_sdk/templates/media.html", "plugin_sdk/templates/media.js", "plugin_sdk/templates/media_app.py",
    "plugin_sdk/templates/app.py", "plugin_sdk/templates/icon.png",
    "plugin_sdk/templates/gitignore.txt", "plugin_sdk/templates/README.md.tmpl", CALLER_TEMPLATE,
    "hub/http_delivery.py", "hub/manifest.py", "hub/signing.py", "scripts/prepare_catalog_branch.py",
)
MAPPED_FILES: tuple[tuple[str, str], ...] = (
    ("LICENSE", "plugin_sdk/LICENSE"),
    ("COPYING.md", "plugin_sdk/COPYING.md"),
)


def packaged_source_paths() -> frozenset[str]:
    return frozenset((*FILES, *(src for src, _ in MAPPED_FILES)))


def build(output: Path, *, source: Path = ROOT, commit: str | None = None,
          release_version: str | None = None) -> None:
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
            data = read(name)
            # An untagged source build must not install a caller for an unpublished tag.
            if name == CALLER_TEMPLATE and release_version is not None:
                write(CALLER_MEMBER, data.replace(b"__SDK_VERSION__", release_version.encode("ascii")))
            else:
                write(name, data)
        for package in ("hub", "scripts"):
            write(package + "/__init__.py", b"")
        write("__main__.py", b"from plugin_sdk.cli import main\nmain()\n")
        for src_path, archive_name in MAPPED_FILES:
            write(archive_name, read(src_path))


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


def check_release_source(source: Path, revision: str, version: str) -> None:
    """Check the candidate before signing and the fetched immutable tag before publication."""
    from hub.version import parse_version
    source_version = subprocess.check_output(["git", "show", f"{revision}:{VERSION_PATH}"], cwd=source, text=True).strip()
    if source_version != version:
        raise ValueError(f"SDK version in {VERSION_PATH} ({source_version}) differs from requested version ({version})")
    if parse_version(version) < FIRST_WORKFLOW_VERSION:
        return
    try:
        workflow = subprocess.check_output(
            ["git", "cat-file", "blob", f"{revision}:{PUBLISH_WORKFLOW}"], cwd=source, stderr=subprocess.DEVNULL
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Missing {PUBLISH_WORKFLOW} at {revision}") from exc
    keys = {line.strip() for line in workflow.splitlines()}
    if not {b"workflow_call:", b"sdk_version:", b"PLUGIN_SOURCE_SIGNING_KEY:"} <= keys:
        raise ValueError(f"{PUBLISH_WORKFLOW} at {revision} lacks the required workflow_call interface")


def _scan_archive_members(archive: Path) -> None:
    from scripts.verify_release import verify_public_member
    with zipfile.ZipFile(archive, "r") as zf:
        for item in zf.infolist():
            verify_public_member(item.filename, zf.read(item))


def build_release(output: Path, source: Path, version: str, commit: str, key: Path, *,
                  draft: Path | None = None) -> None:
    from hub.signing import sha256_digest, sign_detached
    from hub.version import parse_version
    check_release_source(source, commit, version)
    archive, signature = (output / name for name in release_names(version))
    caller_version = version if parse_version(version) >= FIRST_WORKFLOW_VERSION else None
    build(archive, source=source, commit=commit, release_version=caller_version)
    _scan_archive_members(archive)
    if draft and (draft / archive.name).is_file() and sha256_digest(draft / archive.name) != sha256_digest(archive):
        raise ValueError(f"Draft release sdk-v{version} archive {archive.name} differs from commit build")
    if draft and (draft / signature.name).is_file():
        shutil.copyfile(draft / signature.name, signature)
    else:
        sign_detached(archive, key, signature)


def verify_release(output: Path, version: str, minimum: str, key: Path) -> None:
    from hub.signing import verify_detached
    from hub.version import parse_version
    archive, signature = (output / name for name in release_names(version))
    verify_detached(archive, signature, key)
    _scan_archive_members(archive)
    with zipfile.ZipFile(archive, "r") as zf:
        actual_version = zf.read(VERSION_PATH).decode("ascii").strip()
        actual_min = zf.read(MIN_HUB_PATH).decode("ascii").strip()
        if actual_version != version or actual_min != minimum:
            raise ValueError("SDK archive version or minHubVersion differs from the release")
        if parse_version(version) >= FIRST_WORKFLOW_VERSION:
            if CALLER_MEMBER not in zf.namelist():
                raise ValueError("SDK archive lacks the release workflow for init")
            caller = [line.strip() for line in zf.read(CALLER_MEMBER).decode("utf-8").splitlines()]
            if (f"uses: zhao0349/xiaomi-nas-plugin-hub/{PUBLISH_WORKFLOW}@sdk-v{version}" not in caller
                    or f"sdk_version: '{version}'" not in caller):
                raise ValueError("SDK scaffold workflow does not reference this SDK release")


def check_version_bump(base: str, head: str, *, source: Path = ROOT) -> list[str]:
    from hub.version import parse_version

    changed = {
        path.decode("utf-8", errors="surrogateescape")
        for path in subprocess.check_output(
            ["git", "diff", "--name-only", "--no-renames", "-z", base, head, "--"],
            cwd=source,
        ).split(b"\0")
        if path
    }
    # The builder controls generated members; the called workflow lives on the SDK tag.
    inputs = (packaged_source_paths() - {VERSION_PATH}) | {"scripts/build_plugin_sdk.py", PUBLISH_WORKFLOW}
    touched = sorted(changed & inputs)
    if not touched and VERSION_PATH not in changed:
        return []

    def version_at(revision: str) -> str:
        try:
            return subprocess.check_output(
                ["git", "show", f"{revision}:{VERSION_PATH}"], cwd=source, text=True, stderr=subprocess.DEVNULL
            ).strip()
        except subprocess.CalledProcessError:
            return ""

    head_version = version_at(head)
    try:
        head_tuple = parse_version(head_version)
    except ValueError as exc:
        raise ValueError(
            f"Invalid SDK version in {VERSION_PATH} ({head_version or '<missing>'}): {exc}"
        ) from exc
    base_version = version_at(base)
    base_tuple = parse_version(base_version) if base_version else None
    if VERSION_PATH not in changed or (base_tuple is not None and head_tuple <= base_tuple):
        raise ValueError(
            f"SDK files changed ({', '.join(touched or [VERSION_PATH])}) without bumping {VERSION_PATH} "
            f"({base_version or '<missing>'} -> {head_version or '<missing>'}). "
            f"Bump {VERSION_PATH} in the same change."
        )
    return touched


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    build(parser.parse_args().output)
