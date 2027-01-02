#!/bin/sh
set -eu

for _p in /usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin; do
  case ":${PATH:-}:" in
    *":$_p:"*) ;;
    *) PATH="${PATH:+$PATH:}$_p" ;;
  esac
done
export PATH

PYTHON_BIN=""
if [ -x /usr/bin/python3 ]; then
  PYTHON_BIN=/usr/bin/python3
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN=$(command -v python3)
else
  printf '错误：未找到 python3。小米 NAS 需要 Python 3.10 或更高版本才能安装社区插件市场。\n' >&2
  exit 127
fi

exec 3<&0
export XMHUB_INSTALLER_STDIN_FD=3
exec "$PYTHON_BIN" -I -B -X utf8 - "$@" <<'__XMHUB_INSTALL_PY__'
# --- XMHUB_INSTALLER_PY_BEGIN ---
"""Stage 1 verified online bootstrapper for Xiaomi NAS Plugin Hub."""

from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import http.client
import importlib.util
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Callable, Sequence
import urllib.error
from urllib.parse import urlsplit
import urllib.request


PROJECT_SLUG = "zhao0349/xiaomi-nas-plugin-hub"
GITHUB_REPOSITORY_URL = f"https://github.com/{PROJECT_SLUG}"
CNB_REPOSITORY_URL = f"https://cnb.cool/{PROJECT_SLUG}"
GITHUB_RAW_CATALOG = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/catalog"
CNB_RAW_CATALOG = f"{CNB_REPOSITORY_URL}/-/git/raw/catalog"
GITHUB_RAW_STABLE = f"https://raw.githubusercontent.com/{PROJECT_SLUG}/hub-stable"
CNB_RAW_STABLE = f"{CNB_REPOSITORY_URL}/-/git/raw/hub-stable"

OFFICIAL_PUBLIC_KEY_PEM = (
    "-----BEGIN PUBLIC KEY-----\n"
    "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEFI96abDzHbJmZA0I2dz2e6Tz+hPg\n"
    "7Jb31h1RmEQF/MjtOq2fT+X8LMndPBefIXuaFi7S8RDyvA/Nap88y3aGMg==\n"
    "-----END PUBLIC KEY-----\n"
)
OFFICIAL_PUBLIC_KEY_SHA256 = "b75e02cedf6244df4b18a9fe4f40fbb5f3c36f19c8b6150b687f47f8f9eb232a"

DEFAULT_GITHUB_MIRRORS: tuple[str, ...] = (
    "https://ghfast.top",
    "https://gh-proxy.org",
    "https://hk.gh-proxy.org",
)
MAX_GITHUB_MIRRORS = 3
GITHUB_ALLOWED_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "raw.githubusercontent.com",
    "codeload.github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
})

ARCHIVE_NAME = "xmhub-bootstrap.tar.gz"
SIGNATURE_NAME = ARCHIVE_NAME + ".sig"
MANIFEST_NAME = "hub-release.json"
MANIFEST_SIG_NAME = MANIFEST_NAME + ".sig"
HUB_BASE_POSIX = "/data/plugin/plugin-hub"

MAX_METADATA_BYTES = 1024 * 1024
MAX_SIGNATURE_BYTES = 16 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_EXTRACT_FILES = 10000
MAX_EXTRACT_BYTES = 1024 * 1024 * 1024
STREAM_CHUNK_BYTES = 256 * 1024

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_RE = re.compile(r"^[a-z0-9.-]+$")
LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".lan", ".home", ".localdomain")
STABLE_FIELDS = frozenset({"schemaVersion", "version", "releaseTag", "assetName", "assetSize", "sha256"})
STABLE_OPTIONAL = frozenset({"autoUpdate", "suppressUpdate"})


class InstallerError(RuntimeError):
    """Structured fail-closed installer error."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


def log_info(message: str) -> None:
    print(message, flush=True)


def log_warn(message: str) -> None:
    print(f"提示：{message}", file=sys.stderr, flush=True)


def parse_version(value: str) -> tuple[int, int, int]:
    cleaned = value.strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:]
    number = r"(0|[1-9][0-9]*)"
    match = re.fullmatch(rf"{number}\.{number}\.{number}", cleaned)
    if match is None:
        raise ValueError(f"版本号格式无效：{value!r}（需要 x.y.z 格式）")
    return int(match[1]), int(match[2]), int(match[3])


def normalize_sha256_arg(value: str) -> str:
    cleaned = value.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned.split(":", 1)[1].strip()
    if not SHA256_RE.fullmatch(cleaned):
        raise InstallerError("INVALID_FINGERPRINT", "--public-key-sha256 必须为 64 位十六进制 SHA-256 摘要。")
    return cleaned


def find_openssl() -> str:
    for candidate in (
        Path("/usr/bin/openssl"),
        Path("/usr/local/bin/openssl"),
        Path("/bin/openssl"),
        Path("/usr/sbin/openssl"),
    ):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("openssl")
    if found:
        return found
    for candidate in (
        Path(r"C:\Program Files\Git\usr\bin\openssl.exe"),
        Path(r"C:\Program Files\OpenSSL-Win64\bin\openssl.exe"),
    ):
        if candidate.is_file():
            return str(candidate)
    raise InstallerError("OPENSSL_MISSING", "未找到 openssl 命令，请先确认系统环境完整。")


def sha256_digest(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def public_key_der_sha256(public_key: Path) -> str:
    if public_key.is_symlink() or not public_key.is_file():
        raise InstallerError("INVALID_PUBLIC_KEY", f"公钥不是常规文件：{public_key}")
    openssl = find_openssl()
    res = subprocess.run(
        [openssl, "pkey", "-pubin", "-in", str(public_key), "-outform", "DER"],
        capture_output=True,
        check=False,
    )
    if res.returncode != 0 or not res.stdout:
        detail = (res.stderr or res.stdout or b"invalid public key").decode("utf-8", errors="replace").strip()
        raise InstallerError("INVALID_PUBLIC_KEY", f"无法解析公钥 {public_key.name}：{detail}")
    return hashlib.sha256(res.stdout).hexdigest()


def verify_detached(payload: Path, signature: Path, public_key: Path) -> None:
    if (
        payload.is_symlink()
        or signature.is_symlink()
        or public_key.is_symlink()
        or not payload.is_file()
        or not signature.is_file()
        or not public_key.is_file()
    ):
        raise InstallerError("SIGNATURE_VERIFICATION_FAILED", "缺少待验签文件、签名或公钥。")
    openssl = find_openssl()
    res = subprocess.run(
        [
            openssl,
            "dgst",
            "-sha256",
            "-verify",
            str(public_key),
            "-signature",
            str(signature),
            str(payload),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "signature mismatch").strip()
        raise InstallerError("SIGNATURE_VERIFICATION_FAILED", f"签名验证失败：{detail}")


def _validate_root(root: Path) -> tuple[Path, bool]:
    if root.is_symlink():
        raise InstallerError("UNSAFE_SYMLINK", f"目标根目录不能为符号链接：{root}")
    if root.exists() and not root.is_dir():
        raise InstallerError("INVALID_ROOT", f"目标根目录不是目录：{root}")
    resolved = root.resolve()
    return resolved, resolved != Path("/").resolve()


def _safe_target(resolved_root: Path, abs_posix: str) -> Path:
    if not abs_posix.startswith("/"):
        raise InstallerError("INVALID_PATH", f"路径必须为绝对路径：{abs_posix!r}")
    parts = [p for p in abs_posix.lstrip("/").split("/") if p]
    if any(p in (".", "..") for p in parts):
        raise InstallerError("INVALID_PATH", f"路径包含非法跳转段：{abs_posix!r}")
    cur = resolved_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise InstallerError("UNSAFE_SYMLINK", f"受管路径上存在符号链接：{cur}")
    try:
        cur.resolve(strict=False).relative_to(resolved_root)
    except ValueError as exc:
        raise InstallerError("PATH_ESCAPE", f"路径越界：{abs_posix}") from exc
    return cur


def _safe_hub_current_target(resolved_root: Path) -> Path:
    hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
    cur_dir = hub_base / "current"
    if cur_dir.is_symlink():
        releases_dir = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/releases")
        try:
            target = cur_dir.resolve(strict=True)
            target.relative_to(releases_dir)
        except (OSError, ValueError) as exc:
            raise InstallerError("UNSAFE_SYMLINK", f"检测到不安全的 current 符号链接：{cur_dir}") from exc
    return cur_dir


def is_allowed_cnb_host(hostname: str) -> bool:
    host = (hostname or "").lower().rstrip(".")
    return bool(host) and not host.startswith(".") and (
        host == "cnb.cool" or host.endswith(".cnb.cool") or host.endswith(".myqcloud.com")
    )


def _validate_public_hostname(hostname: str) -> str:
    host = (hostname or "").lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if (
        not host or "." not in host or host.startswith(".") or host.endswith(".") or ".." in host
        or not HOST_RE.fullmatch(host) or is_ip or host == "localhost" or host.endswith(LOCAL_HOST_SUFFIXES)
    ):
        raise ValueError(f"Invalid public mirror host: {hostname!r}")
    return host


def normalize_github_mirror_prefix(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("GitHub mirror prefix must be a string")
    raw = value.strip()
    if not raw or len(raw) > 256:
        raise ValueError("GitHub mirror prefix must be 1..256 characters")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https" or not host or parsed.netloc.lower() != host
        or parsed.username is not None or parsed.password is not None or parsed.port is not None
        or parsed.query or parsed.fragment
    ):
        raise ValueError(f"Unsupported GitHub mirror prefix: {value!r}")
    host = _validate_public_hostname(host)
    if host in GITHUB_ALLOWED_HOSTS or is_allowed_cnb_host(host):
        raise ValueError(f"GitHub mirror prefix must point to a proxy host: {value!r}")
    if any(part in (".", "..") for part in parsed.path.split("/")):
        raise ValueError(f"Invalid path in GitHub mirror prefix: {value!r}")
    return f"https://{host}{parsed.path.rstrip('/')}"


def validate_github_mirrors(values: Any, *, max_count: int = MAX_GITHUB_MIRRORS) -> list[str]:
    if not isinstance(values, (list, tuple)) or len(values) > max_count:
        raise ValueError(f"githubMirrors must be a list of at most {max_count} entries")
    normalized: list[str] = []
    for item in values:
        prefix = normalize_github_mirror_prefix(item)
        if prefix not in normalized:
            normalized.append(prefix)
    return normalized


def apply_github_mirror_prefix(prefix: str, github_url: str) -> str:
    norm = normalize_github_mirror_prefix(prefix)
    if not github_url.startswith(("https://github.com/", "https://raw.githubusercontent.com/")):
        raise ValueError(f"Only GitHub URLs may be prefixed: {github_url!r}")
    return f"{norm}/{github_url}"


def mirror_proxy_label(prefix: str) -> str:
    host = (urlsplit(prefix).hostname or prefix).lower()
    return f"加速源 ({host})"


def url_matches_proxy_prefix(url: str, prefixes: Sequence[str]) -> bool:
    for item in prefixes:
        try:
            norm = normalize_github_mirror_prefix(item)
        except ValueError:
            continue
        if url.startswith(f"{norm}/https://github.com/") or url.startswith(f"{norm}/https://raw.githubusercontent.com/"):
            return True
    return False


def cnb_release_asset_url(tag: str, asset_name: str) -> str:
    return f"{CNB_REPOSITORY_URL}/-/releases/download/{tag}/{asset_name}"


def github_release_asset_url(tag: str, asset_name: str) -> str:
    return f"{GITHUB_REPOSITORY_URL}/releases/download/{tag}/{asset_name}"


def _resolve_public_addresses(hostname: str, port: int = 443) -> list[tuple[Any, ...]]:
    try:
        host = _validate_public_hostname(hostname)
    except ValueError as exc:
        raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "下载加速源地址无效或不允许使用内网地址。") from exc
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "无法解析下载加速源的公网地址。")
    for info in addresses:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "下载加速源禁止解析或跳转到内网地址。")
    return addresses


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int | None = None, *, timeout: float = 15.0, context: ssl.SSLContext | None = None, **kwargs: Any) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context, **kwargs)

    def connect(self) -> None:
        hostname = _validate_public_hostname(self.host)
        addrs = _resolve_public_addresses(hostname, self.port or 443)
        last_err: OSError | None = None
        for family, socktype, proto, _, sockaddr in addrs:
            raw_sock: socket.socket | None = None
            try:
                raw_sock = socket.socket(family, socktype, proto)
                raw_sock.settimeout(self.timeout)
                raw_sock.connect(sockaddr)
                if self._tunnel_host:
                    self.sock = raw_sock
                    self._tunnel()
                    server_hostname = self._tunnel_host
                else:
                    server_hostname = hostname
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=server_hostname)
                return
            except OSError as exc:
                last_err = exc
                if raw_sock is not None:
                    with suppress(OSError):
                        raw_sock.close()
        raise last_err or OSError(f"无法连接到 {hostname}")


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_proxy_prefixes: Sequence[str] = ()) -> None:
        super().__init__()
        self._allowed_proxy_prefixes = tuple(allowed_proxy_prefixes)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_url = req.full_url
        old_parts = urlsplit(old_url)
        new_parts = urlsplit(newurl)
        if new_parts.scheme != "https" or not new_parts.hostname or new_parts.username or new_parts.password:
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", f"已拦截不安全的下载重定向：{newurl}")
        old_host = (old_parts.hostname or "").lower().rstrip(".")
        new_host = new_parts.hostname.lower().rstrip(".")
        _validate_public_hostname(new_host)
        allowed = False
        if old_host in GITHUB_ALLOWED_HOSTS:
            allowed = new_host in GITHUB_ALLOWED_HOSTS
        elif is_allowed_cnb_host(old_host):
            allowed = is_allowed_cnb_host(new_host) or new_host == "cnb.cool" or new_host.endswith(".myqcloud.com") or new_host.endswith(".cos.ap-guangzhou.myqcloud.com")
        elif url_matches_proxy_prefix(old_url, self._allowed_proxy_prefixes):
            allowed = new_host in GITHUB_ALLOWED_HOSTS or new_host == old_host or url_matches_proxy_prefix(newurl, self._allowed_proxy_prefixes)
        if not allowed:
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", f"已拦截跨域名异常下载重定向：{old_host} -> {new_host}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_release_url(url: str, *, timeout: float = 15.0, allowed_proxy_prefixes: Sequence[str] = ()) -> Any:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise InstallerError("INVALID_DOWNLOAD_URL", f"仅允许 HTTPS 下载地址：{url}")
    host = parts.hostname.lower().rstrip(".")
    _validate_public_hostname(host)
    if not (host in GITHUB_ALLOWED_HOSTS or is_allowed_cnb_host(host) or url_matches_proxy_prefix(url, allowed_proxy_prefixes)):
        raise InstallerError("DISALLOWED_DOWNLOAD_HOST", f"不允许的下载主机：{host}")
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PublicHTTPSHandler(context=ctx),
        _ReleaseRedirectHandler(allowed_proxy_prefixes),
    )
    req = urllib.request.Request(url, headers={"User-Agent": "xiaomi-nas-plugin-hub-installer/1"})
    return opener.open(req, timeout=timeout)


def parse_stable_release(payload: bytes) -> dict[str, Any]:
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Duplicate Hub stable release field")
        return fields

    release = json.loads(payload.decode("utf-8"), object_pairs_hook=unique_fields)
    if (
        not isinstance(release, dict)
        or not (STABLE_FIELDS <= release.keys() <= (STABLE_FIELDS | STABLE_OPTIONAL))
        or type(release["schemaVersion"]) is not int
        or release["schemaVersion"] != 1
    ):
        raise ValueError("Invalid Hub stable release schema")
    for key in STABLE_OPTIONAL:
        if key in release and type(release[key]) is not bool:
            raise ValueError(f"Invalid Hub stable release {key}")
    version = release["version"]
    if not isinstance(version, str):
        raise ValueError("Invalid Hub stable version")
    parse_version(version)
    if release["releaseTag"] != "v" + version or release["assetName"] != ARCHIVE_NAME:
        raise ValueError("Hub stable release tag or archive name mismatch")
    if type(release["assetSize"]) is not int or not 0 < release["assetSize"] <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invalid Hub stable archive size")
    if not isinstance(release["sha256"], str) or not SHA256_RE.fullmatch(release["sha256"]):
        raise ValueError("Invalid Hub stable archive SHA-256")
    return release


def _download_bounded(
    url: str,
    destination: Path,
    limit: int,
    *,
    opener: Callable[..., Any],
    allowed_proxy_prefixes: Sequence[str] = (),
    timeout: float = 15.0,
) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    destination.unlink(missing_ok=True)
    with opener(url, timeout=timeout, allowed_proxy_prefixes=allowed_proxy_prefixes) as source:
        status = getattr(source, "status", None)
        if isinstance(status, int) and status != 200:
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", getattr(source, "headers", None), None)
        with destination.open("xb") as output:
            while True:
                chunk = source.read(64 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise InstallerError("ASSET_TOO_LARGE", f"下载文件超过大小限制：{url}")
                output.write(chunk)
                digest.update(chunk)
    return size, digest.hexdigest()


def race_verified_metadata(
    candidates: Sequence[tuple[str, Any]],
    fetcher: Callable[[str, Any], Any],
    *,
    freshness_key: Callable[[Any], Any],
    grace_sec: float = 2.0,
    overall_timeout: float = 18.0,
) -> tuple[str | None, Any | None, dict[str, BaseException]]:
    del grace_sec, overall_timeout
    best_label: str | None = None
    best_value: Any | None = None
    best_key: Any | None = None
    errors: dict[str, BaseException] = {}
    for label, arg in candidates:
        try:
            value = fetcher(label, arg)
            key = freshness_key(value)
            if best_value is None or key > best_key:
                best_label, best_value, best_key = label, value, key
                break
        except Exception as exc:  # noqa: BLE001
            errors[label] = exc
            log_warn(f"从 {label} 获取元数据失败：{exc}")
    return best_label, best_value, errors


def _select_download_error(errors: Sequence[BaseException]) -> BaseException:
    for exc in errors:
        if isinstance(exc, InstallerError) and exc.code in (
            "SIGNATURE_VERIFICATION_FAILED",
            "ARCHIVE_MISMATCH",
            "DOWNLOAD_REDIRECT_DENIED",
        ):
            return exc
    return errors[-1]


def download_with_auto_source(
    candidates: Sequence[tuple[str, str]],
    destination: Path,
    *,
    expected_size: int | None,
    opener: Callable[..., Any],
    allowed_proxy_prefixes: Sequence[str] = (),
    verify_file: Callable[[Path, str, str], None],
    connect_timeout: float = 15.0,
) -> tuple[str, str, int, str]:
    if not candidates:
        raise InstallerError("NO_DOWNLOAD_SOURCE", "未配置可用的下载源。")
    errors: list[BaseException] = []
    for label, url in candidates:
        hasher = hashlib.sha256()
        downloaded = 0
        try:
            with opener(url, timeout=connect_timeout, allowed_proxy_prefixes=allowed_proxy_prefixes) as resp:
                with destination.open("wb") as out:
                    while True:
                        chunk = resp.read(STREAM_CHUNK_BYTES)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > MAX_ARCHIVE_BYTES:
                            raise ValueError(f"安装包超过允许上限（{MAX_ARCHIVE_BYTES} 字节）")
                        if expected_size is not None and downloaded > expected_size:
                            raise ValueError(f"安装包长度超过声明大小（期望 {expected_size} 字节）")
                        out.write(chunk)
                        hasher.update(chunk)
            if downloaded <= 0 or (expected_size is not None and downloaded != expected_size):
                raise ValueError(f"安装包长度不符（期望 {expected_size} 字节，实际 {downloaded} 字节）")
            digest = hasher.hexdigest()
            verify_file(destination, label, url)
            return label, url, downloaded, digest
        except Exception as exc:  # noqa: BLE001
            destination.unlink(missing_ok=True)
            errors.append(exc)
            log_warn(f"{label} 下载失败，尝试下一个可用源：{exc}")
    raise _select_download_error(errors)


def fetch_official_github_mirrors(
    official_pub_key: Path,
    *,
    channel: str,
    opener: Callable[..., Any] = open_release_url,
) -> list[str]:
    if channel in ("cnb", "github"):
        return []
    candidates = [("CNB", CNB_RAW_CATALOG), ("GitHub", GITHUB_RAW_CATALOG)]

    def fetch_cat(_label: str, base: str) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="xmhub-cat-") as tmp:
            cat_file, sig_file = Path(tmp) / "catalog.json", Path(tmp) / "catalog.json.sig"
            _download_bounded(f"{base}/catalog.json", cat_file, MAX_METADATA_BYTES, opener=opener, timeout=10.0)
            _download_bounded(f"{base}/catalog.json.sig", sig_file, MAX_SIGNATURE_BYTES, opener=opener, timeout=10.0)
            verify_detached(cat_file, sig_file, official_pub_key)
            doc = json.loads(cat_file.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                raise ValueError("catalog.json must be a JSON object")
            return validate_github_mirrors(doc.get("githubMirrors", list(DEFAULT_GITHUB_MIRRORS)))

    _, mirrors, _ = race_verified_metadata(candidates, fetch_cat, freshness_key=lambda m: (len(m),))
    return list(mirrors) if mirrors is not None else list(DEFAULT_GITHUB_MIRRORS)


def _channel_repos(channel: str, mirrors: Sequence[str]) -> list[tuple[str, str]]:
    if channel == "cnb":
        return [("CNB", CNB_REPOSITORY_URL)]
    if channel == "github":
        return [("GitHub", GITHUB_REPOSITORY_URL)]
    return [
        ("CNB", CNB_REPOSITORY_URL),
        *((mirror_proxy_label(prefix), prefix) for prefix in mirrors),
        ("GitHub", GITHUB_REPOSITORY_URL),
    ]


def _raw_stable_base(repo: str) -> str:
    if repo == CNB_REPOSITORY_URL:
        return CNB_RAW_STABLE
    if repo == GITHUB_REPOSITORY_URL:
        return GITHUB_RAW_STABLE
    return apply_github_mirror_prefix(repo, GITHUB_RAW_STABLE)


def _release_asset_url(repo: str, tag: str, asset_name: str) -> str:
    if repo == CNB_REPOSITORY_URL:
        return cnb_release_asset_url(tag, asset_name)
    if repo == GITHUB_REPOSITORY_URL:
        return github_release_asset_url(tag, asset_name)
    return apply_github_mirror_prefix(repo, github_release_asset_url(tag, asset_name))


def _fetch_signed_manifest(
    manifest_url: str,
    sig_url: str,
    official_pub_key: Path,
    *,
    mirrors: Sequence[str],
    opener: Callable[..., Any],
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="xmhub-meta-") as tmp:
        manifest = Path(tmp) / MANIFEST_NAME
        signature = Path(tmp) / MANIFEST_SIG_NAME
        _download_bounded(manifest_url, manifest, 16 * 1024, opener=opener, allowed_proxy_prefixes=mirrors, timeout=10.0)
        _download_bounded(sig_url, signature, MAX_SIGNATURE_BYTES, opener=opener, allowed_proxy_prefixes=mirrors, timeout=10.0)
        verify_detached(manifest, signature, official_pub_key)
        return parse_stable_release(manifest.read_bytes())


def resolve_target_release(
    official_pub_key: Path,
    *,
    requested_version: str | None,
    channel: str,
    mirrors: Sequence[str],
    opener: Callable[..., Any] = open_release_url,
) -> dict[str, Any]:
    repos = _channel_repos(channel, mirrors)
    if requested_version is None:
        raw_candidates = [(label, _raw_stable_base(repo)) for label, repo in repos]
        winner_label, manifest, errors = race_verified_metadata(
            raw_candidates,
            lambda _lbl, base: _fetch_signed_manifest(
                f"{base}/{MANIFEST_NAME}", f"{base}/{MANIFEST_SIG_NAME}",
                official_pub_key, mirrors=mirrors, opener=opener,
            ),
            freshness_key=lambda m: (
                parse_version(m["version"]),
                1 if m.get("suppressUpdate") is True else 0,
                0 if m.get("autoUpdate", True) is True else 1,
            ),
        )
        if manifest is None or winner_label is None:
            sig_err = next((e for e in errors.values() if isinstance(e, InstallerError) and e.code == "SIGNATURE_VERIFICATION_FAILED"), None)
            if sig_err is not None:
                raise sig_err
            raise InstallerError("STABLE_RELEASE_UNAVAILABLE", "无法从 CNB、GitHub 加速源或 GitHub 获取并验证 Hub 稳定版清单，请检查网络连接或稍后重试。")
        if manifest.get("suppressUpdate") is True:
            raise InstallerError("RELEASE_SUPPRESSED", f"当前稳定版 Hub v{manifest['version']} 已暂停在线推送，请查看项目 Releases 说明或稍后重试。")
        return {
            "version": manifest["version"],
            "releaseTag": manifest["releaseTag"],
            "assetSize": manifest["assetSize"],
            "sha256": manifest["sha256"],
            "preferredLabel": winner_label,
        }

    parsed = parse_version(requested_version)
    norm_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    tag = f"v{norm_ver}"

    def fetch_tag(_lbl: str, repo: str) -> dict[str, Any]:
        parsed_manifest = _fetch_signed_manifest(
            _release_asset_url(repo, tag, MANIFEST_NAME),
            _release_asset_url(repo, tag, MANIFEST_SIG_NAME),
            official_pub_key, mirrors=mirrors, opener=opener,
        )
        if parsed_manifest["version"] != norm_ver:
            raise InstallerError("VERSION_MISMATCH", "指定版本的发行清单版本号不匹配。")
        return parsed_manifest

    winner_label, manifest, _ = race_verified_metadata(
        list(repos), fetch_tag, freshness_key=lambda m: (parse_version(m["version"]),),
    )
    if manifest is not None:
        if manifest.get("suppressUpdate") is True:
            log_warn(f"Hub v{norm_ver} 在发行清单中标记为暂停在线推送，由于你显式指定了 --version，将继续按官方签名校验安装。")
        return {
            "version": norm_ver,
            "releaseTag": tag,
            "assetSize": manifest["assetSize"],
            "sha256": manifest["sha256"],
            "preferredLabel": winner_label,
        }
    return {"version": norm_ver, "releaseTag": tag, "assetSize": None, "sha256": None, "preferredLabel": None}


def download_and_verify_bootstrap(
    release: dict[str, Any],
    official_pub_key: Path,
    work_dir: Path,
    *,
    channel: str,
    mirrors: Sequence[str],
    opener: Callable[..., Any] = open_release_url,
) -> Path:
    repos = _channel_repos(channel, mirrors)
    preferred = release.get("preferredLabel")
    if preferred:
        repos = [r for r in repos if r[0] == preferred] + [r for r in repos if r[0] != preferred]

    tag, expected_size, expected_sha256 = release["releaseTag"], release.get("assetSize"), release.get("sha256")
    archive_candidates = [(label, _release_asset_url(repo, tag, ARCHIVE_NAME)) for label, repo in repos]
    sig_by_archive = {_release_asset_url(repo, tag, ARCHIVE_NAME): _release_asset_url(repo, tag, SIGNATURE_NAME) for _, repo in repos}
    all_sig_urls = [_release_asset_url(repo, tag, SIGNATURE_NAME) for _, repo in repos]
    archive_path, sig_path = work_dir / ARCHIVE_NAME, work_dir / SIGNATURE_NAME

    def verify_archive(downloaded_path: Path, _label: str, archive_url: str) -> None:
        if expected_size is not None and downloaded_path.stat().st_size != expected_size:
            raise InstallerError("ARCHIVE_MISMATCH", "下载的安装包大小与已验签清单不符。")
        if expected_sha256 is not None and sha256_digest(downloaded_path) != expected_sha256:
            raise InstallerError("ARCHIVE_MISMATCH", "下载的安装包 SHA-256 摘要与已验签清单不符。")
        primary_sig = sig_by_archive[archive_url]
        last_sig_err: InstallerError | None = None
        last_net_err: Exception | None = None
        for sig_url in [primary_sig, *(c for c in all_sig_urls if c != primary_sig)]:
            sig_path.unlink(missing_ok=True)
            try:
                _download_bounded(sig_url, sig_path, MAX_SIGNATURE_BYTES, opener=opener, allowed_proxy_prefixes=mirrors, timeout=15.0)
                verify_detached(downloaded_path, sig_path, official_pub_key)
                return
            except InstallerError as exc:
                if exc.code == "SIGNATURE_VERIFICATION_FAILED":
                    last_sig_err = exc
                else:
                    last_net_err = exc
            except (OSError, http.client.HTTPException) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                last_net_err = exc
        if last_sig_err is not None:
            raise last_sig_err
        if last_net_err is not None:
            raise last_net_err
        raise InstallerError("SIGNATURE_VERIFICATION_FAILED", "无法下载或校验安装包签名。")

    download_with_auto_source(
        archive_candidates, archive_path, expected_size=expected_size,
        opener=opener, allowed_proxy_prefixes=mirrors, verify_file=verify_archive,
    )
    log_info("安装包 SHA-256 与官方 ECDSA 签名校验通过。")
    return archive_path


def _validate_archive_member_path(member_name: str) -> PurePosixPath | None:
    if member_name in ("", ".", "./"):
        return None
    if "\\" in member_name or any(ord(ch) < 32 or ord(ch) == 127 for ch in member_name):
        raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包包含非法路径：{member_name!r}")
    trimmed = member_name[2:] if member_name.startswith("./") else member_name
    trimmed = trimmed.rstrip("/")
    if not trimmed:
        return None
    rel = PurePosixPath(trimmed)
    if rel.is_absolute() or not rel.parts or any(p in ("", ".", "..") for p in rel.parts):
        raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包包含危险路径：{member_name!r}")
    first = rel.parts[0]
    if len(first) >= 2 and first[0].isalpha() and first[1] == ":":
        raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包包含非法路径前缀：{member_name!r}")
    return rel


def safe_extract_bootstrap(archive_path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    file_count = 0
    total_bytes = 0

    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive:
                file_count += 1
                if file_count > MAX_EXTRACT_FILES:
                    raise InstallerError("UNSAFE_ARCHIVE_LIMIT", "安装包包含过多文件，已拒绝解压。")
                if not (member.isfile() or member.isdir()):
                    raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包包含不允许的特殊条目：{member.name!r}")
                rel = _validate_archive_member_path(member.name)
                if rel is None:
                    continue
                target = resolved_dest.joinpath(*rel.parts)
                try:
                    target.resolve(strict=False).relative_to(resolved_dest)
                except ValueError as exc:
                    raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包路径存在越界：{member.name!r}") from exc
                parent = resolved_dest
                for part in rel.parts[:-1]:
                    parent = parent / part
                    if parent.is_symlink():
                        raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"目标父目录存在符号链接：{parent}")
                    parent.mkdir(exist_ok=True)
                if target.is_symlink():
                    raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"目标路径存在符号链接：{target}")
                if member.isdir():
                    target.mkdir(exist_ok=True)
                    continue
                if member.size < 0 or total_bytes + member.size > MAX_EXTRACT_BYTES:
                    raise InstallerError("UNSAFE_ARCHIVE_LIMIT", "安装包解压后体积超出限制，已拒绝解压。")
                total_bytes += member.size
                source = archive.extractfile(member)
                if source is None:
                    raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"无法读取安装包条目：{member.name!r}")
                with source, target.open("xb") as output:
                    remaining = member.size
                    while remaining > 0:
                        chunk = source.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        output.write(chunk)
                        remaining -= len(chunk)
                    if remaining != 0 or source.read(1):
                        raise InstallerError("UNSAFE_ARCHIVE_ENTRY", f"安装包条目大小异常：{member.name!r}")
                if os.name != "nt":
                    with suppress(OSError):
                        os.chmod(target, 0o755 if (member.mode & 0o111) else 0o644)
    except (tarfile.TarError, EOFError, OSError) as exc:
        if isinstance(exc, InstallerError):
            raise
        raise InstallerError("INVALID_ARCHIVE", f"解压安装包失败：{exc}") from exc

    if not (resolved_dest / "scripts" / "deploy.sh").is_file() or not (resolved_dest / "catalog" / "catalog.json").is_file():
        raise InstallerError("INVALID_ARCHIVE", "安装包缺少 scripts/deploy.sh 或 catalog/catalog.json。")
    return resolved_dest


def _load_stage2_module(stage2_path: Path) -> Any:
    spec = importlib.util.spec_from_file_location("xmhub_online_installer_stage2", str(stage2_path))
    if spec is None or spec.loader is None:
        raise InstallerError("STAGE2_LOAD_FAILED", f"无法加载 Stage 2 安装模块：{stage2_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _existing_stage2_path(resolved_root: Path) -> Path | None:
    try:
        current_dir = _safe_hub_current_target(resolved_root)
    except InstallerError:
        return None
    if not current_dir.is_dir():
        return None
    candidate = current_dir / "hub" / "online_installer.py"
    if candidate.is_symlink() or not candidate.is_file():
        return None
    return candidate


def _invoke_stage2(stage2_path: Path, args: argparse.Namespace, **kwargs: Any) -> int:
    stage2 = _load_stage2_module(stage2_path)
    try:
        return int(stage2.run_stage2(args, **kwargs))
    except Exception as exc:
        if hasattr(exc, "code") and hasattr(exc, "exit_code"):
            raise InstallerError(str(exc.code), str(exc), exit_code=int(exc.exit_code)) from exc
        raise


def run_installer(
    args: argparse.Namespace,
    *,
    opener: Callable[..., Any] = open_release_url,
    tty_factory: Callable[[], Any] | None = None,
    deploy_runner: Callable[..., dict[str, Any]] | None = None,
) -> int:
    resolved_root, isolated_root = _validate_root(args.root)
    expected_fp = OFFICIAL_PUBLIC_KEY_SHA256
    if args.public_key_sha256:
        supplied_fp = normalize_sha256_arg(args.public_key_sha256)
        if supplied_fp != OFFICIAL_PUBLIC_KEY_SHA256:
            raise InstallerError("PUBLIC_KEY_FINGERPRINT_MISMATCH", "传入的 --public-key-sha256 与本脚本内置的官方发行公钥指纹不符。")
        expected_fp = supplied_fp

    with tempfile.TemporaryDirectory(prefix="xmhub-key-") as key_tmp:
        official_pub_key = Path(key_tmp) / "official-release.pub"
        official_pub_key.write_text(OFFICIAL_PUBLIC_KEY_PEM, encoding="ascii")
        if public_key_der_sha256(official_pub_key) != expected_fp:
            raise InstallerError("TRUST_ANCHOR_INVALID", "内置官方发行公钥自检失败，已停止安装。")

        mirrors_cache: list[str] | None = None

        def get_mirrors() -> list[str]:
            nonlocal mirrors_cache
            if mirrors_cache is None:
                mirrors_cache = fetch_official_github_mirrors(official_pub_key, channel=args.channel, opener=opener)
            return mirrors_cache

        def resolve_release() -> dict[str, Any]:
            return resolve_target_release(
                official_pub_key, requested_version=args.version, channel=args.channel,
                mirrors=get_mirrors(), opener=opener,
            )

        def fetch_stage_dir(release: dict[str, Any], work_dir: Path) -> Path:
            archive_path = download_and_verify_bootstrap(
                release, official_pub_key, work_dir, channel=args.channel, mirrors=get_mirrors(), opener=opener,
            )
            log_info("正在安全解压安装包…")
            return safe_extract_bootstrap(archive_path, work_dir / "xmhub-deploy")

        base_kwargs: dict[str, Any] = {
            "resolved_root": resolved_root,
            "isolated_root": isolated_root,
            "expected_fp": expected_fp,
            "resolve_release": resolve_release,
            "fetch_stage_dir": fetch_stage_dir,
        }
        if tty_factory is not None:
            base_kwargs["tty_factory"] = tty_factory
        if deploy_runner is not None:
            base_kwargs["deploy_runner"] = deploy_runner

        existing_stage2 = _existing_stage2_path(resolved_root)
        if existing_stage2 is not None:
            return _invoke_stage2(existing_stage2, args, **base_kwargs)

        release = resolve_release()
        data_dir = resolved_root / "data"
        created_data_dir = not data_dir.exists()
        data_dir.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="xmhub-install.", dir=data_dir))
        try:
            stage_dir = fetch_stage_dir(release, work_dir)
            stage2_file = stage_dir / "hub" / "online_installer.py"
            if stage2_file.is_symlink() or not stage2_file.is_file():
                raise InstallerError("STAGE2_MISSING", "安装包缺少 Stage 2 安装模块 hub/online_installer.py。")
            return _invoke_stage2(
                stage2_file, args,
                pre_extracted_stage_dir=stage_dir, pre_extracted_release=release, **base_kwargs,
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            if created_data_dir and args.dry_run:
                with suppress(OSError):
                    data_dir.rmdir()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="install.sh", description="小米 NAS 社区插件市场（Xiaomi NAS Plugin Hub）一键在线安装与升级引导工具")
    parser.add_argument("--user-id", default=None, help="显式指定机主账号 ID（例如 u10001），省略时自动识别")
    parser.add_argument("--version", default=None, help="安装指定的 Hub 稳定版号（例如 1.4.1 或 v1.4.1）")
    parser.add_argument("--channel", choices=("auto", "cnb", "github"), default="auto", help="下载来源偏好：auto（默认自动择优）、cnb 或 github")
    parser.add_argument("--repair", action="store_true", help="当本机已是目标版本时直接执行修复")
    parser.add_argument("--dry-run", action="store_true", help="完成下载、验签与预演检查，不实际修改设备")
    parser.add_argument("--public-key-sha256", default=None, help="显式核对官方发行公钥 DER SHA-256 指纹")
    parser.add_argument("--lan-password-stdin", action="store_true", help="保存脚本后从管道或文件重定向读取一行初始管理密码，勿与 curl | sh 同用")
    parser.add_argument("--root", type=Path, default=Path("/"), help="指定隔离根目录（仅测试演练使用）")
    parser.add_argument("--no-system", action="store_true", help="跳过 systemctl/nginx 系统命令")
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return run_installer(args)
    except InstallerError as exc:
        print(f"错误 [{exc.code}]：{exc}", file=sys.stderr)
        return exc.exit_code
    except (OSError, ValueError, urllib.error.URLError, http.client.HTTPException) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
# --- XMHUB_INSTALLER_PY_END ---
__XMHUB_INSTALL_PY__
