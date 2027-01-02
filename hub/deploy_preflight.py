"""Preflight checks, path safety, owner discovery, and trust-anchor verification for Plugin Hub."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .manifest import verify_signed_catalog_dir
from .security import SecurityBoundaryError, read_regular_file_bytes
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


def _find_system_tool(
    name: str,
    trusted_paths: tuple[str, ...],
    *,
    which_fn: Callable[[str], str | None] = shutil.which,
) -> str | None:
    if os.name != "nt":
        for candidate in trusted_paths:
            path = Path(candidate)
            if path.is_file() and os.access(path, os.X_OK):
                return candidate
    return which_fn(name)


def find_nginx(*, which_fn: Callable[[str], str | None] = shutil.which) -> str | None:
    return _find_system_tool("nginx", NGINX_BIN_CANDIDATES, which_fn=which_fn)


def find_systemctl(*, which_fn: Callable[[str], str | None] = shutil.which) -> str | None:
    return _find_system_tool("systemctl", SYSTEMCTL_BIN_CANDIDATES, which_fn=which_fn)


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
    embedded_official_key_sha256: str | None = EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
    verify_anchor_permissions_fn: Callable[..., None] = _verify_anchor_permissions,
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
        verify_anchor_permissions_fn(anchor_path, isolated_root=isolated_root)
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
        if not embedded_official_key_sha256:
            raise DeployError(
                "TRUST_SOURCE_REQUIRED",
                "For a self-built catalog use --trust-catalog-key, or supply --trusted-public-key or --public-key-sha256",
            )
        expected_sha256 = embedded_official_key_sha256.lower()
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


def run_preflight(
    root: Path = Path("/"),
    *,
    user_id: str | None = None,
    validate_root_fn: Callable[[Path], tuple[Path, bool]] = _validate_root,
    verify_anchor_permissions_fn: Callable[..., None] = _verify_anchor_permissions,
    find_systemctl_fn: Callable[[], str | None] = find_systemctl,
    find_nginx_fn: Callable[[], str | None] = find_nginx,
    embedded_official_key_sha256: str | None = EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256,
) -> dict[str, Any]:
    """Strictly read-only environment compatibility and trust-anchor check."""
    checks: list[dict[str, Any]] = []
    try:
        resolved_root, isolated_root = validate_root_fn(root)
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
            verify_anchor_permissions_fn(anchor_path, isolated_root=isolated_root)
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
                        if embedded_official_key_sha256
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
            ("systemctl", find_systemctl_fn),
            ("nginx", find_nginx_fn),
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
