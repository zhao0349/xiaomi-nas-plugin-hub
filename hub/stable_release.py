"""The signed stable Hub release pointer shared by publication and device updates."""

import json
from pathlib import Path
import re

from .signing import sha256_digest
from .version import parse_version

MANIFEST_NAME = "hub-release.json"
SIGNATURE_NAME = MANIFEST_NAME + ".sig"
ARCHIVE_NAME = "xmhub-bootstrap.tar.gz"
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
FIELDS = {"schemaVersion", "version", "releaseTag", "assetName", "assetSize", "sha256"}
OPTIONAL_FIELDS = {"autoUpdate", "suppressUpdate"}


def is_auto_update_allowed(release: dict) -> bool:
    """Return whether automatic updates are allowed for this signed Hub release."""
    return release.get("autoUpdate", True) is True and not is_update_suppressed(release)


def is_update_suppressed(release: dict) -> bool:
    """Return whether online update/install pushes are suppressed for this Hub release."""
    return release.get("suppressUpdate", False) is True


def _validate(release: dict) -> None:
    if (not isinstance(release, dict)
            or not (FIELDS <= release.keys() <= (FIELDS | OPTIONAL_FIELDS))
            or type(release["schemaVersion"]) is not int or release["schemaVersion"] != 1):
        raise ValueError("Invalid Hub stable release schema")
    for key in OPTIONAL_FIELDS:
        if key in release and type(release[key]) is not bool:
            raise ValueError(f"Invalid Hub stable release {key}")
    version = release["version"]
    if not isinstance(version, str):
        raise ValueError("Invalid Hub stable version")
    parse_version(version)
    if release["releaseTag"] != "v" + version or release["assetName"] != ARCHIVE_NAME:
        raise ValueError("Hub stable release tag or archive name does not match")
    if type(release["assetSize"]) is not int or not 0 < release["assetSize"] <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invalid Hub stable archive size")
    if not isinstance(release["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", release["sha256"]):
        raise ValueError("Invalid Hub stable archive SHA-256")


def parse_stable_release(payload: bytes) -> dict:
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate Hub stable release field")
        return fields

    try:
        release = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_fields)
    except RecursionError as exc:
        raise ValueError("Invalid nested Hub stable release JSON") from exc
    _validate(release)
    return release


def build_stable_release(
    version: str,
    archive: Path,
    *,
    auto_update: bool = True,
    suppress_update: bool = False,
) -> bytes:
    if type(auto_update) is not bool or type(suppress_update) is not bool:
        raise ValueError("Hub stable release update policy flags must be booleans")
    release: dict[str, object] = {
        "schemaVersion": 1,
        "version": version,
        "releaseTag": "v" + version,
        "assetName": ARCHIVE_NAME,
        "assetSize": archive.stat().st_size,
        "sha256": sha256_digest(archive),
    }
    if not auto_update:
        release["autoUpdate"] = False
    if suppress_update:
        release["suppressUpdate"] = True
    _validate(release)
    return (json.dumps(release, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
