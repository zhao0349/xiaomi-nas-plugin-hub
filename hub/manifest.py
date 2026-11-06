"""Validation for bundle-v1 manifests and signed catalogs."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .signing import SignatureError, validate_rel_posix_path, verify_detached


PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
SERVICE_UNIT_RE = re.compile(r"^[a-z0-9-]+\.service$")
NGINX_CONF_RE = re.compile(r"^[a-z0-9-]+\.conf$")
RELEASE_ROOT_RE = re.compile(r"^/data/plugin/[a-z0-9-]+$")
ICON_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.icon$")
REQUIREMENTS_RE = re.compile(r"^runtime/[A-Za-z0-9._/-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

CATEGORY_LABELS: dict[str, str] = {
    "monitoring": "系统监控",
    "container": "容器管理",
    "backup": "备份与同步",
    "download": "下载管理",
    "files": "文件共享",
}

REQUIRED_MANIFEST_KEYS = {
    "schemaVersion",
    "id",
    "name",
    "version",
    "pluginId",
    "port",
    "paths",
    "service",
    "nginx",
    "healthPath",
    "registry",
}
OPTIONAL_MANIFEST_KEYS = {"requirements"}


def validate_manifest(data: Any) -> dict[str, Any]:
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

    if "requirements" in data:
        if not isinstance(data["requirements"], str) or not REQUIREMENTS_RE.fullmatch(data["requirements"]):
            raise SignatureError("Invalid manifest requirements path")
    if not isinstance(data["registry"], dict):
        raise SignatureError("Invalid manifest registry object")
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
        if not SHA256_RE.fullmatch(str(pkg.get("sha256", ""))):
            raise SignatureError(f"Invalid package sha256 for {pkg_id}")
        for rel_field in ("bundle", "signature", "icon"):
            validate_rel_posix_path(str(pkg.get(rel_field, "")))
        if "category" in pkg and pkg["category"] not in CATEGORY_LABELS:
            raise SignatureError(f"Invalid package category for {pkg_id}: {pkg['category']!r}")
        if "navigation" in pkg:
            nav = pkg["navigation"]
            if not isinstance(nav, dict) or not str(nav.get("entryPath", "")).startswith("/plugin/"):
                raise SignatureError(f"Invalid package navigation for {pkg_id}")
    return catalog
