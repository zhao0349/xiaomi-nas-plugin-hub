"""Unified read-only, allowlist-based diagnostics export for CLI and Hub Web API."""

from __future__ import annotations

import json
import platform
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import deploy as deploy_mod
from . import native_entry
from . import diagnostics_collectors as _collectors
from . import diagnostics_state as _state_readers
from .diagnostics_collectors import (
    _batch_inspect_services as _batch_inspect_services,
    _default_healthz_prober as _default_healthz_prober,
    _format_journal_timestamp as _format_journal_timestamp,
    _has_non_symlink_ancestors as _has_non_symlink_ancestors,
    _inspect_unix_socket as _inspect_unix_socket,
    _is_allowed_log_target as _is_allowed_log_target,
    _is_allowed_managed_unit as _is_allowed_managed_unit,
    _is_regular_present as _is_regular_present,
    _journal_output_chunks as _journal_output_chunks,
    _make_service_status as _make_service_status,
    _normalize_healthz_result as _normalize_healthz_result,
    _normalize_service_inspector_result as _normalize_service_inspector_result,
    _parse_optional_int as _parse_optional_int,
    _parse_systemctl_show_output as _parse_systemctl_show_output,
    _probe_socket_healthz as _probe_socket_healthz,
    _read_json_safe as _read_json_safe,
    _read_os_release_allowlist as _read_os_release_allowlist,
    _read_proc_loadavg as _read_proc_loadavg,
    _read_proc_mem_allowlist as _read_proc_mem_allowlist,
    _read_proc_pool0_mount as _read_proc_pool0_mount,
    _read_proc_uptime_sec as _read_proc_uptime_sec,
    _resolve_host_path as _resolve_host_path,
    _safe_disk_usage as _safe_disk_usage,
    _safe_health_path as _safe_health_path,
)
from .diagnostics_redaction import (
    _AUTH_SCHEME_RE as _AUTH_SCHEME_RE,
    _DROP_PATTERNS as _DROP_PATTERNS,
    _LEGACY_FIRST_PARTY_LOG_FILENAMES as _LEGACY_FIRST_PARTY_LOG_FILENAMES,
    _LEGACY_FIRST_PARTY_UNITS as _LEGACY_FIRST_PARTY_UNITS,
    _LEVEL_TO_PRIORITY as _LEVEL_TO_PRIORITY,
    _PERSISTENT_LINE_RE as _PERSISTENT_LINE_RE,
    _POOL_PATH_RE as _POOL_PATH_RE,
    _SOURCE_ID_RE as _SOURCE_ID_RE,
    _TOKEN_PREFIX_RE as _TOKEN_PREFIX_RE,
    _URL_CREDS_RE as _URL_CREDS_RE,
    BOOT_RESTORE_SYSLOG_TAG as BOOT_RESTORE_SYSLOG_TAG,
    BOOT_RESTORE_SYSLOG_TARGET as BOOT_RESTORE_SYSLOG_TARGET,
    DEFAULT_LOG_WINDOW_MINUTES as DEFAULT_LOG_WINDOW_MINUTES,
    DEPENDENCY_DIAGNOSTIC_UNITS as DEPENDENCY_DIAGNOSTIC_UNITS,
    DIAGNOSTICS_SCHEMA_VERSION as DIAGNOSTICS_SCHEMA_VERSION,
    EXTERNAL_SERVICE_UNIT_RE as EXTERNAL_SERVICE_UNIT_RE,
    FULL_PER_UNIT_LOG_TIMEOUT_SEC as FULL_PER_UNIT_LOG_TIMEOUT_SEC,
    FULL_TOTAL_LOG_DEADLINE_SEC as FULL_TOTAL_LOG_DEADLINE_SEC,
    HUB_CORE_DIAGNOSTIC_UNITS as HUB_CORE_DIAGNOSTIC_UNITS,
    JOURNAL_LOG_BASE_RATIO as JOURNAL_LOG_BASE_RATIO,
    MAX_AUTO_UPDATE_HISTORY as MAX_AUTO_UPDATE_HISTORY,
    MAX_AUTO_UPDATE_PAUSED as MAX_AUTO_UPDATE_PAUSED,
    MAX_DIAGNOSTICS_BYTES as MAX_DIAGNOSTICS_BYTES,
    MAX_FULL_DIAGNOSTICS_BYTES as MAX_FULL_DIAGNOSTICS_BYTES,
    MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT as MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT,
    MAX_LOG_FETCH_ENTRIES_PER_UNIT as MAX_LOG_FETCH_ENTRIES_PER_UNIT,
    MAX_LOG_MESSAGE_CHARS as MAX_LOG_MESSAGE_CHARS,
    MAX_LOG_WINDOW_MINUTES as MAX_LOG_WINDOW_MINUTES,
    MAX_PERSISTENT_TAIL_BYTES_PER_FILE as MAX_PERSISTENT_TAIL_BYTES_PER_FILE,
    MAX_RECENT_OPERATIONS as MAX_RECENT_OPERATIONS,
    MIN_LOG_WINDOW_MINUTES as MIN_LOG_WINDOW_MINUTES,
    PER_PLUGIN_HEALTHZ_TIMEOUT_SEC as PER_PLUGIN_HEALTHZ_TIMEOUT_SEC,
    PER_UNIT_LOG_TIMEOUT_SEC as PER_UNIT_LOG_TIMEOUT_SEC,
    REVIEW_NOTICE as REVIEW_NOTICE,
    TOTAL_HEALTHZ_DEADLINE_SEC as TOTAL_HEALTHZ_DEADLINE_SEC,
    TOTAL_LOG_DEADLINE_SEC as TOTAL_LOG_DEADLINE_SEC,
    _drop_oldest_from_largest_byte_group as _drop_oldest_from_largest_byte_group,
    _enforce_size_budget as _enforce_size_budget,
    _indented_entry_bytes as _indented_entry_bytes,
    _utf8_json_bytes as _utf8_json_bytes,
    _waterfill_groups_by_bytes as _waterfill_groups_by_bytes,
    build_diagnostics_filename as build_diagnostics_filename,
    sanitize_diagnostic_text as sanitize_diagnostic_text,
    sanitize_log_message as sanitize_log_message,
)
from .diagnostics_state import (
    _EXTERNAL_PROJ_RE as _EXTERNAL_PROJ_RE,
    _WEB_APP_PROJ_RE as _WEB_APP_PROJ_RE,
    _read_auto_update_readonly as _read_auto_update_readonly,
    _read_developer_mode_readonly as _read_developer_mode_readonly,
    _read_hub_update_readonly as _read_hub_update_readonly,
    _read_recent_operations_readonly as _read_recent_operations_readonly,
    _read_registry_readonly as _read_registry_readonly,
    _read_retained_watermarks_readonly as _read_retained_watermarks_readonly,
    _read_tail_regular_file as _read_tail_regular_file,
    _read_web_apps_readonly as _read_web_apps_readonly,
    _resolve_allowed_persistent_log_files as _resolve_allowed_persistent_log_files,
    _resolve_publisher_fingerprint as _resolve_publisher_fingerprint,
    _state_signer_and_source as _state_signer_and_source,
    _verify_cached_catalog_blob as _verify_cached_catalog_blob,
    _verify_third_party_cached_catalog as _verify_third_party_cached_catalog,
)
from .developer_mode import DeveloperModeStore
from .docker_mount_guard import read_docker_mount_guard_status
from .manifest import (
    PLUGIN_ID_RE,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    load_verified_catalog,
    resolve_manifest_bridge,
    resolve_manifest_diagnostics,
)
from .market_sources import DEFAULT_GITHUB_MIRROR_PREFIXES, OFFICIAL, OFFICIAL_NAME, RAW_CATALOG
from .security import read_regular_file_bytes
from .signing import SignatureError, public_key_der_sha256
from .version import HUB_VERSION
from .web_apps_icons import load_web_apps_document as _load_web_apps_document

_EXTERNAL_PROJ_RE = re.compile(native_entry.EXTERNAL_PROJECTION_PATTERN)
_WEB_APP_PROJ_RE = re.compile(native_entry.WEB_APP_PROJECTION_PATTERN)

_collectors.register_unix_connection(native_entry.UnixConnection)
_state_readers.register_state_hooks(
    deploy_mod=deploy_mod,
    native_entry_mod=native_entry,
    developer_mode_store_cls=DeveloperModeStore,
    official_id=OFFICIAL,
    official_name=OFFICIAL_NAME,
    raw_catalog_url=RAW_CATALOG,
    default_github_mirror_prefixes=DEFAULT_GITHUB_MIRROR_PREFIXES,
    load_web_apps_document_fn=_load_web_apps_document,
)

if TYPE_CHECKING:
    from .installer import HubInstaller


def _default_log_runner(
    target: str,
    window_minutes: int,
    timeout_sec: float,
    *,
    max_entries: int | None = None,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
) -> subprocess.CompletedProcess[str]:
    return _collectors._default_log_runner(
        target,
        window_minutes,
        timeout_sec,
        max_entries=MAX_LOG_FETCH_ENTRIES_PER_UNIT if max_entries is None else max_entries,
        extra_allowed_units=extra_allowed_units,
        journal_output_chunks_fn=_journal_output_chunks,
        max_diagnostics_bytes=MAX_DIAGNOSTICS_BYTES,
        max_full_diagnostics_bytes=MAX_FULL_DIAGNOSTICS_BYTES,
        max_log_fetch_entries_per_unit=MAX_LOG_FETCH_ENTRIES_PER_UNIT,
    )


def _read_states_readonly(
    resolved_root: Path,
    user_id: str,
    plugin_id: str | None = None,
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    return _state_readers._read_states_readonly(
        resolved_root,
        user_id,
        plugin_id,
        read_file_fn=read_regular_file_bytes,
    )


def _read_market_sources_readonly(
    hub_base: Path,
    eff_catalog_dir: Path,
    eff_public_key: Path,
    trust_info: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, str]], dict[str, Any] | None]:
    return _state_readers._read_market_sources_readonly(
        hub_base,
        eff_catalog_dir,
        eff_public_key,
        trust_info,
        read_file_fn=read_regular_file_bytes,
    )


def _collect_persistent_logs(
    resolved_root: Path,
    hub_base: Path,
    *,
    logs_section: dict[str, Any],
    trunc_reasons: list[str],
    plugin_id: str | None = None,
    allowed_log_files: dict[str, str] | None = None,
) -> bool:
    return _state_readers._collect_persistent_logs(
        resolved_root,
        hub_base,
        logs_section=logs_section,
        trunc_reasons=trunc_reasons,
        plugin_id=plugin_id,
        allowed_log_files=allowed_log_files,
        read_tail_fn=_read_tail_regular_file,
    )


class InvalidDiagnosticPlugin(ValueError):
    """The plugin selector is not a valid manifest ID."""


class DiagnosticPluginNotFound(ValueError):
    """No eligible managed state for this user and plugin."""


def collect_diagnostics(
    *,
    installer: HubInstaller | None = None,
    root: Path = Path("/"),
    catalog_dir: Path | None = None,
    public_key: Path | None = None,
    user_id: str = "u10001",
    execute_system: bool = False,
    plugin_id: str | None = None,
    include_logs: bool = False,
    window_minutes: int = DEFAULT_LOG_WINDOW_MINUTES,
    full_logs: bool = False,
    log_runner: Callable[[str, int, float], Any] | None = None,
    service_inspector: Callable[[str], Any] | None = None,
    healthz_prober: Callable[[str, str, float], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect a bounded, strictly read-only, allowlisted diagnostics JSON snapshot."""
    if installer is not None:
        raw_root = installer.root
        eff_catalog_dir = installer.catalog_dir
        eff_public_key = installer.public_key
        eff_uid = installer.user_id
        raw_exec = bool(installer.execute_system)
        svc_fn = service_inspector
    else:
        raw_root = root
        eff_uid = user_id if user_id.startswith("u") else f"u{user_id}"
        eff_catalog_dir = catalog_dir or (raw_root / "data/plugin/plugin-hub/catalog")
        eff_public_key = public_key or (raw_root / "data/plugin/plugin-hub/trusted-repository-public.pem")
        raw_exec = bool(execute_system)
        svc_fn = service_inspector

    resolved_root = raw_root.resolve() if not raw_root.is_symlink() else raw_root
    isolated_root = raw_root.is_symlink() or (resolved_root != Path("/").resolve())
    eff_execute = False if isolated_root else raw_exec

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if plugin_id is not None:
        if not isinstance(plugin_id, str) or not PLUGIN_ID_RE.fullmatch(plugin_id):
            raise InvalidDiagnosticPlugin("无效的插件 ID")
        state = _read_states_readonly(resolved_root, eff_uid, plugin_id).get(plugin_id)
        if not state:
            raise DiagnosticPluginNotFound("该用户没有可诊断的已安装受管插件")
        st_obj, manifest = state
        unit = manifest["service"]
        sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
        expected_unit = resolve_manifest_diagnostics(manifest, plugin_id=plugin_id, signature_status=sig_status)["unit"]
        unit_allowed = unit == expected_unit
        extra_units = {expected_unit} if unit_allowed else frozenset()
        status = ((_normalize_service_inspector_result(unit, svc_fn(unit)) if svc_fn else
                   _batch_inspect_services([unit], eff_execute, extra_allowed_units=extra_units)[unit]) if unit_allowed else
                  _make_service_status(unit, allowed=False))
        report = {
            "scope": {"pluginId": plugin_id},
            "reviewNotice": "仅包含所选插件的版本、服务状态，以及您主动勾选的日志。"
                            "不会自动上传；分享前请预览并复核内容。",
            "sectionStatus": {"plugins": "ok", "logs": "skipped"},
            "hub": {"version": HUB_VERSION},
            "plugins": {"packages": [{"id": plugin_id, "installedVersion": manifest["version"],
                                      "service": unit, "serviceStatus": status,
                                      "managed": True, "status": "installed"}]},
        }
        scoped_log_files = _resolve_allowed_persistent_log_files({plugin_id: state}, plugin_id=plugin_id)
        return _finish_diagnostics(report, resolved_root, generated_at, [unit] if unit_allowed else [], include_logs,
                                   window_minutes, full_logs, eff_execute, log_runner, plugin_id,
                                   unsupported_unit=None if unit_allowed else unit,
                                   extra_allowed_units=extra_units,
                                   allowed_log_files=scoped_log_files)

    section_status: dict[str, str] = {
        "host": "ok",
        "preflight": "ok",
        "hub": "ok",
        "plugins": "ok",
        "logs": "skipped",
    }

    # 1. Host summary (strictly allowlisted, zero secret/env dumps, zero HDD wakeup)
    host_info: dict[str, Any] = {
        "architecture": platform.machine() or "unknown",
        "kernel": platform.release() or "unknown",
        "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "isolatedRoot": isolated_root,
    }
    try:
        os_rel = _read_os_release_allowlist(resolved_root)
        if os_rel:
            host_info["osRelease"] = os_rel
        if not isolated_root:
            uptime_sec = _read_proc_uptime_sec()
            if uptime_sec is not None:
                host_info["uptimeSec"] = uptime_sec
            load_avg = _read_proc_loadavg()
            if load_avg is not None:
                host_info["loadAvg"] = load_avg
            mem = _read_proc_mem_allowlist()
            if mem:
                host_info["memory"] = mem
            tmp_usage = _safe_disk_usage(Path("/tmp"))
            if tmp_usage:
                host_info["tmpDisk"] = tmp_usage
            run_usage = _safe_disk_usage(Path("/run"))
            if run_usage:
                host_info["runDisk"] = run_usage
            pool_mounted, pool_fs = _read_proc_pool0_mount()
            host_info["pool0Mounted"] = pool_mounted
            if pool_fs:
                host_info["pool0FsType"] = pool_fs
        probe_dir = deploy_mod._nearest_existing_dir(resolved_root / "data")
        usage = shutil.disk_usage(probe_dir)
        host_info["dataDisk"] = {
            "totalBytes": int(usage.total),
            "freeBytes": int(usage.free),
        }
    except Exception:
        section_status["host"] = "degraded"

    # 2. Preflight summary (read-only)
    preflight_section: dict[str, Any] = {"ok": False, "summary": {}, "checks": []}
    try:
        pre = deploy_mod.run_preflight(raw_root, user_id=eff_uid)
        preflight_section = {
            "ok": bool(pre.get("ok")),
            "summary": pre.get("summary") or {},
            "checks": [
                {
                    "id": str(c.get("id", "")),
                    "status": str(c.get("status", "")),
                    "summary": str(c.get("summary", ""))[:180],
                }
                for c in (pre.get("checks") or [])
                if isinstance(c, dict)
            ],
        }
    except Exception as exc:
        section_status["preflight"] = "degraded"
        preflight_section = {"ok": False, "error": type(exc).__name__, "summary": {}, "checks": []}

    # 3. Hub state, trust anchor, update/auto-update, market sources, recent operations, sockets & systemd services
    hub_base = resolved_root / "data/plugin/plugin-hub"
    anchor_file = hub_base / native_entry.TRUSTED_PUBLIC_KEY_FILE
    trust_info: dict[str, Any] = {"present": False, "valid": False, "sha256": None, "error": None}
    try:
        if hub_base.is_symlink() or anchor_file.is_symlink():
            trust_info["error"] = "UNSAFE_SYMLINK"
            section_status["hub"] = "degraded"
        elif anchor_file.is_file():
            trust_info["present"] = True
            trust_info["sha256"] = public_key_der_sha256(anchor_file)
            trust_info["valid"] = True
    except (SignatureError, OSError) as exc:
        trust_info["error"] = type(exc).__name__
        section_status["hub"] = "degraded"

    proj_file = hub_base / "native-projections.json"
    proj_keys: list[str] = []
    proj_status = "absent"
    allowed_fixed_proj = set(RESERVED_FIRST_PARTY_PROJECTION_KEYS.values())
    if hub_base.is_symlink() or proj_file.is_symlink():
        proj_status = "unsafe_symlink"
        section_status["hub"] = "degraded"
    elif proj_file.is_file():
        try:
            raw_proj = json.loads(read_regular_file_bytes(proj_file, max_bytes=256 * 1024).decode("utf-8"))
            if isinstance(raw_proj, dict):
                proj_keys = sorted(
                    k
                    for k in raw_proj
                    if isinstance(k, str)
                    and (k in allowed_fixed_proj or _EXTERNAL_PROJ_RE.fullmatch(k) or _WEB_APP_PROJ_RE.fullmatch(k))
                )
                proj_status = "ok"
            else:
                proj_status = "corrupted"
                section_status["hub"] = "degraded"
        except Exception:
            proj_status = "corrupted"
            section_status["hub"] = "degraded"

    files_presence = {
        "nativeEntryJson": _is_regular_present(hub_base / "native-entry.json"),
        "nativeAccessJson": _is_regular_present(hub_base / "native-access.json"),
        "nativeProjectionsJson": _is_regular_present(proj_file),
        "webAppsJson": _is_regular_present(hub_base / "web-apps.json"),
        "trustedPublicKey": _is_regular_present(anchor_file),
        "gatewayProxyToken": _is_regular_present(hub_base / "gateway-proxy-token"),
        "sessionSigningKey": _is_regular_present(hub_base / native_entry.HUB_SESSION_SIGNING_KEY_FILE),
        "lanAuthJson": _is_regular_present(hub_base / "security/lan-auth.json"),
        "lanTlsCert": _is_regular_present(hub_base / "tls/lan-cert.pem"),
        "bootRestoreScript": _is_regular_present(hub_base / "boot-restore.sh"),
        "restoreCron": _is_regular_present(resolved_root / "etc/cron.d/xiaomi-plugin-hub-restore"),
        "poolHotplugHook": _is_regular_present(resolved_root / "etc/syshotplug/pool/50.xiaomi-plugin-hub"),
        "updateService": _is_regular_present(resolved_root / "etc/systemd/system/xiaomi-plugin-hub-update.service"),
        "deployScript": _is_regular_present(hub_base / "current/scripts/deploy.sh"),
        "nginxConf": _is_regular_present(resolved_root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf"),
    }

    developer_mode_summary = _read_developer_mode_readonly(hub_base)
    hub_update_summary = _read_hub_update_readonly(hub_base)
    auto_update_summary = _read_auto_update_readonly(hub_base)
    market_sources_summary, source_pkg_versions, official_cached_cat = _read_market_sources_readonly(
        hub_base, eff_catalog_dir, eff_public_key, trust_info
    )
    recent_operations_summary = _read_recent_operations_readonly(hub_base)
    docker_mount_guard_summary = read_docker_mount_guard_status(resolved_root)
    if isinstance(docker_mount_guard_summary.get("detail"), str):
        docker_mount_guard_summary["detail"] = sanitize_diagnostic_text(
            docker_mount_guard_summary["detail"],
            max_chars=200,
        )
    if isinstance(docker_mount_guard_summary.get("dataRootDisplay"), str):
        docker_mount_guard_summary["dataRootDisplay"] = sanitize_diagnostic_text(
            docker_mount_guard_summary["dataRootDisplay"],
            max_chars=200,
        )
    if docker_mount_guard_summary.get("status") in (
        "restart_failed",
        "already_attempted_still_degraded",
    ):
        section_status["hub"] = "degraded"

    web_apps_summary = _read_web_apps_readonly(hub_base, resolved_root)
    if web_apps_summary.get("status") in ("unsafe_symlink", "corrupted"):
        section_status["hub"] = "degraded"

    # Read managed states early so all systemd service units can be inspected in a single batch call.
    states = _read_states_readonly(resolved_root, eff_uid)
    registry = _read_registry_readonly(resolved_root, eff_uid)
    retained_watermarks = _read_retained_watermarks_readonly(hub_base, eff_uid)

    hub_units = {
        "hub": "xiaomi-plugin-hub.service",
        "restore": "xiaomi-plugin-hub-restore.service",
        "update": "xiaomi-plugin-hub-update.service",
    }
    units_to_inspect: list[str] = [
        *hub_units.values(),
        *DEPENDENCY_DIAGNOSTIC_UNITS.values(),
    ]
    extra_allowed_units: set[str] = set()
    for pid, (st_obj, manifest) in sorted(states.items()):
        unit_name = manifest["service"]
        sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
        if _is_allowed_managed_unit(unit_name, pid, manifest=manifest, signature_status=sig_status):
            units_to_inspect.append(unit_name)
            extra_allowed_units.add(unit_name)

    if svc_fn is not None:
        inspected_services = {
            u: _normalize_service_inspector_result(u, svc_fn(u))
            for u in dict.fromkeys(units_to_inspect)
        }
    else:
        inspected_services = _batch_inspect_services(
            units_to_inspect,
            eff_execute,
            extra_allowed_units=extra_allowed_units,
        )

    healthz_deadline = time.monotonic() + TOTAL_HEALTHZ_DEADLINE_SEC
    hub_sock_info, hub_healthz = _probe_socket_healthz(
        resolved_root=resolved_root,
        sock_posix="/run/xiaomi-plugin-hub/http.sock",
        health_path="/healthz",
        eff_execute=eff_execute,
        healthz_prober=healthz_prober,
        deadline_monotonic=healthz_deadline,
    )

    hub_section: dict[str, Any] = {
        "version": HUB_VERSION,
        "trustAnchor": trust_info,
        "nativeProjectionsStatus": proj_status,
        "nativeProjectionKeys": proj_keys,
        "filesPresence": files_presence,
        "developerMode": developer_mode_summary,
        "update": hub_update_summary,
        "autoUpdate": auto_update_summary,
        "marketSources": market_sources_summary,
        "recentOperations": recent_operations_summary,
        "dockerMountGuard": docker_mount_guard_summary,
        "webApps": web_apps_summary,
        "unixSocket": hub_sock_info,
        "healthz": hub_healthz,
        "services": {
            key: inspected_services.get(unit, _make_service_status(unit))
            for key, unit in hub_units.items()
        },
        "dependencyServices": {
            key: inspected_services.get(unit, _make_service_status(unit))
            for key, unit in DEPENDENCY_DIAGNOSTIC_UNITS.items()
        },
    }

    # 4. Plugins allowlisted summary (official catalog + all remaining managed states)
    packages_summary: list[dict[str, Any]] = []
    official_count = sum(
        1
        for k, rec in registry.items()
        if isinstance(rec, dict) and k not in states and k != "communitystore"
    )
    publisher_fp = _resolve_publisher_fingerprint(hub_base, trust_info.get("sha256"))
    legacy_fp = trust_info.get("sha256")

    def _build_managed_plugin_entry(
        pid: str,
        st_obj: dict[str, Any],
        manifest: dict[str, Any],
        *,
        catalog_version: str | None,
    ) -> dict[str, Any]:
        sig_status, signer_fp, source_id, source_name = _state_signer_and_source(
            st_obj, publisher_fp, legacy_fp
        )
        projected = bool(
            native_entry.socket_bridge_enabled(manifest)
            and st_obj.get("nativeProjected") is True
        )
        proj_key = native_entry.plugin_projection_key(pid, manifest) if projected else None
        unit_name = manifest["service"]
        unit_allowed = _is_allowed_managed_unit(
            unit_name,
            pid,
            manifest=manifest,
            signature_status=sig_status,
        )
        svc_status = (
            inspected_services.get(unit_name, _make_service_status(unit_name))
            if unit_allowed
            else _make_service_status(unit_name, allowed=False)
        )
        wm = retained_watermarks.get(pid) or {}
        stored_dv = wm.get("storedDataVersion")
        if stored_dv is None and type(manifest.get("dataVersion")) is int and manifest["dataVersion"] >= 1:
            stored_dv = manifest["dataVersion"]
        inst_at = st_obj.get("installedAt")
        installed_at = int(inst_at) if isinstance(inst_at, int) and not isinstance(inst_at, bool) else None

        bridge_enabled = native_entry.socket_bridge_enabled(manifest)
        sock_info: dict[str, Any] | None = None
        healthz_info: dict[str, Any] | None = None
        if bridge_enabled:
            sock_posix = native_entry.plugin_socket_path(pid, manifest)
            bridge_cfg = resolve_manifest_bridge(manifest, app_id=pid)
            sock_info, healthz_info = _probe_socket_healthz(
                resolved_root=resolved_root,
                sock_posix=sock_posix,
                health_path=manifest.get("healthPath"),
                eff_execute=eff_execute,
                healthz_prober=healthz_prober,
                deadline_monotonic=healthz_deadline,
                proxy_user="www-data" if bridge_cfg["isLegacyFirstPartyBridge"] else "root",
            )

        eff_cat_ver = (
            catalog_version
            if source_id == OFFICIAL and catalog_version is not None
            else source_pkg_versions.get((source_id, pid))
        )
        return {
            "id": pid,
            "name": str(manifest.get("name") or pid),
            "status": "installed",
            "managed": True,
            "catalogVersion": eff_cat_ver,
            "installedVersion": str(manifest.get("version") or ""),
            "sourceId": source_id,
            "sourceName": source_name,
            "signatureStatus": sig_status,
            "signerFingerprint": signer_fp,
            "installedAt": installed_at,
            "dataVersion": manifest.get("dataVersion") if type(manifest.get("dataVersion")) is int else None,
            "minDataVersion": manifest.get("minDataVersion") if type(manifest.get("minDataVersion")) is int else None,
            "storedDataVersion": stored_dv,
            "nativeProjected": projected,
            "nativeProjectionKey": proj_key,
            "service": unit_name,
            "serviceStatus": svc_status,
            "filesPresence": {
                "serviceUnit": _is_regular_present(resolved_root / f"etc/systemd/system/{unit_name}"),
                "nginxConf": _is_regular_present(resolved_root / f"etc/nginx/conf.d/luci/{manifest['nginx']}"),
            },
            "unixSocket": sock_info,
            "healthz": healthz_info,
        }

    try:
        local_cat: dict[str, Any] | None = None
        local_cat_err: Exception | None = None
        try:
            local_cat = load_verified_catalog(eff_catalog_dir, eff_public_key)
        except Exception as exc:
            local_cat_err = exc
        if eff_catalog_dir in (hub_base / "catalog", raw_root / "data/plugin/plugin-hub/catalog") and official_cached_cat is not None:
            if local_cat is None or int(official_cached_cat.get("generatedAt") or 0) >= int(
                local_cat.get("generatedAt") or 0
            ):
                verified_cat = official_cached_cat
            else:
                verified_cat = local_cat
        elif local_cat is not None:
            verified_cat = local_cat
        else:
            assert local_cat_err is not None
            raise local_cat_err
        seen_plugin_ids: set[str] = set()
        for pkg in verified_cat.get("packages") or []:
            pid = str(pkg.get("id", ""))
            seen_plugin_ids.add(pid)
            st_pair = states.get(pid)
            if st_pair is not None:
                packages_summary.append(
                    _build_managed_plugin_entry(
                        pid,
                        st_pair[0],
                        st_pair[1],
                        catalog_version=str(pkg.get("version", "")) or None,
                    )
                )
            else:
                ext_rec = registry.get(pid)
                is_external = isinstance(ext_rec, dict) and isinstance(ext_rec.get("info"), dict)
                wm = retained_watermarks.get(pid) or {}
                packages_summary.append({
                    "id": pid,
                    "name": str(pkg.get("name", pid)),
                    "status": "external" if is_external else "not_installed",
                    "managed": False,
                    "catalogVersion": str(pkg.get("version", "")) or None,
                    "installedVersion": None,
                    "sourceId": OFFICIAL,
                    "sourceName": OFFICIAL_NAME,
                    "signatureStatus": None,
                    "signerFingerprint": None,
                    "installedAt": None,
                    "dataVersion": pkg.get("dataVersion") if type(pkg.get("dataVersion")) is int else None,
                    "minDataVersion": pkg.get("minDataVersion") if type(pkg.get("minDataVersion")) is int else None,
                    "storedDataVersion": wm.get("storedDataVersion"),
                    "nativeProjected": False,
                    "nativeProjectionKey": None,
                    "service": None,
                    "serviceStatus": None,
                    "filesPresence": None,
                    "unixSocket": None,
                    "healthz": None,
                })

        for pid, (st_obj, manifest) in sorted(states.items()):
            if pid not in seen_plugin_ids:
                packages_summary.append(
                    _build_managed_plugin_entry(pid, st_obj, manifest, catalog_version=None)
                )

        plugins_section: dict[str, Any] = {
            "catalogAvailable": True,
            "officialAppCount": official_count,
            "installedCount": sum(1 for p in packages_summary if p.get("managed") is True),
            "unhealthyCount": 0,
            "packages": packages_summary,
        }
    except Exception as exc:
        section_status["plugins"] = "degraded"
        for pid, (st_obj, manifest) in sorted(states.items()):
            packages_summary.append(
                _build_managed_plugin_entry(pid, st_obj, manifest, catalog_version=None)
            )
        plugins_section = {
            "catalogAvailable": False,
            "catalogErrorCode": type(exc).__name__,
            "officialAppCount": official_count,
            "installedCount": len(packages_summary),
            "unhealthyCount": 0,
            "packages": packages_summary,
        }

    unhealthy_count = 0
    for pkg in packages_summary:
        if pkg.get("managed") is not True:
            continue
        svc_st = pkg.get("serviceStatus") if isinstance(pkg.get("serviceStatus"), dict) else {}
        active_st = str(svc_st.get("activeState") or "unknown")
        hz = pkg.get("healthz") if isinstance(pkg.get("healthz"), dict) else None
        svc_bad = active_st != "active" and active_st != "unknown"
        hz_bad = bool(hz and (hz.get("reachable") is False or hz.get("status") in ("unhealthy", "error", "socket_missing")))
        if svc_bad or hz_bad:
            unhealthy_count += 1
    plugins_section["unhealthyCount"] = unhealthy_count

    targets = ["xiaomi-plugin-hub.service", "xiaomi-plugin-hub-restore.service",
               BOOT_RESTORE_SYSLOG_TARGET, "xiaomi-plugin-hub-update.service"]
    targets.extend(
        manifest["service"]
        for pid, (st_obj, manifest) in sorted(states.items())
        if _is_allowed_managed_unit(
            manifest["service"],
            pid,
            manifest=manifest,
            signature_status=st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None,
        )
    )
    report = {"sectionStatus": section_status, "reviewNotice": REVIEW_NOTICE, "host": host_info,
              "preflight": preflight_section, "hub": hub_section, "plugins": plugins_section}
    allowed_log_files = _resolve_allowed_persistent_log_files(states)
    return _finish_diagnostics(report, resolved_root, generated_at, targets, include_logs,
                               window_minutes, full_logs, eff_execute, log_runner,
                               extra_allowed_units=extra_allowed_units,
                               allowed_log_files=allowed_log_files)


def _finish_diagnostics(
    report: dict[str, Any], resolved_root: Path, generated_at: str, targets: list[str],
    include_logs: bool, window_minutes: int, full_logs: bool, eff_execute: bool,
    log_runner: Callable[[str, int, float], Any] | None, plugin_id: str | None = None,
    unsupported_unit: str | None = None,
    extra_allowed_units: set[str] | frozenset[str] = frozenset(),
    allowed_log_files: dict[str, str] | None = None,
) -> dict[str, Any]:
    section_status = report["sectionStatus"]
    trunc_reasons: list[str] = []
    clamped_window = max(MIN_LOG_WINDOW_MINUTES, min(int(window_minutes), MAX_LOG_WINDOW_MINUTES))
    effective_full_logs = bool(full_logs)
    effective_max_bytes = MAX_FULL_DIAGNOSTICS_BYTES if effective_full_logs else MAX_DIAGNOSTICS_BYTES
    fetch_limit = MAX_FULL_LOG_FETCH_ENTRIES_PER_UNIT if effective_full_logs else MAX_LOG_FETCH_ENTRIES_PER_UNIT
    per_unit_timeout = FULL_PER_UNIT_LOG_TIMEOUT_SEC if effective_full_logs else PER_UNIT_LOG_TIMEOUT_SEC
    total_log_deadline = FULL_TOTAL_LOG_DEADLINE_SEC if effective_full_logs else TOTAL_LOG_DEADLINE_SEC

    logs_section: dict[str, Any] = {
        "enabled": bool(include_logs),
        "windowMinutes": clamped_window,
        "unitsQueried": [],
        "entries": [],
        "persistentFilesRead": [],
        "persistentEntries": [],
        "persistentOmittedFiles": [],
        "droppedUnsafeCount": 0,
        "omittedUnits": [],
    }
    if include_logs:
        target_units = list(
            dict.fromkeys(
                target for target in targets
                if _is_allowed_log_target(target, extra_allowed_units=extra_allowed_units)
            )
        )
        if unsupported_unit is not None:
            logs_section["omittedUnits"].append({"unit": unsupported_unit, "reason": "unsupported_service_unit"})
            section_status["logs"] = "degraded"
        elif not eff_execute and log_runner is None:
            section_status["logs"] = "skipped_offline"
        else:
            section_status["logs"] = "ok"
            start_monotonic = time.monotonic()
            for unit in target_units:
                elapsed = time.monotonic() - start_monotonic
                remaining = total_log_deadline - elapsed
                if remaining <= 0.1:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "total_deadline_exceeded"})
                    section_status["logs"] = "degraded"
                    if "logs_total_deadline_exceeded" not in trunc_reasons:
                        trunc_reasons.append("logs_total_deadline_exceeded")
                    continue
                logs_section["unitsQueried"].append(unit)
                unit_timeout = min(per_unit_timeout, remaining)
                try:
                    if log_runner is not None:
                        proc = log_runner(unit, clamped_window, unit_timeout)
                    else:
                        proc = _default_log_runner(
                            unit,
                            clamped_window,
                            unit_timeout,
                            max_entries=fetch_limit + 1,  # Lookahead distinguishes an exact fit from truncation.
                            extra_allowed_units=extra_allowed_units,
                        )
                except (subprocess.TimeoutExpired, TimeoutError):
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "timeout"})
                    section_status["logs"] = "degraded"
                    continue
                except FileNotFoundError:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "journalctl_unavailable"})
                    section_status["logs"] = "degraded"
                    continue
                except PermissionError:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "permission_denied"})
                    section_status["logs"] = "degraded"
                    continue
                except OSError as exc:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": type(exc).__name__})
                    section_status["logs"] = "degraded"
                    continue

                if getattr(proc, "returncode", 1) != 0:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": f"exit_{getattr(proc, 'returncode', 1)}"})
                    section_status["logs"] = "degraded"
                    continue

                if getattr(proc, "stderr", "") == "byte_limit" and "journal_byte_limit" not in trunc_reasons:
                    trunc_reasons.append("journal_byte_limit")
                raw_stdout = getattr(proc, "stdout", "") or ""
                if isinstance(raw_stdout, bytes):
                    raw_stdout = raw_stdout.decode("utf-8", errors="replace")
                unit_entries: list[dict[str, Any]] = []
                # Journal JSON is LF-delimited; U+2028 or U+0085 inside a JSON string
                # is message content, not another journal entry.
                raw_lines = raw_stdout.removesuffix("\n").split("\n") if raw_stdout else []
                if len(raw_lines) > fetch_limit:
                    raw_lines = raw_lines[-fetch_limit:]
                    if "per_unit_fetch_limit_reached" not in trunc_reasons:
                        trunc_reasons.append("per_unit_fetch_limit_reached")
                for raw_line in raw_lines:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    if not isinstance(rec, dict):
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    sanitized, _drop_reason = sanitize_log_message(rec.get("MESSAGE"))
                    if sanitized is None:
                        logs_section["droppedUnsafeCount"] += 1
                        continue
                    unit_entries.append({
                        "timestamp": _format_journal_timestamp(rec.get("__REALTIME_TIMESTAMP")),
                        "unit": unit,
                        "priority": str(rec.get("PRIORITY", ""))[:4],
                        "message": sanitized,
                    })
                logs_section["entries"].extend(unit_entries)

        if unsupported_unit is None and _collect_persistent_logs(
            resolved_root,
            resolved_root / "data/plugin/plugin-hub",
            logs_section=logs_section,
            plugin_id=plugin_id,
            trunc_reasons=trunc_reasons,
            allowed_log_files=allowed_log_files,
        ):
            section_status["logs"] = "degraded"

    report.update({
        "schemaVersion": DIAGNOSTICS_SCHEMA_VERSION,
        "generatedAt": generated_at,
        "options": {
            "includeLogs": bool(include_logs),
            "windowMinutes": clamped_window,
            "fullLogs": effective_full_logs,
            "maxBytes": effective_max_bytes,
        },
        "truncated": bool(trunc_reasons),
        "truncationReasons": trunc_reasons,
        "logs": logs_section,
    })
    _enforce_size_budget(report, max_bytes=effective_max_bytes, full_logs=effective_full_logs)
    return report
