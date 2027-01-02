"""Declarative bundle-v1 installer and boot recovery manager."""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import platform
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any
from collections.abc import Callable, Mapping

from shared.plugin_runtime import log_utils
from .docker_mount_guard import check_and_correct_docker_mount
from .manifest import (
    CATEGORY_LABELS,
    PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_IDS,
    SEMVER_RE,
    compare_semver,
    load_verified_catalog,
    resolve_manifest_lifecycle,
    resolve_manifest_logging,
    validate_manifest,
)
from .native_entry import (
    TRUSTED_PUBLIC_KEY_FILE,
    build_plugin_projection_descriptor,
    hub_log_dir,
    hub_log_settings_path,
    plugin_projection_key,
    plugin_socket_path,
    socket_bridge_enabled,
)
from .version import HUB_VERSION
from .registry import RegistryCoordinator, RegistryError, atomic_write_json, is_official_system_app
from shared.plugin_runtime.security import SecurityBoundaryError, read_regular_file_bytes
from .signing import (
    SignatureError,
    extract_verified_bundle,
    public_key_der_sha256,
    require_p256_public_key,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


USER_ID_RE = re.compile(r"^u?[0-9A-Za-z_-]+$")
HUB_STORE_UNIT_NAME = "xiaomi-plugin-hub.service"
HUB_RESTORE_UNIT_NAME = "xiaomi-plugin-hub-restore.service"


def _inject_plugin_log_dir_env(
    plugin_id: str,
    svc_content: str,
    *,
    manifest: dict[str, Any] | None = None,
    signature_status: str | None = None,
) -> str:
    """Pass host-owned log paths only when rendering managed units with persistent logging."""
    log_cfg = resolve_manifest_logging(manifest, plugin_id=plugin_id, signature_status=signature_status)
    if not log_cfg["persistent"] or "[Service]\n" not in svc_content:
        return svc_content
    paths = {"XMHUB_LOG_DIR": hub_log_dir(), "XMHUB_LOG_SETTINGS_FILE": hub_log_settings_path()}
    additions = "".join(f"Environment={name}={path}\n" for name, path in paths.items()
                        if f"{name}=" not in svc_content)
    return svc_content.replace("[Service]\n", "[Service]\n" + additions, 1)
UNINSTALLED_OFFICIAL_STATUSES = frozenset(
    {"not_installed", "uninstalled", "uninstall", "uninstall_offline", "removed", "available"}
)
FALSY_REGISTRY_FLAGS = frozenset({"false", "0", "no", "off", "uninstalled", "not_installed"})


def _is_registry_flag_false(value: Any) -> bool:
    if value is False or value == 0:
        return True
    if isinstance(value, str):
        return value.strip().lower() in FALSY_REGISTRY_FLAGS
    return False


def _is_official_app_installed(record: dict[str, Any]) -> bool:
    if "install" in record and _is_registry_flag_false(record.get("install")):
        return False
    raw_status = str(record.get("status") or "").strip().lower()
    if raw_status in UNINSTALLED_OFFICIAL_STATUSES:
        return False
    return True


HUB_BOOT_CRON_FILENAME = "xiaomi-plugin-hub-restore"
HUB_BOOT_CRON_TARGET = f"/etc/cron.d/{HUB_BOOT_CRON_FILENAME}"
HUB_BOOT_SCRIPT_TARGET = "/data/plugin/plugin-hub/boot-restore.sh"
HUB_POOL_HOTPLUG_FILENAME = "50.xiaomi-plugin-hub"
HUB_POOL_HOTPLUG_TARGET = f"/etc/syshotplug/pool/{HUB_POOL_HOTPLUG_FILENAME}"
BRIDGE_NAT_STATE_TARGET = "/data/plugin/xiaomi-docker-bridge-nat.json"
IPTABLES_BIN = "/usr/sbin/iptables"
NGINX_BIN_CANDIDATES: tuple[str, ...] = (
    "/usr/sbin/nginx",
    "/sbin/nginx",
    "/usr/local/sbin/nginx",
    "/usr/bin/nginx",
)


def _resolve_nginx_bin() -> str:
    if os.name != "nt":
        for candidate in NGINX_BIN_CANDIDATES:
            path = Path(candidate)
            if path.is_file() and os.access(path, os.X_OK):
                return candidate
    return shutil.which("nginx") or "nginx"
STALE_TMP_MIN_AGE_SEC = 3600
HUB_PACKAGE_DIR = Path(__file__).resolve().parent
HUB_RESTORE_TEMPLATE_PATH = (
    HUB_PACKAGE_DIR.parent / "adapters" / "hub-restore" / HUB_RESTORE_UNIT_NAME
)
HUB_BOOT_CRON_TEMPLATE_PATH = (
    HUB_PACKAGE_DIR.parent / "adapters" / "hub-restore" / "xiaomi-plugin-hub-restore.cron"
)
HUB_BOOT_SCRIPT_TEMPLATE_PATH = (
    HUB_PACKAGE_DIR.parent / "adapters" / "hub-restore" / "boot-restore.sh"
)
HUB_POOL_HOTPLUG_TEMPLATE_PATH = (
    HUB_PACKAGE_DIR.parent / "adapters" / "hub-restore" / HUB_POOL_HOTPLUG_FILENAME
)
DEFAULT_HUB_BOOT_CRON_TEMPLATE = """SHELL=/bin/sh
HOME=/
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
@reboot root /data/plugin/plugin-hub/boot-restore.sh
*/2 * * * * root test -f /run/xiaomi-plugin-hub-pool-restored && /usr/bin/systemctl is-active --quiet xiaomi-plugin-hub-restore.service || /data/plugin/plugin-hub/boot-restore.sh --probe
"""
DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE = """#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

[ "${ACTION:-}" = "mounted" ] || exit 0
[ -x /data/plugin/plugin-hub/boot-restore.sh ] || exit 0

if command -v setsid >/dev/null 2>&1; then
  setsid /data/plugin/plugin-hub/boot-restore.sh --pool-mounted >/dev/null 2>&1 </dev/null &
else
  /data/plugin/plugin-hub/boot-restore.sh --pool-mounted >/dev/null 2>&1 </dev/null &
fi
exit 0
"""
DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE = r"""#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

MODE=boot
case "${1:-}" in
  --probe)
    MODE=probe
    ;;
  --pool-mounted)
    MODE=pool-mounted
    ;;
esac

LOCK_DIR=/run/lock/xiaomi-plugin-hub-boot-restore.lock
PID_FILE="$LOCK_DIR/pid"
POOL_RESTORED_MARKER=/run/xiaomi-plugin-hub-pool-restored
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=systemctl

log_msg() {
  if command -v logger >/dev/null 2>&1; then
    logger -t xiaomi-plugin-hub-restore -- "$1" 2>/dev/null || printf 'xiaomi-plugin-hub-restore: %s\n' "$1" >&2
  else
    printf 'xiaomi-plugin-hub-restore: %s\n' "$1" >&2
  fi
  if [ -d /data/plugin/plugin-hub ] && [ ! -L /data/plugin ] && [ ! -L /data/plugin/plugin-hub ]; then
    LOG_DIR=/data/plugin/plugin-hub/logs
    LOG_FILE="$LOG_DIR/boot-restore.log"
    LOG_BAK="$LOG_DIR/boot-restore.log.1"
    if [ ! -L "$LOG_DIR" ]; then
      if [ ! -d "$LOG_DIR" ]; then
        mkdir -p "$LOG_DIR" 2>/dev/null || true
      fi
      if [ -d "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
        chmod 700 "$LOG_DIR" 2>/dev/null || true
        if [ -f "$LOG_FILE" ] && [ ! -L "$LOG_FILE" ]; then
          LOG_BYTES=$(wc -c < "$LOG_FILE" 2>/dev/null | tr -dc '0-9')
          if [ -n "$LOG_BYTES" ] && [ "$LOG_BYTES" -gt 262144 ] 2>/dev/null; then
            if [ ! -L "$LOG_BAK" ]; then
              mv -f "$LOG_FILE" "$LOG_BAK" 2>/dev/null || true
              chmod 600 "$LOG_BAK" 2>/dev/null || true
            fi
          fi
        fi
        if [ ! -L "$LOG_FILE" ]; then
          LOG_TS=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || printf '1970-01-01T00:00:00Z')
          (umask 077 && printf '%s [INFO] [boot-restore] %s\n' "$LOG_TS" "$1" >> "$LOG_FILE" 2>/dev/null) || true
          chmod 600 "$LOG_FILE" 2>/dev/null || true
        fi
      fi
    fi
  fi
}

is_pool_mounted() {
  if command -v mountpoint >/dev/null 2>&1; then
    mountpoint -q /nas/pool0 2>/dev/null
    return $?
  fi
  awk '$5 == "/nas/pool0" {mounted=1} END {exit !mounted}' /proc/self/mountinfo 2>/dev/null
}

acquire_lock_once() {
  if mkdir "$LOCK_DIR" 2>/dev/null; then
    return 0
  fi
  if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
      return 1
    fi
  fi
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  mkdir "$LOCK_DIR" 2>/dev/null
}

mkdir -p /run/lock 2>/dev/null || true
lock_acquired=0
if acquire_lock_once; then
  lock_acquired=1
elif [ "$MODE" = "pool-mounted" ]; then
  lock_wait=0
  while [ "$lock_wait" -lt 30 ]; do
    sleep 2
    lock_wait=$((lock_wait + 2))
    if acquire_lock_once; then
      lock_acquired=1
      break
    fi
  done
fi

if [ "$lock_acquired" -ne 1 ]; then
  log_msg "boot-restore already running or lock unavailable; skipping ($MODE)"
  exit 0
fi

cleanup_lock() {
  rm -rf "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup_lock EXIT INT TERM HUP
printf '%s\n' "$$" > "$PID_FILE" 2>/dev/null || true

if [ "$MODE" = "probe" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null; then
  if [ -f "$POOL_RESTORED_MARKER" ] || ! is_pool_mounted; then
    exit 0
  fi
fi

if [ "$MODE" = "pool-mounted" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null && [ -f "$POOL_RESTORED_MARKER" ]; then
  log_msg "pool-mounted restore already completed; skipping"
  exit 0
fi

log_msg "boot-restore started (mode=$MODE); waiting for system readiness"

# 1. Bounded wait for /data/plugin/plugin-hub/current and multi-user.target
max_ready_wait=120
if [ "$MODE" = "probe" ]; then
  max_ready_wait=20
fi
waited=0
while [ "$waited" -lt "$max_ready_wait" ]; do
  if [ -d /data/plugin/plugin-hub/current ] && "$SYSTEMCTL" is-active --quiet multi-user.target 2>/dev/null; then
    break
  fi
  sleep 2
  waited=$((waited + 2))
done

if [ ! -d /data/plugin/plugin-hub/current ]; then
  log_msg "plugin-hub current runtime directory not present after bounded wait; aborting"
  exit 1
fi

# 2. Bounded wait for /nas/pool0 mountpoint (mode-specific; non-fatal so hub market still boots)
pool_ready=0
max_pool_wait=60
if [ "$MODE" = "pool-mounted" ]; then
  max_pool_wait=10
elif [ "$MODE" = "probe" ]; then
  max_pool_wait=0
fi
pool_wait=0
while :; do
  if is_pool_mounted; then
    pool_ready=1
    break
  fi
  if [ "$pool_wait" -ge "$max_pool_wait" ]; then
    break
  fi
  sleep 2
  pool_wait=$((pool_wait + 2))
done

# 3. Bounded wait for nginx.service and (if installed) docker.service
max_svc_wait=60
if [ "$MODE" = "probe" ]; then
  max_svc_wait=15
fi
svc_wait=0
has_docker_unit=0
if "$SYSTEMCTL" cat docker.service >/dev/null 2>&1; then
  has_docker_unit=1
fi
while [ "$svc_wait" -lt "$max_svc_wait" ]; do
  nginx_ok=0
  docker_ok=1
  if "$SYSTEMCTL" is-active --quiet nginx.service 2>/dev/null; then
    nginx_ok=1
  fi
  if [ "$has_docker_unit" -eq 1 ]; then
    if ! "$SYSTEMCTL" is-active --quiet docker.service 2>/dev/null; then
      docker_ok=0
    fi
  fi
  if [ "$nginx_ok" -eq 1 ] && [ "$docker_ok" -eq 1 ]; then
    break
  fi
  sleep 2
  svc_wait=$((svc_wait + 2))
done

# 4. Reload systemd after /etc overlay mount and run restore unit
if ! "$SYSTEMCTL" daemon-reload 2>/dev/null; then
  log_msg "systemctl daemon-reload failed"
  exit 1
fi

restore_action=start
if [ "$pool_ready" -eq 1 ] && [ ! -f "$POOL_RESTORED_MARKER" ] && "$SYSTEMCTL" is-active --quiet xiaomi-plugin-hub-restore.service 2>/dev/null; then
  restore_action=restart
fi

if ! "$SYSTEMCTL" "$restore_action" xiaomi-plugin-hub-restore.service 2>/dev/null; then
  log_msg "systemctl $restore_action xiaomi-plugin-hub-restore.service failed"
  exit 1
fi

if [ "$pool_ready" -eq 1 ]; then
  printf '%s\n' "$$" > "$POOL_RESTORED_MARKER" 2>/dev/null || true
fi

log_msg "boot-restore completed successfully (mode=$MODE action=$restore_action)"
exit 0
"""
_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
DEFAULT_HUB_RESTORE_TEMPLATE = """[Unit]
Description=Xiaomi NAS Plugin Hub Managed Boot Restore
RequiresMountsFor=/data
After=local-fs.target network-online.target
Before=nginx.service
ConditionPathExists=/data/plugin/plugin-hub/current

[Service]
Type=oneshot
RemainAfterExit=yes
WorkingDirectory=/data/plugin/plugin-hub/current
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/python3 -m hub.cli --user-id __NAS_USER_ID__ restore

[Install]
WantedBy=multi-user.target
"""


class HubError(RuntimeError):
    """Raised when a hub install, uninstall, or restore operation fails."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


DEFAULT_DOCKER_BIN = "/data/docker/docker"


def _mkdir_traversable(dir_path: Path, mode: int = 0o755) -> None:
    missing: list[Path] = []
    curr = dir_path
    while not curr.exists() and not curr.is_symlink():
        missing.append(curr)
        if curr.parent == curr:
            break
        curr = curr.parent
    for new_dir in reversed(missing):
        new_dir.mkdir(mode=mode, exist_ok=True)
        try:
            os.chmod(new_dir, mode)
        except OSError:
            pass


def validate_rfc1918_ipv4_cidr(raw_cidr: Any) -> str | None:
    """Validate and canonicalize an RFC1918 IPv4 subnet CIDR (prefix /8../30)."""
    if not isinstance(raw_cidr, str):
        return None
    cleaned = raw_cidr.strip()
    if not cleaned or "/" not in cleaned or any(ch.isspace() for ch in cleaned):
        return None
    try:
        net = ipaddress.IPv4Network(cleaned, strict=False)
    except ValueError:
        return None
    if net.prefixlen < 8 or net.prefixlen > 30:
        return None
    if not any(net.subnet_of(priv) for priv in _RFC1918_NETWORKS):
        return None
    return str(net)


def _atomic_write_file_bytes(path: Path, payload: bytes, *, mode: int = 0o644) -> None:
    """Atomically write a regular file via a same-directory temp file without altering parent perms."""
    if path.is_symlink():
        raise HubError(f"Refusing symlink target path: {path}")
    _mkdir_traversable(path.parent, 0o755)
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    tmp_path: Path | None = None
    fd: int | None = None
    try:
        for _ in range(16):
            candidate = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(str(candidate), flags, mode)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError(f"Failed to create unique temp file for {path}")
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(f"Short write while writing {tmp_path}")
            written += n
        os.fsync(fd)
        try:
            os.fchmod(fd, mode)
        except (AttributeError, OSError):
            pass
        os.close(fd)
        fd = None
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, path)
        tmp_path = None
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _copy_owned_snapshot(src: Path, dst: Path) -> None:
    """Copy rollback data on a root-run POSIX installer, including link ownership."""
    source = src.lstat()
    if stat.S_ISDIR(source.st_mode):
        dst.mkdir(mode=0o700)
        for child in src.iterdir():
            _copy_owned_snapshot(child, dst / child.name)
    elif stat.S_ISLNK(source.st_mode):
        dst.symlink_to(os.readlink(src))
    elif stat.S_ISREG(source.st_mode):
        dst.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(src, dst, follow_symlinks=False)
    else:
        raise HubError(f"Unsupported special file in rollback snapshot: {src}")
    target = dst.lstat()
    if (source.st_uid, source.st_gid) != (target.st_uid, target.st_gid):
        os.chown(dst, source.st_uid, source.st_gid, follow_symlinks=False)
    # chown can clear set-ID bits and capabilities; restore mode and xattrs last.
    shutil.copystat(src, dst, follow_symlinks=False)


def _copy_tree_or_file(src: Path, dst: Path, *, snapshot: bool) -> None:
    if snapshot and os.name == "posix" and os.geteuid() == 0:
        _copy_owned_snapshot(src, dst)
        return
    if src.is_symlink():
        dst.symlink_to(os.readlink(src), target_is_directory=src.is_dir())
        return
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            ignore=None if snapshot else shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        if snapshot:
            return  # copytree preserves directory modes and timestamps.
        for sub_dir in (dst, *(p for p in dst.rglob("*") if p.is_dir() and not p.is_symlink())):
            try:
                os.chmod(sub_dir, 0o755)
            except OSError:
                pass
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _replace_tree_or_file(src: Path, dst: Path, *, snapshot: bool = False) -> None:
    _mkdir_traversable(dst.parent, 0o755)
    # Finish the copy on the destination filesystem before touching the live path.
    stage = Path(tempfile.mkdtemp(prefix=".hub-copy-", dir=dst.parent))
    new, old = stage / "new", stage / "previous"
    retain_old = False
    try:
        _copy_tree_or_file(src, new, snapshot=snapshot)
        if (dst.exists() or dst.is_symlink()) and (
            (new.is_dir() and not new.is_symlink()) or (dst.is_dir() and not dst.is_symlink())
        ):
            os.replace(dst, old)  # A non-empty directory cannot be replaced in one rename.
            retain_old = True
        try:
            os.replace(new, dst)
        except OSError:
            if retain_old:
                try:
                    os.replace(old, dst)
                except OSError as exc:
                    raise HubError(f"Could not restore {dst}; previous copy retained at {old}") from exc
                retain_old = False
            raise
        retain_old = False
    finally:
        _remove_path(new if retain_old else stage)


def _remove_path(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def _link_or_copy_dir(target_dir: Path, link_path: Path) -> None:
    _mkdir_traversable(link_path.parent, 0o755)
    tmp_link = link_path.parent / f".{link_path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    try:
        tmp_link.symlink_to(target_dir, target_is_directory=True)
    except OSError:
        _remove_path(link_path)
        shutil.copytree(
            target_dir,
            link_path,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        for item in (link_path, *(p for p in link_path.rglob("*"))):
            if item.is_symlink():
                continue
            try:
                if item.is_dir():
                    os.chmod(item, 0o755)
                elif item.is_file():
                    cur_mode = stat.S_IMODE(item.stat().st_mode)
                    os.chmod(item, 0o755 if (cur_mode & 0o111) else 0o644)
            except OSError:
                pass
        return
    try:
        os.replace(tmp_link, link_path)
    except OSError:
        try:
            _remove_path(link_path)
            os.replace(tmp_link, link_path)
        except Exception:
            tmp_link.unlink(missing_ok=True)
            raise


def _is_same_dir(path_a: Path, path_b: Path) -> bool:
    if not path_a.exists() or not path_b.exists():
        return False
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return path_a.resolve() == path_b.resolve()


VALID_CLEAN_MODES = ("none", "config", "all")


class HubInstaller:
    """Manages bundle-v1 installation, uninstallation, and boot recovery."""

    def __init__(
        self,
        catalog_dir: Path,
        public_key: Path,
        user_id: str,
        root: Path = Path("/"),
        execute_system: bool = True,
        docker_bin: str | None = None,
        engine_container_checker: Callable[[str], tuple[bool, str]] | None = None,
        container_storage_inspector: Callable[[str], dict[str, Any] | None] | None = None,
        logger: logging.Logger | None = None,
        on_plugin_lifecycle: Callable[[str, str], None] | None = None,
    ) -> None:
        if not USER_ID_RE.fullmatch(user_id):
            raise HubError(f"Invalid Xiaomi user ID: {user_id!r}")
        self.catalog_dir = catalog_dir.resolve()
        self.public_key = public_key.resolve()
        self._key_fingerprints: dict[Path, tuple[tuple[int, int, int], str | None]] = {}
        self.user_id = user_id if user_id.startswith("u") else f"u{user_id}"
        self.uid_num = self.user_id.lstrip("u")
        self.root = root.resolve()
        self.execute_system = execute_system
        self.docker_bin = docker_bin
        self._engine_container_checker = engine_container_checker
        self._container_storage_inspector = container_storage_inspector
        self.on_plugin_lifecycle = on_plugin_lifecycle
        self.logger = (
            logger
            if logger is not None
            else log_utils.configure_service_logger(
                "hub",
                root=self.root,
                default_log_dir=hub_log_dir(self.root),
                settings_path=hub_log_settings_path(self.root),
            )
        )

        self.hub_root = self._host("/data/plugin/plugin-hub")
        _mkdir_traversable(self.hub_root, 0o755)
        self.state_dir = self.hub_root / "state"
        self.retained_dir = self.hub_root / "retained-data"
        self.security_state_dir = self.hub_root / "security"
        self.ui_cache_dir = self.hub_root / "ui-cache"
        self.native_projections_file = self.hub_root / "native-projections.json"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.retained_dir.mkdir(parents=True, exist_ok=True)
        self.security_state_dir.mkdir(parents=True, exist_ok=True)
        self.ui_cache_dir.mkdir(parents=True, exist_ok=True)
        for priv_dir in (self.state_dir, self.retained_dir, self.security_state_dir, self.ui_cache_dir):
            try:
                os.chmod(priv_dir, 0o700)
            except OSError:
                pass

        self.registry = RegistryCoordinator(
            registry_path=self._host(f"/data/plugin/{self.user_id}.list"),
            lock_path=self._host("/run/lock/minas-plugin-restore.lock"),
        )

    @property
    def community_only(self) -> bool:
        native_access = self._host("/data/plugin/plugin-hub/native-access.json")
        return not native_access.is_symlink() and native_access.is_file()


    def _host(self, abs_posix: str) -> Path:
        if not abs_posix.startswith("/"):
            raise HubError(f"Expected absolute POSIX path: {abs_posix}")
        return self.root / abs_posix.lstrip("/")

    def _verify_managed_parent(self, target: Path) -> None:
        try:
            parts = target.parent.relative_to(self.root).parts
        except ValueError as exc:
            raise HubError("Managed target parent escaped install root") from exc
        current = self.root
        for part in parts:
            current = current / part
            if current.is_symlink():
                raise HubError(f"Refusing symlink in managed target parent: {current}")

    def _manifest_for_plugin(self, plugin_id: str) -> dict[str, Any] | None:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return None
        for path in (self.state_dir / f"{plugin_id}.json", self.retained_dir / f"{plugin_id}.json"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                data = self._read_state_file(path)
            except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                continue
            manifest = data.get("manifest")
            if isinstance(manifest, dict) and manifest.get("id") == plugin_id:
                return manifest
        return None

    def _resolve_clean_targets(
        self,
        plugin_id: str,
        clean_mode: str,
        *,
        manifest: dict[str, Any] | None = None,
    ) -> list[str]:
        if not isinstance(clean_mode, str) or clean_mode not in VALID_CLEAN_MODES:
            raise HubError(f"Invalid cleanMode: {clean_mode!r}")
        if clean_mode == "none":
            return []
        eff_manifest = manifest if manifest is not None else self._manifest_for_plugin(plugin_id)
        lc = resolve_manifest_lifecycle(eff_manifest, plugin_id=plugin_id)
        targets = list(lc["cleanTargets"]["config"])
        if clean_mode == "all":
            targets.extend(lc["cleanTargets"]["all"])
        return targets

    def _is_external_plugin(self, plugin_id: str, *, manifest: dict[str, Any] | None = None) -> bool:
        eff_manifest = manifest if manifest is not None else self._manifest_for_plugin(plugin_id)
        return resolve_manifest_lifecycle(eff_manifest, plugin_id=plugin_id)["watermarkResetScope"] == "all"

    @staticmethod
    def _path_has_content(host_path: Path) -> bool:
        if any(p.is_symlink() for p in (host_path, *host_path.parents)):
            return False
        try:
            st = host_path.lstat()
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
        if stat.S_ISREG(st.st_mode):
            return True
        if not stat.S_ISDIR(st.st_mode):
            return False
        for cur_root, dirnames, filenames in os.walk(host_path, followlinks=False):
            for fname in filenames:
                fpath = Path(cur_root) / fname
                try:
                    if not fpath.is_symlink():
                        return True
                except OSError:
                    continue
            dirnames[:] = [d for d in dirnames if not (Path(cur_root) / d).is_symlink()]
        return False

    def _watermark_reset_clean_mode(self, plugin_id: str, *, manifest: dict[str, Any] | None = None) -> str:
        eff_manifest = manifest if manifest is not None else self._manifest_for_plugin(plugin_id)
        lc = resolve_manifest_lifecycle(eff_manifest, plugin_id=plugin_id)
        if lc["watermarkResetScope"] == "config":
            return "config"
        if any(self._path_has_content(self._host(p)) for p in lc["cleanTargets"]["all"]):
            return "all"
        return "config"

    def _has_watermark_scoped_content(self, plugin_id: str, *, manifest: dict[str, Any] | None = None) -> bool:
        eff_manifest = manifest if manifest is not None else self._manifest_for_plugin(plugin_id)
        scope_mode = resolve_manifest_lifecycle(eff_manifest, plugin_id=plugin_id)["watermarkResetScope"]
        return any(
            self._path_has_content(self._host(posix_p))
            for posix_p in self._resolve_clean_targets(plugin_id, scope_mode, manifest=eff_manifest)
        )

    def _read_retained_record(self, package_id: str) -> dict[str, Any] | None:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            return None
        path = self.retained_dir / f"{package_id}.json"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            parsed = self._read_state_file(path)
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
            return None
        if parsed.get("id") != package_id:
            return None
        raw_uid = str(parsed.get("userId") or "").strip()
        if raw_uid:
            norm_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
            if norm_uid != self.user_id:
                return None
        highest = parsed.get("highestVersion")
        if highest is not None and (not isinstance(highest, str) or not SEMVER_RE.fullmatch(highest)):
            return None
        dv = parsed.get("dataVersion")
        if dv is not None and (type(dv) is not int or dv < 1):
            return None
        return parsed

    def _load_retained_records(self) -> dict[str, dict[str, Any]]:
        records: dict[str, dict[str, Any]] = {}
        if self.retained_dir.is_symlink() or not self.retained_dir.is_dir():
            return records
        for rec_file in sorted(self.retained_dir.glob("*.json")):
            rec = self._read_retained_record(rec_file.stem)
            if rec is not None:
                records[rec_file.stem] = rec
        return records

    def _remove_retained_files(self, package_id: str) -> None:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            return
        for ext in (".json", ".png"):
            target = self.retained_dir / f"{package_id}{ext}"
            if target.is_symlink() or target.is_file():
                try:
                    target.unlink()
                except OSError:
                    pass

    def _write_retained_record(
        self,
        package_id: str,
        manifest: dict[str, Any],
        *,
        source_id: str | None,
        source_name: str | None,
        signature_status: str | None = None,
        signer_fingerprint: str | None = None,
        reset_watermark: bool = False,
        clear_watermark: bool = False,
        existing_retained: dict[str, Any] | None = None,
        icon_bytes: bytes | None = None,
    ) -> None:
        prev = None if reset_watermark else (
            existing_retained if existing_retained is not None else self._read_retained_record(package_id)
        )
        cur_ver = manifest["version"]
        cur_dv = manifest.get("dataVersion")
        cur_exp = type(cur_dv) is int and cur_dv >= 1

        if clear_watermark:
            highest_ver = None
            new_dv = None
            new_exp = False
        elif reset_watermark or not prev or not prev.get("highestVersion"):
            highest_ver = cur_ver
            new_dv = cur_dv if cur_exp else None
            new_exp = cur_exp
        else:
            prev_ver = str(prev["highestVersion"])
            prev_dv = prev.get("dataVersion") if type(prev.get("dataVersion")) is int else None
            prev_exp = bool(prev.get("dataVersionExplicit"))
            try:
                cmp = compare_semver(cur_ver, prev_ver)
            except ValueError:
                cmp = 0
            highest_ver = cur_ver if cmp >= 0 else prev_ver
            if cur_exp:
                new_dv = max(prev_dv or 1, cur_dv)
                new_exp = True if cmp >= 0 else prev_exp
            else:
                new_dv = prev_dv
                new_exp = False if cmp >= 0 else prev_exp

        frontend_desc = manifest.get("registry", {}).get("frontend", {}).get("desc", "")
        summary = manifest.get("summary") or (frontend_desc if isinstance(frontend_desc, str) else "")
        prev_meta = prev.get("metadata") if isinstance(prev, dict) and isinstance(prev.get("metadata"), dict) else {}
        eff_sig_status = signature_status if signature_status is not None else prev_meta.get("signatureStatus")
        eff_signer_fp = (
            None
            if eff_sig_status == "unsigned"
            else (signer_fingerprint if signer_fingerprint is not None else prev_meta.get("signerFingerprint"))
        )
        payload = {
            "schemaVersion": 1,
            "id": package_id,
            "userId": self.user_id,
            "highestVersion": highest_ver,
            "dataVersion": new_dv,
            "dataVersionExplicit": bool(new_exp),
            "updatedAt": int(time.time()),
            "metadata": {
                "name": manifest["name"],
                "version": cur_ver,
                "summary": summary,
                "category": manifest.get("category", "monitoring"),
                "port": manifest["port"],
                "pluginId": manifest["pluginId"],
                "uiKey": manifest["paths"]["uiKey"],
                "extension": manifest.get("extension"),
                "sourceId": source_id if source_id is not None else prev_meta.get("sourceId"),
                "sourceName": source_name if source_name is not None else prev_meta.get("sourceName"),
                "signatureStatus": eff_sig_status,
                "signerFingerprint": eff_signer_fp,
                **({"dataVersion": cur_dv} if cur_exp else {}),
                **({"minDataVersion": manifest["minDataVersion"]} if isinstance(manifest.get("minDataVersion"), int) else {}),
            },
        }
        atomic_write_json(self.retained_dir / f"{package_id}.json", payload, mode=0o600)
        if icon_bytes is not None and len(icon_bytes) <= 2 * 1024 * 1024:
            _atomic_write_file_bytes(self.retained_dir / f"{package_id}.png", icon_bytes, mode=0o644)

    def _prune_or_update_retained_after_clean(self, package_id: str) -> None:
        all_targets = self._resolve_clean_targets(package_id, "all")
        if not any(self._path_has_content(self._host(p)) for p in all_targets):
            self._remove_retained_files(package_id)
            return
        if not self._has_watermark_scoped_content(package_id):
            rec = self._read_retained_record(package_id)
            if rec is not None:
                updated = {
                    **rec,
                    "highestVersion": None,
                    "dataVersion": None,
                    "dataVersionExplicit": False,
                    "updatedAt": int(time.time()),
                }
                atomic_write_json(self.retained_dir / f"{package_id}.json", updated, mode=0o600)

    def _inspect_residual_data(
        self,
        plugin_id: str,
        *,
        retained: dict[str, Any] | None = None,
        prune_if_empty: bool = False,
    ) -> dict[str, Any]:
        config_targets = self._resolve_clean_targets(plugin_id, "config")
        all_targets = self._resolve_clean_targets(plugin_id, "all")
        extra_targets = [p for p in all_targets if p not in config_targets]
        present_config = [p for p in config_targets if self._path_has_content(self._host(p))]
        present_extra = [p for p in extra_targets if self._path_has_content(self._host(p))]
        present = bool(present_config or present_extra)
        rec = retained if retained is not None else self._read_retained_record(plugin_id)
        if prune_if_empty and rec is not None and not present:
            self._remove_retained_files(plugin_id)
            rec = None
        scoped_content = self._has_watermark_scoped_content(plugin_id)
        watermark_active = bool(
            scoped_content
            and rec is not None
            and (rec.get("highestVersion") is not None or rec.get("dataVersion") is not None)
        )
        return {
            "present": present,
            "hasConfig": bool(present_config),
            "hasAllOnly": bool(present_extra),
            "configPaths": present_config,
            "extraAllPaths": present_extra,
            "storedDataVersion": rec.get("dataVersion") if watermark_active else None,
            "dataVersionExplicit": bool(rec.get("dataVersionExplicit")) if watermark_active else False,
            "highestVersion": rec.get("highestVersion") if watermark_active else None,
            "requiredCleanModeForReset": self._watermark_reset_clean_mode(plugin_id),
            "isExternal": self._is_external_plugin(plugin_id),
        }

    def _verify_safe_clean_target(self, posix_path: str) -> Path:
        if not isinstance(posix_path, str) or not posix_path.startswith("/"):
            raise HubError(f"Expected absolute POSIX path: {posix_path!r}")
        pure = PurePosixPath(posix_path)
        if ".." in pure.parts:
            raise HubError(f"Refusing path traversal in clean target: {posix_path}")
        in_plugin = posix_path.startswith("/data/plugin/") and len(pure.parts) >= 4
        in_backup = posix_path.startswith("/data/backup/plugins/") and len(pure.parts) >= 5
        if not (in_plugin or in_backup):
            raise HubError(
                f"Refusing clean target outside managed plugin directories: {posix_path}"
            )
        host_path = self._host(posix_path)
        cur = self.root
        if cur.is_symlink():
            raise HubError(f"Refusing symlink in clean target path: {posix_path}")
        for part in pure.parts[1:]:
            cur = cur / part
            if cur.is_symlink():
                raise HubError(f"Refusing symlink in clean target path: {posix_path}")
        if host_path.parent.exists():
            try:
                host_path.parent.resolve().relative_to(self.root)
            except ValueError as exc:
                raise HubError(
                    f"Clean target parent escaped managed root: {posix_path}"
                ) from exc
        return host_path

    def _resolve_docker_bin(self) -> str | None:
        if self.docker_bin:
            return self.docker_bin
        host_default = self._host(DEFAULT_DOCKER_BIN)
        if host_default.exists():
            return str(host_default)
        if Path(DEFAULT_DOCKER_BIN).exists():
            return DEFAULT_DOCKER_BIN
        return shutil.which("docker")

    def _has_download_engine_artifacts(self, plugin_id: str) -> bool:
        engine_cfg = self._host(f"/data/plugin/{plugin_id}/engine-config")
        managed_meta = self._host(f"/data/backup/plugins/{plugin_id}/state/managed-engine.json")
        return (
            engine_cfg.exists()
            or engine_cfg.is_symlink()
            or managed_meta.exists()
            or managed_meta.is_symlink()
        )

    def _engine_container_name(self, plugin_id: str, *, manifest: dict[str, Any] | None = None) -> str | None:
        eff_manifest = manifest if manifest is not None else self._manifest_for_plugin(plugin_id)
        return resolve_manifest_lifecycle(eff_manifest, plugin_id=plugin_id)["engineContainer"]

    def _check_download_engine_container_exists(self, plugin_id: str, *, manifest: dict[str, Any] | None = None) -> tuple[bool, str]:
        if self._engine_container_checker is not None:
            return self._engine_container_checker(plugin_id)
        if not self.execute_system:
            return False, ""
        cname = self._engine_container_name(plugin_id, manifest=manifest)
        if not cname:
            return False, ""
        has_artifacts = self._has_download_engine_artifacts(plugin_id)

        def _fail_or_allow(reason: str, cause: Exception | None = None) -> tuple[bool, str]:
            if has_artifacts:
                err = HubError(
                    f"无法确认下载引擎容器 {cname} 状态（{reason}），已拒绝清理配置以防破坏存量容器挂载",
                    code="ENGINE_CONTAINER_CHECK_FAILED",
                    status_code=409,
                )
                if cause is not None:
                    raise err from cause
                raise err
            return False, ""

        docker_exe = self._resolve_docker_bin()
        if not docker_exe:
            return _fail_or_allow("未找到可用的 Docker 可执行程序")
        try:
            inspect_res = subprocess.run(
                [docker_exe, "inspect", "--type", "container", cname],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return _fail_or_allow(str(exc), cause=exc)
        if inspect_res.returncode == 0:
            return (
                True,
                f"检测到受管下载引擎容器 {cname} 仍存在，请先在插件内卸载受管下载引擎容器后再执行配置清理",
            )
        err_text = (inspect_res.stderr or inspect_res.stdout or "").lower()
        if "no such" not in err_text:
            return _fail_or_allow("Docker 守护进程不可用")

        mount_posix = f"/data/plugin/{plugin_id}/engine-config"
        try:
            ps_res = subprocess.run(
                [
                    docker_exe,
                    "ps",
                    "-a",
                    "--filter",
                    f"volume={mount_posix}",
                    "--format",
                    "{{.Names}}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
            return _fail_or_allow(f"挂载检查失败: {exc}", cause=exc)
        if ps_res.returncode != 0:
            return _fail_or_allow("Docker 挂载容器列表查询失败")
        mounted = [line.strip() for line in ps_res.stdout.splitlines() if line.strip()]
        if mounted:
            joined = ", ".join(mounted[:3])
            return (
                True,
                f"检测到容器（{joined}）仍在挂载 {mount_posix}，请先在插件内卸载相关容器后再执行配置清理",
            )
        if not has_artifacts:
            return False, ""
        # Docker's volume filter matches a mount source exactly; a container
        # may mount an actual subdirectory of the engine configuration.
        # Enumerate real container mounts before deleting existing config.
        try:
            names = subprocess.run([docker_exe, "ps", "-aq"], capture_output=True, text=True,
                                   timeout=10, check=False)
            if names.returncode != 0:
                return _fail_or_allow("Docker 容器列表查询失败")
            container_ids = names.stdout.split()
            if not container_ids:
                return False, ""
            details = subprocess.run([docker_exe, "inspect", "--type", "container", *container_ids],
                                     capture_output=True, text=True, timeout=10, check=False)
            if details.returncode != 0:
                return _fail_or_allow("Docker 挂载明细查询失败")
            containers = json.loads(details.stdout)
            if not isinstance(containers, list):
                return _fail_or_allow("Docker 挂载明细格式无效")
            config_dir = PurePosixPath(mount_posix)
            for container in containers:
                if not isinstance(container, dict) or not isinstance(container.get("Mounts"), list):
                    return _fail_or_allow("Docker 挂载明细格式无效")
                for mount in container["Mounts"]:
                    if not isinstance(mount, dict):
                        return _fail_or_allow("Docker 挂载明细格式无效")
                    source = mount.get("Source")
                    if isinstance(source, str) and source.startswith("/") and PurePosixPath(source).is_relative_to(config_dir):
                        return True, f"检测到容器仍在挂载 {mount_posix} 的配置子目录，请先卸载相关容器"
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            return _fail_or_allow("Docker 挂载明细查询失败", cause=exc)
        return False, ""

    def _ensure_clean_targets_not_in_use(
        self,
        plugin_id: str,
        clean_mode: str,
        *,
        manifest: dict[str, Any] | None = None,
    ) -> None:
        cname = self._engine_container_name(plugin_id, manifest=manifest)
        if clean_mode == "none" or not cname:
            return
        in_use, detail = self._check_download_engine_container_exists(plugin_id, manifest=manifest)
        if in_use:
            raise HubError(
                detail
                or f"检测到受管下载引擎容器 {cname} 仍存在，请先在插件内卸载受管下载引擎容器后再执行配置清理",
                code="ENGINE_CONTAINER_EXISTS",
                status_code=409,
            )

    def _run_cmd(self, cmd: list[str]) -> None:
        if not self.execute_system:
            return
        exec_cmd = list(cmd)
        if exec_cmd and exec_cmd[0] == "nginx":
            exec_cmd[0] = _resolve_nginx_bin()
        try:
            res = subprocess.run(exec_cmd, capture_output=True, text=True, check=False)
        except OSError as exc:
            log_utils.log_event(
                self.logger,
                logging.ERROR,
                "system_command_failed",
                cmd=cmd[0] if cmd else "",
                subcmd=cmd[1] if len(cmd) > 1 else None,
                exc_type=type(exc).__name__,
                detail=str(exc),
            )
            raise HubError(f"{cmd[0]} failed: {exc}") from exc
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "command failed").strip()
            log_utils.log_event(
                self.logger,
                logging.ERROR,
                "system_command_failed",
                cmd=cmd[0] if cmd else "",
                subcmd=cmd[1] if len(cmd) > 1 else None,
                rc=res.returncode,
                detail=detail,
            )
            raise HubError(f"{cmd[0]} failed: {detail}")

    def _run_cmd_best_effort(self, cmd: list[str]) -> None:
        if not self.execute_system:
            return
        try:
            self._run_cmd(cmd)
        except Exception:
            pass

    def _unit_query(self, subcmd: str, unit_name: str) -> bool:
        if not self.execute_system:
            return False
        res = subprocess.run(
            ["systemctl", subcmd, "--quiet", unit_name],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0

    def _stop_and_confirm_service_stopped(self, unit_name: str) -> None:
        self._run_cmd(["systemctl", "stop", unit_name])
        if self._unit_query("is-active", unit_name):
            raise HubError(f"Service {unit_name} is still active after systemctl stop")

    def _wait_health(self, url: str, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        # This health endpoint is on the local NAS; never route it via an
        # inherited HTTP proxy or accept a proxy's unrelated success response.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.monotonic() < deadline:
            try:
                with opener.open(url, timeout=2) as resp:
                    if resp.status < 400:
                        return
                    last_err = HubError(f"HTTP {resp.status}")
            except Exception as exc:
                last_err = exc
            time.sleep(0.3)
        raise HubError(f"Health check failed for {url}: {last_err}")

    def _probe_unix_socket_http(self, socket_path: Path, path: str, timeout: float = 2.0) -> int:
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            res = subprocess.run(
                [
                    "curl",
                    "-fsS",
                    "-o",
                    os.devnull,
                    "-w",
                    "%{http_code}",
                    "--max-time",
                    str(int(max(1, timeout))),
                    "--unix-socket",
                    str(socket_path),
                    f"http://localhost{path}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "curl unix-socket probe failed").strip()
                raise OSError(detail)
            return int(res.stdout.strip() or "0")

        with socket.socket(af_unix, socket.SOCK_STREAM) as raw_sock:
            raw_sock.settimeout(timeout)
            raw_sock.connect(str(socket_path))
            conn = http.client.HTTPConnection("localhost", timeout=timeout)
            conn.sock = raw_sock
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                resp.read()
                return resp.status
            finally:
                conn.sock = None

    def _wait_unix_socket_health(
        self, socket_path: Path, path: str = "/healthz", timeout: float = 20.0
    ) -> None:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                status = self._probe_unix_socket_http(socket_path, path, timeout=2.0)
                if 200 <= status < 400:
                    return
                last_err = HubError(f"HTTP {status} from unix:{socket_path}{path}")
            except Exception as exc:
                last_err = exc
            time.sleep(0.3)
        raise HubError(f"Unix socket health check failed for {socket_path}{path}: {last_err}")

    def _install_requirements(
        self, staging_dir: Path, manifest: dict[str, Any], release_dir: Path
    ) -> None:
        requirements = manifest.get("requirements")
        if not requirements:
            return
        req_rel = str(requirements)
        try:
            validate_rel_posix_path(req_rel)
        except SignatureError as exc:
            raise HubError(f"Invalid manifest requirements path: {exc}") from exc
        staging_resolved = staging_dir.resolve()
        curr = staging_dir
        for part in PurePosixPath(req_rel).parts:
            curr = curr / part
            if curr.is_symlink():
                raise HubError(f"Refusing symlink in requirements path: {requirements}")
        req_path = (staging_dir / req_rel).resolve()
        try:
            req_path.relative_to(staging_resolved)
        except ValueError as exc:
            raise HubError(f"Requirements path escaped staging directory: {requirements}") from exc
        if not req_path.is_file():
            raise HubError(f"Declared requirements file is missing in bundle: {requirements}")
        if not self.execute_system:
            return
        pip_check = subprocess.run(
            ["/usr/bin/python3", "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if pip_check.returncode != 0:
            self._run_cmd(["/usr/bin/python3", "-m", "ensurepip", "--upgrade"])
        indexes = (
            "https://pypi.org/simple",
            "https://pypi.tuna.tsinghua.edu.cn/simple",
            "https://mirrors.aliyun.com/pypi/simple",
        )
        fastest = indexes[0]
        best_elapsed = float("inf")
        for index in indexes:
            started = time.monotonic()
            try:
                with urllib.request.urlopen(index, timeout=4) as resp:
                    elapsed = time.monotonic() - started
                    if resp.status < 400 and elapsed < best_elapsed:
                        best_elapsed = elapsed
                        fastest = index
            except Exception:
                continue
        self._run_cmd(
            [
                "/usr/bin/python3",
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "--no-warn-script-location",
                "--index-url",
                fastest,
                "--target",
                str(release_dir / "lib"),
                "-r",
                str(req_path),
            ]
        )

    def _render_template(self, text: str) -> str:
        return (
            text.replace("__NAS_USER_ID__", self.user_id)
            .replace("__NAS_UID__", self.uid_num)
            .replace("__URL_USER_ID__", self.uid_num)
        )

    def _deploy_hub_restore_runtime(
        self,
        op_id: str,
        *,
        pending_manifest: Mapping[str, Any] | None = None,
    ) -> Path | None:
        """Deploy Hub CLI runtime into a new release dir (unless running from current) and write restore unit."""
        hub_current = self.hub_root / "current"
        current_hub_pkg = hub_current / "hub"
        created_hub_release: Path | None = None

        if HUB_RESTORE_TEMPLATE_PATH.is_file():
            raw_unit = HUB_RESTORE_TEMPLATE_PATH.read_text(encoding="utf-8")
        else:
            raw_unit = DEFAULT_HUB_RESTORE_TEMPLATE

        if not _is_same_dir(current_hub_pkg, HUB_PACKAGE_DIR):
            hub_release = self.hub_root / "releases" / f"hub-{op_id}"
            hub_pkg_dst = hub_release / "hub"
            _mkdir_traversable(hub_pkg_dst, 0o755)
            for py_file in sorted(HUB_PACKAGE_DIR.glob("*.py")):
                shutil.copy2(py_file, hub_pkg_dst / py_file.name)
            shutil.copy2(HUB_PACKAGE_DIR / "VERSION", hub_pkg_dst)
            shutil.copy2(HUB_PACKAGE_DIR / "official-release-key.sha256", hub_pkg_dst)
            shared_rt_src = HUB_PACKAGE_DIR.parent / "shared" / "plugin_runtime"
            if shared_rt_src.is_dir():
                shared_pkg_dst = hub_release / "shared"
                _mkdir_traversable(shared_pkg_dst, 0o755)
                shared_init_src = HUB_PACKAGE_DIR.parent / "shared" / "__init__.py"
                if shared_init_src.is_file() and not shared_init_src.is_symlink():
                    shutil.copy2(shared_init_src, shared_pkg_dst / "__init__.py")
                else:
                    (shared_pkg_dst / "__init__.py").write_text("", encoding="utf-8")
                shutil.copytree(
                    shared_rt_src,
                    shared_pkg_dst / "plugin_runtime",
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
            web_src = HUB_PACKAGE_DIR / "web"
            if web_src.is_dir():
                shutil.copytree(
                    web_src,
                    hub_pkg_dst / "web",
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
            prev_web_config = current_hub_pkg / "web" / "config"
            dst_web_config = hub_pkg_dst / "web" / "config"
            if prev_web_config.is_file() and not prev_web_config.is_symlink() and not dst_web_config.exists():
                _mkdir_traversable(dst_web_config.parent, 0o755)
                shutil.copy2(prev_web_config, dst_web_config)
            raw_cron = (
                HUB_BOOT_CRON_TEMPLATE_PATH.read_text(encoding="utf-8")
                if HUB_BOOT_CRON_TEMPLATE_PATH.is_file()
                else DEFAULT_HUB_BOOT_CRON_TEMPLATE
            )
            raw_boot_sh = (
                HUB_BOOT_SCRIPT_TEMPLATE_PATH.read_text(encoding="utf-8")
                if HUB_BOOT_SCRIPT_TEMPLATE_PATH.is_file()
                else DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE
            )
            raw_pool_hotplug = (
                HUB_POOL_HOTPLUG_TEMPLATE_PATH.read_text(encoding="utf-8")
                if HUB_POOL_HOTPLUG_TEMPLATE_PATH.is_file()
                else DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE
            )
            deployed_tpl = hub_release / "adapters" / "hub-restore" / HUB_RESTORE_UNIT_NAME
            _mkdir_traversable(deployed_tpl.parent, 0o755)
            deployed_tpl.write_bytes(raw_unit.replace("\r\n", "\n").encode("utf-8"))
            (deployed_tpl.parent / "xiaomi-plugin-hub-restore.cron").write_bytes(
                raw_cron.replace("\r\n", "\n").encode("utf-8")
            )
            deployed_boot_sh = deployed_tpl.parent / "boot-restore.sh"
            deployed_boot_sh.write_bytes(raw_boot_sh.replace("\r\n", "\n").encode("utf-8"))
            deployed_pool_hotplug = deployed_tpl.parent / HUB_POOL_HOTPLUG_FILENAME
            deployed_pool_hotplug.write_bytes(raw_pool_hotplug.replace("\r\n", "\n").encode("utf-8"))
            for exec_path in (deployed_boot_sh, deployed_pool_hotplug):
                try:
                    os.chmod(exec_path, 0o755)
                except OSError:
                    pass
            deploy_sh_src = HUB_PACKAGE_DIR.parent / "scripts" / "deploy.sh"
            prev_deploy_sh = hub_current / "scripts" / "deploy.sh"
            deploy_sh_copy = (
                deploy_sh_src
                if deploy_sh_src.is_file() and not deploy_sh_src.is_symlink()
                else (
                    prev_deploy_sh
                    if prev_deploy_sh.is_file() and not prev_deploy_sh.is_symlink()
                    else None
                )
            )
            if deploy_sh_copy is not None:
                _atomic_write_file_bytes(
                    hub_release / "scripts" / "deploy.sh",
                    deploy_sh_copy.read_bytes().replace(b"\r\n", b"\n"),
                    mode=0o755,
                )
            native_adapter = HUB_PACKAGE_DIR.parent / 'adapters' / 'hub-store'
            if native_adapter.is_dir():
                native_dst = hub_release / 'adapters' / 'hub-store'
                shutil.copytree(
                    native_adapter,
                    native_dst,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
                )
                for cgi_name in ('native-api.cgi', 'native-page.cgi'):
                    cgi_path = native_dst / cgi_name
                    if cgi_path.is_file() and not cgi_path.is_symlink():
                        try:
                            os.chmod(cgi_path, 0o755)
                        except OSError:
                            pass
            for sub_dir in (
                hub_release,
                *(p for p in hub_release.rglob("*") if p.is_dir() and not p.is_symlink()),
            ):
                try:
                    os.chmod(sub_dir, 0o755)
                except OSError:
                    pass
            created_hub_release = hub_release
            _link_or_copy_dir(hub_release, hub_current)

        rendered_unit = self._render_template(raw_unit).replace("\r\n", "\n")
        extra_before_units: list[str] = []
        installed_manifests: list[dict[str, Any]] = []
        if self.state_dir.is_dir() and not self.state_dir.is_symlink():
            for st_path in sorted(self.state_dir.glob("*.json")):
                if st_path.is_symlink() or not st_path.is_file():
                    continue
                try:
                    st_data = self._read_state_file(st_path)
                    st_manifest = st_data.get("manifest")
                    if isinstance(st_manifest, dict) and st_data.get("managed") is True:
                        installed_manifests.append(st_manifest)
                        lc = resolve_manifest_lifecycle(st_manifest, plugin_id=st_manifest.get("id"))
                        unit_name = st_manifest.get("service")
                        if lc["bootRestoreBefore"] and isinstance(unit_name, str) and unit_name not in extra_before_units:
                            extra_before_units.append(unit_name)
                except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                    continue
        if isinstance(pending_manifest, Mapping):
            pending_dict = dict(pending_manifest)
            pending_id = pending_dict.get("id")
            installed_manifests = [m for m in installed_manifests if m.get("id") != pending_id]
            installed_manifests.append(pending_dict)
            lc = resolve_manifest_lifecycle(pending_dict, plugin_id=pending_id if isinstance(pending_id, str) else None)
            unit_name = pending_dict.get("service")
            if lc["bootRestoreBefore"] and isinstance(unit_name, str) and unit_name not in extra_before_units:
                extra_before_units.append(unit_name)
        if extra_before_units:
            def _append_before(match: re.Match[str]) -> str:
                existing = match.group(1).split()
                additions = [u for u in extra_before_units if u not in existing]
                return "Before=" + " ".join((*existing, *additions))
            rendered_unit = re.sub(r"^Before=(.+)$", _append_before, rendered_unit, count=1, flags=re.M)
        restore_unit_target = self._host(f"/etc/systemd/system/{HUB_RESTORE_UNIT_NAME}")
        _atomic_write_file_bytes(restore_unit_target, rendered_unit.encode("utf-8"), mode=0o644)
        native_nginx_target = self._host("/etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf")
        if native_nginx_target.is_file() and not native_nginx_target.is_symlink():
            from .native_entry import render_nginx
            _atomic_write_file_bytes(
                native_nginx_target,
                render_nginx(self.user_id, manifests=installed_manifests).encode("utf-8"),
                mode=0o644,
            )
        raw_cron_tpl = (
            HUB_BOOT_CRON_TEMPLATE_PATH.read_text(encoding="utf-8")
            if HUB_BOOT_CRON_TEMPLATE_PATH.is_file()
            else DEFAULT_HUB_BOOT_CRON_TEMPLATE
        ).replace("\r\n", "\n")
        raw_boot_sh_tpl = (
            HUB_BOOT_SCRIPT_TEMPLATE_PATH.read_text(encoding="utf-8")
            if HUB_BOOT_SCRIPT_TEMPLATE_PATH.is_file()
            else DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE
        ).replace("\r\n", "\n")
        raw_pool_hotplug_tpl = (
            HUB_POOL_HOTPLUG_TEMPLATE_PATH.read_text(encoding="utf-8")
            if HUB_POOL_HOTPLUG_TEMPLATE_PATH.is_file()
            else DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE
        ).replace("\r\n", "\n")
        _atomic_write_file_bytes(self._host(HUB_BOOT_CRON_TARGET), raw_cron_tpl.encode("utf-8"), mode=0o644)
        _atomic_write_file_bytes(self._host(HUB_BOOT_SCRIPT_TARGET), raw_boot_sh_tpl.encode("utf-8"), mode=0o755)
        _atomic_write_file_bytes(
            self._host(HUB_POOL_HOTPLUG_TARGET), raw_pool_hotplug_tpl.encode("utf-8"), mode=0o755
        )
        native_access_path = self.hub_root / "native-access.json"
        proxy_token_path = self.hub_root / "gateway-proxy-token"
        if not native_access_path.is_symlink() and native_access_path.is_file():
            if proxy_token_path.is_symlink():
                raise HubError(f"Refusing symlink gateway proxy token path: {proxy_token_path}")
            if not proxy_token_path.exists():
                flags = (
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0)
                    | getattr(os, "O_CLOEXEC", 0)
                )
                if hasattr(os, "O_BINARY"):
                    flags |= getattr(os, "O_BINARY")
                try:
                    fd = os.open(proxy_token_path, flags, 0o600)
                except FileExistsError:
                    pass
                else:
                    try:
                        tok_bytes = secrets.token_urlsafe(48).encode("ascii")
                        written = 0
                        while written < len(tok_bytes):
                            n = os.write(fd, tok_bytes[written:])
                            if n <= 0:
                                raise OSError("short write")
                            written += n
                        os.fsync(fd)
                        if os.name != "nt" and hasattr(os, "fchmod"):
                            os.fchmod(fd, 0o600)
                    finally:
                        os.close(fd)
                try:
                    os.chmod(proxy_token_path, 0o600)
                except OSError:
                    pass
        return created_hub_release

    def _ensure_plugin_gateway_credentials(
        self,
        release_root: Path,
        created_paths: list[Path] | None = None,
    ) -> bool:
        """Provision per-plugin 0600 native-access.json and gateway-proxy-token distinct from Hub's.

        Returns True when gateway-proxy-token was newly created or rotated.
        """
        if release_root.is_symlink():
            raise HubError(f"Refusing symlink plugin release root: {release_root}")
        _mkdir_traversable(release_root, 0o755)

        allowed_users: list[str] = [self.user_id]
        hub_na = self.hub_root / "native-access.json"
        if not hub_na.is_symlink() and hub_na.is_file():
            try:
                na_doc = json.loads(read_regular_file_bytes(hub_na, max_bytes=65536).decode("utf-8"))
                if isinstance(na_doc, dict) and isinstance(na_doc.get("allowed_users"), list):
                    parsed_allowed = [str(u).strip() for u in na_doc["allowed_users"] if str(u).strip()]
                    if parsed_allowed:
                        allowed_users = parsed_allowed
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, SecurityBoundaryError):
                pass

        plugin_na = release_root / "native-access.json"
        if plugin_na.is_symlink():
            raise HubError(f"Refusing symlink plugin native access path: {plugin_na}")
        na_existed = plugin_na.exists()
        atomic_write_json(
            plugin_na,
            {"user_id": self.user_id, "allowed_users": allowed_users},
            mode=0o600,
        )
        if not na_existed and created_paths is not None:
            created_paths.append(plugin_na)

        hub_tok = ""
        hub_tok_path = self.hub_root / "gateway-proxy-token"
        if not hub_tok_path.is_symlink() and hub_tok_path.is_file():
            try:
                hub_tok = read_regular_file_bytes(hub_tok_path, max_bytes=4096).decode("utf-8").strip()
            except (OSError, UnicodeDecodeError, SecurityBoundaryError):
                hub_tok = ""

        plugin_tok_path = release_root / "gateway-proxy-token"
        if plugin_tok_path.is_symlink():
            raise HubError(f"Refusing symlink gateway proxy token path: {plugin_tok_path}")
        if plugin_tok_path.exists():
            try:
                existing_tok = read_regular_file_bytes(plugin_tok_path, max_bytes=4096).decode("utf-8").strip()
            except (OSError, UnicodeDecodeError, SecurityBoundaryError):
                existing_tok = ""
            existing_valid = len(existing_tok) >= 20 and all(
                0x20 < ord(ch) < 0x7F for ch in existing_tok
            )
            if existing_valid and (not hub_tok or not secrets.compare_digest(existing_tok, hub_tok)):
                try:
                    os.chmod(plugin_tok_path, 0o600)
                except OSError:
                    pass
                return False
            plugin_tok_path.unlink()

        tok = secrets.token_urlsafe(48)
        while hub_tok and tok == hub_tok:
            tok = secrets.token_urlsafe(48)
        flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        if hasattr(os, "O_BINARY"):
            flags |= getattr(os, "O_BINARY")
        try:
            fd = os.open(plugin_tok_path, flags, 0o600)
        except FileExistsError:
            return False
        try:
            tok_bytes = tok.encode("ascii")
            written = 0
            while written < len(tok_bytes):
                n = os.write(fd, tok_bytes[written:])
                if n <= 0:
                    raise OSError("short write")
                written += n
            os.fsync(fd)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        try:
            os.chmod(plugin_tok_path, 0o600)
        except OSError:
            pass
        if created_paths is not None:
            created_paths.append(plugin_tok_path)
        return True

    def _needs_plugin_gateway_token_provision(self, release_root: Path) -> bool:
        """Read-only check whether `_ensure_plugin_gateway_credentials` will create or rotate the plugin token."""
        if release_root.is_symlink():
            raise HubError(f"Refusing symlink plugin release root: {release_root}")
        hub_tok = ""
        hub_tok_path = self.hub_root / "gateway-proxy-token"
        if not hub_tok_path.is_symlink() and hub_tok_path.is_file():
            try:
                hub_tok = read_regular_file_bytes(hub_tok_path, max_bytes=4096).decode("utf-8").strip()
            except (OSError, UnicodeDecodeError, SecurityBoundaryError):
                hub_tok = ""
        plugin_tok_path = release_root / "gateway-proxy-token"
        if plugin_tok_path.is_symlink():
            raise HubError(f"Refusing symlink gateway proxy token path: {plugin_tok_path}")
        if not plugin_tok_path.exists():
            return True
        try:
            existing_tok = read_regular_file_bytes(plugin_tok_path, max_bytes=4096).decode("utf-8").strip()
        except (OSError, UnicodeDecodeError, SecurityBoundaryError):
            existing_tok = ""
        existing_valid = len(existing_tok) >= 20 and all(
            0x20 < ord(ch) < 0x7F for ch in existing_tok
        )
        return not (existing_valid and (not hub_tok or not secrets.compare_digest(existing_tok, hub_tok)))

    def _find_package(self, package_id: str) -> dict[str, Any]:
        try:
            catalog = load_verified_catalog(self.catalog_dir, self.public_key)
        except SignatureError as exc:
            raise HubError(str(exc)) from exc
        for pkg in catalog["packages"]:
            if pkg["id"] == package_id:
                return pkg
        raise HubError(f"Package not found in catalog: {package_id}")

    def _resolve_catalog_artifact(self, rel_path: str) -> Path:
        candidate = (self.catalog_dir / rel_path).resolve()
        try:
            candidate.relative_to(self.catalog_dir)
        except ValueError as exc:
            raise HubError(f"Catalog artifact escaped catalog directory: {rel_path}") from exc
        if not candidate.is_file():
            raise HubError(f"Missing catalog artifact: {rel_path}")
        return candidate

    def _check_package_resources(
        self, manifest: dict[str, Any], previous_state: dict[str, Any] | None,
        registry: dict[str, Any], *, developer_package: bool,
    ) -> None:
        # Community-only installations need not appear in the firmware registry.
        plugin_id = manifest["id"]
        paths = manifest["paths"]

        def conflict(resource: str, owner: str) -> None:
            raise HubError(f"{resource} 已由 {owner} 使用，无法安装此插件。",
                           code="PLUGIN_RESOURCE_CONFLICT", status_code=409)

        for other_id, (_, other) in self._load_valid_managed_states().items():
            if other_id == plugin_id:
                continue
            for name in ("pluginId", "port", "service", "nginx"):
                if other[name] == manifest[name]:
                    conflict(str(manifest[name]), other_id)
            for name in ("releaseRoot", "uiKey", "iconName"):
                if other["paths"][name] == paths[name]:
                    conflict(paths[name], other_id)

        if manifest.get("entry") and previous_state and previous_state["manifest"]["pluginId"] != manifest["pluginId"]:
            raise HubError("插件升级须保留原生入口数字 ID。", code="PLUGIN_RESOURCE_CONFLICT", status_code=409)

        if plugin_id in ("pluginhub", "communitystore"):
            conflict(plugin_id, "已有应用")
        if plugin_id in registry and not previous_state:
            existing_rec = registry.get(plugin_id)
            if not isinstance(existing_rec, dict) or _is_official_app_installed(existing_rec):
                conflict(plugin_id, "已有应用")

        from .web_apps import HUB_RESERVED_PORTS, WEB_APP_ID_MAX, WEB_APP_ID_MIN, load_web_apps_document

        if manifest["port"] in HUB_RESERVED_PORTS:
            conflict(str(manifest["port"]), "Hub")

        try:
            web_apps_doc = load_web_apps_document(self.hub_root)
        except Exception:
            web_apps_doc = {"apps": []}
        if manifest.get("entry") == {"type": "unix-http"} and WEB_APP_ID_MIN <= manifest["pluginId"] <= WEB_APP_ID_MAX:
            raise HubError(
                f"插件数字 ID {manifest['pluginId']} 属于自定义 Web 卡片保留号段（{WEB_APP_ID_MIN}–{WEB_APP_ID_MAX}），无法安装。",
                code="PLUGIN_RESOURCE_CONFLICT",
                status_code=409,
            )
        for card in web_apps_doc.get("apps", []):
            if card.get("id") == manifest["pluginId"]:
                conflict(str(manifest["pluginId"]), f"自定义 Web 卡片 {card.get('name') or card.get('key')}")
            if card.get("key") == plugin_id:
                conflict(plugin_id, f"自定义 Web 卡片 {card.get('name') or card.get('key')}")
            if f"{card.get('key')}.icon" == paths["iconName"]:
                conflict(paths["iconName"], f"自定义 Web 卡片 {card.get('name') or card.get('key')}")

        if not developer_package:
            return
        if paths["releaseRoot"] in ("/data/plugin/plugin-hub", "/data/plugin/www"):
            conflict(paths["releaseRoot"], "插件市场")
        if previous_state:
            # Uninstall uses the active manifest to remove these specific resources.
            if any(previous_state["manifest"][key] != manifest[key] for key in ("service", "nginx", "paths")):
                raise HubError("插件的服务或安装路径已改变，请先卸载旧版再安装。",
                               code="PLUGIN_RESOURCE_CONFLICT", status_code=409)
            return
        if self._host(paths["releaseRoot"]).is_symlink():
            conflict(paths["releaseRoot"], "已有组件")
        for target in (
            f"/etc/systemd/system/{manifest['service']}", f"/usr/lib/systemd/system/{manifest['service']}",
            f"/lib/systemd/system/{manifest['service']}", f"/etc/nginx/conf.d/luci/{manifest['nginx']}",
            f"{paths['releaseRoot']}/releases", f"{paths['releaseRoot']}/current",
            f"/home/{self.user_id}/plugin/{paths['uiKey']}/src/ui", f"/data/plugin/www/{self.user_id}/{paths['uiKey']}",
            f"/data/plugin/www/icon/{paths['iconName']}",
        ):
            path = self._host(target)
            if path.exists() or path.is_symlink():
                conflict(target, "已有组件")

    def install(self, package_id: str, *, clean_mode: str = "none") -> dict[str, Any]:
        if self.catalog_dir == self.hub_root / "catalog":
            from .distribution import PluginDistribution

            return PluginDistribution(self).install_online(package_id, clean_mode=clean_mode)
        pkg = self._find_package(package_id)
        return self.install_artifact(
            self._resolve_catalog_artifact(pkg["bundle"]),
            self._resolve_catalog_artifact(pkg["signature"]),
            package_id=package_id,
            clean_mode=clean_mode,
            expected_version=pkg["version"],
            expected_sha256=pkg["sha256"],
            source_id="official",
            channel="online",
        )

    def _key_fingerprint(self, key: Path) -> str | None:
        # Only cache the two local trust keys. Atomic key replacement invalidates the entry.
        try:
            st = key.stat()
        except OSError:
            return None
        identity = (st.st_ino, st.st_mtime_ns, st.st_size)
        cached = self._key_fingerprints.get(key)
        if cached is None or cached[0] != identity:
            try:
                cached = identity, public_key_der_sha256(key)
            except (OSError, SignatureError):
                cached = identity, None
            self._key_fingerprints[key] = cached
        return cached[1]

    def _legacy_signer_fingerprint(self) -> str | None:
        anchor = self.hub_root / TRUSTED_PUBLIC_KEY_FILE
        return self._key_fingerprint(anchor if anchor.exists() or anchor.is_symlink() else self.public_key)

    def _publisher_fingerprint(self) -> str | None:
        from .deploy import EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256, SOURCE_PUBLISHER_FILE

        if EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256:
            return EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
        try:
            stored = read_regular_file_bytes(self.hub_root / SOURCE_PUBLISHER_FILE, max_bytes=128).decode("ascii").strip()
            return stored if re.fullmatch(r"[0-9a-f]{64}", stored) else None
        except FileNotFoundError:
            return self._legacy_signer_fingerprint()
        except (OSError, ValueError, SecurityBoundaryError):
            return None

    def installed_signer(self, state: dict[str, Any]) -> tuple[str | None, str | None]:
        if "signerFingerprint" in state:
            fingerprint = state["signerFingerprint"]
            if fingerprint is None:
                return "unsigned", None
        else:
            # Pre-developer-mode installations all verified against the then-pinned market key.
            fingerprint = self._legacy_signer_fingerprint()
        publisher = self._publisher_fingerprint()
        if not fingerprint or not publisher:
            return None, fingerprint
        return ("official" if fingerprint == publisher else "thirdParty"), fingerprint

    def installed_source(self, state: dict[str, Any]) -> str:
        if "sourceId" in state:
            return state["sourceId"]
        # Older releases stored only the signer. The original market used the local trust anchor.
        _, signer = self.installed_signer(state)
        return "official" if signer and signer == self._legacy_signer_fingerprint() else "manual"

    def verify_package_signer(
        self, bundle: Path, signature: Path | None, signer_key: Path | None, *, developer_mode: bool, trusted_source_key: Path | None = None,
    ) -> tuple[str, str | None]:
        if signature is None:
            if developer_mode and signer_key is None and trusted_source_key is None:
                return "unsigned", None
            log_utils.log_event(self.logger, logging.WARNING, "package_install_blocked", reason="unsigned_requires_developer_mode")
            raise HubError("请先开启开发者模式，再安装未签名插件。",
                           code="DEVELOPER_MODE_REQUIRED", status_code=403)
        try:
            key = trusted_source_key or signer_key or self.public_key
            if signer_key is not None:
                require_p256_public_key(signer_key)
                if trusted_source_key is not None and public_key_der_sha256(signer_key) != public_key_der_sha256(key):
                    raise SignatureError("包内公钥与软件源身份不一致")
            verify_detached(bundle, signature, key)
            fingerprint = public_key_der_sha256(key)
        except SignatureError as exc:
            log_utils.log_event(
                self.logger,
                logging.WARNING,
                "package_signature_failed",
                reason=str(exc),
                persist=True,
            )
            raise HubError("安装包签名校验失败，请检查签名、公钥和包内容。",
                           code="INVALID_PLUGIN_PACKAGE", status_code=400) from exc
        if trusted_source_key is None and signer_key is not None and not developer_mode and fingerprint != self._key_fingerprint(self.public_key):
            log_utils.log_event(self.logger, logging.WARNING, "package_install_blocked", reason="third_party_requires_developer_mode")
            raise HubError("请先开启开发者模式，再安装第三方签名插件。",
                           code="DEVELOPER_MODE_REQUIRED", status_code=403)
        return ("official" if fingerprint == self._publisher_fingerprint() else "thirdParty"), fingerprint

    def _check_install_target_requirements(
        self,
        manifest: dict[str, Any],
        *,
        hub_version: str | None = None,
    ) -> None:
        package_id = manifest["id"]
        if extension := manifest.get("extension"):
            if package_id in (*RESERVED_FIRST_PARTY_PROJECTION_IDS, "pluginhub", "plugin-hub", "communitystore", "www") or (
                manifest["pluginId"] in (11002, *RESERVED_FIRST_PARTY_PROJECTION_IDS.values())
            ):
                raise HubError("插件与内置入口的标识冲突。", code="PLUGIN_RESOURCE_CONFLICT", status_code=409)
            effective_hub_version = hub_version if hub_version is not None else HUB_VERSION
            if compare_semver(effective_hub_version, extension["minHubVersion"]) < 0:
                raise HubError(f"此插件需要 Hub {extension['minHubVersion']} 或更高版本。",
                               code="PLUGIN_INCOMPATIBLE", status_code=409)
            if self.execute_system and extension["architecture"] == "linux-arm64" and (
                sys.platform != "linux" or platform.machine().lower() not in ("aarch64", "arm64")
            ):
                raise HubError("此插件需要 Linux ARM64。", code="PLUGIN_INCOMPATIBLE", status_code=409)

    def _load_installed_state_checked(self, manifest: dict[str, Any], fingerprint: str | None) -> dict[str, Any] | None:
        package_id = manifest["id"]
        state_file = self.state_dir / f"{package_id}.json"
        if not state_file.exists() and not state_file.is_symlink():
            return None
        state = self._read_state_file(state_file)
        previous_manifest = validate_manifest(state.get("manifest"))
        if previous_manifest["id"] != package_id or state.get("managed") is not True:
            raise HubError(f"Invalid managed plugin state for {package_id!r}")
        installed_status, installed_fingerprint = self.installed_signer(state)
        if fingerprint != installed_fingerprint or (fingerprint is None and installed_status != "unsigned"):
            raise HubError("无法确认与已安装插件的签名一致。如需更换，请先卸载当前插件。",
                           code="PLUGIN_SIGNER_MISMATCH", status_code=409)
        return state

    @staticmethod
    def _combine_baseline(
        previous_state: dict[str, Any] | None,
        retained: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        pm = previous_state["manifest"] if previous_state else None
        ret_ver = retained.get("highestVersion") if retained else None
        if pm and ret_ver:
            pm_ver = pm["version"]
            pm_dv = pm.get("dataVersion")
            ret_dv = retained.get("dataVersion") if retained else None
            cmp = compare_semver(pm_ver, ret_ver)
            highest_ver = pm_ver if cmp >= 0 else ret_ver
            dv_candidates = [v for v in (pm_dv, ret_dv) if type(v) is int and v >= 1]
            eff_dv = max(dv_candidates) if dv_candidates else None
            if cmp > 0:
                explicit = type(pm_dv) is int and pm_dv >= 1
            elif cmp < 0:
                explicit = bool(retained.get("dataVersionExplicit")) if retained else False
            else:
                explicit = (type(pm_dv) is int and pm_dv >= 1) or bool(retained and retained.get("dataVersionExplicit"))
            return {"highestVersion": highest_ver, "dataVersion": eff_dv, "dataVersionExplicit": explicit}
        if pm:
            pm_dv = pm.get("dataVersion")
            return {
                "highestVersion": pm["version"],
                "dataVersion": pm_dv if type(pm_dv) is int and pm_dv >= 1 else None,
                "dataVersionExplicit": type(pm_dv) is int and pm_dv >= 1,
            }
        if retained and ret_ver:
            ret_dv = retained.get("dataVersion")
            return {
                "highestVersion": ret_ver,
                "dataVersion": ret_dv if type(ret_dv) is int and ret_dv >= 1 else None,
                "dataVersionExplicit": bool(retained.get("dataVersionExplicit")),
            }
        return None

    def evaluate_install_compatibility(
        self,
        manifest: dict[str, Any],
        fingerprint: str | None,
        *,
        channel: str = "manual",
        source_id: str | None = None,
        clean_mode: str = "none",
        hub_version: str | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if not isinstance(clean_mode, str) or clean_mode not in VALID_CLEAN_MODES:
            raise HubError(f"Invalid cleanMode: {clean_mode!r}")
        self._check_install_target_requirements(manifest, hub_version=hub_version)
        package_id = manifest["id"]
        previous_state = self._load_installed_state_checked(manifest, fingerprint)
        previous_source = self.installed_source(previous_state) if previous_state else None
        if source_id and previous_source and previous_source != source_id:
            raise HubError("此插件已绑定其他来源。如需切换，请先卸载当前版本。",
                           code="PLUGIN_SOURCE_MISMATCH", status_code=409)

        installed_version = previous_state["manifest"]["version"] if previous_state else None
        if channel == "online" and installed_version is not None:
            if compare_semver(manifest["version"], installed_version) < 0:
                raise HubError(
                    f"已安装版本 {installed_version} 高于待安装版本 {manifest['version']}，在线软件源不允许降级。",
                    code="PLUGIN_DOWNGRADE", status_code=409,
                )

        required_clean_mode = self._watermark_reset_clean_mode(package_id)
        clean_resets = clean_mode == "all" or (clean_mode == "config" and required_clean_mode == "config")

        if clean_resets:
            baseline = None
        else:
            retained = self._read_retained_record(package_id)
            retained_path = self.retained_dir / f"{package_id}.json"
            if (retained is None and (retained_path.exists() or retained_path.is_symlink())
                    and self._has_watermark_scoped_content(package_id)):
                raise HubError(
                    "插件留存数据的版本记录损坏，无法安全判断兼容性。请修复记录或先确认清理对应配置和数据。",
                    code="PLUGIN_DATA_INCOMPATIBLE", status_code=409,
                )
            if previous_state is None and retained is not None and not self._has_watermark_scoped_content(package_id):
                self._prune_or_update_retained_after_clean(package_id)
                retained = None
            baseline = self._combine_baseline(previous_state, retained)

        target_ver = manifest["version"]
        target_dv = manifest.get("dataVersion")
        target_explicit = type(target_dv) is int and target_dv >= 1
        target_eff_dv = target_dv if target_explicit else 1
        target_min_dv = manifest.get("minDataVersion", 1) if target_explicit else 1

        is_downgrade = False
        if baseline is None:
            status = "compatible"
            message = ""
        else:
            is_downgrade = compare_semver(target_ver, baseline["highestVersion"]) < 0
            stored_dv = baseline["dataVersion"]
            stored_explicit = bool(baseline["dataVersionExplicit"])
            from_ver = installed_version or baseline["highestVersion"]
            if not is_downgrade:
                stored_eff = stored_dv if stored_dv is not None else 1
                if stored_eff > target_eff_dv:
                    status = "incompatible_data_newer"
                    message = (
                        f"设备留存数据版本（v{stored_eff}）高于插件 {target_ver} 支持的最高版本（v{target_eff_dv}），"
                        "请先清理对应插件数据后再安装。"
                    )
                elif stored_eff < target_min_dv:
                    status = "incompatible_data_too_old"
                    message = (
                        f"设备留存数据版本（v{stored_eff}）低于插件 {target_ver} 要求的最早兼容版本（v{target_min_dv}），"
                        "请先安装过渡版本升级数据，或清理对应插件数据后重装。"
                    )
                else:
                    status = "compatible"
                    message = ""
            else:
                if not stored_explicit or not target_explicit:
                    status = "incompatible_undeclared_downgrade"
                    message = (
                        f"当前数据来源版本（{from_ver}）或待安装版本（{target_ver}）未声明数据格式版本，"
                        "无法确认降级兼容性。请先清理对应插件数据后再安装。"
                    )
                elif (stored_dv or 1) > target_eff_dv:
                    status = "incompatible_data_newer"
                    message = (
                        f"设备留存数据版本（v{stored_dv}）高于插件 {target_ver} 支持的最高版本（v{target_eff_dv}），"
                        "请先清理对应插件数据后再安装。"
                    )
                elif (stored_dv or 1) < target_min_dv:
                    status = "incompatible_data_too_old"
                    message = (
                        f"设备留存数据版本（v{stored_dv}）低于插件 {target_ver} 要求的最早兼容版本（v{target_min_dv}），"
                        "请先清理对应插件数据后重装。"
                    )
                else:
                    status = "compatible_downgrade"
                    message = (
                        f"将从 {from_ver} 降级至 {target_ver}；数据格式版本兼容（v{target_eff_dv}），将保留当前配置与数据。"
                    )

        incompatible = status.startswith("incompatible_")
        compat = {
            "status": status,
            "isDowngrade": is_downgrade,
            "installedVersion": installed_version,
            "highestRecordedVersion": baseline["highestVersion"] if baseline else None,
            "storedDataVersion": baseline["dataVersion"] if baseline else None,
            "storedDataVersionExplicit": bool(baseline["dataVersionExplicit"]) if baseline else False,
            "targetDataVersion": target_dv if target_explicit else None,
            "targetMinDataVersion": target_min_dv if target_explicit else None,
            "requiredCleanMode": required_clean_mode if incompatible else "none",
            "cleanTargetPaths": self._resolve_clean_targets(package_id, required_clean_mode) if incompatible else [],
            "message": message,
        }
        return previous_state, compat

    def check_install_identity(self, manifest: dict[str, Any], fingerprint: str | None) -> dict[str, Any] | None:
        previous_state, compat = self.evaluate_install_compatibility(manifest, fingerprint, channel="manual")
        if compat["status"].startswith("incompatible_"):
            raise HubError(compat["message"], code="PLUGIN_DATA_INCOMPATIBLE", status_code=409)
        return previous_state

    def install_artifact(
        self,
        bundle_path: Path,
        signature_path: Path | None,
        *,
        package_id: str,
        clean_mode: str = "none",
        expected_sha256: str | None = None,
        expected_version: str | None = None,
        signer_key: Path | None = None,
        developer_mode: bool = False,
        confirmed_unsigned_version: str | None = None,
        source_id: str | None = None,
        source_name: str | None = None,
        trusted_source_key: Path | None = None,
        channel: str = "manual",
        force_data_incompatible: bool = False,
    ) -> dict[str, Any]:
        """Verify and install a bundle under the caller's deployment lock."""
        if not isinstance(clean_mode, str) or clean_mode not in VALID_CLEAN_MODES:
            raise HubError(f"Invalid cleanMode: {clean_mode!r}")
        if force_data_incompatible:
            if channel != "manual" or not developer_mode:
                raise HubError(
                    "仅在开启开发者模式的手动安装下，才允许忽略数据版本不兼容。",
                    code="DEVELOPER_MODE_REQUIRED",
                    status_code=403,
                )
            if clean_mode != "none":
                raise HubError(
                    "不能同时选择清理数据与强制保留数据安装。",
                    code="INVALID_REQUEST",
                    status_code=400,
                )
        if expected_sha256 is not None and sha256_digest(bundle_path) != expected_sha256:
            raise HubError("Bundle SHA-256 mismatch")
        signature_status, signer_fingerprint = self.verify_package_signer(
            bundle_path, signature_path, signer_key, developer_mode=developer_mode, trusted_source_key=trusted_source_key,
        )

        op_id = f"{int(time.time() * 1000)}-{os.getpid()}"
        staging_root = self.hub_root / "staging"
        backups_root = self.hub_root / "backups"
        _mkdir_traversable(staging_root, 0o700)
        _mkdir_traversable(backups_root, 0o700)
        staging_dir = staging_root / op_id
        backup_dir = backups_root / op_id
        staging_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
        for priv_dir in (staging_root, backups_root, staging_dir, backup_dir):
            if not priv_dir.is_symlink():
                try:
                    os.chmod(priv_dir, 0o700)
                except OSError:
                    pass

        preserve_backup_on_abort = False
        try:
            try:
                extract_verified_bundle(bundle_path, staging_dir)
                raw_manifest = json.loads((staging_dir / "manifest.json").read_text(encoding="utf-8"))
                manifest = validate_manifest(raw_manifest, for_install=True)
            except (OSError, json.JSONDecodeError, SignatureError) as exc:
                raise HubError(f"Invalid bundle manifest or payload: {exc}") from exc

            if manifest["id"] != package_id or (expected_version is not None and manifest["version"] != expected_version):
                raise HubError("Catalog package identity does not match bundle manifest")
            state_file = self.state_dir / f"{package_id}.json"
            required_clean_mode = self._watermark_reset_clean_mode(package_id)
            clean_resets = clean_mode == "all" or (clean_mode == "config" and required_clean_mode == "config")
            previous_state, compat = self.evaluate_install_compatibility(
                manifest,
                signer_fingerprint,
                channel=channel,
                source_id=source_id,
                clean_mode=clean_mode,
            )
            if compat["status"].startswith("incompatible_") and not force_data_incompatible:
                raise HubError(compat["message"], code="PLUGIN_DATA_INCOMPATIBLE", status_code=409)
            previous_source = self.installed_source(previous_state) if previous_state else None
            manual_origin = "official" if signer_fingerprint and signer_fingerprint == self._key_fingerprint(self.public_key) else "manual"
            if (signature_status == "unsigned" and previous_state is not None
                    and confirmed_unsigned_version != previous_state["manifest"]["version"]):
                raise HubError("覆盖未签名插件前，须重新预览并确认覆盖风险。",
                               code="UNSIGNED_OVERWRITE_CONFIRM_REQUIRED", status_code=409)

            required_items = (
                "runtime",
                "ui",
                "icon",
                f"config/{manifest['service']}",
                f"config/{manifest['nginx']}",
            )
            for item in required_items:
                if not (staging_dir / item).exists():
                    raise HubError(f"Bundle missing required entry: {item}")

            try:
                current_reg = self.registry.load()
                self._check_package_resources(manifest, previous_state, current_reg,
                                              developer_package=signature_status != "official")
                self.registry.check_conflicts(
                    current_reg, manifest["id"], manifest["pluginId"], manifest["port"]
                )
            except RegistryError as exc:
                raise HubError(str(exc)) from exc

            self._ensure_clean_targets_not_in_use(manifest["id"], clean_mode)

            release_root = self._host(manifest["paths"]["releaseRoot"])
            release_dir = release_root / "releases" / f"{manifest['version']}-{op_id}"
            current_link = release_root / "current"
            ui_key = manifest["paths"]["uiKey"]
            ui_target = self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui")
            www_link = self._host(f"/data/plugin/www/{self.user_id}/{ui_key}")
            ui_cache = self.ui_cache_dir / manifest["id"]
            icon_target = self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}")
            service_target = self._host(f"/etc/systemd/system/{manifest['service']}")
            nginx_target = self._host(f"/etc/nginx/conf.d/luci/{manifest['nginx']}")
            hub_current = self.hub_root / "current"
            hub_restore_unit = self._host(f"/etc/systemd/system/{HUB_RESTORE_UNIT_NAME}")
            will_update_hub_current = not _is_same_dir(hub_current / "hub", HUB_PACKAGE_DIR)

            tracked = {
                "ui": ui_target,
                "www": www_link,
                "ui_cache": ui_cache,
                "icon": icon_target,
                "service": service_target,
                "nginx": nginx_target,
                "current": current_link,
                "state": state_file,
                "retained_state": self.retained_dir / f"{package_id}.json",
                "retained_icon": self.retained_dir / f"{package_id}.png",
                "hub_restore_unit": hub_restore_unit,
            }
            if will_update_hub_current:
                tracked["hub_current"] = hub_current
            if manifest.get("entry"):
                tracked["installed_icon"] = self.hub_root / "installed-icons" / f"{package_id}.png"
            had_existing: dict[str, bool] = {}
            prev_native_projected = bool(
                clean_mode == "none"
                and previous_state
                and previous_state.get("userId") in (self.uid_num, self.user_id)
                and previous_state.get("nativeProjected") is True
            )
            for key, path in tracked.items():
                had_existing[key] = path.exists() or path.is_symlink()
                if had_existing[key]:
                    _replace_tree_or_file(path, backup_dir / key, snapshot=True)

            clean_targets = [
                (posix_p, self._verify_safe_clean_target(posix_p))
                for posix_p in self._resolve_clean_targets(manifest["id"], clean_mode)
            ]
            clean_backups: list[tuple[Path, Path]] = []
            cleaned_posix: list[str] = []

            created_gateway_paths: list[Path] = []
            created_hub_release: Path | None = None
            new_service_started = False
            registry_change = None
            was_hub_restore_enabled = (
                self._unit_query("is-enabled", HUB_RESTORE_UNIT_NAME)
                if had_existing["hub_restore_unit"]
                else False
            )
            was_service_enabled = (
                self._unit_query("is-enabled", manifest["service"])
                if had_existing["service"]
                else False
            )
            hub_restore_enabled_here = False
            service_enabled_here = False
            failure_stage = "prepare_files"
            service_started_at = 0

            try:
                if clean_targets:
                    if had_existing["service"]:
                        self._stop_and_confirm_service_stopped(manifest["service"])
                        self._ensure_clean_targets_not_in_use(manifest["id"], clean_mode)
                    for idx, (posix_p, host_p) in enumerate(clean_targets):
                        if host_p.is_symlink():
                            raise HubError(f"Refusing symlink in clean target path: {posix_p}")
                        if host_p.exists():
                            bak_p = backup_dir / "clean_targets" / str(idx)
                            _replace_tree_or_file(host_p, bak_p, snapshot=True)
                            clean_backups.append((host_p, bak_p))
                            _remove_path(host_p)
                            cleaned_posix.append(posix_p)

                created_hub_release = self._deploy_hub_restore_runtime(op_id, pending_manifest=manifest)

                _replace_tree_or_file(staging_dir / "runtime", release_dir)
                failure_stage = "install_requirements"
                self._install_requirements(staging_dir, manifest, release_dir)
                failure_stage = "prepare_files"
                _replace_tree_or_file(staging_dir / "ui", ui_cache)
                _replace_tree_or_file(staging_dir / "ui", ui_target)
                _link_or_copy_dir(ui_target, www_link)
                _replace_tree_or_file(staging_dir / "icon", icon_target)
                if "installed_icon" in tracked:
                    _replace_tree_or_file(staging_dir / "icon", tracked["installed_icon"])
                if icon_target.is_file() and not icon_target.is_symlink():
                    try:
                        os.chmod(icon_target, 0o644)
                    except OSError:
                        pass

                svc_content = self._render_template(
                    (staging_dir / "config" / manifest["service"]).read_text(encoding="utf-8"),
                ).replace("__INSTALL_STATE_FILE__", "/" + state_file.relative_to(self.root).as_posix()).replace("\r\n", "\n")
                svc_content = _inject_plugin_log_dir_env(
                    manifest["id"],
                    svc_content,
                    manifest=manifest,
                    signature_status=signature_status,
                )
                nginx_content = self._render_template(
                    (staging_dir / "config" / manifest["nginx"]).read_text(encoding="utf-8"),
                ).replace("\r\n", "\n")
                _atomic_write_file_bytes(service_target, svc_content.encode("utf-8"), mode=0o644)
                _atomic_write_file_bytes(
                    nginx_target,
                    nginx_content.encode("utf-8"),
                    mode=0o644,
                )

                _link_or_copy_dir(release_dir, current_link)
                self._ensure_plugin_gateway_credentials(release_root, created_gateway_paths)

                failure_stage = "validate_nginx"
                self._run_cmd(["nginx", "-t"])
                failure_stage = "enable_services"
                self._run_cmd(["systemctl", "daemon-reload"])
                self._run_cmd(["systemctl", "enable", HUB_RESTORE_UNIT_NAME])
                hub_restore_enabled_here = True
                self._run_cmd(["systemctl", "enable", manifest["service"]])
                service_enabled_here = True
                new_service_started = True
                service_started_at = int(time.time())
                failure_stage = "start_service"
                self._run_cmd(["systemctl", "restart", manifest["service"]])
                failure_stage = "reload_nginx"
                self._run_cmd(["systemctl", "reload", "nginx"])
                failure_stage = "health_check"
                if self.execute_system:
                    if not manifest.get("entry"):
                        self._wait_health(f"http://127.0.0.1:{manifest['port']}{manifest['healthPath']}")
                    if socket_bridge_enabled(manifest):
                        self._wait_unix_socket_health(
                            self._host(plugin_socket_path(package_id)), manifest['healthPath'] if manifest.get('entry') else '/healthz'
                        )

                failure_stage = "publish_installation"
                registry_change = self.registry.publish_plugin(
                    manifest, self.user_id, remove=self.community_only, expected=current_reg.get(package_id),
                )
                state_payload = {
                    "managed": True,
                    "signatureStatus": signature_status,
                    "signerFingerprint": signer_fingerprint,
                    "sourceId": source_id or previous_source or manual_origin,
                    "sourceName": source_name or (previous_state or {}).get("sourceName"),
                    "installedAt": int(time.time()),
                    "userId": self.user_id,
                    "manifest": manifest,
                    "release": str(release_dir),
                    "nativeProjected": prev_native_projected,
                }
                atomic_write_json(state_file, state_payload, mode=0o600)
                icon_file = staging_dir / "icon"
                icon_bytes = (
                    icon_file.read_bytes()
                    if icon_file.is_file() and not icon_file.is_symlink()
                    else None
                )
                reset_wm = clean_resets or (
                    previous_state is None and not self._has_watermark_scoped_content(package_id)
                )
                self._write_retained_record(
                    package_id,
                    manifest,
                    source_id=state_payload["sourceId"],
                    source_name=state_payload["sourceName"],
                    signature_status=signature_status,
                    signer_fingerprint=signer_fingerprint,
                    reset_watermark=reset_wm,
                    icon_bytes=icon_bytes,
                )
                self.sync_native_projections()
            except Exception as exc:
                # Keep the backup until every rollback step has completed.
                # If restoring itself fails (for example ENOSPC), an operator
                # must still be able to recover the original files.
                preserve_backup_on_abort = True
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "plugin_install_failed",
                    stage=failure_stage,
                    plugin=manifest["id"],
                    version=manifest["version"],
                    channel=channel,
                    clean_mode=clean_mode,
                    exc_type=type(exc).__name__,
                    error=str(exc),
                    persist=True,
                )
                if new_service_started:
                    # Confirm the running new service is stopped BEFORE touching program files
                    try:
                        self._stop_and_confirm_service_stopped(manifest["service"])
                    except Exception as stop_exc:
                        raise HubError(
                            f"Installation failed ({exc}), and rollback was aborted because "
                            f"{manifest['service']} could not be confirmed stopped ({stop_exc}); "
                            f"current program and user data were preserved to prevent concurrent writers; "
                            f"backup retained at {backup_dir}", code="ROLLBACK_INCOMPLETE", status_code=500,
                        ) from exc
                if (self.execute_system and new_service_started and previous_state is None
                        and signer_fingerprint and not had_existing["service"]):
                    # Once stopped, preserve a few startup records from this verified,
                    # exact service identity before its managed state disappears.
                    try:
                        from .diagnostics_v2 import record_initial_install_failure
                        record_initial_install_failure(self.logger, package_id, manifest["service"], service_started_at)
                    except Exception:
                        pass  # Diagnostics must never obstruct rollback.
                failed: dict[str, str] = {}

                def recover(label: str, action: Callable, *args, **kwargs) -> bool:
                    try:
                        action(*args, **kwargs)
                    except Exception as error:
                        failed[label] = str(error)
                        return False
                    return True

                if self.execute_system:
                    if service_enabled_here and (not had_existing["service"] or not was_service_enabled):
                        recover("disable plugin", self._run_cmd, ["systemctl", "disable", manifest["service"]])
                    if hub_restore_enabled_here and (not had_existing["hub_restore_unit"] or not was_hub_restore_enabled):
                        recover("disable restore unit", self._run_cmd, ["systemctl", "disable", HUB_RESTORE_UNIT_NAME])
                for key, path in tracked.items():
                    if had_existing[key]:
                        recover(key, _replace_tree_or_file, backup_dir / key, path, snapshot=True)
                    else:
                        recover(key, _remove_path, path)
                data_restored = True
                for host_p, bak_p in reversed(clean_backups):
                    if not recover(str(host_p), _replace_tree_or_file, bak_p, host_p, snapshot=True):
                        data_restored = False
                # A failed pointer/state restore may still reference the candidate.
                if not {"current", "state"}.intersection(failed):
                    recover("plugin release", _remove_path, release_dir)
                if created_hub_release is not None and "hub_current" not in failed:
                    recover("hub release", _remove_path, created_hub_release)
                for gw_path in reversed(created_gateway_paths):
                    recover(str(gw_path), _remove_path, gw_path)
                if registry_change is not None:
                    previous, published = registry_change
                    recover("registry", self.registry.restore_plugin_entry, package_id, previous, expected=published)
                if "state" not in failed:
                    recover("native projections", self.sync_native_projections)
                if self.execute_system:
                    unit_reloaded = recover("daemon-reload", self._run_cmd, ["systemctl", "daemon-reload"])
                    if (had_existing["service"] and data_restored and unit_reloaded
                            and not {"current", "state", "service"}.intersection(failed)):
                        recover("restart plugin", self._run_cmd, ["systemctl", "restart", manifest["service"]])
                    if "nginx" not in failed and recover("nginx validation", self._run_cmd, ["nginx", "-t"]):
                        recover("reload nginx", self._run_cmd, ["systemctl", "reload", "nginx"])
                if failed:
                    detail = "; ".join(f"{step}: {reason}" for step, reason in failed.items())
                    raise HubError(
                        f"Installation failed ({exc}); rollback incomplete ({detail}); backup retained at {backup_dir}",
                        code="ROLLBACK_INCOMPLETE", status_code=500,
                    ) from exc
                preserve_backup_on_abort = False
                if isinstance(exc, HubError):
                    raise
                raise HubError(f"Installation failed and was rolled back: {exc}") from exc

            # Publication is committed. Once an old release has been pruned it cannot
            # be rolled back to; housekeeping failures must not undo a healthy install.
            releases_to_prune = [(release_root / "releases", (release_dir, current_link))]
            if created_hub_release is not None:
                releases_to_prune.append((
                    self.hub_root / "releases", (created_hub_release, hub_current, HUB_PACKAGE_DIR.parent),
                ))
            for directory, active_paths in releases_to_prune:
                cleanup_error = None
                try:
                    keep = {path.resolve() for path in active_paths}
                    for child in directory.iterdir():
                        try:
                            if child.resolve() not in keep:
                                _remove_path(child)
                        except (OSError, RuntimeError) as error:
                            cleanup_error = error
                except (OSError, RuntimeError) as error:
                    cleanup_error = error
                if cleanup_error is not None:
                    log_utils.log_event(self.logger, logging.WARNING, "superseded_release_cleanup_failed",
                                        plugin=package_id, error=str(cleanup_error))
            log_utils.log_event(
                self.logger,
                logging.INFO,
                "plugin_install_ok",
                plugin=manifest["id"],
                version=manifest["version"],
                origin=signature_status,
                channel=channel,
                clean_mode=clean_mode,
                persist=True,
            )
            return {
                "ok": True,
                "id": manifest["id"],
                "version": manifest["version"],
                "cleanMode": clean_mode,
                "cleanedPaths": cleaned_posix,
                "nativeProjected": prev_native_projected,
            }
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
            if not preserve_backup_on_abort:
                shutil.rmtree(backup_dir, ignore_errors=True)

    @staticmethod
    def _read_state_file(state_file: Path) -> dict[str, Any]:
        raw = read_regular_file_bytes(state_file, max_bytes=1024 * 1024)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Plugin state root must be a JSON object")
        return parsed

    def uninstall(self, package_id: str, *, clean_mode: str = "none") -> dict[str, Any]:
        if not isinstance(clean_mode, str) or clean_mode not in VALID_CLEAN_MODES:
            raise HubError(f"Invalid cleanMode: {clean_mode!r}")
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}")
        state_file = self.state_dir / f"{package_id}.json"
        if state_file.is_symlink() or not state_file.is_file():
            raise HubError(f"Plugin {package_id!r} is not managed by Plugin Hub")
        try:
            state = self._read_state_file(state_file)
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError) as exc:
            raise HubError(f"Invalid plugin state for {package_id!r}: {exc}") from exc
        manifest = validate_manifest(state.get("manifest"))
        if manifest["id"] != package_id:
            raise HubError(f"Plugin state manifest id mismatch for {package_id!r}")
        release_root = self._host(manifest["paths"]["releaseRoot"])
        if release_root.is_symlink():
            raise HubError("Managed releaseRoot must not be a symlink")
        raw_releases_root = release_root / "releases"
        if raw_releases_root.is_symlink():
            raise HubError("Managed releases directory must not be a symlink")
        releases_root = raw_releases_root.resolve()
        try:
            releases_root.relative_to(release_root.resolve())
        except ValueError as exc:
            raise HubError("Managed releases directory is outside plugin releaseRoot") from exc
        release_dir = Path(str(state.get("release", ""))).resolve()
        try:
            release_dir.relative_to(releases_root)
        except ValueError as exc:
            raise HubError("Managed release path is outside plugin releaseRoot") from exc

        ui_key = manifest["paths"]["uiKey"]
        cleanup_paths = [
            self._host(f"/etc/nginx/conf.d/luci/{manifest['nginx']}"),
            self._host(f"/etc/systemd/system/{manifest['service']}"),
            self._host(f"/data/plugin/www/{self.user_id}/{ui_key}"),
            self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui"),
            self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}"),
            self.ui_cache_dir / manifest["id"],
            self.hub_root / "installed-icons" / f"{package_id}.png",
            release_root / "current",
            release_root / "native-access.json",
            release_root / "gateway-proxy-token",
        ]
        for path in [*cleanup_paths, raw_releases_root, state_file]:
            self._verify_managed_parent(path)

        clean_targets = [
            (posix_p, self._verify_safe_clean_target(posix_p))
            for posix_p in self._resolve_clean_targets(manifest["id"], clean_mode, manifest=manifest)
        ]
        self._ensure_clean_targets_not_in_use(manifest["id"], clean_mode, manifest=manifest)

        if clean_targets and self._engine_container_name(manifest["id"], manifest=manifest):
            was_service_active = self._unit_query("is-active", manifest["service"])
            self._stop_and_confirm_service_stopped(manifest["service"])
            try:
                self._ensure_clean_targets_not_in_use(manifest["id"], clean_mode, manifest=manifest)
            except Exception:
                if was_service_active:
                    self._run_cmd_best_effort(["systemctl", "restart", manifest["service"]])
                raise

        required_clean_mode = self._watermark_reset_clean_mode(package_id, manifest=manifest)
        clean_resets = clean_mode == "all" or (clean_mode == "config" and required_clean_mode == "config")
        existing_retained = self._read_retained_record(package_id)
        installed_icon = self.hub_root / "installed-icons" / f"{package_id}.png"
        www_icon = self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}")
        icon_bytes: bytes | None = None
        for cand_icon in (installed_icon, www_icon):
            if cand_icon.is_file() and not cand_icon.is_symlink():
                try:
                    raw_icon = cand_icon.read_bytes()
                    if len(raw_icon) <= 2 * 1024 * 1024:
                        icon_bytes = raw_icon
                        break
                except OSError:
                    pass

        already_absent = False
        service_path = self._host(f"/etc/systemd/system/{manifest['service']}")
        if self.execute_system and not service_path.exists() and not service_path.is_symlink():
            probe = subprocess.run(
                ["systemctl", "show", manifest["service"], "--property=LoadState", "--property=ActiveState"],
                capture_output=True, text=True, check=False, timeout=5,
            )
            properties = set(probe.stdout.splitlines())
            already_absent = (probe.returncode == 0 and "LoadState=not-found" in properties
                              and "ActiveState=inactive" in properties)
        if not already_absent:
            self._run_cmd(["systemctl", "disable", "--now", manifest["service"]])

        for path in cleanup_paths:
            _remove_path(path)
        if raw_releases_root.is_symlink():
            raise HubError("Managed releases directory must not be a symlink")
        if raw_releases_root.is_dir():
            shutil.rmtree(raw_releases_root)
        # Pre-online Hub releases copied every ZIP into the deployed catalog. Never
        # modify a separate release/source catalog supplied by a CLI operator.
        deployed_catalog = self.hub_root / "catalog"
        legacy_bundles = deployed_catalog / "bundles"
        if legacy_bundles.is_dir() and not legacy_bundles.is_symlink() and not deployed_catalog.is_symlink():
            self._verify_managed_parent(legacy_bundles)
            prefix = f"{package_id}-"
            for suffix in (".bundle.zip", ".bundle.zip.sig", ".mihub"):
                for path in legacy_bundles.glob(f"{prefix}*{suffix}"):
                    version = path.name[len(prefix):-len(suffix)]
                    if SEMVER_RE.fullmatch(version):
                        path.unlink()

        cleaned_posix: list[str] = []
        for posix_p, host_p in clean_targets:
            if host_p.is_symlink():
                raise HubError(f"Refusing symlink in clean target path: {posix_p}")
            if host_p.exists():
                _remove_path(host_p)
                cleaned_posix.append(posix_p)

        self.registry.remove_plugin(manifest["id"], expected_id=manifest["pluginId"])
        _remove_path(state_file)
        lifecycle_cfg = resolve_manifest_lifecycle(manifest, plugin_id=package_id)
        for state_suffix in lifecycle_cfg["uninstallStateSuffixes"]:
            state_file.with_suffix(state_suffix).unlink(missing_ok=True)
        residual_after = self._inspect_residual_data(package_id, retained=existing_retained)
        if residual_after["present"]:
            sig_status, sig_fp = self.installed_signer(state)
            self._write_retained_record(
                package_id,
                manifest,
                source_id=self.installed_source(state),
                source_name=state.get("sourceName"),
                signature_status=sig_status,
                signer_fingerprint=sig_fp,
                clear_watermark=clean_resets,
                existing_retained=existing_retained,
                icon_bytes=icon_bytes,
            )
        else:
            self._remove_retained_files(package_id)
        self.sync_native_projections()
        self._deploy_hub_restore_runtime(f"uninstall-{package_id}")

        self._run_cmd(["systemctl", "daemon-reload"])
        self._run_cmd(["nginx", "-t"])
        self._run_cmd(["systemctl", "reload", "nginx"])
        if clean_mode == "all" and resolve_manifest_logging(manifest, plugin_id=package_id)["persistent"]:
            log_utils.cleanup_service_logs(self.hub_root / "logs", [package_id], stop_at=self.root)
        self._emit_plugin_lifecycle(package_id, "uninstalled")
        log_utils.log_event(
            self.logger,
            logging.INFO,
            "plugin_uninstall_ok",
            plugin=package_id,
            clean_mode=clean_mode,
            persist=True,
        )
        return {
            "ok": True,
            "id": package_id,
            "cleanMode": clean_mode,
            "cleanedPaths": cleaned_posix,
            "dataPreserved": True,
        }

    def clean_uninstalled_data(self, package_id: str, *, clean_mode: str = "config") -> dict[str, Any]:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
        if not isinstance(clean_mode, str) or clean_mode not in ("config", "all"):
            raise HubError(f"Invalid cleanMode: {clean_mode!r}", code="INVALID_REQUEST", status_code=400)
        state_file = self.state_dir / f"{package_id}.json"
        if state_file.is_symlink() or state_file.is_file():
            raise HubError(
                f"插件 {package_id} 当前仍处于已安装状态，请通过卸载弹窗执行清理。",
                code="PLUGIN_INSTALLED",
                status_code=409,
            )
        inv = self.inventory()
        if package_id in inv and not inv[package_id].get("managed"):
            raise HubError(
                f"插件 {package_id} 由外部渠道安装，暂不支持在本中心清理数据。",
                code="PLUGIN_NOT_MANAGED",
                status_code=409,
            )
        clean_targets = [
            (posix_p, self._verify_safe_clean_target(posix_p))
            for posix_p in self._resolve_clean_targets(package_id, clean_mode)
        ]
        self._ensure_clean_targets_not_in_use(package_id, clean_mode)
        cleaned_posix: list[str] = []
        for posix_p, host_p in clean_targets:
            if host_p.is_symlink():
                raise HubError(f"Refusing symlink in clean target path: {posix_p}")
            if host_p.exists():
                _remove_path(host_p)
                cleaned_posix.append(posix_p)
        retained_manifest = self._manifest_for_plugin(package_id)
        self._prune_or_update_retained_after_clean(package_id)
        if clean_mode == "all" and resolve_manifest_logging(retained_manifest, plugin_id=package_id)["persistent"]:
            log_utils.cleanup_service_logs(self.hub_root / "logs", [package_id], stop_at=self.root)
        self._emit_plugin_lifecycle(package_id, "uninstalled")
        log_utils.log_event(
            self.logger,
            logging.INFO,
            "plugin_clean_data_ok",
            plugin=package_id,
            clean_mode=clean_mode,
            persist=True,
        )
        return {
            "ok": True,
            "id": package_id,
            "cleanMode": clean_mode,
            "cleanedPaths": cleaned_posix,
            "dataPreserved": True,
            "residualData": self._inspect_residual_data(package_id),
        }

    def restore_managed(self) -> dict[str, Any]:
        """Re-materialize volatile UI directories, www links, and managed services after NAS reboot without writing .list entries."""
        restored: list[str] = []
        failed: list[dict[str, str]] = []
        state_files = sorted(self.state_dir.glob("*.json")) if self.state_dir.is_dir() else []
        log_utils.log_event(
            self.logger,
            logging.INFO,
            "boot_restore_started",
            user_id=self.user_id,
            state_count=len(state_files),
            persist=True,
        )
        for state_file in state_files:
            try:
                state = self._read_state_file(state_file)
                if state.get("managed") is not True:
                    raise ValueError("Plugin state is not marked managed=True")
                raw_uid = str(state.get("userId") or "").strip()
                norm_uid = (
                    raw_uid
                    if raw_uid.startswith("u")
                    else (f"u{raw_uid}" if raw_uid else "")
                )
                if norm_uid != self.user_id:
                    raise ValueError(
                        f"Plugin state owner {raw_uid!r} does not match {self.user_id!r}"
                    )
                manifest = validate_manifest(state.get("manifest"))
                plugin_id = manifest["id"]
                if plugin_id != state_file.stem:
                    raise ValueError(
                        f"Plugin state id {plugin_id!r} mismatches file {state_file.name!r}"
                    )
                ui_key = manifest["paths"]["uiKey"]
                ui_cache = self.ui_cache_dir / plugin_id
                ui_target = self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui")
                www_link = self._host(f"/data/plugin/www/{self.user_id}/{ui_key}")
                release_root = self._host(manifest["paths"]["releaseRoot"])
                for path in (ui_cache, ui_target, www_link, release_root / "gateway-proxy-token", state_file):
                    self._verify_managed_parent(path)

                if ui_cache.is_dir() and not (ui_target / "index.html").is_file():
                    _replace_tree_or_file(ui_cache, ui_target)
                if ui_target.is_dir() and not www_link.exists():
                    _link_or_copy_dir(ui_target, www_link)
                _, fingerprint = self.installed_signer(state)
                if manifest.get("entry") or (fingerprint and fingerprint == self._key_fingerprint(self.public_key)):
                    self._ensure_plugin_icon_present(manifest)

                # Never upsert managed plugins back into <uid>.list on reboot (even after Hub withdraw removes native-access.json).
                self.registry.remove_plugin(manifest["id"], expected_id=manifest["pluginId"])
                state_dirty = False
                release_root = self._host(manifest["paths"]["releaseRoot"])
                is_bridge = socket_bridge_enabled(manifest)
                will_change_token = is_bridge and self._needs_plugin_gateway_token_provision(release_root)
                needs_restart = bool(state.get("pendingBridgeRestart")) or will_change_token
                if needs_restart and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    state_dirty = True
                # Write-ahead: durably record restart intent BEFORE mutating gateway credentials
                if state_dirty:
                    atomic_write_json(state_file, state, mode=0o600)
                tok_changed = self._ensure_plugin_gateway_credentials(release_root)
                if tok_changed and is_bridge and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    needs_restart = True
                    atomic_write_json(state_file, state, mode=0o600)
                if self.execute_system:
                    if needs_restart:
                        restart_proc = subprocess.run(
                            ["systemctl", "--no-block", "restart", manifest["service"]],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if restart_proc.returncode != 0:
                            err_detail = (restart_proc.stderr or restart_proc.stdout or "").strip()
                            raise HubError(
                                f"systemctl restart {manifest['service']} failed ({restart_proc.returncode})"
                                + (f": {err_detail}" if err_detail else "")
                            )
                        if state.pop("pendingBridgeRestart", None) is not None:
                            atomic_write_json(state_file, state, mode=0o600)
                    else:
                        start_proc = subprocess.run(
                            ["systemctl", "--no-block", "start", manifest["service"]],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if start_proc.returncode != 0:
                            err_detail = (start_proc.stderr or start_proc.stdout or "").strip()
                            raise HubError(
                                f"systemctl start {manifest['service']} failed ({start_proc.returncode})"
                                + (f": {err_detail}" if err_detail else "")
                            )
                restored.append(plugin_id)
            except Exception as exc:
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "boot_restore_plugin_failed",
                    plugin=state_file.stem,
                    exc_type=type(exc).__name__,
                    error=str(exc),
                    persist=True,
                )
                failed.append({"stateFile": state_file.name, "error": str(exc)})
        hub_unit = self._host(f"/etc/systemd/system/{HUB_STORE_UNIT_NAME}")
        if self.execute_system and hub_unit.is_file():
            hub_start_proc = subprocess.run(
                ["systemctl", "--no-block", "start", HUB_STORE_UNIT_NAME],
                capture_output=True,
                text=True,
                check=False,
            )
            if hub_start_proc.returncode != 0:
                err_detail = (hub_start_proc.stderr or hub_start_proc.stdout or "").strip()
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "boot_restore_hub_start_failed",
                    rc=hub_start_proc.returncode,
                    detail=err_detail,
                    persist=True,
                )
                failed.append(
                    {
                        "stateFile": HUB_STORE_UNIT_NAME,
                        "error": f"systemctl start {HUB_STORE_UNIT_NAME} failed ({hub_start_proc.returncode})"
                        + (f": {err_detail}" if err_detail else ""),
                    }
                )
        docker_mount_guard_res: dict[str, Any] | None = None
        if self.execute_system:
            self._replay_persisted_bridge_nat()
            try:
                docker_mount_guard_res = check_and_correct_docker_mount(
                    root=self.root,
                    docker_bin=self._resolve_docker_bin() or DEFAULT_DOCKER_BIN,
                    bridge_nat_replayer=self._replay_persisted_bridge_nat,
                )
            except Exception as exc:
                docker_mount_guard_res = {
                    "status": "error",
                    "restartAttempted": False,
                    "detail": f"挂载守卫执行异常: {type(exc).__name__}",
                }
                log_utils.log_event(
                    self.logger,
                    logging.WARNING,
                    "boot_restore_docker_mount_guard_error",
                    exc_type=type(exc).__name__,
                    persist=True,
                )
            else:
                guard_status = docker_mount_guard_res.get("status")
                if guard_status in (
                    "restarted_once",
                    "restart_failed",
                    "already_attempted_still_degraded",
                    "skipped_pool_unmounted",
                ):
                    level = (
                        logging.ERROR
                        if guard_status in ("restart_failed", "already_attempted_still_degraded")
                        else logging.WARNING
                    )
                    log_utils.log_event(
                        self.logger,
                        level,
                        "boot_restore_docker_mount_guard",
                        guard_status=guard_status,
                        restart_attempted=bool(docker_mount_guard_res.get("restartAttempted")),
                        persist=guard_status != "skipped_pool_unmounted",
                    )
        try:
            self.sync_native_projections()
        except Exception as exc:
            log_utils.log_event(
                self.logger,
                logging.ERROR,
                "boot_restore_projections_failed",
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            failed.append({"stateFile": "native-projections.json", "error": str(exc)})
        res: dict[str, Any] = {"ok": not failed, "restored": restored}
        if docker_mount_guard_res is not None:
            res["dockerMountGuard"] = docker_mount_guard_res
        if failed:
            res["failed"] = failed
        log_utils.log_event(
            self.logger,
            logging.INFO if not failed else logging.ERROR,
            "boot_restore_finished",
            ok=not failed,
            restored_count=len(restored),
            failed_count=len(failed),
            persist=True,
        )
        return res

    def _replay_persisted_bridge_nat(self) -> bool:
        """Idempotently replay persisted opt-in docker0 POSTROUTING MASQUERADE rule on reboot."""
        nat_state_path = self._host(BRIDGE_NAT_STATE_TARGET)
        try:
            st = os.lstat(nat_state_path)
        except FileNotFoundError:
            return True
        except OSError as exc:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="stat_unreadable", exc_type=type(exc).__name__)
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="non_regular_or_symlink")
            return False
        if os.name != "nt" and self.root == Path("/") and st.st_uid != 0:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="non_root_owner")
            return False
        if st.st_size > 16384:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="exceeds_size_limit")
            return False
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            fd = os.open(nat_state_path, flags)
            try:
                raw_bytes = os.read(fd, 16385)
            finally:
                os.close(fd)
            if len(raw_bytes) > 16384:
                return False
            doc = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="parse_failed", exc_type=type(exc).__name__)
            return False
        if not isinstance(doc, dict) or doc.get("enabled") is not True:
            return True
        cidr = validate_rfc1918_ipv4_cidr(doc.get("docker0Cidr") or doc.get("subnet"))
        if not cidr:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_skipped", reason="invalid_rfc1918_cidr")
            return False
        check_cmd = [IPTABLES_BIN, "-t", "nat", "-C", "POSTROUTING", "-s", cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
        add_cmd = [IPTABLES_BIN, "-t", "nat", "-A", "POSTROUTING", "-s", cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
        try:
            chk = subprocess.run(check_cmd, capture_output=True, text=True, check=False)
            if chk.returncode == 0:
                return True
            add_proc = subprocess.run(add_cmd, capture_output=True, text=True, check=False)
            if add_proc.returncode != 0:
                log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_failed", rc=add_proc.returncode)
            return add_proc.returncode == 0
        except OSError as exc:
            log_utils.log_event(self.logger, logging.WARNING, "bridge_nat_replay_failed", exc_type=type(exc).__name__)
            return False

    def _ensure_plugin_icon_present(self, manifest: dict[str, Any]) -> None:
        paths_obj = manifest.get("paths") if isinstance(manifest.get("paths"), dict) else {}
        icon_name = str(paths_obj.get("iconName") or "").strip()
        plugin_id = str(manifest.get("id") or "").strip()
        if not icon_name or not plugin_id:
            return
        icon_target = self._host(f"/data/plugin/www/icon/{icon_name}")
        self._verify_managed_parent(icon_target)
        if icon_target.is_symlink() or icon_target.exists():
            return
        fallback_icon = (self.hub_root / "installed-icons" if manifest.get("entry") else self.catalog_dir / "icons") / f"{plugin_id}.png"
        if not fallback_icon.is_file() or fallback_icon.is_symlink():
            return
        _mkdir_traversable(icon_target.parent, 0o755)
        shutil.copyfile(fallback_icon, icon_target)
        try:
            os.chmod(icon_target, 0o644)
        except OSError:
            pass

    def _load_valid_managed_states(self) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
        states: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        if not self.state_dir.is_dir():
            return states
        for state_file in sorted(self.state_dir.glob("*.json")):
            try:
                state = self._read_state_file(state_file)
                if state.get("managed") is not True:
                    continue
                raw_uid = str(state.get("userId") or "").strip()
                norm_uid = (
                    raw_uid
                    if raw_uid.startswith("u")
                    else (f"u{raw_uid}" if raw_uid else "")
                )
                if norm_uid != self.user_id:
                    continue
                manifest = validate_manifest(state.get("manifest"))
                if manifest["id"] != state_file.stem:
                    continue
                states[manifest["id"]] = (state, manifest)
            except Exception:
                continue
        return states

    def sync_native_projections(self) -> dict[str, Any]:
        """Materialize pinned descriptors and cache installed external launchers for the PC client."""
        if self.native_projections_file.is_symlink():
            raise HubError(f"Refusing symlink native projections file: {self.native_projections_file}")
        projections: dict[str, Any] = {}
        desktop_launchers = []
        for plugin_id, (state, manifest) in self._load_valid_managed_states().items():
            proj_key = plugin_projection_key(plugin_id, manifest)
            if not socket_bridge_enabled(manifest) or not proj_key:
                continue
            if manifest.get("entry"):
                desktop_launchers.append({"id": manifest["pluginId"], "plugin": proj_key, "name": manifest["name"],
                                         "icon": f"installed-icons/{plugin_id}.png"})
            if state.get("nativeProjected") is not True:
                continue
            self._ensure_plugin_icon_present(manifest)
            projections[proj_key] = build_plugin_projection_descriptor(manifest)

        from .web_apps import (
            build_web_app_desktop_launcher,
            build_web_app_projection_descriptor,
            load_web_apps_document,
            sync_card_icon_to_www,
        )

        web_apps_doc = load_web_apps_document(self.hub_root)
        for card in web_apps_doc.get("apps", []):
            desktop_launchers.append(build_web_app_desktop_launcher(card))
            if card.get("pinned") is not True:
                continue
            sync_card_icon_to_www(self.hub_root, self.root, card)
            projections[card["key"]] = build_web_app_projection_descriptor(card)

        _mkdir_traversable(self.hub_root, 0o755)
        document = {**projections, "desktopLaunchers": desktop_launchers} if desktop_launchers else projections
        atomic_write_json(self.native_projections_file, document, mode=0o644)
        return projections

    def list_native_projections(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for plugin_id, (state, manifest) in self._load_valid_managed_states().items():
            proj_key = plugin_projection_key(plugin_id, manifest)
            supported = socket_bridge_enabled(manifest)
            projected = bool(supported and state.get("nativeProjected") is True)
            out[plugin_id] = {
                "id": plugin_id,
                "name": manifest["name"],
                "supported": supported,
                "nativeProjected": projected,
                "nativeProjectionKey": proj_key if projected else None,
                "nativeProjectionUrl": (
                    f"/plugin/{self.uid_num}/{proj_key}/index.html#/"
                    if projected and proj_key
                    else None
                ),
            }
        return out

    def set_native_projection(self, package_id: str, *, enabled: bool) -> dict[str, Any]:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
        if not isinstance(enabled, bool):
            raise HubError("enabled must be a boolean", code="INVALID_REQUEST", status_code=400)
        state_file = self.state_dir / f"{package_id}.json"
        if state_file.is_symlink() or not state_file.is_file():
            raise HubError(
                f"插件 {package_id} 尚未通过社区插件中心安装",
                code="PLUGIN_NOT_INSTALLED",
                status_code=404,
            )
        try:
            state = self._read_state_file(state_file)
            manifest = validate_manifest(state.get("manifest"))
        except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError, SignatureError) as exc:
            raise HubError(
                f"插件 {package_id} 状态元数据异常: {exc}",
                code="PLUGIN_STATE_INVALID",
                status_code=400,
            ) from exc
        raw_uid = str(state.get("userId") or "").strip()
        norm_uid = raw_uid if raw_uid.startswith("u") else (f"u{raw_uid}" if raw_uid else "")
        if state.get("managed") is not True or norm_uid != self.user_id or manifest["id"] != package_id:
            raise HubError(
                f"插件 {package_id} 尚未受当前用户托管",
                code="PLUGIN_NOT_INSTALLED",
                status_code=404,
            )
        proj_key = plugin_projection_key(package_id, manifest)
        if not socket_bridge_enabled(manifest) or not proj_key:
            raise HubError(
                f"插件 {package_id} 暂不支持独立原生入口投影",
                code="NATIVE_PROJECTION_UNSUPPORTED",
                status_code=400,
            )
        updated = {**state, "nativeProjected": enabled}
        proj_epoch_key = resolve_manifest_lifecycle(manifest, plugin_id=package_id)["projectionEpochKey"]
        if proj_epoch_key and enabled != bool(state.get("nativeProjected")):
            updated[proj_epoch_key] = secrets.token_hex(16)
        atomic_write_json(state_file, updated, mode=0o600)
        try:
            self.sync_native_projections()
        except (HubError, RegistryError, OSError):
            atomic_write_json(state_file, state, mode=0o600)
            raise
        return {
            "ok": True,
            "id": package_id,
            "nativeProjected": enabled,
            "nativeProjectionKey": proj_key if enabled else None,
            "nativeProjectionUrl": (
                f"/plugin/{self.uid_num}/{proj_key}/index.html#/"
                if enabled
                else None
            ),
        }

    @staticmethod
    def _storage_path_exists(path: Path) -> bool:
        return not any(p.is_symlink() for p in (path, *path.parents)) and path.exists()

    @staticmethod
    def _measure_safe_tree(
        path: Path,
        *,
        exclude_paths: set[Path] | frozenset[Path] = frozenset(),
        max_entries: int = 8000,
        max_depth: int = 12,
    ) -> tuple[int, bool]:
        """Bounded non-symlink disk size measurement without touching external storage pools."""
        if (exclude_paths and path in exclude_paths) or path.is_symlink() or not path.exists():
            return 0, False
        try:
            st = path.lstat()
        except OSError:
            return 0, False
        if stat.S_ISREG(st.st_mode):
            return int(st.st_size), False
        if not stat.S_ISDIR(st.st_mode):
            return 0, False

        total = 0
        seen = 0
        truncated = False
        stack: list[tuple[Path, int]] = [(path, 0)]
        while stack:
            cur_dir, depth = stack.pop()
            if depth >= max_depth:
                truncated = True
                continue
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        seen += 1
                        if seen > max_entries:
                            truncated = True
                            return total, truncated
                        if exclude_paths and Path(entry.path) in exclude_paths:
                            continue
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((Path(entry.path), depth + 1))
                            elif entry.is_file(follow_symlinks=False):
                                total += int(entry.stat(follow_symlinks=False).st_size)
                        except OSError:
                            continue
            except OSError:
                continue
        return total, truncated

    def _plugin_state_posix(self, plugin_id: str) -> str:
        return self._resolve_clean_targets(plugin_id, "config")[0]

    def _find_plugin_cache_targets(
        self,
        manifest: dict[str, Any],
        *,
        now: float | None = None,
    ) -> list[tuple[str, Path, bool]]:
        """Locate cleanable cache paths strictly inside owned plugin directories."""
        plugin_id = manifest["id"]
        release_posix = f"{manifest['paths']['releaseRoot']}/releases"
        release_root = self._host(release_posix)
        targets: list[tuple[str, Path, bool]] = []
        stale_cutoff = (time.time() if now is None else now) - STALE_TMP_MIN_AGE_SEC

        if self._storage_path_exists(release_root) and release_root.is_dir():
            stack: list[tuple[str, Path, int]] = [(release_posix, release_root, 0)]
            seen = 0
            while stack:
                cur_posix, cur_dir, depth = stack.pop()
                if depth >= 10:
                    continue
                try:
                    with os.scandir(cur_dir) as it:
                        for entry in it:
                            seen += 1
                            if seen > 8000:
                                stack.clear()
                                break
                            try:
                                if entry.is_symlink():
                                    continue
                                if entry.is_dir(follow_symlinks=False):
                                    child_posix = f"{cur_posix}/{entry.name}"
                                    child_path = Path(entry.path)
                                    if entry.name == "__pycache__":
                                        targets.append((child_posix, child_path, True))
                                    else:
                                        stack.append((child_posix, child_path, depth + 1))
                            except OSError:
                                continue
                except OSError:
                    continue

        state_posix = self._plugin_state_posix(plugin_id)
        state_dir = self._host(state_posix)
        if self._storage_path_exists(state_dir) and state_dir.is_dir():
            cache_sub = state_dir / "cache"
            if not cache_sub.is_symlink() and cache_sub.is_dir():
                targets.append((f"{state_posix}/cache", cache_sub, True))
            try:
                with os.scandir(state_dir) as it:
                    for entry in it:
                        try:
                            if (
                                not entry.is_symlink()
                                and entry.is_file(follow_symlinks=False)
                                and entry.name.endswith(".tmp")
                            ):
                                st = entry.stat(follow_symlinks=False)
                                if st.st_mtime <= stale_cutoff:
                                    targets.append((f"{state_posix}/{entry.name}", Path(entry.path), False))
                        except OSError:
                            continue
            except OSError:
                pass
        return targets

    def _inspect_managed_container_storage(self, plugin_id: str) -> dict[str, Any] | None:
        cname = self._engine_container_name(plugin_id)
        if not cname:
            return None
        if self._container_storage_inspector is not None:
            return self._container_storage_inspector(plugin_id)
        if not self.execute_system:
            return {"present": False, "name": cname, "unavailable": True}
        docker_exe = self._resolve_docker_bin()
        if not docker_exe:
            return {"present": False, "name": cname, "unavailable": True}
        from shared.plugin_runtime.download_labels import MANAGED_CONTAINER_LABEL_KEY, MANAGED_PROVIDER_LABEL_KEY

        try:
            proc = subprocess.run(
                [
                    docker_exe,
                    "ps",
                    "-a",
                    "--size",
                    "--filter",
                    f"name=^/{cname}$",
                    "--filter",
                    f"label={MANAGED_CONTAINER_LABEL_KEY}=true",
                    "--filter",
                    f"label={MANAGED_PROVIDER_LABEL_KEY}={plugin_id}",
                    "--format",
                    "{{json .}}",
                ],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return {"present": False, "name": cname, "unavailable": True}
        if proc.returncode != 0:
            return {"present": False, "name": cname, "unavailable": True}
        for line in proc.stdout.splitlines():
            cleaned = line.strip()
            if not cleaned:
                continue
            try:
                row = json.loads(cleaned)
            except ValueError:
                continue
            if isinstance(row, dict):
                return {
                    "present": True,
                    "name": str(row.get("Names") or cname),
                    "state": str(row.get("State") or "unknown"),
                    "status": str(row.get("Status") or ""),
                    "sizeText": str(row.get("Size") or ""),
                    "note": "该受管下载引擎容器归属本插件管理；如需彻底清理配置，须先在插件内卸载此容器。",
                }
        return {"present": False, "name": cname}

    def _inspect_service_status(self, unit_name: str) -> str:
        if not self.execute_system:
            return "unknown"
        try:
            res = subprocess.run(
                ["systemctl", "is-active", unit_name],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return "unknown"
        val = (res.stdout or res.stderr or "").strip().splitlines()
        return val[0].strip() if val else ("active" if res.returncode == 0 else "inactive")

    def _inspect_services_status(self, unit_names: list[str]) -> dict[str, str]:
        unique_units: list[str] = []
        seen: set[str] = set()
        for raw_unit in unit_names:
            unit = raw_unit.strip() if isinstance(raw_unit, str) else ""
            if unit and unit not in seen:
                seen.add(unit)
                unique_units.append(unit)
        if not unique_units:
            return {}
        if not self.execute_system:
            return {unit: "unknown" for unit in unique_units}
        try:
            res = subprocess.run(
                ["systemctl", "is-active", *unique_units],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return {unit: "unknown" for unit in unique_units}
        lines = [line.strip() for line in (res.stdout or "").splitlines()]
        if not lines and len(unique_units) == 1:
            err_lines = [line.strip() for line in (res.stderr or "").splitlines() if line.strip()]
            if err_lines:
                return {unique_units[0]: err_lines[0]}
            return {unique_units[0]: "active" if res.returncode == 0 else "inactive"}
        statuses: dict[str, str] = {}
        fallback = "active" if res.returncode == 0 else "unknown"
        for idx, unit in enumerate(unique_units):
            val = lines[idx] if idx < len(lines) and lines[idx] else fallback
            statuses[unit] = val
        return statuses

    def _measure_data_paths(
        self,
        plugin_id: str,
        *,
        exclude_paths: set[Path] | frozenset[Path] = frozenset(),
    ) -> tuple[int, list[str], bool]:
        data_bytes = 0
        data_paths: list[str] = []
        truncated = False
        for posix_p in self._resolve_clean_targets(plugin_id, "all"):
            host_p = self._host(posix_p)
            if not self._storage_path_exists(host_p):
                continue
            data_paths.append(posix_p)
            sz, trunc = self._measure_safe_tree(host_p, exclude_paths=exclude_paths)
            data_bytes += sz
            truncated = truncated or trunc
        return data_bytes, data_paths, truncated

    _EXTERNAL_USER_DATA_NOTE = (
        "存储在 /nas/pool0 数据池的用户业务文件（云盘同步、下载、备份）及用户自建 Docker 容器不计入此插件存储，卸载亦不删除。"
    )

    def _build_managed_storage_breakdown(self, manifest: dict[str, Any]) -> dict[str, Any]:
        plugin_id = manifest["id"]
        release_posix = manifest["paths"]["releaseRoot"]
        icon_posix = f"/data/plugin/www/icon/{manifest['paths']['iconName']}"
        ui_cache_posix = f"/data/plugin/plugin-hub/ui-cache/{plugin_id}"

        app_specs: list[tuple[str, Path]] = [
            (f"{release_posix}/releases", self._host(release_posix) / "releases"),
            (ui_cache_posix, self.ui_cache_dir / plugin_id),
            (icon_posix, self._host(icon_posix)),
        ]

        cache_targets = self._find_plugin_cache_targets(manifest)
        cache_set = frozenset(host_p for _, host_p, _ in cache_targets)
        app_bytes = 0
        truncated = False
        app_paths: list[str] = []
        for posix_p, host_p in app_specs:
            if not self._storage_path_exists(host_p):
                continue
            app_paths.append(posix_p)
            sz, trunc = self._measure_safe_tree(host_p, exclude_paths=cache_set)
            app_bytes += sz
            truncated = truncated or trunc

        data_bytes, data_paths, data_truncated = self._measure_data_paths(plugin_id, exclude_paths=cache_set)
        truncated = truncated or data_truncated

        cache_bytes = 0
        cache_paths: list[str] = []
        for posix_p, host_p, _is_dir in cache_targets:
            cache_paths.append(posix_p)
            sz, trunc = self._measure_safe_tree(host_p)
            cache_bytes += sz
            truncated = truncated or trunc

        return {
            "totalBytes": app_bytes + data_bytes + cache_bytes,
            "appBytes": app_bytes,
            "dataBytes": data_bytes,
            "cacheBytes": cache_bytes,
            "truncated": truncated,
            "appPaths": app_paths,
            "dataPaths": data_paths,
            "cachePaths": cache_paths,
            "externalUserDataExcluded": True,
            "externalUserDataNote": self._EXTERNAL_USER_DATA_NOTE,
            "managedContainer": self._inspect_managed_container_storage(plugin_id),
        }

    def _build_uninstalled_storage_breakdown(
        self,
        plugin_id: str,
        *,
        residual: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        residual_info = residual if residual is not None else self._inspect_residual_data(plugin_id)
        managed_container = self._inspect_managed_container_storage(plugin_id)
        if not residual_info["present"] and not (managed_container and managed_container.get("present")):
            return None
        data_bytes, data_paths, truncated = self._measure_data_paths(plugin_id)
        return {
            "totalBytes": data_bytes,
            "appBytes": 0,
            "dataBytes": data_bytes,
            "cacheBytes": 0,
            "truncated": truncated,
            "appPaths": [],
            "dataPaths": data_paths,
            "cachePaths": [],
            "externalUserDataExcluded": True,
            "externalUserDataNote": self._EXTERNAL_USER_DATA_NOTE,
            "managedContainer": managed_container,
        }

    def plugin_info(
        self,
        package_id: str,
        *,
        market_prefix: str | None = None,
        verified_catalog: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
        cat = self.catalog_status(market_prefix=market_prefix, verified_catalog=verified_catalog)
        pkg = next((p for p in cat["packages"] if p["id"] == package_id), None)
        if pkg is None:
            raise HubError(f"未在目录中找到插件 {package_id}", code="PLUGIN_NOT_FOUND", status_code=404)

        states = self._load_valid_managed_states()
        residual = pkg.get("residualData") or self._inspect_residual_data(package_id)
        if pkg["managed"] and package_id in states:
            state, manifest = states[package_id]
            proj_key = plugin_projection_key(package_id, manifest)
            projected = bool(
                pkg.get("nativeProjectionAvailable") and state.get("nativeProjected") is True
            )
            service_unit = manifest["service"]
            storage = self._build_managed_storage_breakdown(manifest)
            signature_status = pkg["signatureStatus"]
            stored_dv = pkg.get("storedDataVersion")
            stored_explicit = bool(pkg.get("storedDataVersionExplicit"))
            return {
                "id": package_id,
                "name": pkg["name"],
                "version": pkg["version"],
                "installedVersion": pkg["installedVersion"],
                "dataVersion": manifest.get("dataVersion"),
                "minDataVersion": manifest.get("minDataVersion"),
                "storedDataVersion": stored_dv,
                "storedDataVersionExplicit": stored_explicit,
                "residualData": residual,
                "retainedOnly": False,
                "category": pkg["category"],
                "categoryLabel": pkg["categoryLabel"],
                "summary": pkg.get("summary", ""),
                "extension": manifest.get("extension"),
                "icon": pkg.get("icon", ""),
                "status": pkg["status"],
                "statusLabel": pkg["statusLabel"],
                "managed": True,
                "channel": pkg.get("channel"),
                "installedAt": state.get("installedAt") if isinstance(state.get("installedAt"), int) else None,
                "installSource": pkg.get("sourceName") or {"official": "原作者签名（已验签）", "thirdParty": "第三方签名（已验签）",
                                  "unsigned": "手动安装（未签名）"}.get(signature_status, "签名来源暂不可核实"),
                "signatureStatus": signature_status,
                "signatureVerified": bool(pkg["signerFingerprint"]),
                "signerFingerprint": pkg["signerFingerprint"],
                "marketPackageAvailable": pkg["marketPackageAvailable"],
                "port": manifest["port"],
                "service": service_unit,
                "serviceStatus": self._inspect_service_status(service_unit),
                "unixSocket": plugin_socket_path(package_id) if socket_bridge_enabled(manifest) else None,
                "nativeProjected": projected,
                "nativeProjectionAvailable": bool(pkg.get("nativeProjectionAvailable")),
                "nativeProjectionKey": proj_key if projected else None,
                "nativeProjectionUrl": (
                    f"/plugin/{self.uid_num}/{proj_key}/index.html#/"
                    if projected and proj_key
                    else None
                ),
                "installDir": manifest["paths"]["releaseRoot"],
                "dataDirs": storage["dataPaths"] or [self._plugin_state_posix(package_id)],
                "externalUserDataNote": storage["externalUserDataNote"],
                "canClearCache": True,
                "storage": storage,
            }

        is_external = pkg["status"] == "external"
        storage = None if is_external else self._build_uninstalled_storage_breakdown(package_id, residual=residual)
        sig_status = None if is_external else pkg.get("signatureStatus")
        signer_fp = None if is_external else pkg.get("signerFingerprint")
        if is_external:
            install_source = "外部渠道安装（只读）"
            ext_note = "该插件由外部渠道安装（非本中心托管），仅提供只读信息与安全入口，不统计占用或执行清理/升级。"
        elif pkg.get("retainedOnly"):
            src_label = pkg.get("sourceName") or ("内置第一方源" if pkg.get("sourceId") == "official" else "手动安装")
            install_source = "手动安装（未签名 · 已卸载保留数据）" if sig_status == "unsigned" else f"{src_label}（已卸载 · 保留数据）"
            ext_note = self._EXTERNAL_USER_DATA_NOTE
        else:
            src_label = pkg.get("sourceName") or "社区签名仓库"
            install_source = f"{src_label}（未安装）"
            ext_note = (
                self._EXTERNAL_USER_DATA_NOTE
                if storage is not None
                else "该插件尚未安装；下载与用户数据将与程序目录隔离存放。"
            )
        return {
            "id": package_id,
            "name": pkg["name"],
            "version": pkg["version"],
            "installedVersion": pkg["installedVersion"],
            "dataVersion": pkg.get("dataVersion"),
            "minDataVersion": pkg.get("minDataVersion"),
            "storedDataVersion": pkg.get("storedDataVersion"),
            "storedDataVersionExplicit": bool(pkg.get("storedDataVersionExplicit")),
            "residualData": residual,
            "retainedOnly": bool(pkg.get("retainedOnly")),
            "category": pkg["category"],
            "categoryLabel": pkg["categoryLabel"],
            "summary": pkg.get("summary", ""),
            "extension": pkg.get("extension"),
            "icon": pkg.get("icon", ""),
            "status": pkg["status"],
            "statusLabel": pkg["statusLabel"],
            "managed": False,
            "channel": pkg.get("channel"),
            "installedAt": None,
            "installSource": install_source,
            "signatureStatus": sig_status,
            "signatureVerified": False if is_external else bool(signer_fp),
            "signerFingerprint": signer_fp,
            "marketPackageAvailable": pkg["marketPackageAvailable"],
            "port": pkg.get("port"),
            "service": None,
            "serviceStatus": "external" if is_external else "not_installed",
            "unixSocket": None,
            "nativeProjected": False,
            "nativeProjectionAvailable": False,
            "nativeProjectionKey": None,
            "nativeProjectionUrl": None,
            "installDir": None,
            "dataDirs": storage["dataPaths"] if storage else [],
            "externalUserDataNote": ext_note,
            "canClearCache": False,
            "storage": storage,
        }

    def clear_plugin_cache(self, package_id: str) -> dict[str, Any]:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
        states = self._load_valid_managed_states()
        if package_id not in states:
            raise HubError(
                f"插件 {package_id} 未由社区插件中心托管安装，无法清理缓存",
                code="PLUGIN_NOT_MANAGED",
                status_code=400,
            )
        _, manifest = states[package_id]
        now = time.time()
        targets = self._find_plugin_cache_targets(manifest, now=now)
        verified_targets: list[tuple[str, Path, bool]] = []
        for posix_p, _host_p, is_dir in targets:
            safe_host = self._verify_safe_clean_target(posix_p)
            verified_targets.append((posix_p, safe_host, is_dir))

        freed = 0
        removed_posix: list[str] = []
        for posix_p, safe_host, is_dir in verified_targets:
            try:
                st = os.lstat(safe_host)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            if not is_dir and posix_p.endswith(".tmp"):
                if not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_mtime > time.time() - STALE_TMP_MIN_AGE_SEC:
                    continue
                sz = int(st.st_size)
                try:
                    safe_host.unlink()
                except FileNotFoundError:
                    continue
            else:
                sz, _ = self._measure_safe_tree(safe_host)
                try:
                    _remove_path(safe_host)
                except FileNotFoundError:
                    continue
            freed += sz
            removed_posix.append(posix_p)

        return {
            "ok": True,
            "id": package_id,
            "freedBytes": freed,
            "removedPaths": removed_posix,
            "plugin": self.plugin_info(package_id),
        }

    def control_plugin_service(self, package_id: str, action: str) -> dict[str, Any]:
        if not isinstance(package_id, str) or not PLUGIN_ID_RE.fullmatch(package_id):
            raise HubError(f"Invalid plugin id: {package_id!r}", code="INVALID_PLUGIN_ID", status_code=400)
        action_labels = {
            "start": "启动",
            "stop": "停止",
            "restart": "重启",
        }
        if action not in action_labels:
            raise HubError("不支持的服务控制操作。", code="INVALID_SERVICE_ACTION", status_code=400)
        states = self._load_valid_managed_states()
        if package_id not in states:
            raise HubError(
                f"插件 {package_id} 未由社区插件中心托管安装，无法执行服务控制。",
                code="PLUGIN_NOT_MANAGED",
                status_code=400,
            )
        _, manifest = states[package_id]
        raw_unit = manifest.get("service")
        service_unit = raw_unit.strip() if isinstance(raw_unit, str) else ""
        if not service_unit:
            raise HubError(
                f"插件 {package_id} 未配置受管系统服务。",
                code="PLUGIN_SERVICE_UNAVAILABLE",
                status_code=400,
            )
        if self.execute_system:
            try:
                res = subprocess.run(
                    ["systemctl", action, service_unit],
                    capture_output=True,
                    text=True,
                    timeout=30.0,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "plugin_service_control_timeout",
                    plugin_id=package_id,
                    action=action,
                    service=service_unit,
                )
                raise HubError(
                    f"插件服务{action_labels[action]}超时，请稍后刷新状态重试。",
                    code="PLUGIN_SERVICE_CONTROL_FAILED",
                    status_code=504,
                ) from exc
            except OSError as exc:
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "plugin_service_control_failed",
                    plugin_id=package_id,
                    action=action,
                    service=service_unit,
                    exc_type=type(exc).__name__,
                    detail=str(exc),
                )
                raise HubError(
                    f"插件服务{action_labels[action]}失败，请检查宿主机服务状态后重试。",
                    code="PLUGIN_SERVICE_CONTROL_FAILED",
                    status_code=500,
                ) from exc
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "command failed").strip()
                log_utils.log_event(
                    self.logger,
                    logging.ERROR,
                    "plugin_service_control_failed",
                    plugin_id=package_id,
                    action=action,
                    service=service_unit,
                    rc=res.returncode,
                    detail=detail,
                )
                raise HubError(
                    f"插件服务{action_labels[action]}失败，请检查服务运行状态或导出诊断信息排查。",
                    code="PLUGIN_SERVICE_CONTROL_FAILED",
                    status_code=500,
                )
        service_status = self._inspect_service_status(service_unit)
        return {
            "ok": True,
            "id": package_id,
            "action": action,
            "service": service_unit,
            "serviceStatus": service_status,
        }

    def _emit_plugin_lifecycle(self, plugin_id: str, event: str) -> None:
        cb = self.on_plugin_lifecycle
        if cb is None:
            return
        try:
            cb(plugin_id, event)
        except Exception:
            pass

    def inspect_plugin_liveness(
        self,
        plugin_id: str,
        *,
        check_service: bool = True,
    ) -> tuple[bool, bool | None]:
        """Return (is_installed, is_service_active_or_none) for notification GC."""
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            return False, None
        state_file = self.state_dir / f"{plugin_id}.json"
        if not state_file.is_symlink() and state_file.is_file():
            try:
                state = self._read_state_file(state_file)
                raw_uid = str(state.get("userId") or "").strip()
                norm_uid = (
                    raw_uid
                    if raw_uid.startswith("u")
                    else (f"u{raw_uid}" if raw_uid else "")
                )
                if state.get("managed") is True and norm_uid == self.user_id:
                    manifest = validate_manifest(state.get("manifest"))
                    if manifest["id"] == plugin_id:
                        service_name = manifest.get("service")
                        if check_service and self.execute_system and isinstance(service_name, str) and service_name:
                            st = self._inspect_service_status(service_name)
                            if st in ("active", "activating", "reloading"):
                                return True, True
                            if st in ("inactive", "failed", "deactivating"):
                                return True, False
                            return True, None
                        return True, None
            except Exception:
                pass
        try:
            reg = self.registry.load()
            rec = reg.get(plugin_id)
            if isinstance(rec, dict) and _is_official_app_installed(rec):
                return True, None
        except Exception:
            pass
        return False, None

    def installed(self) -> dict[str, str]:
        return {
            plugin_id: manifest["version"]
            for plugin_id, (_state, manifest) in self._load_valid_managed_states().items()
        }

    def _external_entry_url(
        self, ui_key: str, reg_record: Any, *, market_prefix: str | None
    ) -> str | None:
        if market_prefix is not None:
            return None
        raw_url = None
        if isinstance(reg_record, dict):
            frontend = reg_record.get("frontend")
            if isinstance(frontend, dict) and isinstance(frontend.get("url"), str):
                raw_url = frontend["url"].strip()
        if raw_url:
            candidate = raw_url.replace("{uid}", self.uid_num).replace("__NAS_UID__", self.uid_num)
            path_only = candidate.split("?", 1)[0].split("#", 1)[0]
            if (
                candidate.startswith("/")
                and not candidate.startswith("//")
                and "\\" not in candidate
                and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate)
                and ".." not in path_only.split("/")
            ):
                return candidate
        return f"/plugin/{self.uid_num}/{ui_key}/"

    def _missing_managed_deployment(self, manifest: dict[str, Any]) -> bool:
        release_root = self._host(manifest["paths"]["releaseRoot"])
        current_link = release_root / "current"
        service_target = self._host(f"/etc/systemd/system/{manifest['service']}")
        return (
            release_root.is_symlink()
            or not current_link.is_dir()
            or service_target.is_symlink()
            or not service_target.is_file()
        )

    def inventory(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for key, record in self.registry.load().items():
            if not isinstance(record, dict) or not _is_official_app_installed(record):
                continue
            info = record.get("info")
            if not isinstance(info, dict):
                continue
            ver = info.get("version")
            if isinstance(ver, str) and SEMVER_RE.fullmatch(ver):
                result[key] = {"version": ver, "managed": False}
        for key, ver in self.installed().items():
            result[key] = {"version": ver, "managed": True}
        return result

    def catalog_status(
        self,
        *,
        market_prefix: str | None = None,
        verified_catalog: dict[str, Any] | None = None,
        ignore_rules: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Return verified catalog enriched with unified categories, navigation, install status, and official app coexistence."""
        catalog = verified_catalog
        if catalog is None:
            if self.catalog_dir == self.hub_root / "catalog" and not (self.catalog_dir / "catalog.json").exists():
                catalog = {"schemaVersion": 1, "packages": []}
            else:
                try:
                    catalog = load_verified_catalog(self.catalog_dir, self.public_key)
                except SignatureError as exc:
                    raise HubError(str(exc)) from exc

        inv = self.inventory()
        reg = self.registry.load()
        managed_states = self._load_valid_managed_states()
        managed_units = [
            manifest["service"]
            for _, manifest in managed_states.values()
            if isinstance(manifest.get("service"), str) and manifest["service"].strip()
        ]
        service_statuses = self._inspect_services_status(managed_units)
        suppressed_by_id: dict[str, dict[str, Any]] = {}
        packages: dict[str, dict[str, Any]] = {}
        for pkg in catalog["packages"]:
            if pkg.get("suppressUpdate") is True:
                suppressed_by_id[pkg["id"]] = pkg
                continue
            packages[pkg["id"]] = {**pkg, "marketPackageAvailable": True}
        for plugin_id, (state, manifest) in managed_states.items():
            signature_status, fingerprint = self.installed_signer(state)
            bound = self.installed_source(state)
            available = packages.get(plugin_id, {})
            if (not available or available.get("sourceId", "official") != bound or not fingerprint
                    or fingerprint != (available.get("sourceFingerprint") or self._key_fingerprint(self.public_key))):
                suppressed_entry = suppressed_by_id.get(plugin_id)
                suppressed_same_source = bool(
                    suppressed_entry is not None
                    and bound != "manual"
                    and suppressed_entry.get("sourceId", "official") == bound
                    and fingerprint
                    and fingerprint == (suppressed_entry.get("sourceFingerprint") or self._key_fingerprint(self.public_key))
                )
                entry_payload: dict[str, Any] = {
                    "id": plugin_id,
                    "name": manifest["name"],
                    "version": manifest["version"],
                    "pluginId": manifest["pluginId"],
                    "port": manifest["port"],
                    "uiKey": manifest["paths"]["uiKey"],
                    "category": manifest.get("category", "monitoring"),
                    "summary": manifest.get("summary", ""),
                    "extension": manifest.get("extension"),
                    "icon": f"installed-icons/{plugin_id}.png",
                    "marketPackageAvailable": False,
                    "sourceId": bound,
                    "sourceName": state.get("sourceName") or ("内置第一方源" if bound == "official" else "手动安装"),
                    **({"dataVersion": manifest["dataVersion"]} if "dataVersion" in manifest else {}),
                    **({"minDataVersion": manifest["minDataVersion"]} if "minDataVersion" in manifest else {}),
                }
                if not suppressed_same_source:
                    entry_payload["sourceIssue"] = (
                        "此插件通过手动安装更新。" if bound == "manual" else "来源已停用、移除或下架了此插件。"
                    )
                packages[plugin_id] = entry_payload
            packages[plugin_id]["signatureStatus"] = signature_status
            packages[plugin_id]["signerFingerprint"] = fingerprint
        retained_records = self._load_retained_records()
        for retained_id, rec in retained_records.items():
            if retained_id in managed_states:
                continue
            residual_rec = self._inspect_residual_data(retained_id, retained=rec, prune_if_empty=True)
            if not residual_rec["present"]:
                continue
            if retained_id not in packages and retained_id not in inv:
                meta = rec.get("metadata") if isinstance(rec.get("metadata"), dict) else {}
                retained_icon = self.retained_dir / f"{retained_id}.png"
                has_icon = retained_icon.is_file() and not retained_icon.is_symlink()
                packages[retained_id] = {
                    "id": retained_id,
                    "name": str(meta.get("name") or retained_id),
                    "version": str(meta.get("version") or rec.get("highestVersion") or "0.0.0"),
                    "pluginId": meta.get("pluginId") or 0,
                    "port": meta.get("port") or 0,
                    "uiKey": str(meta.get("uiKey") or retained_id),
                    "category": str(meta.get("category") or "monitoring"),
                    "summary": str(meta.get("summary") or "已卸载 · 本地保留配置与数据"),
                    "extension": meta.get("extension") if isinstance(meta.get("extension"), dict) else None,
                    "icon": f"retained-icons/{retained_id}.png" if has_icon else "",
                    "marketPackageAvailable": False,
                    "retainedOnly": True,
                    "sourceId": meta.get("sourceId"),
                    "sourceName": meta.get("sourceName") or "手动安装",
                    "signerFingerprint": meta.get("signerFingerprint"),
                    "signatureStatus": meta.get("signatureStatus"),
                    **({"dataVersion": meta["dataVersion"]} if type(meta.get("dataVersion")) is int else {}),
                    **({"minDataVersion": meta["minDataVersion"]} if type(meta.get("minDataVersion")) is int else {}),
                }
        enriched: list[dict[str, Any]] = []

        for raw_pkg in packages.values():
            pkg = dict(raw_pkg)
            pkg_id = pkg["id"]
            state_entry = managed_states.get(pkg_id)
            cat = str(pkg.get("category", "monitoring"))
            pkg["category"] = cat if cat in CATEGORY_LABELS else "monitoring"
            pkg["categoryLabel"] = pkg.get("categoryLabel") or CATEGORY_LABELS[pkg["category"]]

            ui_key = str(pkg.get("uiKey") or pkg_id)
            pkg["uiKey"] = ui_key
            pkg["entryUrl"] = f"/plugin/{self.uid_num}/{ui_key}/"
            bridge_manifest = state_entry[1] if state_entry else raw_pkg
            bridge_active = socket_bridge_enabled(bridge_manifest)
            if self.community_only or market_prefix is not None or bridge_manifest.get("entry"):
                if bridge_active:
                    prefix = market_prefix if market_prefix is not None else f"/plugin/{self.uid_num}/pluginhub"
                    pkg["entryUrl"] = f"{prefix}/apps/{pkg_id}/index.html#/"
                elif market_prefix is not None and state_entry and pkg["signatureStatus"] in ("thirdParty", "unsigned"):
                    # The LAN listener only proxies the explicitly integrated Unix sockets.
                    pkg["entryUrl"] = None

            item_inv = inv.get(pkg_id)
            if not item_inv:
                pkg["installedVersion"] = None
                pkg["managed"] = False
                pkg["status"] = "not_installed"
                pkg["retainedOnly"] = bool(pkg.get("retainedOnly"))
                pkg["statusLabel"] = "已卸载 · 保留数据" if pkg["retainedOnly"] else "未安装"
                source_id = pkg.get("sourceId") or ("official" if not pkg["retainedOnly"] else None)
                if not pkg.get("signerFingerprint"):
                    if pkg.get("sourceFingerprint"):
                        pkg["signerFingerprint"] = pkg["sourceFingerprint"]
                    elif source_id == "official" and not pkg["retainedOnly"]:
                        pkg["signerFingerprint"] = self._key_fingerprint(self.public_key)
                if not pkg.get("signatureStatus") and not pkg["retainedOnly"] and source_id:
                    pkg["signatureStatus"] = (
                        "official" if source_id == "official" else ("thirdParty" if pkg.get("signerFingerprint") else None)
                    )
            elif not item_inv.get("managed"):
                pkg["installedVersion"] = item_inv.get("version")
                pkg["managed"] = False
                pkg["entryUrl"] = self._external_entry_url(
                    ui_key, reg.get(pkg_id), market_prefix=market_prefix
                )
                pkg["status"] = "external"
                pkg["statusLabel"] = "外部安装"
            elif pkg_id not in reg and not self.community_only:
                pkg["installedVersion"] = item_inv["version"]
                pkg["managed"] = True
                pkg["entryUrl"] = None
                pkg["status"] = "entry_missing"
                pkg["statusLabel"] = "客户端入口已移除"
            elif self.community_only and state_entry is not None and self._missing_managed_deployment(state_entry[1]):
                pkg["installedVersion"] = item_inv["version"]
                pkg["managed"] = True
                pkg["entryUrl"] = None
                pkg["status"] = "entry_missing"
                pkg["statusLabel"] = "部署文件缺失"
            else:
                installed_ver = str(item_inv.get("version") or "")
                pkg["installedVersion"] = installed_ver
                pkg["managed"] = True
                try:
                    has_update = compare_semver(str(pkg["version"]), installed_ver) > 0
                except ValueError:
                    has_update = False
                raw_rule = (ignore_rules or {}).get(f"plugin:{pkg_id}")
                active_rule: dict[str, Any] | None = None
                update_ignored = False
                if isinstance(raw_rule, dict):
                    mode = raw_rule.get("mode")
                    if mode == "all":
                        active_rule = {
                            "mode": "all",
                            "ignoredAt": raw_rule.get("ignoredAt"),
                        }
                        if has_update:
                            update_ignored = True
                    elif mode == "version" and isinstance(raw_rule.get("version"), str):
                        ignored_ver = str(raw_rule["version"])
                        if has_update:
                            try:
                                if compare_semver(str(pkg["version"]), ignored_ver) <= 0:
                                    active_rule = {
                                        "mode": "version",
                                        "version": ignored_ver,
                                        "ignoredAt": raw_rule.get("ignoredAt"),
                                    }
                                    update_ignored = True
                            except ValueError:
                                pass
                        else:
                            try:
                                if compare_semver(installed_ver, ignored_ver) < 0:
                                    active_rule = {
                                        "mode": "version",
                                        "version": ignored_ver,
                                        "ignoredAt": raw_rule.get("ignoredAt"),
                                    }
                            except ValueError:
                                pass
                if has_update and not update_ignored:
                    pkg["status"] = "update_available"
                    pkg["statusLabel"] = "可更新"
                    pkg["updateIgnored"] = False
                else:
                    pkg["status"] = "installed"
                    pkg["statusLabel"] = "已安装"
                    if has_update and update_ignored:
                        pkg["updateIgnored"] = True
                        pkg["rawUpdateAvailable"] = True
                if active_rule is not None:
                    pkg["ignoreRule"] = active_rule

            residual = self._inspect_residual_data(
                pkg_id,
                retained=retained_records.get(pkg_id),
                prune_if_empty=(not item_inv),
            )
            pkg["residualData"] = residual
            stored_dv = residual["storedDataVersion"]
            stored_exp = residual["dataVersionExplicit"]
            if stored_dv is None and state_entry is not None:
                inst_dv = state_entry[1].get("dataVersion")
                if type(inst_dv) is int and inst_dv >= 1:
                    stored_dv = inst_dv
                    stored_exp = True
            pkg["storedDataVersion"] = stored_dv
            pkg["storedDataVersionExplicit"] = stored_exp

            proj_key = plugin_projection_key(pkg_id, bridge_manifest)
            proj_available = bool(
                pkg["managed"]
                and state_entry is not None
                and socket_bridge_enabled(state_entry[1])
            )
            proj_enabled = bool(proj_available and state_entry is not None and state_entry[0].get("nativeProjected") is True)
            raw_inst_at = state_entry[0].get("installedAt") if state_entry else None
            pkg["installedAt"] = raw_inst_at if isinstance(raw_inst_at, int) and not isinstance(raw_inst_at, bool) else None
            pkg["nativeProjectionAvailable"] = proj_available
            pkg["nativeProjected"] = proj_enabled
            pkg["nativeProjectionKey"] = proj_key if proj_enabled else None
            if pkg["managed"] and state_entry is not None:
                raw_service = state_entry[1].get("service")
                service_unit = raw_service.strip() if isinstance(raw_service, str) else ""
                pkg["serviceStatus"] = service_statuses.get(service_unit, "unknown") if service_unit else "unknown"

            enriched.append(pkg)

        official_apps: list[dict[str, Any]] = []
        for key, record in sorted(reg.items()):
            if key in packages or key in ("communitystore", "pluginhub"):
                continue
            if not isinstance(record, dict) or not _is_official_app_installed(record):
                continue
            info = record.get("info") if isinstance(record.get("info"), dict) else {}
            frontend = record.get("frontend") if isinstance(record.get("frontend"), dict) else {}
            # RP05 reports enable=false for some running official apps.
            status_value = str(record.get("status") or "").strip().lower() or "unknown"
            raw_ver = info.get("version")
            ver_str = str(raw_ver).strip() if isinstance(raw_ver, str) and raw_ver.strip() else None
            official_apps.append(
                {
                    "id": key,
                    "name": str(info.get("name") or frontend.get("title") or key),
                    "status": status_value,
                    "healthy": status_value == "running",
                    "installed": True,
                    "version": ver_str,
                    "pluginId": info.get("id"),
                    "system": is_official_system_app(record, info),
                }
            )

        categories = catalog.get("categories") or [
            {"id": k, "label": v} for k, v in CATEGORY_LABELS.items()
        ]
        return {
            "schemaVersion": catalog["schemaVersion"],
            "name": catalog.get("name", "Xiaomi NAS Plugin Hub"),
            "generatedAt": catalog.get("generatedAt"),
            "categories": categories,
            "packages": enriched,
            "officialApps": official_apps,
        }
