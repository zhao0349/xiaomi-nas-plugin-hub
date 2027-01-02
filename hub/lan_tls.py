"""Standalone LAN TLS certificate and SSLContext helpers for Xiaomi NAS Plugin Hub."""

from __future__ import annotations

import ipaddress
import os
import re
import secrets
import socket
import ssl
import stat
import subprocess
from pathlib import Path

from .security import SecurityBoundaryError
from .signing import find_openssl

_SAFE_DNS_LABEL_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def collect_lan_tls_san_entries(extra_sans: list[str] | None = None) -> tuple[list[str], list[str]]:
    """Collect safe DNS and IP SAN entries for the self-signed LAN HTTPS certificate."""
    dns_names: list[str] = ["localhost", "xiaomi-nas.local"]
    ip_addrs: list[str] = ["127.0.0.1", "::1"]

    def _add_dns(val: str) -> None:
        cleaned = val.strip().rstrip(".")
        if cleaned and len(cleaned) <= 253 and _SAFE_DNS_LABEL_RE.match(cleaned) and cleaned not in dns_names:
            dns_names.append(cleaned)

    def _add_ip(val: str) -> None:
        cleaned = val.strip()
        if not cleaned:
            return
        try:
            parsed = ipaddress.ip_address(cleaned)
        except ValueError:
            return
        text = str(parsed)
        if text not in ip_addrs:
            ip_addrs.append(text)

    try:
        hostname = socket.gethostname()
        if hostname:
            _add_dns(hostname)
            if "." not in hostname:
                _add_dns(f"{hostname}.local")
    except OSError:
        pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            local_ip = probe.getsockname()[0]
            _add_ip(local_ip)
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            addr = info[4][0] if info and len(info) > 4 and info[4] else ""
            if isinstance(addr, str):
                _add_ip(addr.split("%", 1)[0])
    except OSError:
        pass

    for entry in extra_sans or []:
        raw = str(entry or "").strip()
        if not raw:
            continue
        if raw.upper().startswith("IP:"):
            _add_ip(raw[3:])
        elif raw.upper().startswith("DNS:"):
            _add_dns(raw[4:])
        else:
            try:
                ipaddress.ip_address(raw)
                _add_ip(raw)
            except ValueError:
                _add_dns(raw)

    return dns_names, ip_addrs


def _assert_not_symlink_or_parent_symlink(path: Path) -> None:
    if path.is_symlink():
        raise SecurityBoundaryError("TLS_SYMLINK_FORBIDDEN", f"Refusing symlink TLS file: {path}")
    parent = path.parent
    if parent.is_symlink():
        raise SecurityBoundaryError("TLS_SYMLINK_FORBIDDEN", f"Refusing symlink TLS directory: {parent}")


def create_lan_ssl_context(cert_path: Path, key_path: Path) -> ssl.SSLContext:
    """Create a hardened TLS 1.2+ server SSLContext for the LAN HTTPS listener."""
    _assert_not_symlink_or_parent_symlink(cert_path)
    _assert_not_symlink_or_parent_symlink(key_path)
    if not cert_path.is_file() or not key_path.is_file():
        raise RuntimeError(f"LAN TLS certificate or key missing: {cert_path} / {key_path}")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    if hasattr(ssl, "OP_NO_COMPRESSION"):
        ctx.options |= ssl.OP_NO_COMPRESSION
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    return ctx


def ensure_lan_tls_certificate(
    cert_path: Path,
    key_path: Path,
    *,
    extra_sans: list[str] | None = None,
    managed_key: bool = False,
) -> tuple[Path, Path]:
    """Ensure a persistent ECDSA P-256 LAN TLS cert/key pair exists without overwriting custom certs.

    Uses a temporary OpenSSL config file inside ``cert_path.parent`` (never ``/tmp``) so SAN
    generation works identically on both OpenSSL < 1.1.1 and OpenSSL 1.1.1+/3.x.
    """
    cert_path = Path(cert_path)
    key_path = Path(key_path)
    _assert_not_symlink_or_parent_symlink(cert_path)
    _assert_not_symlink_or_parent_symlink(key_path)

    cert_exists = cert_path.exists()
    key_exists = key_path.exists()
    if cert_exists and key_exists:
        if managed_key and os.name == "posix" and key_path.is_file():
            mode = stat.S_IMODE(key_path.stat().st_mode)
            if mode & 0o077:
                key_path.chmod(mode & 0o700)
        create_lan_ssl_context(cert_path, key_path)
        return cert_path, key_path
    if cert_exists != key_exists:
        raise RuntimeError(
            f"Incomplete LAN TLS configuration: both cert ({cert_path}) and key ({key_path}) must exist together"
        )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cert_path.parent, 0o700)
        os.chmod(key_path.parent, 0o700)
    except OSError:
        pass

    openssl_bin = find_openssl()
    dns_names, ip_addrs = collect_lan_tls_san_entries(extra_sans=extra_sans)
    san_lines = [f"DNS.{idx} = {name}" for idx, name in enumerate(dns_names, start=1)]
    san_lines.extend(f"IP.{idx} = {addr}" for idx, addr in enumerate(ip_addrs, start=1))

    nonce = secrets.token_hex(8)
    tmp_cfg = cert_path.parent / f".lan-tls-{nonce}.cnf"
    tmp_key = key_path.parent / f".lan-key-{nonce}.pem"
    tmp_cert = cert_path.parent / f".lan-cert-{nonce}.pem"
    cfg_lines = [
        "[req]",
        "distinguished_name = req_distinguished_name",
        "x509_extensions = v3_req",
        "prompt = no",
        "",
        "[req_distinguished_name]",
        "CN = xiaomi-nas-plugin-hub",
        "",
        "[v3_req]",
        "basicConstraints = CA:FALSE",
        "keyUsage = critical, digitalSignature, keyEncipherment",
        "extendedKeyUsage = serverAuth",
        "subjectAltName = @alt_names",
        "",
        "[alt_names]",
        *san_lines,
        "",
    ]
    cfg_text = "\n".join(cfg_lines)
    old_umask = os.umask(0o077)
    try:
        tmp_cfg.write_text(cfg_text, encoding="utf-8")
        res_key = subprocess.run(
            [openssl_bin, "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", str(tmp_key)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_key.returncode != 0:
            raise RuntimeError(f"Failed to generate LAN TLS ECDSA key: {(res_key.stderr or '').strip()}")
        try:
            os.chmod(tmp_key, 0o600)
        except OSError:
            pass
        res_cert = subprocess.run(
            [
                openssl_bin,
                "req",
                "-new",
                "-x509",
                "-sha256",
                "-days",
                "3650",
                "-key",
                str(tmp_key),
                "-out",
                str(tmp_cert),
                "-config",
                str(tmp_cfg),
                "-extensions",
                "v3_req",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if res_cert.returncode != 0:
            raise RuntimeError(f"Failed to generate LAN TLS certificate: {(res_cert.stderr or '').strip()}")
        try:
            os.chmod(tmp_cert, 0o644)
        except OSError:
            pass
        create_lan_ssl_context(tmp_cert, tmp_key)
        os.replace(tmp_key, key_path)
        os.replace(tmp_cert, cert_path)
    except Exception:
        for leftover in (tmp_key, tmp_cert):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
        raise
    finally:
        os.umask(old_umask)
        try:
            if tmp_cfg.exists():
                tmp_cfg.unlink()
        except OSError:
            pass

    return cert_path, key_path
