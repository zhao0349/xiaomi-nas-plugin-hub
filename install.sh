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
"""Self-contained verified online installer for Xiaomi NAS Plugin Hub."""

from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
from dataclasses import dataclass
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import queue
import re
import shutil
import signal
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any, BinaryIO, Callable, Iterator, Sequence
import urllib.error
from urllib.parse import urlsplit
import urllib.request

try:
    import termios
except ImportError:  # pragma: no cover - Windows local test fallback
    termios = None  # type: ignore[assignment]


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
STANDARD_POSIX_PATH_DIRS: tuple[str, ...] = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)
TRUST_ANCHOR_FILENAME = "trusted-repository-public.pem"
TRUST_ANCHOR_POSIX = f"{HUB_BASE_POSIX}/{TRUST_ANCHOR_FILENAME}"
LAN_CERT_POSIX = f"{HUB_BASE_POSIX}/tls/lan-cert.pem"

MIN_DISK_FREE_BYTES = 128 * 1024 * 1024
RECOMMENDED_DISK_FREE_BYTES = 256 * 1024 * 1024
MAX_METADATA_BYTES = 1024 * 1024
MAX_SIGNATURE_BYTES = 16 * 1024
MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
MAX_EXTRACT_FILES = 10000
MAX_EXTRACT_BYTES = 1024 * 1024 * 1024
MAX_PASSWORD_ATTEMPTS = 5
MIN_PASSWORD_LENGTH = 12
PASSWORD_ENCODING_ERROR = "管理密码不是有效的 UTF-8，本次未保存密码。请将 SSH 客户端或密码输入文件切换为 UTF-8 后重试。"

PROBE_BYTES = 128 * 1024
PROBE_TIMEOUT_SEC = 8.0
METADATA_GRACE_SEC = 2.0
METADATA_OVERALL_TIMEOUT_SEC = 18.0
STALL_WINDOW_SEC = 10.0
MIN_FALLBACK_SPEED_BPS = 16 * 1024
PROBE_CHUNK_BYTES = 32 * 1024
STREAM_CHUNK_BYTES = 256 * 1024

USER_ID_RE = re.compile(r"^u?[0-9]{1,20}$")
LIST_FILENAME_RE = re.compile(r"^u([0-9]{1,20})\.list$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HOST_RE = re.compile(r"^[a-z0-9.-]+$")
LOCAL_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".arpa", ".lan", ".home", ".localdomain")
STABLE_FIELDS = frozenset({"schemaVersion", "version", "releaseTag", "assetName", "assetSize", "sha256"})
STABLE_OPTIONAL = frozenset({"autoUpdate", "suppressUpdate"})
HTML_PREFIXES = (b"<html", b"<!doctype", b"<head", b"<HTML", b"<!DOCTYPE", b"<HEAD")

_ORIG_STDIN_FD_RAW = os.environ.pop("XMHUB_INSTALLER_STDIN_FD", "")
_ORIG_STDIN_FD: int | None = int(_ORIG_STDIN_FD_RAW) if _ORIG_STDIN_FD_RAW.isdigit() else None


class InstallerError(RuntimeError):
    """Structured fail-closed installer error."""

    def __init__(self, code: str, message: str, *, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code


class SlowTransferError(OSError):
    """Raised when a download source stalls while another candidate remains."""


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


def normalize_user_id(user_id: str) -> str:
    raw = (user_id or "").strip()
    if not USER_ID_RE.fullmatch(raw):
        raise InstallerError("INVALID_USER_ID", f"无效的小米 NAS 账号 ID：{user_id!r}（应类似 u10001）")
    return raw if raw.startswith("u") else f"u{raw}"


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


def find_sh() -> str:
    for candidate in (Path("/bin/sh"), Path("/usr/bin/sh")):
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("sh")
    if found:
        return found
    raise InstallerError("SH_MISSING", "未找到 /bin/sh，无法执行部署脚本。")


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


def _read_regular_file(path: Path, *, max_bytes: int = 1024 * 1024) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise InstallerError("UNSAFE_FILE", f"预期为常规文件：{path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise InstallerError("UNSAFE_FILE", f"预期为常规文件：{path}")
        if st.st_size > max_bytes:
            raise InstallerError("FILE_TOO_LARGE", f"文件超出大小限制：{path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise InstallerError("FILE_TOO_LARGE", f"文件超出大小限制：{path}")
        return data
    finally:
        if fd >= 0:
            os.close(fd)


def is_allowed_cnb_host(hostname: str) -> bool:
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
        or not HOST_RE.fullmatch(host)
        or _is_ip_literal(host)
        or host == "localhost"
        or host.endswith(LOCAL_HOST_SUFFIXES)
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
    return f"https://{host}{parsed.path.rstrip('/')}"


def validate_github_mirrors(values: Any, *, max_count: int = MAX_GITHUB_MIRRORS) -> list[str]:
    if not isinstance(values, (list, tuple)):
        raise ValueError("githubMirrors must be a list")
    if len(values) > max_count:
        raise ValueError(f"At most {max_count} GitHub mirrors are allowed")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in values:
        prefix = normalize_github_mirror_prefix(item)
        if prefix not in seen:
            seen.add(prefix)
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
    def connect(self) -> None:
        port = 443 if self.port is None else self.port
        if port != 443:
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "下载加速源仅允许标准 HTTPS 端口。")
        addresses = _resolve_public_addresses(self.host, port)
        last_exc: OSError | None = None
        sock: socket.socket | None = None
        for family, socktype, protocol, _, address in addresses:
            candidate = None
            try:
                candidate = socket.socket(family, socktype, protocol)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    candidate.settimeout(self.timeout)
                if self.source_address:
                    candidate.bind(self.source_address)
                candidate.connect(address)
                sock = candidate
                break
            except OSError as exc:
                last_exc = exc
                if candidate is not None:
                    with suppress(OSError):
                        candidate.close()
        if sock is None:
            if last_exc is not None:
                raise last_exc
            raise OSError("无法连接下载加速源")
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except Exception:
            with suppress(OSError):
                sock.close()
            raise


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(
        self,
        *,
        allowed_proxy_prefixes: Sequence[str] = (),
        max_redirections: int = 5,
        check_public_ip: bool = True,
    ) -> None:
        super().__init__()
        self._allowed_proxy_prefixes = tuple(allowed_proxy_prefixes)
        self.max_redirections = max_redirections
        self._check_public_ip = check_public_ip

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        target_host = (target.hostname or "").lower().rstrip(".")
        if (
            target.scheme != "https"
            or not target_host
            or target.username is not None
            or target.password is not None
            or target.port is not None
        ):
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "发行附件跳转到了非安全或非项目下载服务。")

        src_host = (urlsplit(req.full_url).hostname or "").lower().rstrip(".")
        is_proxy_chain = bool(getattr(req, "_xmhub_proxy_request", False)) or (
            bool(self._allowed_proxy_prefixes) and url_matches_proxy_prefix(req.full_url, self._allowed_proxy_prefixes)
        )
        if is_proxy_chain:
            try:
                _validate_public_hostname(target_host)
            except ValueError as exc:
                raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "加速源跳转到了非法目标地址。") from exc
            if self._check_public_ip:
                _resolve_public_addresses(target_host, 443)
            redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
            if redirected is not None:
                setattr(redirected, "_xmhub_proxy_request", True)
            return redirected

        if src_host in GITHUB_ALLOWED_HOSTS:
            if target_host not in GITHUB_ALLOWED_HOSTS:
                raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "发行附件跳转到了非 GitHub 下载服务。")
        elif is_allowed_cnb_host(src_host):
            if not is_allowed_cnb_host(target_host):
                raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "发行附件跳转到了非 CNB 下载服务。")
        else:
            raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "发行附件来源不受允许。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_release_url(
    url: str,
    *,
    timeout: float = 15.0,
    allowed_proxy_prefixes: Sequence[str] | None = None,
):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    prefixes = tuple(allowed_proxy_prefixes or ())
    is_proxy = bool(prefixes) and url_matches_proxy_prefix(url, prefixes)
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port is not None
        or (not is_proxy and host not in GITHUB_ALLOWED_HOSTS and not is_allowed_cnb_host(host))
    ):
        raise InstallerError("DOWNLOAD_REDIRECT_DENIED", "仅允许访问项目官方或已签名的加速下载源。")

    tls_ctx = ssl.create_default_context()
    tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    request = urllib.request.Request(url, headers={"User-Agent": "Xiaomi-NAS-Plugin-Hub-Installer/1.0"})
    handler = _ReleaseRedirectHandler(allowed_proxy_prefixes=prefixes)
    if is_proxy:
        setattr(request, "_xmhub_proxy_request", True)
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _PublicHTTPSHandler(context=tls_ctx),
            handler,
        ).open(request, timeout=timeout)
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=tls_ctx),
        handler,
    ).open(request, timeout=timeout)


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
    freshness_key: Callable[[Any], Any],
    *,
    grace_sec: float = METADATA_GRACE_SEC,
    overall_timeout: float = METADATA_OVERALL_TIMEOUT_SEC,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[str | None, Any | None, dict[str, BaseException]]:
    if not candidates:
        return None, None, {}
    if len(candidates) == 1:
        source_id, target = candidates[0]
        try:
            return source_id, fetcher(source_id, target), {}
        except Exception as exc:
            return None, None, {source_id: exc}

    results: queue.Queue[tuple[str, str, Any]] = queue.Queue()
    for source_id, target in candidates:
        def worker(sid: str = source_id, tgt: Any = target) -> None:
            try:
                value = fetcher(sid, tgt)
            except Exception as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    with suppress(Exception):
                        exc.close()
                results.put(("error", sid, exc))
            else:
                results.put(("ok", sid, value))

        threading.Thread(target=worker, name=f"install-meta-{source_id}", daemon=True).start()

    overall_deadline = monotonic() + max(0.01, overall_timeout)
    deadline = overall_deadline
    pending = len(candidates)
    successes: list[tuple[int, str, Any]] = []
    errors: dict[str, BaseException] = {}

    while pending > 0:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            kind, source_id, payload = results.get(timeout=remaining)
        except queue.Empty:
            break
        pending -= 1
        if kind == "ok":
            successes.append((len(successes), source_id, payload))
            if len(successes) == 1 and pending > 0:
                deadline = min(overall_deadline, monotonic() + max(0.0, grace_sec))
        else:
            errors[source_id] = payload

    if not successes:
        return None, None, errors
    _, winner_id, winner_value = max(successes, key=lambda item: (freshness_key(item[2]), -item[0]))
    return winner_id, winner_value, errors


def _dup_response_socket(response: Any) -> socket.socket | None:
    if not hasattr(response, "fileno"):
        return None
    try:
        fd = response.fileno()
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    if not isinstance(fd, int) or fd < 0:
        return None
    borrowed = None
    try:
        borrowed = socket.socket(fileno=fd)
        return borrowed.dup()
    except (OSError, ValueError):
        return None
    finally:
        if borrowed is not None:
            borrowed.detach()


def _validate_prefix(prefix: bytes, *, expected_size: int | None, magic_prefix: bytes, eof: bool) -> None:
    stripped = prefix.lstrip()
    if (len(stripped) >= 7 or eof) and (
        stripped.startswith(HTML_PREFIXES) or (eof and stripped.startswith(b"<") and b">" in stripped)
    ):
        raise ValueError("下载源返回了网页内容而非安装包")
    if magic_prefix and (expected_size is None or expected_size >= len(magic_prefix)):
        if len(prefix) >= len(magic_prefix):
            if not prefix.startswith(magic_prefix):
                raise ValueError("下载源返回的文件头校验失败")
        elif eof:
            raise ValueError("下载源返回的文件内容过短")


class _StreamPump:
    def __init__(self, label: str, url: str, *, promoted: bool = False) -> None:
        self.label = label
        self.url = url
        self.queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=8)
        self.stop_event = threading.Event()
        self.promoted = threading.Event()
        if promoted:
            self.promoted.set()
        self._sock_lock = threading.Lock()
        self._sock: socket.socket | None = None

    def set_socket(self, sock: socket.socket) -> None:
        with self._sock_lock:
            self._sock = sock

    def abort(self) -> None:
        self.stop_event.set()
        with self._sock_lock:
            sock = self._sock
            if sock is not None:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)

    def clear_and_close_socket(self) -> None:
        with self._sock_lock:
            sock = self._sock
            self._sock = None
            if sock is not None:
                with suppress(OSError):
                    sock.close()


def _start_pump(
    label: str,
    url: str,
    *,
    opener: Callable[..., Any],
    allowed_proxy_prefixes: Sequence[str],
    expected_size: int | None,
    magic_prefix: bytes,
    notify_queue: queue.Queue[str] | None,
    promoted: bool,
    connect_timeout: float,
) -> _StreamPump:
    pump = _StreamPump(label, url, promoted=promoted)
    size_limit = expected_size if expected_size is not None else MAX_ARCHIVE_BYTES

    def enqueue(item: tuple[str, Any]) -> bool:
        while not pump.stop_event.is_set():
            try:
                pump.queue.put(item, timeout=0.1)
            except queue.Full:
                continue
            if notify_queue is not None:
                notify_queue.put(pump.url)
            return True
        return False

    def run() -> None:
        resp = None
        sock = None
        prefix_buf = bytearray()
        prefix_limit = max(64, len(magic_prefix))
        validated = False
        try:
            if pump.stop_event.is_set():
                return
            resp = opener(url, timeout=connect_timeout, allowed_proxy_prefixes=allowed_proxy_prefixes)
            sock = _dup_response_socket(resp)
            if sock is not None:
                pump.set_socket(sock)
            if pump.stop_event.is_set():
                return
            status = getattr(resp, "status", None)
            if isinstance(status, int) and status != 200:
                raise urllib.error.HTTPError(url, status, f"HTTP {status}", getattr(resp, "headers", None), None)

            headers = getattr(resp, "headers", None)
            raw_cl = headers.get("Content-Length") if headers is not None and hasattr(headers, "get") else None
            if raw_cl is None and hasattr(resp, "getheader"):
                raw_cl = resp.getheader("Content-Length")
            if isinstance(raw_cl, (str, bytes, int)):
                text_cl = raw_cl.decode("ascii", "ignore").strip() if isinstance(raw_cl, bytes) else str(raw_cl).strip()
                if text_cl:
                    try:
                        parsed_cl = int(text_cl)
                    except ValueError:
                        parsed_cl = None
                    if parsed_cl is not None:
                        if expected_size is not None and parsed_cl != expected_size:
                            raise ValueError(f"文件长度不匹配（期望 {expected_size} 字节，实际 {parsed_cl} 字节）")
                        if parsed_cl <= 0 or parsed_cl > MAX_ARCHIVE_BYTES:
                            raise ValueError("下载源返回的 Content-Length 超出合法范围")

            total_read = 0
            while not pump.stop_event.is_set():
                chunk_size = STREAM_CHUNK_BYTES if pump.promoted.is_set() else PROBE_CHUNK_BYTES
                chunk = resp.read1(chunk_size) if hasattr(resp, "read1") else resp.read(chunk_size)
                if pump.stop_event.is_set():
                    return
                if not chunk:
                    if not validated:
                        _validate_prefix(bytes(prefix_buf), expected_size=expected_size, magic_prefix=magic_prefix, eof=True)
                    enqueue(("eof", None))
                    return
                total_read += len(chunk)
                if total_read > size_limit:
                    raise ValueError("下载源返回的文件体积超过限制")
                if not validated:
                    need = prefix_limit - len(prefix_buf)
                    if need > 0:
                        prefix_buf.extend(chunk[:need])
                    if len(prefix_buf) >= len(magic_prefix) or len(prefix_buf.lstrip()) >= 7 or len(prefix_buf) >= prefix_limit:
                        _validate_prefix(bytes(prefix_buf), expected_size=expected_size, magic_prefix=magic_prefix, eof=False)
                        if len(prefix_buf) >= prefix_limit:
                            validated = True
                if not enqueue(("chunk", chunk)):
                    return
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                with suppress(Exception):
                    exc.close()
            if not pump.stop_event.is_set():
                enqueue(("error", exc))
        finally:
            if sock is not None:
                pump.clear_and_close_socket()
            if resp is not None:
                with suppress(Exception):
                    resp.close()

    threading.Thread(target=run, name=f"install-dl-{label}", daemon=True).start()
    return pump


def _stream_pump_to_file(
    pump: _StreamPump,
    *,
    initial_chunks: Sequence[bytes],
    initial_eof: bool,
    destination: Path,
    expected_size: int | None,
    has_fallback: bool,
    verify_file: Callable[[Path, str, str], None],
    stall_window_sec: float = STALL_WINDOW_SEC,
    min_speed_bps: int = MIN_FALLBACK_SPEED_BPS,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[int, str]:
    pump.promoted.set()
    destination.unlink(missing_ok=True)
    size_limit = expected_size if expected_size is not None else MAX_ARCHIVE_BYTES
    hasher = hashlib.sha256()
    downloaded = 0
    eof_reached = False
    window_start_t = monotonic()
    window_start_bytes = 0
    last_reported_pct = -1

    def report_progress() -> None:
        nonlocal last_reported_pct
        if expected_size and expected_size > 0 and sys.stdout.isatty():
            pct = min(100, (downloaded * 100) // expected_size)
            if pct >= last_reported_pct + 10 or pct == 100:
                last_reported_pct = pct
                mb_done = downloaded / (1024 * 1024)
                mb_total = expected_size / (1024 * 1024)
                print(f"\r  下载进度：{pct}%（{mb_done:.1f} / {mb_total:.1f} MiB）", end="", flush=True)

    try:
        with destination.open("xb") as output:
            for chunk in initial_chunks:
                if downloaded + len(chunk) > size_limit:
                    raise ValueError("下载源返回的文件体积超过预期")
                output.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                report_progress()

            if initial_eof:
                eof_reached = True

            while not eof_reached:
                try:
                    kind, payload = pump.queue.get(timeout=0.2)
                except queue.Empty:
                    if has_fallback:
                        now = monotonic()
                        elapsed = now - window_start_t
                        if elapsed >= stall_window_sec:
                            speed = (downloaded - window_start_bytes) / elapsed
                            if speed < min_speed_bps:
                                raise SlowTransferError(f"{pump.label} 下载速度过慢")
                            window_start_t = now
                            window_start_bytes = downloaded
                    continue

                if kind == "chunk":
                    if downloaded + len(payload) > size_limit:
                        raise ValueError("下载源返回的文件体积超过预期")
                    output.write(payload)
                    hasher.update(payload)
                    downloaded += len(payload)
                    report_progress()
                    if has_fallback:
                        now = monotonic()
                        elapsed = now - window_start_t
                        if elapsed >= stall_window_sec:
                            speed = (downloaded - window_start_bytes) / elapsed
                            if speed < min_speed_bps:
                                raise SlowTransferError(f"{pump.label} 下载速度过慢")
                            window_start_t = now
                            window_start_bytes = downloaded
                elif kind == "eof":
                    eof_reached = True
                elif kind == "error":
                    raise payload

        if last_reported_pct >= 0:
            print("", flush=True)
        if downloaded <= 0 or (expected_size is not None and downloaded != expected_size):
            raise ValueError(f"安装包长度不符（期望 {expected_size} 字节，实际 {downloaded} 字节）")
        digest = hasher.hexdigest()
        verify_file(destination, pump.label, pump.url)
        return downloaded, digest
    except Exception:
        if last_reported_pct >= 0:
            print("", flush=True)
        pump.abort()
        destination.unlink(missing_ok=True)
        raise
    finally:
        pump.stop_event.set()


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
    probe_timeout: float = PROBE_TIMEOUT_SEC,
    connect_timeout: float = 15.0,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[str, str, int, str]:
    if not candidates:
        raise InstallerError("NO_DOWNLOAD_SOURCE", "未配置可用的下载源。")

    if len(candidates) == 1:
        label, url = candidates[0]
        log_info(f"正在从 {label} 下载 Hub 安装包…")
        pump = _start_pump(
            label,
            url,
            opener=opener,
            allowed_proxy_prefixes=allowed_proxy_prefixes,
            expected_size=expected_size,
            magic_prefix=b"\x1f\x8b",
            notify_queue=None,
            promoted=True,
            connect_timeout=connect_timeout,
        )
        size, digest = _stream_pump_to_file(
            pump,
            initial_chunks=[],
            initial_eof=False,
            destination=destination,
            expected_size=expected_size,
            has_fallback=False,
            verify_file=verify_file,
            monotonic=monotonic,
        )
        return label, url, size, digest

    log_info("正在并发探测较快下载源（CNB / GitHub 加速 / GitHub）…")
    notify_queue: queue.Queue[str] = queue.Queue()
    pumps_by_url: dict[str, _StreamPump] = {}
    buffers: dict[str, list[bytes]] = {}
    buffered_bytes: dict[str, int] = {}
    eof_flags: dict[str, bool] = {}
    probe_errors: dict[str, BaseException] = {}
    all_pumps: list[_StreamPump] = []

    for label, url in candidates:
        pump = _start_pump(
            label,
            url,
            opener=opener,
            allowed_proxy_prefixes=allowed_proxy_prefixes,
            expected_size=expected_size,
            magic_prefix=b"\x1f\x8b",
            notify_queue=notify_queue,
            promoted=False,
            connect_timeout=connect_timeout,
        )
        pumps_by_url[url] = pump
        buffers[url] = []
        buffered_bytes[url] = 0
        eof_flags[url] = False
        all_pumps.append(pump)

    target_probe = min(expected_size, PROBE_BYTES) if expected_size else PROBE_BYTES
    probe_deadline = monotonic() + max(0.05, probe_timeout)
    winner_url: str | None = None

    try:
        while winner_url is None:
            remaining = probe_deadline - monotonic()
            if remaining <= 0 or len(probe_errors) >= len(candidates):
                break
            try:
                notify_queue.get(timeout=min(0.1, remaining))
            except queue.Empty:
                pass
            for _, url in candidates:
                if url in probe_errors:
                    continue
                pump = pumps_by_url[url]
                while True:
                    try:
                        kind, payload = pump.queue.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "chunk":
                        buffers[url].append(payload)
                        buffered_bytes[url] += len(payload)
                    elif kind == "eof":
                        eof_flags[url] = True
                        break
                    elif kind == "error":
                        probe_errors[url] = payload
                        pump.abort()
                        break
                if url not in probe_errors and (buffered_bytes[url] >= target_probe or eof_flags[url]):
                    winner_url = url
                    break
            if winner_url is not None:
                break
            alive = [url for _, url in candidates if url not in probe_errors]
            if len(alive) == 1 and buffered_bytes[alive[0]] > 0:
                winner_url = alive[0]
                break

        if winner_url is None:
            alive_with_bytes = [
                (buffered_bytes[url], -idx, url)
                for idx, (_, url) in enumerate(candidates)
                if url not in probe_errors and buffered_bytes[url] > 0
            ]
            if alive_with_bytes:
                _, _, winner_url = max(alive_with_bytes)

        for _, url in candidates:
            if url != winner_url:
                pumps_by_url[url].abort()
    except BaseException:
        for pump in all_pumps:
            pump.abort()
        raise

    recorded_errors: list[BaseException] = [probe_errors[url] for _, url in candidates if url in probe_errors]
    if winner_url is None:
        if len(probe_errors) == len(candidates):
            raise _select_download_error(recorded_errors)
        attempt_list = [(label, url) for label, url in candidates if url not in probe_errors]
        used_probe_winner = False
    else:
        winner_label = next(label for label, url in candidates if url == winner_url)
        attempt_list = [(winner_label, winner_url)] + [
            (label, url) for label, url in candidates if url != winner_url and url not in probe_errors
        ]
        used_probe_winner = True

    previous_label: str | None = None
    for idx, (label, url) in enumerate(attempt_list):
        has_fallback = idx < len(attempt_list) - 1
        if previous_label is None:
            log_info(f"正在从 {label} 下载 Hub 安装包…")
        else:
            log_info(f"{previous_label} 下载异常，自动切换至 {label} 重试…")

        if used_probe_winner and idx == 0:
            pump = pumps_by_url[url]
            initial_chunks = buffers[url]
            initial_eof = eof_flags[url]
        else:
            pump = _start_pump(
                label,
                url,
                opener=opener,
                allowed_proxy_prefixes=allowed_proxy_prefixes,
                expected_size=expected_size,
                magic_prefix=b"\x1f\x8b",
                notify_queue=None,
                promoted=True,
                connect_timeout=connect_timeout,
            )
            initial_chunks = []
            initial_eof = False

        try:
            size, digest = _stream_pump_to_file(
                pump,
                initial_chunks=initial_chunks,
                initial_eof=initial_eof,
                destination=destination,
                expected_size=expected_size,
                has_fallback=has_fallback,
                verify_file=verify_file,
                monotonic=monotonic,
            )
            return label, url, size, digest
        except (OSError, http.client.HTTPException, ValueError, InstallerError) as exc:
            recorded_errors.append(exc)
            previous_label = label

    raise _select_download_error(recorded_errors)


def fetch_official_github_mirrors(
    official_pub_key: Path,
    *,
    channel: str,
    opener: Callable[..., Any] = open_release_url,
) -> list[str]:
    if channel != "auto":
        return []
    candidates = [
        ("CNB", CNB_RAW_CATALOG),
        *((mirror_proxy_label(prefix), apply_github_mirror_prefix(prefix, GITHUB_RAW_CATALOG)) for prefix in DEFAULT_GITHUB_MIRRORS),
        ("GitHub", GITHUB_RAW_CATALOG),
    ]

    def fetch_one(_label: str, base: str) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="xmhub-cat-mirrors-") as tmp:
            cat_file = Path(tmp) / "catalog.json"
            sig_file = Path(tmp) / "catalog.json.sig"
            _download_bounded(f"{base}/catalog.json", cat_file, MAX_METADATA_BYTES, opener=opener, allowed_proxy_prefixes=DEFAULT_GITHUB_MIRRORS, timeout=5.0)
            _download_bounded(f"{base}/catalog.json.sig", sig_file, MAX_SIGNATURE_BYTES, opener=opener, allowed_proxy_prefixes=DEFAULT_GITHUB_MIRRORS, timeout=5.0)
            verify_detached(cat_file, sig_file, official_pub_key)
            doc = json.loads(cat_file.read_text(encoding="utf-8"))
            if not isinstance(doc, dict) or doc.get("schemaVersion") != 1:
                raise ValueError("Invalid catalog schema")
            if "githubMirrors" in doc:
                return validate_github_mirrors(doc["githubMirrors"])
            return list(DEFAULT_GITHUB_MIRRORS)

    _, mirrors, _ = race_verified_metadata(
        candidates,
        fetch_one,
        freshness_key=lambda item: (1 if item else 0,),
        grace_sec=1.0,
        overall_timeout=6.0,
    )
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

        def fetch_stable(_label: str, base: str) -> dict[str, Any]:
            with tempfile.TemporaryDirectory(prefix="xmhub-stable-") as tmp:
                manifest = Path(tmp) / MANIFEST_NAME
                signature = Path(tmp) / MANIFEST_SIG_NAME
                _download_bounded(
                    f"{base}/{MANIFEST_NAME}",
                    manifest,
                    16 * 1024,
                    opener=opener,
                    allowed_proxy_prefixes=mirrors,
                    timeout=10.0,
                )
                _download_bounded(
                    f"{base}/{MANIFEST_SIG_NAME}",
                    signature,
                    MAX_SIGNATURE_BYTES,
                    opener=opener,
                    allowed_proxy_prefixes=mirrors,
                    timeout=10.0,
                )
                verify_detached(manifest, signature, official_pub_key)
                return parse_stable_release(manifest.read_bytes())

        winner_label, manifest, errors = race_verified_metadata(
            raw_candidates,
            fetch_stable,
            freshness_key=lambda m: (
                parse_version(m["version"]),
                1 if m.get("suppressUpdate") is True else 0,
                0 if m.get("autoUpdate", True) is True else 1,
            ),
        )
        if manifest is None or winner_label is None:
            sig_err = next(
                (err for err in errors.values() if isinstance(err, InstallerError) and err.code == "SIGNATURE_VERIFICATION_FAILED"),
                None,
            )
            if sig_err is not None:
                raise sig_err
            raise InstallerError(
                "STABLE_RELEASE_UNAVAILABLE",
                "无法从 CNB、GitHub 加速源或 GitHub 获取并验证 Hub 稳定版清单，请检查网络连接或稍后重试。",
            )
        if manifest.get("suppressUpdate") is True:
            raise InstallerError(
                "RELEASE_SUPPRESSED",
                f"当前稳定版 Hub v{manifest['version']} 已暂停在线推送，请查看项目 Releases 说明或稍后重试。",
            )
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
    release_candidates = [(label, repo) for label, repo in repos]

    def fetch_tag_manifest(_label: str, repo: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="xmhub-tag-meta-") as tmp:
            manifest = Path(tmp) / MANIFEST_NAME
            signature = Path(tmp) / MANIFEST_SIG_NAME
            _download_bounded(
                _release_asset_url(repo, tag, MANIFEST_NAME),
                manifest,
                16 * 1024,
                opener=opener,
                allowed_proxy_prefixes=mirrors,
                timeout=10.0,
            )
            _download_bounded(
                _release_asset_url(repo, tag, MANIFEST_SIG_NAME),
                signature,
                MAX_SIGNATURE_BYTES,
                opener=opener,
                allowed_proxy_prefixes=mirrors,
                timeout=10.0,
            )
            verify_detached(manifest, signature, official_pub_key)
            parsed_manifest = parse_stable_release(manifest.read_bytes())
            if parsed_manifest["version"] != norm_ver:
                raise InstallerError("VERSION_MISMATCH", "指定版本的发行清单版本号不匹配。")
            return parsed_manifest

    winner_label, manifest, _ = race_verified_metadata(
        release_candidates,
        fetch_tag_manifest,
        freshness_key=lambda m: (parse_version(m["version"]),),
        grace_sec=1.0,
        overall_timeout=8.0,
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
    return {
        "version": norm_ver,
        "releaseTag": tag,
        "assetSize": None,
        "sha256": None,
        "preferredLabel": None,
    }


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
        repos = [item for item in repos if item[0] == preferred] + [item for item in repos if item[0] != preferred]

    tag = release["releaseTag"]
    expected_size = release.get("assetSize")
    expected_sha256 = release.get("sha256")
    archive_candidates = [(label, _release_asset_url(repo, tag, ARCHIVE_NAME)) for label, repo in repos]
    sig_by_archive = {
        _release_asset_url(repo, tag, ARCHIVE_NAME): _release_asset_url(repo, tag, SIGNATURE_NAME)
        for _, repo in repos
    }
    all_sig_urls = [_release_asset_url(repo, tag, SIGNATURE_NAME) for _, repo in repos]

    archive_path = work_dir / ARCHIVE_NAME
    sig_path = work_dir / SIGNATURE_NAME

    def verify_archive(downloaded_path: Path, _label: str, archive_url: str) -> None:
        if expected_size is not None and downloaded_path.stat().st_size != expected_size:
            raise InstallerError("ARCHIVE_MISMATCH", "下载的安装包大小与已验签清单不符。")
        if expected_sha256 is not None and sha256_digest(downloaded_path) != expected_sha256:
            raise InstallerError("ARCHIVE_MISMATCH", "下载的安装包 SHA-256 摘要与已验签清单不符。")
        primary_sig = sig_by_archive[archive_url]
        sig_candidates = [primary_sig, *(cand for cand in all_sig_urls if cand != primary_sig)]
        last_sig_err: InstallerError | None = None
        last_net_err: Exception | None = None
        for sig_url in sig_candidates:
            sig_path.unlink(missing_ok=True)
            try:
                _download_bounded(
                    sig_url,
                    sig_path,
                    MAX_SIGNATURE_BYTES,
                    opener=opener,
                    allowed_proxy_prefixes=mirrors,
                    timeout=15.0,
                )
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
        archive_candidates,
        archive_path,
        expected_size=expected_size,
        opener=opener,
        allowed_proxy_prefixes=mirrors,
        verify_file=verify_archive,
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


def run_host_prechecks(resolved_root: Path, isolated_root: bool) -> None:
    if not isolated_root and hasattr(os, "geteuid") and os.geteuid() != 0:
        raise InstallerError("ROOT_REQUIRED", "请使用 root 身份执行本安装命令（当前不是 root 用户）。")
    if sys.version_info < (3, 10):
        raise InstallerError("PYTHON_TOO_OLD", f"需要 Python 3.10 或更高版本（当前为 {sys.version.split()[0]}）。")
    find_openssl()
    if not isolated_root:
        find_sh()
    for p in ("/data", "/data/plugin", "/data/plugin/plugin-hub"):
        _safe_target(resolved_root, p)
    data_dir = resolved_root / "data"
    probe = data_dir if data_dir.exists() else resolved_root
    with suppress(OSError):
        free_bytes = int(shutil.disk_usage(probe).free)
        if free_bytes < MIN_DISK_FREE_BYTES:
            raise InstallerError(
                "DISK_SPACE_LOW",
                f"{probe} 可用空间不足 128 MiB（当前约 {free_bytes // (1024 * 1024)} MiB），请清理空间后再试。",
            )
        if free_bytes < RECOMMENDED_DISK_FREE_BYTES:
            log_warn(f"{probe} 可用空间偏低（当前约 {free_bytes // (1024 * 1024)} MiB），建议保留至少 256 MiB。")


def inspect_existing_hub(resolved_root: Path, expected_official_fp: str) -> dict[str, Any]:
    hub_base = _safe_target(resolved_root, HUB_BASE_POSIX)
    anchor_path = _safe_target(resolved_root, TRUST_ANCHOR_POSIX)
    if anchor_path.exists() or anchor_path.is_symlink():
        actual_fp = public_key_der_sha256(anchor_path)
        if actual_fp != expected_official_fp:
            raise InstallerError(
                "NON_OFFICIAL_TRUST_ANCHOR",
                "检测到当前设备已固定了非官方发行公钥（例如自建签名目录部署）。为防止信任身份冲突，"
                "一键脚本已停止操作；请使用原自建目录手动执行 scripts/deploy.sh upgrade。",
            )

    current_dir = _safe_hub_current_target(resolved_root)
    entry_json = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/native-entry.json")
    installed = current_dir.is_dir() and entry_json.is_file()
    installed_version: str | None = None
    if installed:
        ver_file = current_dir / "hub" / "VERSION"
        if ver_file.is_file() and not ver_file.is_symlink():
            with suppress(OSError, ValueError):
                raw_ver = ver_file.read_text(encoding="ascii").strip()
                parse_version(raw_ver)
                installed_version = raw_ver
        if installed_version is None:
            with suppress(OSError, ValueError, KeyError, TypeError, InstallerError):
                entry = json.loads(_read_regular_file(entry_json, max_bytes=256 * 1024).decode("utf-8"))
                raw_ver = str(entry["info"]["version"]).strip()
                parse_version(raw_ver)
                installed_version = raw_ver

    return {
        "installed": installed,
        "installedVersion": installed_version,
        "hasDeployScript": (current_dir / "scripts" / "deploy.sh").is_file(),
        "hubBase": hub_base,
        "currentDir": current_dir,
    }


def has_existing_lan_password(resolved_root: Path) -> bool:
    auth_path = _safe_target(resolved_root, f"{HUB_BASE_POSIX}/security/lan-auth.json")
    if not auth_path.exists():
        return False
    try:
        raw = _read_regular_file(auth_path, max_bytes=64 * 1024)
        loaded = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, InstallerError):
        return False
    if not isinstance(loaded, dict):
        return False
    required = {"passwordHashHex", "passwordSaltHex"}
    allowed = {"passwordHashHex", "passwordSaltHex", "sessionEpoch", "recordSha256"}
    if not required.issubset(loaded.keys()) or not set(loaded.keys()).issubset(allowed):
        return False
    pw_hash = loaded.get("passwordHashHex")
    pw_salt = loaded.get("passwordSaltHex")
    epoch = loaded.get("sessionEpoch", 0)
    if not isinstance(pw_hash, str) or not isinstance(pw_salt, str):
        return False
    if len(pw_hash) != 64 or type(epoch) is not int or epoch < 0:
        return False
    try:
        if len(bytes.fromhex(pw_hash)) != 32 or len(bytes.fromhex(pw_salt)) < 16:
            return False
    except ValueError:
        return False
    if "recordSha256" in loaded:
        expected = hashlib.sha256(
            json.dumps([pw_hash.lower(), pw_salt, epoch], separators=(",", ":")).encode("ascii")
        ).hexdigest()
        if loaded["recordSha256"] != expected:
            return False
    return True


def detect_owner_candidates(resolved_root: Path) -> tuple[str | None, list[str]]:
    installed_uid: str | None = None
    for rel, key_path in (
        (f"{HUB_BASE_POSIX}/native-access.json", ("user_id",)),
        (f"{HUB_BASE_POSIX}/native-entry.json", ("info", "user_id")),
    ):
        target = resolved_root / rel.lstrip("/")
        if target.is_file() and not target.is_symlink():
            with suppress(OSError, ValueError, TypeError, InstallerError):
                obj = json.loads(_read_regular_file(target, max_bytes=256 * 1024).decode("utf-8"))
                val: Any = obj
                for k in key_path:
                    val = val.get(k) if isinstance(val, dict) else None
                if isinstance(val, str) and USER_ID_RE.fullmatch(val.strip()):
                    installed_uid = normalize_user_id(val)
                    break

    plugin_dir = resolved_root / "data" / "plugin"
    candidates: list[str] = []
    if plugin_dir.is_dir() and not plugin_dir.is_symlink():
        for entry in sorted(plugin_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_file():
                continue
            m = LIST_FILENAME_RE.fullmatch(entry.name)
            if m:
                candidates.append(f"u{m.group(1)}")
    candidates.sort(key=lambda uid: (int(uid[1:]), uid))
    return installed_uid, candidates


@dataclass
class InteractiveTerminal:
    read_line: Callable[[], str]
    read_secret: Callable[[str], str]
    write: Callable[[str], None]
    close: Callable[[], None]


def open_interactive_terminal() -> InteractiveTerminal | None:
    try:
        stdin_fd = _ORIG_STDIN_FD if _ORIG_STDIN_FD is not None else sys.stdin.fileno()
        if os.isatty(stdin_fd):
            dup_fd = os.dup(stdin_fd)
            stream = os.fdopen(dup_fd, "rb", buffering=0)
            return _wrap_tty_stream(dup_fd, stream, sys.stderr)
    except (OSError, ValueError):
        pass

    if os.name == "nt":
        return None
    try:
        tty_fd = os.open("/dev/tty", os.O_RDWR)
    except OSError:
        return None
    reader = os.fdopen(tty_fd, "rb", buffering=0, closefd=False)
    writer = os.fdopen(tty_fd, "w", encoding="utf-8", errors="replace", closefd=False)

    def _close() -> None:
        with suppress(OSError):
            reader.close()
        with suppress(OSError):
            writer.close()
        with suppress(OSError):
            os.close(tty_fd)

    return _wrap_tty_stream(tty_fd, reader, writer, closer=_close)


@contextmanager
def _unwind_on_sigterm() -> Iterator[None]:
    """Let the terminal cleanup run on SIGTERM, respecting existing signal handlers."""
    if threading.current_thread() is not threading.main_thread() or signal.getsignal(signal.SIGTERM) != signal.SIG_DFL:
        yield
        return

    def terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    previous = signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def _wrap_tty_stream(
    fd: int,
    reader: BinaryIO,
    writer: Any,
    *,
    closer: Callable[[], None] | None = None,
) -> InteractiveTerminal:
    def _write(msg: str) -> None:
        writer.write(msg)
        writer.flush()

    def _read_line() -> str:
        # Invalid bytes must count as invalid input, never as an empty/default answer.
        return reader.readline().decode("utf-8", errors="replace")

    def _read_secret(prompt: str) -> str:
        if termios is None or not os.isatty(fd):
            raise InstallerError(
                "LAN_PASSWORD_REQUIRED",
                "当前终端无法关闭回显。请使用支持隐藏输入的 SSH 终端，或保存脚本后通过 --lan-password-stdin 提供密码。",
            )
        flags = termios.TCSAFLUSH | getattr(termios, "TCSASOFT", 0)
        with _unwind_on_sigterm():
            restore = False
            try:
                old_attrs = termios.tcgetattr(fd)
                new_attrs = list(old_attrs)
                new_attrs[3] &= ~termios.ECHO
                # A signal can arrive as soon as tcsetattr changes the terminal.
                restore = True
                termios.tcsetattr(fd, flags, new_attrs)
            except termios.error as exc:
                restore = False
                raise InstallerError("LAN_PASSWORD_REQUIRED", "无法关闭终端回显，已取消安装。") from exc
            else:
                _write(prompt)
                line = reader.readline()
            finally:
                if restore:
                    try:
                        termios.tcsetattr(fd, flags, old_attrs)
                    except termios.error as exc:
                        raise InstallerError(
                            "LAN_PASSWORD_REQUIRED", "无法恢复终端回显，本次未保存密码。请在终端执行 reset 后重试。",
                        ) from exc
                    finally:
                        with suppress(OSError):
                            _write("\n")
        if not line:
            raise EOFError("EOF reading password from terminal")
        try:
            return line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError as exc:
            raise InstallerError("LAN_PASSWORD_REQUIRED", PASSWORD_ENCODING_ERROR) from exc

    def _close() -> None:
        if closer is not None:
            closer()
        else:
            with suppress(OSError):
                reader.close()

    return InteractiveTerminal(
        read_line=_read_line,
        read_secret=_read_secret,
        write=_write,
        close=_close,
    )


def resolve_owner_id(
    resolved_root: Path,
    explicit_user_id: str | None,
    tty: InteractiveTerminal | None,
) -> str:
    if explicit_user_id is not None:
        return normalize_user_id(explicit_user_id)

    installed_uid, candidates = detect_owner_candidates(resolved_root)
    if installed_uid is not None:
        log_info(f"检测到已绑定的机主账号：{installed_uid}")
        return installed_uid

    if len(candidates) == 1:
        uid = candidates[0]
        log_info(f"已自动识别机主账号：{uid}")
        return uid

    if len(candidates) > 1:
        if tty is None:
            raise InstallerError(
                "AMBIGUOUS_USER_ID",
                f"在 /data/plugin/ 下发现多个用户账号：{', '.join(candidates)}。"
                "请使用 --user-id <账号ID> 指定机主账号（例如 curl ... | sh -s -- --user-id u10001）。",
            )
        tty.write("\n检测到多个 NAS 用户登记文件，请选择机主账号：\n")
        for idx, uid in enumerate(candidates, start=1):
            pool_hint = "（存在数据池目录）" if (resolved_root / "nas" / "pool0" / uid / "data").is_dir() else ""
            tty.write(f"  [{idx}] {uid}{pool_hint}\n")
        while True:
            tty.write(f"请输入序号 [1-{len(candidates)}]（默认 1）：")
            try:
                raw = tty.read_line()
            except KeyboardInterrupt as exc:
                raise InstallerError("USER_ID_CANCELLED", "已取消安装。") from exc
            if raw == "":
                raise InstallerError("USER_ID_CANCELLED", "未能读取账号选择，已取消安装。")
            choice = raw.strip() or "1"
            if choice.isdigit():
                num = int(choice)
                if 1 <= num <= len(candidates):
                    return candidates[num - 1]
            if USER_ID_RE.fullmatch(choice):
                norm = normalize_user_id(choice)
                if norm in candidates:
                    return norm
            tty.write("输入无效，请输入列表中的序号或完整账号 ID。\n")

    if tty is None:
        raise InstallerError(
            "USER_ID_REQUIRED",
            "未能自动探测到机主账号（未找到 /data/plugin/u*.list）。请传入 --user-id <账号ID> 重试。",
        )
    tty.write("\n未在 /data/plugin/ 下找到 u*.list 登记文件。\n")
    while True:
        tty.write("请输入机主账号 ID（例如 u10001）：")
        try:
            raw = tty.read_line()
        except KeyboardInterrupt as exc:
            raise InstallerError("USER_ID_CANCELLED", "已取消安装。") from exc
        if raw == "":
            raise InstallerError("USER_ID_CANCELLED", "未能读取机主账号，已取消安装。")
        try:
            return normalize_user_id(raw)
        except InstallerError as exc:
            tty.write(f"{exc}\n")


def prompt_initial_password(tty: InteractiveTerminal, *, max_attempts: int = MAX_PASSWORD_ATTEMPTS) -> str:
    intro = "\n首次安装需设置局域网管理密码（至少 12 个字符，输入时不回显）：\n"
    for attempt in range(1, max_attempts + 1):
        remaining = max_attempts - attempt
        try:
            pw1 = tty.read_secret(intro + "请输入局域网管理密码：")
        except (EOFError, KeyboardInterrupt) as exc:
            raise InstallerError("PASSWORD_INPUT_CANCELLED", "未能从终端读取管理密码，已取消安装。") from exc
        if len(pw1.strip()) < MIN_PASSWORD_LENGTH:
            if remaining > 0:
                intro = f"密码长度不足 12 个字符，请重新输入（还可重试 {remaining} 次）。\n"
                continue
            raise InstallerError("WEAK_PASSWORD", "连续多次输入的管理密码少于 12 个字符，已取消安装。")
        try:
            pw2 = tty.read_secret("再次输入局域网管理密码：")
        except (EOFError, KeyboardInterrupt) as exc:
            raise InstallerError("PASSWORD_INPUT_CANCELLED", "未能从终端读取确认密码，已取消安装。") from exc
        if pw1 != pw2:
            if remaining > 0:
                intro = f"两次输入的管理密码不一致，请重新输入（还可重试 {remaining} 次）。\n"
                continue
            raise InstallerError("PASSWORD_MISMATCH", "连续多次输入的管理密码不一致，已取消安装。")
        return pw1
    raise InstallerError("PASSWORD_INPUT_CANCELLED", "未能设置管理密码，已取消安装。")


def read_password_from_stdin() -> str:
    try:
        stdin_is_tty = os.isatty(_ORIG_STDIN_FD) if _ORIG_STDIN_FD is not None else sys.stdin.isatty()
        if stdin_is_tty:
            raise InstallerError(
                "LAN_PASSWORD_REQUIRED",
                "交互终端请去掉 --lan-password-stdin，按提示输入密码。此参数仅用于管道或文件重定向。",
            )
        if _ORIG_STDIN_FD is not None:
            with os.fdopen(os.dup(_ORIG_STDIN_FD), "rb") as handle:
                line = handle.readline().decode("utf-8")
        else:
            line = sys.stdin.readline()
            line.encode("utf-8")  # Reject surrogateescaped bytes from Python's stdin.
    except UnicodeError as exc:
        raise InstallerError("LAN_PASSWORD_REQUIRED", PASSWORD_ENCODING_ERROR) from exc
    except OSError as exc:
        raise InstallerError("LAN_PASSWORD_REQUIRED", f"无法从标准输入读取密码：{exc}") from exc
    if not line:
        raise InstallerError(
            "LAN_PASSWORD_REQUIRED",
            "未从标准输入读到密码。使用 curl | sh 时请直接按提示输入，自动安装请先保存脚本再从标准输入传入密码。",
        )
    pw = line.rstrip("\r\n")
    if len(pw.strip()) < MIN_PASSWORD_LENGTH:
        raise InstallerError("WEAK_PASSWORD", "从标准输入读取的管理密码少于 12 个字符或为空。")
    return pw


def _confirm_repair(tty: InteractiveTerminal, version: str) -> bool:
    tty.write(f"\n本机已安装目标版本 Hub v{version}。是否执行一次修复检查（保留已装插件与所有数据）？[y/N] ")
    try:
        ans = tty.read_line()
    except (EOFError, KeyboardInterrupt):
        return False
    return ans.strip().lower() in ("y", "yes")


def _augmented_posix_path(current_path: str | None) -> str:
    parts = [p for p in (current_path or "").split(":") if p]
    for item in STANDARD_POSIX_PATH_DIRS:
        if item not in parts:
            parts.append(item)
    return ":".join(parts)


def _invoke_deploy_script(
    deploy_sh: Path,
    args: Sequence[str],
    *,
    password_stdin: str | None = None,
) -> dict[str, Any]:
    sh_bin = find_sh()
    cmd = [sh_bin, str(deploy_sh), *args, "--json"]
    run_kwargs: dict[str, Any] = {}
    if os.name != "nt":
        # Older releases start Python without -I. Keep SSH Python settings out of
        # that interpreter too, and match the UTF-8 password and JSON streams.
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
        env.update(PYTHONNOUSERSITE="1", PYTHONUTF8="1")
        env["PATH"] = _augmented_posix_path(env.get("PATH"))
        run_kwargs["env"] = env
    proc = subprocess.run(
        cmd,
        input=f"{password_stdin}\n" if password_stdin is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **run_kwargs,
    )
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    payload: dict[str, Any] = {}
    if stdout:
        with suppress(json.JSONDecodeError):
            payload = json.loads(stdout.splitlines()[-1])
    if proc.returncode != 0 or payload.get("ok") is False:
        err_code = payload.get("errorCode") or f"EXIT_{proc.returncode}"
        err_msg = payload.get("error") or stderr or stdout or f"部署脚本退出码 {proc.returncode}"
        raise InstallerError("DEPLOY_FAILED", f"部署失败 [{err_code}]：{err_msg}", exit_code=proc.returncode or 1)
    return payload


def detect_lan_ipv4_addresses() -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()
    ip_bin = next((p for p in ("/usr/sbin/ip", "/sbin/ip", shutil.which("ip")) if p and Path(p).is_file()), None)
    if ip_bin:
        res = subprocess.run([ip_bin, "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    iface = parts[1].rstrip(":")
                    if iface == "docker0" or iface.startswith(("veth", "br-")):
                        continue
                    ip_str = parts[3].split("/", 1)[0]
                    with suppress(ValueError):
                        addr = ipaddress.ip_address(ip_str)
                        if not addr.is_loopback and not addr.is_link_local and ip_str not in seen:
                            seen.add(ip_str)
                            ips.append(ip_str)
    if not ips:
        for target in ("223.5.5.5", "1.1.1.1"):
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.connect((target, 80))
                candidate = sock.getsockname()[0]
                addr = ipaddress.ip_address(candidate)
                if not addr.is_loopback and not addr.is_link_local and candidate not in seen:
                    seen.add(candidate)
                    ips.append(candidate)
                    break
            except OSError:
                continue
            finally:
                if sock is not None:
                    with suppress(OSError):
                        sock.close()
    return ips


def read_lan_cert_fingerprint(resolved_root: Path) -> str | None:
    cert_path = resolved_root / LAN_CERT_POSIX.lstrip("/")
    if cert_path.is_symlink() or not cert_path.is_file():
        return None
    try:
        openssl = find_openssl()
    except InstallerError:
        return None
    res = subprocess.run(
        [openssl, "x509", "-in", str(cert_path), "-noout", "-fingerprint", "-sha256"],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        return None
    line = (res.stdout or "").strip()
    return line.split("=", 1)[1].strip() if "=" in line else (line or None)


def print_completion_summary(
    *,
    action: str,
    version: str | None,
    owner_id: str,
    resolved_root: Path,
    isolated_root: bool,
) -> None:
    action_label = {
        "install": "安装完成",
        "upgrade": "升级完成",
        "repair": "修复完成",
        "up_to_date": "已是最新版本",
    }.get(action, "操作完成")
    ver_text = f"v{version}" if version else "当前版本"
    lan_ips = [] if isolated_root else detect_lan_ipv4_addresses()
    cert_fp = read_lan_cert_fingerprint(resolved_root)

    print("", flush=True)
    print("==================================================", flush=True)
    print(f"{action_label}！小米 NAS 社区插件市场已就绪", flush=True)
    print(f"- Hub 版本：{ver_text}（机主账号：{owner_id}）", flush=True)
    if lan_ips:
        for ip_addr in lan_ips:
            print(f"- 局域网管理面板：https://{ip_addr}:18443", flush=True)
    else:
        print("- 局域网管理面板：https://<NAS内网IP>:18443", flush=True)
    if cert_fp:
        print(f"- 本机 HTTPS 证书 SHA-256 指纹：{cert_fp}", flush=True)
        print("  （首次用浏览器访问遇到证书提示时，核对上方指纹一致后放行即可）", flush=True)
    else:
        print("- 首次用浏览器访问遇到证书提示时，请核对本机 HTTPS 证书指纹后放行。", flush=True)
    print("- 也可直接打开小米智能存储客户端（登录机主账号），点击「社区插件市场」进入。", flush=True)
    print("- 进入市场后即可按需点击安装各款第一方插件。", flush=True)
    print("==================================================", flush=True)


def run_installer(
    args: argparse.Namespace,
    *,
    opener: Callable[..., Any] = open_release_url,
    tty_factory: Callable[[], InteractiveTerminal | None] = open_interactive_terminal,
    deploy_runner: Callable[..., dict[str, Any]] = _invoke_deploy_script,
) -> int:
    resolved_root, isolated_root = _validate_root(args.root)
    run_host_prechecks(resolved_root, isolated_root)

    expected_fp = OFFICIAL_PUBLIC_KEY_SHA256
    if args.public_key_sha256:
        supplied_fp = normalize_sha256_arg(args.public_key_sha256)
        if supplied_fp != OFFICIAL_PUBLIC_KEY_SHA256:
            raise InstallerError(
                "PUBLIC_KEY_FINGERPRINT_MISMATCH",
                "传入的 --public-key-sha256 与本脚本内置的官方发行公钥指纹不符。",
            )
        expected_fp = supplied_fp

    with tempfile.TemporaryDirectory(prefix="xmhub-key-") as key_tmp:
        official_pub_key = Path(key_tmp) / "official-release.pub"
        official_pub_key.write_text(OFFICIAL_PUBLIC_KEY_PEM, encoding="ascii")
        actual_fp = public_key_der_sha256(official_pub_key)
        if actual_fp != expected_fp:
            raise InstallerError("TRUST_ANCHOR_INVALID", "内置官方发行公钥自检失败，已停止安装。")

        existing = inspect_existing_hub(resolved_root, expected_fp)
        tty = tty_factory()
        try:
            owner_id = resolve_owner_id(resolved_root, args.user_id, tty)
            mirrors = fetch_official_github_mirrors(official_pub_key, channel=args.channel, opener=opener)
            release = resolve_target_release(
                official_pub_key,
                requested_version=args.version,
                channel=args.channel,
                mirrors=mirrors,
                opener=opener,
            )
            target_version = release["version"]

            action = "install"
            if existing["installed"]:
                installed_ver_str = existing["installedVersion"]
                if installed_ver_str is not None:
                    cmp_installed = parse_version(installed_ver_str)
                    cmp_target = parse_version(target_version)
                    if cmp_installed > cmp_target:
                        raise InstallerError(
                            "DOWNGRADE_NOT_SUPPORTED",
                            f"本机已安装 Hub v{installed_ver_str}，高于目标版本 v{target_version}，不支持降级。",
                        )
                    if cmp_installed == cmp_target:
                        if args.repair:
                            action = "repair"
                        elif tty is not None and _confirm_repair(tty, target_version):
                            action = "repair"
                        else:
                            log_info(f"本机已安装目标版本 Hub v{target_version}，无需重复安装。")
                            if not args.dry_run:
                                print_completion_summary(
                                    action="up_to_date",
                                    version=target_version,
                                    owner_id=owner_id,
                                    resolved_root=resolved_root,
                                    isolated_root=isolated_root,
                                )
                            return 0
                    else:
                        log_info(f"检测到本机已安装 Hub v{installed_ver_str}，将升级到 v{target_version}（保留插件与配置）。")
                        action = "upgrade"
                else:
                    log_info(f"检测到本机已安装 Hub，将升级到 v{target_version}（保留插件与配置）。")
                    action = "upgrade"

            if action == "repair" and existing["hasDeployScript"]:
                installed_deploy_sh = existing["currentDir"] / "scripts" / "deploy.sh"
                deploy_args: list[str] = ["repair", "--user-id", owner_id]
                if isolated_root:
                    deploy_args.extend(["--root", str(resolved_root)])
                if args.no_system and not isolated_root:
                    deploy_args.append("--no-system")
                if args.dry_run:
                    deploy_args.append("--dry-run")
                log_info("正在执行修复检查与入口重建…")
                deploy_runner(installed_deploy_sh, deploy_args)
                if args.dry_run:
                    log_info("预演（--dry-run）完成，未写入任何设备改动。")
                else:
                    print_completion_summary(
                        action="repair",
                        version=target_version,
                        owner_id=owner_id,
                        resolved_root=resolved_root,
                        isolated_root=isolated_root,
                    )
                return 0

            data_dir = resolved_root / "data"
            created_data_dir = not data_dir.exists()
            data_dir.mkdir(parents=True, exist_ok=True)
            work_dir = Path(tempfile.mkdtemp(prefix="xmhub-install.", dir=data_dir))
            try:
                archive_path = download_and_verify_bootstrap(
                    release,
                    official_pub_key,
                    work_dir,
                    channel=args.channel,
                    mirrors=mirrors,
                    opener=opener,
                )
                log_info("正在安全解压安装包…")
                stage_dir = safe_extract_bootstrap(archive_path, work_dir / "xmhub-deploy")

                password_for_deploy: str | None = None
                if action == "install" and not args.dry_run and not has_existing_lan_password(resolved_root):
                    if args.lan_password_stdin:
                        password_for_deploy = read_password_from_stdin()
                    elif tty is not None:
                        password_for_deploy = prompt_initial_password(tty)
                    else:
                        raise InstallerError(
                            "LAN_PASSWORD_REQUIRED",
                            "当前没有交互终端，无法设置局域网管理密码。请在交互式 root SSH 终端执行，"
                            "或先保存脚本，再用 sh install.sh --lan-password-stdin 从文件或管道读取密码。",
                        )

                deploy_args = [action, "--user-id", owner_id]
                if action in ("install", "upgrade"):
                    deploy_args.extend(["--catalog", str(stage_dir / "catalog")])
                if isolated_root:
                    deploy_args.extend(["--root", str(resolved_root)])
                if args.no_system and not isolated_root:
                    deploy_args.append("--no-system")
                if args.dry_run:
                    deploy_args.append("--dry-run")
                if password_for_deploy is not None:
                    deploy_args.append("--lan-password-stdin")

                log_info("正在执行部署与服务健康检查…")
                deploy_runner(stage_dir / "scripts" / "deploy.sh", deploy_args, password_stdin=password_for_deploy)

                if args.dry_run:
                    log_info(f"预演（--dry-run）完成：action={action} version=v{target_version} userId={owner_id}，未写入设备。")
                else:
                    print_completion_summary(
                        action=action,
                        version=target_version,
                        owner_id=owner_id,
                        resolved_root=resolved_root,
                        isolated_root=isolated_root,
                    )
                return 0
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
                if created_data_dir and args.dry_run:
                    with suppress(OSError):
                        data_dir.rmdir()
        finally:
            if tty is not None:
                tty.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="install.sh",
        description="小米 NAS 社区插件市场（Xiaomi NAS Plugin Hub）一键在线安装与升级引导工具",
    )
    parser.add_argument("--user-id", default=None, help="显式指定机主账号 ID（例如 u10001），省略时自动识别")
    parser.add_argument("--version", default=None, help="安装指定的 Hub 稳定版号（例如 1.4.1 或 v1.4.1）")
    parser.add_argument(
        "--channel",
        choices=("auto", "cnb", "github"),
        default="auto",
        help="下载来源偏好：auto（默认自动择优 CNB/加速源/GitHub）、cnb 或 github",
    )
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
