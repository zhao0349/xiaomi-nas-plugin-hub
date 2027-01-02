#!/usr/bin/env python3
"""Verify signed Windows PC Backup companion release manifest, P-256 signatures, checksums, and ZIP safety."""

from __future__ import annotations

import argparse
import json
import re
import stat
import sys
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hub.signing import (
    SignatureError,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)

FORBIDDEN_ZIP_NAMES = {
    "secrets.dpapi",
    "lan-key.pem",
    "signing.pem",
    "signing-key.pem",
    "admin-token",
    "gateway-proxy-token",
    "native-access.json",
    "pcbackup_service.py",
    "server.py",
}
PRIVATE_KEY_RE = re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----")
TOKEN_LEAK_RE = re.compile(rb"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{25,}\b")
COMPANION_ZIP_RE = re.compile(
    r"^xiaomi-pcbackup-companion-([0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?)-(win-[a-z0-9-]+)\.zip$"
)
DEFAULT_GUI_EXE = "xiaomi-pcbackup-companion/xiaomi-pcbackup-companion.exe"
DEFAULT_CLI_EXE = "xiaomi-pcbackup-companion/xiaomi-pcbackup-cli.exe"


class CompanionVerificationError(RuntimeError):
    """Raised when companion artifact verification fails."""


def _path_present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _ensure_regular(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise CompanionVerificationError(f"Missing or invalid regular file ({label}): {path}")
    return path


def _scan_companion_zip(zip_path: Path, gui_exe: str, cli_exe: str) -> int:
    seen_members: set[str] = set()
    has_internal = False
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            try:
                rel = validate_rel_posix_path(info.filename)
            except SignatureError as exc:
                raise CompanionVerificationError(str(exc)) from exc
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode):
                raise CompanionVerificationError(f"ZIP contains disallowed special file: {info.filename}")
            norm_rel = rel.as_posix()
            seen_members.add(norm_rel)
            if "/_internal/" in f"/{norm_rel}":
                has_internal = True
            base_lower = rel.name.lower()
            if base_lower in FORBIDDEN_ZIP_NAMES or base_lower.endswith((".pem", ".key", ".dpapi")):
                raise CompanionVerificationError(f"ZIP contains forbidden secret/server file: {norm_rel}")
            if "/hub/" in f"/{norm_rel}" or "/pcbackup_service" in f"/{norm_rel}" or "/xmhub_pcbackup" in f"/{norm_rel}":
                raise CompanionVerificationError(f"ZIP unexpectedly bundles Hub NAS server code: {norm_rel}")
            if not info.is_dir():
                sample = zf.read(info)
                if PRIVATE_KEY_RE.search(sample) or TOKEN_LEAK_RE.search(sample):
                    raise CompanionVerificationError(f"Sensitive key or token pattern found in ZIP member: {norm_rel}")

    if gui_exe not in seen_members or cli_exe not in seen_members or not has_internal:
        raise CompanionVerificationError(
            f"ZIP missing required PyInstaller --onedir layout ({gui_exe}, {cli_exe}, _internal/)"
        )
    return len(seen_members)


def verify_companion_release(
    *,
    release_dir: Path,
    public_key: Path | None = None,
    expected_public_key_sha256: str | None = None,
) -> dict[str, Any]:
    if not release_dir.is_dir():
        raise CompanionVerificationError(f"Release directory does not exist: {release_dir}")

    manifest_path = release_dir / "companion-release.json"
    manifest_sig = release_dir / "companion-release.json.sig"
    has_manifest = _path_present(manifest_path)
    has_manifest_sig = _path_present(manifest_sig)
    if has_manifest != has_manifest_sig:
        raise CompanionVerificationError(
            "Incomplete legacy companion manifest pair: provide both companion-release.json and companion-release.json.sig"
        )

    legacy_key = release_dir / "companion-public.pem"
    if public_key is None:
        # A caller-provided pin can also authenticate the key from an older bundle.
        public_key = REPO_ROOT / ".github/release-signing.pub"
        if expected_public_key_sha256 and _path_present(legacy_key):
            public_key = legacy_key
    pub_pem = _ensure_regular(public_key, "verifying public key")

    try:
        actual_pub_fp = public_key_der_sha256(pub_pem).lower()
    except SignatureError as exc:
        raise CompanionVerificationError(str(exc)) from exc

    if expected_public_key_sha256:
        exp_fp = expected_public_key_sha256.strip().lower()
        if actual_pub_fp != exp_fp:
            raise CompanionVerificationError(
                f"Public key fingerprint mismatch against expected pin: expected={exp_fp}, actual={actual_pub_fp}"
            )

    if not has_manifest:
        if _path_present(release_dir / "SHA256SUMS.txt") or _path_present(release_dir / "companion-public.sha256"):
            raise CompanionVerificationError(
                "Legacy SHA256SUMS.txt or companion-public.sha256 requires companion-release.json"
            )
        candidates = [
            path for path in release_dir.iterdir()
            if path.is_file() and not path.is_symlink() and COMPANION_ZIP_RE.fullmatch(path.name)
        ]
        if len(candidates) != 1:
            raise CompanionVerificationError(
                f"Expected exactly one companion ZIP in {release_dir}, found {len(candidates)}"
            )
        zip_path = _ensure_regular(candidates[0], "artifact zip")
        match = COMPANION_ZIP_RE.fullmatch(zip_path.name)
        assert match is not None
        version, arch = match.group(1), match.group(2)
        zip_sig_name = f"{zip_path.name}.sig"
        zip_sig_path = _ensure_regular(release_dir / zip_sig_name, "artifact zip sig")
        try:
            verify_detached(zip_path, zip_sig_path, pub_pem)
        except SignatureError as exc:
            raise CompanionVerificationError(f"ZIP signature verification failed: {exc}") from exc
        member_count = _scan_companion_zip(zip_path, DEFAULT_GUI_EXE, DEFAULT_CLI_EXE)
        return {
            "ok": True,
            "version": version,
            "arch": arch,
            "publicKeySha256": actual_pub_fp,
            "artifact": {
                "filename": zip_path.name,
                "sha256": sha256_digest(zip_path),
                "size": zip_path.stat().st_size,
                "zipSignature": zip_sig_name,
                "guiExecutable": DEFAULT_GUI_EXE,
                "cliExecutable": DEFAULT_CLI_EXE,
            },
            "memberCount": member_count,
        }

    manifest_path = _ensure_regular(manifest_path, "companion-release.json")
    manifest_sig = _ensure_regular(manifest_sig, "companion-release.json.sig")

    try:
        verify_detached(manifest_path, manifest_sig, pub_pem)
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (SignatureError, ValueError, OSError) as exc:
        raise CompanionVerificationError(f"Manifest signature or JSON invalid: {exc}") from exc

    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
        raise CompanionVerificationError("Unsupported companion-release.json schemaVersion")
    if doc.get("product") != "xiaomi-pcbackup-companion":
        raise CompanionVerificationError("Unexpected product identifier in companion-release.json")
    if doc.get("packaging") != "pyinstaller-onedir-zip":
        raise CompanionVerificationError("Unexpected packaging format in companion-release.json")
    if doc.get("authenticodeSigned") is not False:
        raise CompanionVerificationError("authenticodeSigned must accurately be false unless Authenticode-signed")
    if doc.get("signatureType") != "project-p256-detached":
        raise CompanionVerificationError("Unexpected signatureType")
    if str(doc.get("publicKeySha256") or "").strip().lower() != actual_pub_fp:
        raise CompanionVerificationError("Manifest publicKeySha256 does not match verifying key")

    art = doc.get("artifact")
    if not isinstance(art, dict):
        raise CompanionVerificationError("Missing artifact section in companion-release.json")
    zip_name = str(art.get("filename") or "")
    zip_sig_name = str(art.get("zipSignature") or "")
    gui_exe = str(art.get("guiExecutable") or "")
    cli_exe = str(art.get("cliExecutable") or "")
    if not zip_name or "/" in zip_name or "\\" in zip_name:
        raise CompanionVerificationError(f"Invalid artifact filename: {zip_name!r}")

    zip_path = _ensure_regular(release_dir / zip_name, "artifact zip")
    zip_sig_path = _ensure_regular(release_dir / zip_sig_name, "artifact zip sig")

    try:
        verify_detached(zip_path, zip_sig_path, pub_pem)
    except SignatureError as exc:
        raise CompanionVerificationError(f"ZIP signature verification failed: {exc}") from exc

    actual_zip_sha = sha256_digest(zip_path)
    actual_zip_size = zip_path.stat().st_size
    if str(art.get("sha256") or "").lower() != actual_zip_sha:
        raise CompanionVerificationError(
            f"ZIP SHA-256 mismatch: manifest={art.get('sha256')}, actual={actual_zip_sha}"
        )
    if int(art.get("size") or -1) != actual_zip_size:
        raise CompanionVerificationError(
            f"ZIP size mismatch: manifest={art.get('size')}, actual={actual_zip_size}"
        )

    if _path_present(release_dir / "SHA256SUMS.txt") or _path_present(release_dir / "companion-public.sha256"):
        sums_file = _ensure_regular(release_dir / "SHA256SUMS.txt", "SHA256SUMS.txt")
        pin_file = _ensure_regular(release_dir / "companion-public.sha256", "companion-public.sha256")
        if (pin_file.read_text(encoding="utf-8").strip().lower() != actual_pub_fp
                or public_key_der_sha256(_ensure_regular(legacy_key, legacy_key.name)) != actual_pub_fp):
            raise CompanionVerificationError("Legacy companion-public.sha256 differs from the verifying key")
        sums_map: dict[str, str] = {}
        for line in sums_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            if len(parts) != 2 or len(parts[0]) != 64:
                raise CompanionVerificationError(f"Malformed SHA256SUMS.txt line: {line!r}")
            sums_map[parts[1]] = parts[0].lower()
        for name in (zip_name, zip_sig_name, "companion-release.json", "companion-release.json.sig", legacy_key.name):
            if sums_map.get(name) != sha256_digest(_ensure_regular(release_dir / name, name)):
                raise CompanionVerificationError(f"SHA256SUMS.txt missing or incorrect checksum for {name}")

    member_count = _scan_companion_zip(zip_path, gui_exe, cli_exe)
    return {
        "ok": True,
        "version": doc["version"],
        "arch": doc["arch"],
        "publicKeySha256": actual_pub_fp,
        "artifact": art,
        "memberCount": member_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-dir", type=Path, required=True)
    parser.add_argument("--public-key-sha256", default=None)
    args = parser.parse_args(argv)
    try:
        res = verify_companion_release(
            release_dir=args.release_dir,
            expected_public_key_sha256=args.public_key_sha256,
        )
    except CompanionVerificationError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
