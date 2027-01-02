"""Schema constants, legacy v1.6 fallbacks, mirror URL, semver, and path validators."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from .signing import SignatureError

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
