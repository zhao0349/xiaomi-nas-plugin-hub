#!/usr/bin/env python3
"""Build signed bundle-v1 packages and catalog from locked external upstream checkouts."""

from __future__ import annotations

import argparse
import json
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

from hub.manifest import load_verified_catalog, validate_manifest
from hub.signing import (
    ensure_signing_key,
    pack_deterministic_zip,
    sha256_digest,
    sign_detached,
)


def _copy_entry(src: Path, dst: Path) -> None:
    if not src.exists():
        raise RuntimeError(f"Required upstream source path does not exist: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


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
) -> dict[str, Any]:
    spec = json.loads((adapter_dir / "spec.json").read_text(encoding="utf-8"))
    plugin_src = upstream_root / spec["upstreamSubdir"]
    if not plugin_src.is_dir():
        raise RuntimeError(f"Missing plugin directory in upstream checkout: {plugin_src}")

    with tempfile.TemporaryDirectory(prefix=f"hub-bundle-{spec['id']}-") as tmp:
        stage = Path(tmp)
        for src_rel, dst_rel in spec["runtime"].items():
            _copy_entry(plugin_src / src_rel, stage / "runtime" / dst_rel)
        _copy_entry(plugin_src / spec["ui"], stage / "ui")
        _copy_entry(plugin_src / spec["iconSource"], stage / "icon")
        _copy_entry(
            adapter_dir / spec["serviceTemplate"],
            stage / "config" / spec["service"],
        )
        _copy_entry(
            adapter_dir / spec["nginxTemplate"],
            stage / "config" / spec["nginx"],
        )

        manifest = {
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

    return {
        "id": spec["id"],
        "name": spec["name"],
        "version": spec["version"],
        "summary": spec["summary"],
        "bundle": f"bundles/{bundle_filename}",
        "signature": f"bundles/{sig_path.name}",
        "sha256": sha256_digest(bundle_path),
        "icon": f"icons/{icon_filename}",
        "channel": "stable",
    }


DEFAULT_PLUGIN_IDS = ["sysmon", "dockerctl", "pcbackup", "motrix"]


def build_catalog(
    minas_dir: Path,
    output_dir: Path,
    signing_key: Path,
    create_key: bool = False,
    allow_unverified_source: bool = False,
    lock_file: Path = REPO_ROOT / "upstreams.lock.json",
    adapters_root: Path = REPO_ROOT / "adapters",
    plugin_ids: list[str] | None = None,
) -> dict[str, Any]:
    lock_data = json.loads(lock_file.read_text(encoding="utf-8"))
    expected_commit = lock_data["upstreams"]["minas_plugin"]["commit"]
    if not allow_unverified_source:
        verify_upstream_checkout(minas_dir, expected_commit)

    output_dir = output_dir.resolve()
    pub_key = output_dir / "repository-public.pem"
    fingerprint = ensure_signing_key(signing_key.resolve(), pub_key, create=create_key)
    (output_dir / "repository-public.sha256").write_text(fingerprint + "\n", encoding="ascii")

    if plugin_ids is not None:
        selected = plugin_ids
    elif not allow_unverified_source:
        selected = list(DEFAULT_PLUGIN_IDS)
    else:
        selected = []
        for pid in DEFAULT_PLUGIN_IDS:
            spec_path = adapters_root / pid / "spec.json"
            if spec_path.is_file():
                spec = json.loads(spec_path.read_text(encoding="utf-8"))
                if (minas_dir / spec["upstreamSubdir"]).is_dir():
                    selected.append(pid)
        if not selected:
            selected = list(DEFAULT_PLUGIN_IDS)

    packages = [
        build_plugin_bundle(adapters_root / pid, minas_dir, output_dir, signing_key.resolve())
        for pid in selected
    ]
    catalog = {
        "schemaVersion": 1,
        "name": "Xiaomi NAS Plugin Hub",
        "generatedAt": int(time.time()),
        "packages": packages,
    }
    catalog_path = output_dir / "catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sign_detached(catalog_path, signing_key.resolve(), output_dir / "catalog.json.sig")
    load_verified_catalog(output_dir, pub_key)
    return {"catalog": catalog, "fingerprint": fingerprint, "publicKey": str(pub_key)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build signed bundle-v1 catalog for Xiaomi NAS Plugin Hub")
    parser.add_argument("--minas-dir", type=Path, required=True, help="Local checkout of lvmaple/minas_plugin")
    parser.add_argument("--signing-key", type=Path, required=True, help="External P-256 private key PEM")
    parser.add_argument("--create-key", action="store_true", help="Create signing key if missing")
    parser.add_argument("--output", type=Path, required=True, help="Output catalog directory")
    parser.add_argument(
        "--plugins",
        type=str,
        default=None,
        help="Comma-separated plugin IDs to build (default: all active hub plugins)",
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
        output_dir=args.output,
        signing_key=args.signing_key,
        create_key=args.create_key,
        allow_unverified_source=args.allow_unverified_source,
        plugin_ids=plugin_ids,
    )
    print(
        f"Built {len(info['catalog']['packages'])} package(s) into {args.output}; "
        f"public-key sha256={info['fingerprint']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
