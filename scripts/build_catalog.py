#!/usr/bin/env python3
"""Build signed bundle-v1 packages and catalog from locked external upstream checkouts."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import CATEGORY_LABELS, load_verified_catalog, validate_manifest
from hub.signing import (
    ensure_signing_key,
    pack_deterministic_zip,
    sha256_digest,
    sign_detached,
    validate_rel_posix_path,
)


def _copy_entry(src: Path, dst: Path) -> None:
    if src.is_symlink():
        raise RuntimeError(f"Refusing symlink in upstream source path: {src}")
    if not src.exists():
        raise RuntimeError(f"Required upstream source path does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        for entry in src.rglob("*"):
            if entry.is_symlink():
                raise RuntimeError(f"Refusing symlink inside upstream source directory: {entry}")
        shutil.copytree(
            src,
            dst,
            dirs_exist_ok=True,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def verify_upstream_checkout(checkout_dir: Path, expected_commit: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(checkout_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "not a git repository").strip()
        raise RuntimeError(f"Cannot verify git HEAD in {checkout_dir}: {detail}")
    actual = res.stdout.strip()
    if actual != expected_commit:
        raise RuntimeError(
            f"Upstream commit mismatch in {checkout_dir}: expected {expected_commit}, got {actual}"
        )
    return actual


def build_plugin_bundle(
    adapter_dir: Path,
    upstream_root: Path,
    catalog_dir: Path,
    signing_key: Path,
    allow_unverified_source: bool = False,
    allow_missing_rclone: bool = False,
) -> dict[str, Any]:
    spec = json.loads((adapter_dir / "spec.json").read_text(encoding="utf-8"))
    plugin_src = upstream_root / spec["upstreamSubdir"]
    if not plugin_src.is_dir():
        raise RuntimeError(f"Missing plugin directory in upstream checkout: {plugin_src}")

    rclone_spec = spec.get("rcloneBinary")
    skip_runtime_keys: set[str] = set()
    if isinstance(rclone_spec, dict):
        rclone_rel = str(rclone_spec["path"])
        rclone_expected_sha = str(rclone_spec["sha256"])
        rclone_file = plugin_src / rclone_rel
        if rclone_file.is_file():
            if not allow_unverified_source:
                actual_sha = sha256_digest(rclone_file)
                if actual_sha != rclone_expected_sha:
                    raise RuntimeError(
                        f"rclone binary SHA-256 mismatch at {rclone_file}: "
                        f"expected {rclone_expected_sha}, got {actual_sha}"
                    )
        elif allow_missing_rclone or allow_unverified_source:
            skip_runtime_keys.add(rclone_rel.split("/", 1)[0])
        else:
            raise RuntimeError(
                f"Missing verified Linux ARM64 rclone binary at {rclone_file} "
                f"(expected SHA-256 {rclone_expected_sha}); place the binary or pass "
                f"--allow-missing-rclone for offline contract testing"
            )

    with tempfile.TemporaryDirectory(prefix=f"hub-bundle-{spec['id']}-") as tmp:
        stage = Path(tmp)
        for src_rel, dst_rel in spec["runtime"].items():
            if src_rel in skip_runtime_keys and not (plugin_src / src_rel).exists():
                continue
            _copy_entry(plugin_src / src_rel, stage / "runtime" / dst_rel)
        vendor_modules = spec.get("vendorModules")
        if vendor_modules is not None:
            if not isinstance(vendor_modules, list) or not all(isinstance(m, str) for m in vendor_modules):
                raise RuntimeError(f"spec.json vendorModules for {spec['id']!r} must be a list of relative POSIX paths")
            hub_pkg_root = (REPO_ROOT / "hub").resolve()
            vendor_root = stage / "runtime" / "_vendor"
            for mod_rel in vendor_modules:
                rel_p = validate_rel_posix_path(mod_rel)
                if rel_p.parts[0] != "hub" or not mod_rel.endswith(".py"):
                    raise RuntimeError(f"Invalid vendorModules entry {mod_rel!r}: must be a .py path under hub/")
                raw_mod = REPO_ROOT / rel_p
                if raw_mod.is_symlink() or not raw_mod.is_file():
                    raise RuntimeError(f"Missing or symlink vendor module {mod_rel!r}")
                if not raw_mod.resolve().is_relative_to(hub_pkg_root):
                    raise RuntimeError(f"Vendor module {mod_rel!r} escapes hub/ directory")
                dst_mod = vendor_root / rel_p
                _copy_entry(raw_mod, dst_mod)
                cur_pkg = vendor_root / "hub"
                for seg in ("", *rel_p.parts[1:-1]):
                    if seg:
                        cur_pkg = cur_pkg / seg
                    init_py = cur_pkg / "__init__.py"
                    if not init_py.exists():
                        init_py.write_text("", encoding="utf-8")
        _copy_entry(plugin_src / spec["ui"], stage / "ui")
        _copy_entry(plugin_src / spec["iconSource"], stage / "icon")
        service_src = (
            adapter_dir / spec["serviceTemplate"]
            if "serviceTemplate" in spec
            else plugin_src / spec["serviceSource"]
        )
        nginx_src = (
            adapter_dir / spec["nginxTemplate"]
            if "nginxTemplate" in spec
            else plugin_src / spec["nginxSource"]
        )
        _copy_entry(service_src, stage / "config" / spec["service"])
        _copy_entry(nginx_src, stage / "config" / spec["nginx"])

        manifest: dict[str, Any] = {
            "schemaVersion": 1,
            "id": spec["id"],
            "name": spec["name"],
            "version": spec["version"],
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
        if "firstPartySocketBridge" in spec:
            if type(spec["firstPartySocketBridge"]) is not bool:
                raise RuntimeError(
                    f"spec.json firstPartySocketBridge for {spec['id']!r} must be a JSON boolean"
                )
            manifest["firstPartySocketBridge"] = spec["firstPartySocketBridge"]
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
    icon_filename = f"{spec['id']}.png"
    _copy_entry(plugin_src / spec["iconSource"], catalog_dir / "icons" / icon_filename)
    channel = spec.get("channel") or ("candidate" if "-rc" in spec["version"] else "stable")
    category = str(spec.get("category", "monitoring"))
    if category not in CATEGORY_LABELS:
        raise RuntimeError(f"Unknown category {category!r} for plugin {spec['id']!r}")
    frontend = spec["registry"].get("frontend", {})

    return {
        "id": spec["id"],
        "name": spec["name"],
        "version": spec["version"],
        "category": category,
        "categoryLabel": CATEGORY_LABELS[category],
        "summary": spec["summary"],
        "pluginId": spec["pluginId"],
        "port": spec["port"],
        "uiKey": spec["uiKey"],
        "bundle": f"bundles/{bundle_filename}",
        "signature": f"bundles/{sig_path.name}",
        "sha256": sha256_digest(bundle_path),
        "icon": f"icons/{icon_filename}",
        "channel": channel,
        "navigation": {
            "entryPath": f"/plugin/__URL_USER_ID__/{spec['uiKey']}/",
            "sortid": frontend.get("sortid", spec["pluginId"]),
            "urls": frontend.get("url", []),
        },
        **(
            {"firstPartySocketBridge": manifest["firstPartySocketBridge"]}
            if "firstPartySocketBridge" in manifest
            else {}
        ),
    }


LOCAL_PLUGIN_IDS = ["devicemanager"]
MINAS_PLUGIN_IDS = ["dockerctl", "pcbackup", "motrix"]
MARKET_PLUGIN_IDS = ["webdav", "qbittorrent", "115sync", "aliyundrivesync"]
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

DEFAULT_PLUGIN_IDS = LOCAL_PLUGIN_IDS + MINAS_PLUGIN_IDS
ALL_PLUGIN_IDS = DEFAULT_PLUGIN_IDS + MARKET_PLUGIN_IDS


def _is_verified_catalog_dir(catalog_dir: Path) -> bool:
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        return False
    try:
        entries = list(catalog_dir.iterdir())
    except OSError:
        return False
    if any(entry.name not in MANAGED_CATALOG_ENTRIES for entry in entries):
        return False
    required_files = (
        "repository-public.pem",
        "catalog.json",
        "catalog.json.sig",
        "SHA256SUMS.txt",
    )
    for rel in required_files:
        candidate = catalog_dir / rel
        if candidate.is_symlink() or not candidate.is_file():
            return False
    try:
        catalog = load_verified_catalog(catalog_dir, catalog_dir / "repository-public.pem")
    except Exception:
        return False
    packages = catalog.get("packages")
    if not isinstance(packages, list) or not packages:
        return False
    for pkg in packages:
        if not isinstance(pkg, dict):
            return False
        try:
            bundle_rel = validate_rel_posix_path(str(pkg.get("bundle", "")))
            sig_rel = validate_rel_posix_path(str(pkg.get("signature", "")))
            icon_rel = validate_rel_posix_path(str(pkg.get("icon", ""))) if pkg.get("icon") else None
        except Exception:
            return False
        bundle_file = catalog_dir / bundle_rel
        sig_file = catalog_dir / sig_rel
        if bundle_file.is_symlink() or not bundle_file.is_file():
            return False
        if sig_file.is_symlink() or not sig_file.is_file():
            return False
        if icon_rel is not None:
            icon_file = catalog_dir / icon_rel
            if icon_file.is_symlink() or not icon_file.is_file():
                return False
        expected_sha = pkg.get("sha256")
        if not isinstance(expected_sha, str) or sha256_digest(bundle_file) != expected_sha:
            return False
    try:
        checksum_lines = [
            line.strip()
            for line in (catalog_dir / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines()
            if line.strip()
        ]
    except Exception:
        return False
    if not checksum_lines:
        return False
    for line in checksum_lines:
        parts = line.split("  ", 1)
        if len(parts) != 2:
            return False
        expected_digest, rel = parts
        try:
            rel_safe = validate_rel_posix_path(rel)
        except Exception:
            return False
        artifact = catalog_dir / rel_safe
        if artifact.is_symlink() or not artifact.is_file():
            return False
        if sha256_digest(artifact) != expected_digest:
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
    minas_dir: Path,
    output_dir: Path,
    signing_key: Path,
    create_key: bool = False,
    allow_unverified_source: bool = False,
    lock_file: Path = REPO_ROOT / "upstreams.lock.json",
    adapters_root: Path = REPO_ROOT / "adapters",
    plugin_ids: list[str] | None = None,
    market_dir: Path | None = None,
    allow_missing_rclone: bool = False,
) -> dict[str, Any]:
    if output_dir.is_symlink():
        raise RuntimeError(f"Output path must not be a symlink: {output_dir}")
    output_dir = output_dir.resolve()
    backup_dir = output_dir.parent / f".{output_dir.name}.catalog-backup"
    # Crash recovery runs BEFORE upstream checkout / lock pre-checks so a previous
    # hard-killed swap is restored even if subsequent pre-checks fail.
    _recover_interrupted_catalog_swap(output_dir, backup_dir)

    lock_data = json.loads(lock_file.read_text(encoding="utf-8"))
    expected_minas_commit = lock_data["upstreams"]["minas_plugin"]["commit"]
    if not allow_unverified_source:
        verify_upstream_checkout(minas_dir, expected_minas_commit)
    if market_dir is not None and not allow_unverified_source:
        expected_market_commit = lock_data["upstreams"]["plugin_market"]["commit"]
        verify_upstream_checkout(market_dir, expected_market_commit)

    upstream_roots: dict[str, Path] = {
        "local": adapters_root,
        "minas_plugin": minas_dir,
    }
    if market_dir is not None:
        upstream_roots["plugin_market"] = market_dir
    signing_key_resolved = signing_key.resolve()
    for candidate_key in (signing_key_resolved, Path(os.path.abspath(str(signing_key)))):
        try:
            candidate_key.relative_to(output_dir)
        except ValueError:
            continue
        raise RuntimeError(
            f"Signing private key must reside outside output_dir: {signing_key} -> {output_dir}"
        )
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

    default_candidates = ALL_PLUGIN_IDS if market_dir is not None else DEFAULT_PLUGIN_IDS
    if plugin_ids is not None:
        selected = plugin_ids
    elif not allow_unverified_source:
        selected = list(default_candidates)
    else:
        selected = []
        for pid in default_candidates:
            spec_path = adapters_root / pid / "spec.json"
            if spec_path.is_file():
                spec = json.loads(spec_path.read_text(encoding="utf-8"))
                source_key = spec.get("upstreamSource", "minas_plugin")
                source_root = upstream_roots.get(source_key)
                if source_root is not None and (source_root / spec["upstreamSubdir"]).is_dir():
                    selected.append(pid)
        if not selected:
            selected = list(default_candidates)

    resolved_targets: list[tuple[Path, Path]] = []
    for pid in selected:
        adapter_dir = adapters_root / pid
        spec_path = adapter_dir / "spec.json"
        if not spec_path.is_file():
            raise RuntimeError(f"Unknown plugin adapter {pid!r}: missing {spec_path}")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        source_key = spec.get("upstreamSource", "minas_plugin")
        if source_key not in upstream_roots:
            raise RuntimeError(
                f"Plugin {pid!r} requires upstream source {source_key!r} (pass --market-dir)"
            )
        resolved_targets.append((adapter_dir, upstream_roots[source_key]))

    output_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = Path(tempfile.mkdtemp(prefix=f".{output_dir.name}.staging-", dir=output_dir.parent))
    try:
        os.chmod(staging_dir, 0o755)
        staged_pub_key = staging_dir / "repository-public.pem"
        fingerprint = ensure_signing_key(signing_key.resolve(), staged_pub_key, create=create_key)
        (staging_dir / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")

        packages: list[dict[str, Any]] = []
        for adapter_dir, upstream_root in resolved_targets:
            packages.append(
                build_plugin_bundle(
                    adapter_dir=adapter_dir,
                    upstream_root=upstream_root,
                    catalog_dir=staging_dir,
                    signing_key=signing_key.resolve(),
                    allow_unverified_source=allow_unverified_source,
                    allow_missing_rclone=allow_missing_rclone,
                )
            )
        catalog = {
            "schemaVersion": 1,
            "name": "Xiaomi NAS Plugin Hub",
            "generatedAt": int(time.time()),
            "categories": [{"id": k, "label": v} for k, v in CATEGORY_LABELS.items()],
            "packages": packages,
        }
        catalog_path = staging_dir / "catalog.json"
        catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        sign_detached(catalog_path, signing_key.resolve(), staging_dir / "catalog.json.sig")
        load_verified_catalog(staging_dir, staged_pub_key)

        checksum_lines: list[str] = []
        for artifact in sorted(p for p in staging_dir.rglob("*") if p.is_file()):
            rel = artifact.relative_to(staging_dir).as_posix()
            if rel in ("SHA256SUMS.txt", "verification.json"):
                continue
            checksum_lines.append(f"{sha256_digest(artifact)}  {rel}\n")
        (staging_dir / "SHA256SUMS.txt").write_text("".join(checksum_lines), encoding="ascii")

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

    return {"catalog": catalog, "fingerprint": fingerprint, "publicKey": str(output_dir / "repository-public.pem")}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build signed bundle-v1 catalog for Xiaomi NAS Plugin Hub")
    parser.add_argument("--minas-dir", type=Path, required=True, help="Local checkout of lvmaple/minas_plugin")
    parser.add_argument(
        "--market-dir",
        type=Path,
        default=None,
        help="Optional local checkout of nijez/xiaomi-nas-plugin-market to include market plugins",
    )
    parser.add_argument("--signing-key", type=Path, required=True, help="External P-256 private key PEM")
    parser.add_argument("--create-key", action="store_true", help="Create signing key if missing")
    parser.add_argument("--output", type=Path, required=True, help="Output catalog directory")
    parser.add_argument(
        "--plugins",
        type=str,
        default=None,
        help="Comma-separated plugin IDs to build (default: all active hub plugins for provided sources)",
    )
    parser.add_argument(
        "--allow-missing-rclone",
        action="store_true",
        help="Allow building webdav bundle without external Linux ARM64 bin/rclone (offline testing only)",
    )
    parser.add_argument(
        "--allow-unverified-source",
        action="store_true",
        help="Skip git commit verification (for synthetic offline unit test fixtures only)",
    )
    args = parser.parse_args(argv)
    plugin_ids = [item.strip() for item in args.plugins.split(",") if item.strip()] if args.plugins else None
    info = build_catalog(
        minas_dir=args.minas_dir,
        market_dir=args.market_dir,
        output_dir=args.output,
        signing_key=args.signing_key,
        create_key=args.create_key,
        allow_unverified_source=args.allow_unverified_source,
        allow_missing_rclone=args.allow_missing_rclone,
        plugin_ids=plugin_ids,
    )
    print(
        f"Built {len(info['catalog']['packages'])} package(s) into {args.output}; "
        f"public-key sha256={info['fingerprint']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
