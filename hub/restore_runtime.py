"""Boot recovery, Hub restore runtime deployment, and retained record management."""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import log_utils
from .docker_mount_guard import check_and_correct_docker_mount
from .installer_primitives import (
    DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE,
    HubError,
    _atomic_write_file_bytes,
    _is_same_dir,
    _link_or_copy_dir,
    _mkdir_traversable,
    _replace_tree_or_file,
)
from .manifest import compare_semver, resolve_manifest_lifecycle, validate_manifest
from .native_paths import socket_bridge_enabled
from .registry import atomic_write_json
from .security import SecurityBoundaryError

HUB_STORE_UNIT_NAME = "xiaomi-plugin-hub.service"
HUB_RESTORE_UNIT_NAME = "xiaomi-plugin-hub-restore.service"
HUB_BOOT_CRON_FILENAME = "xiaomi-plugin-hub-restore"
HUB_BOOT_CRON_TARGET = f"/etc/cron.d/{HUB_BOOT_CRON_FILENAME}"
HUB_BOOT_SCRIPT_TARGET = "/data/plugin/plugin-hub/boot-restore.sh"
HUB_POOL_HOTPLUG_FILENAME = "50.xiaomi-plugin-hub"
HUB_POOL_HOTPLUG_TARGET = f"/etc/syshotplug/pool/{HUB_POOL_HOTPLUG_FILENAME}"
DEFAULT_DOCKER_BIN = "/data/docker/docker"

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

DEFAULT_HUB_RESTORE_TEMPLATE = """[Unit]
Description=Xiaomi NAS Plugin Hub Managed Boot Restore
RequiresMountsFor=/data
After=local-fs.target network-online.target
Before=nginx.service xiaomi-dockerctl.service xiaomi-pcbackup.service motrix-web-proxy.service xiaomi-device-manager.service xiaomi-webdav.service xiaomi-qbittorrent.service xiaomi-115-sync.service xiaomi-aliyundrive-sync.service xiaomi-nvr.service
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


def write_retained_record(
    installer: Any,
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
    write_json: Callable[..., Any] | None = None,
) -> None:
    writer = atomic_write_json if write_json is None else write_json
    prev = None if reset_watermark else (
        existing_retained if existing_retained is not None else installer._read_retained_record(package_id)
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
        "userId": installer.user_id,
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
    writer(installer.retained_dir / f"{package_id}.json", payload, mode=0o600)
    if icon_bytes is not None and len(icon_bytes) <= 2 * 1024 * 1024:
        _atomic_write_file_bytes(installer.retained_dir / f"{package_id}.png", icon_bytes, mode=0o644)


def deploy_hub_restore_runtime(
    installer: Any,
    op_id: str,
    *,
    hub_package_dir: Path = HUB_PACKAGE_DIR,
) -> Path | None:
    """Deploy Hub CLI runtime into a new release dir (unless running from current) and write restore unit."""
    hub_current = installer.hub_root / "current"
    current_hub_pkg = hub_current / "hub"
    created_hub_release: Path | None = None

    if HUB_RESTORE_TEMPLATE_PATH.is_file():
        raw_unit = HUB_RESTORE_TEMPLATE_PATH.read_text(encoding="utf-8")
    else:
        raw_unit = DEFAULT_HUB_RESTORE_TEMPLATE

    if not _is_same_dir(current_hub_pkg, hub_package_dir):
        hub_release = installer.hub_root / "releases" / f"hub-{op_id}"
        hub_pkg_dst = hub_release / "hub"
        _mkdir_traversable(hub_pkg_dst, 0o755)
        for py_file in sorted(hub_package_dir.glob("*.py")):
            shutil.copy2(py_file, hub_pkg_dst / py_file.name)
        shutil.copy2(hub_package_dir / "VERSION", hub_pkg_dst)
        shutil.copy2(hub_package_dir / "official-release-key.sha256", hub_pkg_dst)
        web_src = hub_package_dir / "web"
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
        native_adapter = HUB_PACKAGE_DIR.parent / "adapters" / "hub-store"
        if native_adapter.is_dir():
            native_dst = hub_release / "adapters" / "hub-store"
            shutil.copytree(
                native_adapter,
                native_dst,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
            )
            for cgi_name in ("native-api.cgi", "native-page.cgi"):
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

    rendered_unit = installer._render_template(raw_unit).replace("\r\n", "\n")
    extra_before_units: list[str] = []
    if installer.state_dir.is_dir() and not installer.state_dir.is_symlink():
        for st_path in sorted(installer.state_dir.glob("*.json")):
            if st_path.is_symlink() or not st_path.is_file():
                continue
            try:
                st_data = installer._read_state_file(st_path)
                st_manifest = st_data.get("manifest")
                if isinstance(st_manifest, dict) and st_data.get("managed") is True:
                    lc = resolve_manifest_lifecycle(st_manifest, plugin_id=st_manifest.get("id"))
                    unit_name = st_manifest.get("service")
                    if lc["bootRestoreBefore"] and isinstance(unit_name, str) and unit_name not in extra_before_units:
                        extra_before_units.append(unit_name)
            except (OSError, UnicodeDecodeError, ValueError, SecurityBoundaryError):
                continue
    if extra_before_units:
        def _append_before(match: re.Match[str]) -> str:
            existing = match.group(1).split()
            additions = [u for u in extra_before_units if u not in existing]
            return "Before=" + " ".join((*existing, *additions))
        rendered_unit = re.sub(r"^Before=(.+)$", _append_before, rendered_unit, count=1, flags=re.M)
    restore_unit_target = installer._host(f"/etc/systemd/system/{HUB_RESTORE_UNIT_NAME}")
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
    raw_pool_hotplug_tpl = (
        HUB_POOL_HOTPLUG_TEMPLATE_PATH.read_text(encoding="utf-8")
        if HUB_POOL_HOTPLUG_TEMPLATE_PATH.is_file()
        else DEFAULT_HUB_POOL_HOTPLUG_TEMPLATE
    ).replace("\r\n", "\n")
    _atomic_write_file_bytes(installer._host(HUB_BOOT_CRON_TARGET), raw_cron_tpl.encode("utf-8"), mode=0o644)
    _atomic_write_file_bytes(installer._host(HUB_BOOT_SCRIPT_TARGET), raw_boot_sh_tpl.encode("utf-8"), mode=0o755)
    _atomic_write_file_bytes(
        installer._host(HUB_POOL_HOTPLUG_TARGET), raw_pool_hotplug_tpl.encode("utf-8"), mode=0o755
    )
    native_access_path = installer.hub_root / "native-access.json"
    proxy_token_path = installer.hub_root / "gateway-proxy-token"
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


def restore_managed(
    installer: Any,
    *,
    run_subprocess: Callable[..., Any] | None = None,
    docker_mount_checker: Callable[..., Any] | None = None,
    write_json: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Re-materialize volatile UI directories, www links, and managed services after NAS reboot without writing .list entries."""
    runner = subprocess.run if run_subprocess is None else run_subprocess
    mount_checker = check_and_correct_docker_mount if docker_mount_checker is None else docker_mount_checker
    writer = atomic_write_json if write_json is None else write_json

    restored: list[str] = []
    failed: list[dict[str, str]] = []
    state_files = sorted(installer.state_dir.glob("*.json")) if installer.state_dir.is_dir() else []
    log_utils.log_event(
        installer.logger,
        logging.INFO,
        "boot_restore_started",
        user_id=installer.user_id,
        state_count=len(state_files),
        persist=True,
    )
    for state_file in state_files:
        try:
            state = installer._read_state_file(state_file)
            if state.get("managed") is not True:
                raise ValueError("Plugin state is not marked managed=True")
            raw_uid = str(state.get("userId") or "").strip()
            norm_uid = (
                raw_uid
                if raw_uid.startswith("u")
                else (f"u{raw_uid}" if raw_uid else "")
            )
            if norm_uid != installer.user_id:
                raise ValueError(
                    f"Plugin state owner {raw_uid!r} does not match {installer.user_id!r}"
                )
            manifest = validate_manifest(state.get("manifest"))
            plugin_id = manifest["id"]
            if plugin_id != state_file.stem:
                raise ValueError(
                    f"Plugin state id {plugin_id!r} mismatches file {state_file.name!r}"
                )
            ui_key = manifest["paths"]["uiKey"]
            ui_cache = installer.ui_cache_dir / plugin_id
            ui_target = installer._host(f"/home/{installer.user_id}/plugin/{ui_key}/src/ui")
            www_link = installer._host(f"/data/plugin/www/{installer.user_id}/{ui_key}")
            release_root = installer._host(manifest["paths"]["releaseRoot"])
            for path in (ui_cache, ui_target, www_link, release_root / "gateway-proxy-token", state_file):
                installer._verify_managed_parent(path)

            if ui_cache.is_dir() and not (ui_target / "index.html").is_file():
                _replace_tree_or_file(ui_cache, ui_target)
            if ui_target.is_dir() and not www_link.exists():
                _link_or_copy_dir(ui_target, www_link)
            _, fingerprint = installer.installed_signer(state)
            if manifest.get("entry") or (fingerprint and fingerprint == installer._key_fingerprint(installer.public_key)):
                installer._ensure_plugin_icon_present(manifest)

            # Never upsert managed plugins back into <uid>.list on reboot (even after Hub withdraw removes native-access.json).
            installer.registry.remove_plugin(manifest["id"], expected_id=manifest["pluginId"])
            state_dirty = False
            release_root = installer._host(manifest["paths"]["releaseRoot"])
            is_bridge = socket_bridge_enabled(manifest)
            will_change_token = is_bridge and installer._needs_plugin_gateway_token_provision(release_root)
            needs_restart = bool(state.get("pendingBridgeRestart")) or will_change_token
            if needs_restart and state.get("pendingBridgeRestart") is not True:
                state["pendingBridgeRestart"] = True
                state_dirty = True
            # Write-ahead: durably record restart intent BEFORE mutating gateway credentials
            if state_dirty:
                writer(state_file, state, mode=0o600)
            tok_changed = installer._ensure_plugin_gateway_credentials(release_root)
            if tok_changed and is_bridge and state.get("pendingBridgeRestart") is not True:
                state["pendingBridgeRestart"] = True
                needs_restart = True
                writer(state_file, state, mode=0o600)
            if installer.execute_system:
                if needs_restart:
                    restart_proc = runner(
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
                        writer(state_file, state, mode=0o600)
                else:
                    start_proc = runner(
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
                installer.logger,
                logging.ERROR,
                "boot_restore_plugin_failed",
                plugin=state_file.stem,
                exc_type=type(exc).__name__,
                error=str(exc),
                persist=True,
            )
            failed.append({"stateFile": state_file.name, "error": str(exc)})
    hub_unit = installer._host(f"/etc/systemd/system/{HUB_STORE_UNIT_NAME}")
    if installer.execute_system and hub_unit.is_file():
        hub_start_proc = runner(
            ["systemctl", "--no-block", "start", HUB_STORE_UNIT_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        if hub_start_proc.returncode != 0:
            err_detail = (hub_start_proc.stderr or hub_start_proc.stdout or "").strip()
            log_utils.log_event(
                installer.logger,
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
    if installer.execute_system:
        installer._replay_persisted_bridge_nat()
        try:
            docker_mount_guard_res = mount_checker(
                root=installer.root,
                docker_bin=installer._resolve_docker_bin() or DEFAULT_DOCKER_BIN,
                bridge_nat_replayer=installer._replay_persisted_bridge_nat,
            )
        except Exception as exc:
            docker_mount_guard_res = {
                "status": "error",
                "restartAttempted": False,
                "detail": f"挂载守卫执行异常: {type(exc).__name__}",
            }
            log_utils.log_event(
                installer.logger,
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
                    installer.logger,
                    level,
                    "boot_restore_docker_mount_guard",
                    guard_status=guard_status,
                    restart_attempted=bool(docker_mount_guard_res.get("restartAttempted")),
                    persist=guard_status != "skipped_pool_unmounted",
                )
    try:
        installer.sync_native_projections()
    except Exception as exc:
        log_utils.log_event(
            installer.logger,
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
        installer.logger,
        logging.INFO if not failed else logging.ERROR,
        "boot_restore_finished",
        ok=not failed,
        restored_count=len(restored),
        failed_count=len(failed),
        persist=True,
    )
    return res
