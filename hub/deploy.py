"""Idempotent one-click deployment, preflight, trust anchor, repair, and uninstall for Plugin Hub."""

from __future__ import annotations

import argparse
import contextlib
import getpass
import ipaddress
import json
import logging
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path
from typing import Any
from collections.abc import Callable, Iterator

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows local test fallback
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

from shared.plugin_runtime import log_utils
from . import native_entry
from .installer import HubError, HubInstaller, _atomic_write_file_bytes, _mkdir_traversable, _remove_path, _replace_tree_or_file
from .manifest import copy_catalog_index, validate_manifest, verify_signed_catalog_dir
from .registry import RegistryError, atomic_write_json
from .lan_auth import LanAuthManager
from shared.plugin_runtime.security import SecurityBoundaryError, read_regular_file_bytes
from .signing import SignatureError, find_openssl, public_key_der_sha256

USER_ID_RE = re.compile(r"^u?[0-9]{1,20}$")
LIST_FILENAME_RE = re.compile(r"^u([0-9]{1,20})\.list$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
# The signed bootstrap carries the release key's SPKI fingerprint. Source builds leave it empty.
EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256 = (
    Path(__file__).with_name("official-release-key.sha256").read_text(encoding="ascii").strip() or None
)

HUB_BASE_POSIX = "/data/plugin/plugin-hub"
TRUST_ANCHOR_FILENAME = "trusted-repository-public.pem"
TRUST_ANCHOR_PATH = f"{HUB_BASE_POSIX}/{TRUST_ANCHOR_FILENAME}"
TRUSTED_PUBLIC_KEY_POSIX = TRUST_ANCHOR_PATH
SOURCE_PUBLISHER_FILE = "initial-publisher.sha256"
CATALOG_POSIX = f"{HUB_BASE_POSIX}/catalog"
CURRENT_POSIX = f"{HUB_BASE_POSIX}/current"
NGINX_CONF_POSIX = "/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf"
DEPLOY_LOCK_POSIX = "/run/lock/xiaomi-plugin-hub-deploy.lock"

MIN_DISK_FREE_BYTES = 128 * 1024 * 1024
RECOMMENDED_DISK_FREE_BYTES = 256 * 1024 * 1024

SYSTEMCTL_BIN_CANDIDATES: tuple[str, ...] = ("/usr/bin/systemctl", "/bin/systemctl")
NGINX_BIN_CANDIDATES: tuple[str, ...] = (
    "/usr/sbin/nginx",
    "/sbin/nginx",
    "/usr/local/sbin/nginx",
    "/usr/bin/nginx",
)


def _find_system_tool(name: str, trusted_paths: tuple[str, ...]) -> str | None:
    if os.name != "nt":
        for candidate in trusted_paths:
            path = Path(candidate)
            if path.is_file() and os.access(path, os.X_OK):
                return candidate
    return shutil.which(name)


def find_nginx() -> str | None:
    return _find_system_tool("nginx", NGINX_BIN_CANDIDATES)


def find_systemctl() -> str | None:
    return _find_system_tool("systemctl", SYSTEMCTL_BIN_CANDIDATES)


def _nginx_bin() -> str:
    return find_nginx() or "nginx"


def _systemctl_bin() -> str:
    return find_systemctl() or "/usr/bin/systemctl"


class DeployError(RuntimeError):
    """Structured fail-closed deployment error with stable machine code and exit code."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = details or {}


def _normalize_user_id(user_id: str) -> tuple[str, str]:
    raw = (user_id or "").strip()
    if not USER_ID_RE.fullmatch(raw):
        raise DeployError("INVALID_USER_ID", f"Invalid Xiaomi NAS user ID: {user_id!r}")
    uid = raw if raw.startswith("u") else f"u{raw}"
    return uid, uid.lstrip("u")


def detect_owner_user_ids(resolved_root: Path) -> tuple[str | None, list[str]]:
    """Detect already-bound Hub owner ID and /data/plugin/u*.list owner candidates."""
    installed_uid: str | None = None
    for abs_posix, key_path in (
        (f"{HUB_BASE_POSIX}/native-access.json", ("user_id",)),
        (f"{HUB_BASE_POSIX}/native-entry.json", ("info", "user_id")),
    ):
        try:
            target = _safe_target(resolved_root, abs_posix)
        except DeployError:
            target = None
        if target is not None and target.is_file() and not target.is_symlink():
            with contextlib.suppress(OSError, ValueError, TypeError, SecurityBoundaryError, DeployError):
                raw = read_regular_file_bytes(target, max_bytes=256 * 1024)
                obj = json.loads(raw.decode("utf-8"))
                val: Any = obj
                for key in key_path:
                    val = val.get(key) if isinstance(val, dict) else None
                if isinstance(val, str):
                    installed_uid = _normalize_user_id(val)[0]
                    break

    candidates: list[str] = []
    try:
        plugin_dir = _safe_target(resolved_root, "/data/plugin")
    except DeployError:
        plugin_dir = None
    if plugin_dir is not None and plugin_dir.is_dir() and not plugin_dir.is_symlink():
        for entry in sorted(plugin_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_file():
                continue
            match = LIST_FILENAME_RE.fullmatch(entry.name)
            if match:
                candidates.append(f"u{match.group(1)}")
    candidates.sort(key=lambda uid: (int(uid[1:]), uid))
    return installed_uid, candidates


def _validate_root(root: Path) -> tuple[Path, bool]:
    if root.is_symlink():
        raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink target root: {root}")
    if root.exists() and not root.is_dir():
        raise DeployError("INVALID_ROOT", f"Target root is not a directory: {root}")
    resolved_root = root.resolve()
    isolated = resolved_root != Path("/").resolve()
    return resolved_root, isolated


def _safe_target(resolved_root: Path, abs_posix: str) -> Path:
    if not abs_posix.startswith("/"):
        raise DeployError("INVALID_PATH", f"Expected absolute POSIX path, got {abs_posix!r}")
    parts = [p for p in abs_posix.lstrip("/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise DeployError("INVALID_PATH", f"Traversal segment not allowed in {abs_posix!r}")
    cur = resolved_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise DeployError("UNSAFE_SYMLINK", f"Refusing symlink along managed path: {cur}")
    try:
        cur.resolve(strict=False).relative_to(resolved_root)
    except ValueError as exc:
        raise DeployError("PATH_ESCAPE", f"Path escaped managed root: {abs_posix}") from exc
    return cur


def _safe_hub_current_target(resolved_root: Path) -> Path:
    """Resolve /data/plugin/plugin-hub/current allowing only regular dir or internal releases/ symlink."""
    hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
    cur_dir = hub_base / "current"
    if cur_dir.is_symlink():
        releases_dir = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/releases")
        try:
            target = cur_dir.resolve(strict=True)
            target.relative_to(releases_dir)
        except (OSError, ValueError) as exc:
            raise DeployError("UNSAFE_SYMLINK", f"Refusing unsafe symlink for {cur_dir}") from exc
    return cur_dir


def _repair_runtime(resolved_root: Path) -> Path:
    current = _safe_hub_current_target(resolved_root)
    if not current.is_dir():
        raise DeployError("HUB_RUNTIME_MISSING", f"Repair requires an installed runtime directory: {current}")
    return current.resolve(strict=True)


def _verify_anchor_permissions(anchor_path: Path, *, isolated_root: bool) -> None:
    if os.name == "nt":
        return
    try:
        parent_st = os.lstat(anchor_path.parent)
        file_st = os.lstat(anchor_path)
    except OSError as exc:
        raise DeployError("TRUST_ANCHOR_UNREADABLE", f"Cannot stat trust anchor: {exc}") from exc
    if stat.S_ISLNK(file_st.st_mode) or not stat.S_ISREG(file_st.st_mode):
        raise DeployError("UNSAFE_SYMLINK", f"Trust anchor must be a regular file: {anchor_path}")
    if (parent_st.st_mode & 0o022) != 0:
        raise DeployError(
            "UNSAFE_TRUST_ANCHOR_PERMISSIONS",
            f"Trust anchor parent directory {anchor_path.parent} must not be group/world-writable",
        )
    if (file_st.st_mode & 0o022) != 0:
        raise DeployError(
            "UNSAFE_TRUST_ANCHOR_PERMISSIONS",
            f"Trust anchor file {anchor_path} must not be group/world-writable",
        )
    if not isolated_root and os.geteuid() == 0:
        if parent_st.st_uid != 0 or file_st.st_uid != 0:
            raise DeployError(
                "UNSAFE_TRUST_ANCHOR_OWNER",
                f"Trust anchor and {anchor_path.parent} must be owned by root (uid=0)",
            )


@contextlib.contextmanager
def _deploy_lock(resolved_root: Path) -> Iterator[None]:
    lock_path = _safe_target(resolved_root, DEPLOY_LOCK_POSIX)
    _mkdir_traversable(lock_path.parent, 0o755)
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise DeployError("DEPLOY_LOCK_ERROR", f"Unable to open deploy lock file: {exc}", exit_code=2) from exc

    locked = False
    try:
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        elif msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                    os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                locked = True
            except OSError as exc:
                raise DeployError(
                    "DEPLOY_LOCKED",
                    "Another deployment or maintenance operation is currently in progress",
                    exit_code=2,
                ) from exc
        yield
    finally:
        if locked:
            try:
                if fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                elif msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _normalize_sha256_arg(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if not SHA256_HEX_RE.fullmatch(cleaned):
        raise DeployError(
            "INVALID_FINGERPRINT",
            "Expected --public-key-sha256 to be a 64-character lowercase/uppercase SHA-256 hex digest",
        )
    return cleaned


def _read_public_key_bytes(key_path: Path) -> tuple[bytes, str]:
    pem_bytes = read_regular_file_bytes(key_path, max_bytes=64 * 1024)
    # Fingerprint the same bytes that will be verified and pinned.
    with tempfile.TemporaryDirectory(prefix="xmhub-key-") as tmp_dir:
        snapshot = Path(tmp_dir) / "public.pem"
        snapshot.write_bytes(pem_bytes)
        return pem_bytes, public_key_der_sha256(snapshot)


def _load_catalog_public_key_bytes(catalog_dir: Path) -> tuple[bytes, str]:
    try:
        return _read_public_key_bytes(catalog_dir / "repository-public.pem")
    except FileNotFoundError as exc:
        raise DeployError("MISSING_CATALOG_PUBLIC_KEY", "Catalog is missing repository-public.pem") from exc
    except (OSError, SecurityBoundaryError, SignatureError) as exc:
        raise DeployError("INVALID_CATALOG_PUBLIC_KEY", f"Invalid catalog repository-public.pem: {exc}") from exc


def _verify_catalog_with_pem_bytes(catalog_dir: Path, pem_bytes: bytes, fingerprint: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="xmhub-verify-") as tmp_dir:
        tmp_pem = Path(tmp_dir) / "trusted-public.pem"
        tmp_pem.write_bytes(pem_bytes)
        try:
            verified = verify_signed_catalog_dir(catalog_dir, tmp_pem)
            if verified["publicKeySha256"] != fingerprint:
                raise SignatureError("Verified key differs from the selected fingerprint")
            return verified
        except SignatureError as exc:
            raise DeployError("CATALOG_VERIFICATION_FAILED", f"Catalog signature/checksum verification failed: {exc}") from exc


def resolve_and_verify_trust_anchor(
    *,
    resolved_root: Path,
    isolated_root: bool,
    catalog_dir: Path,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    require_existing: bool = False,
    allow_rotation: bool = False,
) -> dict[str, Any]:
    """Verify the signed catalog with the selected key before pinning, reusing, or rotating it."""
    if trust_catalog_key and (trusted_public_key is not None or public_key_sha256 is not None):
        raise DeployError(
            "CONFLICTING_TRUST_OPTIONS",
            "--trust-catalog-key cannot be combined with --trusted-public-key or --public-key-sha256",
        )
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        raise DeployError("INVALID_CATALOG", f"Catalog path is not a regular directory: {catalog_dir}")
    resolved_catalog = catalog_dir.resolve()
    if rotate_trust_anchor and not allow_rotation:
        raise DeployError("ROTATION_NOT_ALLOWED", "Trust anchor rotation is not allowed for this operation")

    anchor_path = _safe_target(resolved_root, TRUST_ANCHOR_PATH)
    anchor_exists = anchor_path.exists()
    if not anchor_exists and (rotate_trust_anchor or require_existing):
        raise DeployError("TRUST_ANCHOR_MISSING", f"No trust anchor is pinned at {anchor_path}")

    source = "explicit"
    expected_sha256 = _normalize_sha256_arg(public_key_sha256)
    provided_pem_bytes: bytes | None = None
    provided_fp: str | None = None
    if trusted_public_key is not None:
        if expected_sha256 is None and trusted_public_key.resolve().is_relative_to(resolved_catalog):
            raise DeployError("TRUST_SOURCE_REQUIRED", "Use a trusted key outside the catalog or an independently obtained fingerprint")
        try:
            provided_pem_bytes, provided_fp = _read_public_key_bytes(trusted_public_key)
        except (OSError, SecurityBoundaryError, SignatureError) as exc:
            raise DeployError("INVALID_TRUSTED_PUBLIC_KEY", f"Invalid trusted public key: {exc}") from exc
        if expected_sha256 is not None and provided_fp != expected_sha256:
            raise DeployError(
                "TRUST_ANCHOR_FINGERPRINT_MISMATCH",
                f"--trusted-public-key fingerprint {provided_fp} does not match --public-key-sha256 {expected_sha256}",
            )
    elif trust_catalog_key:
        provided_pem_bytes, provided_fp = _load_catalog_public_key_bytes(resolved_catalog)
        source = "catalog_key"

    pinned_fp = None
    if anchor_exists:
        _verify_anchor_permissions(anchor_path, isolated_root=isolated_root)
        try:
            pinned_bytes, pinned_fp = _read_public_key_bytes(anchor_path)
        except (OSError, SecurityBoundaryError, SignatureError) as exc:
            raise DeployError(
                "TRUST_ANCHOR_CORRUPTED",
                f"Existing pinned trust anchor is invalid or corrupted: {exc}",
            ) from exc

        if not rotate_trust_anchor:
            candidate_check_fp = provided_fp or expected_sha256
            if candidate_check_fp is not None and candidate_check_fp != pinned_fp:
                raise DeployError(
                    "TRUST_ANCHOR_MISMATCH",
                    f"Existing pinned trust anchor ({pinned_fp}) differs from supplied source ({candidate_check_fp}); pass --rotate-trust-anchor explicitly to rotate",
                )
            verified = _verify_catalog_with_pem_bytes(resolved_catalog, pinned_bytes, pinned_fp)
            return {
                "action": "reused",
                "source": "pinned",
                "anchorPath": str(anchor_path),
                "sha256": pinned_fp,
                "previousSha256": pinned_fp,
                "pemBytes": pinned_bytes,
                "verifiedCatalog": verified,
            }

        if provided_pem_bytes is None and expected_sha256 is None:
            raise DeployError(
                "TRUST_SOURCE_REQUIRED",
                "Rotating the trust anchor requires --trusted-public-key, --public-key-sha256 or --trust-catalog-key",
            )
    elif provided_pem_bytes is None and expected_sha256 is None:
        if not EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256:
            raise DeployError(
                "TRUST_SOURCE_REQUIRED",
                "For a self-built catalog use --trust-catalog-key, or supply --trusted-public-key or --public-key-sha256",
            )
        expected_sha256 = EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256.lower()
        source = "embedded_official"

    if provided_pem_bytes is None:
        provided_pem_bytes, provided_fp = _load_catalog_public_key_bytes(resolved_catalog)
        if provided_fp != expected_sha256:
            if source == "embedded_official":
                message = (
                    "Catalog repository-public.pem does not match the embedded official public key fingerprint. "
                    "For a self-built catalog use --trust-catalog-key, or supply --trusted-public-key or --public-key-sha256."
                )
            else:
                message = f"Catalog repository-public.pem fingerprint {provided_fp} does not match --public-key-sha256 {expected_sha256}"
            raise DeployError("TRUST_ANCHOR_FINGERPRINT_MISMATCH", message)

    assert provided_fp is not None
    verified = _verify_catalog_with_pem_bytes(resolved_catalog, provided_pem_bytes, provided_fp)
    action = "pinned"
    if anchor_exists:
        action = "reused" if provided_fp == pinned_fp else "rotated"
    return {
        "action": action,
        "source": source,
        "anchorPath": str(anchor_path),
        "sha256": provided_fp,
        "previousSha256": pinned_fp,
        "pemBytes": provided_pem_bytes,
        "verifiedCatalog": verified,
    }


def _nearest_existing_dir(target: Path) -> Path:
    cur = target
    while not cur.exists():
        if cur.parent == cur:
            break
        cur = cur.parent
    return cur


def run_preflight(root: Path = Path("/"), *, user_id: str | None = None) -> dict[str, Any]:
    """Strictly read-only environment compatibility and trust-anchor check."""
    checks: list[dict[str, Any]] = []
    try:
        resolved_root, isolated_root = _validate_root(root)
    except DeployError as exc:
        return {
            "ok": False,
            "isolatedRoot": False,
            "root": str(root),
            "summary": {"pass": 0, "warn": 0, "fail": 1, "info": 0},
            "checks": [{"id": "root", "status": "fail", "summary": str(exc)}],
        }

    if user_id is not None:
        try:
            uid, _ = _normalize_user_id(user_id)
            checks.append({"id": "user_id", "status": "pass", "summary": f"Valid user id {uid}"})
        except DeployError as exc:
            checks.append({"id": "user_id", "status": "fail", "summary": str(exc)})

    if isolated_root:
        checks.append(
            {
                "id": "root_privilege",
                "status": "info",
                "summary": f"Isolated root mode ({resolved_root}); host systemd/nginx commands automatically disabled",
            }
        )
    elif hasattr(os, "geteuid"):
        is_root = os.geteuid() == 0
        checks.append(
            {
                "id": "root_privilege",
                "status": "pass" if is_root else "fail",
                "summary": "Running as root (uid=0)" if is_root else f"Must run as root on / (current uid={os.geteuid()})",
            }
        )
    else:
        checks.append(
            {
                "id": "root_privilege",
                "status": "fail",
                "summary": "Live NAS deployment on / requires POSIX root environment",
            }
        )

    py_ver = sys.version_info
    py_str = f"{py_ver.major}.{py_ver.minor}.{py_ver.micro}"
    checks.append(
        {
            "id": "python_version",
            "status": "pass" if (py_ver.major, py_ver.minor) >= (3, 10) else "fail",
            "summary": f"Python {py_str}",
        }
    )

    arch = (platform.machine() or "unknown").lower()
    is_arm64 = arch in ("aarch64", "arm64")
    checks.append(
        {
            "id": "architecture",
            "status": "pass" if is_arm64 else ("info" if isolated_root else "warn"),
            "summary": f"Host architecture: {arch}" + ("" if is_arm64 else " (RP05 NAS target is aarch64)"),
        }
    )

    try:
        openssl_path = find_openssl()
        checks.append({"id": "openssl", "status": "pass", "summary": f"openssl available: {openssl_path}"})
    except SignatureError as exc:
        checks.append({"id": "openssl", "status": "fail", "summary": str(exc)})

    probe_dir = _nearest_existing_dir(resolved_root / "data")
    try:
        usage = shutil.disk_usage(probe_dir)
        free_bytes = int(usage.free)
        if free_bytes >= RECOMMENDED_DISK_FREE_BYTES:
            disk_status = "pass"
        elif free_bytes >= MIN_DISK_FREE_BYTES:
            disk_status = "warn"
        else:
            disk_status = "fail"
        checks.append(
            {
                "id": "disk_space",
                "status": disk_status,
                "freeBytes": free_bytes,
                "summary": f"Free space at {probe_dir}: {free_bytes // (1024 * 1024)} MiB",
            }
        )
    except OSError as exc:
        checks.append({"id": "disk_space", "status": "warn", "summary": f"Unable to query disk usage: {exc}"})

    symlink_issues: list[str] = []
    for p in ("/data/plugin", "/data/plugin/plugin-hub", "/etc/nginx/conf.d/luci", "/etc/systemd/system", "/run/lock"):
        try:
            _safe_target(resolved_root, p)
        except DeployError as exc:
            symlink_issues.append(f"{p}: {exc}")
    if symlink_issues:
        checks.append({"id": "system_paths", "status": "fail", "summary": "; ".join(symlink_issues)})
    else:
        checks.append({"id": "system_paths", "status": "pass", "summary": "Managed target paths contain no symlinks"})

    try:
        anchor_path = _safe_target(resolved_root, TRUST_ANCHOR_PATH)
        if anchor_path.exists():
            _verify_anchor_permissions(anchor_path, isolated_root=isolated_root)
            fp = public_key_der_sha256(anchor_path)
            checks.append(
                {
                    "id": "trust_anchor",
                    "status": "pass",
                    "sha256": fp,
                    "summary": f"Pinned trust anchor verified (sha256={fp[:16]}...)",
                }
            )
        else:
            checks.append(
                {
                    "id": "trust_anchor",
                    "status": "info",
                    "summary": (
                        "First install uses the embedded official public key fingerprint by default"
                        if EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
                        else "First install requires --trust-catalog-key for a self-built catalog, "
                        "or --trusted-public-key or --public-key-sha256"
                    ),
                }
            )
    except (DeployError, SignatureError) as exc:
        checks.append({"id": "trust_anchor", "status": "fail", "summary": str(exc)})

    try:
        hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
        if not hub_base.is_symlink() and hub_base.is_dir():
            stale_backups = sorted(
                p.name for p in hub_base.iterdir() if p.name.startswith(".deploy-backup-")
            )
            if stale_backups:
                checks.append(
                    {
                        "id": "stale_deploy_backup",
                        "status": "warn",
                        "paths": stale_backups,
                        "summary": (
                            "Found deploy backup directory(ies): "
                            f"{', '.join(stale_backups)}; if no deployment is currently running, "
                            "inspect/clean them or run deploy.sh repair to remove stale backups"
                        ),
                    }
                )
    except (DeployError, OSError):
        pass

    if not isolated_root:
        tool_lookups = (
            ("systemctl", find_systemctl),
            ("nginx", find_nginx),
        )
        missing_tools = [name for name, finder in tool_lookups if not finder()]
        checks.append(
            {
                "id": "system_tools",
                "status": "warn" if missing_tools else "pass",
                "summary": (
                    f"Missing host system tools: {', '.join(missing_tools)}"
                    if missing_tools
                    else "systemctl and nginx available"
                ),
            }
        )

    summary = {"pass": 0, "warn": 0, "fail": 0, "info": 0}
    for item in checks:
        st = item["status"]
        summary[st] = summary.get(st, 0) + 1
    return {
        "ok": summary["fail"] == 0,
        "isolatedRoot": isolated_root,
        "root": str(resolved_root),
        "summary": summary,
        "checks": checks,
    }


def _run_sys(cmd: list[str], *, check_label: str) -> None:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise DeployError("SYSTEM_COMMAND_FAILED", f"{check_label} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip()
        raise DeployError("SYSTEM_COMMAND_FAILED", f"{check_label} failed: {detail}")


def _hub_was_active(systemctl: str) -> bool:
    try:
        rc = subprocess.run([systemctl, "is-active", "--quiet", "xiaomi-plugin-hub.service"],
                            check=False, capture_output=True).returncode
    except OSError as exc:
        raise DeployError("SYSTEM_COMMAND_FAILED", f"Cannot query Hub service: {exc}") from exc
    if rc not in (0, 3, 4):  # active / inactive / unknown unit
        raise DeployError("SYSTEM_COMMAND_FAILED", f"Cannot query Hub service (exit {rc})")
    return rc == 0


def _probe_hub_health(resolved_root: Path, *, timeout_sec: float = 5.0) -> None:
    sock_path = _safe_target(resolved_root, native_entry.SOCKET)
    deadline = time.monotonic() + timeout_sec
    last_err = "socket not ready"
    while time.monotonic() < deadline:
        if sock_path.exists():
            conn = native_entry.UnixConnection("localhost", timeout=2, socket_path=str(sock_path))
            try:
                conn.request("GET", "/healthz")
                resp = conn.getresponse()
                resp.read()
                if resp.status == 200:
                    return
                last_err = f"HTTP {resp.status}"
            except OSError as exc:
                last_err = str(exc)
            finally:
                conn.close()
        time.sleep(0.2)
    raise DeployError("HEALTHCHECK_FAILED", f"Hub healthz probe failed after deploy: {last_err}")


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
    publisher = EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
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
        state = HubInstaller._read_state_file(path)
        if "signerFingerprint" not in state:
            state.update(signatureStatus="official" if fingerprint == publisher else "thirdParty",
                         signerFingerprint=fingerprint)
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


def _ensure_hub_installed(resolved_root: Path) -> None:
    cur_dir = _safe_hub_current_target(resolved_root)
    entry_json = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-entry.json")
    if not cur_dir.is_dir() or not entry_json.is_file():
        raise DeployError(
            "HUB_NOT_INSTALLED",
            "Plugin Hub is not installed yet; run 'install' instead of 'upgrade'",
        )


def _run_preflight_or_raise(resolved_root: Path, uid: str) -> dict[str, Any]:
    preflight = run_preflight(resolved_root, user_id=uid)
    if not preflight["ok"]:
        failed_msgs = [f"{c['id']}: {c['summary']}" for c in preflight["checks"] if c["status"] == "fail"]
        raise DeployError(
            "PREFLIGHT_FAILED",
            "Preflight checks failed: " + "; ".join(failed_msgs),
            details={"preflight": preflight},
        )
    return preflight


def _cleanup_stale_deploy_backups(hub_base: Path, *, exclude_name: str | None = None) -> list[str]:
    if hub_base.is_symlink() or not hub_base.is_dir():
        return []
    removed: list[str] = []
    try:
        entries = sorted(hub_base.iterdir(), key=lambda p: p.name)
    except OSError:
        return removed
    for entry in entries:
        if not entry.name.startswith(".deploy-backup-"):
            continue
        if exclude_name is not None and entry.name == exclude_name:
            continue
        try:
            _remove_path(entry)
            removed.append(entry.name)
        except OSError:
            continue
    return removed


def _execute_hub_deploy(
    *,
    action: str,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    require_existing_hub: bool = False,
    initial_password_reader: Callable[[], str] | None = None,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = _validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    if require_existing_hub:
        _ensure_hub_installed(resolved_root)

    preflight = _run_preflight_or_raise(resolved_root, uid)

    anchor_res = resolve_and_verify_trust_anchor(
        resolved_root=resolved_root,
        isolated_root=isolated_root,
        catalog_dir=catalog_dir,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        require_existing=require_existing_hub,
        allow_rotation=True,
    )

    verified_catalog = anchor_res["verifiedCatalog"]
    package_ids = [p["id"] for p in verified_catalog["packages"]]
    planned_actions = [
        f"trust_anchor:{anchor_res['action']}({anchor_res['sha256']})",
        f"verify_catalog:{len(package_ids)}_packages",
        "sync_hub_runtime_and_catalog",
        "write_systemd_units_cron_nginx_icon",
    ]
    if effective_execute_system:
        planned_actions.extend(["systemctl_daemon_reload", "nginx_test", "restart_hub_service", "reload_nginx", "healthcheck"])

    result_base: dict[str, Any] = {
        "ok": True,
        "action": action,
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "trustAnchor": {
            "action": anchor_res["action"],
            "source": anchor_res["source"],
            "path": anchor_res["anchorPath"],
            "sha256": anchor_res["sha256"],
            "previousSha256": anchor_res["previousSha256"],
        },
        "catalog": {
            "packageCount": len(package_ids),
            "packages": package_ids,
        },
        "preflightSummary": preflight["summary"],
        "plannedActions": planned_actions,
    }
    if dry_run:
        return result_base

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=native_entry.hub_log_dir(resolved_root),
        settings_path=native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_deploy_started",
        action=action,
        user_id=uid,
        packages=len(package_ids),
        persist=True,
    )
    with _deploy_lock(resolved_root):
        if require_existing_hub:
            _ensure_hub_installed(resolved_root)
        locked_preflight = _run_preflight_or_raise(resolved_root, uid)
        if catalog_dir.is_symlink() or not catalog_dir.is_dir():
            raise DeployError("INVALID_CATALOG", f"Catalog path is not a regular directory: {catalog_dir}")

        hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
        _mkdir_traversable(hub_base, 0o755)
        if os.name != "nt":
            try:
                os.chmod(hub_base, 0o755)
            except OSError:
                pass
        backup_dir = Path(tempfile.mkdtemp(prefix=".deploy-backup-", dir=hub_base))
        staged_catalog = backup_dir / "staged-catalog"
        tracked_targets: dict[str, Path] = {}
        existed_before: dict[str, bool] = {}
        backup_ready = False
        succeeded = False
        rollback_errors: list[str] = []
        started_system_changes = False
        touched_hub = False
        was_active = False
        systemctl_bin = _systemctl_bin()

        try:
            copy_catalog_index(catalog_dir.resolve(), staged_catalog)
            locked_anchor_res = resolve_and_verify_trust_anchor(
                resolved_root=resolved_root,
                isolated_root=isolated_root,
                catalog_dir=staged_catalog,
                trusted_public_key=trusted_public_key,
                public_key_sha256=public_key_sha256,
                trust_catalog_key=trust_catalog_key,
                rotate_trust_anchor=rotate_trust_anchor,
                require_existing=require_existing_hub,
                allow_rotation=True,
            )
            if (
                locked_anchor_res["previousSha256"] != anchor_res["previousSha256"]
                or locked_anchor_res["sha256"] != anchor_res["sha256"]
            ):
                raise DeployError(
                    "TRUST_ANCHOR_CHANGED",
                    "Pinned trust anchor changed concurrently before lock acquisition; please re-run",
                    exit_code=2,
                )

            locked_catalog = locked_anchor_res["verifiedCatalog"]
            locked_pkg_ids = [p["id"] for p in locked_catalog["packages"]]
            result_base["trustAnchor"] = {
                "action": locked_anchor_res["action"],
                "source": locked_anchor_res["source"],
                "path": locked_anchor_res["anchorPath"],
                "sha256": locked_anchor_res["sha256"],
                "previousSha256": locked_anchor_res["previousSha256"],
            }
            result_base["catalog"] = {
                "packageCount": len(locked_pkg_ids),
                "packages": locked_pkg_ids,
            }
            result_base["preflightSummary"] = locked_preflight["summary"]

            initial_password = None
            if action == "install":
                auth_path = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/security/lan-auth.json")
                result_base["lanPassword"] = "preserved"
                if not LanAuthManager(auth_path).public_status()["customPasswordConfigured"]:
                    if initial_password_reader is None:
                        raise DeployError(
                            "LAN_PASSWORD_REQUIRED",
                            "安装需要设置局域网管理密码。请在交互式终端运行，或用 --lan-password-stdin 从标准输入提供密码。",
                        )
                    initial_password = initial_password_reader()
                    LanAuthManager.validate_new_password(initial_password)

            tracked_targets = {
                "anchor": _safe_target(resolved_root, TRUST_ANCHOR_PATH),
                "catalog": _safe_target(resolved_root, CATALOG_POSIX),
                "current": _safe_hub_current_target(resolved_root),
                "nginx": _safe_target(resolved_root, NGINX_CONF_POSIX),
                "hub_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub.service"),
                "update_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub-update.service"),
                "restore_service": _safe_target(resolved_root, "/etc/systemd/system/xiaomi-plugin-hub-restore.service"),
                "restore_cron": _safe_target(resolved_root, "/etc/cron.d/xiaomi-plugin-hub-restore"),
                "boot_script": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/boot-restore.sh"),
                "pool_hotplug": _safe_target(resolved_root, "/etc/syshotplug/pool/50.xiaomi-plugin-hub"),
                "native_access": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-access.json"),
                "native_entry": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-entry.json"),
                "native_projections": _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-projections.json"),
                "hub_icon": _safe_target(resolved_root, "/data/plugin/www/icon/pluginhub.icon"),
            }
            existed_before = {k: p.exists() or p.is_symlink() for k, p in tracked_targets.items()}
            if effective_execute_system and existed_before["hub_service"]:
                was_active = _hub_was_active(systemctl_bin)
            for k, target in tracked_targets.items():
                if existed_before[k]:
                    _replace_tree_or_file(target, backup_dir / k, snapshot=True)
            backup_ready = True

            if tracked_targets["current"].resolve() != native_entry.SOURCE.resolve():
                _remove_path(tracked_targets["current"])
            _sync_clean_catalog_dir(staged_catalog, tracked_targets["catalog"])
            native_entry.install(uid, resolved_root, tracked_targets["catalog"])
            if locked_anchor_res["action"] == "rotated":
                _record_legacy_plugin_signers(resolved_root, _list_valid_managed_plugin_ids(resolved_root),
                                              locked_anchor_res["previousSha256"])
            _atomic_write_file_bytes(tracked_targets["anchor"], locked_anchor_res["pemBytes"], mode=0o644)
            if initial_password is not None:
                if effective_execute_system and existed_before["hub_service"]:
                    started_system_changes = touched_hub = True
                    _run_sys(
                        [systemctl_bin, "stop", "xiaomi-plugin-hub.service"],
                        check_label="stop hub before setting LAN password",
                    )
                # A running Hub may have changed the credential while the owner was typing.
                # Take the rollback copy only after that process has stopped.
                auth = LanAuthManager(auth_path)
                if not auth.public_status()["customPasswordConfigured"]:
                    existed_before["lan_auth"] = auth_path.exists()
                    if existed_before["lan_auth"]:
                        _replace_tree_or_file(auth_path, backup_dir / "lan_auth", snapshot=True)
                    tracked_targets["lan_auth"] = auth_path
                    auth.reset_password(initial_password)
                    result_base["lanPassword"] = "configured"
            if _post_install_hook is not None:
                _post_install_hook(resolved_root)

            if effective_execute_system:
                started_system_changes = True
                _run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
                _run_sys([_nginx_bin(), "-t"], check_label="nginx -t")
                _run_sys([systemctl_bin, "enable", "xiaomi-plugin-hub-restore.service"], check_label="enable restore service")
                _run_sys([systemctl_bin, "enable", "xiaomi-plugin-hub.service"], check_label="enable hub service")
                touched_hub = True
                _run_sys([systemctl_bin, "restart", "xiaomi-plugin-hub.service"], check_label="restart hub service")
                _run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")
                _probe_hub_health(resolved_root)
            # A rollback to the old runtime can still need its credential until this point.
            (hub_base / "admin-token").unlink(missing_ok=True)
            succeeded = True
        except Exception as exc:
            if backup_ready:
                def recover_command(cmd: list[str]) -> bool:
                    try:
                        _run_sys(cmd, check_label="rollback " + " ".join(cmd[1:]))
                    except DeployError as command_error:
                        rollback_errors.append(str(command_error))
                        return False
                    return True

                if touched_hub or (started_system_changes and not existed_before["hub_service"]):
                    action_args = ["stop"] if existed_before["hub_service"] else ["disable", "--now"]
                    if not recover_command([systemctl_bin, *action_args, "xiaomi-plugin-hub.service"]):
                        raise DeployError(
                            "ROLLBACK_INCOMPLETE", "Unable to stop Hub before restoring its runtime; backup retained",
                            details={"backupPath": str(backup_dir), "rollbackErrors": rollback_errors},
                        ) from exc
                if started_system_changes and not existed_before["restore_service"]:
                    recover_command([systemctl_bin, "disable", "xiaomi-plugin-hub-restore.service"])
                hub_restored = True
                for k, target in tracked_targets.items():
                    try:
                        if existed_before[k]:
                            _replace_tree_or_file(backup_dir / k, target, snapshot=True)
                        else:
                            _remove_path(target)
                    except Exception as restore_error:
                        if k not in {"nginx", "hub_icon", "restore_service", "restore_cron", "boot_script", "pool_hotplug"}:
                            hub_restored = False
                        rollback_errors.append(f"{k}: {restore_error}")
                if started_system_changes:
                    unit_reloaded = recover_command([systemctl_bin, "daemon-reload"])
                    if recover_command([_nginx_bin(), "-t"]):
                        recover_command([systemctl_bin, "reload", "nginx"])
                    if touched_hub and was_active and hub_restored and unit_reloaded:
                        recover_command([systemctl_bin, "restart", "xiaomi-plugin-hub.service"])
                if rollback_errors:
                    log_utils.log_event(
                        deploy_logger,
                        logging.ERROR,
                        "hub_deploy_rollback_incomplete",
                        action=action,
                        error=str(exc),
                        rollback_error_count=len(rollback_errors),
                        persist=True,
                    )
                    raise DeployError(
                        "ROLLBACK_INCOMPLETE", f"{action} failed: {exc}. Backup retained at {backup_dir}",
                        details={"backupPath": str(backup_dir), "rollbackErrors": rollback_errors},
                    ) from exc
                log_utils.log_event(
                    deploy_logger,
                    logging.ERROR,
                    "hub_deploy_failed_rolled_back",
                    action=action,
                    error_code=getattr(exc, "code", None),
                    exc_type=type(exc).__name__,
                    error=str(exc),
                    persist=True,
                )
                if isinstance(exc, DeployError):
                    raise
                raise DeployError("DEPLOY_FAILED", f"{action} failed and was rolled back: {exc}") from exc
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_deploy_failed",
                action=action,
                error_code=getattr(exc, "code", None),
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            if isinstance(exc, DeployError):
                raise
            raise DeployError("DEPLOY_FAILED", f"{action} failed before applying changes: {exc}") from exc
        finally:
            if not rollback_errors:
                _remove_path(backup_dir)
            if succeeded:
                cleaned_backups = _cleanup_stale_deploy_backups(hub_base, exclude_name=backup_dir.name)
                if cleaned_backups:
                    result_base["cleanedStaleBackups"] = cleaned_backups

    lan_auth_raw = result_base.get("lanPassword")
    lan_auth_state = (
        "configured"
        if lan_auth_raw == "configured"
        else ("preserved" if lan_auth_raw == "preserved" else None)
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_deploy_succeeded",
        action=action,
        user_id=uid,
        anchor_action=result_base.get("trustAnchor", {}).get("action"),
        lan_auth_state=lan_auth_state,
        persist=True,
    )
    return result_base


def deploy_install(
    *,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    initial_password_reader: Callable[[], str] | None = None,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    return _execute_hub_deploy(
        action="install",
        user_id=user_id,
        catalog_dir=catalog_dir,
        root=root,
        execute_system=execute_system,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        dry_run=dry_run,
        require_existing_hub=False,
        initial_password_reader=initial_password_reader,
        _post_install_hook=_post_install_hook,
    )


def deploy_upgrade(
    *,
    user_id: str,
    catalog_dir: Path,
    root: Path = Path("/"),
    execute_system: bool = True,
    trusted_public_key: Path | None = None,
    public_key_sha256: str | None = None,
    trust_catalog_key: bool = False,
    rotate_trust_anchor: bool = False,
    dry_run: bool = False,
    _post_install_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    return _execute_hub_deploy(
        action="upgrade",
        user_id=user_id,
        catalog_dir=catalog_dir,
        root=root,
        execute_system=execute_system,
        trusted_public_key=trusted_public_key,
        public_key_sha256=public_key_sha256,
        trust_catalog_key=trust_catalog_key,
        rotate_trust_anchor=rotate_trust_anchor,
        dry_run=dry_run,
        require_existing_hub=True,
        _post_install_hook=_post_install_hook,
    )


def deploy_repair(
    *,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Repair current installed Hub & managed plugins without upgrading or rotating trust anchor."""
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = _validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    _run_preflight_or_raise(resolved_root, uid)

    installed_catalog = _safe_target(resolved_root, CATALOG_POSIX)
    anchor_res = resolve_and_verify_trust_anchor(
        resolved_root=resolved_root,
        isolated_root=isolated_root,
        catalog_dir=installed_catalog,
        rotate_trust_anchor=False,
        require_existing=True,
        allow_rotation=False,
    )
    anchor_path = Path(anchor_res["anchorPath"])
    managed_ids = _list_valid_managed_plugin_ids(resolved_root, uid)

    planned_actions = [
        f"verify_installed_catalog_against_anchor({anchor_res['sha256']})",
        "rematerialize_hub_runtime_and_boot_restore",
        f"restore_managed_plugins({len(managed_ids)})",
    ]
    if effective_execute_system:
        planned_actions.extend(["systemctl_daemon_reload", "nginx_test", "restart_hub_service", "reload_nginx", "healthcheck"])

    result: dict[str, Any] = {
        "ok": True,
        "action": "repair",
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "trustAnchorSha256": anchor_res["sha256"],
        "managedPlugins": managed_ids,
        "plannedActions": planned_actions,
    }
    if dry_run:
        _repair_runtime(resolved_root)
        return result

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=native_entry.hub_log_dir(resolved_root),
        settings_path=native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_repair_started",
        user_id=uid,
        plugins=len(managed_ids),
        persist=True,
    )
    with _deploy_lock(resolved_root):
        _run_preflight_or_raise(resolved_root, uid)
        installed_catalog = _safe_target(resolved_root, CATALOG_POSIX)
        locked_anchor_res = resolve_and_verify_trust_anchor(
            resolved_root=resolved_root,
            isolated_root=isolated_root,
            catalog_dir=installed_catalog,
            rotate_trust_anchor=False,
            require_existing=True,
            allow_rotation=False,
        )
        if locked_anchor_res["sha256"] != anchor_res["sha256"]:
            raise DeployError(
                "TRUST_ANCHOR_CHANGED",
                "Pinned trust anchor changed concurrently before lock acquisition; please re-run",
                exit_code=2,
            )
        anchor_path = Path(locked_anchor_res["anchorPath"])
        managed_ids = _list_valid_managed_plugin_ids(resolved_root, uid)
        result["managedPlugins"] = managed_ids
        installed_runtime = _repair_runtime(resolved_root)
        native_entry.install(uid, resolved_root, installed_catalog, source_root=installed_runtime)
        installer = HubInstaller(
            catalog_dir=installed_catalog,
            public_key=anchor_path,
            user_id=uid,
            root=resolved_root,
            execute_system=effective_execute_system,
            logger=deploy_logger,
        )
        restore_res = installer.restore_managed()
        result["restore"] = restore_res
        if not restore_res.get("ok"):
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_repair_failed",
                failed_count=len(restore_res.get("failed") or []),
                persist=True,
            )
            raise DeployError(
                "REPAIR_RESTORE_FAILED",
                f"Repair failed while restoring managed plugins: {restore_res.get('failed')}",
                details={"repair": result},
            )
        if effective_execute_system:
            systemctl_bin = _systemctl_bin()
            _run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
            _run_sys([_nginx_bin(), "-t"], check_label="nginx -t")
            _run_sys([systemctl_bin, "restart", "xiaomi-plugin-hub.service"], check_label="restart hub service")
            _run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")
            _probe_hub_health(resolved_root)

        cleaned_backups = _cleanup_stale_deploy_backups(_safe_target(resolved_root, HUB_BASE_POSIX))
        if cleaned_backups:
            result["cleanedStaleBackups"] = cleaned_backups

    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_repair_succeeded",
        user_id=uid,
        restored_count=len(restore_res.get("restored") or []),
        persist=True,
    )
    return result


def deploy_uninstall(
    *,
    user_id: str,
    root: Path = Path("/"),
    execute_system: bool = True,
    clean_security: bool = False,
    remove_trust_anchor: bool = False,
    uninstall_plugins: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Controlled withdrawal of Hub entry while preserving user data, configs, and trust anchor by default."""
    uid, _ = _normalize_user_id(user_id)
    resolved_root, isolated_root = _validate_root(root)
    effective_execute_system = False if isolated_root else bool(execute_system)

    managed_ids = _list_valid_managed_plugin_ids(resolved_root, uid)
    preserved = ["/nas/pool0 (all user data)", "Docker containers/volumes/networks", "official Xiaomi apps"]
    if not clean_security:
        preserved.append("Hub security state & session signing key")
    if not remove_trust_anchor:
        preserved.append(TRUST_ANCHOR_PATH)
    if not uninstall_plugins:
        preserved.append("installed managed plugins & configs")
    else:
        preserved.append("uninstalled plugins' persistent configs & state")

    result: dict[str, Any] = {
        "ok": True,
        "action": "uninstall",
        "dryRun": bool(dry_run),
        "userId": uid,
        "root": str(resolved_root),
        "isolatedRoot": isolated_root,
        "executeSystem": effective_execute_system,
        "managedPlugins": managed_ids,
        "willUninstallPlugins": managed_ids if uninstall_plugins else [],
        "willCleanSecurity": bool(clean_security),
        "willRemoveTrustAnchor": bool(remove_trust_anchor),
        "preservedResources": preserved,
    }
    def check_withdrawal(packages: list[str]) -> bool:
        try:
            return native_entry.plan_withdrawal(
                resolved_root, clean_security=clean_security, remove_trust_anchor=remove_trust_anchor,
                removing=tuple(packages) if uninstall_plugins else (),
            ).remove_restore
        except (RuntimeError, OSError) as exc:
            raise DeployError("UNINSTALL_FAILED", str(exc)) from exc

    if dry_run:
        check_withdrawal(managed_ids)
        return result

    deploy_logger = log_utils.configure_service_logger(
        "hub-deploy",
        root=resolved_root,
        default_log_dir=native_entry.hub_log_dir(resolved_root),
        settings_path=native_entry.hub_log_settings_path(resolved_root),
    )
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_uninstall_started",
        user_id=uid,
        uninstall_plugins=bool(uninstall_plugins),
        clean_security=bool(clean_security),
        remove_trust_anchor=bool(remove_trust_anchor),
        persist=True,
    )
    with _deploy_lock(resolved_root):
        managed_ids = _list_valid_managed_plugin_ids(resolved_root, uid)
        result["managedPlugins"] = managed_ids
        result["willUninstallPlugins"] = managed_ids if uninstall_plugins else []
        withdraw_restore = check_withdrawal(managed_ids)
        uninstalled: list[str] = []
        if uninstall_plugins and managed_ids:
            installer = HubInstaller(
                catalog_dir=_safe_target(resolved_root, CATALOG_POSIX),
                public_key=_safe_target(resolved_root, TRUST_ANCHOR_PATH),
                user_id=uid,
                root=resolved_root,
                execute_system=effective_execute_system,
                logger=deploy_logger,
            )
            for pkg_id in managed_ids:
                installer.uninstall(pkg_id, clean_mode="none")
                uninstalled.append(pkg_id)
        result["uninstalledPlugins"] = uninstalled
        systemctl_bin = _systemctl_bin()

        if effective_execute_system:
            actions = {"xiaomi-plugin-hub.service": ["disable", "--now"], "xiaomi-plugin-hub-update.service": ["stop"]}
            if withdraw_restore:
                actions["xiaomi-plugin-hub-restore.service"] = ["disable", "--now"]
            for unit, args in actions.items():
                if _safe_target(resolved_root, f"/etc/systemd/system/{unit}").is_file():
                    _run_sys([systemctl_bin, *args, unit], check_label=f"stop {unit}")

        # Finish this process's pending writes before withdraw removes Hub logs.
        # If withdraw fails, leave the handler available to record that failure.
        persistent_handlers = [h for h in deploy_logger.handlers
                               if isinstance(h, log_utils.SafePersistentRotatingHandler)]
        for handler in persistent_handlers:
            handler.flush()
        try:
            native_entry.withdraw(
                resolved_root,
                clean_security=clean_security,
                remove_trust_anchor=remove_trust_anchor,
            )
        except RuntimeError as exc:
            log_utils.log_event(
                deploy_logger,
                logging.ERROR,
                "hub_uninstall_failed",
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            raise DeployError("UNINSTALL_FAILED", str(exc)) from exc

        # The standard logging shutdown hook must not recreate withdrawn files.
        for handler in persistent_handlers:
            deploy_logger.removeHandler(handler)
            handler.close()

        if effective_execute_system:
            _run_sys([systemctl_bin, "daemon-reload"], check_label="systemctl daemon-reload")
            _run_sys([_nginx_bin(), "-t"], check_label="nginx -t")
            _run_sys([systemctl_bin, "reload", "nginx"], check_label="reload nginx")

    # Emit completion to journald only so we do not recreate hub-deploy.log after withdraw() removed it.
    log_utils.log_event(
        deploy_logger,
        logging.INFO,
        "hub_uninstall_succeeded",
        user_id=uid,
        uninstalled_count=len(uninstalled),
        persist=False,
    )
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hub.deploy",
        description="Xiaomi NAS Plugin Hub one-click deploy, preflight, trust-anchor, repair & uninstall tool",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser, *, allow_dry_run: bool = True) -> None:
        p.add_argument("--root", type=Path, default=Path("/"), help="Filesystem root for isolated testing")
        p.add_argument("--no-system", action="store_true", help="Skip systemctl/nginx/health commands")
        p.add_argument("--json", action="store_true", help="Emit stable machine-readable JSON output")
        if allow_dry_run:
            p.add_argument("--dry-run", action="store_true", help="Validate and preview plan without making changes")

    pre_p = sub.add_parser("preflight", help="Read-only environment & trust-anchor compatibility checks")
    pre_p.add_argument("--user-id", default=None, help="Optional NAS user ID to validate")
    add_common(pre_p, allow_dry_run=False)

    for cmd_name, cmd_help in (
        ("install", "Verify signed catalog, pin trust anchor, and install Hub"),
        ("upgrade", "Verify new signed catalog against pinned trust anchor and upgrade Hub"),
    ):
        cp = sub.add_parser(cmd_name, help=cmd_help)
        cp.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
        cp.add_argument("--catalog", type=Path, default=None, help="Signed catalog directory path (defaults to ./catalog beside deploy.sh)")
        cp.add_argument("--trusted-public-key", type=Path, default=None, help="Out-of-band trusted PEM public key")
        cp.add_argument("--public-key-sha256", default=None, help="Out-of-band trusted DER public key SHA-256 hex digest")
        cp.add_argument("--trust-catalog-key", action="store_true", help="Explicitly trust repository-public.pem from your self-built catalog")
        cp.add_argument("--rotate-trust-anchor", action="store_true", help="Explicitly rotate pinned trust anchor")
        if cmd_name == "install":
            cp.add_argument(
                "--lan-password-stdin", action="store_true",
                help="Read the initial LAN password from one line of stdin for unattended setup",
            )
        add_common(cp)

    rep_p = sub.add_parser("repair", help="Verify installed catalog against pinned anchor and repair Hub/plugins")
    rep_p.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
    add_common(rep_p)

    un_p = sub.add_parser("uninstall", help="Withdraw Hub native entry cleanly while preserving user data")
    un_p.add_argument("--user-id", default=None, help="NAS owner user ID (e.g. u10001; auto-detected if omitted)")
    un_p.add_argument("--clean-security", action="store_true", help="Also clear Hub security state & session signing key")
    un_p.add_argument("--remove-trust-anchor", action="store_true", help="Explicitly remove pinned trust anchor PEM")
    un_p.add_argument(
        "--uninstall-plugins",
        action="store_true",
        help="Also uninstall managed plugins safely (clean_mode=none, preserves configs & /nas/pool0)",
    )
    add_common(un_p)

    return parser


def _resolve_cli_user_id(
    root: Path,
    explicit_user_id: str | None,
    *,
    interactive: bool,
    as_json: bool,
) -> str:
    if explicit_user_id is not None:
        return _normalize_user_id(explicit_user_id)[0]
    resolved_root, _ = _validate_root(root)
    installed_uid, candidates = detect_owner_user_ids(resolved_root)
    if installed_uid is not None:
        if not as_json:
            print(f"已自动沿用已绑定机主账号：{installed_uid}", flush=True)
        return installed_uid
    if len(candidates) == 1:
        if not as_json:
            print(f"已自动识别机主账号：{candidates[0]}", flush=True)
        return candidates[0]
    if len(candidates) > 1:
        if not interactive:
            raise DeployError(
                "AMBIGUOUS_USER_ID",
                f"检测到多个 NAS 账号（{', '.join(candidates)}），请通过 --user-id 指定机主账号。",
                details={"candidates": candidates},
            )
        print("检测到多个 NAS 用户登记文件，请选择机主账号：", flush=True)
        for idx, uid in enumerate(candidates, start=1):
            pool_hint = "（存在数据池目录）" if (resolved_root / "nas" / "pool0" / uid / "data").is_dir() else ""
            print(f"  [{idx}] {uid}{pool_hint}", flush=True)
        while True:
            sys.stdout.write(f"请输入序号 [1-{len(candidates)}]（默认 1）：")
            sys.stdout.flush()
            try:
                raw = sys.stdin.readline()
            except KeyboardInterrupt as exc:
                raise DeployError("USER_ID_CANCELLED", "已取消操作。") from exc
            if raw == "":
                raise DeployError("USER_ID_CANCELLED", "未能读取账号选择，已取消操作。")
            choice = raw.strip() or "1"
            if choice.isdigit():
                num = int(choice)
                if 1 <= num <= len(candidates):
                    return candidates[num - 1]
            if USER_ID_RE.fullmatch(choice):
                norm = _normalize_user_id(choice)[0]
                if norm in candidates:
                    return norm
            print("输入无效，请输入列表中的序号或完整账号 ID。", file=sys.stderr, flush=True)

    if not interactive:
        raise DeployError(
            "USER_ID_REQUIRED",
            "未能自动探测到机主账号（未找到 /data/plugin/u*.list），请通过 --user-id 指定。",
        )
    print("未在 /data/plugin/ 下找到 u*.list 登记文件。", flush=True)
    while True:
        sys.stdout.write("请输入机主账号 ID（例如 u10001）：")
        sys.stdout.flush()
        try:
            raw = sys.stdin.readline()
        except KeyboardInterrupt as exc:
            raise DeployError("USER_ID_CANCELLED", "已取消操作。") from exc
        if raw == "":
            raise DeployError("USER_ID_CANCELLED", "未能读取机主账号，已取消操作。")
        try:
            return _normalize_user_id(raw)[0]
        except DeployError as exc:
            print(f"{exc}", file=sys.stderr, flush=True)


def _resolve_cli_catalog(explicit_catalog: Path | None) -> Path:
    if explicit_catalog is not None:
        return explicit_catalog
    default_catalog = native_entry.SOURCE / "catalog"
    manifest = default_catalog / "catalog.json"
    if (
        not default_catalog.is_symlink()
        and default_catalog.is_dir()
        and not manifest.is_symlink()
        and manifest.is_file()
    ):
        return default_catalog
    raise DeployError(
        "CATALOG_REQUIRED",
        "未指定 --catalog，且部署目录下未找到默认的 catalog/ 目录。",
    )


def _finish_getpass_line() -> None:
    # Match unix_getpass's prompt destination even when stderr goes to a log.
    if os.name == "posix":
        with contextlib.suppress(OSError), open("/dev/tty", "r+b", buffering=0) as tty:
            if tty.isatty():
                tty.write(b"\n")
                return
    with contextlib.suppress(OSError):
        print(file=sys.stderr, flush=True)


def _read_install_password(*, from_stdin: bool, max_attempts: int = 5) -> str:
    def utf8_password(value: str | bytes) -> str:
        if isinstance(value, bytes):
            return value.decode("utf-8")
        # getpass can fall back to sys.stdin, whose default is surrogateescape.
        value.encode("utf-8")
        return value

    attempts = max(1, int(max_attempts))
    redirected = from_stdin and not sys.stdin.isatty()
    try:
        if redirected:
            line = getattr(sys.stdin, "buffer", sys.stdin).readline()
            return utf8_password(line).rstrip("\r\n")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            for attempt in range(1, attempts + 1):
                remaining = attempts - attempt
                password = utf8_password(getpass.getpass("设置局域网管理密码（至少 12 个字符，输入不回显）："))
                try:
                    LanAuthManager.validate_new_password(password)
                except SecurityBoundaryError:
                    if remaining > 0:
                        print(
                            f"密码长度不足 12 个字符，请重新输入（还可重试 {remaining} 次）。",
                            file=sys.stderr,
                        )
                        continue
                    raise DeployError(
                        "WEAK_PASSWORD",
                        "连续多次输入的管理密码少于 12 个字符，已取消安装。",
                    )
                confirm = utf8_password(getpass.getpass("再次输入局域网管理密码："))
                if password != confirm:
                    if remaining > 0:
                        print(
                            f"两次输入的管理密码不一致，请重新输入（还可重试 {remaining} 次）。",
                            file=sys.stderr,
                        )
                        continue
                    raise DeployError(
                        "PASSWORD_MISMATCH",
                        "连续多次输入的管理密码不一致，已取消安装。",
                    )
                return password
    except UnicodeError as exc:
        if not redirected and isinstance(exc, UnicodeDecodeError):
            # getpass restores echo but skips its final newline if reading fails.
            _finish_getpass_line()
        raise DeployError(
            "LAN_PASSWORD_REQUIRED",
            "管理密码不是有效的 UTF-8，本次未保存密码。请将 SSH 客户端或密码输入文件切换为 UTF-8 后重试。",
        ) from exc
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning) as exc:
        raise DeployError("PASSWORD_INPUT_CANCELLED", "未能从终端安全读取管理密码，已取消安装。") from exc
    raise DeployError("PASSWORD_INPUT_CANCELLED", "未能从终端安全读取管理密码，已取消安装。")


def _detect_lan_ipv4_addresses() -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()
    ip_bin = next((p for p in ("/usr/sbin/ip", "/sbin/ip", shutil.which("ip")) if p and Path(p).is_file()), None)
    if ip_bin:
        res = subprocess.run([ip_bin, "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    iface = parts[1].rstrip(":")
                    if iface == "docker0" or iface.startswith(("veth", "br-")):
                        continue
                    ip_str = parts[3].split("/", 1)[0]
                    with contextlib.suppress(ValueError):
                        addr = ipaddress.ip_address(ip_str)
                        if not addr.is_loopback and not addr.is_link_local and ip_str not in seen:
                            seen.add(ip_str)
                            ips.append(ip_str)
    if not ips:
        for target in ("223.5.5.5", "1.1.1.1"):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.connect((target, 80))
                candidate = sock.getsockname()[0]
                addr = ipaddress.ip_address(candidate)
                if not addr.is_loopback and not addr.is_link_local and candidate not in seen:
                    seen.add(candidate)
                    ips.append(candidate)
                    break
            except OSError:
                continue
            finally:
                if sock is not None:
                    with contextlib.suppress(OSError):
                        sock.close()
    return ips


def _read_lan_cert_fingerprint(root_str: str | None) -> str | None:
    if not root_str:
        return None
    cert_path = Path(root_str) / HUB_BASE_POSIX.lstrip("/") / "tls" / "lan-cert.pem"
    if cert_path.is_symlink() or not cert_path.is_file():
        return None
    try:
        openssl = find_openssl()
    except SignatureError:
        return None
    res = subprocess.run(
        [openssl, "x509", "-in", str(cert_path), "-noout", "-fingerprint", "-sha256"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    line = (res.stdout or "").strip()
    return line.split("=", 1)[1].strip() if "=" in line else (line or None)


def _print_human(result: dict[str, Any]) -> None:
    if "checks" in result:
        print(f"Preflight ok={result['ok']} root={result['root']}")
        for item in result["checks"]:
            print(f"  [{item['status'].upper()}] {item['id']}: {item['summary']}")
        return
    print(f"[{result.get('action', 'deploy')}] ok={result.get('ok')} dryRun={result.get('dryRun', False)}")
    if "trustAnchor" in result:
        ta = result["trustAnchor"]
        print(f"  trustAnchor={ta.get('action')} sha256={ta.get('sha256')} source={ta.get('source')}")
    if "catalog" in result:
        print(f"  packages={result['catalog'].get('packageCount')}")
    if "lanPassword" in result:
        print("  局域网管理密码已设置。" if result["lanPassword"] == "configured" else "  已保留现有局域网管理密码。")
    if result.get("ok") and not result.get("dryRun") and result.get("action") in ("install", "upgrade", "repair"):
        lan_ips = [] if result.get("isolatedRoot") else _detect_lan_ipv4_addresses()
        if lan_ips:
            for ip_addr in lan_ips:
                print(f"  局域网管理面板：https://{ip_addr}:18443")
        else:
            print("  局域网管理面板：https://<NAS内网IP>:18443")
        cert_fp = _read_lan_cert_fingerprint(result.get("root"))
        if cert_fp:
            print(f"  本机 HTTPS 证书 SHA-256 指纹：{cert_fp}")
        print("  也可在小米智能存储客户端（登录机主账号）点击「社区插件市场」进入。")


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "preflight":
            result = run_preflight(args.root, user_id=args.user_id)
            exit_code = 0 if result["ok"] else 1
        elif args.command == "install":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
            )
            catalog_dir = _resolve_cli_catalog(args.catalog)
            password_reader = None
            if args.lan_password_stdin or sys.stdin.isatty():
                password_reader = lambda: _read_install_password(from_stdin=args.lan_password_stdin)
            result = deploy_install(
                user_id=user_id,
                catalog_dir=catalog_dir,
                root=args.root,
                execute_system=not args.no_system,
                trusted_public_key=args.trusted_public_key,
                public_key_sha256=args.public_key_sha256,
                trust_catalog_key=args.trust_catalog_key,
                rotate_trust_anchor=bool(args.rotate_trust_anchor),
                dry_run=bool(args.dry_run),
                initial_password_reader=password_reader,
            )
            exit_code = 0
        elif args.command == "upgrade":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
            )
            catalog_dir = _resolve_cli_catalog(args.catalog)
            result = deploy_upgrade(
                user_id=user_id,
                catalog_dir=catalog_dir,
                root=args.root,
                execute_system=not args.no_system,
                trusted_public_key=args.trusted_public_key,
                public_key_sha256=args.public_key_sha256,
                trust_catalog_key=args.trust_catalog_key,
                rotate_trust_anchor=bool(args.rotate_trust_anchor),
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
        elif args.command == "repair":
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
            )
            result = deploy_repair(
                user_id=user_id,
                root=args.root,
                execute_system=not args.no_system,
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
        else:
            user_id = _resolve_cli_user_id(
                args.root,
                args.user_id,
                interactive=sys.stdin.isatty() and not as_json,
                as_json=as_json,
            )
            result = deploy_uninstall(
                user_id=user_id,
                root=args.root,
                execute_system=not args.no_system,
                clean_security=bool(args.clean_security),
                remove_trust_anchor=bool(args.remove_trust_anchor),
                uninstall_plugins=bool(args.uninstall_plugins),
                dry_run=bool(args.dry_run),
            )
            exit_code = 0
    except DeployError as exc:
        if args.command != "preflight" and not bool(getattr(args, "dry_run", False)):
            try:
                err_logger = log_utils.configure_service_logger(
                    "hub-deploy",
                    root=args.root,
                    default_log_dir=native_entry.hub_log_dir(args.root),
                    settings_path=native_entry.hub_log_settings_path(args.root),
                )
                log_utils.log_event(
                    err_logger,
                    logging.ERROR,
                    "hub_deploy_cli_failed",
                    command=args.command,
                    error_code=exc.code,
                    error=str(exc),
                )
            except Exception:
                pass
        err_payload: dict[str, Any] = {"ok": False, "errorCode": exc.code, "error": str(exc)}
        if exc.details:
            err_payload["details"] = exc.details
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"ERROR [{exc.code}]: {exc}", file=sys.stderr)
        return exc.exit_code
    except (HubError, RegistryError, SignatureError, SecurityBoundaryError, OSError, ValueError, RuntimeError) as exc:
        if args.command != "preflight" and not bool(getattr(args, "dry_run", False)):
            try:
                err_logger = log_utils.configure_service_logger(
                    "hub-deploy",
                    root=args.root,
                    default_log_dir=native_entry.hub_log_dir(args.root),
                    settings_path=native_entry.hub_log_settings_path(args.root),
                )
                log_utils.log_event(
                    err_logger,
                    logging.ERROR,
                    "hub_deploy_cli_failed",
                    command=args.command,
                    exc_type=type(exc).__name__,
                    error=str(exc),
                )
            except Exception:
                pass
        err_payload = {"ok": False, "errorCode": "DEPLOY_ERROR", "error": str(exc)}
        if as_json:
            print(json.dumps(err_payload, ensure_ascii=False))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        _print_human(result)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
