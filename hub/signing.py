"""Detached P-256 signing, verification, and deterministic ZIP helpers."""

from __future__ import annotations

import base64
import binascii
from functools import lru_cache
import hashlib
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath


MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 192 * 1024 * 1024
MAX_BUNDLE_FILES = 5000
DETERMINISTIC_ZIP_TIME = (2026, 9, 2, 0, 0, 0)

# RFC 5480 uncompressed P-256 (prime256v1 / secp256r1) SubjectPublicKeyInfo DER prefix (27 bytes).
_P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004")
_P256_SPKI_DER_LEN = len(_P256_SPKI_PREFIX) + 64
_P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B

# Keep in parity with scripts/download_plugin_sdk.py (which runs standalone outside a checkout).
if os.name == "nt":
    OPENSSL_CANDIDATES = (
        r"C:\Program Files\Git\usr\bin\openssl.exe",
        r"C:\Program Files\Git\ucrt64\bin\openssl.exe",
        r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe",
    )
elif sys.platform == "darwin":
    # Prefer Homebrew OpenSSL over the system's LibreSSL when PATH is incomplete.
    OPENSSL_CANDIDATES = (
        "/opt/homebrew/bin/openssl",
        "/opt/homebrew/opt/openssl@3/bin/openssl",
        "/usr/local/opt/openssl@3/bin/openssl",
        "/usr/local/bin/openssl",
        "/usr/bin/openssl",
    )
else:
    OPENSSL_CANDIDATES = ("/usr/bin/openssl", "/usr/local/bin/openssl", "/bin/openssl", "/usr/sbin/openssl")


class SignatureError(RuntimeError):
    """Raised when bundle or catalog verification fails."""


def _fallback_identity(path: Path) -> tuple[int, int] | None:
    try:
        # The path was already resolved. Reject any new link at the target.
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
        return None
    if os.name == "posix" and (
        info.st_uid not in (0, os.getuid()) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        return None
    return info.st_dev, info.st_ino


def find_openssl() -> str:
    found = shutil.which("openssl", path=os.environ.get("PATH", ""))
    if found:
        return found
    for candidate in OPENSSL_CANDIDATES:
        try:
            # Check and use the same target even for alternatives and Homebrew links.
            path = Path(candidate).resolve(strict=True)
        except (OSError, RuntimeError):  # Missing, inaccessible or cyclic link.
            continue
        if _fallback_identity(path) is not None:
            return str(path)
    raise SignatureError(
        "openssl executable not found; check the installation location and file permissions, "
        "or add a trusted OpenSSL directory to PATH"
    )


def sha256_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


class _InvalidPublicKeyPem(SignatureError):
    """Internal error raised when OpenSSL rejects a public key PEM."""


def _decode_p256_spki_der(pem_bytes: bytes) -> bytes | None:
    """Strictly decode an uncompressed P-256 SPKI PEM into DER, or return None to fall back to OpenSSL."""
    try:
        text = pem_bytes.decode("ascii")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    if (
        len(lines) < 3
        or lines[0] != "-----BEGIN PUBLIC KEY-----"
        or lines[-1] != "-----END PUBLIC KEY-----"
    ):
        return None
    body = lines[1:-1]
    if any(not line or len(line) > 64 or any(ch.isspace() for ch in line) for line in body):
        return None
    try:
        der = base64.b64decode("".join(body), validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(der) != _P256_SPKI_DER_LEN or not der.startswith(_P256_SPKI_PREFIX):
        return None
    x = int.from_bytes(der[27:59], "big")
    y = int.from_bytes(der[59:91], "big")
    if x >= _P256_P or y >= _P256_P:
        return None
    if (y * y - (x * x * x - 3 * x + _P256_B)) % _P256_P != 0:
        return None
    return der


@lru_cache(maxsize=256)
def _public_key_der_sha256_from_pem(pem_bytes: bytes) -> str:
    der = _decode_p256_spki_der(pem_bytes)
    if der is not None:
        return hashlib.sha256(der).hexdigest()
    openssl = find_openssl()
    res = subprocess.run(
        [openssl, "pkey", "-pubin", "-outform", "DER"],
        input=pem_bytes,
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        detail = (res.stderr or res.stdout or b"invalid public key").decode("utf-8", errors="replace").strip()
        raise _InvalidPublicKeyPem(detail)
    return hashlib.sha256(res.stdout).hexdigest()


def public_key_der_sha256(public_key: Path) -> str:
    """Compute canonical SHA-256 hex digest of a PEM SubjectPublicKeyInfo DER encoding."""
    if public_key.is_symlink() or not public_key.is_file():
        raise SignatureError(f"Public key is not a regular file: {public_key}")
    try:
        pem_bytes = public_key.read_bytes()
    except OSError as exc:
        raise SignatureError(f"Invalid public key PEM ({public_key.name}): {exc}") from exc
    try:
        return _public_key_der_sha256_from_pem(pem_bytes)
    except _InvalidPublicKeyPem as exc:
        raise SignatureError(f"Invalid public key PEM ({public_key.name}): {exc}") from None


def prepare_signing_key(private_key: Path, public_key: Path, create: bool = False) -> tuple[str, bool]:
    """Export the persistent key's public fingerprint and report whether this call created it."""
    openssl = find_openssl()
    created = False
    if not private_key.is_file():
        if not create:
            raise SignatureError(f"Signing key not found: {private_key}")
        private_key.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=private_key.parent, prefix=".xmhub-key-") as tmp:
            candidate = Path(tmp) / "private.pem"
            subprocess.run(
                [openssl, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(candidate)],
                check=True,
                capture_output=True,
                text=True,
            )
            candidate.chmod(0o600)
            try:
                # Both operations publish the complete key without replacing a concurrent builder's key.
                if os.name == "nt":
                    candidate.rename(private_key)
                else:
                    os.link(candidate, private_key)
                created = True
            except FileExistsError:
                pass
    public_key.parent.mkdir(parents=True, exist_ok=True)
    pub_res = subprocess.run(
        [openssl, "ec", "-in", str(private_key), "-pubout"],
        check=True,
        capture_output=True,
    )
    public_key.write_bytes(pub_res.stdout)
    return public_key_der_sha256(public_key), created


def ensure_signing_key(private_key: Path, public_key: Path, create: bool = False) -> str:
    fingerprint, _ = prepare_signing_key(private_key, public_key, create=create)
    return fingerprint


def require_p256_public_key(public_key: Path) -> None:
    result = subprocess.run(
        [find_openssl(), "ec", "-pubin", "-in", str(public_key), "-text", "-noout"],
        capture_output=True, check=False,
    )
    if result.returncode != 0 or b"ASN1 OID: prime256v1" not in result.stdout.splitlines():
        raise SignatureError("Signing requires an ECDSA P-256 public key")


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
    if (
        payload.is_symlink()
        or signature.is_symlink()
        or public_key.is_symlink()
        or not payload.is_file()
        or not signature.is_file()
        or not public_key.is_file()
    ):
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
    if (
        not isinstance(member_name, str)
        or not member_name
        or "\\" in member_name
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in member_name)
    ):
        raise SignatureError(f"Unsafe archive path: {member_name!r}")
    rel = PurePosixPath(member_name)
    if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
        raise SignatureError(f"Unsafe archive path: {member_name!r}")
    first = rel.parts[0]
    if len(first) >= 2 and first[0].isalpha() and first[1] == ":":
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


def validated_bundle_entries(
    archive: zipfile.ZipFile, max_expanded_bytes: int = MAX_EXPANDED_BYTES,
) -> dict[PurePosixPath, zipfile.ZipInfo]:
    entries = archive.infolist()
    if len(entries) > MAX_BUNDLE_FILES:
        raise SignatureError("Bundle exceeds maximum file count")
    result: dict[PurePosixPath, zipfile.ZipInfo] = {}
    declared_total = 0
    for info in entries:
        rel = validate_rel_posix_path(info.filename)
        if rel in result:
            raise SignatureError(f"Duplicate bundle entry: {info.filename}")
        if info.file_size < 0:
            raise SignatureError(f"Bundle contains invalid negative entry size: {info.filename}")
        declared_total += info.file_size
        if declared_total > max_expanded_bytes:
            raise SignatureError("Bundle exceeds 192 MiB expanded limit")
        mode = info.external_attr >> 16
        if (stat.S_ISLNK(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode)
                or stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
            raise SignatureError(f"Bundle contains disallowed special file: {info.filename}")
        result[rel] = info
    return result


def extract_verified_bundle(
    bundle_zip: Path,
    dest_dir: Path,
    *,
    max_expanded_bytes: int = MAX_EXPANDED_BYTES,
) -> None:
    if bundle_zip.stat().st_size > MAX_BUNDLE_BYTES:
        raise SignatureError("Bundle exceeds 64 MiB compressed limit")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_root = dest_dir.resolve()
    try:
        os.chmod(dest_root, 0o755)
    except OSError:
        pass
    with zipfile.ZipFile(bundle_zip) as zf:
        actual_total = 0
        for rel, info in validated_bundle_entries(zf, max_expanded_bytes).items():
            target = dest_root.joinpath(*rel.parts)
            # Refuse any symlink along parent chain or target
            cur = dest_root
            for seg in rel.parts[:-1]:
                cur = cur / seg
                if cur.is_symlink():
                    raise SignatureError(f"Refusing symlink directory during extraction: {info.filename}")
                if not cur.exists():
                    cur.mkdir(mode=0o755, exist_ok=True)
                    try:
                        os.chmod(cur, 0o755)
                    except OSError:
                        pass
                elif not cur.is_dir():
                    raise SignatureError(f"Archive path conflicts with non-directory parent: {info.filename}")
            if target.is_symlink():
                raise SignatureError(f"Refusing symlink target during extraction: {info.filename}")
            try:
                target.resolve(strict=False).relative_to(dest_root)
            except ValueError as exc:
                raise SignatureError(f"Archive member escapes destination root: {info.filename}") from exc

            if info.is_dir():
                if target.exists() and not target.is_dir():
                    raise SignatureError(f"Archive directory conflicts with existing file: {info.filename}")
                target.mkdir(mode=0o755, exist_ok=True)
                try:
                    os.chmod(target, 0o755)
                except OSError:
                    pass
                continue

            if target.exists() and target.is_dir():
                raise SignatureError(f"Archive file conflicts with existing directory: {info.filename}")

            file_mode = 0o755 if ((info.external_attr >> 16) & 0o111) else 0o644
            open_flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_TRUNC
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            if hasattr(os, "O_BINARY"):
                open_flags |= getattr(os, "O_BINARY")
            fd = os.open(target, open_flags, 0o644)
            entry_written = 0
            try:
                with os.fdopen(fd, "wb") as out_fh, zf.open(info, "r") as src_fh:
                    while True:
                        read_limit = min(65536, max_expanded_bytes - actual_total + 1)
                        chunk = src_fh.read(read_limit)
                        if not chunk:
                            break
                        entry_written += len(chunk)
                        actual_total += len(chunk)
                        if actual_total > max_expanded_bytes:
                            raise SignatureError("Bundle exceeds 192 MiB expanded limit")
                        out_fh.write(chunk)
                if entry_written != info.file_size:
                    raise SignatureError(f"Archive member size mismatch: {info.filename}")
            except (zipfile.BadZipFile, zlib.error) as exc:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise SignatureError(f"Corrupted or forged archive member: {info.filename}") from exc
            except Exception:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            try:
                os.chmod(target, file_mode)
            except OSError:
                pass
