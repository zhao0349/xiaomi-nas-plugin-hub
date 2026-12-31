"""Validation for bundle-v1 manifests and signed catalogs."""

from __future__ import annotations

import ipaddress
import json
import re
import shutil
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

from .signing import (
    SignatureError,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
SERVICE_UNIT_RE = re.compile(r"^[a-z0-9-]+\.service$")
NGINX_CONF_RE = re.compile(r"^[a-z0-9-]+\.conf$")
RELEASE_ROOT_RE = re.compile(r"^/data/plugin/[a-z0-9-]+$")
ICON_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.icon$")
REQUIREMENTS_RE = re.compile(r"^runtime/[A-Za-z0-9._/-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_PACKAGE_BYTES = 256 * 1024 * 1024

CATEGORY_LABELS: dict[str, str] = {
    "monitoring": "系统监控",
    "container": "容器管理",
    "backup": "备份与同步",
    "download": "下载管理",
    "files": "文件共享",
    "media": "影音与安防",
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
OPTIONAL_MANIFEST_KEYS = {
    "requirements",
    "firstPartySocketBridge",
    "media",
    "category",
    "summary",
    "entry",
    "extension",
    "dataVersion",
    "minDataVersion",
    "autoUpdate",
    "suppressUpdate",
}
DATA_VERSION_MIN_HUB_VERSION = "1.3.4"

DEFAULT_GITHUB_MIRROR_PREFIXES: tuple[str, ...] = (
    "https://ghfast.top",
    "https://gh-proxy.org",
    "https://hk.gh-proxy.org",
)
MAX_GITHUB_MIRROR_PREFIXES = 3
GITHUB_ALLOWED_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
_HOST_RE = re.compile(r"^[a-z0-9.-]+$")
_LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".lan", ".home", ".localdomain")


def is_allowed_cnb_host(hostname: str) -> bool:
    """Return True for CNB domains and Tencent Cloud COS object storage redirect hosts."""
    host = (hostname or "").lower().rstrip(".")
    return bool(host) and not host.startswith(".") and (
        host == "cnb.cool" or host.endswith(".cnb.cool") or host.endswith(".myqcloud.com")
    )


def _is_ip_literal(hostname: str) -> bool:
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        return False


def _validate_public_hostname(hostname: str) -> str:
    host = (hostname or "").lower().rstrip(".")
    if (
        not host
        or "." not in host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or not _HOST_RE.fullmatch(host)
        or _is_ip_literal(host)
        or host == "localhost"
        or host.endswith(_LOCAL_HOST_SUFFIXES)
    ):
        raise ValueError(f"Invalid public mirror host: {hostname!r}")
    return host


def normalize_github_mirror_prefix(value: str) -> str:
    """Validate and normalize a public HTTPS GitHub acceleration prefix."""
    if not isinstance(value, str):
        raise ValueError("GitHub mirror prefix must be a string")
    raw = value.strip()
    if not raw or len(raw) > 256:
        raise ValueError("GitHub mirror prefix must be 1..256 characters")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or parsed.netloc.lower() != host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"Unsupported GitHub mirror prefix: {value!r}")
    host = _validate_public_hostname(host)
    if host in GITHUB_ALLOWED_HOSTS or is_allowed_cnb_host(host):
        raise ValueError(f"GitHub mirror prefix must point to a proxy host: {value!r}")
    if any(part in (".", "..") for part in parsed.path.split("/")):
        raise ValueError(f"Invalid path in GitHub mirror prefix: {value!r}")
    clean_path = parsed.path.rstrip("/")
    return f"https://{host}{clean_path}"


def validate_github_mirrors(values: Any, *, max_count: int = MAX_GITHUB_MIRROR_PREFIXES) -> list[str]:
    """Validate 0..max_count normalized unique HTTPS GitHub acceleration prefixes."""
    if not isinstance(values, (list, tuple)):
        raise ValueError("githubMirrors must be a list of HTTPS URL prefixes")
    if len(values) > max_count:
        raise ValueError(f"At most {max_count} GitHub mirror prefixes are allowed")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        prefix = normalize_github_mirror_prefix(item)
        if prefix in seen:
            raise ValueError(f"Duplicate GitHub mirror prefix: {prefix}")
        seen.add(prefix)
        normalized.append(prefix)
    return normalized


def parse_github_mirrors_input(
    raw: str | Sequence[str] | None,
    *,
    max_count: int = MAX_GITHUB_MIRROR_PREFIXES,
) -> list[str]:
    """Parse whitespace/comma-separated GitHub mirror prefixes from CI or CLI input."""
    if raw is None:
        return []
    if isinstance(raw, str):
        items = [item for item in re.split(r"[\s,]+", raw.strip()) if item]
    else:
        items = [str(item).strip() for item in raw if str(item).strip()]
    return validate_github_mirrors(items, max_count=max_count)


def _validate_update_policy_fields(mapping: dict[str, Any], *, context: str) -> None:
    for key in ("autoUpdate", "suppressUpdate"):
        if key in mapping and type(mapping[key]) is not bool:
            raise SignatureError(f"Invalid {context} {key}")


def _validate_data_version_fields(mapping: dict[str, Any], *, context: str) -> None:
    if "minDataVersion" in mapping and "dataVersion" not in mapping:
        raise SignatureError(f"{context} minDataVersion requires dataVersion")
    if "dataVersion" not in mapping:
        return
    data_ver = mapping["dataVersion"]
    if type(data_ver) is not int or data_ver < 1:
        raise SignatureError(f"Invalid {context} dataVersion")
    if "minDataVersion" in mapping:
        min_data_ver = mapping["minDataVersion"]
        if type(min_data_ver) is not int or not (1 <= min_data_ver <= data_ver):
            raise SignatureError(f"Invalid {context} minDataVersion")


def catalog_document(
    packages: list[dict[str, Any]],
    generated_at: int,
    *,
    github_mirrors: Sequence[str] | None = None,
) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schemaVersion": 1,
        "name": "Xiaomi NAS Plugin Hub",
        "generatedAt": generated_at,
        "categories": [{"id": key, "label": label} for key, label in CATEGORY_LABELS.items()],
        "packages": packages,
    }
    if github_mirrors is not None:
        document["githubMirrors"] = validate_github_mirrors(github_mirrors)
    return document


def _parse_semver_key(version: str) -> tuple[tuple[int, int, int], int, tuple[tuple[int, int | str], ...]]:
    core_and_pre = version.strip().split("+", 1)[0]
    if "-" in core_and_pre:
        core_str, pre_str = core_and_pre.split("-", 1)
    else:
        core_str, pre_str = core_and_pre, ""
    parts = core_str.split(".")
    if len(parts) != 3 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid SemVer string: {version!r}")
    core = (int(parts[0]), int(parts[1]), int(parts[2]))
    if not pre_str:
        return (core, 1, ())
    pre_tokens: list[tuple[int, int | str]] = []
    for field in pre_str.split("."):
        if not field:
            raise ValueError(f"Invalid SemVer pre-release identifier: {version!r}")
        if field.isdigit():
            pre_tokens.append((0, int(field)))
        else:
            pre_tokens.append((1, field))
    return (core, 0, tuple(pre_tokens))


def compare_semver(ver_a: str, ver_b: str) -> int:
    """Compare two SemVer strings (including pre-release versions). Returns -1, 0, or 1."""
    key_a = _parse_semver_key(ver_a)
    key_b = _parse_semver_key(ver_b)
    if key_a[:2] != key_b[:2]:
        return 1 if key_a[:2] > key_b[:2] else -1
    pre_a, pre_b = key_a[2], key_b[2]
    for tok_a, tok_b in zip(pre_a, pre_b):
        if tok_a == tok_b:
            continue
        if tok_a[0] != tok_b[0]:
            return 1 if tok_a[0] > tok_b[0] else -1
        return 1 if tok_a[1] > tok_b[1] else -1  # type: ignore[operator]
    if len(pre_a) != len(pre_b):
        return 1 if len(pre_a) > len(pre_b) else -1
    return 0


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

    if "entry" in data or "extension" in data:
        plugin_id = data["id"]
        if (data.get("entry") != {"type": "unix-http"} or data.get("firstPartySocketBridge")
                or paths["uiKey"] != plugin_id or paths["releaseRoot"] != f"/data/plugin/{plugin_id}"):
            raise SignatureError("Invalid external plugin entry or paths")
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

    if "media" in data:
        if data["media"] != "media.file.v1" or "extension" not in data:
            raise SignatureError("Only external plugins can declare media.file.v1")
        if compare_semver(data["extension"]["minHubVersion"], "1.6.2") < 0:
            raise SignatureError("media.file.v1 requires extension.minHubVersion >= 1.6.2")

    _validate_data_version_fields(data, context="manifest")
    _validate_update_policy_fields(data, context="manifest")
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
