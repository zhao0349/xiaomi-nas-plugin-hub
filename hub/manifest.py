"""Validation for bundle-v1 manifests and signed catalogs."""

from __future__ import annotations

import ipaddress
import json
import re
import shutil
from pathlib import Path, PurePosixPath
from typing import Any
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from .signing import (
    SignatureError,
    public_key_der_sha256,
    sha256_digest,
    validate_rel_posix_path,
    verify_detached,
)


class ManifestResourceConflictError(SignatureError):
    """Raised when a manifest claims a Hub-reserved plugin ID, port, numeric ID, or path."""


PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
SERVICE_UNIT_RE = re.compile(r"^[a-z0-9-]+\.service$")
NGINX_CONF_RE = re.compile(r"^[a-z0-9-]+\.conf$")
RELEASE_ROOT_RE = re.compile(r"^/data/plugin/[a-z0-9-]+$")
ICON_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.icon$")
REQUIREMENTS_RE = re.compile(r"^runtime/[A-Za-z0-9._/-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SOCKET_PATH_RE = re.compile(r"^/run/[a-z0-9][a-z0-9-]{1,63}/http\.sock$")
SESSION_HEADER_RE = re.compile(r"^X-[A-Za-z0-9-]{1,40}-Session$")
SESSION_COOKIE_RE = re.compile(r"^xiaomi_[a-z0-9_]{1,40}_session$")
PROJECTION_KEY_RE = re.compile(r"^xmhub[a-z0-9]{2,40}$")
ROUTE_SUBPATH_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,120}$")
MEDIA_PREFIX_RE = re.compile(r"^/[a-z0-9_-]{1,40}/$")
QUERY_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
ENTRY_HEADER_RE = re.compile(r"^X-Xiaomi-[A-Za-z0-9-]{1,40}$")
BRIDGE_KEY_HEADER_RE = re.compile(r"^X-[A-Za-z0-9-]{1,40}$")
ERROR_CODE_RE = re.compile(r"^[A-Z0-9_]{1,40}$")
ENGINE_CONTAINER_RE = re.compile(r"^xiaomi-hub-[a-z0-9-]{2,40}$")
STATE_SUFFIX_RE = re.compile(r"^\.[a-z0-9-]{1,32}$")
EPOCH_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,40}Epoch$")
LOG_FILENAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}\.log$")
COMPANION_ROUTE_RE = re.compile(r"^(GET|POST|HEAD) (/[A-Za-z0-9._/-]{1,120})$")
FORBIDDEN_QUERY_KEYS = frozenset({"token", "stok"})
ALLOWED_BRIDGE_KEY_FORMATS = frozenset({"timestamp-hex64"})
ALLOWED_INTERNAL_BRIDGE_ORIGINS = frozenset({"null", "file://"})
MAX_PACKAGE_BYTES = 256 * 1024 * 1024
MAX_ROUTE_TIMEOUT_SECONDS = 3600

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
LEGACY_V16_OPTIONAL_MANIFEST_KEYS = {
    "requirements",
    "firstPartySocketBridge",
    "category",
    "summary",
    "entry",
    "extension",
    "dataVersion",
    "minDataVersion",
    "autoUpdate",
    "suppressUpdate",
}
DECLARATIVE_MANIFEST_KEYS = frozenset({
    "bridge",
    "lanRouting",
    "lifecycle",
    "diagnostics",
    "logging",
})
OPTIONAL_MANIFEST_KEYS = LEGACY_V16_OPTIONAL_MANIFEST_KEYS | DECLARATIVE_MANIFEST_KEYS
MANIFEST_FORMAT_COMPAT = "compat"
MANIFEST_FORMAT_DECLARATIVE = "declarative"
MANIFEST_FORMATS = (MANIFEST_FORMAT_COMPAT, MANIFEST_FORMAT_DECLARATIVE)
DATA_VERSION_MIN_HUB_VERSION = "1.3.4"


def is_legacy_v16_compatible_manifest(data: Mapping[str, Any]) -> bool:
    """Return True iff the manifest uses only keys accepted by Hub v1.6.1."""
    if not isinstance(data, Mapping):
        return False
    keys = set(data.keys())
    return REQUIRED_MANIFEST_KEYS.issubset(keys) and keys.issubset(
        REQUIRED_MANIFEST_KEYS | LEGACY_V16_OPTIONAL_MANIFEST_KEYS
    )


def validate_legacy_v16_manifest_keys(data: Mapping[str, Any]) -> None:
    """Fail closed if a manifest contains keys that Hub v1.6.1 rejects during installation."""
    if not isinstance(data, Mapping):
        raise SignatureError("Manifest must be a JSON object")
    keys = set(data.keys())
    missing = REQUIRED_MANIFEST_KEYS - keys
    extra = keys - (REQUIRED_MANIFEST_KEYS | LEGACY_V16_OPTIONAL_MANIFEST_KEYS)
    if missing or extra:
        raise SignatureError(
            f"Invalid manifest keys for v1.6.1 compatibility: missing={sorted(missing)}, unexpected={sorted(extra)}"
        )

# Bounded v1.6.x compatibility fallback for already-installed manifests that
# predate the declarative bridge/lanRouting/lifecycle/diagnostics/logging keys.
# Remove once v1.6.x installed manifests are retired.
LEGACY_V16_MANIFEST_FALLBACKS: dict[str, dict[str, Any]] = {
    "devicemanager": {
        "service": "xiaomi-device-manager.service",
        "releaseRoot": "/data/plugin/xiaomi-device-manager",
        "bridge": {
            "socketPath": "/run/xiaomi-device-manager/http.sock",
            "sessionHeader": "X-DeviceManager-Session",
            "sessionCookie": "xiaomi_devicemanager_session",
            "projectionKey": "xmhubdevicemanager",
            "projectionId": 11101,
        },
        "lanRouting": {
            "httpsRequiredPaths": ["/api/ups/pairing"],
            "internalSocketBridges": [
                {
                    "publicPath": "/api/ups-monitor/sample",
                    "upstreamPath": "/internal/ups-monitor/sample",
                    "method": "GET",
                    "keyHeader": "X-UPS-Monitor-Key",
                    "keyFormat": "timestamp-hex64",
                    "errorCode": "UPS_TICKET_INVALID",
                    "allowedOrigins": ["null", "file://"],
                    "timeoutSeconds": 4,
                    "requireHttps": True,
                },
            ],
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/plugin/xiaomi-device-manager/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-device-manager.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "devicemanager.log"},
    },
    "dockerctl": {
        "service": "xiaomi-dockerctl.service",
        "releaseRoot": "/data/plugin/dockerctl",
        "bridge": {
            "socketPath": "/run/xiaomi-dockerctl/http.sock",
            "sessionHeader": "X-Dockerctl-Session",
            "sessionCookie": "xiaomi_dockerctl_session",
            "projectionKey": "xmhubdockerctl",
            "projectionId": 11102,
            "routeMaxBodyBytes": {"/api/compose/up": 256 * 1024},
            "routeTimeouts": {
                "/api/images/pull": 75,
                "/api/compose/up": 75,
                "/api/containers/upgrade": 75,
                "/api/containers/upgrade/recover": 75,
            },
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/dockerctl/state"],
                "all": [
                    "/data/backup/plugins/dockerctl/compose",
                    "/data/plugin/dockerctl/bin",
                ],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-dockerctl.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "dockerctl.log"},
    },
    "pcbackup": {
        "service": "xiaomi-pcbackup.service",
        "releaseRoot": "/data/plugin/pcbackup",
        "bridge": {
            "socketPath": "/run/xiaomi-pcbackup/http.sock",
            "sessionHeader": "X-Pcbackup-Session",
            "sessionCookie": "xiaomi_pcbackup_session",
            "projectionKey": "xmhubpcbackup",
            "projectionId": 11103,
            "routeMaxBodyBytes": {
                "/api/companion/exchange": 16384,
                "/api/companion/heartbeat": 262144,
                "/api/companion/job-state": 131072,
                "/api/jobs/plan": 10 * 1024 * 1024,
                "/api/jobs/chunk": 12 * 1024 * 1024,
                "/api/jobs/commit": 65536,
            },
            "routeTimeouts": {
                "/api/jobs/plan": 300,
            },
            "injectLanTlsHeaders": True,
            "companionRoutes": [
                "POST /api/companion/exchange",
                "POST /api/companion/heartbeat",
                "GET /api/companion/jobs",
                "GET /api/jobs/session",
                "POST /api/jobs/plan",
                "POST /api/jobs/chunk",
                "POST /api/jobs/commit",
                "POST /api/companion/job-state",
            ],
            "companionAnonymousRoutes": ["POST /api/companion/exchange"],
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/pcbackup/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-pcbackup.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "pcbackup.log"},
    },
    "motrix": {
        "service": "motrix-web-proxy.service",
        "releaseRoot": "/data/plugin/motrix",
        "bridge": {
            "socketPath": "/run/xiaomi-motrix/http.sock",
            "sessionHeader": "X-Motrix-Session",
            "sessionCookie": "xiaomi_motrix_session",
            "projectionKey": "xmhubmotrix",
            "projectionId": 11104,
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "engineContainer": "xiaomi-hub-motrix",
            "cleanTargets": {
                "config": [
                    "/data/backup/plugins/motrix/state",
                    "/data/plugin/motrix/engine-config",
                ],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "motrix-web-proxy.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "motrix.log"},
    },
    "webdav": {
        "service": "xiaomi-webdav.service",
        "releaseRoot": "/data/plugin/webdav",
        "bridge": {
            "socketPath": "/run/xiaomi-webdav/http.sock",
            "sessionHeader": "X-Webdav-Session",
            "sessionCookie": "xiaomi_webdav_session",
            "projectionKey": "xmhubwebdav",
            "projectionId": 11105,
            "routeMaxBodyBytes": {"/api/connections": 80 * 1024},
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/webdav/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-webdav.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "webdav.log"},
    },
    "qbittorrent": {
        "service": "xiaomi-qbittorrent.service",
        "releaseRoot": "/data/plugin/qbittorrent",
        "bridge": {
            "socketPath": "/run/xiaomi-qbittorrent/http.sock",
            "sessionHeader": "X-Qbittorrent-Session",
            "sessionCookie": "xiaomi_qbittorrent_session",
            "projectionKey": "xmhubqbittorrent",
            "projectionId": 11106,
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "engineContainer": "xiaomi-hub-qbittorrent",
            "cleanTargets": {
                "config": [
                    "/data/backup/plugins/qbittorrent/state",
                    "/data/plugin/qbittorrent/engine-config",
                ],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-qbittorrent.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "qbittorrent.log"},
    },
    "115sync": {
        "service": "xiaomi-115-sync.service",
        "releaseRoot": "/data/plugin/115-sync",
        "bridge": {
            "socketPath": "/run/xiaomi-115-sync/http.sock",
            "sessionHeader": "X-115sync-Session",
            "sessionCookie": "xiaomi_115sync_session",
            "projectionKey": "xmhub115sync",
            "projectionId": 11107,
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/115sync/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-115-sync.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "115sync.log"},
    },
    "aliyundrivesync": {
        "service": "xiaomi-aliyundrive-sync.service",
        "releaseRoot": "/data/plugin/aliyundrive-sync",
        "bridge": {
            "socketPath": "/run/xiaomi-aliyundrive-sync/http.sock",
            "sessionHeader": "X-Aliyundrivesync-Session",
            "sessionCookie": "xiaomi_aliyundrivesync_session",
            "projectionKey": "xmhubaliyundrivesync",
            "projectionId": 11108,
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/aliyundrivesync/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-aliyundrive-sync.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "aliyundrivesync.log"},
    },
    "nvr": {
        "service": "xiaomi-nvr.service",
        "releaseRoot": "/data/plugin/nvr",
        "bridge": {
            "socketPath": "/run/xiaomi-nvr/http.sock",
            "sessionHeader": "X-Nvr-Session",
            "sessionCookie": "xiaomi_nvr_session",
            "projectionKey": "xmhubnvr",
            "projectionId": 11109,
            "routeMaxBodyBytes": {"/api/snapshots/prepare-download": 8 * 1024 * 1024},
            "routeTimeouts": {"/api/recordings/prepare-download": 1815},
            "extraQueryKeys": [
                "limit", "cursor", "hour", "minute", "page", "pageSize", "at", "filename",
            ],
            "injectEntryHeaders": {
                "entry": "X-Xiaomi-Nvr-Entry",
                "prefix": "X-Xiaomi-Nvr-Prefix",
            },
            "partitionedSecureCookies": True,
        },
        "lanRouting": {
            "mediaRelay": {
                "pathPrefix": "/media/",
                "queryKeys": [
                    "quality", "audio", "audio_only", "mode", "download",
                    "recordingId", "date", "from", "to",
                ],
                "revokeNativeMediaOnLogout": True,
                "allowHeadUnderPrefix": True,
            },
        },
        "lifecycle": {
            "bootRestoreBefore": True,
            "cleanTargets": {
                "config": ["/data/backup/plugins/nvr/state"],
                "all": [],
            },
            "uninstallStateSuffixes": [".media-epoch"],
            "projectionEpochKey": "nvrProjectionEpoch",
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xiaomi-nvr.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "nvr.log"},
    },
    "songloft": {
        "service": "xmhub-songloft.service",
        "releaseRoot": "/data/plugin/songloft",
        "bridge": {
            "socketPath": "/run/xmhub-songloft/http.sock",
            "projectionKey": "xmhubapp11006",
            "projectionId": 11006,
        },
        "lifecycle": {
            "bootRestoreBefore": False,
            "cleanTargets": {
                "config": ["/data/backup/plugins/songloft/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xmhub-songloft.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "songloft.log"},
    },
    "micloudbackup": {
        "service": "xmhub-micloudbackup.service",
        "releaseRoot": "/data/plugin/micloudbackup",
        "bridge": {
            "socketPath": "/run/xmhub-micloudbackup/http.sock",
            "projectionKey": "xmhubapp11007",
            "projectionId": 11007,
        },
        "lifecycle": {
            "bootRestoreBefore": False,
            "cleanTargets": {
                "config": ["/data/backup/plugins/micloudbackup/state"],
                "all": [],
            },
            "watermarkResetScope": "config",
        },
        "diagnostics": {"unit": "xmhub-micloudbackup.service", "persistentLog": True},
        "logging": {"persistent": True, "filename": "micloudbackup.log"},
    },
}

LEGACY_FIRST_PARTY_BRIDGE_IDS: frozenset[str] = frozenset(
    pid for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if entry.get("bridge", {}).get("sessionHeader")
)
RESERVED_FIRST_PARTY_PROJECTION_IDS: dict[str, int] = {
    pid: int(entry["bridge"]["projectionId"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if pid in LEGACY_FIRST_PARTY_BRIDGE_IDS
}
RESERVED_FIRST_PARTY_PROJECTION_KEYS: dict[str, str] = {
    pid: str(entry["bridge"]["projectionKey"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if pid in LEGACY_FIRST_PARTY_BRIDGE_IDS
}
RESERVED_FIRST_PARTY_SOCKETS: frozenset[str] = frozenset(
    str(entry["bridge"]["socketPath"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if pid in LEGACY_FIRST_PARTY_BRIDGE_IDS
)
RESERVED_FIRST_PARTY_UNITS: frozenset[str] = frozenset(
    str(entry["service"])
    for pid, entry in LEGACY_V16_MANIFEST_FALLBACKS.items()
    if pid in LEGACY_FIRST_PARTY_BRIDGE_IDS
) | frozenset({
    "xiaomi-plugin-hub.service",
    "xiaomi-plugin-hub-restore.service",
    "xiaomi-plugin-hub-update.service",
    "nginx.service",
    "docker.service",
    "crond.service",
})

HUB_RESERVED_PORTS: frozenset[int] = frozenset({18119, 18443})
WEB_APP_ID_MIN = 12001
WEB_APP_ID_MAX = 12999
HUB_SELF_APP_ID = 11002
HUB_RESERVED_PLUGIN_IDS: frozenset[str] = frozenset({
    "pluginhub",
    "plugin-hub",
    "communitystore",
    "www",
})
HUB_RESERVED_RELEASE_ROOTS: frozenset[str] = frozenset({
    "/data/plugin/plugin-hub",
    "/data/plugin/www",
})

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


def _validate_subpath(value: Any, *, context: str) -> str:
    if not isinstance(value, str) or not ROUTE_SUBPATH_RE.fullmatch(value):
        raise SignatureError(f"Invalid {context} path: {value!r}")
    parts = value.split("/")
    if any(part in (".", "..") for part in parts) or "//" in value:
        raise SignatureError(f"Unsafe {context} path: {value!r}")
    return value


def _validate_clean_target_path(value: Any, *, plugin_id: str, release_root: str) -> str:
    if not isinstance(value, str) or not value.startswith("/") or value.endswith("/"):
        raise SignatureError(f"Invalid lifecycle clean target path: {value!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value) or "\\" in value:
        raise SignatureError(f"Unsafe lifecycle clean target path: {value!r}")
    parts = PurePosixPath(value).parts
    if any(part in (".", "..") for part in parts) or "//" in value:
        raise SignatureError(f"Path traversal in lifecycle clean target: {value!r}")
    allowed_prefixes = (
        f"/data/backup/plugins/{plugin_id}/",
        f"{release_root}/",
    )
    if not any(value.startswith(prefix) and len(value) > len(prefix) for prefix in allowed_prefixes):
        raise SignatureError(
            f"Lifecycle clean target {value!r} escapes plugin namespace for {plugin_id!r}"
        )
    return value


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


def _validate_reserved_resources(data: Mapping[str, Any], *, is_extension: bool) -> None:
    plugin_id = data["id"]
    numeric_id = data["pluginId"]
    port = data["port"]
    release_root = data["paths"]["releaseRoot"]
    if plugin_id in HUB_RESERVED_PLUGIN_IDS:
        raise ManifestResourceConflictError(
            f"Plugin id {plugin_id!r} is reserved by Hub; choose an unreserved plugin id."
        )
    if port in HUB_RESERVED_PORTS:
        reserved_ports = ", ".join(str(p) for p in sorted(HUB_RESERVED_PORTS))
        raise ManifestResourceConflictError(
            f"Port {port} is reserved by Hub ({reserved_ports}); choose an unreserved port."
        )
    if release_root in HUB_RESERVED_RELEASE_ROOTS:
        raise ManifestResourceConflictError(
            f"paths.releaseRoot {release_root!r} is reserved by Hub; choose an unreserved path."
        )
    if data.get("entry") == {"type": "unix-http"} and WEB_APP_ID_MIN <= numeric_id <= WEB_APP_ID_MAX:
        raise ManifestResourceConflictError(
            f"pluginId {numeric_id} is reserved for custom web app cards "
            f"({WEB_APP_ID_MIN}-{WEB_APP_ID_MAX}); choose an unreserved pluginId."
        )
    if is_extension:
        if plugin_id in RESERVED_FIRST_PARTY_PROJECTION_IDS:
            raise ManifestResourceConflictError(
                f"Plugin id {plugin_id!r} is reserved for a built-in first-party plugin; "
                "choose an unreserved plugin id."
            )
        if numeric_id == HUB_SELF_APP_ID:
            raise ManifestResourceConflictError(
                f"pluginId {numeric_id} is reserved by Hub ({HUB_SELF_APP_ID}); "
                "choose an unreserved pluginId."
            )
        if numeric_id in RESERVED_FIRST_PARTY_PROJECTION_IDS.values():
            proj_ids = sorted(RESERVED_FIRST_PARTY_PROJECTION_IDS.values())
            raise ManifestResourceConflictError(
                f"pluginId {numeric_id} is reserved for built-in first-party projections "
                f"({proj_ids[0]}-{proj_ids[-1]}); choose an unreserved pluginId."
            )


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

    if for_install:
        _validate_reserved_resources(data, is_extension=is_extension)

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
