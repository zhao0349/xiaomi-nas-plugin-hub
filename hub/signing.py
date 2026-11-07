"""Detached P-256 signing, verification, and deterministic ZIP helpers."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import zipfile
from pathlib import Path, PurePosixPath


MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 192 * 1024 * 1024
MAX_BUNDLE_FILES = 5000
DETERMINISTIC_ZIP_TIME = (2026, 9, 2, 0, 0, 0)


class SignatureError(RuntimeError):
    """Raised when bundle or catalog verification fails."""


def find_openssl() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    candidates = [
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise SignatureError("openssl executable not found in PATH")


def sha256_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def ensure_signing_key(private_key: Path, public_key: Path, create: bool = False) -> str:
    openssl = find_openssl()
    if not private_key.is_file():
        if not create:
            raise SignatureError(f"Signing key not found: {private_key}")
        private_key.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [openssl, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(private_key)],
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            os.chmod(private_key, 0o600)
        except OSError:
            pass
    public_key.parent.mkdir(parents=True, exist_ok=True)
    pub_res = subprocess.run(
        [openssl, "ec", "-in", str(private_key), "-pubout"],
        check=True,
        capture_output=True,
    )
    public_key.write_bytes(pub_res.stdout)
    der_res = subprocess.run(
        [openssl, "pkey", "-pubin", "-in", str(public_key), "-outform", "DER"],
        check=True,
        capture_output=True,
    )
    return hashlib.sha256(der_res.stdout).hexdigest()


def sign_detached(payload: Path, private_key: Path, signature: Path) -> None:
    openssl = find_openssl()
    signature.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [openssl, "dgst", "-sha256", "-sign", str(private_key), "-out", str(signature), str(payload)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "openssl sign failed").strip()
        raise SignatureError(f"Cannot sign {payload.name}: {detail}")


def verify_detached(payload: Path, signature: Path, public_key: Path) -> None:
    if not payload.is_file() or not signature.is_file() or not public_key.is_file():
        raise SignatureError("Missing payload, signature, or public key for verification")
    openssl = find_openssl()
    res = subprocess.run(
        [
            openssl,
            "dgst",
            "-sha256",
            "-verify",
            str(public_key),
            "-signature",
            str(signature),
            str(payload),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "signature mismatch").strip()
        raise SignatureError(f"Signature verification failed: {detail}")


def validate_rel_posix_path(member_name: str) -> PurePosixPath:
    rel = PurePosixPath(member_name)
    if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
        raise SignatureError(f"Unsafe archive path: {member_name!r}")
    return rel


def pack_deterministic_zip(source_dir: Path, target_zip: Path) -> None:
    target_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for item in sorted(p for p in source_dir.rglob("*") if p.is_file() or p.is_symlink()):
            if item.is_symlink():
                raise SignatureError(f"Refusing to pack symlink into bundle: {item}")
            rel = item.relative_to(source_dir).as_posix()
            validate_rel_posix_path(rel)
            info = zipfile.ZipInfo(rel, date_time=DETERMINISTIC_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            raw_bytes = item.read_bytes()
            is_exec = (
                item.suffix == ".cgi"
                or item.name.endswith(".sh")
                or raw_bytes.startswith(b"#!")
                or raw_bytes.startswith(b"\x7fELF")
                or "/bin/" in f"/{rel}"
            )
            mode = 0o100755 if is_exec else 0o100644
            info.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(info, raw_bytes)


def extract_verified_bundle(bundle_zip: Path, dest_dir: Path) -> None:
    if bundle_zip.stat().st_size > MAX_BUNDLE_BYTES:
        raise SignatureError("Bundle exceeds 64 MiB compressed limit")
    total_size = 0
    with zipfile.ZipFile(bundle_zip) as zf:
        entries = zf.infolist()
        if len(entries) > MAX_BUNDLE_FILES:
            raise SignatureError("Bundle exceeds maximum file count")
        for info in entries:
            validate_rel_posix_path(info.filename)
            total_size += info.file_size
            if total_size > MAX_EXPANDED_BYTES:
                raise SignatureError("Bundle exceeds 192 MiB expanded limit")
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode) or stat.S_ISFIFO(mode):
                raise SignatureError(f"Bundle contains disallowed special file: {info.filename}")
        zf.extractall(dest_dir)
        for sub_dir in (dest_dir, *(p for p in dest_dir.rglob("*") if p.is_dir())):
            try:
                os.chmod(sub_dir, 0o755)
            except OSError:
                pass
        for info in entries:
            mode = ((info.external_attr >> 16) & 0o777) or 0o644
            extracted_file = dest_dir / info.filename
            if extracted_file.is_file():
                try:
                    os.chmod(extracted_file, mode)
                except OSError:
                    pass
