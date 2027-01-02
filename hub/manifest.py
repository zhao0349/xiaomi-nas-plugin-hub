"""Validation for bundle-v1 manifests and signed catalogs."""

from __future__ import annotations

import json
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .manifest_schema import (
    ALLOWED_BRIDGE_KEY_FORMATS as ALLOWED_BRIDGE_KEY_FORMATS,
    ALLOWED_INTERNAL_BRIDGE_ORIGINS as ALLOWED_INTERNAL_BRIDGE_ORIGINS,
    BRIDGE_KEY_HEADER_RE as BRIDGE_KEY_HEADER_RE,
    CATEGORY_LABELS as CATEGORY_LABELS,
    COMPANION_ROUTE_RE as COMPANION_ROUTE_RE,
    DATA_VERSION_MIN_HUB_VERSION as DATA_VERSION_MIN_HUB_VERSION,
    DECLARATIVE_MANIFEST_KEYS as DECLARATIVE_MANIFEST_KEYS,
    DEFAULT_GITHUB_MIRROR_PREFIXES as DEFAULT_GITHUB_MIRROR_PREFIXES,
    ENGINE_CONTAINER_RE as ENGINE_CONTAINER_RE,
    ENTRY_HEADER_RE as ENTRY_HEADER_RE,
    EPOCH_KEY_RE as EPOCH_KEY_RE,
    ERROR_CODE_RE as ERROR_CODE_RE,
    FORBIDDEN_QUERY_KEYS as FORBIDDEN_QUERY_KEYS,
    GITHUB_ALLOWED_HOSTS as GITHUB_ALLOWED_HOSTS,
    ICON_NAME_RE as ICON_NAME_RE,
    LEGACY_FIRST_PARTY_BRIDGE_IDS as LEGACY_FIRST_PARTY_BRIDGE_IDS,
    LEGACY_V16_MANIFEST_FALLBACKS as LEGACY_V16_MANIFEST_FALLBACKS,
    LEGACY_V16_OPTIONAL_MANIFEST_KEYS as LEGACY_V16_OPTIONAL_MANIFEST_KEYS,
    LOG_FILENAME_RE as LOG_FILENAME_RE,
    MANIFEST_FORMATS as MANIFEST_FORMATS,
    MANIFEST_FORMAT_COMPAT as MANIFEST_FORMAT_COMPAT,
    MANIFEST_FORMAT_DECLARATIVE as MANIFEST_FORMAT_DECLARATIVE,
    MAX_GITHUB_MIRROR_PREFIXES as MAX_GITHUB_MIRROR_PREFIXES,
    MAX_PACKAGE_BYTES as MAX_PACKAGE_BYTES,
    MAX_ROUTE_TIMEOUT_SECONDS as MAX_ROUTE_TIMEOUT_SECONDS,
    MEDIA_PREFIX_RE as MEDIA_PREFIX_RE,
    NGINX_CONF_RE as NGINX_CONF_RE,
    OPTIONAL_MANIFEST_KEYS as OPTIONAL_MANIFEST_KEYS,
    PLUGIN_ID_RE as PLUGIN_ID_RE,
    PROJECTION_KEY_RE as PROJECTION_KEY_RE,
    QUERY_KEY_RE as QUERY_KEY_RE,
    RELEASE_ROOT_RE as RELEASE_ROOT_RE,
    REQUIRED_MANIFEST_KEYS as REQUIRED_MANIFEST_KEYS,
    REQUIREMENTS_RE as REQUIREMENTS_RE,
    RESERVED_FIRST_PARTY_PROJECTION_IDS as RESERVED_FIRST_PARTY_PROJECTION_IDS,
    RESERVED_FIRST_PARTY_PROJECTION_KEYS as RESERVED_FIRST_PARTY_PROJECTION_KEYS,
    RESERVED_FIRST_PARTY_SOCKETS as RESERVED_FIRST_PARTY_SOCKETS,
    RESERVED_FIRST_PARTY_UNITS as RESERVED_FIRST_PARTY_UNITS,
    ROUTE_SUBPATH_RE as ROUTE_SUBPATH_RE,
    SEMVER_RE as SEMVER_RE,
    SERVICE_UNIT_RE as SERVICE_UNIT_RE,
    SESSION_COOKIE_RE as SESSION_COOKIE_RE,
    SESSION_HEADER_RE as SESSION_HEADER_RE,
    SHA256_RE as SHA256_RE,
    SOCKET_PATH_RE as SOCKET_PATH_RE,
    STATE_SUFFIX_RE as STATE_SUFFIX_RE,
    _HOST_RE as _HOST_RE,
    _LOCAL_HOST_SUFFIXES as _LOCAL_HOST_SUFFIXES,
    _is_ip_literal as _is_ip_literal,
    _parse_semver_key as _parse_semver_key,
    _validate_clean_target_path as _validate_clean_target_path,
    _validate_data_version_fields as _validate_data_version_fields,
    _validate_public_hostname as _validate_public_hostname,
    _validate_subpath as _validate_subpath,
    _validate_update_policy_fields as _validate_update_policy_fields,
    compare_semver as compare_semver,
    is_allowed_cnb_host as is_allowed_cnb_host,
    is_legacy_v16_compatible_manifest as is_legacy_v16_compatible_manifest,
    normalize_github_mirror_prefix as normalize_github_mirror_prefix,
    parse_github_mirrors_input as parse_github_mirrors_input,
    validate_github_mirrors as validate_github_mirrors,
    validate_legacy_v16_manifest_keys as validate_legacy_v16_manifest_keys,
)
from .signing import (
    SignatureError,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


def catalog_document(
    packages: list[dict[str, Any]],
    generated_at: int,
    *,
    github_mirrors: Sequence[str] | None = None,
    manifest_format: str | None = None,
) -> dict[str, Any]:
    if manifest_format is not None and manifest_format not in MANIFEST_FORMATS:
        raise ValueError(f"Unsupported catalog manifestFormat: {manifest_format!r}")
    document: dict[str, Any] = {
        "schemaVersion": 1,
        "name": "Xiaomi NAS Plugin Hub",
        "generatedAt": generated_at,
        "categories": [{"id": key, "label": label} for key, label in CATEGORY_LABELS.items()],
        "packages": packages,
    }
    if manifest_format == MANIFEST_FORMAT_DECLARATIVE:
        document["manifestFormat"] = MANIFEST_FORMAT_DECLARATIVE
    if github_mirrors is not None:
        document["githubMirrors"] = validate_github_mirrors(github_mirrors)
    return document


def _validate_bridge_section(data: dict[str, Any], *, is_extension: bool) -> None:
    bridge = data.get("bridge")
    if bridge is None:
        return
    if not isinstance(bridge, dict):
        raise SignatureError("Invalid manifest bridge object")
    allowed_keys = {
        "socketPath",
        "sessionHeader",
        "sessionCookie",
        "projectionKey",
        "projectionId",
        "routeMaxBodyBytes",
        "routeTimeouts",
        "extraQueryKeys",
        "injectEntryHeaders",
        "injectLanTlsHeaders",
        "partitionedSecureCookies",
        "companionRoutes",
        "companionAnonymousRoutes",
    }
    extra = set(bridge.keys()) - allowed_keys
    if extra:
        raise SignatureError(f"Unexpected manifest bridge keys: {sorted(extra)}")

    plugin_id = data["id"]
    plugin_num = data["pluginId"]

    if "socketPath" in bridge:
        sock = bridge["socketPath"]
        if not isinstance(sock, str) or not SOCKET_PATH_RE.fullmatch(sock) or ".." in sock:
            raise SignatureError("Invalid manifest bridge.socketPath")
        if is_extension and sock != f"/run/xmhub-{plugin_id}/http.sock":
            raise SignatureError("Extension manifest bridge.socketPath must use plugin namespace")
        if is_extension and sock in RESERVED_FIRST_PARTY_SOCKETS:
            raise SignatureError("Extension manifest cannot claim reserved first-party socketPath")

    if "sessionHeader" in bridge:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare legacy bridge.sessionHeader")
        if not isinstance(bridge["sessionHeader"], str) or not SESSION_HEADER_RE.fullmatch(bridge["sessionHeader"]):
            raise SignatureError("Invalid manifest bridge.sessionHeader")

    if "sessionCookie" in bridge:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare legacy bridge.sessionCookie")
        if not isinstance(bridge["sessionCookie"], str) or not SESSION_COOKIE_RE.fullmatch(bridge["sessionCookie"]):
            raise SignatureError("Invalid manifest bridge.sessionCookie")

    if "projectionKey" in bridge:
        pkey = bridge["projectionKey"]
        if not isinstance(pkey, str) or not PROJECTION_KEY_RE.fullmatch(pkey):
            raise SignatureError("Invalid manifest bridge.projectionKey")
        if is_extension and pkey != f"xmhubapp{plugin_num}":
            raise SignatureError("Extension manifest bridge.projectionKey must match xmhubapp<pluginId>")

    if "projectionId" in bridge:
        pid_val = bridge["projectionId"]
        if type(pid_val) is not int or pid_val < 1:
            raise SignatureError("Invalid manifest bridge.projectionId")
        if is_extension and (pid_val != plugin_num or pid_val in RESERVED_FIRST_PARTY_PROJECTION_IDS.values()):
            raise SignatureError("Extension manifest bridge.projectionId must match pluginId")

    if "routeMaxBodyBytes" in bridge:
        rmb = bridge["routeMaxBodyBytes"]
        if not isinstance(rmb, dict) or len(rmb) > 32:
            raise SignatureError("Invalid manifest bridge.routeMaxBodyBytes")
        for subpath, limit in rmb.items():
            _validate_subpath(subpath, context="bridge.routeMaxBodyBytes")
            if type(limit) is not int or not (1 <= limit <= MAX_PACKAGE_BYTES):
                raise SignatureError(f"Invalid bridge.routeMaxBodyBytes limit for {subpath!r}")

    if "routeTimeouts" in bridge:
        rt = bridge["routeTimeouts"]
        if not isinstance(rt, dict) or len(rt) > 32:
            raise SignatureError("Invalid manifest bridge.routeTimeouts")
        for subpath, secs in rt.items():
            _validate_subpath(subpath, context="bridge.routeTimeouts")
            if type(secs) is not int or not (1 <= secs <= MAX_ROUTE_TIMEOUT_SECONDS):
                raise SignatureError(f"Invalid bridge.routeTimeouts value for {subpath!r}")

    if "extraQueryKeys" in bridge:
        qkeys = bridge["extraQueryKeys"]
        if not isinstance(qkeys, list) or len(qkeys) > 32:
            raise SignatureError("Invalid manifest bridge.extraQueryKeys")
        for key in qkeys:
            if not isinstance(key, str) or not QUERY_KEY_RE.fullmatch(key) or key.lower() in FORBIDDEN_QUERY_KEYS:
                raise SignatureError(f"Invalid manifest bridge.extraQueryKeys entry: {key!r}")

    if "injectEntryHeaders" in bridge:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare bridge.injectEntryHeaders")
        ieh = bridge["injectEntryHeaders"]
        if not isinstance(ieh, dict) or not set(ieh.keys()).issubset({"entry", "prefix"}):
            raise SignatureError("Invalid manifest bridge.injectEntryHeaders")
        for hval in ieh.values():
            if not isinstance(hval, str) or not ENTRY_HEADER_RE.fullmatch(hval):
                raise SignatureError(f"Invalid bridge.injectEntryHeaders header: {hval!r}")

    for flag in ("injectLanTlsHeaders", "partitionedSecureCookies"):
        if flag in bridge:
            if is_extension:
                raise SignatureError(f"Extension manifest cannot declare bridge.{flag}")
            if type(bridge[flag]) is not bool:
                raise SignatureError(f"Invalid manifest bridge.{flag}")

    parsed_companion: set[str] = set()
    if "companionRoutes" in bridge:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare bridge.companionRoutes")
        croutes = bridge["companionRoutes"]
        if not isinstance(croutes, list) or len(croutes) > 32:
            raise SignatureError("Invalid manifest bridge.companionRoutes")
        for item in croutes:
            if not isinstance(item, str) or not COMPANION_ROUTE_RE.fullmatch(item):
                raise SignatureError(f"Invalid manifest bridge.companionRoutes entry: {item!r}")
            _, subpath = item.split(" ", 1)
            _validate_subpath(subpath, context="bridge.companionRoutes")
            parsed_companion.add(item)

    if "companionAnonymousRoutes" in bridge:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare bridge.companionAnonymousRoutes")
        anon = bridge["companionAnonymousRoutes"]
        if not isinstance(anon, list) or len(anon) > 16:
            raise SignatureError("Invalid manifest bridge.companionAnonymousRoutes")
        for item in anon:
            if not isinstance(item, str) or item not in parsed_companion:
                raise SignatureError("bridge.companionAnonymousRoutes must be a subset of companionRoutes")


def _validate_lan_routing_section(data: dict[str, Any], *, is_extension: bool) -> None:
    lan = data.get("lanRouting")
    if lan is None:
        return
    if is_extension:
        raise SignatureError("Extension manifest cannot declare privileged lanRouting policies")
    if not isinstance(lan, dict):
        raise SignatureError("Invalid manifest lanRouting object")
    extra = set(lan.keys()) - {"httpsRequiredPaths", "mediaRelay", "internalSocketBridges"}
    if extra:
        raise SignatureError(f"Unexpected manifest lanRouting keys: {sorted(extra)}")

    if "httpsRequiredPaths" in lan:
        paths = lan["httpsRequiredPaths"]
        if not isinstance(paths, list) or len(paths) > 16:
            raise SignatureError("Invalid manifest lanRouting.httpsRequiredPaths")
        for p in paths:
            _validate_subpath(p, context="lanRouting.httpsRequiredPaths")

    if "mediaRelay" in lan:
        mr = lan["mediaRelay"]
        if not isinstance(mr, dict):
            raise SignatureError("Invalid manifest lanRouting.mediaRelay")
        mr_extra = set(mr.keys()) - {"pathPrefix", "queryKeys", "revokeNativeMediaOnLogout", "allowHeadUnderPrefix"}
        if mr_extra or "pathPrefix" not in mr:
            raise SignatureError("Invalid manifest lanRouting.mediaRelay keys")
        if not isinstance(mr["pathPrefix"], str) or not MEDIA_PREFIX_RE.fullmatch(mr["pathPrefix"]):
            raise SignatureError("Invalid manifest lanRouting.mediaRelay.pathPrefix")
        qkeys = mr.get("queryKeys", [])
        if not isinstance(qkeys, list) or len(qkeys) > 32:
            raise SignatureError("Invalid manifest lanRouting.mediaRelay.queryKeys")
        for key in qkeys:
            if not isinstance(key, str) or not QUERY_KEY_RE.fullmatch(key) or key.lower() in FORBIDDEN_QUERY_KEYS:
                raise SignatureError(f"Invalid mediaRelay queryKey: {key!r}")
        for flag in ("revokeNativeMediaOnLogout", "allowHeadUnderPrefix"):
            if flag in mr and type(mr[flag]) is not bool:
                raise SignatureError(f"Invalid manifest lanRouting.mediaRelay.{flag}")

    if "internalSocketBridges" in lan:
        bridges = lan["internalSocketBridges"]
        if not isinstance(bridges, list) or len(bridges) > 8:
            raise SignatureError("Invalid manifest lanRouting.internalSocketBridges")
        req_keys = {
            "publicPath", "upstreamPath", "method", "keyHeader",
            "keyFormat", "errorCode", "allowedOrigins", "timeoutSeconds", "requireHttps",
        }
        for item in bridges:
            if not isinstance(item, dict) or set(item.keys()) != req_keys:
                raise SignatureError("Invalid manifest lanRouting.internalSocketBridges entry")
            _validate_subpath(item["publicPath"], context="internalSocketBridges.publicPath")
            _validate_subpath(item["upstreamPath"], context="internalSocketBridges.upstreamPath")
            if item["method"] != "GET":
                raise SignatureError("internalSocketBridges.method must be GET")
            if not isinstance(item["keyHeader"], str) or not BRIDGE_KEY_HEADER_RE.fullmatch(item["keyHeader"]):
                raise SignatureError("Invalid internalSocketBridges.keyHeader")
            if item["keyFormat"] not in ALLOWED_BRIDGE_KEY_FORMATS:
                raise SignatureError("Invalid internalSocketBridges.keyFormat")
            if not isinstance(item["errorCode"], str) or not ERROR_CODE_RE.fullmatch(item["errorCode"]):
                raise SignatureError("Invalid internalSocketBridges.errorCode")
            origins = item["allowedOrigins"]
            if not isinstance(origins, list) or not origins or any(o not in ALLOWED_INTERNAL_BRIDGE_ORIGINS for o in origins):
                raise SignatureError("Invalid internalSocketBridges.allowedOrigins")
            if type(item["timeoutSeconds"]) is not int or not (1 <= item["timeoutSeconds"] <= 30):
                raise SignatureError("Invalid internalSocketBridges.timeoutSeconds")
            if type(item["requireHttps"]) is not bool:
                raise SignatureError("Invalid internalSocketBridges.requireHttps")


def _validate_lifecycle_section(data: dict[str, Any], *, is_extension: bool) -> None:
    lc = data.get("lifecycle")
    if lc is None:
        return
    if not isinstance(lc, dict):
        raise SignatureError("Invalid manifest lifecycle object")
    allowed = {
        "bootRestoreBefore",
        "engineContainer",
        "cleanTargets",
        "uninstallStateSuffixes",
        "projectionEpochKey",
        "watermarkResetScope",
    }
    extra = set(lc.keys()) - allowed
    if extra:
        raise SignatureError(f"Unexpected manifest lifecycle keys: {sorted(extra)}")

    plugin_id = data["id"]
    release_root = data["paths"]["releaseRoot"]

    if "bootRestoreBefore" in lc and type(lc["bootRestoreBefore"]) is not bool:
        raise SignatureError("Invalid manifest lifecycle.bootRestoreBefore")

    if "engineContainer" in lc:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare lifecycle.engineContainer")
        if not isinstance(lc["engineContainer"], str) or not ENGINE_CONTAINER_RE.fullmatch(lc["engineContainer"]):
            raise SignatureError("Invalid manifest lifecycle.engineContainer")

    if "cleanTargets" in lc:
        ct = lc["cleanTargets"]
        if not isinstance(ct, dict) or not set(ct.keys()).issubset({"config", "all"}):
            raise SignatureError("Invalid manifest lifecycle.cleanTargets")
        for mode_key, paths_list in ct.items():
            if not isinstance(paths_list, list) or len(paths_list) > 16:
                raise SignatureError(f"Invalid manifest lifecycle.cleanTargets.{mode_key}")
            for p in paths_list:
                _validate_clean_target_path(p, plugin_id=plugin_id, release_root=release_root)

    if "uninstallStateSuffixes" in lc:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare lifecycle.uninstallStateSuffixes")
        sufs = lc["uninstallStateSuffixes"]
        if not isinstance(sufs, list) or len(sufs) > 8:
            raise SignatureError("Invalid manifest lifecycle.uninstallStateSuffixes")
        for s in sufs:
            if not isinstance(s, str) or not STATE_SUFFIX_RE.fullmatch(s):
                raise SignatureError(f"Invalid lifecycle.uninstallStateSuffixes entry: {s!r}")

    if "projectionEpochKey" in lc:
        if is_extension:
            raise SignatureError("Extension manifest cannot declare lifecycle.projectionEpochKey")
        if not isinstance(lc["projectionEpochKey"], str) or not EPOCH_KEY_RE.fullmatch(lc["projectionEpochKey"]):
            raise SignatureError("Invalid manifest lifecycle.projectionEpochKey")

    if "watermarkResetScope" in lc and lc["watermarkResetScope"] not in ("config", "all"):
        raise SignatureError("Invalid manifest lifecycle.watermarkResetScope")


def _validate_diagnostics_and_logging_sections(data: dict[str, Any], *, is_extension: bool) -> None:
    plugin_id = data["id"]
    service_unit = data["service"]

    diag = data.get("diagnostics")
    if diag is not None:
        if not isinstance(diag, dict) or not set(diag.keys()).issubset({"unit", "persistentLog"}):
            raise SignatureError("Invalid manifest diagnostics object")
        if "unit" in diag:
            if not isinstance(diag["unit"], str) or not SERVICE_UNIT_RE.fullmatch(diag["unit"]):
                raise SignatureError("Invalid manifest diagnostics.unit")
            if diag["unit"] != service_unit:
                raise SignatureError("Manifest diagnostics.unit must match manifest service")
            if is_extension and diag["unit"] != f"xmhub-{plugin_id}.service":
                raise SignatureError("Extension manifest diagnostics.unit must match xmhub-<id>.service")
        if "persistentLog" in diag and type(diag["persistentLog"]) is not bool:
            raise SignatureError("Invalid manifest diagnostics.persistentLog")

    log_cfg = data.get("logging")
    if log_cfg is not None:
        if not isinstance(log_cfg, dict) or not set(log_cfg.keys()).issubset({"persistent", "filename"}):
            raise SignatureError("Invalid manifest logging object")
        if "persistent" in log_cfg and type(log_cfg["persistent"]) is not bool:
            raise SignatureError("Invalid manifest logging.persistent")
        if "filename" in log_cfg:
            fname = log_cfg["filename"]
            if not isinstance(fname, str) or not LOG_FILENAME_RE.fullmatch(fname):
                raise SignatureError("Invalid manifest logging.filename")
            if fname != f"{plugin_id}.log":
                raise SignatureError("Manifest logging.filename must match <id>.log")


def resolve_manifest_bridge(manifest: Mapping[str, Any] | None, *, app_id: str | None = None) -> dict[str, Any]:
    """Resolve bridge transport and proxy policy from manifest with bounded v1.6.x fallback."""
    pid = app_id or (str(manifest.get("id") or "") if isinstance(manifest, Mapping) else "")
    is_ext = bool(isinstance(manifest, Mapping) and ("entry" in manifest or "extension" in manifest))
    declared = manifest.get("bridge") if isinstance(manifest, Mapping) and isinstance(manifest.get("bridge"), Mapping) else None
    fallback = LEGACY_V16_MANIFEST_FALLBACKS.get(pid, {}).get("bridge", {}) if not is_ext or pid in LEGACY_V16_MANIFEST_FALLBACKS else {}
    src = declared if declared is not None else fallback

    paths_obj = manifest.get("paths") if isinstance(manifest, Mapping) and isinstance(manifest.get("paths"), Mapping) else {}
    ui_key = str(paths_obj.get("uiKey") or pid)
    socket_path = src.get("socketPath")
    if not isinstance(socket_path, str) or not socket_path:
        if pid and PLUGIN_ID_RE.fullmatch(pid):
            socket_path = f"/run/xmhub-{pid}/http.sock"
        else:
            socket_path = ""

    raw_header = src.get("sessionHeader")
    session_header: tuple[str, str] | None = (
        ("HTTP_" + raw_header.upper().replace("-", "_"), raw_header)
        if isinstance(raw_header, str) and raw_header
        else None
    )
    session_cookie = src.get("sessionCookie") if isinstance(src.get("sessionCookie"), str) else None

    proj_key = src.get("projectionKey") if isinstance(src.get("projectionKey"), str) else None
    proj_id = src.get("projectionId") if type(src.get("projectionId")) is int else None
    if not proj_key and isinstance(manifest, Mapping) and manifest.get("entry") == {"type": "unix-http"}:
        num_id = manifest.get("pluginId")
        if type(num_id) is int and num_id > 0:
            proj_key = f"xmhubapp{num_id}"
            proj_id = proj_id if proj_id is not None else num_id

    companion_routes: frozenset[tuple[str, str]] = frozenset(
        tuple(item.split(" ", 1))  # type: ignore[misc]
        for item in src.get("companionRoutes", ())
        if isinstance(item, str) and " " in item
    )
    companion_anon: frozenset[tuple[str, str]] = frozenset(
        tuple(item.split(" ", 1))  # type: ignore[misc]
        for item in src.get("companionAnonymousRoutes", ())
        if isinstance(item, str) and " " in item
    )

    return {
        "uiKey": ui_key,
        "socketPath": socket_path,
        "sessionHeader": session_header,
        "sessionCookie": session_cookie,
        "projectionKey": proj_key,
        "projectionId": proj_id,
        "routeMaxBodyBytes": dict(src.get("routeMaxBodyBytes") or {}),
        "routeTimeouts": dict(src.get("routeTimeouts") or {}),
        "extraQueryKeys": frozenset(src.get("extraQueryKeys") or ()),
        "injectEntryHeaders": dict(src.get("injectEntryHeaders") or {}),
        "injectLanTlsHeaders": bool(src.get("injectLanTlsHeaders", False)),
        "partitionedSecureCookies": bool(src.get("partitionedSecureCookies", False)),
        "companionRoutes": companion_routes,
        "companionAnonymousRoutes": companion_anon,
        "isLegacyFirstPartyBridge": bool(session_header is not None),
    }


def resolve_manifest_lan_routing(manifest: Mapping[str, Any] | None, *, app_id: str | None = None) -> dict[str, Any]:
    """Resolve LAN routing capabilities from manifest with bounded v1.6.x fallback."""
    pid = app_id or (str(manifest.get("id") or "") if isinstance(manifest, Mapping) else "")
    is_ext = bool(isinstance(manifest, Mapping) and ("entry" in manifest or "extension" in manifest))
    if is_ext:
        return {"httpsRequiredPaths": frozenset(), "mediaRelay": None, "internalSocketBridges": ()}
    declared = manifest.get("lanRouting") if isinstance(manifest, Mapping) and isinstance(manifest.get("lanRouting"), Mapping) else None
    src = declared if declared is not None else LEGACY_V16_MANIFEST_FALLBACKS.get(pid, {}).get("lanRouting", {})
    media_relay = src.get("mediaRelay") if isinstance(src.get("mediaRelay"), Mapping) else None
    return {
        "httpsRequiredPaths": frozenset(src.get("httpsRequiredPaths") or ()),
        "mediaRelay": dict(media_relay) if media_relay else None,
        "internalSocketBridges": tuple(dict(b) for b in (src.get("internalSocketBridges") or ())),
    }


def resolve_manifest_lifecycle(manifest: Mapping[str, Any] | None, *, plugin_id: str | None = None) -> dict[str, Any]:
    """Resolve lifecycle metadata (cleanup paths, engine container, boot ordering) with bounded v1.6.x fallback."""
    pid = plugin_id or (str(manifest.get("id") or "") if isinstance(manifest, Mapping) else "")
    is_ext = bool(isinstance(manifest, Mapping) and ("entry" in manifest or "extension" in manifest))
    declared = manifest.get("lifecycle") if isinstance(manifest, Mapping) and isinstance(manifest.get("lifecycle"), Mapping) else None
    fallback = LEGACY_V16_MANIFEST_FALLBACKS.get(pid, {}).get("lifecycle", {})
    src = declared if declared is not None else fallback

    ct = src.get("cleanTargets") if isinstance(src.get("cleanTargets"), Mapping) else None
    if ct is not None:
        config_targets = list(ct.get("config") or ())
        if pid and f"/data/backup/plugins/{pid}/state" not in config_targets:
            config_targets.append(f"/data/backup/plugins/{pid}/state")
        all_extra_targets = list(ct.get("all") or ())
    else:
        config_targets = [f"/data/backup/plugins/{pid}/state"] if pid else []
        all_extra_targets = (
            [f"/data/backup/plugins/{pid}/data"]
            if pid and (is_ext or pid not in LEGACY_V16_MANIFEST_FALLBACKS)
            else []
        )

    watermark_scope = src.get("watermarkResetScope")
    if watermark_scope not in ("config", "all"):
        watermark_scope = "config" if pid in LEGACY_V16_MANIFEST_FALLBACKS else "all"

    return {
        "bootRestoreBefore": bool(src.get("bootRestoreBefore", False)),
        "engineContainer": src.get("engineContainer") if isinstance(src.get("engineContainer"), str) else None,
        "cleanTargets": {"config": config_targets, "all": all_extra_targets},
        "uninstallStateSuffixes": tuple(src.get("uninstallStateSuffixes") or ()),
        "projectionEpochKey": src.get("projectionEpochKey") if isinstance(src.get("projectionEpochKey"), str) else None,
        "watermarkResetScope": watermark_scope,
    }


def resolve_manifest_diagnostics(
    manifest: Mapping[str, Any] | None,
    *,
    plugin_id: str | None = None,
    signature_status: str | None = None,
) -> dict[str, Any]:
    """Resolve allowed systemd diagnostic unit and persistent log eligibility."""
    pid = plugin_id or (str(manifest.get("id") or "") if isinstance(manifest, Mapping) else "")
    is_ext = bool(isinstance(manifest, Mapping) and ("entry" in manifest or "extension" in manifest))
    fallback = LEGACY_V16_MANIFEST_FALLBACKS.get(pid, {})
    declared = manifest.get("diagnostics") if isinstance(manifest, Mapping) and isinstance(manifest.get("diagnostics"), Mapping) else None

    if is_ext:
        expected_unit = f"xmhub-{pid}.service"
    elif declared and isinstance(declared.get("unit"), str):
        expected_unit = declared["unit"]
    elif fallback.get("service"):
        expected_unit = str(fallback["service"])
    else:
        expected_unit = f"xmhub-{pid}.service"

    # Untrusted third-party extensions never get host-owned persistent logs.
    if is_ext and signature_status not in (None, "official") and pid not in LEGACY_V16_MANIFEST_FALLBACKS:
        persistent_log = False
    elif declared is not None and "persistentLog" in declared:
        persistent_log = bool(declared["persistentLog"]) and (not is_ext or signature_status in (None, "official") or pid in LEGACY_V16_MANIFEST_FALLBACKS)
    elif fallback:
        persistent_log = bool(fallback.get("diagnostics", {}).get("persistentLog", False))
    else:
        persistent_log = False

    return {"unit": expected_unit, "persistentLog": persistent_log}


def resolve_manifest_logging(
    manifest: Mapping[str, Any] | None,
    *,
    plugin_id: str | None = None,
    signature_status: str | None = None,
) -> dict[str, Any]:
    """Resolve persistent log eligibility and canonical filename from manifest with bounded v1.6.x fallback."""
    pid = plugin_id or (str(manifest.get("id") or "") if isinstance(manifest, Mapping) else "")
    is_ext = bool(isinstance(manifest, Mapping) and ("entry" in manifest or "extension" in manifest))
    fallback = LEGACY_V16_MANIFEST_FALLBACKS.get(pid, {}).get("logging", {})
    declared = manifest.get("logging") if isinstance(manifest, Mapping) and isinstance(manifest.get("logging"), Mapping) else None

    if is_ext and signature_status not in (None, "official") and pid not in LEGACY_V16_MANIFEST_FALLBACKS:
        return {"persistent": False, "filename": None}

    if declared is not None:
        persistent = bool(declared.get("persistent", False))
        filename = str(declared["filename"]) if persistent and isinstance(declared.get("filename"), str) else (f"{pid}.log" if persistent and pid else None)
        return {"persistent": persistent, "filename": filename}

    if fallback:
        persistent = bool(fallback.get("persistent", False))
        return {"persistent": persistent, "filename": fallback.get("filename") if persistent else None}

    return {"persistent": False, "filename": None}


def validate_manifest(data: Any, *, for_install: bool = False) -> dict[str, Any]:
    """Keep legacy state readable, but never admit a new package with an unordered version."""
    if not isinstance(data, dict):
        raise SignatureError("manifest.json must be a JSON object")
    keys = set(data.keys())
    missing = REQUIRED_MANIFEST_KEYS - keys
    extra = keys - (REQUIRED_MANIFEST_KEYS | OPTIONAL_MANIFEST_KEYS)
    if missing or extra:
        raise SignatureError(
            f"Invalid manifest keys; missing={sorted(missing)}, unexpected={sorted(extra)}"
        )
    if data["schemaVersion"] != 1:
        raise SignatureError("Unsupported manifest schemaVersion")
    if not isinstance(data["id"], str) or not PLUGIN_ID_RE.fullmatch(data["id"]):
        raise SignatureError("Invalid manifest id")
    if not isinstance(data["name"], str) or not (1 <= len(data["name"]) <= 40):
        raise SignatureError("Invalid manifest name")
    if not isinstance(data["version"], str) or not SEMVER_RE.fullmatch(data["version"]):
        raise SignatureError("Invalid manifest version")
    if for_install:
        try:
            _parse_semver_key(data["version"])
        except ValueError as exc:
            raise SignatureError("Invalid manifest version") from exc
    if isinstance(data["pluginId"], bool) or not isinstance(data["pluginId"], int) or data["pluginId"] < 1:
        raise SignatureError("Invalid numeric pluginId")
    if isinstance(data["port"], bool) or not isinstance(data["port"], int) or not (1024 <= data["port"] <= 65535):
        raise SignatureError("Invalid service port")
    if not isinstance(data["service"], str) or not SERVICE_UNIT_RE.fullmatch(data["service"]):
        raise SignatureError("Invalid systemd service unit name")
    if not isinstance(data["nginx"], str) or not NGINX_CONF_RE.fullmatch(data["nginx"]):
        raise SignatureError("Invalid nginx config filename")
    if not isinstance(data["healthPath"], str) or not data["healthPath"].startswith("/"):
        raise SignatureError("Invalid healthPath")

    paths = data["paths"]
    if not isinstance(paths, dict) or set(paths.keys()) != {"releaseRoot", "uiKey", "iconName"}:
        raise SignatureError("Invalid manifest paths object")
    if not isinstance(paths["releaseRoot"], str) or not RELEASE_ROOT_RE.fullmatch(paths["releaseRoot"]):
        raise SignatureError("Invalid paths.releaseRoot")
    if not isinstance(paths["uiKey"], str) or not PLUGIN_ID_RE.fullmatch(paths["uiKey"]):
        raise SignatureError("Invalid paths.uiKey")
    if not isinstance(paths["iconName"], str) or not ICON_NAME_RE.fullmatch(paths["iconName"]):
        raise SignatureError("Invalid paths.iconName")

    is_extension = "entry" in data or "extension" in data
    if is_extension:
        plugin_id = data["id"]
        if (data.get("entry") != {"type": "unix-http"} or data.get("firstPartySocketBridge")
                or paths["uiKey"] != plugin_id or paths["releaseRoot"] != f"/data/plugin/{plugin_id}"):
            raise SignatureError("Invalid external plugin entry or paths")
        if for_install and (data["service"] != f"xmhub-{plugin_id}.service" or data["service"] in RESERVED_FIRST_PARTY_UNITS):
            raise SignatureError("Extension manifest must use xmhub-<id>.service and cannot claim a reserved systemd unit")
        extension = data.get("extension")
        if not isinstance(extension, dict) or set(extension) != {"author", "source", "license", "minHubVersion", "architecture"}:
            raise SignatureError("Invalid extension metadata")
        if any(not isinstance(value, str) or not value.strip() for value in extension.values()):
            raise SignatureError("Extension metadata fields must be nonempty strings")
        try:
            source = urlsplit(extension["source"])
        except ValueError as exc:
            raise SignatureError("Invalid extension source URL") from exc
        if source.scheme != "https" or not source.hostname or source.username is not None or source.password is not None:
            raise SignatureError("Extension source must be an HTTPS URL")
        if for_install:
            try:
                _parse_semver_key(extension["minHubVersion"])
            except ValueError as exc:
                raise SignatureError("Invalid extension minHubVersion") from exc
        if not SEMVER_RE.fullmatch(extension["minHubVersion"]) or extension["architecture"] not in ("any", "linux-arm64"):
            raise SignatureError("Invalid extension compatibility fields")

    _validate_data_version_fields(data, context="manifest")
    _validate_update_policy_fields(data, context="manifest")
    _validate_bridge_section(data, is_extension=is_extension)
    _validate_lan_routing_section(data, is_extension=is_extension)
    _validate_lifecycle_section(data, is_extension=is_extension)
    _validate_diagnostics_and_logging_sections(data, is_extension=is_extension)
    if "extension" in data and "dataVersion" in data:
        if compare_semver(data["extension"]["minHubVersion"], DATA_VERSION_MIN_HUB_VERSION) < 0:
            raise SignatureError(
                f"Declaring dataVersion requires extension.minHubVersion >= {DATA_VERSION_MIN_HUB_VERSION}"
            )

    if "requirements" in data:
        if not isinstance(data["requirements"], str) or not REQUIREMENTS_RE.fullmatch(data["requirements"]):
            raise SignatureError("Invalid manifest requirements path")
        validate_rel_posix_path(data["requirements"])
    if "firstPartySocketBridge" in data and type(data["firstPartySocketBridge"]) is not bool:
        raise SignatureError("Invalid manifest firstPartySocketBridge flag")
    if "category" in data and (not isinstance(data["category"], str) or data["category"] not in CATEGORY_LABELS):
        raise SignatureError("Invalid manifest category")
    if "summary" in data and not isinstance(data["summary"], str):
        raise SignatureError("Invalid manifest summary")
    if not isinstance(data["registry"], dict):
        raise SignatureError("Invalid manifest registry object")
    for field in ("info", "frontend"):
        if field in data["registry"] and not isinstance(data["registry"][field], dict):
            raise SignatureError(f"Invalid manifest registry.{field} object")
    if not isinstance(data["registry"].get("frontend", {}).get("desc", ""), str):
        raise SignatureError("Invalid manifest registry.frontend.desc")
    return data


def load_verified_catalog(catalog_dir: Path, public_key: Path) -> dict[str, Any]:
    catalog_file = catalog_dir / "catalog.json"
    sig_file = catalog_dir / "catalog.json.sig"
    verify_detached(catalog_file, sig_file, public_key)
    try:
        catalog = json.loads(catalog_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SignatureError(f"Failed to parse catalog.json: {exc}") from exc
    if not isinstance(catalog, dict) or catalog.get("schemaVersion") != 1:
        raise SignatureError("Unsupported catalog schemaVersion")
    catalog_manifest_format = catalog.get("manifestFormat")
    if catalog_manifest_format is not None and catalog_manifest_format not in MANIFEST_FORMATS:
        raise SignatureError(f"Unsupported catalog manifestFormat: {catalog_manifest_format!r}")
    if "githubMirrors" in catalog:
        try:
            catalog["githubMirrors"] = validate_github_mirrors(catalog["githubMirrors"])
        except ValueError as exc:
            raise SignatureError(f"Invalid catalog githubMirrors: {exc}") from exc
    packages = catalog.get("packages")
    if not isinstance(packages, list):
        raise SignatureError("Catalog packages must be a list")
    seen_ids: set[str] = set()
    for pkg in packages:
        if not isinstance(pkg, dict) or not PLUGIN_ID_RE.fullmatch(str(pkg.get("id", ""))):
            raise SignatureError("Catalog contains invalid package entry")
        pkg_id = pkg["id"]
        if pkg_id in seen_ids:
            raise SignatureError(f"Duplicate package id in catalog: {pkg_id}")
        seen_ids.add(pkg_id)
        pkg_manifest_format = pkg.get("manifestFormat")
        if pkg_manifest_format is not None:
            if pkg_manifest_format not in MANIFEST_FORMATS:
                raise SignatureError(f"Invalid package manifestFormat for {pkg_id}: {pkg_manifest_format!r}")
            if (
                pkg_manifest_format == MANIFEST_FORMAT_DECLARATIVE
                and catalog_manifest_format != MANIFEST_FORMAT_DECLARATIVE
            ):
                raise SignatureError(
                    f"Compatible catalog cannot advertise declarative-only package {pkg_id}"
                )
        if not SHA256_RE.fullmatch(str(pkg.get("sha256", ""))):
            raise SignatureError(f"Invalid package sha256 for {pkg_id}")
        if "iconSha256" in pkg and not SHA256_RE.fullmatch(str(pkg["iconSha256"])):
            raise SignatureError(f"Invalid icon sha256 for {pkg_id}")
        if {"releaseTag", "assetName", "assetSize"} & pkg.keys():
            version = pkg.get("version")
            if (not isinstance(version, str) or not SEMVER_RE.fullmatch(version)
                    or not isinstance(pkg.get("releaseTag"), str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", pkg["releaseTag"])
                    or pkg.get("assetName") != f"{pkg_id}-{version}.mihub"
                    or type(pkg.get("assetSize")) is not int or not 0 < pkg["assetSize"] <= MAX_PACKAGE_BYTES):
                raise SignatureError(f"Invalid release asset for {pkg_id}")
        for rel_field in ("bundle", "signature", "icon"):
            validate_rel_posix_path(str(pkg.get(rel_field, "")))
        if "category" in pkg and pkg["category"] not in CATEGORY_LABELS:
            raise SignatureError(f"Invalid package category for {pkg_id}: {pkg['category']!r}")
        if "navigation" in pkg:
            nav = pkg["navigation"]
            if not isinstance(nav, dict) or not str(nav.get("entryPath", "")).startswith("/plugin/"):
                raise SignatureError(f"Invalid package navigation for {pkg_id}")
        _validate_data_version_fields(pkg, context=f"catalog package {pkg_id}")
        _validate_update_policy_fields(pkg, context=f"catalog package {pkg_id}")
    return catalog


def copy_catalog_index(source: Path, destination: Path) -> None:
    """Stage the public catalog and icons without any installable payloads."""
    def ignore(directory: str, names: list[str]) -> set[str]:
        return {"bundles", "SHA256SUMS.txt", "verification.json"} if Path(directory) == source else set()

    shutil.copytree(source, destination, ignore=ignore, symlinks=True)
    sums = source / "SHA256SUMS.txt"
    if sums.is_symlink():
        raise SignatureError("Refusing symlinked catalog checksums")
    if sums.is_file():
        lines = sums.read_text(encoding="utf-8").splitlines(keepends=True)
        (destination / sums.name).write_text(
            "".join(line for line in lines if not line.partition("  ")[2].startswith("bundles/")),
            encoding="utf-8",
        )


def verify_signed_catalog_dir(catalog_dir: Path, trusted_public_key: Path) -> dict[str, Any]:
    """Fail-closed verification of a signed catalog directory against an external trust anchor."""
    if catalog_dir.is_symlink() or not catalog_dir.is_dir():
        raise SignatureError(f"Catalog path is not a regular directory: {catalog_dir}")
    resolved_catalog = catalog_dir.resolve()
    trusted_fp = public_key_der_sha256(trusted_public_key)

    for entry in resolved_catalog.rglob("*"):
        if entry.is_symlink():
            rel = entry.relative_to(resolved_catalog).as_posix()
            raise SignatureError(f"Symlink is not allowed in signed catalog: {rel}")

    sums_file = resolved_catalog / "SHA256SUMS.txt"
    pub_file = resolved_catalog / "repository-public.pem"
    pub_fp_file = resolved_catalog / "repository-public.sha256"
    if not sums_file.is_file():
        raise SignatureError("Missing SHA256SUMS.txt in signed catalog")
    if not pub_file.is_file() or not pub_fp_file.is_file():
        raise SignatureError("Missing repository-public.pem or repository-public.sha256 in catalog")

    catalog_key_fp = public_key_der_sha256(pub_file)
    if catalog_key_fp != trusted_fp:
        raise SignatureError(
            f"Catalog public key mismatch against trust anchor: expected {trusted_fp}, got {catalog_key_fp}"
        )
    try:
        recorded_fp = pub_fp_file.read_text(encoding="ascii").strip().lower()
    except (OSError, UnicodeDecodeError) as exc:
        raise SignatureError(f"Unreadable repository-public.sha256: {exc}") from exc
    if recorded_fp != trusted_fp:
        raise SignatureError(
            f"Catalog repository-public.sha256 mismatch: expected {trusted_fp}, got {recorded_fp}"
        )

    recorded_sums: dict[str, str] = {}
    try:
        sums_lines = sums_file.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise SignatureError(f"Unreadable SHA256SUMS.txt: {exc}") from exc
    for line in sums_lines:
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise SignatureError(f"Malformed line in SHA256SUMS.txt: {line!r}")
        digest, rel_name = parts
        if not SHA256_RE.fullmatch(digest):
            raise SignatureError(f"Invalid digest in SHA256SUMS.txt for {rel_name!r}")
        validate_rel_posix_path(rel_name)
        if rel_name in recorded_sums:
            raise SignatureError(f"Duplicate entry in SHA256SUMS.txt: {rel_name!r}")
        recorded_sums[rel_name] = digest

    actual_files = {
        p.relative_to(resolved_catalog).as_posix()
        for p in resolved_catalog.rglob("*")
        if p.is_file()
        and p.relative_to(resolved_catalog).as_posix() not in ("SHA256SUMS.txt", "verification.json")
    }
    if set(recorded_sums.keys()) != actual_files:
        missing = sorted(actual_files - set(recorded_sums.keys()))
        extra = sorted(set(recorded_sums.keys()) - actual_files)
        raise SignatureError(f"SHA256SUMS.txt mismatch: missing={missing}, extra={extra}")

    for rel_name, expected_digest in sorted(recorded_sums.items()):
        actual_digest = sha256_digest(resolved_catalog / rel_name)
        if actual_digest != expected_digest:
            raise SignatureError(f"Checksum mismatch for {rel_name}")

    catalog = load_verified_catalog(resolved_catalog, trusted_public_key)
    packages = catalog["packages"]
    includes_bundles = (resolved_catalog / "bundles").exists()
    if not packages and includes_bundles:
        raise SignatureError("A catalog with bundles must declare its packages")

    declared_artifacts = {
        "catalog.json",
        "catalog.json.sig",
        "repository-public.pem",
        "repository-public.sha256",
    }
    for pkg in packages:
        pkg_id = pkg["id"]
        if pkg.get("category") not in CATEGORY_LABELS:
            raise SignatureError(f"Package {pkg_id} missing valid category")
        nav = pkg.get("navigation")
        if not isinstance(nav, dict) or not str(nav.get("entryPath", "")).startswith("/plugin/"):
            raise SignatureError(f"Package {pkg_id} missing valid navigation metadata")
        if pkg.get("icon"):
            declared_artifacts.add(pkg["icon"])
            if "iconSha256" in pkg and sha256_digest(resolved_catalog / pkg["icon"]) != pkg["iconSha256"]:
                raise SignatureError(f"Catalog icon sha256 mismatch for {pkg_id}")
        if not includes_bundles:
            continue
        declared_artifacts.add(pkg["bundle"])
        declared_artifacts.add(pkg["signature"])
        if "assetName" in pkg:
            declared_artifacts.add("bundles/" + pkg["assetName"])
        bundle_file = resolved_catalog / pkg["bundle"]
        sig_file = resolved_catalog / pkg["signature"]
        if sha256_digest(bundle_file) != pkg["sha256"]:
            raise SignatureError(f"Catalog sha256 mismatch for bundle {pkg['bundle']}")
        verify_detached(bundle_file, sig_file, trusted_public_key)

    if declared_artifacts != actual_files:
        undeclared = sorted(actual_files - declared_artifacts)
        missing_decl = sorted(declared_artifacts - actual_files)
        raise SignatureError(
            f"Catalog declared artifacts mismatch: undeclared={undeclared}, missing={missing_decl}"
        )

    return {
        "catalog": catalog,
        "packages": packages,
        "publicKeySha256": trusted_fp,
        "fileCount": len(actual_files),
    }
