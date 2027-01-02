"""Shared catalog sync and legacy signer state helpers used by deploy and native_entry."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from . import fs_primitives
from .deploy_lock import DeployError, _safe_target
from .fs_primitives import (
    HUB_BASE_POSIX,
    SOURCE_PUBLISHER_FILE,
    _atomic_write_file_bytes,
    _mkdir_traversable,
    _remove_path,
)
from .manifest import copy_catalog_index, validate_manifest
from .registry import atomic_write_json
from .security import read_regular_file_bytes


def _list_valid_managed_plugin_ids(resolved_root: Path, user_id: str | None = None) -> list[str]:
    state_dir = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/state")
    if not state_dir.is_dir():
        return []
    out: list[str] = []
    for state_file in sorted(state_dir.glob("*.json")):
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
            state = json.loads(raw.decode("utf-8"))
            if not isinstance(state, dict) or state.get("managed") is not True:
                continue
            raw_uid = str(state.get("userId") or "").strip()
            norm_uid = raw_uid if raw_uid.startswith("u") else (f"u{raw_uid}" if raw_uid else "")
            if user_id is not None and norm_uid != user_id:
                continue
            manifest = validate_manifest(state.get("manifest"))
            if manifest["id"] == state_file.stem:
                out.append(manifest["id"])
        except Exception:
            continue
    return out


def _record_legacy_plugin_signers(root: Path, managed_ids: list[str], fingerprint: str) -> None:
    publisher = fs_primitives.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
    if not publisher:
        # A source deployment initially uses the owner's first pinned key as its publisher.
        # Keep its identity when root changes or withdraws the active market key.
        origin = _safe_target(root, f"{HUB_BASE_POSIX}/{SOURCE_PUBLISHER_FILE}")
        if origin.exists():
            publisher = read_regular_file_bytes(origin, max_bytes=128).decode("ascii").strip()
        else:
            _atomic_write_file_bytes(origin, (fingerprint + "\n").encode("ascii"))
            publisher = fingerprint
    # Older Hub versions recorded the verified manifest but omitted the signer's
    # fingerprint. Preserve that identity before replacing or removing its only key.
    for plugin_id in managed_ids:
        path = _safe_target(root, f"{HUB_BASE_POSIX}/state/{plugin_id}.json")
        raw = read_regular_file_bytes(path, max_bytes=1024 * 1024)
        state = json.loads(raw.decode("utf-8"))
        if not isinstance(state, dict):
            raise ValueError("Plugin state root must be a JSON object")
        if "signerFingerprint" not in state:
            state.update(
                signatureStatus="official" if fingerprint == publisher else "thirdParty",
                signerFingerprint=fingerprint,
            )
            atomic_write_json(path, state, mode=0o600)


def _sync_clean_catalog_dir(source_catalog: Path, dest_catalog: Path) -> None:
    if source_catalog.resolve() == dest_catalog.resolve():
        return
    if dest_catalog.is_symlink():
        raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink catalog directory: {dest_catalog}")
    _mkdir_traversable(dest_catalog.parent, 0o755)
    staging = Path(tempfile.mkdtemp(prefix=".catalog.stage-", dir=dest_catalog.parent))
    stage_dir = staging / "new"
    backup = staging / "previous"
    keep_backup = False
    try:
        copy_catalog_index(source_catalog, stage_dir)
        for item in (stage_dir, *stage_dir.rglob("*")):
            if not item.is_symlink():
                os.chmod(item, 0o755 if item.is_dir() else 0o644)
        if dest_catalog.exists():
            os.replace(dest_catalog, backup)
            keep_backup = True
        try:
            os.replace(stage_dir, dest_catalog)
        except OSError:
            if keep_backup:
                try:
                    os.replace(backup, dest_catalog)
                    keep_backup = False
                except OSError as exc:
                    raise DeployError(
                        "CATALOG_RESTORE_FAILED",
                        f"Could not restore previous catalog; backup retained at {backup}",
                    ) from exc
            raise
        keep_backup = False
    finally:
        # A normal failed publish restores the old catalog. If the restore
        # itself failed, do not destroy the only remaining previous copy.
        _remove_path(stage_dir if keep_backup else staging)
