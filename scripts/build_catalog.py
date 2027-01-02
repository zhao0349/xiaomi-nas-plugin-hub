#!/usr/bin/env python3
"""Build signed bundle-v1 packages and a catalog from the first-party adapters."""

from __future__ import annotations

import argparse
import json
import keyword
import os
import re
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import (
    DECLARATIVE_MANIFEST_KEYS,
    LEGACY_V16_MANIFEST_FALLBACKS,
    MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE,
    MANIFEST_FORMATS,
    PLUGIN_ID_RE,
    catalog_document,
    load_verified_catalog,
    validate_legacy_v16_manifest_keys,
    validate_manifest,
)
from hub.mirror_transport import DEFAULT_GITHUB_MIRROR_PREFIXES
from hub.signing import (
    pack_deterministic_zip,
    prepare_signing_key,
    require_p256_public_key,
    sha256_digest,
    sign_detached,
    validate_rel_posix_path,
)
from scripts.prepare_catalog_branch import package_entry
from scripts.verify_release import verify_catalog_integrity, verify_release_catalog


def _copy_entry(src: Path, dst: Path) -> None:
    if src.is_symlink():
        raise RuntimeError(f"Refusing symlink in source path: {src}")
    if not src.exists():
        raise RuntimeError(f"Required source path does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        for entry in src.rglob("*"):
            if entry.is_symlink():
                raise RuntimeError(f"Refusing symlink inside source directory: {entry}")
        shutil.copytree(
            src,
            dst,
            dirs_exist_ok=True,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _stage_rclone(spec: dict[str, str], runtime: Path, binary: Path | None) -> None:
    destination = runtime / spec["path"]
    if binary is not None:
        if not binary.is_file():
            raise RuntimeError(f"Missing verified Linux ARM64 rclone binary at {binary}")
        _copy_entry(binary, destination)
    else:
        distribution = f"rclone-{spec['version']}-linux-arm64"
        url = f"https://downloads.rclone.org/{spec['version']}/{distribution}.zip"
        request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/catalog-builder"})
        with tempfile.TemporaryDirectory(prefix="hub-rclone-") as tmp:
            archive = Path(tmp) / "rclone.zip"
            with urllib.request.urlopen(request, timeout=120) as source, archive.open("wb") as target:
                shutil.copyfileobj(source, target)
            if sha256_digest(archive) != spec["archiveSha256"]:
                raise RuntimeError(f"rclone archive SHA-256 mismatch for {url}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive) as zf:
                with zf.open(f"{distribution}/rclone") as source, destination.open("wb") as target:
                    shutil.copyfileobj(source, target)
    actual = sha256_digest(destination)
    if actual != spec["sha256"]:
        raise RuntimeError(
            f"rclone binary SHA-256 mismatch: expected {spec['sha256']}, got {actual}"
        )


def _stage_frpc(spec: dict[str, str], runtime: Path) -> None:
    version = spec["version"]
    name = f"frp_{version}_linux_arm64"
    url = f"https://github.com/fatedier/frp/releases/download/v{version}/{name}.tar.gz"
    destination = runtime / spec["path"]
    with tempfile.TemporaryDirectory(prefix="hub-frpc-") as tmp:
        cached = os.environ.get("WEBDAV_FRP_ARCHIVE")
        archive = Path(cached) if cached else Path(tmp) / "frp.tar.gz"
        if not cached:
            request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub/catalog-builder"})
            with urllib.request.urlopen(request, timeout=120) as source, archive.open("wb") as target:
                shutil.copyfileobj(source, target)
        if sha256_digest(archive) != spec["archiveSha256"]:
            raise RuntimeError("frp archive SHA-256 mismatch")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(archive, "r:gz") as tar:
            with tar.extractfile(f"{name}/frpc") as source, destination.open("wb") as target:
                shutil.copyfileobj(source, target)
        if sha256_digest(destination) != spec["sha256"]:
            raise RuntimeError("frpc binary SHA-256 mismatch")
        destination.chmod(0o755)


def _stage_mibee_nvr(spec: dict[str, Any], runtime: Path, binary: Path | None) -> None:
    destination = runtime / spec["path"]
    profile = spec["sourceBuild"]
    if binary is None:
        from scripts.build_nvr_engine import build_engine
        build_engine(spec, destination)
    else:
        if not binary.is_file():
            raise RuntimeError(f"Missing Linux ARM64 mibee-nvr binary at {binary}")
        _copy_entry(binary, destination)
    actual = sha256_digest(destination)
    if actual != spec["sha256"]:
        raise RuntimeError(f"mibee-nvr binary SHA-256 mismatch: expected {spec['sha256']}, got {actual}")
    destination.chmod(0o755)
    destination.with_name("mibee-nvr.capabilities.json").write_text(json.dumps({
        "humanArchive": 1, "wallClockSegments": 1, "sqlBridge": 1, "version": spec["version"],
        "sourceCommit": profile["commit"], "patchSha256": profile["patchSha256"],
    }, sort_keys=True) + "\n", encoding="utf-8")


# Registered plugin family members allowed to vendor shared/plugin_families/<family>/.
# Kept in sync with scripts/check_refactor_gate.py.
PLUGIN_FAMILY_MEMBERS: dict[str, frozenset[str]] = {
    "cloudsync": frozenset({"115sync", "aliyundrivesync"}),
    "downloader": frozenset({"qbittorrent", "motrix"}),
    "xiaomi_account": frozenset({"micloudbackup", "songloft"}),
}

_RUNTIME_TEST_FILE_RE = re.compile(
    r"(?:^test_.*\.py$|_test\.py$|\.(?:test|spec)\.[^.]+$)",
    re.IGNORECASE,
)


def plugin_backend_package_name(plugin_id: str) -> str:
    """Return the unique, valid Python package name for a plugin backend (`xmhub_<id>`)."""
    if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
        raise RuntimeError(f"Invalid plugin ID for backend package mapping: {plugin_id!r}")
    package_name = "xmhub_" + plugin_id.replace("-", "_")
    if not package_name.isidentifier() or keyword.iskeyword(package_name):
        raise RuntimeError(f"Derived backend package name is not a valid Python identifier: {package_name!r}")
    return package_name


def validate_vendor_module_path(
    plugin_id: str,
    mod_rel: str,
    *,
    repo_root: Path = REPO_ROOT,
) -> tuple[Path, Path]:
    """Validate a spec.json vendorModules entry and return `(rel_path, resolved_source_path)`."""
    rel_p = validate_rel_posix_path(mod_rel)
    if not mod_rel.endswith(".py"):
        raise RuntimeError(f"Invalid vendorModules entry {mod_rel!r}: must be a .py file")

    parts = rel_p.parts
    if parts[0] == "hub":
        allowed_root = (repo_root / "hub").resolve()
    elif len(parts) >= 3 and parts[:2] == ("shared", "plugin_runtime"):
        allowed_root = (repo_root / "shared" / "plugin_runtime").resolve()
    elif len(parts) >= 4 and parts[:2] == ("shared", "plugin_families"):
        family = parts[2]
        members = PLUGIN_FAMILY_MEMBERS.get(family)
        if members is None:
            raise RuntimeError(
                f"Invalid vendorModules entry {mod_rel!r}: unknown plugin family {family!r}"
            )
        if plugin_id not in members:
            raise RuntimeError(
                f"Forbidden vendorModules entry {mod_rel!r}: plugin {plugin_id!r} is not a member of family {family!r}"
            )
        allowed_root = (repo_root / "shared" / "plugin_families" / family).resolve()
    else:
        raise RuntimeError(
            f"Invalid vendorModules entry {mod_rel!r}: must be under hub/, shared/plugin_runtime/, "
            "or a registered shared/plugin_families/<family>/ directory"
        )

    raw_mod = repo_root / rel_p
    if raw_mod.is_symlink() or not raw_mod.is_file():
        raise RuntimeError(f"Missing or symlink vendor module {mod_rel!r}")
    if not raw_mod.resolve().is_relative_to(allowed_root):
        raise RuntimeError(f"Vendor module {mod_rel!r} escapes {allowed_root.as_posix()} directory")
    return rel_p, raw_mod


def _validate_runtime_mapping(plugin_id: str, src_path: Path, dst_rel: str) -> None:
    expected_pkg = plugin_backend_package_name(plugin_id)
    dst_p = validate_rel_posix_path(dst_rel)

    def _check_segments(parts: tuple[str, ...], label: str) -> None:
        if any(seg.lower() == "tests" for seg in parts) or _RUNTIME_TEST_FILE_RE.search(parts[-1]):
            raise RuntimeError(
                f"Test file or directory is forbidden inside spec.runtime for {plugin_id!r}: {label}"
            )

    _check_segments(dst_p.parts, dst_rel)
    if dst_p.parts[0].startswith("xmhub_"):
        top_pkg = dst_p.parts[0].removesuffix(".py")
        if top_pkg != expected_pkg:
            raise RuntimeError(
                f"Mismatched backend package {dst_p.parts[0]!r} in spec.runtime for {plugin_id!r}; "
                f"expected {expected_pkg!r}"
            )

    if src_path.is_file():
        _check_segments((src_path.name,), src_path.name)
        if src_path.name.startswith("xmhub_") and src_path.name.removesuffix(".py") != expected_pkg:
            raise RuntimeError(
                f"Mismatched backend package {src_path.name!r} in spec.runtime for {plugin_id!r}; "
                f"expected {expected_pkg!r}"
            )
    elif src_path.is_dir():
        for child in sorted(src_path.rglob("*")):
            rel_child = child.relative_to(src_path)
            _check_segments(rel_child.parts, f"{dst_rel}/{rel_child.as_posix()}")
            first = rel_child.parts[0]
            if first.startswith("xmhub_") and first.removesuffix(".py") != expected_pkg:
                raise RuntimeError(
                    f"Mismatched backend package {first!r} in spec.runtime for {plugin_id!r}; "
                    f"expected {expected_pkg!r}"
                )


def _stage_mibee_sources(profile: dict[str, Any], stage: Path, *, repo_root: Path = REPO_ROOT) -> None:
    if sha256_digest(repo_root / profile["patch"]) != profile["patchSha256"]:
        raise RuntimeError("MiBee NVR source patch SHA-256 mismatch")
    licenses = stage / "runtime/licenses"
    source_root = licenses / "source"
    for relative in (profile["patch"], "adapters/nvr/patches/README.md",
                     "adapters/nvr/spec.json", "scripts/build_nvr_engine.py"):
        _copy_entry(repo_root / relative, source_root / relative)
    archive = stage / "ui/assets/mibee-source-and-licenses.zip"
    pack_deterministic_zip(licenses, archive)
    _copy_entry(archive, stage / "runtime/ui/assets" / archive.name)


def build_plugin_bundle(
    adapter_dir: Path,
    catalog_dir: Path,
    signing_key: Path,
    rclone_bin: Path | None = None,
    allow_missing_rclone: bool = False,
    mibee_nvr_bin: Path | None = None,
    allow_missing_mibee_nvr: bool = False,
    release_tag: str | None = None,
    allow_missing_songloft: bool = False,
    songloft_assets: Path | None = None,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    if manifest_format not in MANIFEST_FORMATS:
        raise RuntimeError(f"Unsupported manifest_format: {manifest_format!r}")
    spec = json.loads((adapter_dir / "spec.json").read_text(encoding="utf-8"))
    plugin_backend_package_name(spec["id"])
    if release_tag is None:
        release_tag = f"plugin-{spec['id']}-v{spec['version']}"
    icon = adapter_dir / spec["iconSource"]

    with tempfile.TemporaryDirectory(prefix=f"hub-bundle-{spec['id']}-") as tmp:
        stage = Path(tmp)
        for src_rel, dst_rel in spec["runtime"].items():
            src_path = adapter_dir / src_rel
            _validate_runtime_mapping(spec["id"], src_path, dst_rel)
            _copy_entry(src_path, stage / "runtime" / dst_rel)
        _copy_entry(adapter_dir / spec["ui"], stage / "ui")
        if spec.get("entry") == {"type": "unix-http"}:
            _copy_entry(repo_root / "plugin_sdk/runtime.py", stage / "runtime/sdk_http.py")
        if spec["id"] == "songloft" and not allow_missing_songloft:
            from scripts.stage_songloft import stage_songloft
            stage_songloft(stage / "runtime", songloft_assets)
        for filename in ("LICENSE", "COPYING.md"):
            _copy_entry(repo_root / filename, stage / "runtime" / "licenses" / "project" / filename)
        if "rcloneBinary" in spec and (rclone_bin is not None or not allow_missing_rclone):
            _stage_rclone(spec["rcloneBinary"], stage / "runtime", rclone_bin)
        if "frpcBinary" in spec and not allow_missing_rclone:
            _stage_frpc(spec["frpcBinary"], stage / "runtime")
        if "mibeeNvrBinary" in spec:
            _stage_mibee_sources(spec["mibeeNvrBinary"]["sourceBuild"], stage, repo_root=repo_root)
            if mibee_nvr_bin is not None or not allow_missing_mibee_nvr:
                _stage_mibee_nvr(spec["mibeeNvrBinary"], stage / "runtime", mibee_nvr_bin)
        vendor_modules = spec.get("vendorModules")
        if vendor_modules is not None:
            if not isinstance(vendor_modules, list) or not all(isinstance(m, str) for m in vendor_modules):
                raise RuntimeError(f"spec.json vendorModules for {spec['id']!r} must be a list of relative POSIX paths")
            vendor_root = stage / "runtime" / "_vendor"
            for mod_rel in vendor_modules:
                rel_p, raw_mod = validate_vendor_module_path(spec["id"], mod_rel, repo_root=repo_root)
                dst_mod = vendor_root / rel_p
                _copy_entry(raw_mod, dst_mod)
                cur_pkg = vendor_root
                for seg in rel_p.parts[:-1]:
                    cur_pkg = cur_pkg / seg
                    init_py = cur_pkg / "__init__.py"
                    if not init_py.exists():
                        init_py.write_text("", encoding="utf-8")
        _copy_entry(icon, stage / "icon")
        _copy_entry(adapter_dir / spec["serviceTemplate"], stage / "config" / spec["service"])
        _copy_entry(adapter_dir / spec["nginxTemplate"], stage / "config" / spec["nginx"])

        manifest: dict[str, Any] = {
            "schemaVersion": 1,
            "id": spec["id"],
            "name": spec["name"],
            "version": spec["version"],
            "category": spec.get("category", "monitoring"),
            "summary": spec["summary"],
            "pluginId": spec["pluginId"],
            "port": spec["port"],
            "paths": {
                "releaseRoot": spec["releaseRoot"],
                "uiKey": spec["uiKey"],
                "iconName": spec["iconName"],
            },
            "service": spec["service"],
            "nginx": spec["nginx"],
            "healthPath": spec["healthPath"],
            "registry": spec["registry"],
        }
        if spec.get("requirements"):
            manifest["requirements"] = spec["requirements"]
        if "entry" in spec:
            manifest.update(entry=spec["entry"], extension=spec["extension"])
        if "firstPartySocketBridge" in spec:
            if type(spec["firstPartySocketBridge"]) is not bool:
                raise RuntimeError(
                    f"spec.json firstPartySocketBridge for {spec['id']!r} must be a JSON boolean"
                )
            manifest["firstPartySocketBridge"] = spec["firstPartySocketBridge"]
        for key in ("dataVersion", "minDataVersion", "bridge", "lanRouting", "lifecycle", "diagnostics", "logging"):
            if key in spec:
                manifest[key] = spec[key]
        for key in ("autoUpdate", "suppressUpdate"):
            if key in spec:
                if type(spec[key]) is not bool:
                    raise RuntimeError(f"spec.json {key} for {spec['id']!r} must be a JSON boolean")
                if (key == "autoUpdate" and spec[key] is False) or (key == "suppressUpdate" and spec[key] is True):
                    manifest[key] = spec[key]
        # Always validate the full declarative spec metadata before emitting either format.
        validate_manifest(manifest)
        if manifest_format == MANIFEST_FORMAT_COMPAT:
            has_declarative = bool(DECLARATIVE_MANIFEST_KEYS & manifest.keys())
            if has_declarative and spec["id"] not in LEGACY_V16_MANIFEST_FALLBACKS:
                raise RuntimeError(
                    f"Plugin {spec['id']!r} requires declarative manifest support and cannot be built in compat format"
                )
            for key in DECLARATIVE_MANIFEST_KEYS:
                manifest.pop(key, None)
            validate_legacy_v16_manifest_keys(manifest)
            validate_manifest(manifest)
        (stage / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        bundle_filename = f"{spec['id']}-{spec['version']}.bundle.zip"
        bundle_path = catalog_dir / "bundles" / bundle_filename
        pack_deterministic_zip(stage, bundle_path)

    sig_path = bundle_path.with_suffix(bundle_path.suffix + ".sig")
    sign_detached(bundle_path, signing_key, sig_path)
    asset_name = f"{spec['id']}-{spec['version']}.mihub"
    asset_path = bundle_path.with_name(asset_name)
    # Both members are already compact. Store them verbatim for streaming upload/install.
    with zipfile.ZipFile(asset_path, "w", compression=zipfile.ZIP_STORED) as envelope:
        envelope.write(bundle_path, "package.zip")
        envelope.write(sig_path, "package.sig")
    icon_filename = f"{spec['id']}.png"
    _copy_entry(icon, catalog_dir / "icons" / icon_filename)
    channel = spec.get("channel") or ("candidate" if "-rc" in spec["version"] else "stable")
    return package_entry(manifest, tag=release_tag, asset_size=asset_path.stat().st_size,
                         bundle_sha256=sha256_digest(bundle_path), icon_sha256=sha256_digest(icon), channel=channel)


ALL_PLUGIN_IDS = ["devicemanager", "dockerctl", "pcbackup", "motrix", "webdav", "qbittorrent", "115sync", "aliyundrivesync", "nvr", "songloft", "micloudbackup"]
MANAGED_CATALOG_ENTRIES = frozenset({
    "bundles",
    "icons",
    "catalog.json",
    "catalog.json.sig",
    "SHA256SUMS.txt",
    "verification.json",
    "repository-public.pem",
    "repository-public.sha256",
})

def _is_verified_catalog_dir(catalog_dir: Path) -> bool:
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        return False
    try:
        entries = list(catalog_dir.iterdir())
    except OSError:
        return False
    if any(entry.name not in MANAGED_CATALOG_ENTRIES for entry in entries):
        return False
    try:
        verify_catalog_integrity(catalog_dir)
    except Exception:
        return False
    return True


def _recover_interrupted_catalog_swap(output_dir: Path, backup_dir: Path) -> None:
    if not backup_dir.exists() and not backup_dir.is_symlink():
        return
    if backup_dir.is_symlink():
        raise RuntimeError(f"Refusing symlinked catalog backup directory: {backup_dir}")
    if not backup_dir.is_dir():
        raise RuntimeError(f"Catalog backup path exists and is not a directory: {backup_dir}")

    if not output_dir.exists() and not output_dir.is_symlink():
        os.rename(backup_dir, output_dir)
        return
    if output_dir.is_symlink():
        raise RuntimeError(
            f"Ambiguous catalog recovery state: output path is a symlink while backup exists: "
            f"{output_dir} / {backup_dir}"
        )
    if output_dir.is_dir() and not any(output_dir.iterdir()):
        output_dir.rmdir()
        try:
            os.rename(backup_dir, output_dir)
        except BaseException:
            output_dir.mkdir(exist_ok=True)
            raise
        return
    if _is_verified_catalog_dir(output_dir):
        shutil.rmtree(backup_dir)
        return
    raise RuntimeError(
        f"Ambiguous catalog recovery state: {output_dir} is not a verified signed catalog while "
        f"backup {backup_dir} still exists; refusing to delete backup"
    )


def build_catalog(
    output_dir: Path,
    signing_key: Path,
    create_key: bool = False,
    adapters_root: Path = REPO_ROOT / "adapters",
    plugin_ids: list[str] | None = None,
    rclone_bin: Path | None = None,
    allow_missing_rclone: bool = False,
    mibee_nvr_bin: Path | None = None,
    allow_missing_mibee_nvr: bool = False,
    release_tag: str | None = None,
    allow_missing_songloft: bool = False,
    songloft_assets: Path | None = None,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
    *,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    if manifest_format not in MANIFEST_FORMATS:
        raise RuntimeError(f"Unsupported manifest_format: {manifest_format!r}")
    if output_dir.is_symlink():
        raise RuntimeError(f"Output path must not be a symlink: {output_dir}")
    output_dir = output_dir.resolve()
    backup_dir = output_dir.parent / f".{output_dir.name}.catalog-backup"
    # Restore an interrupted swap even if the new build's inputs are invalid.
    _recover_interrupted_catalog_swap(output_dir, backup_dir)
    signing_key_resolved = signing_key.resolve()
    resolved_repo_root = repo_root.resolve()
    for candidate_key in (signing_key_resolved, Path(os.path.abspath(str(signing_key)))):
        if candidate_key.is_relative_to(output_dir):
            raise RuntimeError(f"Signing private key must reside outside output_dir: {output_dir}")
        for protected_root in {REPO_ROOT, resolved_repo_root}:
            if candidate_key.is_relative_to(protected_root):
                raise RuntimeError(f"Signing private key must reside outside the repository: {protected_root}")
    if output_dir.exists():
        if not output_dir.is_dir():
            raise RuntimeError(f"Output path exists and is not a directory: {output_dir}")
        unexpected_entries = sorted(
            entry.name for entry in output_dir.iterdir() if entry.name not in MANAGED_CATALOG_ENTRIES
        )
        if unexpected_entries:
            raise RuntimeError(
                f"Refusing to replace output_dir containing non-catalog entries: {unexpected_entries}"
            )

    selected = ALL_PLUGIN_IDS if plugin_ids is None else [pid.strip() for pid in plugin_ids if pid.strip()]
    if not selected:
        raise RuntimeError("Explicit plugin selection resolved to an empty list; at least one plugin ID is required")
    for pid in selected:
        if pid not in ALL_PLUGIN_IDS or not (adapters_root / pid / "spec.json").is_file():
            raise RuntimeError(f"Unknown plugin adapter {pid!r}")

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}.staging-", dir=output_dir.parent))
    try:
        os.chmod(staging_dir, 0o755)
        staged_pub_key = staging_dir / "repository-public.pem"
        fingerprint, key_created = prepare_signing_key(signing_key_resolved, staged_pub_key, create=create_key)
        (staging_dir / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")

        packages: list[dict[str, Any]] = []
        for pid in selected:
            packages.append(
                build_plugin_bundle(
                    adapter_dir=adapters_root / pid,
                    catalog_dir=staging_dir,
                    signing_key=signing_key_resolved,
                    rclone_bin=rclone_bin,
                    allow_missing_rclone=allow_missing_rclone,
                    mibee_nvr_bin=mibee_nvr_bin,
                    allow_missing_mibee_nvr=allow_missing_mibee_nvr,
                    allow_missing_songloft=allow_missing_songloft,
                    songloft_assets=songloft_assets,
                    release_tag=release_tag,
                    manifest_format=manifest_format,
                    repo_root=resolved_repo_root,
                )
            )
        catalog = catalog_document(
            packages,
            int(time.time()),
            github_mirrors=DEFAULT_GITHUB_MIRROR_PREFIXES,
            manifest_format=manifest_format,
        )
        catalog_path = staging_dir / "catalog.json"
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sign_detached(catalog_path, signing_key_resolved, staging_dir / "catalog.json.sig")
        load_verified_catalog(staging_dir, staged_pub_key)

        checksum_lines: list[str] = []
        for artifact in sorted(p for p in staging_dir.rglob("*") if p.is_file()):
            rel = artifact.relative_to(staging_dir).as_posix()
            if rel in ("SHA256SUMS.txt", "verification.json"):
                continue
            checksum_lines.append(f"{sha256_digest(artifact)}  {rel}\n")
        (staging_dir / "SHA256SUMS.txt").write_text("".join(checksum_lines), encoding="ascii")

        verify_catalog_integrity(staging_dir)

        swapped_out = False
        if output_dir.exists():
            if backup_dir.is_symlink() or backup_dir.exists():
                raise RuntimeError(f"Unexpected existing catalog backup path during swap: {backup_dir}")
            os.rename(output_dir, backup_dir)
            swapped_out = True
        try:
            os.rename(staging_dir, output_dir)
        except BaseException:
            if swapped_out and backup_dir.exists() and not output_dir.exists():
                os.rename(backup_dir, output_dir)
            raise
        if swapped_out and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "catalog": catalog, "fingerprint": fingerprint, "publicKey": str(output_dir / "repository-public.pem"),
        "keyCreated": key_created,
    }


PLUGINS_RELEASE_TAG = "plugins"
DECLARATIVE_PLUGINS_RELEASE_TAG = "plugins-v2"


def build_plugin_release(
    plugin_id: str, release_tag: str, signing_key: Path, output_dir: Path, *,
    rclone_bin: Path | None = None, mibee_nvr_bin: Path | None = None,
    songloft_assets: Path | None = None,
    manifest_format: str = MANIFEST_FORMAT_COMPAT,
) -> dict[str, Any]:
    """Produce a single complete .mihub and its catalog entry from this checkout."""
    if manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported manifest_format: {manifest_format!r}")
    if plugin_id not in ALL_PLUGIN_IDS:
        raise ValueError(f"Unknown plugin adapter {plugin_id!r}")
    spec = json.loads((REPO_ROOT / "adapters" / plugin_id / "spec.json").read_text(encoding="utf-8"))
    legacy_tag = f"plugin-{plugin_id}-v{spec['version']}"
    allowed_tags = (
        {DECLARATIVE_PLUGINS_RELEASE_TAG, PLUGINS_RELEASE_TAG, legacy_tag}
        if manifest_format == MANIFEST_FORMAT_DECLARATIVE
        else {PLUGINS_RELEASE_TAG, legacy_tag}
    )
    if spec["id"] != plugin_id or release_tag not in allowed_tags:
        raise ValueError(f"Expected release tag in {sorted(allowed_tags)} for {plugin_id}")
    if output_dir.is_symlink() or (output_dir.exists() and (not output_dir.is_dir() or any(output_dir.iterdir()))):
        raise ValueError("Use a new or empty plugin release output directory")
    output_dir = output_dir.resolve()
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".plugin-release-", dir=output_dir.parent) as tmp:
        work = Path(tmp)
        catalog = work / "catalog"
        info = build_catalog(catalog, signing_key, adapters_root=REPO_ROOT / "adapters",
                             plugin_ids=[plugin_id], release_tag=release_tag,
                             rclone_bin=rclone_bin, mibee_nvr_bin=mibee_nvr_bin, songloft_assets=songloft_assets,
                             manifest_format=manifest_format)
        require_p256_public_key(catalog / "repository-public.pem")
        verify_release_catalog(catalog, repo_root=None)
        package = info["catalog"]["packages"][0]
        stage = work / "release"
        stage.mkdir()
        (catalog / "bundles" / package["assetName"]).rename(stage / package["assetName"])
        (stage / "package-entry.json").write_text(json.dumps(package, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if output_dir.exists():
            output_dir.rmdir()
        stage.rename(output_dir)
        return package


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build signed bundle-v1 catalog for Xiaomi NAS Plugin Hub")
    parser.add_argument(
        "--signing-key", type=Path, default=None,
        help="External P-256 private key PEM (default: XMHUB_SIGNING_KEY or the persistent local development key)",
    )
    parser.add_argument("--create-key", action="store_true", help="Create signing key if missing")
    parser.add_argument("--output", type=Path, required=True, help="Output catalog directory")
    parser.add_argument("--release-tag", help="GitHub Release tag containing the signed .mihub")
    parser.add_argument(
        "--manifest-format",
        choices=MANIFEST_FORMATS,
        default=MANIFEST_FORMAT_COMPAT,
        help="Bundle manifest format: compat (v1.6.1+ compatible, default) or declarative (new Hub only)",
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--release-plugin", metavar="ID", help="Build one release attachment and package-entry.json")
    selection.add_argument(
        "--plugins",
        type=str,
        default=None,
        help="Comma-separated plugin IDs to build (default: all first-party plugins)",
    )
    rclone_options = parser.add_mutually_exclusive_group()
    rclone_options.add_argument(
        "--rclone-bin", type=Path,
        help="Use a local pinned Linux ARM64 binary instead of downloading the official release",
    )
    rclone_options.add_argument(
        "--allow-missing-rclone",
        action="store_true",
        help="Omit WebDAV runtime binaries for offline contract testing only",
    )
    nvr_options = parser.add_mutually_exclusive_group()
    nvr_options.add_argument("--mibee-nvr-bin", type=Path, help="Use the local hash-pinned patched Linux ARM64 MiBee NVR build")
    nvr_options.add_argument("--allow-missing-mibee-nvr", action="store_true", help="Omit MiBee NVR for offline contract testing only")
    songloft_options = parser.add_mutually_exclusive_group()
    songloft_options.add_argument("--songloft-assets", type=Path,
                                  help="Use a directory containing the pinned Songloft build and MIoT archive")
    songloft_options.add_argument("--allow-missing-songloft", action="store_true",
                                  help="Omit Songloft and MIoT for offline contract testing only")
    args = parser.parse_args(argv)
    signing_key = args.signing_key
    create_key = args.create_key
    if args.release_plugin is not None:
        if signing_key is None and os.environ.get("XMHUB_SIGNING_KEY"):
            signing_key = Path(os.environ["XMHUB_SIGNING_KEY"])
        if not args.release_tag or not signing_key:
            parser.error("--release-plugin requires --release-tag and an existing --signing-key or XMHUB_SIGNING_KEY")
        if create_key or args.allow_missing_rclone or args.allow_missing_mibee_nvr or args.allow_missing_songloft:
            parser.error("Plugin releases require the existing issuer key and all declared dependencies")
        package = build_plugin_release(args.release_plugin, args.release_tag, signing_key, args.output,
                                       rclone_bin=args.rclone_bin, mibee_nvr_bin=args.mibee_nvr_bin,
                                       songloft_assets=args.songloft_assets,
                                       manifest_format=args.manifest_format)
        print(f"Built {package['assetName']} for {package['releaseTag']} in {args.output}")
        return 0
    if signing_key is None:
        env_key = os.environ.get("XMHUB_SIGNING_KEY")
        if env_key:
            signing_key = Path(env_key)
        else:
            signing_key = Path.home() / ".config" / "xiaomi-nas-plugin-hub" / "signing-key.pem"
            create_key = True
    plugin_ids = (
        [item.strip() for item in args.plugins.split(",") if item.strip()]
        if args.plugins is not None
        else None
    )
    info = build_catalog(
        output_dir=args.output,
        signing_key=signing_key,
        create_key=create_key,
        rclone_bin=args.rclone_bin,
        allow_missing_rclone=args.allow_missing_rclone,
        mibee_nvr_bin=args.mibee_nvr_bin,
        allow_missing_mibee_nvr=args.allow_missing_mibee_nvr,
        allow_missing_songloft=args.allow_missing_songloft,
        songloft_assets=args.songloft_assets,
        plugin_ids=plugin_ids,
        release_tag=args.release_tag,
        manifest_format=args.manifest_format,
    )
    key_action = "created" if info["keyCreated"] else "reused"
    print(
        f"Built {len(info['catalog']['packages'])} package(s) into {args.output}; "
        f"signing-key={signing_key.resolve()} ({key_action}) public-key sha256={info['fingerprint']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
