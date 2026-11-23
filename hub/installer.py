"""Declarative bundle-v1 installer, legacy restore handover, and boot recovery manager."""

from __future__ import annotations

import http.client
import ipaddress
import json
import os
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

from .manifest import (
    CATEGORY_LABELS,
    PLUGIN_ID_RE,
    SEMVER_RE,
    compare_semver,
    load_verified_catalog,
    validate_manifest,
)
from .registry import RegistryCoordinator, RegistryError, atomic_write_json
from .security import SecurityBoundaryError, read_regular_file_bytes
from .signing import (
    SignatureError,
    extract_verified_bundle,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


USER_ID_RE = re.compile(r"^u?[0-9A-Za-z_-]+$")
MOTRIX_TOKEN_RE = re.compile(r"^[A-Za-z0-9._~+/-]+$")
MOTRIX_TICKET_RE = re.compile(r"^[0-9a-f]{64}$")
MOTRIX_DOCKER_BIN = "/data/docker/docker"
MOTRIX_CONTAINER_NAME = "motrix-server"
MOTRIX_PROXY_SOCK_PATH = "/run/motrix-web-proxy/proxy.sock"
HUB_STORE_UNIT_NAME = "xiaomi-plugin-hub.service"
HUB_RESTORE_UNIT_NAME = "xiaomi-plugin-hub-restore.service"
HUB_BOOT_CRON_FILENAME = "xiaomi-plugin-hub-restore"
HUB_BOOT_CRON_TARGET = f"/etc/cron.d/{HUB_BOOT_CRON_FILENAME}"
HUB_BOOT_SCRIPT_TARGET = "/data/plugin/plugin-hub/boot-restore.sh"
BRIDGE_NAT_STATE_TARGET = "/data/plugin/xiaomi-docker-bridge-nat.json"
IPTABLES_BIN = "/usr/sbin/iptables"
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
DEFAULT_HUB_BOOT_CRON_TEMPLATE = """SHELL=/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
@reboot root /data/plugin/plugin-hub/boot-restore.sh
"""
DEFAULT_HUB_BOOT_SCRIPT_TEMPLATE = """#!/bin/sh
set -u

PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

LOCK_DIR=/run/lock/xiaomi-plugin-hub-boot-restore.lock
PID_FILE="$LOCK_DIR/pid"
SYSTEMCTL=/usr/bin/systemctl
[ -x "$SYSTEMCTL" ] || SYSTEMCTL=systemctl

log_msg() {
  if command -v logger >/dev/null 2>&1; then
    logger -t xiaomi-plugin-hub-restore -- "$1" 2>/dev/null || printf 'xiaomi-plugin-hub-restore: %s
' "$1" >&2
  else
    printf 'xiaomi-plugin-hub-restore: %s
' "$1" >&2
  fi
}

mkdir -p /run/lock 2>/dev/null || true
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  if [ -f "$PID_FILE" ]; then
    OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
      log_msg "boot-restore already running; skipping duplicate invocation"
      exit 0
    fi
  fi
  rm -rf "$LOCK_DIR" 2>/dev/null || true
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    log_msg "unable to acquire boot-restore lock; exiting"
    exit 0
  fi
fi

cleanup_lock() {
  rm -rf "$LOCK_DIR" 2>/dev/null || true
}
trap cleanup_lock EXIT INT TERM HUP
printf '%s
' "$$" > "$PID_FILE" 2>/dev/null || true

log_msg "boot-restore started; waiting for system readiness"

# 1. Bounded wait for /data/plugin/plugin-hub/current and multi-user.target (up to 120s)
waited=0
while [ "$waited" -lt 120 ]; do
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

# 2. Bounded wait for /nas/pool0 mountpoint (up to 60s; non-fatal so hub market still boots)
pool_wait=0
while [ "$pool_wait" -lt 60 ]; do
  if command -v mountpoint >/dev/null 2>&1; then
    if mountpoint -q /nas/pool0 2>/dev/null; then
      break
    fi
  elif [ -d /nas/pool0 ]; then
    break
  fi
  sleep 2
  pool_wait=$((pool_wait + 2))
done

# 3. Bounded wait for nginx.service and (if installed) docker.service (up to 60s)
svc_wait=0
has_docker_unit=0
if "$SYSTEMCTL" cat docker.service >/dev/null 2>&1; then
  has_docker_unit=1
fi
while [ "$svc_wait" -lt 60 ]; do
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

# 4. Reload systemd after /etc overlay mount and start restore unit
if ! "$SYSTEMCTL" daemon-reload 2>/dev/null; then
  log_msg "systemctl daemon-reload failed"
  exit 1
fi

if ! "$SYSTEMCTL" start xiaomi-plugin-hub-restore.service 2>/dev/null; then
  log_msg "systemctl start xiaomi-plugin-hub-restore.service failed"
  exit 1
fi

log_msg "boot-restore completed successfully"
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
Before=nginx.service xiaomi-dockerctl.service xiaomi-pcbackup.service motrix-web-proxy.service xiaomi-device-manager.service xiaomi-webdav.service xiaomi-qbittorrent.service xiaomi-115-sync.service xiaomi-aliyundrive-sync.service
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
MOTRIX_PROXY_LAUNCHER_CODE = """#!/usr/bin/env python3
\"\"\"Launch Motrix web_proxy.py after loading the WebSocket ticket from a restricted file.\"\"\"

from __future__ import annotations

import argparse
import os
import re
import runpy
import stat
import sys
from pathlib import Path

TICKET_RE = re.compile(r"^[0-9a-f]{64}$")


def _read_regular_ticket(path: Path) -> str:
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise SystemExit("Motrix ticket-file is not a regular file")
    if os.name != "nt" and lst.st_nlink != 1:
        raise SystemExit("Motrix ticket-file must not be hardlinked")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (
            os.name != "nt" and (st.st_nlink != 1 or st.st_ino != lst.st_ino or st.st_dev != lst.st_dev)
        ):
            raise SystemExit("Motrix ticket-file is not a regular file")
        return os.read(fd, 256).decode("ascii").strip()
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Motrix web_proxy launcher")
    parser.add_argument("--unix-socket", required=True)
    parser.add_argument("--prefix-base", required=True)
    parser.add_argument("--ticket-file", type=Path, required=True)
    parser.add_argument("--public-origin", required=True)
    args = parser.parse_args(argv)

    ticket = _read_regular_ticket(args.ticket_file)
    if not TICKET_RE.fullmatch(ticket):
        raise SystemExit("Invalid Motrix WebSocket ticket in ticket-file")

    prefix = f"{args.prefix_base.rstrip('/')}/{ticket}"
    target = Path(__file__).resolve().with_name("web_proxy.py")
    sys.argv = [
        str(target),
        "--unix-socket",
        args.unix_socket,
        "--prefix",
        prefix,
        "--public-origin",
        args.public_origin,
    ]
    runpy.run_path(str(target), run_name="__main__")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


class HubError(RuntimeError):
    """Raised when a hub install, uninstall, or restore operation fails."""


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


def _replace_tree_or_file(src: Path, dst: Path) -> None:
    _mkdir_traversable(dst.parent, 0o755)
    _remove_path(dst)
    if src.is_symlink():
        try:
            dst.symlink_to(os.readlink(src))
            return
        except OSError:
            pass
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            symlinks=True,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
        )
        for sub_dir in (dst, *(p for p in dst.rglob("*") if p.is_dir() and not p.is_symlink())):
            try:
                os.chmod(sub_dir, 0o755)
            except OSError:
                pass
    else:
        shutil.copy2(src, dst, follow_symlinks=False)


def _copy_regular_tree_no_symlinks(src_dir: Path, dst_dir: Path) -> None:
    """Copy only non-symlink regular files and directories from an untrusted source tree."""
    _mkdir_traversable(dst_dir, 0o755)
    for root_str, dir_names, file_names in os.walk(src_dir, topdown=True, followlinks=False):
        root_path = Path(root_str)
        if root_path.is_symlink():
            dir_names[:] = []
            continue
        rel = root_path.relative_to(src_dir)
        target_root = dst_dir if str(rel) == "." else (dst_dir / rel)
        _mkdir_traversable(target_root, 0o755)
        safe_dirs: list[str] = []
        for dname in dir_names:
            cand_dir = root_path / dname
            try:
                dlst = os.lstat(cand_dir)
            except OSError:
                continue
            if not stat.S_ISLNK(dlst.st_mode) and stat.S_ISDIR(dlst.st_mode):
                safe_dirs.append(dname)
        dir_names[:] = safe_dirs
        for fname in file_names:
            cand_file = root_path / fname
            try:
                flst = os.lstat(cand_file)
            except OSError:
                continue
            if stat.S_ISLNK(flst.st_mode) or not stat.S_ISREG(flst.st_mode):
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
            if hasattr(os, "O_BINARY"):
                flags |= getattr(os, "O_BINARY")
            fd = os.open(cand_file, flags)
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode):
                    continue
                out_file = target_root / fname
                with os.fdopen(fd, "rb") as rf:
                    fd = -1
                    with out_file.open("wb") as wf:
                        shutil.copyfileobj(rf, wf)
                try:
                    os.chmod(out_file, stat.S_IMODE(fst.st_mode) & 0o644)
                except OSError:
                    pass
            finally:
                if fd >= 0:
                    os.close(fd)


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


def _uses_legacy_motrix_proxy(manifest: dict[str, Any]) -> bool:
    return manifest["id"] == "motrix" and manifest.get("firstPartySocketBridge") is not True


def _is_first_party_socket_bridge(manifest: dict[str, Any]) -> bool:
    """Return True when an installed manifest uses first-party per-plugin socket isolation."""
    if manifest.get("firstPartySocketBridge") is True:
        return True
    # Transitional compatibility for pre-PR#30 devicemanager state files lacking the explicit flag;
    # removable in 1.0.0-hub.6+ once all active installations have upgraded through 1.0.0-hub.5.
    return (
        manifest.get("id") == "devicemanager"
        and manifest.get("firstPartySocketBridge") is not False
    )


class HubInstaller:
    """Manages bundle-v1 installation, legacy restore handover, and boot recovery."""

    def __init__(
        self,
        catalog_dir: Path,
        public_key: Path,
        user_id: str,
        root: Path = Path("/"),
        execute_system: bool = True,
    ) -> None:
        if not USER_ID_RE.fullmatch(user_id):
            raise HubError(f"Invalid Xiaomi user ID: {user_id!r}")
        self.catalog_dir = catalog_dir.resolve()
        self.public_key = public_key.resolve()
        self.user_id = user_id if user_id.startswith("u") else f"u{user_id}"
        self.uid_num = self.user_id.lstrip("u")
        self.root = root.resolve()
        self.execute_system = execute_system

        self.hub_root = self._host("/data/plugin/plugin-hub")
        _mkdir_traversable(self.hub_root, 0o755)
        self.state_dir = self.hub_root / "state"
        self.security_state_dir = self.hub_root / "security"
        self.ui_cache_dir = self.hub_root / "ui-cache"
        self.migrations_dir = self.hub_root / "migrations"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.security_state_dir.mkdir(parents=True, exist_ok=True)
        self.ui_cache_dir.mkdir(parents=True, exist_ok=True)
        self.migrations_dir.mkdir(parents=True, exist_ok=True)
        for priv_dir in (self.state_dir, self.security_state_dir, self.ui_cache_dir, self.migrations_dir):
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

    def _publish_plugin(self, manifest: dict[str, Any]) -> None:
        if self.community_only:
            self.registry.restore_plugin_entry(manifest['id'], None)
        else:
            self.registry.upsert_plugin(manifest, self.user_id)

    def _host(self, abs_posix: str) -> Path:
        if not abs_posix.startswith("/"):
            raise HubError(f"Expected absolute POSIX path: {abs_posix}")
        return self.root / abs_posix.lstrip("/")

    def _run_cmd(self, cmd: list[str]) -> None:
        if not self.execute_system:
            return
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "command failed").strip()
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

    def _restore_legacy_unit_state(
        self, unit_name: str, was_enabled: bool, was_active: bool
    ) -> None:
        if not self.execute_system:
            return
        self._run_cmd_best_effort(["systemctl", "daemon-reload"])
        if was_enabled:
            self._run_cmd_best_effort(["systemctl", "enable", unit_name])
        if was_active:
            self._run_cmd_best_effort(["systemctl", "restart", unit_name])

    def _container_query_running(self, container_name: str) -> bool:
        if not self.execute_system:
            return False
        res = subprocess.run(
            [MOTRIX_DOCKER_BIN, "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0 and res.stdout.strip().lower() == "true"

    def _stop_and_confirm_container_stopped(self, container_name: str) -> None:
        self._run_cmd([MOTRIX_DOCKER_BIN, "stop", container_name])
        if self._container_query_running(container_name):
            raise HubError(f"Container {container_name} is still running after docker stop")

    def _wait_health(self, url: str, timeout: float = 20.0) -> None:
        deadline = time.monotonic() + timeout
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url, timeout=2) as resp:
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

    def _render_template(self, text: str, extra: dict[str, str] | None = None) -> str:
        rendered = (
            text.replace("__NAS_USER_ID__", self.user_id)
            .replace("__NAS_UID__", self.uid_num)
            .replace("__URL_USER_ID__", self.uid_num)
        )
        if extra:
            for placeholder, value in extra.items():
                rendered = rendered.replace(placeholder, value)
        return rendered

    def _detect_nas_ip(self) -> str:
        env_ip = os.environ.get("MOTRIX_NAS_IP", "").strip()
        if env_ip:
            try:
                ipaddress.ip_address(env_ip)
                return env_ip
            except ValueError as exc:
                raise HubError(f"Invalid MOTRIX_NAS_IP: {env_ip!r}") from exc
        if not self.execute_system:
            return "127.0.0.1"
        res = subprocess.run(
            ["ip", "route", "get", "1.1.1.1"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            match = re.search(r"\bsrc\s+([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+)\b", res.stdout)
            if match:
                return match.group(1)
        res_host = subprocess.run(
            ["hostname", "-I"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res_host.returncode == 0:
            for candidate in res_host.stdout.split():
                if not candidate.startswith("127."):
                    try:
                        if isinstance(ipaddress.ip_address(candidate), ipaddress.IPv4Address):
                            return candidate
                    except ValueError:
                        continue
        raise HubError("Unable to determine NAS IPv4 address for Motrix web proxy")

    def _resolve_nas_user_ids(self) -> tuple[int, int] | None:
        if os.name == "nt":
            return None
        try:
            import pwd

            pw = pwd.getpwnam(self.user_id)
            return pw.pw_uid, pw.pw_gid
        except Exception:
            try:
                uid = int(self.uid_num)
                return uid, uid
            except ValueError:
                return None

    def _secure_motrix_backup_dir(
        self, create: bool = True, keep_fd: bool = False
    ) -> tuple[Path, int | None, int | None, int | None]:
        """Ensure /data/backup/plugins/motrix is a real directory owned by root with 0750 service-group read/traverse."""
        motrix_dir = self._host("/data/backup/plugins/motrix")
        ug = self._resolve_nas_user_ids()
        service_uid = ug[0] if ug is not None else None
        service_gid = ug[1] if ug is not None else None
        dir_mode = 0o750 if service_gid is not None else 0o700

        try:
            lst = os.lstat(motrix_dir)
        except FileNotFoundError:
            if not create:
                return motrix_dir, service_uid, service_gid, None
            _mkdir_traversable(motrix_dir.parent, 0o755)
            for shared_ancestor in (self._host("/data/backup"), self._host("/data/backup/plugins")):
                try:
                    anc_lst = os.lstat(shared_ancestor)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(anc_lst.st_mode) or not stat.S_ISDIR(anc_lst.st_mode):
                    raise HubError(f"Refusing non-directory shared backup ancestor: {shared_ancestor}")
                if (stat.S_IMODE(anc_lst.st_mode) & 0o755) != 0o755:
                    try:
                        os.chmod(shared_ancestor, 0o755)
                    except OSError:
                        pass
            motrix_dir.mkdir(mode=dir_mode, exist_ok=True)
            lst = os.lstat(motrix_dir)

        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise HubError(f"Refusing non-directory Motrix credential directory: {motrix_dir}")

        if create:
            for shared_ancestor in (self._host("/data/backup"), self._host("/data/backup/plugins")):
                try:
                    anc_lst = os.lstat(shared_ancestor)
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(anc_lst.st_mode) or not stat.S_ISDIR(anc_lst.st_mode):
                    raise HubError(f"Refusing non-directory shared backup ancestor: {shared_ancestor}")
                if (stat.S_IMODE(anc_lst.st_mode) & 0o755) != 0o755:
                    try:
                        os.chmod(shared_ancestor, 0o755)
                    except OSError:
                        pass

        if os.name != "nt":
            dir_flags = (
                os.O_RDONLY
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_CLOEXEC", 0)
            )
            try:
                dir_fd = os.open(motrix_dir, dir_flags)
            except OSError as exc:
                raise HubError(f"Failed to safely open Motrix credential directory: {exc}") from exc
            success = False
            try:
                fst = os.fstat(dir_fd)
                if (
                    not stat.S_ISDIR(fst.st_mode)
                    or fst.st_ino != lst.st_ino
                    or fst.st_dev != lst.st_dev
                ):
                    raise HubError(f"Motrix credential directory changed during open: {motrix_dir}")
                if hasattr(os, "geteuid") and os.geteuid() == 0:
                    allowed_uids = {0} | ({service_uid} if service_uid is not None else set())
                    if fst.st_uid not in allowed_uids:
                        raise HubError(
                            f"Refusing Motrix credential directory with unexpected owner uid={fst.st_uid}: {motrix_dir}"
                        )
                    if hasattr(os, "fchmod"):
                        os.fchmod(dir_fd, 0o700)
                    if hasattr(os, "fchown"):
                        os.fchown(dir_fd, 0, service_gid if service_gid is not None else 0)
                if hasattr(os, "fchmod"):
                    os.fchmod(dir_fd, dir_mode)
                success = True
            finally:
                if not (keep_fd and success):
                    os.close(dir_fd)
            return motrix_dir, service_uid, service_gid, (dir_fd if keep_fd else None)
        else:
            try:
                os.chmod(motrix_dir, dir_mode)
            except OSError:
                pass
            return motrix_dir, service_uid, service_gid, None

    def _write_root_ticket_file_in_dir(
        self,
        motrix_dir: Path,
        entry_name: str,
        ws_ticket: str,
        service_gid: int | None,
        ticket_mode: int,
        dir_fd: int | None,
    ) -> None:
        create_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        open_target: str | Path = entry_name if dir_fd is not None else (motrix_dir / entry_name)
        open_kwargs: dict[str, Any] = {"dir_fd": dir_fd} if dir_fd is not None else {}
        try:
            fd = os.open(open_target, create_flags, 0o600, **open_kwargs)
        except OSError as exc:
            raise HubError(f"Failed to create Motrix WebSocket ticket file: {exc}") from exc
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                raise HubError(f"Created Motrix WebSocket ticket is not a regular file: {motrix_dir / entry_name}")
            payload = (ws_ticket + "\n").encode("ascii")
            written = 0
            while written < len(payload):
                n = os.write(fd, payload[written:])
                if n <= 0:
                    raise HubError("Short write while saving Motrix WebSocket ticket")
                written += n
            os.fsync(fd)
            if os.name != "nt":
                if hasattr(os, "geteuid") and os.geteuid() == 0 and hasattr(os, "fchown"):
                    os.fchown(fd, 0, service_gid if service_gid is not None else 0)
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, ticket_mode)
            else:
                try:
                    os.chmod(motrix_dir / entry_name, ticket_mode)
                except OSError:
                    pass
        finally:
            os.close(fd)

    def _load_or_create_motrix_ticket(
        self,
        motrix_dir: Path,
        service_uid: int | None,
        service_gid: int | None,
        dir_fd: int | None,
        created_paths: list[Path],
    ) -> str:
        ws_ticket_file = motrix_dir / "ws-ticket"
        ticket_mode = 0o640 if service_gid is not None else 0o600
        open_ro_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        stat_target: str | Path = "ws-ticket" if dir_fd is not None else ws_ticket_file
        dir_kwargs: dict[str, Any] = {"dir_fd": dir_fd} if dir_fd is not None else {}

        need_unlink_empty = False
        try:
            lst = os.stat(stat_target, follow_symlinks=False, **dir_kwargs)
        except FileNotFoundError:
            lst = None

        if lst is not None:
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                raise HubError(f"Refusing non-regular Motrix WebSocket ticket file: {ws_ticket_file}")
            if os.name != "nt" and lst.st_nlink != 1:
                raise HubError(f"Refusing hardlinked Motrix WebSocket ticket file: {ws_ticket_file}")
            try:
                fd = os.open(stat_target, open_ro_flags, **dir_kwargs)
            except OSError as exc:
                raise HubError(f"Failed to safely open Motrix WebSocket ticket file: {exc}") from exc
            replace_service_owned = False
            ws_ticket = ""
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode) or (
                    os.name != "nt"
                    and (fst.st_nlink != 1 or fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev)
                ):
                    raise HubError(f"Refusing non-regular Motrix WebSocket ticket file: {ws_ticket_file}")
                if fst.st_size == 0:
                    need_unlink_empty = True
                else:
                    if fst.st_size > 128:
                        raise HubError("Invalid Motrix WebSocket ticket format")
                    raw_bytes = os.read(fd, 129)
                    try:
                        ws_ticket = raw_bytes.decode("ascii").strip()
                    except UnicodeDecodeError as exc:
                        raise HubError("Invalid Motrix WebSocket ticket encoding") from exc
                    if not MOTRIX_TICKET_RE.fullmatch(ws_ticket):
                        raise HubError("Invalid Motrix WebSocket ticket format")
                    if os.name != "nt":
                        if hasattr(os, "geteuid") and os.geteuid() == 0:
                            allowed_uids = {0} | ({service_uid} if service_uid is not None else set())
                            if fst.st_uid not in allowed_uids:
                                raise HubError(
                                    f"Refusing Motrix WebSocket ticket file with unexpected owner uid={fst.st_uid}: {ws_ticket_file}"
                                )
                            if fst.st_uid != 0:
                                replace_service_owned = True
                            else:
                                if hasattr(os, "fchown"):
                                    os.fchown(fd, 0, service_gid if service_gid is not None else 0)
                                if hasattr(os, "fchmod"):
                                    os.fchmod(fd, ticket_mode)
                        elif hasattr(os, "fchmod"):
                            os.fchmod(fd, ticket_mode)
                    else:
                        try:
                            os.chmod(ws_ticket_file, ticket_mode)
                        except OSError:
                            pass
            finally:
                os.close(fd)

            if replace_service_owned:
                tmp_name = f".ws-ticket.tmp-{os.getpid()}-{secrets.token_hex(4)}"
                try:
                    self._write_root_ticket_file_in_dir(
                        motrix_dir, tmp_name, ws_ticket, service_gid, ticket_mode, dir_fd
                    )
                    if dir_fd is not None:
                        os.replace(tmp_name, "ws-ticket", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    else:
                        os.replace(motrix_dir / tmp_name, ws_ticket_file)
                finally:
                    try:
                        if dir_fd is not None:
                            os.unlink(tmp_name, dir_fd=dir_fd)
                        else:
                            (motrix_dir / tmp_name).unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
                return ws_ticket

            if not need_unlink_empty:
                return ws_ticket

            if dir_fd is not None:
                os.unlink("ws-ticket", dir_fd=dir_fd)
            else:
                ws_ticket_file.unlink()

        ws_ticket = secrets.token_hex(32)
        self._write_root_ticket_file_in_dir(
            motrix_dir, "ws-ticket", ws_ticket, service_gid, ticket_mode, dir_fd
        )
        created_paths.append(ws_ticket_file)
        return ws_ticket

    def _load_or_create_motrix_operator_token(self, created_paths: list[Path]) -> str:
        token_file = self._host("/data/motrix-server/data/operator-token")
        open_ro_flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            lst = os.lstat(token_file)
        except FileNotFoundError:
            lst = None

        if lst is not None:
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
                raise HubError(f"Refusing non-regular Motrix operator token file: {token_file}")
            if os.name != "nt" and lst.st_nlink != 1:
                raise HubError(f"Refusing hardlinked Motrix operator token file: {token_file}")
            try:
                fd = os.open(token_file, open_ro_flags)
            except OSError as exc:
                raise HubError(f"Failed to safely open Motrix operator token file: {exc}") from exc
            try:
                fst = os.fstat(fd)
                if not stat.S_ISREG(fst.st_mode) or (
                    os.name != "nt"
                    and (fst.st_nlink != 1 or fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev)
                ):
                    raise HubError(f"Refusing non-regular Motrix operator token file: {token_file}")
                if fst.st_size > 0:
                    try:
                        operator_token = os.read(fd, 512).decode("utf-8").strip()
                    except UnicodeDecodeError as exc:
                        raise HubError("Invalid Motrix operator token encoding") from exc
                    if not MOTRIX_TOKEN_RE.fullmatch(operator_token):
                        raise HubError("Invalid Motrix operator token format")
                    return operator_token
            finally:
                os.close(fd)
            token_file.unlink()

        if self.execute_system:
            raise HubError(
                "Missing /data/motrix-server/data/operator-token; start motrix-server container first"
            )

        _mkdir_traversable(token_file.parent, 0o755)
        operator_token = secrets.token_urlsafe(32)
        create_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        try:
            fd = os.open(token_file, create_flags, 0o600)
        except OSError as exc:
            raise HubError(f"Failed to create Motrix operator token file: {exc}") from exc
        created_paths.append(token_file)
        try:
            payload = (operator_token + "\n").encode("utf-8")
            written = 0
            while written < len(payload):
                n = os.write(fd, payload[written:])
                if n <= 0:
                    raise HubError("Short write while saving Motrix operator token")
                written += n
            os.fsync(fd)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        return operator_token

    def _ensure_motrix_credentials_and_patch_ui(
        self,
        staging_dir: Path,
        created_paths: list[Path],
    ) -> dict[str, str]:
        motrix_dir, service_uid, service_gid, dir_fd = self._secure_motrix_backup_dir(
            create=True, keep_fd=True
        )
        try:
            ws_ticket = self._load_or_create_motrix_ticket(
                motrix_dir, service_uid, service_gid, dir_fd, created_paths
            )
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        operator_token = self._load_or_create_motrix_operator_token(created_paths)

        launcher_path = staging_dir / "runtime" / "launch_web_proxy.py"
        if launcher_path.parent.is_dir():
            launcher_path.write_text(MOTRIX_PROXY_LAUNCHER_CODE, encoding="utf-8")
            try:
                os.chmod(launcher_path, 0o755)
            except OSError:
                pass

        patch_script = staging_dir / "runtime" / "patch-web-assets.py"
        ui_stage = staging_dir / "ui"
        if patch_script.is_file() and (ui_stage / "assets" / "window-chrome-CZCTzY6z.js").is_file():
            res = subprocess.run(
                [sys.executable, str(patch_script), str(ui_stage), self.uid_num, ws_ticket],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "patch-web-assets.py failed").strip()
                raise HubError(f"Motrix UI asset patching failed: {detail}")

        return {
            "__WS_TICKET__": ws_ticket,
            "__OPERATOR_TOKEN__": operator_token,
            "__NAS_IP__": self._detect_nas_ip(),
        }

    def _deploy_hub_restore_runtime(self, op_id: str) -> Path | None:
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
            services_src = HUB_PACKAGE_DIR / "services"
            if services_src.is_dir():
                shutil.copytree(
                    services_src,
                    hub_pkg_dst / "services",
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
            deployed_tpl = hub_release / "adapters" / "hub-restore" / HUB_RESTORE_UNIT_NAME
            _mkdir_traversable(deployed_tpl.parent, 0o755)
            deployed_tpl.write_bytes(raw_unit.replace("\r\n", "\n").encode("utf-8"))
            (deployed_tpl.parent / "xiaomi-plugin-hub-restore.cron").write_bytes(
                raw_cron.replace("\r\n", "\n").encode("utf-8")
            )
            deployed_boot_sh = deployed_tpl.parent / "boot-restore.sh"
            deployed_boot_sh.write_bytes(raw_boot_sh.replace("\r\n", "\n").encode("utf-8"))
            try:
                os.chmod(deployed_boot_sh, 0o755)
            except OSError:
                pass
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
        restore_unit_target = self._host(f"/etc/systemd/system/{HUB_RESTORE_UNIT_NAME}")
        _atomic_write_file_bytes(restore_unit_target, rendered_unit.encode("utf-8"), mode=0o644)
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
        _atomic_write_file_bytes(self._host(HUB_BOOT_CRON_TARGET), raw_cron_tpl.encode("utf-8"), mode=0o644)
        _atomic_write_file_bytes(self._host(HUB_BOOT_SCRIPT_TARGET), raw_boot_sh_tpl.encode("utf-8"), mode=0o755)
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

    def _needs_legacy_bridge_unit_migration(self, manifest: dict[str, Any]) -> bool:
        """Read-only check whether the installed systemd unit still references legacy hub native-access path."""
        if not _is_first_party_socket_bridge(manifest):
            return False
        legacy_access = "/data/plugin/plugin-hub/native-access.json"
        service_target = self._host(f"/etc/systemd/system/{manifest['service']}")
        if service_target.is_symlink() or not service_target.is_file():
            return False
        try:
            return legacy_access in service_target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False

    def _migrate_legacy_bridge_unit(self, manifest: dict[str, Any]) -> bool:
        """Rewrite legacy plugin-hub NATIVE_ACCESS_FILE paths in installed first-party bridge units."""
        if not _is_first_party_socket_bridge(manifest):
            return False
        legacy_access = "/data/plugin/plugin-hub/native-access.json"
        rel_root = str(manifest["paths"]["releaseRoot"]).rstrip("/")
        new_access = f"{rel_root}/native-access.json"
        cached_unit = self._host(rel_root) / "current" / "config" / manifest["service"]
        service_target = self._host(f"/etc/systemd/system/{manifest['service']}")
        service_modified = False
        for unit_path in (cached_unit, service_target):
            if unit_path.is_symlink() or not unit_path.is_file():
                continue
            try:
                raw_text = unit_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if legacy_access not in raw_text:
                continue
            updated = raw_text.replace(legacy_access, new_access).replace("\r\n", "\n")
            _atomic_write_file_bytes(unit_path, updated.encode("utf-8"), mode=0o644)
            if unit_path == service_target:
                service_modified = True
        return service_modified

    def migrate_installed_gateway_bridges(self) -> list[str]:
        """Provision missing plugin gateway tokens and rewrite legacy units for installed bridges."""
        migrated: list[str] = []
        if not self.state_dir.is_dir():
            return migrated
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
                if not _is_first_party_socket_bridge(manifest):
                    continue
                state_updated = False
                if (
                    isinstance(state.get("manifest"), dict)
                    and "firstPartySocketBridge" not in state["manifest"]
                ):
                    state["manifest"]["firstPartySocketBridge"] = True
                    manifest = validate_manifest(state["manifest"])
                    state_updated = True
                release_root = self._host(manifest["paths"]["releaseRoot"])
                will_change_token = self._needs_plugin_gateway_token_provision(release_root)
                will_migrate_unit = self._needs_legacy_bridge_unit_migration(manifest)
                pending_changed = False
                if will_migrate_unit and state.get("pendingBridgeDaemonReload") is not True:
                    state["pendingBridgeDaemonReload"] = True
                    pending_changed = True
                if (will_migrate_unit or will_change_token) and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    pending_changed = True
                # Write-ahead: persist intent flags BEFORE mutating unit file or token on disk
                if state_updated or pending_changed:
                    atomic_write_json(state_file, state, mode=0o600)
                tok_changed = self._ensure_plugin_gateway_credentials(release_root)
                unit_migrated = self._migrate_legacy_bridge_unit(manifest)
                post_pending_changed = False
                if unit_migrated and state.get("pendingBridgeDaemonReload") is not True:
                    state["pendingBridgeDaemonReload"] = True
                    post_pending_changed = True
                if (unit_migrated or tok_changed) and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    post_pending_changed = True
                if post_pending_changed:
                    atomic_write_json(state_file, state, mode=0o600)
                if state_updated or tok_changed or unit_migrated:
                    migrated.append(manifest["id"])
            except Exception:
                continue
        return migrated

    def _migrate_legacy_data(self, plugin_id: str, created_paths: list[Path]) -> list[str]:
        """Migrate plugin-specific legacy runtime data into persistent storage before starting service."""
        migrated: list[str] = []
        if plugin_id == "dockerctl":
            legacy_tmp_dir = self._host("/tmp/dockerctl")
            legacy_compose = self._host("/tmp/dockerctl/compose")
            persistent_compose = self._host("/data/backup/plugins/dockerctl/compose")
            if (
                not legacy_tmp_dir.is_symlink()
                and not legacy_compose.is_symlink()
                and legacy_compose.is_dir()
            ):
                _mkdir_traversable(self._host("/data/backup/plugins"), 0o755)
                _mkdir_traversable(persistent_compose, 0o700)
                for old_proj in sorted(legacy_compose.iterdir()):
                    if old_proj.is_symlink() or not old_proj.is_dir() or old_proj.name in (".", ".."):
                        continue
                    dst_proj = persistent_compose / old_proj.name
                    if not dst_proj.exists() and not dst_proj.is_symlink():
                        created_paths.append(dst_proj)
                        _copy_regular_tree_no_symlinks(old_proj, dst_proj)
                        migrated.append(old_proj.name)
        elif plugin_id == "pcbackup":
            target_state = self._host("/data/backup/plugins/pcbackup/state")
            if not target_state.exists() and not target_state.is_symlink():
                legacy_etc = self._host(f"/home/{self.user_id}/plugin/pcbackup/etc")
                backup_etc = self._host("/data/backup/plugins/pcbackup/pcbackup/etc")
                source_etc = (
                    legacy_etc
                    if (not legacy_etc.is_symlink() and legacy_etc.is_dir())
                    else (
                        backup_etc
                        if (not backup_etc.is_symlink() and backup_etc.is_dir())
                        else None
                    )
                )
                parent_dir = target_state.parent
                _mkdir_traversable(self._host("/data/backup/plugins"), 0o755)
                _mkdir_traversable(parent_dir, 0o700)
                temp_dir = Path(tempfile.mkdtemp(prefix=".state-migrate-", dir=str(parent_dir)))
                try:
                    if source_etc is not None:
                        _copy_regular_tree_no_symlinks(source_etc, temp_dir)
                    created_paths.append(target_state)
                    os.replace(temp_dir, target_state)
                    if source_etc is not None:
                        migrated.append(str(source_etc))
                finally:
                    if temp_dir.is_dir():
                        shutil.rmtree(temp_dir, ignore_errors=True)
        return migrated

    def _disarm_legacy_restore(
        self,
        plugin_id: str,
        managed_service: str,
        rollback_journal: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Take over from legacy minas_plugin deploy2.sh restore service with transactional rollback tracking."""
        legacy_restore_unit_name = f"{plugin_id}-restore.service"
        legacy_service_unit_name = f"{plugin_id}.service"
        legacy_restore_unit = self._host(f"/etc/systemd/system/{legacy_restore_unit_name}")
        legacy_restore_script = self._host(f"/data/backup/plugins/{plugin_id}/restore.sh")
        legacy_service_unit = self._host(f"/etc/systemd/system/{legacy_service_unit_name}")
        migration_target = self.migrations_dir / plugin_id
        actions: dict[str, Any] = {"disarmed": False, "archived": []}

        if plugin_id == "motrix":
            self._secure_motrix_backup_dir(create=False)

        def _archive_item(src: Path, archive_name: str, unit_name: str | None) -> None:
            if not src.exists() and not src.is_symlink():
                return
            was_enabled = self._unit_query("is-enabled", unit_name) if unit_name else False
            was_active = self._unit_query("is-active", unit_name) if unit_name else False
            archived_dst = migration_target / archive_name

            # Register in rollback_journal BEFORE any side effect (disable or file copy)
            journal_entry: dict[str, Any] = {
                "original": src,
                "archived": archived_dst,
                "prev_archive_backup": None,
                "file_archived": False,
                "unit_name": unit_name,
                "was_enabled": was_enabled,
                "was_active": was_active,
                "unit_disabled": False,
            }
            if rollback_journal is not None:
                rollback_journal.append(journal_entry)

            if unit_name:
                self._run_cmd(["systemctl", "disable", "--now", unit_name])
                journal_entry["unit_disabled"] = True

            migration_target.mkdir(parents=True, exist_ok=True)
            had_previous_archive = archived_dst.exists() or archived_dst.is_symlink()
            if had_previous_archive and rollback_journal is not None:
                prev_archive_backup = migration_target / f"{archive_name}.prev-bak"
                _replace_tree_or_file(archived_dst, prev_archive_backup)
                journal_entry["prev_archive_backup"] = prev_archive_backup

            _replace_tree_or_file(src, archived_dst)
            journal_entry["file_archived"] = True
            _remove_path(src)
            actions["archived"].append(str(archived_dst))

        has_legacy_restore_script = False
        if legacy_restore_script.exists() or legacy_restore_script.is_symlink():
            script_lst = os.lstat(legacy_restore_script)
            if stat.S_ISLNK(script_lst.st_mode) or not stat.S_ISREG(script_lst.st_mode):
                raise HubError(
                    f"Refusing non-regular legacy restore script: {legacy_restore_script}"
                )
            if os.name != "nt" and script_lst.st_nlink != 1:
                raise HubError(
                    f"Refusing hardlinked legacy restore script: {legacy_restore_script}"
                )
            if (
                os.name != "nt"
                and hasattr(os, "geteuid")
                and os.geteuid() == 0
                and script_lst.st_uid != 0
            ):
                raise HubError(
                    f"Refusing legacy restore script not owned by root: {legacy_restore_script}"
                )
            has_legacy_restore_script = True

        if legacy_restore_unit.exists() or legacy_restore_unit.is_symlink():
            _archive_item(
                legacy_restore_unit,
                f"{legacy_restore_unit_name}.legacy",
                legacy_restore_unit_name,
            )
            actions["disarmed"] = True

        if has_legacy_restore_script:
            _archive_item(legacy_restore_script, "restore.sh.legacy", None)
            actions["disarmed"] = True

        if managed_service != legacy_service_unit_name and (
            legacy_service_unit.exists() or legacy_service_unit.is_symlink()
        ):
            _archive_item(
                legacy_service_unit,
                f"{legacy_service_unit_name}.legacy",
                legacy_service_unit_name,
            )

        if plugin_id == "motrix":
            legacy_motrix_nginx = self._host("/etc/nginx/conf.d/luci/motrix.conf")
            if legacy_motrix_nginx.exists() or legacy_motrix_nginx.is_symlink():
                _archive_item(legacy_motrix_nginx, "motrix.conf.legacy", None)
                actions["disarmed"] = True

        return actions

    def _restore_legacy_journal(self, plugin_id: str, rollback_journal: list[dict[str, Any]]) -> None:
        for item in reversed(rollback_journal):
            orig: Path = item["original"]
            archived: Path = item["archived"]
            prev_bak: Path | None = item["prev_archive_backup"]
            if item.get("file_archived"):
                if archived.exists() or archived.is_symlink():
                    _replace_tree_or_file(archived, orig)
                    _remove_path(archived)
            else:
                if (orig.exists() or orig.is_symlink()) and (
                    archived.exists() or archived.is_symlink()
                ):
                    _remove_path(archived)
            if prev_bak is not None and (prev_bak.exists() or prev_bak.is_symlink()):
                _replace_tree_or_file(prev_bak, archived)
                _remove_path(prev_bak)
            unit_name: str | None = item["unit_name"]
            if unit_name and item.get("unit_disabled"):
                self._restore_legacy_unit_state(
                    unit_name, bool(item["was_enabled"]), bool(item["was_active"])
                )
        migration_target = self.migrations_dir / plugin_id
        if migration_target.is_dir() and not any(migration_target.iterdir()):
            shutil.rmtree(migration_target, ignore_errors=True)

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

    def install(self, package_id: str) -> dict[str, Any]:
        pkg = self._find_package(package_id)
        bundle_path = self._resolve_catalog_artifact(pkg["bundle"])
        sig_path = self._resolve_catalog_artifact(pkg["signature"])
        if sha256_digest(bundle_path) != pkg["sha256"]:
            raise HubError("Bundle SHA-256 mismatch")
        try:
            verify_detached(bundle_path, sig_path, self.public_key)
        except SignatureError as exc:
            raise HubError(str(exc)) from exc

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
                manifest = validate_manifest(raw_manifest)
            except (OSError, json.JSONDecodeError, SignatureError) as exc:
                raise HubError(f"Invalid bundle manifest or payload: {exc}") from exc

            if manifest["id"] != pkg["id"] or manifest["version"] != pkg["version"]:
                raise HubError("Catalog package identity does not match bundle manifest")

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
                self.registry.check_conflicts(
                    current_reg, manifest["id"], manifest["pluginId"], manifest["port"]
                )
            except RegistryError as exc:
                raise HubError(str(exc)) from exc

            previous_registry_entry = (
                json.loads(json.dumps(current_reg[manifest["id"]], ensure_ascii=False))
                if manifest["id"] in current_reg
                else None
            )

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
            state_file = self.state_dir / f"{manifest['id']}.json"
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
                "hub_restore_unit": hub_restore_unit,
            }
            if will_update_hub_current:
                tracked["hub_current"] = hub_current
            had_existing: dict[str, bool] = {}
            for key, path in tracked.items():
                had_existing[key] = path.exists() or path.is_symlink()
                if had_existing[key]:
                    _replace_tree_or_file(path, backup_dir / key)

            legacy_rollback_journal: list[dict[str, Any]] = []
            migrated_data_paths: list[Path] = []
            created_gateway_paths: list[Path] = []
            created_hub_release: Path | None = None
            motrix_container_was_running = False
            motrix_container_started = False
            new_service_started = False
            registry_modified = False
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

            try:
                migration_info = self._disarm_legacy_restore(
                    manifest["id"], manifest["service"], rollback_journal=legacy_rollback_journal
                )
                migrated_items = self._migrate_legacy_data(manifest["id"], migrated_data_paths)
                if migrated_items:
                    if manifest["id"] == "dockerctl":
                        migration_info["migratedCompose"] = migrated_items
                    else:
                        migration_info["migratedState"] = migrated_items
                extra_vars: dict[str, str] | None = None
                if _uses_legacy_motrix_proxy(manifest):
                    extra_vars = self._ensure_motrix_credentials_and_patch_ui(
                        staging_dir, migrated_data_paths
                    )
                created_hub_release = self._deploy_hub_restore_runtime(op_id)

                _replace_tree_or_file(staging_dir / "runtime", release_dir)
                self._install_requirements(staging_dir, manifest, release_dir)
                _replace_tree_or_file(staging_dir / "ui", ui_cache)
                _replace_tree_or_file(staging_dir / "ui", ui_target)
                _link_or_copy_dir(ui_target, www_link)
                _replace_tree_or_file(staging_dir / "icon", icon_target)
                if icon_target.is_file() and not icon_target.is_symlink():
                    try:
                        os.chmod(icon_target, 0o644)
                    except OSError:
                        pass

                svc_extra = (
                    {"__NAS_IP__": extra_vars["__NAS_IP__"]}
                    if extra_vars and "__NAS_IP__" in extra_vars
                    else None
                )
                svc_content = self._render_template(
                    (staging_dir / "config" / manifest["service"]).read_text(encoding="utf-8"),
                    extra=svc_extra,
                ).replace("\r\n", "\n")
                nginx_content = self._render_template(
                    (staging_dir / "config" / manifest["nginx"]).read_text(encoding="utf-8"),
                    extra=extra_vars,
                ).replace("\r\n", "\n")
                _atomic_write_file_bytes(service_target, svc_content.encode("utf-8"), mode=0o644)
                _atomic_write_file_bytes(
                    nginx_target,
                    nginx_content.encode("utf-8"),
                    mode=0o600 if _uses_legacy_motrix_proxy(manifest) else 0o644,
                )

                _link_or_copy_dir(release_dir, current_link)
                self._ensure_plugin_gateway_credentials(release_root, created_gateway_paths)

                self._run_cmd(["nginx", "-t"])
                self._run_cmd(["systemctl", "daemon-reload"])
                self._run_cmd(["systemctl", "enable", HUB_RESTORE_UNIT_NAME])
                hub_restore_enabled_here = True
                self._run_cmd(["systemctl", "enable", manifest["service"]])
                service_enabled_here = True
                if _uses_legacy_motrix_proxy(manifest):
                    motrix_container_was_running = self._container_query_running(
                        MOTRIX_CONTAINER_NAME
                    )
                    motrix_container_started = True
                    self._run_cmd([MOTRIX_DOCKER_BIN, "start", MOTRIX_CONTAINER_NAME])
                    egress_script = current_link / "ensure-egress.sh"
                    if egress_script.is_file():
                        self._run_cmd(["/bin/sh", str(egress_script)])
                new_service_started = True
                self._run_cmd(["systemctl", "restart", manifest["service"]])
                self._run_cmd(["systemctl", "reload", "nginx"])
                if self.execute_system:
                    self._wait_health(f"http://127.0.0.1:{manifest['port']}{manifest['healthPath']}")
                    if _is_first_party_socket_bridge(manifest):
                        from .native_entry import MANAGED_APP_BRIDGES

                        self._wait_unix_socket_health(
                            self._host(MANAGED_APP_BRIDGES[manifest["id"]][1]), "/healthz"
                        )
                    elif _uses_legacy_motrix_proxy(manifest):
                        self._wait_unix_socket_health(
                            self._host(MOTRIX_PROXY_SOCK_PATH), manifest["healthPath"]
                        )

                self._publish_plugin(manifest)
                registry_modified = True
                state_payload = {
                    "managed": True,
                    "installedAt": int(time.time()),
                    "userId": self.user_id,
                    "manifest": manifest,
                    "release": str(release_dir),
                    "legacyMigration": migration_info,
                }
                atomic_write_json(state_file, state_payload, mode=0o600)
                for item in legacy_rollback_journal:
                    if item["prev_archive_backup"] is not None:
                        _remove_path(item["prev_archive_backup"])
                # Prune superseded release directories now that the new release is active and recorded.
                releases_root = release_root / "releases"
                if releases_root.is_dir():
                    keep_releases: set[Path] = {release_dir}
                    try:
                        keep_releases.add(release_dir.resolve())
                    except OSError:
                        pass
                    if current_link.exists() or current_link.is_symlink():
                        try:
                            keep_releases.add(current_link.resolve())
                        except OSError:
                            pass
                    for child in list(releases_root.iterdir()):
                        if child in keep_releases:
                            continue
                        try:
                            if child.resolve() in keep_releases:
                                continue
                        except OSError:
                            pass
                        try:
                            _remove_path(child)
                        except OSError:
                            pass
                if created_hub_release is not None:
                    hub_releases_root = self.hub_root / "releases"
                    if hub_releases_root.is_dir():
                        keep_hub_releases: set[Path] = {created_hub_release}
                        for candidate_keep in (
                            created_hub_release,
                            hub_current,
                            HUB_PACKAGE_DIR.parent,
                        ):
                            try:
                                keep_hub_releases.add(candidate_keep.resolve())
                            except OSError:
                                pass
                        for child in list(hub_releases_root.iterdir()):
                            if child in keep_hub_releases:
                                continue
                            try:
                                if child.resolve() in keep_hub_releases:
                                    continue
                            except OSError:
                                pass
                            try:
                                _remove_path(child)
                            except OSError:
                                pass
            except Exception as exc:
                if new_service_started:
                    # Confirm the running new writer is stopped BEFORE touching program files or starting legacy writer
                    try:
                        self._stop_and_confirm_service_stopped(manifest["service"])
                    except Exception as stop_exc:
                        preserve_backup_on_abort = True
                        raise HubError(
                            f"Installation failed ({exc}), and rollback was aborted because "
                            f"{manifest['service']} could not be confirmed stopped ({stop_exc}); "
                            f"current program and user data were preserved to prevent concurrent writers"
                        ) from exc
                if (
                    manifest["id"] == "motrix"
                    and motrix_container_started
                    and not motrix_container_was_running
                ):
                    try:
                        self._stop_and_confirm_container_stopped(MOTRIX_CONTAINER_NAME)
                    except Exception as stop_exc:
                        preserve_backup_on_abort = True
                        raise HubError(
                            f"Installation failed ({exc}), and rollback was aborted because "
                            f"container {MOTRIX_CONTAINER_NAME} could not be confirmed stopped ({stop_exc}); "
                            f"current program and user data were preserved to prevent orphaned download writer"
                        ) from exc
                if self.execute_system:
                    if service_enabled_here and (not had_existing["service"] or not was_service_enabled):
                        self._run_cmd_best_effort(["systemctl", "disable", manifest["service"]])
                    if hub_restore_enabled_here and (not had_existing["hub_restore_unit"] or not was_hub_restore_enabled):
                        self._run_cmd_best_effort(["systemctl", "disable", HUB_RESTORE_UNIT_NAME])
                for key, path in tracked.items():
                    _remove_path(path)
                    if had_existing[key]:
                        _replace_tree_or_file(backup_dir / key, path)
                _remove_path(release_dir)
                if created_hub_release is not None:
                    _remove_path(created_hub_release)
                for gw_path in reversed(created_gateway_paths):
                    _remove_path(gw_path)
                if not new_service_started:
                    for migrated_path in reversed(migrated_data_paths):
                        _remove_path(migrated_path)
                if registry_modified:
                    self.registry.restore_plugin_entry(manifest["id"], previous_registry_entry)
                self._restore_legacy_journal(manifest["id"], legacy_rollback_journal)
                if self.execute_system:
                    self._run_cmd_best_effort(["systemctl", "daemon-reload"])
                    self._run_cmd_best_effort(["nginx", "-t"])
                    if had_existing["service"]:
                        self._run_cmd_best_effort(["systemctl", "restart", manifest["service"]])
                    self._run_cmd_best_effort(["systemctl", "reload", "nginx"])
                if isinstance(exc, HubError):
                    raise
                raise HubError(f"Installation failed and was rolled back: {exc}") from exc

            return {
                "ok": True,
                "id": manifest["id"],
                "version": manifest["version"],
                "legacyMigration": migration_info,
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

    def uninstall(self, package_id: str) -> dict[str, Any]:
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

        self._disarm_legacy_restore(manifest["id"], manifest["service"])
        self._run_cmd(["systemctl", "disable", "--now", manifest["service"]])
        if _uses_legacy_motrix_proxy(manifest):
            self._stop_and_confirm_container_stopped(MOTRIX_CONTAINER_NAME)

        ui_key = manifest["paths"]["uiKey"]
        cleanup_paths = [
            self._host(f"/etc/nginx/conf.d/luci/{manifest['nginx']}"),
            self._host(f"/etc/systemd/system/{manifest['service']}"),
            self._host(f"/data/plugin/www/{self.user_id}/{ui_key}"),
            self._host(f"/home/{self.user_id}/plugin/{ui_key}/src/ui"),
            self._host(f"/data/plugin/www/icon/{manifest['paths']['iconName']}"),
            self.ui_cache_dir / manifest["id"],
            release_root / "current",
            release_root / "native-access.json",
            release_root / "gateway-proxy-token",
        ]
        for path in cleanup_paths:
            _remove_path(path)
        if raw_releases_root.is_symlink():
            raise HubError("Managed releases directory must not be a symlink")
        if raw_releases_root.is_dir():
            shutil.rmtree(raw_releases_root)

        if self.community_only:
            self.registry.restore_plugin_entry(manifest['id'], None)
        else:
            self.registry.remove_plugin(manifest["id"])
        _remove_path(state_file)

        self._run_cmd(["systemctl", "daemon-reload"])
        self._run_cmd(["nginx", "-t"])
        self._run_cmd(["systemctl", "reload", "nginx"])
        return {"ok": True, "id": package_id, "dataPreserved": True}

    def restore_managed(self) -> dict[str, Any]:
        """Re-materialize volatile UI directories, www links, and .list entries after NAS reboot."""
        restored: list[str] = []
        failed: list[dict[str, str]] = []
        state_files = sorted(self.state_dir.glob("*.json")) if self.state_dir.is_dir() else []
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

                self._disarm_legacy_restore(plugin_id, manifest["service"])
                if ui_cache.is_dir() and not (ui_target / "index.html").is_file():
                    _replace_tree_or_file(ui_cache, ui_target)
                if ui_target.is_dir() and not www_link.exists():
                    _link_or_copy_dir(ui_target, www_link)

                self._publish_plugin(manifest)
                state_dirty = False
                if (
                    _is_first_party_socket_bridge(manifest)
                    and isinstance(state.get("manifest"), dict)
                    and "firstPartySocketBridge" not in state["manifest"]
                ):
                    state["manifest"]["firstPartySocketBridge"] = True
                    manifest = validate_manifest(state["manifest"])
                    state_dirty = True
                release_root = self._host(manifest["paths"]["releaseRoot"])
                is_bridge = _is_first_party_socket_bridge(manifest)
                will_change_token = is_bridge and self._needs_plugin_gateway_token_provision(release_root)
                will_migrate_unit = self._needs_legacy_bridge_unit_migration(manifest)
                needs_reload = bool(state.get("pendingBridgeDaemonReload")) or will_migrate_unit
                needs_restart = bool(state.get("pendingBridgeRestart")) or will_migrate_unit or will_change_token
                if needs_reload and state.get("pendingBridgeDaemonReload") is not True:
                    state["pendingBridgeDaemonReload"] = True
                    state_dirty = True
                if needs_restart and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    state_dirty = True
                # Write-ahead: durably record reload/restart intent BEFORE mutating unit or credentials
                if state_dirty:
                    atomic_write_json(state_file, state, mode=0o600)
                tok_changed = self._ensure_plugin_gateway_credentials(release_root)
                unit_migrated = self._migrate_legacy_bridge_unit(manifest)
                post_dirty = False
                if unit_migrated and state.get("pendingBridgeDaemonReload") is not True:
                    state["pendingBridgeDaemonReload"] = True
                    needs_reload = True
                    post_dirty = True
                if (unit_migrated or (tok_changed and is_bridge)) and state.get("pendingBridgeRestart") is not True:
                    state["pendingBridgeRestart"] = True
                    needs_restart = True
                    post_dirty = True
                if post_dirty:
                    atomic_write_json(state_file, state, mode=0o600)
                if self.execute_system:
                    if _uses_legacy_motrix_proxy(manifest):
                        subprocess.run(
                            ["/data/docker/docker", "start", "motrix-server"],
                            capture_output=True,
                            check=False,
                        )
                        egress_script = (
                            self._host(manifest["paths"]["releaseRoot"])
                            / "current"
                            / "ensure-egress.sh"
                        )
                        if egress_script.is_file():
                            subprocess.run(
                                ["/bin/sh", str(egress_script)],
                                capture_output=True,
                                check=False,
                            )
                    if needs_reload:
                        reload_proc = subprocess.run(
                            ["systemctl", "daemon-reload"],
                            capture_output=True,
                            text=True,
                            check=False,
                        )
                        if reload_proc.returncode != 0:
                            err_detail = (reload_proc.stderr or reload_proc.stdout or "").strip()
                            raise HubError(
                                f"systemctl daemon-reload failed ({reload_proc.returncode})"
                                + (f": {err_detail}" if err_detail else "")
                            )
                        if state.pop("pendingBridgeDaemonReload", None) is not None:
                            atomic_write_json(state_file, state, mode=0o600)
                    if needs_restart:
                        restart_proc = subprocess.run(
                            ["systemctl", "restart", manifest["service"]],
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
                failed.append(
                    {
                        "stateFile": HUB_STORE_UNIT_NAME,
                        "error": f"systemctl start {HUB_STORE_UNIT_NAME} failed ({hub_start_proc.returncode})"
                        + (f": {err_detail}" if err_detail else ""),
                    }
                )
        if self.execute_system:
            self._replay_persisted_bridge_nat()
        res: dict[str, Any] = {"ok": not failed, "restored": restored}
        if failed:
            res["failed"] = failed
        return res

    def _replay_persisted_bridge_nat(self) -> None:
        """Idempotently replay persisted opt-in docker0 POSTROUTING MASQUERADE rule on reboot."""
        nat_state_path = self._host(BRIDGE_NAT_STATE_TARGET)
        try:
            st = os.lstat(nat_state_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            print(f"[plugin-hub] bridge NAT state unreadable ({type(exc).__name__}); skipping replay", file=sys.stderr)
            return
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            print("[plugin-hub] refusing non-regular or symlink bridge NAT state file", file=sys.stderr)
            return
        if os.name != "nt" and self.root == Path("/") and st.st_uid != 0:
            print("[plugin-hub] refusing non-root bridge NAT state file", file=sys.stderr)
            return
        if st.st_size > 16384:
            print("[plugin-hub] bridge NAT state file exceeds size limit; skipping replay", file=sys.stderr)
            return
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
                return
            doc = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            print(f"[plugin-hub] bridge NAT state parse failed ({type(exc).__name__}); skipping replay", file=sys.stderr)
            return
        if not isinstance(doc, dict) or doc.get("enabled") is not True:
            return
        cidr = validate_rfc1918_ipv4_cidr(doc.get("docker0Cidr") or doc.get("subnet"))
        if not cidr:
            print("[plugin-hub] bridge NAT state has invalid RFC1918 CIDR; skipping replay", file=sys.stderr)
            return
        check_cmd = [IPTABLES_BIN, "-t", "nat", "-C", "POSTROUTING", "-s", cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
        add_cmd = [IPTABLES_BIN, "-t", "nat", "-A", "POSTROUTING", "-s", cidr, "!", "-o", "docker0", "-j", "MASQUERADE"]
        try:
            chk = subprocess.run(check_cmd, capture_output=True, text=True, check=False)
            if chk.returncode == 0:
                return
            add_proc = subprocess.run(add_cmd, capture_output=True, text=True, check=False)
            if add_proc.returncode != 0:
                print(
                    f"[plugin-hub] bridge NAT replay failed (rc={add_proc.returncode}); continuing restore",
                    file=sys.stderr,
                )
        except OSError as exc:
            print(f"[plugin-hub] bridge NAT replay error ({type(exc).__name__}); continuing restore", file=sys.stderr)

    def installed(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for state_file in sorted(self.state_dir.glob("*.json")):
            try:
                state = self._read_state_file(state_file)
                manifest = validate_manifest(state.get("manifest"))
                out[manifest["id"]] = manifest["version"]
            except Exception:
                continue
        return out

    def inventory(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for key, record in self.registry.load().items():
            if not isinstance(record, dict):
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

    def catalog_status(self, *, market_prefix: str | None = None) -> dict[str, Any]:
        """Return verified catalog enriched with unified categories, navigation, install status, and official app coexistence."""
        try:
            catalog = load_verified_catalog(self.catalog_dir, self.public_key)
        except SignatureError as exc:
            raise HubError(str(exc)) from exc

        inv = self.inventory()
        reg = self.registry.load()
        catalog_ids: set[str] = set()
        enriched: list[dict[str, Any]] = []

        for raw_pkg in catalog["packages"]:
            pkg = dict(raw_pkg)
            pkg_id = pkg["id"]
            catalog_ids.add(pkg_id)
            cat = str(pkg.get("category", "monitoring"))
            pkg["category"] = cat if cat in CATEGORY_LABELS else "monitoring"
            pkg["categoryLabel"] = pkg.get("categoryLabel") or CATEGORY_LABELS[pkg["category"]]

            ui_key = str(pkg.get("uiKey") or pkg_id)
            pkg["uiKey"] = ui_key
            pkg["entryUrl"] = f"/plugin/{self.uid_num}/{ui_key}/"
            if self.community_only or market_prefix is not None:
                bridge_active = _is_first_party_socket_bridge(raw_pkg)
                st_file = self.state_dir / f"{pkg_id}.json"
                if st_file.is_file() and not st_file.is_symlink():
                    try:
                        st_doc = self._read_state_file(st_file)
                        if isinstance(st_doc.get("manifest"), dict):
                            bridge_active = _is_first_party_socket_bridge(st_doc["manifest"])
                    except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                        bridge_active = False
                if bridge_active:
                    prefix = market_prefix if market_prefix is not None else f"/plugin/{self.uid_num}/pluginhub"
                    pkg["entryUrl"] = f"{prefix}/apps/{pkg_id}/index.html#/"

            item_inv = inv.get(pkg_id)
            if not item_inv:
                pkg["installedVersion"] = None
                pkg["managed"] = False
                pkg["status"] = "not_installed"
                pkg["statusLabel"] = "未安装"
            elif not item_inv.get("managed"):
                pkg["installedVersion"] = item_inv.get("version")
                pkg["managed"] = False
                pkg["status"] = "external"
                pkg["statusLabel"] = "外部安装"
            elif pkg_id not in reg and not self.community_only:
                pkg["installedVersion"] = item_inv["version"]
                pkg["managed"] = True
                pkg["entryUrl"] = None
                pkg["status"] = "entry_missing"
                pkg["statusLabel"] = "客户端入口已移除"
            else:
                installed_ver = str(item_inv.get("version") or "")
                pkg["installedVersion"] = installed_ver
                pkg["managed"] = True
                try:
                    ver_cmp = compare_semver(str(pkg["version"]), installed_ver)
                except ValueError:
                    ver_cmp = 0 if installed_ver == str(pkg["version"]) else 1
                if ver_cmp == 0:
                    pkg["status"] = "installed"
                    pkg["statusLabel"] = "已安装"
                elif ver_cmp > 0:
                    pkg["status"] = "update_available"
                    pkg["statusLabel"] = "可更新"
                else:
                    pkg["status"] = "rollback_available"
                    pkg["statusLabel"] = "可回退"

            enriched.append(pkg)

        official_apps: list[dict[str, Any]] = []
        for key, record in sorted(reg.items()):
            if key in catalog_ids or key in ("communitystore", "pluginhub"):
                continue
            if not isinstance(record, dict):
                continue
            info = record.get("info") if isinstance(record.get("info"), dict) else {}
            frontend = record.get("frontend") if isinstance(record.get("frontend"), dict) else {}
            official_apps.append(
                {
                    "id": key,
                    "name": str(info.get("name") or frontend.get("title") or key),
                    "status": str(record.get("status") or "running"),
                    "pluginId": info.get("id"),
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
