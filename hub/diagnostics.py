"""Unified read-only, allowlist-based diagnostics export for CLI and Hub Web API."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import deploy as deploy_mod
from . import native_entry
from .manifest import load_verified_catalog, validate_manifest
from .security import SecurityBoundaryError, read_regular_file_bytes
from .signing import SignatureError, public_key_der_sha256

if TYPE_CHECKING:
    from .installer import HubInstaller

DIAGNOSTICS_SCHEMA_VERSION = 1
MAX_DIAGNOSTICS_BYTES = 512 * 1024
MAX_LOGS_BUDGET_BYTES = 128 * 1024
DEFAULT_LOG_WINDOW_MINUTES = 60
MAX_LOG_ENTRIES_PER_UNIT = 30
MAX_LOG_MESSAGE_CHARS = 240
PER_UNIT_LOG_TIMEOUT_SEC = 2.5
TOTAL_LOG_DEADLINE_SEC = 10.0

ALLOWED_DIAGNOSTIC_UNITS: frozenset[str] = frozenset({
    "xiaomi-plugin-hub.service",
    "xiaomi-plugin-hub-restore.service",
    "xiaomi-device-manager.service",
    "xiaomi-dockerctl.service",
    "xiaomi-pcbackup.service",
    "motrix-web-proxy.service",
    "xiaomi-webdav.service",
    "xiaomi-qbittorrent.service",
    "xiaomi-115-sync.service",
    "xiaomi-aliyundrive-sync.service",
})

REVIEW_NOTICE = (
    "本诊断快照仅按允许字段白名单采集系统摘要、环境预检、信任锚指纹与受管插件运行状态"
    "（默认不包含服务日志；仅在您主动勾选时附带经过严格脱敏的受管服务警告/错误日志），"
    "严禁采集凭据、Token、Cookie、私钥、完整环境变量、原始配置文件及 /nas/pool0 用户业务文件。"
    "文件仅本地保存且不会自动上传；公开分享或发送给他人协助排查前，请先预览并自行复核内容。"
)

_SECRET_FIELD = (
    r"password|passwd|secret|token|cookie|set-cookie|authorization|apikey|api_key|csrf|session|"
    r"refresh_token|access_token|client_secret|app_secret|admin_token|proxy_token|"
    r"pair_?code|device_?token|pairing_?bundle"
)
_DROP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"""["'](?:{_SECRET_FIELD})["']\s*:""", re.IGNORECASE), "structured_secret"),
    (re.compile(r"-----BEGIN\s+[A-Z0-9 ]*(?:PRIVATE|EC|RSA|OPENSSH|ENCRYPTED|CERTIFICATE)", re.IGNORECASE), "pem_block"),
    (re.compile(r"(?:^|[\s,{;])(?:cookie|set-cookie|authorization)\s*:", re.IGNORECASE), "raw_auth_header"),
    (re.compile(r"\bXMHUB-PAIR-V\d+:[A-Za-z0-9_-]{8,}", re.IGNORECASE), "pairing_bundle"),
    (
        re.compile(
            r"\bX-(?:Hub|DeviceManager|Dockerctl|Pcbackup|Motrix|Webdav|Qbittorrent|115sync|Aliyundrivesync|Nvr)-Session\b"
            r"|\bX-Xiaomi-(?:LAN-)?Proxy-Token\b"
            r"|\bX-CSRF-Token\b",
            re.IGNORECASE,
        ),
        "internal_session_header",
    ),
    (re.compile(r"\bxiaomi_[a-z0-9_]*_session\s*=", re.IGNORECASE), "session_cookie"),
    (re.compile(r"\brtsps?://", re.IGNORECASE), "camera_source"),
    (
        re.compile(
            r"\b(?:ADMIN_TOKEN|SESSION_SECRET|GATEWAY_PROXY_TOKEN|REFRESH_TOKEN|ACCESS_TOKEN|"
            r"PRIVATE_KEY|PASSWORD|PASSWD)\s*=",
            re.IGNORECASE,
        ),
        "env_secret",
    ),
)

_URL_CREDS_RE = re.compile(r"\b(https?|ftps?|socks5h?)://[^/\s@]+@", re.IGNORECASE)
_URL_QUERY_RE = re.compile(r"((?:https?://[^\s?#]+|/(?:api|plugin|cgi-bin|apps)/[^\s?#]*))\?[^\s#\"'<>]+", re.IGNORECASE)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    rf"(?i)\b({_SECRET_FIELD})"
    r"(\s*[:=]\s*)(?:\"[^\"]*\"|'[^']*'|[^\s,;\"'}\]<]+)"
)
_POOL_PATH_RE = re.compile(r"(/nas/pool\d+)/[^\r\n]*")
_TOKEN_PREFIX_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:proj-)?[A-Za-z0-9_-]{20,})\b")


def sanitize_log_message(raw: Any) -> tuple[str | None, str | None]:
    """Sanitize a journald log line or drop it completely if unsafe secrets/headers are suspected."""
    if not isinstance(raw, str):
        return None, "non_string"
    if not raw.strip():
        return None, "empty"

    ctrl_count = sum(1 for ch in raw if (ord(ch) < 32 and ch not in "\r\n\t") or ord(ch) == 127)
    if ctrl_count > 4 or (ctrl_count / max(1, len(raw))) > 0.10:
        return None, "binary_or_control_heavy"

    for pat, reason in _DROP_PATTERNS:
        if pat.search(raw):
            return None, reason

    cleaned = raw.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(ch for ch in cleaned if ord(ch) >= 32 and ord(ch) != 127)
    cleaned = _URL_CREDS_RE.sub(r"\1://[REDACTED]@", cleaned)
    cleaned = _URL_QUERY_RE.sub(r"\1?[REDACTED]", cleaned)
    cleaned = _AUTH_SCHEME_RE.sub(r"\1 [REDACTED]", cleaned)
    cleaned = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", cleaned)
    cleaned = _POOL_PATH_RE.sub(r"\1/[REDACTED_USER_PATH]", cleaned)
    cleaned = _TOKEN_PREFIX_RE.sub("[REDACTED_TOKEN]", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return None, "empty"

    # Second pass fail-closed check after normalization
    for pat, reason in _DROP_PATTERNS:
        if pat.search(cleaned):
            return None, reason

    if len(cleaned) > MAX_LOG_MESSAGE_CHARS:
        cleaned = cleaned[: MAX_LOG_MESSAGE_CHARS - 1] + "…"
    return cleaned, None


def build_diagnostics_filename(generated_at: str | None = None) -> str:
    if generated_at:
        compact = "".join(ch for ch in generated_at if ch.isalnum() or ch in ("T", "Z"))
        if len(compact) >= 16:
            return f"xiaomi-nas-plugin-hub-diagnostics-{compact[:16]}.json"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"xiaomi-nas-plugin-hub-diagnostics-{stamp}.json"


def _read_os_release_allowlist(resolved_root: Path) -> dict[str, str]:
    target = resolved_root / "etc/os-release"
    out: dict[str, str] = {}
    if target.is_symlink() or not target.is_file():
        return out
    try:
        text = read_regular_file_bytes(target, max_bytes=16 * 1024).decode("utf-8", errors="replace")
    except (OSError, SecurityBoundaryError):
        return out
    for line in text.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k in ("ID", "VERSION_ID", "PRETTY_NAME"):
            out[k] = v.strip().strip('"').strip("'")[:96]
    return out


def _read_proc_mem_allowlist() -> dict[str, int] | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.is_symlink() or not meminfo.is_file():
        return None
    try:
        text = meminfo.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    out: dict[str, int] = {}
    for line in text.splitlines():
        for key, out_key in (("MemTotal:", "totalBytes"), ("MemAvailable:", "availableBytes")):
            if line.startswith(key):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    out[out_key] = int(parts[1]) * 1024
    return out or None


def _default_service_inspector(unit_name: str, execute_system: bool) -> str:
    if not execute_system or unit_name not in ALLOWED_DIAGNOSTIC_UNITS:
        return "unknown"
    try:
        res = subprocess.run(
            ["systemctl", "is-active", unit_name],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = (res.stdout or "").strip()
        return out or ("active" if res.returncode == 0 else "inactive")
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _default_log_runner(unit_name: str, window_minutes: int, timeout_sec: float) -> subprocess.CompletedProcess[str]:
    if unit_name not in ALLOWED_DIAGNOSTIC_UNITS:
        raise ValueError(f"Disallowed diagnostic unit: {unit_name}")
    return subprocess.run(
        [
            "journalctl",
            "--no-pager",
            "--output=json",
            f"--unit={unit_name}",
            "--priority=0..4",
            f"--since=-{int(window_minutes)}m",
            "-n",
            str(MAX_LOG_ENTRIES_PER_UNIT),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )


def _format_journal_timestamp(raw_usec: Any) -> str:
    try:
        usec = int(str(raw_usec))
        return datetime.fromtimestamp(usec / 1_000_000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def _read_states_readonly(resolved_root: Path, user_id: str) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    state_dir = resolved_root / "data/plugin/plugin-hub/state"
    states: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    if state_dir.is_symlink() or not state_dir.is_dir():
        return states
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
            if norm_uid != user_id:
                continue
            manifest = validate_manifest(state.get("manifest"))
            if manifest["id"] == state_file.stem:
                states[manifest["id"]] = (state, manifest)
        except Exception:
            continue
    return states


def _read_registry_readonly(resolved_root: Path, user_id: str) -> dict[str, Any]:
    reg_file = resolved_root / f"data/plugin/{user_id}.list"
    if reg_file.is_symlink() or not reg_file.is_file():
        return {}
    try:
        raw = read_regular_file_bytes(reg_file, max_bytes=4 * 1024 * 1024)
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _is_regular_present(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def _utf8_json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, indent=2).encode("utf-8")) + 1


def _enforce_size_budget(report: dict[str, Any]) -> None:
    trunc_reasons: list[str] = report["truncationReasons"]
    logs_obj = report.get("logs") if isinstance(report.get("logs"), dict) else None
    entries = logs_obj.get("entries") if logs_obj and isinstance(logs_obj.get("entries"), list) else []

    if entries:
        while _utf8_json_bytes({"entries": entries}) > MAX_LOGS_BUDGET_BYTES and entries:
            entries.pop(0)
            if "log_budget_128kib_exceeded" not in trunc_reasons:
                trunc_reasons.append("log_budget_128kib_exceeded")

    while _utf8_json_bytes(report) > MAX_DIAGNOSTICS_BYTES and entries:
        entries.pop(0)
        if "global_budget_512kib_trimmed_logs" not in trunc_reasons:
            trunc_reasons.append("global_budget_512kib_trimmed_logs")

    preflight_obj = report.get("preflight") if isinstance(report.get("preflight"), dict) else None
    if _utf8_json_bytes(report) > MAX_DIAGNOSTICS_BYTES and preflight_obj and isinstance(preflight_obj.get("checks"), list):
        for chk in preflight_obj["checks"]:
            if isinstance(chk, dict) and isinstance(chk.get("summary"), str) and len(chk["summary"]) > 80:
                chk["summary"] = chk["summary"][:79] + "…"
        if "global_budget_512kib_trimmed_details" not in trunc_reasons:
            trunc_reasons.append("global_budget_512kib_trimmed_details")
        if _utf8_json_bytes(report) > MAX_DIAGNOSTICS_BYTES:
            preflight_obj["checks"] = []

    plugins_obj = report.get("plugins") if isinstance(report.get("plugins"), dict) else None
    if _utf8_json_bytes(report) > MAX_DIAGNOSTICS_BYTES and plugins_obj and isinstance(plugins_obj.get("packages"), list):
        plugins_obj["packages"] = [
            {"id": p.get("id"), "status": p.get("status")}
            for p in plugins_obj["packages"]
            if isinstance(p, dict)
        ]
        if "global_budget_512kib_trimmed_plugins" not in trunc_reasons:
            trunc_reasons.append("global_budget_512kib_trimmed_plugins")
        if _utf8_json_bytes(report) > MAX_DIAGNOSTICS_BYTES:
            plugins_obj["packages"] = []

    if trunc_reasons:
        report["truncated"] = True


def collect_diagnostics(
    *,
    installer: HubInstaller | None = None,
    root: Path = Path("/"),
    catalog_dir: Path | None = None,
    public_key: Path | None = None,
    user_id: str = "u10001",
    execute_system: bool = False,
    include_logs: bool = False,
    window_minutes: int = DEFAULT_LOG_WINDOW_MINUTES,
    log_runner: Callable[[str, int, float], Any] | None = None,
    service_inspector: Callable[[str], str] | None = None,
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
    if svc_fn is None:
        svc_fn = lambda unit: _default_service_inspector(unit, eff_execute)

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    section_status: dict[str, str] = {
        "host": "ok",
        "preflight": "ok",
        "hub": "ok",
        "plugins": "ok",
        "logs": "skipped",
    }

    # 1. Host summary (strictly allowlisted, zero secret/env/mount dumps)
    host_info: dict[str, Any] = {
        "architecture": platform.machine() or "unknown",
        "pythonVersion": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "isolatedRoot": isolated_root,
    }
    try:
        os_rel = _read_os_release_allowlist(resolved_root)
        if os_rel:
            host_info["osRelease"] = os_rel
        if not isolated_root:
            mem = _read_proc_mem_allowlist()
            if mem:
                host_info["memory"] = mem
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

    # 3. Hub state & trust anchor (strictly presence booleans + SHA-256 fingerprint + projection keys only)
    hub_base = resolved_root / "data/plugin/plugin-hub"
    anchor_file = hub_base / native_entry.TRUSTED_PUBLIC_KEY_FILE
    trust_info: dict[str, Any] = {"present": False, "valid": False, "sha256": None, "error": None}
    try:
        if anchor_file.is_symlink():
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
    if proj_file.is_symlink():
        proj_status = "unsafe_symlink"
        section_status["hub"] = "degraded"
    elif proj_file.is_file():
        try:
            raw_proj = json.loads(read_regular_file_bytes(proj_file, max_bytes=256 * 1024).decode("utf-8"))
            if isinstance(raw_proj, dict):
                proj_keys = sorted(set(native_entry.MANAGED_APP_PROJECTION_KEYS.values()).intersection(raw_proj))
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
        "trustedPublicKey": _is_regular_present(anchor_file),
        "gatewayProxyToken": _is_regular_present(hub_base / "gateway-proxy-token"),
        "sessionSigningKey": _is_regular_present(hub_base / native_entry.HUB_SESSION_SIGNING_KEY_FILE),
        "lanAuthJson": _is_regular_present(hub_base / "security/lan-auth.json"),
        "bootRestoreScript": _is_regular_present(hub_base / "boot-restore.sh"),
        "deployScript": _is_regular_present(hub_base / "current/scripts/deploy.sh"),
        "nginxConf": _is_regular_present(resolved_root / "etc/nginx/conf.d/luci/xiaomi-plugin-hub.conf"),
    }
    auto_cfg_file = hub_base / "update/auto-update-config.json"
    auto_state_file = hub_base / "update/auto-update-state.json"
    auto_update_summary: dict[str, Any] = {
        "autoUpdateHub": False,
        "autoUpdatePlugins": False,
        "includeThirdPartySources": False,
        "learning": True,
        "sampleHours": 0,
        "lastCheckAt": None,
        "pausedCount": 0,
        "historyCount": 0,
    }
    if not auto_cfg_file.is_symlink() and auto_cfg_file.is_file():
        try:
            raw_cfg = json.loads(read_regular_file_bytes(auto_cfg_file, max_bytes=16 * 1024).decode("utf-8"))
            if isinstance(raw_cfg, dict):
                auto_update_summary["autoUpdateHub"] = raw_cfg.get("autoUpdateHub") is True
                auto_update_summary["autoUpdatePlugins"] = raw_cfg.get("autoUpdatePlugins") is True
                auto_update_summary["includeThirdPartySources"] = raw_cfg.get("includeThirdPartySources") is True
        except Exception:
            pass
    if not auto_state_file.is_symlink() and auto_state_file.is_file():
        try:
            raw_st = json.loads(read_regular_file_bytes(auto_state_file, max_bytes=256 * 1024).decode("utf-8"))
            if isinstance(raw_st, dict):
                sample_hours = int(raw_st.get("totalSampleHours") or 0)
                auto_update_summary["sampleHours"] = sample_hours
                auto_update_summary["learning"] = sample_hours < 48
                last_chk = raw_st.get("lastCheckAt")
                auto_update_summary["lastCheckAt"] = int(last_chk) if isinstance(last_chk, (int, float)) else None
                failures = raw_st.get("failures")
                if isinstance(failures, dict):
                    auto_update_summary["pausedCount"] = sum(
                        1 for rec in failures.values() if isinstance(rec, dict) and rec.get("paused") is True
                    )
                history = raw_st.get("history")
                if isinstance(history, list):
                    auto_update_summary["historyCount"] = len(history)
        except Exception:
            pass

    hub_section: dict[str, Any] = {
        "trustAnchor": trust_info,
        "nativeProjectionsStatus": proj_status,
        "nativeProjectionKeys": proj_keys,
        "filesPresence": files_presence,
        "autoUpdate": auto_update_summary,
        "services": {
            "hub": svc_fn("xiaomi-plugin-hub.service"),
            "restore": svc_fn("xiaomi-plugin-hub-restore.service"),
        },
    }

    # 4. Plugins allowlisted summary (catalog + fallback to valid local managed states on catalog error)
    states = _read_states_readonly(resolved_root, eff_uid)
    registry = _read_registry_readonly(resolved_root, eff_uid)
    packages_summary: list[dict[str, Any]] = []
    official_count = sum(
        1
        for k, rec in registry.items()
        if isinstance(rec, dict) and k not in states and k != "communitystore"
    )
    try:
        verified_cat = load_verified_catalog(eff_catalog_dir, eff_public_key)
        for pkg in verified_cat.get("packages") or []:
            pid = str(pkg.get("id", ""))
            st_pair = states.get(pid)
            installed_ver = st_pair[1]["version"] if st_pair else None
            projected = bool(st_pair and st_pair[0].get("nativeProjected") is True and st_pair[1].get("firstPartySocketBridge") is True)
            unit_name = st_pair[1]["service"] if st_pair else None
            ext_rec = registry.get(pid)
            is_external = st_pair is None and isinstance(ext_rec, dict) and isinstance(ext_rec.get("info"), dict)
            status_val = "installed" if st_pair else ("external" if is_external else "not_installed")
            packages_summary.append({
                "id": pid,
                "name": str(pkg.get("name", pid)),
                "status": status_val,
                "managed": st_pair is not None,
                "catalogVersion": str(pkg.get("version", "")),
                "installedVersion": installed_ver,
                "nativeProjected": projected,
                "nativeProjectionKey": native_entry.plugin_projection_key(pid) if projected else None,
                "service": unit_name,
                "serviceStatus": svc_fn(unit_name) if unit_name else None,
            })
        plugins_section: dict[str, Any] = {
            "catalogAvailable": True,
            "officialAppCount": official_count,
            "packages": packages_summary,
        }
    except Exception as exc:
        section_status["plugins"] = "degraded"
        for pid, (st_obj, manifest) in sorted(states.items()):
            projected = bool(st_obj.get("nativeProjected") is True and manifest.get("firstPartySocketBridge") is True)
            unit_name = manifest["service"]
            packages_summary.append({
                "id": pid,
                "name": manifest["name"],
                "status": "installed",
                "managed": True,
                "catalogVersion": None,
                "installedVersion": manifest["version"],
                "nativeProjected": projected,
                "nativeProjectionKey": native_entry.plugin_projection_key(pid) if projected else None,
                "service": unit_name,
                "serviceStatus": svc_fn(unit_name),
            })
        plugins_section = {
            "catalogAvailable": False,
            "catalogErrorCode": type(exc).__name__,
            "officialAppCount": official_count,
            "packages": packages_summary,
        }

    # 5. Optional bounded & sanitized managed unit error/warning logs (default OFF)
    trunc_reasons: list[str] = []
    clamped_window = max(5, min(int(window_minutes), 180))
    logs_section: dict[str, Any] = {
        "enabled": bool(include_logs),
        "windowMinutes": clamped_window,
        "unitsQueried": [],
        "entries": [],
        "droppedUnsafeCount": 0,
        "omittedUnits": [],
    }
    if include_logs:
        candidate_units = ["xiaomi-plugin-hub.service", "xiaomi-plugin-hub-restore.service"]
        for _pid, (_st_obj, manifest) in sorted(states.items()):
            candidate_units.append(manifest["service"])
        target_units: list[str] = []
        seen_units: set[str] = set()
        for u in candidate_units:
            if u in ALLOWED_DIAGNOSTIC_UNITS and u not in seen_units:
                seen_units.add(u)
                target_units.append(u)

        if not eff_execute and log_runner is None:
            section_status["logs"] = "skipped_offline"
        else:
            section_status["logs"] = "ok"
            runner = log_runner or _default_log_runner
            start_monotonic = time.monotonic()
            for unit in target_units:
                elapsed = time.monotonic() - start_monotonic
                remaining = TOTAL_LOG_DEADLINE_SEC - elapsed
                if remaining <= 0.1:
                    logs_section["omittedUnits"].append({"unit": unit, "reason": "total_deadline_exceeded"})
                    section_status["logs"] = "degraded"
                    trunc_reasons.append("logs_total_deadline_exceeded")
                    continue
                logs_section["unitsQueried"].append(unit)
                try:
                    proc = runner(unit, clamped_window, min(PER_UNIT_LOG_TIMEOUT_SEC, remaining))
                except subprocess.TimeoutExpired:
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

                raw_stdout = getattr(proc, "stdout", "") or ""
                if isinstance(raw_stdout, bytes):
                    raw_stdout = raw_stdout.decode("utf-8", errors="replace")
                unit_count = 0
                for raw_line in raw_stdout.splitlines():
                    if unit_count >= MAX_LOG_ENTRIES_PER_UNIT:
                        if "per_unit_log_limit_reached" not in trunc_reasons:
                            trunc_reasons.append("per_unit_log_limit_reached")
                        break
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
                    logs_section["entries"].append({
                        "timestamp": _format_journal_timestamp(rec.get("__REALTIME_TIMESTAMP")),
                        "unit": unit,
                        "priority": str(rec.get("PRIORITY", ""))[:4],
                        "message": sanitized,
                    })
                    unit_count += 1

    report: dict[str, Any] = {
        "schemaVersion": DIAGNOSTICS_SCHEMA_VERSION,
        "generatedAt": generated_at,
        "reviewNotice": REVIEW_NOTICE,
        "options": {
            "includeLogs": bool(include_logs),
            "windowMinutes": clamped_window,
            "maxBytes": MAX_DIAGNOSTICS_BYTES,
        },
        "truncated": bool(trunc_reasons),
        "truncationReasons": trunc_reasons,
        "sectionStatus": section_status,
        "host": host_info,
        "preflight": preflight_section,
        "hub": hub_section,
        "plugins": plugins_section,
        "logs": logs_section,
    }
    _enforce_size_budget(report)
    return report
