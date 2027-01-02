"""Read-only Hub state, registry, market sources, persistent logs, and Web apps readers."""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .log_utils import HUB_CORE_LOG_FILENAMES
from .manifest import (
    PLUGIN_ID_RE,
    load_verified_catalog,
    resolve_manifest_diagnostics,
    resolve_manifest_logging,
    validate_github_mirrors,
    validate_manifest,
)
from .security import SecurityBoundaryError, read_regular_file_bytes
from .signing import require_p256_public_key
from .diagnostics_collectors import (
    _has_non_symlink_ancestors,
    _inspect_unix_socket,
    _is_regular_present,
    _parse_optional_int,
    _read_json_safe,
)
from .diagnostics_redaction import (
    _LEGACY_FIRST_PARTY_LOG_FILENAMES,
    _LEVEL_TO_PRIORITY,
    _PERSISTENT_LINE_RE,
    _SOURCE_ID_RE,
    MAX_AUTO_UPDATE_HISTORY,
    MAX_AUTO_UPDATE_PAUSED,
    MAX_PERSISTENT_TAIL_BYTES_PER_FILE,
    MAX_RECENT_OPERATIONS,
    sanitize_diagnostic_text,
    sanitize_log_message,
)

_HOOKS: dict[str, Any] = {}
_EXTERNAL_PROJ_RE = re.compile(r"^xmhubext[a-z0-9_-]+$")
_WEB_APP_PROJ_RE = re.compile(r"^xmhubweb12[0-9]{3}$")


def register_state_hooks(
    *,
    deploy_mod: Any,
    native_entry_mod: Any,
    developer_mode_store_cls: Any,
    official_id: str,
    official_name: str,
    raw_catalog_url: str,
    default_github_mirror_prefixes: tuple[str, ...],
    load_web_apps_document_fn: Callable[[Path], dict[str, Any]],
) -> None:
    """Register Hub module references from hub.diagnostics to keep diagnostics_state acyclic."""
    global _EXTERNAL_PROJ_RE, _WEB_APP_PROJ_RE
    _HOOKS["deploy_mod"] = deploy_mod
    _HOOKS["native_entry"] = native_entry_mod
    _HOOKS["DeveloperModeStore"] = developer_mode_store_cls
    _HOOKS["OFFICIAL"] = official_id
    _HOOKS["OFFICIAL_NAME"] = official_name
    _HOOKS["RAW_CATALOG"] = raw_catalog_url
    _HOOKS["DEFAULT_GITHUB_MIRROR_PREFIXES"] = default_github_mirror_prefixes
    _HOOKS["load_web_apps_document"] = load_web_apps_document_fn
    _EXTERNAL_PROJ_RE = re.compile(native_entry_mod.EXTERNAL_PROJECTION_PATTERN)
    _WEB_APP_PROJ_RE = re.compile(native_entry_mod.WEB_APP_PROJECTION_PATTERN)

def _read_states_readonly(
    resolved_root: Path,
    user_id: str,
    plugin_id: str | None = None,
    *,
    read_file_fn: Callable[..., bytes] = read_regular_file_bytes,
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    hub_base = resolved_root / "data/plugin/plugin-hub"
    state_dir = hub_base / "state"
    states: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    if not _has_non_symlink_ancestors(state_dir, resolved_root) or not state_dir.is_dir():
        return states
    files = [state_dir / f"{plugin_id}.json"] if plugin_id is not None else sorted(state_dir.glob("*.json"))
    for state_file in files:
        if state_file.is_symlink() or not state_file.is_file():
            continue
        try:
            raw = read_file_fn(state_file, max_bytes=1024 * 1024)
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


def _read_retained_watermarks_readonly(hub_base: Path, user_id: str) -> dict[str, dict[str, Any]]:
    retained_dir = hub_base / "retained-data"
    out: dict[str, dict[str, Any]] = {}
    if hub_base.is_symlink() or retained_dir.is_symlink() or not retained_dir.is_dir():
        return out
    for rec_file in sorted(retained_dir.glob("*.json")):
        pid = rec_file.stem
        if not PLUGIN_ID_RE.fullmatch(pid):
            continue
        parsed, err = _read_json_safe(rec_file, stop_at=retained_dir, max_bytes=64 * 1024)
        if err or not isinstance(parsed, dict) or parsed.get("id") != pid:
            continue
        raw_uid = str(parsed.get("userId") or "").strip()
        if raw_uid:
            norm_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
            if norm_uid != user_id:
                continue
        dv = parsed.get("dataVersion")
        out[pid] = {
            "storedDataVersion": dv if type(dv) is int and dv >= 1 else None,
            "dataVersionExplicit": bool(parsed.get("dataVersionExplicit")),
        }
    return out


def _resolve_publisher_fingerprint(hub_base: Path, trust_sha256: str | None) -> str | None:
    deploy_mod = _HOOKS["deploy_mod"]
    if deploy_mod.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256:
        return deploy_mod.EMBEDDED_OFFICIAL_PUBLIC_KEY_SHA256
    pub_file = hub_base / deploy_mod.SOURCE_PUBLISHER_FILE
    if not hub_base.is_symlink() and not pub_file.is_symlink() and pub_file.is_file():
        try:
            stored = read_regular_file_bytes(pub_file, max_bytes=128).decode("ascii").strip()
            if re.fullmatch(r"[0-9a-f]{64}", stored):
                return stored
        except (OSError, UnicodeDecodeError, SecurityBoundaryError):
            pass
    return trust_sha256


def _state_signer_and_source(
    state: dict[str, Any],
    publisher_fp: str | None,
    legacy_fp: str | None,
) -> tuple[str | None, str | None, str, str | None]:
    if "signerFingerprint" in state:
        raw_fp = state.get("signerFingerprint")
        fingerprint = str(raw_fp) if isinstance(raw_fp, str) and raw_fp else None
        if raw_fp is None:
            sig_status: str | None = "unsigned"
        elif fingerprint and publisher_fp:
            sig_status = "official" if fingerprint == publisher_fp else "thirdParty"
        else:
            sig_status = None
    else:
        fingerprint = legacy_fp
        if fingerprint and publisher_fp:
            sig_status = "official" if fingerprint == publisher_fp else "thirdParty"
        else:
            sig_status = None

    raw_source_id = state.get("sourceId")
    if isinstance(raw_source_id, str) and raw_source_id.strip():
        source_id = raw_source_id.strip()[:80]
    else:
        source_id = "official" if fingerprint and fingerprint == legacy_fp else "manual"

    raw_source_name = state.get("sourceName")
    if isinstance(raw_source_name, str) and raw_source_name.strip():
        source_name: str | None = sanitize_diagnostic_text(raw_source_name, max_chars=80)
    elif source_id == "official":
        source_name = _HOOKS["OFFICIAL_NAME"]
    elif source_id == "manual":
        source_name = "手动安装"
    else:
        source_name = None
    return sig_status, fingerprint, source_id, source_name


def _verify_cached_catalog_blob(data: Any, public_key: Path) -> dict[str, Any] | None:
    if not (isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data)):
        return None
    try:
        payload, signature = (base64.b64decode(item, validate=True) for item in data)
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            (temp_dir / "catalog.json").write_bytes(payload)
            (temp_dir / "catalog.json.sig").write_bytes(signature)
            return load_verified_catalog(temp_dir, public_key)
    except Exception:
        return None


def _verify_third_party_cached_catalog(data: Any, pem: str) -> dict[str, Any] | None:
    if not pem.strip() or not (isinstance(data, list) and len(data) == 2 and all(isinstance(item, str) for item in data)):
        return None
    try:
        payload, signature = (base64.b64decode(item, validate=True) for item in data)
        with tempfile.TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            key = temp_dir / "source.pem"
            key.write_text(pem, encoding="ascii")
            require_p256_public_key(key)
            (temp_dir / "catalog.json").write_bytes(payload)
            (temp_dir / "catalog.json.sig").write_bytes(signature)
            return load_verified_catalog(temp_dir, key)
    except Exception:
        return None


def _read_market_sources_readonly(
    hub_base: Path,
    eff_catalog_dir: Path,
    eff_public_key: Path,
    trust_info: dict[str, Any],
    *,
    read_file_fn: Callable[..., bytes] = read_regular_file_bytes,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], str], dict[str, Any] | None]:
    """Read official and subscribed market source metadata without ever exposing PEM text."""
    sources_dir = hub_base / "market-sources"
    sources_out: list[dict[str, Any]] = []
    source_pkg_versions: dict[tuple[str, str], str] = {}

    official_cache_file = sources_dir / f"{_HOOKS['OFFICIAL']}.json"
    official_cache_present = (
        not hub_base.is_symlink()
        and not sources_dir.is_symlink()
        and _is_regular_present(official_cache_file)
    )
    official_cat: dict[str, Any] | None = None
    if official_cache_present and trust_info.get("valid"):
        raw_official, err = _read_json_safe(official_cache_file, stop_at=sources_dir, max_bytes=3 * 1024 * 1024)
        if not err:
            official_cat = _verify_cached_catalog_blob(raw_official, eff_public_key)

    mirrors = list(_HOOKS["DEFAULT_GITHUB_MIRROR_PREFIXES"])
    mirror_src_cat = official_cat
    if mirror_src_cat is None and trust_info.get("valid") and not eff_catalog_dir.is_symlink():
        try:
            mirror_src_cat = load_verified_catalog(eff_catalog_dir, eff_public_key)
        except Exception:
            mirror_src_cat = None
    if isinstance(mirror_src_cat, dict) and "githubMirrors" in mirror_src_cat:
        try:
            mirrors = validate_github_mirrors(mirror_src_cat["githubMirrors"])
        except ValueError:
            pass

    official_gen = official_cat.get("generatedAt") if isinstance(official_cat, dict) else None
    official_pkgs = official_cat.get("packages") if isinstance(official_cat, dict) else None
    sources_out.append({
        "id": _HOOKS["OFFICIAL"],
        "name": _HOOKS["OFFICIAL_NAME"],
        "url": f"{_HOOKS['RAW_CATALOG']}/catalog.json",
        "fingerprint": trust_info.get("sha256"),
        "enabled": True,
        "cachePresent": official_cache_present,
        "cacheVerified": official_cat is not None,
        "cachedGeneratedAt": int(official_gen) if isinstance(official_gen, (int, float)) and not isinstance(official_gen, bool) else None,
        "cachedPackageCount": len(official_pkgs) if isinstance(official_pkgs, list) else None,
        "githubMirrors": mirrors,
    })

    subs_file = sources_dir / "subscriptions.json"
    if not hub_base.is_symlink() and not sources_dir.is_symlink() and subs_file.is_file() and not subs_file.is_symlink():
        subs, err = _read_json_safe(subs_file, stop_at=sources_dir, max_bytes=512 * 1024)
        if not err and isinstance(subs, list):
            for item in subs:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "").strip()
                if not _SOURCE_ID_RE.fullmatch(sid):
                    continue
                cache_file = sources_dir / f"{sid}.json"
                cache_present = _is_regular_present(cache_file)
                verified_cat: dict[str, Any] | None = None
                if cache_present and isinstance(item.get("pem"), str):
                    raw_cache, c_err = _read_json_safe(cache_file, stop_at=sources_dir, max_bytes=3 * 1024 * 1024)
                    if not c_err:
                        verified_cat = _verify_third_party_cached_catalog(raw_cache, item["pem"])
                if isinstance(verified_cat, dict):
                    for pkg in verified_cat.get("packages") or []:
                        if isinstance(pkg, dict) and isinstance(pkg.get("id"), str) and isinstance(pkg.get("version"), str):
                            source_pkg_versions[(sid, pkg["id"])] = pkg["version"]
                gen_at = verified_cat.get("generatedAt") if isinstance(verified_cat, dict) else None
                pkgs = verified_cat.get("packages") if isinstance(verified_cat, dict) else None
                sources_out.append({
                    "id": sid,
                    "name": sanitize_diagnostic_text(item.get("name"), max_chars=120) or sid[:12],
                    "url": sanitize_diagnostic_text(item.get("url"), max_chars=240) or "",
                    "fingerprint": str(item.get("fingerprint") or "")[:64] or None,
                    "enabled": item.get("enabled") is not False,
                    "cachePresent": cache_present,
                    "cacheVerified": verified_cat is not None,
                    "cachedGeneratedAt": int(gen_at) if isinstance(gen_at, (int, float)) and not isinstance(gen_at, bool) else None,
                    "cachedPackageCount": len(pkgs) if isinstance(pkgs, list) else None,
                })
    return sources_out, source_pkg_versions, official_cat


def _read_recent_operations_readonly(hub_base: Path) -> list[dict[str, Any]]:
    sec_dir = hub_base / "security"
    ops_file = sec_dir / "operations-state.json"
    if hub_base.is_symlink() or sec_dir.is_symlink():
        return []
    parsed, err = _read_json_safe(ops_file, stop_at=sec_dir, max_bytes=512 * 1024)
    if err or not isinstance(parsed, dict):
        return []
    raw_ops = parsed.get("operations")
    if not isinstance(raw_ops, list):
        return []
    items: list[dict[str, Any]] = []
    for rec in raw_ops:
        if not isinstance(rec, dict) or not rec.get("operationId"):
            continue
        status = str(rec.get("operationStatus") or rec.get("status") or "unknown")[:32]
        err_status = _parse_optional_int(rec.get("errorStatus"), min_value=100, max_exclusive=600)
        items.append({
            "operationId": str(rec.get("operationId"))[:64],
            "kind": str(rec.get("kind") or "")[:40],
            "target": str(rec.get("target") or "")[:64],
            "operationStatus": status,
            "stage": str(rec.get("stage") or "")[:64],
            "errorCode": str(rec.get("errorCode"))[:64] if rec.get("errorCode") else None,
            "error": sanitize_diagnostic_text(rec.get("error") or rec.get("errorMessage"), max_chars=200),
            "errorStatus": err_status,
            "startedAtMs": _parse_optional_int(rec.get("startedAtMs"), min_value=0),
            "updatedAtMs": _parse_optional_int(rec.get("updatedAtMs"), min_value=0),
            "finishedAtMs": _parse_optional_int(rec.get("finishedAtMs"), min_value=0),
        })
    items.sort(key=lambda x: x.get("updatedAtMs") or x.get("startedAtMs") or 0, reverse=True)
    return items[:MAX_RECENT_OPERATIONS]


def _read_hub_update_readonly(hub_base: Path) -> dict[str, Any]:
    update_dir = hub_base / "update"
    status_file = update_dir / "status.json"
    out: dict[str, Any] = {"status": "idle", "latestVersion": None, "message": None}
    if hub_base.is_symlink() or update_dir.is_symlink():
        return out
    parsed, err = _read_json_safe(status_file, stop_at=update_dir, max_bytes=64 * 1024)
    if err or not isinstance(parsed, dict):
        return out
    raw_st = str(parsed.get("status") or "idle").strip()[:32] or "idle"
    latest = parsed.get("latestVersion")
    out["status"] = raw_st
    out["latestVersion"] = str(latest).strip()[:32] if isinstance(latest, str) and latest.strip() else None
    out["message"] = sanitize_diagnostic_text(parsed.get("message"), max_chars=200)
    return out


def _read_auto_update_readonly(hub_base: Path) -> dict[str, Any]:
    update_dir = hub_base / "update"
    auto_cfg_file = update_dir / "auto-update-config.json"
    auto_state_file = update_dir / "auto-update-state.json"
    summary: dict[str, Any] = {
        "autoUpdateHub": False,
        "autoUpdatePlugins": False,
        "includeThirdPartySources": False,
        "learning": True,
        "sampleHours": 0,
        "lastCheckAt": None,
        "nextCheckAt": None,
        "pausedCount": 0,
        "pausedTargets": [],
        "historyCount": 0,
        "recentHistory": [],
    }
    if hub_base.is_symlink() or update_dir.is_symlink():
        return summary

    raw_cfg, cfg_err = _read_json_safe(auto_cfg_file, stop_at=update_dir, max_bytes=16 * 1024)
    if not cfg_err and isinstance(raw_cfg, dict):
        summary["autoUpdateHub"] = raw_cfg.get("autoUpdateHub") is True
        summary["autoUpdatePlugins"] = raw_cfg.get("autoUpdatePlugins") is True
        summary["includeThirdPartySources"] = raw_cfg.get("includeThirdPartySources") is True

    raw_st, st_err = _read_json_safe(auto_state_file, stop_at=update_dir, max_bytes=256 * 1024)
    if not st_err and isinstance(raw_st, dict):
        sample_hours = _parse_optional_int(raw_st.get("totalSampleHours"), min_value=0) or 0
        summary["sampleHours"] = sample_hours
        summary["learning"] = sample_hours < 48
        last_chk = raw_st.get("lastCheckAt")
        next_chk = raw_st.get("nextCheckAt")
        summary["lastCheckAt"] = int(last_chk) if isinstance(last_chk, (int, float)) and not isinstance(last_chk, bool) else None
        summary["nextCheckAt"] = int(next_chk) if isinstance(next_chk, (int, float)) and not isinstance(next_chk, bool) else None

        failures = raw_st.get("failures")
        if isinstance(failures, dict):
            paused: list[dict[str, Any]] = []
            for target_key, rec in sorted(failures.items()):
                if not isinstance(rec, dict) or rec.get("paused") is not True:
                    continue
                paused.append({
                    "targetKey": str(target_key)[:64],
                    "targetName": sanitize_diagnostic_text(rec.get("targetName") or target_key, max_chars=80) or str(target_key)[:64],
                    "version": str(rec.get("version") or "")[:32],
                    "count": _parse_optional_int(rec.get("count"), min_value=0) or 0,
                    "errorCode": str(rec.get("errorCode"))[:64] if rec.get("errorCode") else None,
                    "reason": sanitize_diagnostic_text(rec.get("reason"), max_chars=160),
                    "pausedAt": int(rec["pausedAt"]) if isinstance(rec.get("pausedAt"), (int, float)) and not isinstance(rec.get("pausedAt"), bool) else None,
                })
            summary["pausedCount"] = len(paused)
            summary["pausedTargets"] = paused[:MAX_AUTO_UPDATE_PAUSED]

        history = raw_st.get("history")
        if isinstance(history, list):
            summary["historyCount"] = len(history)
            recent_hist: list[dict[str, Any]] = []
            for item in history[:MAX_AUTO_UPDATE_HISTORY]:
                if not isinstance(item, dict):
                    continue
                ts = item.get("timestamp")
                recent_hist.append({
                    "timestamp": int(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None,
                    "targetType": str(item.get("targetType") or "")[:16],
                    "targetId": str(item.get("targetId") or "")[:48],
                    "targetName": sanitize_diagnostic_text(item.get("targetName") or item.get("targetId"), max_chars=80) or "",
                    "fromVersion": str(item.get("fromVersion") or "")[:32],
                    "toVersion": str(item.get("toVersion") or "")[:32],
                    "status": str(item.get("status") or "")[:24],
                    "reason": sanitize_diagnostic_text(item.get("reason"), max_chars=160),
                })
            summary["recentHistory"] = recent_hist
    return summary


def _read_developer_mode_readonly(hub_base: Path) -> dict[str, Any]:
    sec_dir = hub_base / "security"
    if hub_base.is_symlink() or sec_dir.is_symlink():
        return {"state": "DISABLED", "enabled": False, "enabledAtMs": None, "expiresAtMs": None}
    raw_status = _HOOKS["DeveloperModeStore"](sec_dir).get_status()
    return {
        "state": str(raw_status.get("state") or "DISABLED"),
        "enabled": raw_status.get("enabled") is True,
        "enabledAtMs": raw_status.get("enabledAtMs") if type(raw_status.get("enabledAtMs")) is int else None,
        "expiresAtMs": raw_status.get("expiresAtMs") if type(raw_status.get("expiresAtMs")) is int else None,
    }


def _read_tail_regular_file(path: Path, *, max_bytes: int) -> tuple[str, bool]:
    """Read up to the tail `max_bytes` of a regular file without following symlinks."""
    if path.is_symlink():
        raise SecurityBoundaryError("UNSAFE_SYMLINK", f"Refusing symlink: {path}", 400)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags)
    read_from = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SecurityBoundaryError("NOT_REGULAR_FILE", f"Expected regular file: {path}", 400)
        size = max(0, int(st.st_size))
        read_from = max(0, size - max_bytes)
        clipped = read_from > 0
        starts_mid_line = False
        if clipped:
            os.lseek(fd, read_from - 1, os.SEEK_SET)
            starts_mid_line = os.read(fd, 1) != b"\n"
        chunks: list[bytes] = []
        remaining = min(size, max_bytes)
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8", errors="replace")
    if starts_mid_line:
        nl = text.find("\n")
        text = text[nl + 1 :] if nl >= 0 else ""
    return text, clipped


def _resolve_allowed_persistent_log_files(
    states: dict[str, tuple[dict[str, Any], dict[str, Any]]] | None = None,
    *,
    plugin_id: str | None = None,
) -> dict[str, str]:
    if plugin_id is not None:
        if states and plugin_id in states:
            st_obj, manifest = states[plugin_id]
            sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
            diag_cfg = resolve_manifest_diagnostics(manifest, plugin_id=plugin_id, signature_status=sig_status)
            log_cfg = resolve_manifest_logging(manifest, plugin_id=plugin_id, signature_status=sig_status)
            if diag_cfg["persistentLog"] and log_cfg["persistent"] and log_cfg["filename"]:
                return {plugin_id: log_cfg["filename"]}
            return {}
        if plugin_id in _LEGACY_FIRST_PARTY_LOG_FILENAMES:
            return {plugin_id: _LEGACY_FIRST_PARTY_LOG_FILENAMES[plugin_id]}
        return {}
    allowed: dict[str, str] = dict(HUB_CORE_LOG_FILENAMES)
    allowed.update(_LEGACY_FIRST_PARTY_LOG_FILENAMES)
    if states:
        for pid, (st_obj, manifest) in states.items():
            sig_status = st_obj.get("signatureStatus") if isinstance(st_obj, dict) else None
            diag_cfg = resolve_manifest_diagnostics(manifest, plugin_id=pid, signature_status=sig_status)
            log_cfg = resolve_manifest_logging(manifest, plugin_id=pid, signature_status=sig_status)
            if diag_cfg["persistentLog"] and log_cfg["persistent"] and log_cfg["filename"]:
                allowed[pid] = log_cfg["filename"]
    return allowed


def _collect_persistent_logs(
    resolved_root: Path,
    hub_base: Path,
    *,
    logs_section: dict[str, Any],
    trunc_reasons: list[str],
    plugin_id: str | None = None,
    allowed_log_files: dict[str, str] | None = None,
    read_tail_fn: Callable[..., tuple[bytes, bool]] = _read_tail_regular_file,
) -> bool:
    """Collect and strictly sanitize allowlisted persistent `/data` log entries."""
    effective_files = (
        allowed_log_files
        if allowed_log_files is not None
        else _resolve_allowed_persistent_log_files(plugin_id=plugin_id)
    )
    if plugin_id is not None and plugin_id not in effective_files:
        return False  # Community services use the journal, not private files.
    logs_dir = hub_base / "logs"
    if logs_dir.is_symlink() or not _has_non_symlink_ancestors(logs_dir, resolved_root):
        if logs_dir.is_symlink() or logs_dir.exists():
            logs_section["persistentOmittedFiles"].append({"file": "logs", "reason": "unsafe_symlink"})
            return True
        return False
    if not logs_dir.is_dir():
        return False

    try:
        real_logs_dir = Path(os.path.realpath(logs_dir))
    except OSError:
        logs_section["persistentOmittedFiles"].append({"file": "logs", "reason": "unreadable_dir"})
        return True

    degraded = False
    collected: list[dict[str, Any]] = []
    for service_id, base_name in effective_files.items():
        if plugin_id is not None and plugin_id != service_id:
            continue
        service_entries: list[dict[str, Any]] = []
        for fname in (f"{base_name}.1", base_name):
            candidate = logs_dir / fname
            if candidate.is_symlink():
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unsafe_symlink"})
                degraded = True
                continue
            try:
                real_candidate = Path(os.path.realpath(candidate))
            except OSError:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unreadable_path"})
                degraded = True
                continue
            if real_candidate.parent != real_logs_dir or real_candidate.name != fname:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "unsafe_symlink"})
                degraded = True
                continue
            if not candidate.exists():
                continue
            if not candidate.is_file():
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "not_regular_file"})
                degraded = True
                continue
            try:
                raw_text, clipped = read_tail_fn(candidate, max_bytes=MAX_PERSISTENT_TAIL_BYTES_PER_FILE)
                if clipped and "persistent_tail_limit" not in trunc_reasons:
                    trunc_reasons.append("persistent_tail_limit")
            except PermissionError:
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": "permission_denied"})
                degraded = True
                continue
            except (SecurityBoundaryError, OSError) as exc:
                reason = exc.code.lower() if isinstance(exc, SecurityBoundaryError) else type(exc).__name__
                logs_section["persistentOmittedFiles"].append({"file": fname, "reason": reason})
                degraded = True
                continue

            logs_section["persistentFilesRead"].append(fname)
            for raw_line in raw_text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                match = _PERSISTENT_LINE_RE.match(line)
                if match:
                    ts, lvl, _parsed_svc, msg_body = match.groups()
                else:
                    ts, lvl, msg_body = "", "INFO", line
                sanitized, _drop_reason = sanitize_log_message(msg_body)
                if sanitized is None:
                    logs_section["droppedUnsafeCount"] += 1
                    continue
                service_entries.append({
                    "timestamp": ts,
                    "service": service_id,
                    "level": lvl,
                    "priority": _LEVEL_TO_PRIORITY.get(lvl, "6"),
                    "file": fname,
                    "message": sanitized,
                })

        collected.extend(service_entries)

    logs_section["persistentEntries"].extend(collected)
    return degraded


def _read_web_apps_readonly(hub_base: Path, resolved_root: Path) -> dict[str, Any]:
    proxy_sock = _inspect_unix_socket(resolved_root, _HOOKS["native_entry"].WEBAPP_PROXY_SOCKET)
    web_apps_file = hub_base / "web-apps.json"
    if hub_base.is_symlink() or web_apps_file.is_symlink():
        return {
            "status": "unsafe_symlink",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    if not web_apps_file.exists():
        return {
            "status": "absent",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    load_web_apps_document = _HOOKS["load_web_apps_document"]

    try:
        doc = load_web_apps_document(hub_base)
    except Exception:
        return {
            "status": "corrupted",
            "count": 0,
            "pinnedCount": 0,
            "modes": {},
            "proxySocket": proxy_sock,
            "cards": [],
        }
    cards: list[dict[str, Any]] = []
    modes: dict[str, int] = {}
    pinned_count = 0
    for item in doc.get("apps", []):
        if not isinstance(item, dict):
            continue
        mode = str(item.get("openMode") or "unknown")
        modes[mode] = modes.get(mode, 0) + 1
        pinned = item.get("pinned") is True
        if pinned:
            pinned_count += 1
        target = item.get("target") if isinstance(item.get("target"), dict) else {}
        cards.append(
            {
                "key": str(item.get("key") or ""),
                "id": int(item.get("id") or 0),
                "openMode": mode,
                "scheme": str(target.get("scheme") or "http"),
                "port": int(target.get("port") or 0),
                "pinned": pinned,
            }
        )
    return {
        "status": "ok",
        "count": len(cards),
        "pinnedCount": pinned_count,
        "modes": modes,
        "proxySocket": proxy_sock,
        "cards": cards[:64],
    }
