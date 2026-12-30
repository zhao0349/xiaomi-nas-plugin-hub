#!/usr/bin/env python3
"""Verify signed catalog checksums, detached signatures, bundle manifests, and privacy constraints."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.manifest import CATEGORY_LABELS, load_verified_catalog, validate_manifest
from hub.signing import (
    extract_verified_bundle,
    find_openssl,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


SECRET_PATTERNS: dict[str, re.Pattern[bytes]] = {
    "private_key": re.compile(rb"-----BEGIN (?:(?:RSA |DSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----"),
    "github_token": re.compile(rb"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{25,}\b"),
    "api_token": re.compile(rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"),
    "local_macos_user_path": re.compile(rb"/Users/[A-Za-z0-9_.-]+/"),
    "local_windows_user_path": re.compile(rb"[A-Za-z]:\\Users\\[A-Za-z0-9_.-]+\\"),
}
FORBIDDEN_NAMES = {
    ".env",
    "admin-token",
    "session.key",
    "session-signing.key",
    "lan-key.pem",
    "signing.pem",
    "signing-key.pem",
    "nas-root-key",
    "private.pem",
    "server.key",
    "operator-token",
    "ws-ticket",
    "gateway-proxy-token",
    "native-access.json",
    "lan-auth.json",
    "revoked-sessions.json",
    "trusted-login-sources.json",
    "webdav-secrets.json",
    "nvr-secrets.json",
    "mibee-nvr.yaml",
    "nvr.db",
    "qbittorrent-webui-credentials.json",
    "webdav-frpc.token",
    "songloft.db",
    "cloudsync-state.json",
    "micloudbackup-state.json",
    "micloudbackup-secrets.json",
    "micloudbackup.db",
}
EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    "artifacts",
    "node_modules",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".ruff_cache",
}
UPSTREAM_WSGIDAV_EXAMPLE = b"/Users/" + b"martin/prj/git/wsgidav/wsgidav/dir_browser/htdocs"
# Adjacent Go string constants in the pinned ARM64 executable, including the
# platform names "android", "harmony", "windows" and the MIME type "image/*".
SONGLOFT_RODATA = b"File.bundle/Users/" + b"androidharmonywindowsshufflesl_pat_writtenimage/*Unknown"


class VerificationError(RuntimeError):
    """Raised when release verification detects a checksum, signature, or privacy violation."""


def _smoke_verify_vendored_runtime(
    stage: Path,
    bundle_name: str,
    repo_root: Path | None,
    *,
    entry: str = "server.py",
) -> None:
    runtime_dir = stage / "runtime"
    vendor_dir = runtime_dir / "_vendor"
    entry_py = runtime_dir / entry
    if not (vendor_dir.is_dir() and entry_py.is_file()):
        return
    repo_norm = str(repo_root.resolve()) if repo_root is not None else ""
    smoke_script = (
        "import importlib.util, os, sys; "
        "rt = os.path.realpath(sys.argv[1]); "
        "rr = os.path.realpath(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] else ''; "
        "cwd = os.path.realpath(os.getcwd()); "
        "entry = os.path.join(rt, sys.argv[3]); "
        "sys.path[:] = [os.path.dirname(entry)] + ["
        "p for p in sys.path "
        "if p and os.path.realpath(p) != cwd and (not rr or not os.path.realpath(p).startswith(rr))"
        "]; "
        "spec = importlib.util.spec_from_file_location('vendored_server_smoke', entry); "
        "mod = importlib.util.module_from_spec(spec); "
        "assert spec and spec.loader; "
        "spec.loader.exec_module(mod); "
        "bad_path = [p for p in sys.path if 'plugin-hub' in str(p).replace('\\\\', '/')]; "
        "assert not bad_path, f'plugin-hub leaked into sys.path: {bad_path}'; "
        "bad_mod = ["
        "name for name, m in sys.modules.items() "
        "if rr and getattr(m, '__file__', None) and os.path.realpath(str(m.__file__)).startswith(rr)"
        "]; "
        "assert not bad_mod, f'modules imported from repo instead of _vendor: {bad_mod}'"
    )
    # Import SDK backends without enabling their NAS-specific startup.
    clean_env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "XMHUB_PLUGIN_ID"}}
    clean_env["PYTHONNOUSERSITE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", smoke_script, str(runtime_dir), repo_norm, entry],
        cwd=str(stage),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise VerificationError(f"Vendored runtime smoke import failed in {bundle_name}: {detail}")


def _scan_bytes(label: str, raw: bytes, is_rclone_binary: bool = False) -> list[tuple[str, str]]:
    issues: list[tuple[str, str]] = []
    if label.endswith((".pyc", ".pyo", ".so", ".pyd")):
        issues.append((label, "disallowed bytecode or native extension"))
    scan_data = raw.replace(UPSTREAM_WSGIDAV_EXAMPLE, b"<upstream-doc-example>")
    for kind, pattern in SECRET_PATTERNS.items():
        if is_rclone_binary and kind == "private_key":
            continue
        if pattern.search(scan_data):
            issues.append((label, kind))
    return issues


def _verify_icon(catalog_icon: Path, bundle: Path) -> None:
    from PIL import Image

    data = catalog_icon.read_bytes()
    with zipfile.ZipFile(bundle) as archive:
        if "icon" not in archive.namelist() or archive.read("icon") != data:
            raise VerificationError(f"Bundled icon missing or different from {catalog_icon.name}: {bundle.name}")
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as icon:
            if icon.width != icon.height:
                raise VerificationError(f"Catalog icon must be square: {catalog_icon.name}")
            icon.verify()
        with Image.open(io.BytesIO(data), formats=["PNG"]) as icon:
            icon.load()
    except (OSError, ValueError, SyntaxError) as exc:
        raise VerificationError(f"Invalid PNG icon: {catalog_icon.name}") from exc


def verify_catalog_integrity(catalog_dir: Path) -> dict[str, Any]:
    """Read-only integrity check for a signed catalog directory.

    Verifies:
    - no symlinks in catalog_dir (including catalog_dir itself)
    - repository-public.pem matches repository-public.sha256
    - SHA256SUMS.txt covers the exact set of catalog files and every digest matches
    - catalog.json detached signature and schema verify cleanly
    - declared artifacts match actual files (no missing or undeclared files)
    - every bundle matches catalog sha256 and verifies its detached ECDSA signature
    """
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        raise VerificationError(f"Catalog path is not a regular directory: {catalog_dir}")
    catalog_dir = catalog_dir.resolve()
    sums_file = catalog_dir / "SHA256SUMS.txt"
    pub_key = catalog_dir / "repository-public.pem"
    pub_fp_file = catalog_dir / "repository-public.sha256"

    if sums_file.is_symlink() or not sums_file.is_file():
        raise VerificationError(f"Missing SHA256SUMS.txt in {catalog_dir}")
    if (
        pub_key.is_symlink()
        or not pub_key.is_file()
        or pub_fp_file.is_symlink()
        or not pub_fp_file.is_file()
    ):
        raise VerificationError("Missing repository-public.pem or repository-public.sha256")

    openssl = find_openssl()
    der_proc = subprocess.run(
        [openssl, "pkey", "-pubin", "-in", str(pub_key), "-outform", "DER"],
        capture_output=True,
        check=True,
    )
    expected_fp = hashlib.sha256(der_proc.stdout).hexdigest()
    recorded_fp = pub_fp_file.read_text(encoding="ascii").strip()
    if expected_fp != recorded_fp:
        raise VerificationError(
            f"Public key fingerprint mismatch: expected {expected_fp}, got {recorded_fp}"
        )

    recorded_sums: dict[str, str] = {}
    for line in sums_file.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise VerificationError(f"Malformed line in SHA256SUMS.txt: {line!r}")
        digest, rel_name = parts
        validate_rel_posix_path(rel_name)
        if rel_name in recorded_sums:
            raise VerificationError(f"Duplicate entry in SHA256SUMS.txt: {rel_name!r}")
        recorded_sums[rel_name] = digest

    for p in catalog_dir.rglob("*"):
        if p.is_symlink():
            raise VerificationError(
                f"Symlink is not allowed in catalog directory: {p.relative_to(catalog_dir).as_posix()}"
            )
    actual_files = {
        rel
        for p in catalog_dir.rglob("*")
        if p.is_file()
        for rel in (p.relative_to(catalog_dir).as_posix(),)
        if rel not in ("SHA256SUMS.txt", "verification.json")
    }
    if set(recorded_sums.keys()) != actual_files:
        missing = sorted(actual_files - set(recorded_sums.keys()))
        extra = sorted(set(recorded_sums.keys()) - actual_files)
        raise VerificationError(
            f"SHA256SUMS.txt file list mismatch: missing={missing}, extra={extra}"
        )

    for rel_name, expected_digest in sorted(recorded_sums.items()):
        target = catalog_dir / rel_name
        actual_digest = sha256_digest(target)
        if actual_digest != expected_digest:
            raise VerificationError(
                f"Checksum mismatch for {rel_name}: expected {expected_digest}, got {actual_digest}"
            )

    catalog = load_verified_catalog(catalog_dir, pub_key)
    packages = catalog.get("packages")
    if not isinstance(packages, list) or not packages:
        raise VerificationError("Verified catalog contains no packages")
    declared_artifacts = {
        "catalog.json",
        "catalog.json.sig",
        "repository-public.pem",
        "repository-public.sha256",
    }
    for pkg in packages:
        declared_artifacts.add(pkg["bundle"])
        declared_artifacts.add(pkg["signature"])
        if "assetName" in pkg:
            declared_artifacts.add("bundles/" + pkg["assetName"])
        if pkg.get("icon") != f"icons/{pkg['id']}.png":
            raise VerificationError(f"Missing or incorrect catalog icon path for {pkg['id']}")
        declared_artifacts.add(pkg["icon"])
    undeclared_files = sorted(actual_files - declared_artifacts)
    if undeclared_files:
        raise VerificationError(f"Undeclared artifacts in catalog directory: {undeclared_files}")
    missing_declared = sorted(declared_artifacts - actual_files)
    if missing_declared:
        raise VerificationError(f"Missing declared artifacts in catalog directory: {missing_declared}")
    for pkg in packages:
        pkg_id = pkg["id"]
        if pkg.get("category") not in CATEGORY_LABELS:
            raise VerificationError(f"Package {pkg_id} missing valid category")
        nav = pkg.get("navigation")
        if not isinstance(nav, dict) or not str(nav.get("entryPath", "")).startswith("/plugin/"):
            raise VerificationError(f"Package {pkg_id} missing valid navigation metadata")

        bundle_file = catalog_dir / pkg["bundle"]
        sig_file = catalog_dir / pkg["signature"]
        if sha256_digest(bundle_file) != pkg["sha256"]:
            raise VerificationError(f"Catalog sha256 mismatch for bundle {pkg['bundle']}")
        verify_detached(bundle_file, sig_file, pub_key)
        _verify_icon(catalog_dir / pkg["icon"], bundle_file)
        if "iconSha256" in pkg and sha256_digest(catalog_dir / pkg["icon"]) != pkg["iconSha256"]:
            raise VerificationError(f"Catalog icon sha256 mismatch for {pkg_id}")
        if "assetName" in pkg:
            asset = catalog_dir / "bundles" / pkg["assetName"]
            if asset.stat().st_size != pkg["assetSize"]:
                raise VerificationError(f"Release asset size mismatch: {asset.name}")
            with zipfile.ZipFile(asset) as envelope:
                if sorted(envelope.namelist()) != ["package.sig", "package.zip"]:
                    raise VerificationError(f"Unexpected release asset contents: {asset.name}")
                with envelope.open("package.zip") as member:
                    digest = hashlib.file_digest(member, "sha256").hexdigest()
                if digest != pkg["sha256"] or envelope.read("package.sig") != sig_file.read_bytes():
                    raise VerificationError(f"Release asset differs from verified bundle: {asset.name}")

    return {
        "catalog_dir": catalog_dir,
        "pub_key": pub_key,
        "expected_fp": expected_fp,
        "recorded_sums": recorded_sums,
        "actual_files": actual_files,
        "catalog": catalog,
        "packages": packages,
    }


def _private_path(parts) -> bool:
    return any(
        part in FORBIDDEN_NAMES or part.lower().endswith(".dpapi")
        or (part.startswith(".env.") and part not in {".env.example", ".env.sample", ".env.template"})
        for part in parts
    )


def _scan_source(repo_root: Path, catalog_dir: Path | None = None) -> tuple[int, list[tuple[str, str]]]:
    repo_root = repo_root.resolve()
    issues: list[tuple[str, str]] = []
    source_files_scanned = 0
    for item in sorted(repo_root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(repo_root)
        if set(rel.parts) & EXCLUDED_DIRS:
            continue
        if catalog_dir is not None and item.is_relative_to(catalog_dir):
            continue
        if _private_path(rel.parts):
            issues.append((rel.as_posix(), "forbidden file name"))
        issues.extend(_scan_bytes(rel.as_posix(), item.read_bytes()))
        source_files_scanned += 1
    return source_files_scanned, issues


def verify_public_member(name: str, data: bytes) -> None:
    issues = _scan_bytes(name, data)
    if _private_path(Path(name).parts):
        issues.append((name, "forbidden file name"))
    _raise_scan_issues(issues)


def _raise_scan_issues(issues: list[tuple[str, str]]) -> None:
    if issues:
        formatted = ", ".join(f"{name} ({kind})" for name, kind in issues[:10])
        raise VerificationError(f"Privacy or artifact scan blocked release: {formatted}")


def verify_release_catalog(
    catalog_dir: Path,
    repo_root: Path | None = REPO_ROOT,
    *,
    allow_missing_rclone: bool = False,
    allow_missing_mibee_nvr: bool = False,
    allow_missing_songloft: bool = False,
) -> dict[str, Any]:
    integrity = verify_catalog_integrity(catalog_dir)
    catalog_dir = integrity["catalog_dir"]
    expected_fp = integrity["expected_fp"]
    recorded_sums = integrity["recorded_sums"]
    packages = integrity["packages"]

    issues: list[tuple[str, str]] = []
    source_files_scanned = 0
    if repo_root is not None:
        source_files_scanned, issues = _scan_source(repo_root, catalog_dir)

    for rel_name in sorted(recorded_sums.keys()):
        if not rel_name.endswith((".zip", ".mihub")):
            target = catalog_dir / rel_name
            issues.extend(_scan_bytes(f"catalog/{rel_name}", target.read_bytes()))

    source_root = repo_root if repo_root is not None else REPO_ROOT
    for pkg in packages:
        pkg_id = pkg["id"]
        # Only the known, hash-pinned vendored binary gets its narrowly scoped exception.
        pinned = {}
        if pkg_id == "webdav":
            spec = json.loads((source_root / "adapters/webdav/spec.json").read_bytes())
            pinned = {"runtime/" + spec[k]["path"]: spec[k]["sha256"] for k in ("rcloneBinary", "frpcBinary")}
        bundle_file = catalog_dir / pkg["bundle"]

        with zipfile.ZipFile(bundle_file) as zf:
            if zf.testzip() is not None:
                raise VerificationError(f"Corrupted ZIP archive: {pkg['bundle']}")
            if not allow_missing_rclone and (missing := pinned.keys() - set(zf.namelist())):
                raise VerificationError(f"Missing pinned WebDAV binary: {sorted(missing)}")
            for entry in zf.infolist():
                if entry.is_dir():
                    continue
                rel_p = validate_rel_posix_path(entry.filename)
                if _private_path(rel_p.parts):
                    issues.append((f"{pkg['bundle']}!{entry.filename}", "forbidden file in bundle"))
                entry_bytes = zf.read(entry)
                if entry.filename in pinned and hashlib.sha256(entry_bytes).hexdigest() != pinned[entry.filename]:
                    raise VerificationError(f"Vendored binary digest mismatch in {pkg_id}: {entry.filename}")
                is_rclone = pkg_id == "webdav" and entry.filename == "runtime/bin/rclone" and entry.filename in pinned
                if pkg_id == "songloft" and entry.filename == "runtime/bin/songloft":
                    # The original executable is hash-verified after extraction below.
                    entry_bytes = entry_bytes.replace(SONGLOFT_RODATA, b"<upstream-string-table>")
                if not is_rclone and (
                    re.search(rb"(?<![\w.-])plugin-hub/", entry_bytes) or b"/data/plugin/plugin-hub" in entry_bytes
                ):
                    issues.append(
                        (
                            f"{pkg['bundle']}!{entry.filename}",
                            "forbidden hub coupling path (plugin-hub/)",
                        )
                    )
                issues.extend(
                    _scan_bytes(
                        f"{pkg['bundle']}!{entry.filename}",
                        entry_bytes,
                        is_rclone_binary=is_rclone,
                    )
                )

        with tempfile.TemporaryDirectory(prefix=f"verify-bundle-{pkg_id}-") as tmp:
            stage = Path(tmp)
            extract_verified_bundle(bundle_file, stage)
            manifest = validate_manifest(
                json.loads((stage / "manifest.json").read_text(encoding="utf-8"))
            )
            if (manifest["id"], manifest["version"]) != (pkg["id"], pkg["version"]):
                raise VerificationError(f"Manifest identity mismatch in {pkg['bundle']}")
            if pkg.get("firstPartySocketBridge") != manifest.get("firstPartySocketBridge"):
                raise VerificationError(f"Socket bridge flag mismatch in {pkg['bundle']}")
            if manifest.get("firstPartySocketBridge") is True:
                required = ["runtime/server.py", "runtime/ui/index.html", "ui/index.html"]
                if pkg_id != "devicemanager":
                    required.append("runtime/_vendor/hub/security.py")
                for name in required:
                    if not (stage / name).is_file():
                        raise VerificationError(f"First-party runtime missing {name} in {pkg['bundle']}")
            if pkg_id == "micloudbackup":
                for name in (
                    "sdk_http.py",
                    "backend/app.py",
                    "backend/auth.py",
                    "_vendor/hub/services/xiaomi_auth.py",
                    "_vendor/hub/services/xiaomi_crypto.py",
                    "_vendor/hub/services/xiaomi_e2ee.py",
                    "backend/exif.py",
                    "backend/gallery.py",
                    "backend/ledger.py",
                    "backend/paths.py",
                    "backend/service.py",
                ):
                    if not (stage / "runtime" / name).is_file():
                        raise VerificationError(f"MiCloudBackup runtime missing {name}")
            if pkg_id == "songloft":
                for name in ("sdk_http.py", "backend/app.py", "backend/engine.py", "backend/songloft_api.py",
                             "_vendor/hub/services/xiaomi_auth.py"):
                    if not (stage / "runtime" / name).is_file():
                        raise VerificationError(f"Songloft runtime missing {name}")
                assets = json.loads((source_root / "upstreams.lock.json").read_bytes())["releaseAssets"]
                for name, digest in (("bin/songloft", assets["songloft"]["sha256"]),
                                     ("miot.jsplugin.zip", assets["songloftMiot"]["hubSha256"])):
                    file = stage / "runtime" / name
                    if not file.exists() and allow_missing_songloft:
                        continue
                    if not file.is_file() or sha256_digest(file) != digest:
                        raise VerificationError(f"Missing or incorrect pinned Songloft component {name}")
            if pkg_id == "nvr":
                spec = json.loads((source_root / "adapters/nvr/spec.json").read_text(encoding="utf-8"))["mibeeNvrBinary"]
                binary = stage / "runtime" / spec["path"]
                if binary.is_file():
                    if sha256_digest(binary) != spec["sha256"]:
                        raise VerificationError("MiBee NVR binary SHA-256 mismatch")
                    profile = spec["sourceBuild"]
                    marker = binary.with_name("mibee-nvr.capabilities.json")
                    try:
                        capabilities = json.loads(marker.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        raise VerificationError("Missing MiBee NVR build capability record") from None
                    expected_capabilities = {"humanArchive": 1, "wallClockSegments": 1, "sqlBridge": 1,
                                             "version": spec["version"], "sourceCommit": profile["commit"],
                                             "patchSha256": profile["patchSha256"]}
                    if capabilities != expected_capabilities:
                        raise VerificationError("MiBee NVR capability record does not match the pinned build")
                    bundled_patch = stage / "runtime/licenses/source" / profile["patch"]
                    if not bundled_patch.is_file() or sha256_digest(bundled_patch) != profile["patchSha256"]:
                        raise VerificationError("Missing or inconsistent MiBee NVR corresponding source patch")
                    if not (stage / "runtime/_vendor/hub/services/nvr_preparations.py").is_file():
                        raise VerificationError("Missing NVR range preparation runtime")
                    if not (stage / "runtime/_vendor/hub/services/nvr_sqlite.py").is_file():
                        raise VerificationError("Missing NVR SQLite bridge runtime")
                elif not allow_missing_mibee_nvr:
                    raise VerificationError("Missing pinned MiBee NVR binary in release bundle")
            _smoke_verify_vendored_runtime(
                stage, pkg["bundle"], source_root,
                entry="backend/app.py" if pkg_id in ("micloudbackup", "songloft") else "server.py",
            )

    _raise_scan_issues(issues)

    report = {
        "ok": True,
        "publicKeyFingerprint": expected_fp,
        "sourceFilesScanned": source_files_scanned,
        "verifiedPackages": [p["id"] for p in packages],
        "packageCount": len(packages),
        "checksumsVerified": len(recorded_sums),
        "privacyScanPassed": True,
    }
    (catalog_dir / "verification.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify signed Xiaomi NAS Plugin Hub catalog")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--catalog-dir", type=Path, help="Built catalog directory")
    mode.add_argument("--scan-source-only", action="store_true", help="Run only the repository privacy scan")
    parser.add_argument("--allow-missing-rclone", action="store_true", help="Accept an offline bundle without WebDAV binaries")
    parser.add_argument("--allow-missing-mibee-nvr", action="store_true", help="Accept an offline contract-test bundle without MiBee NVR")
    parser.add_argument("--allow-missing-songloft", action="store_true", help="Accept an offline contract-test bundle without Songloft or MIoT")
    parser.add_argument(
        "--no-repo-scan",
        action="store_true",
        help="Only scan the catalog directory (skip repository source scan)",
    )
    args = parser.parse_args(argv)
    if args.scan_source_only and args.no_repo_scan:
        parser.error("--no-repo-scan requires --catalog-dir")
    try:
        if args.scan_source_only:
            count, issues = _scan_source(REPO_ROOT)
            _raise_scan_issues(issues)
            report = {"ok": True, "sourceFilesScanned": count, "privacyScanPassed": True}
        else:
            report = verify_release_catalog(
                catalog_dir=args.catalog_dir,
                repo_root=None if args.no_repo_scan else REPO_ROOT,
                allow_missing_rclone=args.allow_missing_rclone,
                allow_missing_mibee_nvr=args.allow_missing_mibee_nvr,
                allow_missing_songloft=args.allow_missing_songloft,
            )
    except VerificationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
