"""Shared zero-trust backend security primitives for Xiaomi NAS Plugin Hub.

Implements the enforceable engineering controls from docs/SECURITY_ARCHITECTURE.md:
- Descriptor-verified regular file I/O (O_NOFOLLOW + fstat) and 0600 atomic JSON persistence.
- Owner-scoped external data pool sandbox (/nas/pool0/<owner>/data) blocking system partition and firmware backup directory access.
- Domain-separated HMAC session signing, bounded/persistent revocation, and entry-bound sessions.
- Monotonic-clock sliding-window login rate limiting and PBKDF2 credential verification.
- Reusable ZeroTrustPluginHTTPServer / ZeroTrustPluginRequestHandler with health_only TCP isolation.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import ssl
import stat
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler
from pathlib import Path, PurePosixPath
from typing import Any
from collections.abc import Callable
from urllib.parse import unquote, urlparse

try:
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None  # type: ignore[assignment]

from shared.plugin_runtime.atomic_io import (
    atomic_write_private_bytes as _shared_atomic_write_private_bytes,
    atomic_write_private_json as _shared_atomic_write_private_json,
)
from shared.plugin_runtime.cli_runner import (
    load_native_access_and_proxy_token as _shared_load_native_access_and_proxy_token,
    sigterm_shutdown_context as sigterm_shutdown_context,
)
from shared.plugin_runtime.http_server import (
    DEFAULT_CSP as DEFAULT_CSP,
    NON_ADMIN_ROLES as NON_ADMIN_ROLES,
    ORIGIN_SCHEME_RE as ORIGIN_SCHEME_RE,
    SharedPluginHTTPServer,
    SharedPluginRequestHandlerMixin,
    account_in_admin_users as account_in_admin_users,
    check_mutation_origin_headers as check_mutation_origin_headers,
    extract_cookie_value as extract_cookie_value,
    is_authorized_admin_dn as is_authorized_admin_dn,
    normalize_admin_users as normalize_admin_users,
    prepare_unix_socket_path as prepare_unix_socket_path,
    read_stream_with_deadline as read_stream_with_deadline,
    reject_overloaded_http_request as reject_overloaded_http_request,
    resolve_socket_gid as resolve_socket_gid,
    validate_http_header_part as validate_http_header_part,
)
from shared.plugin_runtime.logging_helpers import (
    log_event as _log_event,
    sanitize_route_path as _sanitize_route_path,
)
from shared.plugin_runtime.transport import (
    IPV4_THIS_NETWORK as IPV4_THIS_NETWORK,
    IPV6_COMPAT_NETWORK as IPV6_COMPAT_NETWORK,
    IPV6_LOCAL_NAT64_NETWORK as IPV6_LOCAL_NAT64_NETWORK,
    is_forbidden_ssrf_ip as is_forbidden_ssrf_ip,
    unwrap_ip_addresses as unwrap_ip_addresses,
)

from . import http_delivery


RESERVED_INTERNAL_DIR_NAMES = frozenset({".xiaomi-pcbackup-staging", ".xiaomi-plugin-hub-staging"})
MAX_SUBFOLDER_NAME_CHARS = 120
MAX_SUBFOLDER_NAME_UTF8_BYTES = 255
WINDOWS_RESERVED_DEVICE_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(10)),
        *(f"LPT{i}" for i in range(10)),
        "COM¹",
        "COM²",
        "COM³",
        "LPT¹",
        "LPT²",
        "LPT³",
    }
)
WINDOWS_FORBIDDEN_NAME_CHARS_RE = re.compile(r'[<>:"|?*]')
FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]"
)

FORBIDDEN_SYSTEM_PREFIXES = (
    "/etc",
    "/usr",
    "/var",
    "/root",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/tmp",
    "/boot",
    "/lib",
    "/lib64",
    "/bin",
    "/sbin",
    "/data/docker",
    "/data/plugin",
)
SAFE_SUBFOLDER_NAME_RE = re.compile(r'^[^/\x00-\x1f\x7f\\<>:"|?*]{1,120}$')


class SecurityBoundaryError(RuntimeError):
    """Structured error raised when a request violates a security boundary."""

    def __init__(self, code: str, message: str, status: int = int(HTTPStatus.FORBIDDEN)) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def validate_subfolder_name(name: str, *, check_reserved_internal: bool = True) -> str:
    """Validate a single-segment directory name for Linux and Windows/SMB compatibility."""
    if not isinstance(name, str):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称必须为字符串",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not name or not name.strip():
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能为空或仅包含空白字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    if check_reserved_internal and name in RESERVED_INTERNAL_DIR_NAMES:
        raise SecurityBoundaryError(
            "RESERVED_INTERNAL_DIR_DENIED",
            "禁止创建受保护的插件内部暂存目录",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "/" in name or "\\" in name:
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能包含路径分隔符（/ 或 \\）",
            int(HTTPStatus.BAD_REQUEST),
        )
    if FORBIDDEN_CONTROL_OR_INVISIBLE_NAME_RE.search(name):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能包含控制字符或不可见特殊字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    if WINDOWS_FORBIDDEN_NAME_CHARS_RE.search(name):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            '新建子目录名称不能包含 Windows 非法字符（< > : " | ? *）',
            int(HTTPStatus.BAD_REQUEST),
        )
    if name in (".", ".."):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能为 . 或 ..",
            int(HTTPStatus.BAD_REQUEST),
        )
    if name.startswith("."):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能以点号（.）开头创建隐藏目录",
            int(HTTPStatus.BAD_REQUEST),
        )
    if name[0].isspace():
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能以空格开头",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        utf8_bytes_len = len(name.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称包含无效的 Unicode 字符",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if len(name) > MAX_SUBFOLDER_NAME_CHARS or utf8_bytes_len > MAX_SUBFOLDER_NAME_UTF8_BYTES:
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称过长（最多 120 个字符且 UTF-8 不超过 255 字节）",
            int(HTTPStatus.BAD_REQUEST),
        )
    dot_idx = name.find(".")
    raw_stem = name if dot_idx == -1 else name[:dot_idx]
    if raw_stem.rstrip().upper() in WINDOWS_RESERVED_DEVICE_NAMES:
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能使用 Windows 系统保留设备名（如 CON、PRN、AUX、NUL、COM1–COM9、LPT1–LPT9）",
            int(HTTPStatus.BAD_REQUEST),
        )
    if name[-1].isspace() or name.endswith("."):
        raise SecurityBoundaryError(
            "INVALID_SUBFOLDER_NAME",
            "新建子目录名称不能以空格或点号（.）结尾",
            int(HTTPStatus.BAD_REQUEST),
        )
    return name


# ============================================================================
# 1. Descriptor-Safe File Store & Atomic Persistence (Dimension 4 §1 & §3)
# ============================================================================


def ensure_private_dir(dir_path: Path, mode: int = 0o700) -> Path:
    """Create and verify a real (non-symlink) directory with private permissions."""
    missing: list[Path] = []
    curr = dir_path
    while True:
        try:
            lst = os.lstat(curr)
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_DIRECTORY_DENIED",
                    "安全存储目录不允许使用符号链接",
                )
            if not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "INVALID_STATE_DIRECTORY",
                    "安全存储目标不是有效目录",
                )
            break
        except NotADirectoryError as exc:
            raise SecurityBoundaryError(
                "INVALID_STATE_DIRECTORY",
                "安全存储上级路径不是有效目录",
            ) from exc
        except FileNotFoundError:
            missing.append(curr)
            if curr.parent == curr:
                break
            curr = curr.parent

    for new_dir in reversed(missing):
        new_dir.mkdir(mode=mode, exist_ok=True)
        lst_created = os.lstat(new_dir)
        if stat.S_ISLNK(lst_created.st_mode) or not stat.S_ISDIR(lst_created.st_mode):
            raise SecurityBoundaryError(
                "SYMLINK_DIRECTORY_DENIED",
                "安全存储目录校验未通过",
            )
        try:
            os.chmod(new_dir, mode)
        except OSError:
            pass

    try:
        os.chmod(dir_path, mode)
    except OSError:
        pass
    return dir_path


def leaf_certificate_sha256(pem_text: str) -> str:
    """Match SSLContext.load_cert_chain: pin the first certificate, not the chain."""
    start = pem_text.index("-----BEGIN CERTIFICATE-----")
    end = pem_text.index("-----END CERTIFICATE-----", start) + len("-----END CERTIFICATE-----")
    der_bytes = ssl.PEM_cert_to_DER_cert(pem_text[start:end])
    return hashlib.sha256(der_bytes).hexdigest()


def read_regular_file_bytes(path: Path, max_bytes: int = 1024 * 1024) -> bytes:
    """Safely read a regular non-symlink, non-hardlinked file using O_NOFOLLOW + fstat."""
    lst = os.lstat(path)
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise SecurityBoundaryError("NON_REGULAR_FILE", "拒绝读取非常规文件或符号链接")
    if os.name != "nt" and lst.st_nlink != 1:
        raise SecurityBoundaryError("HARDLINK_FILE_DENIED", "拒绝读取存在额外硬链接的敏感文件")
    if lst.st_size > max_bytes:
        raise SecurityBoundaryError("FILE_TOO_LARGE", "敏感配置文件超出安全读取体积上限")

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(path, flags)
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise SecurityBoundaryError("NON_REGULAR_FILE", "文件描述符不是常规文件")
        if os.name != "nt" and (
            fst.st_nlink != 1 or fst.st_ino != lst.st_ino or fst.st_dev != lst.st_dev
        ):
            raise SecurityBoundaryError("TOCTOU_DETECTED", "检测到文件在打开期间发生竞态替换")
        if fst.st_size > max_bytes:
            raise SecurityBoundaryError("FILE_TOO_LARGE", "敏感配置文件超出安全读取体积上限")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining > 0:
            buf = os.read(fd, min(65536, remaining))
            if not buf:
                break
            chunks.append(buf)
            remaining -= len(buf)
        data = b"".join(chunks)
        if len(data) > max_bytes:
            raise SecurityBoundaryError("FILE_TOO_LARGE", "敏感配置文件超出安全读取体积上限")
        return data
    finally:
        os.close(fd)


def read_private_json(path: Path, default: Any = None, max_bytes: int = 1024 * 1024) -> Any:
    if not path.exists() and not path.is_symlink():
        return default
    raw = read_regular_file_bytes(path, max_bytes=max_bytes)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SecurityBoundaryError(
            "CORRUPTED_STATE_JSON",
            "敏感状态配置文件内容损坏或编码无效，系统已拒绝静默降级或覆盖",
            int(HTTPStatus.INTERNAL_SERVER_ERROR),
        ) from exc


def atomic_write_private_bytes(path: Path, payload: bytes, mode: int = 0o600) -> None:
    """Atomically write bytes via O_CREAT|O_EXCL|O_NOFOLLOW temp file + fsync + os.replace."""
    _shared_atomic_write_private_bytes(
        path,
        payload,
        mode=mode,
        ensure_parent=lambda parent: ensure_private_dir(parent, mode=0o700),
        on_non_regular=lambda _p: SecurityBoundaryError(
            "UNSAFE_TARGET_FILE",
            "拒绝覆盖符号链接或目录目标",
        ),
    )


def atomic_write_private_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    _shared_atomic_write_private_json(
        path,
        payload,
        mode=mode,
        ensure_parent=lambda parent: ensure_private_dir(parent, mode=0o700),
        on_non_regular=lambda _p: SecurityBoundaryError(
            "UNSAFE_TARGET_FILE",
            "拒绝覆盖符号链接或目录目标",
        ),
    )


def load_or_create_plugin_secret(key_file: Path) -> bytes:
    """Load or create an isolated 32-byte per-plugin HMAC secret key (0600)."""
    if key_file.exists() or key_file.is_symlink():
        raw = read_regular_file_bytes(key_file, max_bytes=4096)
        if len(raw) >= 32:
            return raw[:64]
        raise SecurityBoundaryError(
            "CORRUPTED_SECRET_KEY",
            "插件会话签名密钥文件已损坏或长度不足，系统已拒绝静默重置",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        )
    secret = secrets.token_bytes(32)
    atomic_write_private_bytes(key_file, secret, mode=0o600)
    return secret


def derive_domain_key(master_material: str | bytes, domain: str) -> bytes:
    raw = (
        master_material.encode("utf-8")
        if isinstance(master_material, str)
        else bytes(master_material)
    )
    return hmac.new(raw, f"xiaomi-nas-plugin-hub:{domain}:v1".encode("utf-8"), hashlib.sha256).digest()


def load_native_access_and_proxy_token(
    *,
    native_access_file: Path | None,
    proxy_token_file: Path | None,
    owner_uid: str,
    optional_native_access: bool = False,
) -> tuple[set[str] | None, str | None]:
    return _shared_load_native_access_and_proxy_token(
        native_access_file=native_access_file,
        proxy_token_file=proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=optional_native_access,
        file_reader=lambda p, m: read_regular_file_bytes(p, max_bytes=m),
    )


# ============================================================================
# 2. Owner-Scoped External Data Pool Sandbox (Dimension 4 §2)
# ============================================================================


def resolve_data_owner_ids(data_root: Path) -> tuple[int, int] | None:
    """Resolve the NAS login that owns user files. The sticky data root belongs to nassys."""
    if pwd is None:
        return None
    try:
        account = pwd.getpwnam(data_root.parent.name)
        root = data_root.lstat()
    except (KeyError, OSError):
        return None
    if stat.S_ISDIR(root.st_mode) and account.pw_uid > 0 and account.pw_gid == root.st_gid > 0:
        return account.pw_uid, account.pw_gid
    return None


def resolve_data_owner_identity(data_root: Path) -> tuple[int, int, list[int]] | None:
    """Include the NAS login's supplementary groups needed to traverse the pool."""
    ids = resolve_data_owner_ids(data_root)
    if ids is None or pwd is None:
        return None
    uid, gid = ids
    try:
        login = pwd.getpwuid(uid)
        return uid, gid, os.getgrouplist(login.pw_name, gid)
    except (KeyError, OSError):
        return None


class DataPoolSandbox:
    """Anchors all user-configurable NAS business directories inside /nas/pool0/<owner>/data.

    On Xiaomi NAS, `/nas/pool0/<owner>/data` holds regular owner files and user-created folders,
    while `/nas/pool0/<owner>/bak` is managed by firmware RAID1 dynamic backup. Hard-blocks `..`,
    NUL bytes, Windows drive letters, symlinks escaping the owner data root, `/nas/pool0/<owner>/bak`,
    cross-owner pool directories, and any host system or plugin partition paths.
    """

    DEFAULT_MAX_POOL_RESERVE_BYTES = 256 * 1024 * 1024
    STAGING_NAMESPACE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}(?:/[A-Za-z0-9._-]{1,64})*$")

    def __init__(
        self,
        pool_mount: Path,
        owner_id: str,
        *,
        require_ready: bool = False,
        require_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        cleaned_owner = owner_id.strip()
        if not cleaned_owner or not re.fullmatch(r"u?[0-9A-Za-z_-]+", cleaned_owner):
            raise ValueError(f"Invalid owner_id for DataPoolSandbox: {owner_id!r}")
        self.owner_id = cleaned_owner if cleaned_owner.startswith("u") else f"u{cleaned_owner}"
        self.uid_num = self.owner_id.lstrip("u")
        self._raw_pool_mount = Path(os.path.abspath(os.fspath(pool_mount)))
        self.require_ready = bool(require_ready)
        self.require_mount = bool(require_mount)
        self.mount_checker = mount_checker
        self._free_space_reader = free_space_reader
        self.min_free_reserve_bytes = min_free_reserve_bytes
        self.pool_mount = self._raw_pool_mount.resolve()
        self.owner_root = self.pool_mount / self.owner_id
        self.data_root = self.owner_root / "data"
        self.backup_root = self.owner_root / "bak"

    @property
    def default_logical_root(self) -> str:
        return f"/nas/pool0/{self.owner_id}/data"

    def ensure_pool_ready(self) -> None:
        try:
            lst = os.lstat(self._raw_pool_mount)
        except OSError as exc:
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池尚未挂载或路径不存在，任务保留待执行状态",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池挂载点状态异常",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        if self.require_mount and not self.mount_checker(self._raw_pool_mount):
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池尚未完成文件系统挂载，拒绝写入挂载点底层目录",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        self.pool_mount = self._raw_pool_mount.resolve()
        self.owner_root = self.pool_mount / self.owner_id
        self.data_root = self.owner_root / "data"
        self.backup_root = self.owner_root / "bak"
        self._verify_no_symlink_escape(self.data_root)

    def is_pool_ready(self) -> bool:
        try:
            self.ensure_pool_ready()
            return True
        except SecurityBoundaryError:
            return False

    def data_owner_ids(self) -> tuple[int, int] | None:
        owner_ids = resolve_data_owner_ids(self.data_root)
        if owner_ids is None and self.require_mount and os.name == "posix":
            raise SecurityBoundaryError(
                "DATA_POOL_OWNER_UNKNOWN",
                "无法确认数据目录对应的机主账户与属组",
                int(HTTPStatus.CONFLICT),
            )
        return owner_ids

    def _assert_no_case_insensitive_conflict(self, parent_host: Path, name: str) -> None:
        try:
            parent_lst = os.lstat(parent_host)
        except OSError:
            return
        if stat.S_ISLNK(parent_lst.st_mode) or not stat.S_ISDIR(parent_lst.st_mode):
            return
        name_lower = name.lower()
        name_casefold = name.casefold()
        exact_found = False
        conflict_name: str | None = None
        try:
            with os.scandir(parent_host) as it:
                for entry in it:
                    ename = entry.name
                    if ename == name:
                        exact_found = True
                        break
                    if conflict_name is None and (
                        ename.lower() == name_lower or ename.casefold() == name_casefold
                    ):
                        conflict_name = ename
        except OSError:
            return
        if not exact_found and conflict_name is not None:
            raise SecurityBoundaryError(
                "SUBFOLDER_CASE_CONFLICT",
                f"当前目录下已存在仅大小写不同的同名项目「{conflict_name}」，为兼容 Windows/SMB 已拒绝创建",
                int(HTTPStatus.CONFLICT),
            )

    def _extract_requested_data_parts(self, raw_path: str) -> tuple[str, ...]:
        raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
        canonical_input = "/" + "/".join(raw_parts)
        for prefix in (
            f"/nas/pool0/{self.owner_id}/data",
            f"/nas/pool0/{self.uid_num}/data",
        ):
            if canonical_input == prefix:
                return ()
            if canonical_input.startswith(prefix + "/"):
                return PurePosixPath(canonical_input[len(prefix) + 1 :]).parts
        return ()

    def _mkdir_segments_below_pool(
        self,
        resolved_target: Path,
        *,
        validate_new_segments: bool = False,
        requested_data_parts: tuple[str, ...] | None = None,
    ) -> None:
        try:
            mount_lst = os.lstat(self._raw_pool_mount)
            resolved_mount_lst = os.lstat(self.pool_mount)
        except OSError as exc:
            raise SecurityBoundaryError(
                "DATA_POOL_NOT_READY",
                "外挂存储数据池挂载点状态异常",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc
        if (
            stat.S_ISLNK(mount_lst.st_mode)
            or not stat.S_ISDIR(mount_lst.st_mode)
            or stat.S_ISLNK(resolved_mount_lst.st_mode)
            or not stat.S_ISDIR(resolved_mount_lst.st_mode)
        ):
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "数据池挂载点不允许为符号链接或非常规目录",
            )
        self._verify_no_symlink_escape(resolved_target)
        try:
            resolved_target.relative_to(self.data_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "OUTSIDE_DATA_POOL",
                f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
            ) from exc
        if validate_new_segments:
            data_rel_parts = (
                requested_data_parts
                if requested_data_parts is not None
                else resolved_target.relative_to(self.data_root).parts
            )
            probe = self.data_root
            existing_prefix = True
            for seg in data_rel_parts:
                if existing_prefix:
                    next_probe = probe / seg
                    try:
                        seg_lst = os.lstat(next_probe)
                    except OSError:
                        existing_prefix = False
                    else:
                        self._assert_no_case_insensitive_conflict(probe, seg)
                        if stat.S_ISLNK(seg_lst.st_mode) or not stat.S_ISDIR(seg_lst.st_mode):
                            break
                        probe = next_probe
                        continue
                validate_subfolder_name(seg)
                self._assert_no_case_insensitive_conflict(probe, seg)
                probe = probe / seg
        # On a real mounted pool the firmware owns owner/data initialization.
        # Resolve its owner before creating *any* path components.
        if self.require_mount and os.name == "posix" and os.geteuid() == 0:
            self.data_owner_ids()
        rel_parts = resolved_target.relative_to(self.pool_mount).parts
        curr = self.pool_mount
        for seg in rel_parts:
            curr = curr / seg
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                owner_ids = None
                if os.name == "posix" and os.geteuid() == 0 and self.data_root in curr.parents:
                    owner_ids = self.data_owner_ids()
                created_here = False
                try:
                    curr.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise SecurityBoundaryError(
                        "DATA_POOL_WRITE_FAILED",
                        "无法在机主数据池中创建目标子目录",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from exc
                try:
                    lst = os.lstat(curr)
                except OSError as exc:
                    raise SecurityBoundaryError(
                        "DATA_POOL_WRITE_FAILED",
                        "创建后无法安全校验数据池子目录状态",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    ) from exc
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池子目录包含符号链接或非常规目录节点",
                    )
                if created_here:
                    if owner_ids is not None:
                        try:
                            fd = os.open(curr, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                            try:
                                os.fchmod(fd, 0o770)
                                os.fchown(fd, *owner_ids)
                            finally:
                                os.close(fd)
                        except OSError as exc:
                            with contextlib.suppress(OSError):
                                if os.path.samestat(lst, curr.lstat()):
                                    curr.rmdir()
                            raise SecurityBoundaryError(
                                "DATA_POOL_WRITE_FAILED",
                                "无法为新目录设置机主权限",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from exc
                    else:
                        try:
                            os.chmod(curr, 0o755)
                        except OSError:
                            pass
            except OSError as exc:
                raise SecurityBoundaryError(
                    "DATA_POOL_WRITE_FAILED",
                    "无法安全检查数据池子目录状态",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "数据池子目录包含符号链接或非常规目录节点",
                )
        try:
            final_data_root = self.data_root.resolve(strict=True)
            final_target = resolved_target.resolve(strict=True)
            final_target.relative_to(final_data_root)
        except (OSError, ValueError) as exc:
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "检测到数据池目标目录越界逃逸出机主数据目录",
            ) from exc

    def ensure_host_dir(
        self,
        raw_path: str,
        *,
        validate_new_segments: bool = True,
    ) -> tuple[str, Path]:
        self.normalize_logical_and_host_path(raw_path)
        self.ensure_pool_ready()
        logical, resolved = self.normalize_logical_and_host_path(raw_path)
        requested_parts = (
            self._extract_requested_data_parts(raw_path)
            if validate_new_segments
            else None
        )
        self._mkdir_segments_below_pool(
            resolved,
            validate_new_segments=validate_new_segments,
            requested_data_parts=requested_parts,
        )
        return logical, resolved

    def require_existing_host_dir(self, raw_path: str) -> tuple[str, Path]:
        self.normalize_logical_and_host_path(raw_path)
        self.ensure_pool_ready()
        logical, resolved = self.normalize_logical_and_host_path(raw_path)
        try:
            lst = os.lstat(resolved)
        except FileNotFoundError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_MISSING",
                f"NAS 源目录不存在或已被改名 ({logical})，请恢复原目录，或删除该任务后使用新目录重建",
                int(HTTPStatus.CONFLICT),
            ) from exc
        except OSError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_UNREADABLE",
                f"无法读取 NAS 源目录 ({logical})",
                int(HTTPStatus.CONFLICT),
            ) from exc
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
            raise SecurityBoundaryError(
                "SOURCE_DIR_MISSING",
                f"NAS 源路径不是有效常规目录 ({logical})",
                int(HTTPStatus.CONFLICT),
            )
        try:
            with os.scandir(resolved):
                pass
        except OSError as exc:
            raise SecurityBoundaryError(
                "SOURCE_DIR_UNREADABLE",
                f"无法读取 NAS 源目录 ({logical})，请检查并恢复读取权限，或删除该任务后使用新目录重建",
                int(HTTPStatus.CONFLICT),
            ) from exc
        return logical, resolved

    def pool_staging_dir(self, namespace: str) -> Path:
        cleaned_ns = (namespace or "").strip().strip("/")
        if (
            not cleaned_ns
            or not self.STAGING_NAMESPACE_RE.fullmatch(cleaned_ns)
            or any(seg in (".", "..") for seg in cleaned_ns.split("/"))
        ):
            raise ValueError(f"Invalid pool staging namespace: {namespace!r}")
        return self.pool_mount / ".xiaomi-plugin-hub-staging" / self.owner_id / Path(*cleaned_ns.split("/"))

    def ensure_pool_staging_dir(self, namespace: str, mode: int = 0o700) -> Path:
        self.pool_staging_dir(namespace)
        self.ensure_pool_ready()
        target = self.pool_staging_dir(namespace)
        self._verify_no_symlink_escape(target)
        staging_top = ensure_private_dir(self.pool_mount / ".xiaomi-plugin-hub-staging", mode=mode)
        curr = ensure_private_dir(staging_top / self.owner_id, mode=mode)
        cleaned_ns = namespace.strip().strip("/")
        for seg in cleaned_ns.split("/"):
            curr = ensure_private_dir(curr / seg, mode=mode)
        return curr

    def ensure_staging_dir(self, namespace: str, mode: int = 0o700) -> Path:
        """Create and return an owner-private staging directory on the external data pool (never /data eMMC)."""
        return self.ensure_pool_staging_dir(namespace, mode=mode)

    def _query_pool_space(self) -> tuple[int, int] | None:
        probe = self.owner_root
        while not probe.exists() and probe.parent != probe:
            probe = probe.parent
        if self._free_space_reader is not None:
            return self._free_space_reader(probe)
        try:
            usage = shutil.disk_usage(probe)
            return int(usage.total), int(usage.free)
        except OSError:
            return None

    def assert_pool_space_available(self, needed_bytes: int = 0) -> None:
        """Guard against exhausting the external pool during large uploads/downloads."""
        space = self._query_pool_space()
        if space is None:
            return
        total_bytes, free_bytes = space
        reserve = (
            max(0, int(self.min_free_reserve_bytes))
            if self.min_free_reserve_bytes is not None
            else min(self.DEFAULT_MAX_POOL_RESERVE_BYTES, max(0, int(total_bytes) // 20))
        )
        required = max(0, int(needed_bytes)) + reserve
        if int(free_bytes) < required:
            raise SecurityBoundaryError(
                "INSUFFICIENT_POOL_STORAGE",
                "外挂数据池剩余可用空间不足（已保留安全余量），已拒绝继续写入",
                int(HTTPStatus.INSUFFICIENT_STORAGE),
            )

    def verify_existing_pool_staging_dir(self, namespace: str) -> Path | None:
        """Read-only component-by-component check of `<pool_mount>/.xiaomi-plugin-hub-staging/<owner>/<namespace>`.

        Returns the verified `Path` when all components exist as regular non-symlink directories,
        `None` when the staging tree is cleanly absent on the mounted pool, or raises
        `SecurityBoundaryError` when the pool is not ready or any component is a symlink / non-directory.
        """
        self.pool_staging_dir(namespace)
        self.ensure_pool_ready()
        target = self.pool_staging_dir(namespace)
        rel = target.relative_to(self.pool_mount)
        curr = self.pool_mount
        for part in rel.parts:
            curr = curr / part
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise SecurityBoundaryError(
                    "STAGING_UNREADABLE",
                    "无法安全核验外挂池暂存目录状态",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                ) from exc
            if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "外挂池暂存目录组件不允许为符号链接或非常规目录",
                )
        return target

    def normalize_logical_and_host_path(self, raw_path: str) -> tuple[str, Path]:
        """Validate a frontend NAS path and return `(canonical_logical_path, resolved_host_path)`."""
        if not isinstance(raw_path, str):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
        if (
            not raw_path
            or not raw_path.strip()
            or "\x00" in raw_path
            or "\\" in raw_path
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path)
        ):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径为空或包含非法字符", int(HTTPStatus.BAD_REQUEST))
        if re.match(r"^[A-Za-z]:", raw_path):
            raise SecurityBoundaryError(
                "LOCAL_PC_PATH_ON_NAS",
                "NAS 存储目录不接受 Windows 盘符路径",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not raw_path.startswith("/"):
            raise SecurityBoundaryError("INVALID_PATH", "NAS 目录路径必须以 / 开头", int(HTTPStatus.BAD_REQUEST))

        raw_parts = [seg for seg in raw_path.split("/") if seg != ""]
        if any(seg in (".", "..") for seg in raw_parts):
            raise SecurityBoundaryError("PATH_TRAVERSAL_DENIED", "禁止包含路径穿越段 (..)")
        if any(not seg.strip() for seg in raw_parts):
            raise SecurityBoundaryError("INVALID_PATH", "目录路径禁止包含纯空白目录段", int(HTTPStatus.BAD_REQUEST))
        if any(seg in RESERVED_INTERNAL_DIR_NAMES for seg in raw_parts):
            raise SecurityBoundaryError(
                "RESERVED_INTERNAL_DIR_DENIED",
                "禁止访问受保护的插件内部暂存目录",
                int(HTTPStatus.FORBIDDEN),
            )

        canonical_input = "/" + "/".join(raw_parts)
        lowered = canonical_input.lower()
        for sys_prefix in FORBIDDEN_SYSTEM_PREFIXES:
            if lowered == sys_prefix or lowered.startswith(sys_prefix + "/"):
                raise SecurityBoundaryError(
                    "SYSTEM_PARTITION_DENIED",
                    "禁止访问或挂载宿主机系统分区与受管程序目录",
                )

        data_prefixes = (
            f"/nas/pool0/{self.owner_id}/data",
            f"/nas/pool0/{self.uid_num}/data",
        )
        bak_prefixes = (
            f"/nas/pool0/{self.owner_id}/bak",
            f"/nas/pool0/{self.uid_num}/bak",
        )
        owner_prefixes = (
            f"/nas/pool0/{self.owner_id}",
            f"/nas/pool0/{self.uid_num}",
        )
        rel_subpath: PurePosixPath | None = None
        for prefix in data_prefixes:
            if canonical_input == prefix:
                rel_subpath = PurePosixPath(".")
                break
            if canonical_input.startswith(prefix + "/"):
                rel_subpath = PurePosixPath(canonical_input[len(prefix) + 1 :])
                break

        if rel_subpath is None:
            if canonical_input == "/data" or canonical_input.startswith("/data/"):
                raise SecurityBoundaryError(
                    "SYSTEM_PARTITION_DENIED",
                    "禁止将业务目录指向宿主机 /data 分区",
                )
            for bak_prefix in bak_prefixes:
                if canonical_input == bak_prefix or canonical_input.startswith(bak_prefix + "/"):
                    raise SecurityBoundaryError(
                        "FIRMWARE_BACKUP_DIR_DENIED",
                        f"禁止将插件业务目录指向固件动态备份目录 /nas/pool0/{self.owner_id}/bak",
                    )
            for owner_prefix in owner_prefixes:
                if canonical_input == owner_prefix or canonical_input.startswith(owner_prefix + "/"):
                    raise SecurityBoundaryError(
                        "OUTSIDE_DATA_POOL",
                        f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
                    )
            if canonical_input == "/nas/pool0" or canonical_input.startswith("/nas/pool0/"):
                raise SecurityBoundaryError(
                    "CROSS_OWNER_POOL_DENIED",
                    "禁止跨出当前机主的数据池目录",
                )
            raise SecurityBoundaryError(
                "OUTSIDE_DATA_POOL",
                f"业务目录必须位于机主常规数据目录 {self.default_logical_root} 内",
            )

        if os.name == "nt" and str(rel_subpath) != ".":
            for seg in rel_subpath.parts:
                dot_idx = seg.find(".")
                raw_stem = seg if dot_idx == -1 else seg[:dot_idx]
                if (
                    raw_stem.rstrip().upper() in WINDOWS_RESERVED_DEVICE_NAMES
                    or WINDOWS_FORBIDDEN_NAME_CHARS_RE.search(seg)
                ):
                    validate_subfolder_name(seg)

        candidate = self.data_root if str(rel_subpath) == "." else (self.data_root / Path(rel_subpath.as_posix()))
        # Walk existing path components without following symlinks outside data_root
        try:
            self._verify_no_symlink_escape(candidate)
            resolved = candidate.resolve()
        except OSError as exc:
            if exc.errno != errno.ENAMETOOLONG:
                raise
            raise SecurityBoundaryError("INVALID_PATH", "目录路径过长，请缩短目录名后重试。", 400) from exc
        try:
            rel_resolved = resolved.relative_to(self.data_root)
        except ValueError as exc:
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "检测到目录符号链接越界逃逸出机主数据目录",
            ) from exc

        rel_posix = rel_resolved.as_posix()
        if rel_posix == ".":
            logical = self.default_logical_root
        else:
            logical = f"{self.default_logical_root}/{rel_posix}"
        return logical, resolved

    def _verify_no_symlink_escape(self, target: Path) -> None:
        try:
            raw_mount_lst = os.lstat(self._raw_pool_mount)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(raw_mount_lst.st_mode) or not stat.S_ISDIR(raw_mount_lst.st_mode):
            raise SecurityBoundaryError(
                "SYMLINK_ESCAPE_DENIED",
                "数据池挂载点不允许为符号链接或非常规目录",
            )
        try:
            rel = target.relative_to(self.pool_mount)
        except ValueError as exc:
            raise SecurityBoundaryError("OUTSIDE_DATA_POOL", "目录越出机主数据池") from exc
        curr = self.pool_mount
        parts = rel.parts
        for idx, part in enumerate(parts):
            curr = curr / part
            try:
                lst = os.lstat(curr)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "机主业务数据目录不允许通过符号链接跳转",
                )
            if (idx < len(parts) - 1 or curr in (self.owner_root, self.data_root)) and not stat.S_ISDIR(lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "机主业务数据目录组件必须为常规目录",
                )

    def list_directories(self, parent_logical: str | None = None, *, max_entries: int = 500) -> list[str]:
        """List non-hidden subdirectories without mutating disk state or allocating unbounded entries."""
        target_logical = (
            self.default_logical_root
            if (parent_logical is None or parent_logical == "")
            else parent_logical
        )
        if (self.require_ready or self.require_mount) and not self.is_pool_ready():
            return []
        norm_parent, parent_host = self.normalize_logical_and_host_path(target_logical)
        try:
            parent_lst = os.lstat(parent_host)
        except OSError:
            return []
        if stat.S_ISLNK(parent_lst.st_mode) or not stat.S_ISDIR(parent_lst.st_mode):
            return []
        bounded_limit = max(1, min(2000, int(max_entries)))
        # Allow ordinary folders containing thousands of non-directory files,
        # but keep the scan itself bounded on low-resource NAS hardware.
        max_scan_entries = max(32768, bounded_limit * 32)
        discovered: set[str] = {norm_parent}
        child_names: list[str] = []
        try:
            with os.scandir(parent_host) as it:
                for idx, entry in enumerate(it):
                    if idx >= max_scan_entries:
                        if parent_logical:
                            raise SecurityBoundaryError(
                                "DIRECTORY_SCAN_LIMIT", "目录包含过多文件，无法完整列出子目录，请直接输入目标路径。",
                                int(HTTPStatus.CONFLICT),
                            )
                        break
                    if len(child_names) >= bounded_limit:
                        break
                    if entry.name.startswith("."):
                        continue
                    try:
                        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    child_names.append(entry.name)
        except OSError:
            return []
        child_names.sort()
        for name in child_names[:bounded_limit]:
            child = parent_host / name
            try:
                lst = os.lstat(child)
                if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode):
                    continue
                resolved_child = child.resolve(strict=True)
                rel = resolved_child.relative_to(self.data_root).as_posix()
                lst_after = os.lstat(child)
                if stat.S_ISLNK(lst_after.st_mode) or not stat.S_ISDIR(lst_after.st_mode):
                    continue
            except (OSError, ValueError):
                continue
            discovered.add(f"{self.default_logical_root}/{rel}")
        return sorted(discovered)

    def create_subdirectory(self, parent_logical: str, name: str) -> str:
        validate_subfolder_name(name)
        norm_parent, host_parent = self.normalize_logical_and_host_path(parent_logical)
        self._assert_no_case_insensitive_conflict(host_parent, name)
        combined = f"{norm_parent}/{name}"
        if self.require_ready or self.require_mount:
            norm_target, _ = self.ensure_host_dir(combined, validate_new_segments=True)
            return norm_target
        try:
            raw_lst = os.lstat(self._raw_pool_mount)
        except FileNotFoundError:
            missing_parents: list[Path] = []
            anc = self._raw_pool_mount
            while True:
                try:
                    anc_lst = os.lstat(anc)
                except FileNotFoundError:
                    missing_parents.append(anc)
                    if anc.parent == anc:
                        break
                    anc = anc.parent
                    continue
                if stat.S_ISLNK(anc_lst.st_mode) or not stat.S_ISDIR(anc_lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池挂载点上级路径不允许为符号链接或非常规目录",
                    )
                break
            for new_dir in reversed(missing_parents):
                created_here = False
                try:
                    new_dir.mkdir(mode=0o755)
                    created_here = True
                except FileExistsError:
                    pass
                created_lst = os.lstat(new_dir)
                if stat.S_ISLNK(created_lst.st_mode) or not stat.S_ISDIR(created_lst.st_mode):
                    raise SecurityBoundaryError(
                        "SYMLINK_ESCAPE_DENIED",
                        "数据池挂载点路径不允许为符号链接或非常规目录",
                    )
                if created_here:
                    try:
                        os.chmod(new_dir, 0o755)
                    except OSError:
                        pass
            self.pool_mount = self._raw_pool_mount.resolve()
            self.owner_root = self.pool_mount / self.owner_id
            self.data_root = self.owner_root / "data"
            self.backup_root = self.owner_root / "bak"
        else:
            if stat.S_ISLNK(raw_lst.st_mode) or not stat.S_ISDIR(raw_lst.st_mode):
                raise SecurityBoundaryError(
                    "SYMLINK_ESCAPE_DENIED",
                    "数据池挂载点不允许为符号链接或非常规目录",
                )
        norm_target, host_target = self.normalize_logical_and_host_path(combined)
        self._verify_no_symlink_escape(host_target)
        self._mkdir_segments_below_pool(
            host_target,
            validate_new_segments=True,
            requested_data_parts=self._extract_requested_data_parts(combined),
        )
        return norm_target


# ============================================================================
# 3. Monotonic Rate Limiter & Bounded Session Revocation
# ============================================================================


class LoginRateLimiter:
    """Monotonic-clock sliding-window login attempt rate limiter with atomic reservation & global budget."""

    def __init__(
        self,
        max_failures: int = 5,
        window_sec: float = 60.0,
        cooldown_sec: float = 30.0,
        max_buckets: int = 256,
        clock: Callable[[], float] = time.monotonic,
        global_max_failures: int = 20,
        trusted_sources_file: Path | None = None,
        trusted_source_ttl_sec: float = 7 * 24 * 3600.0,
        max_trusted_sources: int = 32,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.cooldown_sec = cooldown_sec
        self.max_buckets = max_buckets
        self.clock = clock
        self.global_max_failures = (
            max(int(global_max_failures), int(max_failures))
            if int(global_max_failures) > 0
            else 0
        )
        self.trusted_sources_file = trusted_sources_file
        self.trusted_source_ttl_sec = max(60.0, float(trusted_source_ttl_sec))
        self.max_trusted_sources = max(1, int(max_trusted_sources))
        self.wall_clock = wall_clock
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[list[tuple[float, int | None]], float]] = {}
        self._global_failures: list[tuple[float, int | None]] = []
        self._global_cooldown_until: float = 0.0
        self._next_reservation_id: int = 1
        self._trusted_bypass_rids: set[int] = set()
        self._trusted_sources: dict[str, int] = {}
        self._load_trusted_sources()

    @staticmethod
    def _trusted_digest(source_id: str) -> str:
        return hashlib.sha256(source_id.encode("utf-8", errors="replace")).hexdigest()

    def _load_trusted_sources(self) -> None:
        if self.trusted_sources_file is None:
            return
        if not self.trusted_sources_file.exists() and not self.trusted_sources_file.is_symlink():
            return
        try:
            raw = read_private_json(self.trusted_sources_file, default=None, max_bytes=65536)
            if not isinstance(raw, dict):
                return
            now_wall = int(self.wall_clock())
            loaded: dict[str, int] = {}
            for k, exp in raw.items():
                if isinstance(k, str) and type(exp) is int and exp >= now_wall:
                    loaded[k] = exp
            self._trusted_sources = loaded
        except Exception:
            self._trusted_sources = {}

    def _prune_trusted_locked(self, now_wall: int) -> None:
        expired = [k for k, exp in self._trusted_sources.items() if exp < now_wall]
        for k in expired:
            self._trusted_sources.pop(k, None)
        while len(self._trusted_sources) > self.max_trusted_sources:
            oldest_key = min(self._trusted_sources, key=lambda k: self._trusted_sources[k])
            self._trusted_sources.pop(oldest_key, None)

    def _persist_trusted_locked(self) -> None:
        if self.trusted_sources_file is None:
            return
        try:
            atomic_write_private_json(
                self.trusted_sources_file,
                dict(self._trusted_sources),
                mode=0o600,
            )
        except Exception:
            pass

    def _prune_window_locked(
        self,
        entries: list[tuple[float, int | None]],
        now: float,
    ) -> list[tuple[float, int | None]]:
        return [(ts, rid) for ts, rid in entries if (now - ts) <= self.window_sec]

    def _trim_after_cooldown_locked(
        self,
        entries: list[tuple[float, int | None]],
        limit: int,
    ) -> list[tuple[float, int | None]]:
        committed = [(ts, rid) for ts, rid in entries if rid is None]
        inflight = [(ts, rid) for ts, rid in entries if rid is not None]
        keep_committed = committed[-(limit - 1) :] if limit > 1 else []
        return keep_committed + inflight

    def _evict_buckets_locked(self, protect_key: str, now: float) -> None:
        if len(self._buckets) <= self.max_buckets:
            return
        expired_keys = [
            k
            for k, (f_list, cd_until) in self._buckets.items()
            if k != protect_key
            and cd_until <= now
            and not any((now - ts) <= self.window_sec for ts, _ in f_list)
        ]
        for ek in expired_keys:
            self._buckets.pop(ek, None)
        while len(self._buckets) > self.max_buckets:
            evict_key = next(
                (
                    k
                    for k, (_f_list, cd_until) in self._buckets.items()
                    if k != protect_key and cd_until <= now
                ),
                None,
            )
            if evict_key is None:
                evict_key = next(
                    (k for k in self._buckets if k != protect_key),
                    next(iter(self._buckets)),
                )
            self._buckets.pop(evict_key, None)

    def try_acquire_scoped(
        self,
        bucket_key: str,
        *,
        source_fingerprint: str | None = None,
    ) -> tuple[bool, int, int, str]:
        """Atomically reserve an attempt slot before slow password hashing, returning rate-limit scope."""
        now = self.clock()
        wall_now = int(self.wall_clock())
        key = (bucket_key or "default")[:128]
        trusted_raw = source_fingerprint if source_fingerprint is not None else key
        trusted_id = self._trusted_digest(trusted_raw)
        with self._lock:
            self._prune_trusted_locked(wall_now)
            is_trusted = self._trusted_sources.get(trusted_id, 0) >= wall_now

            self._global_failures = self._prune_window_locked(self._global_failures, now)
            if self._global_cooldown_until > 0.0 and self._global_cooldown_until <= now:
                self._global_cooldown_until = 0.0
                if self.global_max_failures > 0:
                    self._global_failures = self._trim_after_cooldown_locked(
                        self._global_failures,
                        self.global_max_failures,
                    )

            entry = self._buckets.get(key)
            failures: list[tuple[float, int | None]] = []
            cooldown_until = 0.0
            if entry is not None:
                failures, cooldown_until = entry
                if cooldown_until > now:
                    return False, max(1, int(cooldown_until - now + 0.999)), 0, "source"
                failures = self._prune_window_locked(failures, now)
                if cooldown_until > 0.0:
                    cooldown_until = 0.0
                    failures = self._trim_after_cooldown_locked(failures, self.max_failures)

            if len(failures) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
                self._buckets[key] = (failures, cooldown_until)
                return False, max(1, int(cooldown_until - now + 0.999)), 0, "source"

            global_cooldown_active = self._global_cooldown_until > now
            global_budget_full = (
                self.global_max_failures > 0
                and len(self._global_failures) >= self.global_max_failures
            )
            if global_cooldown_active or global_budget_full:
                if not is_trusted:
                    if not global_cooldown_active and global_budget_full:
                        self._global_cooldown_until = max(
                            self._global_cooldown_until,
                            now + self.cooldown_sec,
                        )
                    return (
                        False,
                        max(1, int(self._global_cooldown_until - now + 0.999)),
                        0,
                        "global",
                    )

            res_id = self._next_reservation_id
            self._next_reservation_id += 1
            failures.append((now, res_id))
            if global_cooldown_active or global_budget_full:
                self._trusted_bypass_rids.add(res_id)
            else:
                self._global_failures.append((now, res_id))
            self._buckets.pop(key, None)
            self._buckets[key] = (failures, cooldown_until)
            self._evict_buckets_locked(key, now)
            return True, 0, res_id, ""

    def try_acquire(
        self,
        bucket_key: str,
        *,
        source_fingerprint: str | None = None,
    ) -> tuple[bool, int, int]:
        """Atomically reserve an attempt slot before slow password hashing (prevents parallel bypass)."""
        allowed, retry_after, res_id, _scope = self.try_acquire_scoped(
            bucket_key,
            source_fingerprint=source_fingerprint,
        )
        return allowed, retry_after, res_id

    def commit_failure(self, bucket_key: str, reservation_id: int | None = None) -> int:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune_window_locked(self._global_failures, now)
            bypassed_global = (
                reservation_id is not None and reservation_id in self._trusted_bypass_rids
            )
            if reservation_id is not None:
                self._trusted_bypass_rids.discard(reservation_id)
            if not bypassed_global:
                if reservation_id is not None and reservation_id > 0:
                    matched_global = False
                    new_global: list[tuple[float, int | None]] = []
                    for ts, rid in self._global_failures:
                        if rid == reservation_id:
                            new_global.append((ts, None))
                            matched_global = True
                        else:
                            new_global.append((ts, rid))
                    if not matched_global:
                        new_global.append((now, None))
                    self._global_failures = new_global
                else:
                    self._global_failures.append((now, None))

                if (
                    self.global_max_failures > 0
                    and len(self._global_failures) >= self.global_max_failures
                ):
                    self._global_cooldown_until = max(
                        self._global_cooldown_until,
                        now + self.cooldown_sec,
                    )

            failures, cooldown_until = self._buckets.get(key, ([], 0.0))
            pruned = self._prune_window_locked(failures, now)
            if reservation_id is not None and reservation_id > 0:
                matched_bucket = False
                new_bucket: list[tuple[float, int | None]] = []
                for ts, rid in pruned:
                    if rid == reservation_id:
                        new_bucket.append((ts, None))
                        matched_bucket = True
                    else:
                        new_bucket.append((ts, rid))
                if not matched_bucket:
                    new_bucket.append((now, None))
                pruned = new_bucket
            else:
                pruned.append((now, None))
            if len(pruned) >= self.max_failures:
                cooldown_until = max(cooldown_until, now + self.cooldown_sec)
            self._buckets.pop(key, None)
            self._buckets[key] = (pruned, cooldown_until)
            self._evict_buckets_locked(key, now)
            effective_cd = max(cooldown_until, self._global_cooldown_until)
            return max(0, int(effective_cd - now + 0.999)) if effective_cd > now else 0

    def release_reservation(self, bucket_key: str, reservation_id: int) -> None:
        if reservation_id <= 0:
            return
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._trusted_bypass_rids.discard(reservation_id)
            self._global_failures = [
                (ts, rid)
                for ts, rid in self._prune_window_locked(self._global_failures, now)
                if rid != reservation_id
            ]
            entry = self._buckets.get(key)
            if entry is not None:
                failures, cooldown_until = entry
                cleaned = [
                    (ts, rid)
                    for ts, rid in self._prune_window_locked(failures, now)
                    if rid != reservation_id
                ]
                if cleaned or cooldown_until > now:
                    self._buckets[key] = (cleaned, cooldown_until)
                else:
                    self._buckets.pop(key, None)

    def check_allowed(self, bucket_key: str) -> tuple[bool, int]:
        now = self.clock()
        key = (bucket_key or "default")[:128]
        with self._lock:
            self._global_failures = self._prune_window_locked(self._global_failures, now)
            if self._global_cooldown_until > now:
                return False, max(1, int(self._global_cooldown_until - now + 0.999))
            entry = self._buckets.get(key)
            if entry is None:
                return True, 0
            failures, cooldown_until = entry
            if cooldown_until > now:
                return False, max(1, int(cooldown_until - now + 0.999))
            pruned = self._prune_window_locked(failures, now)
            if pruned:
                self._buckets[key] = (pruned, 0.0)
            else:
                self._buckets.pop(key, None)
            return True, 0

    def record_failure(self, bucket_key: str) -> int:
        return self.commit_failure(bucket_key, None)

    def record_success(
        self,
        bucket_key: str,
        reservation_id: int | None = None,
        *,
        source_fingerprint: str | None = None,
    ) -> None:
        key = (bucket_key or "default")[:128]
        wall_now = int(self.wall_clock())
        trusted_raw = source_fingerprint if source_fingerprint is not None else key
        trusted_id = self._trusted_digest(trusted_raw)
        with self._lock:
            self._buckets.pop(key, None)
            if reservation_id is not None and reservation_id > 0:
                self._trusted_bypass_rids.discard(reservation_id)
                self._global_failures = [
                    (ts, rid)
                    for ts, rid in self._global_failures
                    if rid != reservation_id
                ]
            self._trusted_sources.pop(trusted_id, None)
            self._trusted_sources[trusted_id] = wall_now + int(self.trusted_source_ttl_sec)
            self._prune_trusted_locked(wall_now)
            self._persist_trusted_locked()


def _extract_token_epoch(token: str) -> int:
    if "." not in token:
        return 0
    body = token.rsplit(".", 1)[0]
    parts = body.split(".")
    if len(parts) == 5 and parts[3].isdigit():
        return int(parts[3])
    return 0


class BoundedRevocationStore:
    """Bounded, optionally 0600-persisted session token revocation store."""

    def __init__(
        self,
        max_entries: int = 1024,
        backing_file: Path | None = None,
        wall_clock: Callable[[], float] = time.time,
        on_overflow: Callable[[], int | None] | None = None,
        epoch_provider: Callable[[], int] | None = None,
    ) -> None:
        self.max_entries = max_entries
        self.backing_file = backing_file
        self.wall_clock = wall_clock
        self._on_overflow = on_overflow
        self._epoch_provider = epoch_provider
        self._lock = threading.Lock()
        self._entries: dict[str, int] = {}
        self._epoch: int = 0
        self._corrupted = False
        self._load()

    @property
    def epoch(self) -> int:
        if self._epoch_provider is not None:
            return int(self._epoch_provider())
        with self._lock:
            return self._epoch

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if self.backing_file is None:
            return
        if not self.backing_file.exists() and not self.backing_file.is_symlink():
            return
        try:
            raw = read_private_json(self.backing_file, default=None)
            if not isinstance(raw, dict):
                raise ValueError("revocations file must be a JSON object")
            now = int(self.wall_clock())
            loaded_entries: dict[str, int] = {}
            loaded_epoch = 0
            for k, exp in raw.items():
                if not isinstance(k, str) or type(exp) is not int:
                    raise ValueError("invalid revocation entry")
                if k == "__epoch__":
                    if exp < 0:
                        raise ValueError("invalid revocation epoch")
                    loaded_epoch = exp
                    continue
                if exp >= now:
                    loaded_entries[k] = exp
            self._entries = loaded_entries
            self._epoch = 0 if self._epoch_provider is not None else loaded_epoch
        except Exception:
            self._entries.clear()
            self._epoch = 0
            self._corrupted = True

    def _persist_locked(self) -> None:
        if self._corrupted:
            raise SecurityBoundaryError(
                "REVOCATION_STORE_CORRUPTED",
                "会话吊销状态文件已损坏，系统已锁定并拒绝静默覆盖，请通过宿主机恢复或清理后重试",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )
        if self.backing_file is None:
            return
        payload = dict(self._entries)
        if self._epoch_provider is None and self._epoch > 0:
            payload["__epoch__"] = self._epoch
        try:
            atomic_write_private_json(self.backing_file, payload, mode=0o600)
        except (OSError, SecurityBoundaryError) as exc:
            raise SecurityBoundaryError(
                "REVOCATION_PERSIST_FAILED",
                "会话吊销状态写入安全存储失败，请检查存储状态后重试退出",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _prune_expired_locked(self, now: int) -> None:
        expired = [k for k, exp in self._entries.items() if exp < now]
        for k in expired:
            self._entries.pop(k, None)

    def revoke(self, token: str, expires: int) -> None:
        now = int(self.wall_clock())
        digest = self._digest(token)
        tok_epoch = _extract_token_epoch(token)
        with self._lock:
            self._prune_expired_locked(now)
            cur_epoch = (
                int(self._epoch_provider()) if self._epoch_provider is not None else self._epoch
            )
            if self.max_entries > 0:
                if digest not in self._entries and len(self._entries) >= self.max_entries:
                    bumped: int | None = None
                    if self._on_overflow is not None:
                        try:
                            bumped = self._on_overflow()
                        except (OSError, SecurityBoundaryError) as exc:
                            raise SecurityBoundaryError(
                                "REVOCATION_PERSIST_FAILED",
                                "会话吊销状态写入安全存储失败，请检查存储状态后重试退出",
                                int(HTTPStatus.SERVICE_UNAVAILABLE),
                            ) from exc
                    if self._epoch_provider is not None:
                        next_epoch = int(self._epoch_provider())
                    else:
                        next_epoch = max(
                            self._epoch + 1,
                            bumped if isinstance(bumped, int) else 0,
                        )
                    self._epoch = next_epoch
                    cur_epoch = next_epoch
                    self._entries.clear()
                if tok_epoch >= cur_epoch:
                    self._entries[digest] = int(expires)
            self._persist_locked()

    def require_healthy(self) -> None:
        with self._lock:
            if self._corrupted:
                raise SecurityBoundaryError(
                    "REVOCATION_STATE_CORRUPTED",
                    "会话吊销状态损坏，无法建立新会话；请通过 SSH 检查安全状态后重试。",
                    int(HTTPStatus.SERVICE_UNAVAILABLE),
                )

    def is_revoked(self, token: str) -> bool:
        return self.is_digest_revoked(self._digest(token), _extract_token_epoch(token))

    def is_digest_revoked(self, digest: str, tok_epoch: int) -> bool:
        """Check a signed child grant without carrying its parent bearer token."""
        now = int(self.wall_clock())
        with self._lock:
            if self._corrupted:
                return True
            self._prune_expired_locked(now)
            cur_epoch = (
                int(self._epoch_provider()) if self._epoch_provider is not None else self._epoch
            )
            if cur_epoch > 0 and tok_epoch < cur_epoch:
                return True
            return digest in self._entries


# ============================================================================
# 4. LAN Password Authentication & Session Epoch Manager
# ============================================================================


class LanAuthManager:
    """Separates session HMAC signing keys from LAN credentials and manages password & sessionEpoch."""

    PBKDF2_ITERATIONS = 200_000
    MAX_CONCURRENT_PBKDF2 = 2
    _PBKDF2_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENT_PBKDF2)

    def __init__(
        self,
        auth_file: Path | None,
        wall_clock: Callable[[], float] = time.time,
        pbkdf2_acquire_timeout_sec: float = 3.0,
    ) -> None:
        self.auth_file = auth_file
        self.wall_clock = wall_clock
        self.pbkdf2_acquire_timeout_sec = pbkdf2_acquire_timeout_sec
        self._lock = threading.Lock()
        self._corrupted_reason: str | None = None
        self._state = self._load_initial_state()

    def _ensure_healthy_locked(self) -> None:
        if self._corrupted_reason:
            raise SecurityBoundaryError(
                "AUTH_CONFIG_CORRUPTED",
                self._corrupted_reason,
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            )

    def _load_initial_state(self) -> dict[str, Any]:
        default_state: dict[str, Any] = {
            "passwordHashHex": None,
            "passwordSaltHex": None,
            "sessionEpoch": secrets.randbits(120),
        }
        if self.auth_file is None:
            return default_state

        corrupted_msg = "管理密码记录损坏，请重新设置密码"
        try:
            raw = read_regular_file_bytes(self.auth_file)
        except FileNotFoundError:
            return default_state
        except SecurityBoundaryError as exc:
            if exc.code != "FILE_TOO_LARGE":
                raise
            self._corrupted_reason = corrupted_msg
            return default_state
        except OSError as exc:
            raise SecurityBoundaryError("AUTH_CONFIG_UNAVAILABLE", "暂时无法读取管理密码记录", 503) from exc
        try:
            loaded = json.loads(raw.decode("utf-8"))
            if not isinstance(loaded, dict):
                raise ValueError("auth config must be a JSON object")
            required_keys = {
                "passwordHashHex",
                "passwordSaltHex",
            }
            allowed_keys = {
                "passwordHashHex",
                "passwordSaltHex",
                "sessionEpoch",
                "recordSha256",
            }
            if not required_keys.issubset(loaded.keys()) or not set(loaded.keys()).issubset(allowed_keys):
                raise ValueError("auth config schema mismatch")

            pw_hash = loaded["passwordHashHex"]
            pw_salt = loaded["passwordSaltHex"]
            if (pw_hash is None) != (pw_salt is None):
                raise ValueError("incomplete password hash/salt pair")
            if pw_hash is not None:
                if not isinstance(pw_hash, str) or not isinstance(pw_salt, str):
                    raise ValueError("invalid password hash/salt types")
                if len(pw_hash) != 64 or len(bytes.fromhex(pw_hash)) != 32 or len(bytes.fromhex(pw_salt)) < 16:
                    raise ValueError("password hash/salt shorter than minimum")

            session_epoch = loaded.get("sessionEpoch", 0)
            if type(session_epoch) is not int or session_epoch < 0:
                raise ValueError("invalid sessionEpoch")

            merged = dict(default_state)
            merged["passwordHashHex"] = pw_hash.lower() if pw_hash is not None else None
            merged["passwordSaltHex"] = pw_salt
            merged["sessionEpoch"] = session_epoch
            if "recordSha256" in loaded and loaded["recordSha256"] != self._record_digest(merged):
                raise ValueError("password record checksum mismatch")
            return merged
        except (ValueError, RecursionError):
            self._corrupted_reason = corrupted_msg
            return default_state

    @staticmethod
    def _record_digest(state: dict[str, Any]) -> str:
        fields = [state["passwordHashHex"], state["passwordSaltHex"], state["sessionEpoch"]]
        return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode("ascii")).hexdigest()

    def _persist_locked(self, prev_state: dict[str, Any] | None = None) -> None:
        if self.auth_file is None:
            return
        to_save = {
            "passwordHashHex": self._state.get("passwordHashHex"),
            "passwordSaltHex": self._state.get("passwordSaltHex"),
            "sessionEpoch": int(self._state.get("sessionEpoch", 0)),
        }
        to_save["recordSha256"] = self._record_digest(to_save)
        try:
            atomic_write_private_json(self.auth_file, to_save, mode=0o600)
        except (OSError, SecurityBoundaryError) as exc:
            if prev_state is not None:
                self._state = prev_state
            raise SecurityBoundaryError(
                "AUTH_PERSIST_FAILED",
                "无法持久化认证安全配置，已回滚本次安全状态变更",
                int(HTTPStatus.SERVICE_UNAVAILABLE),
            ) from exc

    def _derive_pbkdf2_bounded(self, password_text: str, salt_bytes: bytes) -> str:
        """Bound concurrent PBKDF2 hashing to <= 2 threads so 4-core Cortex-A55 keeps headroom for NAS services."""
        if not self._PBKDF2_SEMAPHORE.acquire(timeout=self.pbkdf2_acquire_timeout_sec):
            raise SecurityBoundaryError(
                "AUTH_BUSY",
                "口令安全校验队列繁忙，请稍后重试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
            )
        try:
            return hashlib.pbkdf2_hmac(
                "sha256",
                password_text.encode("utf-8"),
                salt_bytes,
                self.PBKDF2_ITERATIONS,
            ).hex()
        finally:
            self._PBKDF2_SEMAPHORE.release()

    def _verify_password_material(
        self,
        candidate: str,
        pw_hash: str | None,
        pw_salt: str | None,
    ) -> bool:
        if not candidate:
            return False
        if isinstance(pw_hash, str) and isinstance(pw_salt, str) and pw_hash and pw_salt:
            salt_bytes = bytes.fromhex(pw_salt)
            derived = self._derive_pbkdf2_bounded(candidate, salt_bytes)
            return secrets.compare_digest(derived, pw_hash)
        return False

    def refresh_from_disk(self) -> None:
        """Check for missing or damaged credentials when the owner opens the LAN panel."""
        if self.auth_file is None:
            return
        with self._lock:
            self._corrupted_reason = None
            state = self._load_initial_state()
            if not self._state["passwordHashHex"] and not state["passwordHashHex"]:
                # All concurrent first visits must see the same setup generation.
                state["sessionEpoch"] = self._state["sessionEpoch"]
            self._state = state

    def session_guard_snapshot(self) -> tuple[bool, int]:
        """Return (password_setup_required, session_epoch) atomically."""
        with self._lock:
            return not self._state["passwordHashHex"], self._state["sessionEpoch"]

    @property
    def session_epoch(self) -> int:
        with self._lock:
            return int(self._state.get("sessionEpoch", 0))

    def bump_session_epoch(self) -> int:
        """Increment global sessionEpoch and persist to invalidate prior tokens across all channels."""
        with self._lock:
            self._ensure_healthy_locked()
            prev_state = dict(self._state)
            next_epoch = int(self._state.get("sessionEpoch", 0)) + 1
            self._state["sessionEpoch"] = next_epoch
            self._persist_locked(prev_state)
            return next_epoch

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            if self._corrupted_reason:
                return {
                    "customPasswordConfigured": False,
                    "corrupted": True,
                    "error": self._corrupted_reason,
                }
            has_custom_pw = bool(self._state.get("passwordHashHex"))
        return {
            "customPasswordConfigured": has_custom_pw,
        }

    def authenticate_login(self, candidate_secret: str) -> tuple[bool, str]:
        """Verify primary LAN credential. Returns `(ok, error_code)`."""
        with self._lock:
            if not self._state["passwordHashHex"]:
                return False, "PASSWORD_RESET_REQUIRED"
            pw_hash = self._state.get("passwordHashHex")
            pw_salt = self._state.get("passwordSaltHex")
            snap_epoch = int(self._state.get("sessionEpoch", 0))
        if not self._verify_password_material(candidate_secret, pw_hash, pw_salt):
            return False, "INVALID_CREDENTIALS"
        with self._lock:
            if not self._state["passwordHashHex"]:
                return False, "PASSWORD_RESET_REQUIRED"
            if (
                self._state.get("passwordHashHex") != pw_hash
                or self._state.get("passwordSaltHex") != pw_salt
                or int(self._state.get("sessionEpoch", 0)) != snap_epoch
            ):
                return False, "INVALID_CREDENTIALS"
            return True, ""

    @staticmethod
    def validate_new_password(new_password: str) -> None:
        if not isinstance(new_password, str) or len(new_password.strip()) < 12:
            raise SecurityBoundaryError(
                "WEAK_PASSWORD",
                "新密码至少需要 12 个字符",
                int(HTTPStatus.BAD_REQUEST),
            )

    def reset_password(self, new_password: str, *, expected_epoch: int | None = None) -> int:
        self.validate_new_password(new_password)
        with self._lock:
            if expected_epoch is not None and expected_epoch != self._state["sessionEpoch"]:
                raise SecurityBoundaryError("SESSION_EXPIRED", "会话已过期，请刷新页面", int(HTTPStatus.UNAUTHORIZED))
            salt = secrets.token_bytes(16)
            digest = self._derive_pbkdf2_bounded(new_password, salt)
            prev_state = dict(self._state)
            # Recovery may have lost the original epoch. Never reissue an earlier generation.
            epoch = self._state["sessionEpoch"] + 1 if self._state["passwordHashHex"] else secrets.randbits(120)
            self._state.update(passwordSaltHex=salt.hex(), passwordHashHex=digest, sessionEpoch=epoch)
            self._persist_locked(prev_state)
            self._corrupted_reason = None
            return epoch


# ============================================================================
# 5. Unix Socket & Zero-Trust Plugin HTTP Base Server (Dimensions 1, 2, 3, 6, 8)
# ============================================================================


class ZeroTrustPluginHTTPServer(SharedPluginHTTPServer):
    """Reusable HTTP/Unix-socket server with per-plugin isolated sessions, CSRF, and health_only gate."""

    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        handler_cls: type[ZeroTrustPluginRequestHandler],
        *,
        plugin_id: str,
        ui_key: str,
        cookie_name: str,
        session_header_name: str,
        state_dir: Path,
        ui_dir: Path | None = None,
        user_id: str = "u10001",
        admin_users: set[str] | None = None,
        dev: bool = False,
        trusted_proxy: bool | None = None,
        proxy_token: str | None = None,
        cgi_proxy_token: str | None = None,
        socket_group: str | int | None = None,
        require_account_header: bool = False,
        health_only: bool = False,
        health_paths: tuple[str, ...] = ("/healthz",),
        default_dedicated_socket: str | Path | None = None,
        session_ttl_sec: int = 30 * 24 * 60 * 60,
        max_concurrent_requests: int = SharedPluginHTTPServer.DEFAULT_MAX_CONCURRENT_REQUESTS,
        request_timeout_sec: float = SharedPluginHTTPServer.DEFAULT_REQUEST_TIMEOUT_SEC,
        slot_acquire_timeout_sec: float = 2.0,
        update_readiness_provider: Callable[[], Any] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.ui_key = ui_key
        self.cookie_name = cookie_name
        self.session_header_name = session_header_name
        self.state_dir = Path(state_dir) if health_only else ensure_private_dir(state_dir, mode=0o700)
        self.ui_dir = ui_dir
        self.health_paths = health_paths
        self.session_ttl_sec = session_ttl_sec
        self._route_re = re.compile(
            r"^(?P<prefix>/plugin/(?P<user>[^/]+)/" + re.escape(self.ui_key) + r")(?P<subpath>/.*)?$"
        )

        if health_only:
            self.secret_key = b""
            self.revocations = BoundedRevocationStore(max_entries=0, backing_file=None)
        else:
            raw_key = load_or_create_plugin_secret(self.state_dir / "session.key")
            self.secret_key = derive_domain_key(raw_key, f"plugin-session:{plugin_id}")
            self.revocations = BoundedRevocationStore(
                max_entries=512,
                backing_file=self.state_dir / "revoked-sessions.json",
            )

        super().__init__(
            address,
            handler_cls,
            plugin_id=plugin_id,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            default_dedicated_socket=default_dedicated_socket,
            max_concurrent_requests=max_concurrent_requests,
            request_timeout_sec=request_timeout_sec,
            slot_acquire_timeout_sec=slot_acquire_timeout_sec,
            update_readiness_provider=update_readiness_provider,
            logger=logger,
        )


class ZeroTrustHttpHandlerMixin(SharedPluginRequestHandlerMixin):
    """Shared HTTP transport and zero-trust request validation helpers for Hub and plugin handlers."""


class ZeroTrustPluginRequestHandler(ZeroTrustHttpHandlerMixin, BaseHTTPRequestHandler):
    """Base HTTP handler enforcing single-owner auth, CSRF, schema checks, and error sanitization."""

    server_version = "XiaomiNASFirstPartyPlugin/1.0"
    max_json_body_bytes = 16384

    @property
    def zt_server(self) -> ZeroTrustPluginHTTPServer:
        return self.server  # type: ignore[return-value]

    def parse_route(self) -> tuple[str, str, str | None]:
        try:
            parsed = urlparse(self.path).path or "/"
        except ValueError:
            return "", "/", None
        m = self.zt_server._route_re.match(parsed)
        if not m:
            return "", parsed, None
        return m.group("prefix"), m.group("subpath") or "/", m.group("user")

    def _issue_session(self) -> tuple[str, str]:
        expires = int(time.time()) + self.zt_server.session_ttl_sec
        channel = self._current_entrypoint_channel()
        rev_epoch = self.zt_server.revocations.epoch
        body = f"{expires}.{self.zt_server.user_id}.{channel}.{rev_epoch}.{secrets.token_urlsafe(24)}"
        token = f"{body}.{self._sign_text(body)}"
        csrf = self._sign_text(f"csrf:{token}")
        return token, csrf

    def _extract_session_token(self) -> str | None:
        hdr = self.headers.get(self.zt_server.session_header_name, "").strip()
        if hdr:
            return hdr
        return extract_cookie_value(self.headers.get("Cookie", ""), self.zt_server.cookie_name)

    def _is_matching_route_user(self) -> bool:
        _, _, route_user = self.parse_route()
        if route_user is not None and route_user not in {
            self.zt_server.user_id,
            self.zt_server.uid_num,
        }:
            return False
        return account_in_admin_users(self.zt_server.user_id, self.zt_server.admin_users)

    def _verify_session(self) -> dict[str, Any] | None:
        if self.zt_server.health_only or not self._is_matching_route_user():
            return None
        token = self._extract_session_token()
        if not token or len(token) > 320 or not token.isascii():
            return None
        if self.zt_server.revocations.is_revoked(token):
            return None
        try:
            body, sig = token.rsplit(".", 1)
            parts = body.split(".")
            if len(parts) != 5:
                return None
            expires_str, token_user, channel, epoch_str, _nonce = parts
            expires = int(expires_str)
            token_epoch = int(epoch_str)
        except (ValueError, TypeError):
            return None
        if token_user != self.zt_server.user_id:
            return None
        if expires < int(time.time()):
            return None
        if not secrets.compare_digest(self._sign_text(body).encode("utf-8"), sig.encode("utf-8")):
            return None
        if channel != self._current_entrypoint_channel():
            return None
        if token_epoch != self.zt_server.revocations.epoch:
            return None
        return {
            "token": token,
            "csrf": self._sign_text(f"csrf:{token}"),
            "expires": expires,
            "channel": channel,
        }

    def _require_auth(
        self,
        *,
        mutate: bool = False,
    ) -> dict[str, Any] | None:
        if self.zt_server.health_only:
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口不提供管理或业务接口"},
            )
            return None
        if self._has_conflicting_client_identity():
            if mutate:
                self._drain_small_request_body()
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "IDENTITY_FORBIDDEN", "error": "当前账号无此插件管理权限"},
            )
            return None
        sess = self._verify_session()
        if sess is None:
            # Allow seamless baseline session bootstrap on trusted proxy read-only calls if index wasn't hit first,
            # EXCEPT mutations which always require an explicit session + X-CSRF-Token.
            if not mutate and self._is_trusted_client():
                tok, csrf = self._issue_session()
                sess = {"token": tok, "csrf": csrf, "bootstrapped": True}
            else:
                if mutate:
                    self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    {"ok": False, "errorCode": "UNAUTHORIZED", "error": "未授权访问，请从受信任入口重新打开插件"},
                )
                return None

        if mutate:
            if not self._check_same_origin_mutation_headers():
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "CROSS_ORIGIN_DENIED", "error": "拒绝跨源状态变更请求"},
                )
                return None
            provided_csrf = self.headers.get("X-CSRF-Token", "").strip()
            if not provided_csrf or not secrets.compare_digest(
                str(sess["csrf"]).encode("utf-8"),
                provided_csrf.encode("utf-8"),
            ):
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "INVALID_CSRF_TOKEN", "error": "安全令牌已失效，请刷新页面后重试"},
                )
                return None

        self.zt_server.record_user_activity()
        return sess

    def _read_exact_body(self, length: int, *, timeout_sec: float = 5.0) -> bytes:
        try:
            raw = read_stream_with_deadline(
                self.rfile,
                getattr(self, "connection", None),
                length,
                timeout_sec=timeout_sec,
            )
        except (OSError, TimeoutError) as exc:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INCOMPLETE_REQUEST_BODY",
                "读取请求体超时或连接中断",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if len(raw) != length:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INCOMPLETE_REQUEST_BODY",
                "请求体内容不完整",
                int(HTTPStatus.BAD_REQUEST),
            )
        return raw

    def _read_json_object(self, *, max_bytes: int | None = None, allowed_keys: set[str] | None = None) -> dict[str, Any]:
        limit = self.max_json_body_bytes if max_bytes is None else max_bytes
        if self._header_values("Transfer-Encoding"):
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "不支持分块传输请求体",
                int(HTTPStatus.BAD_REQUEST),
            )
        cl_values = self._header_values("Content-Length")
        if len(cl_values) > 1:
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头重复",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_cl = cl_values[0].strip() if cl_values else "0"
        if not raw_cl or not raw_cl.isascii() or not raw_cl.isdigit():
            self.close_connection = True
            raise SecurityBoundaryError(
                "INVALID_CONTENT_LENGTH",
                "请求长度头格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        length = int(raw_cl)
        if length <= 0 or length > limit:
            if length > 0:
                self._drain_small_request_body(max_bytes=65536)
            self.close_connection = True
            raise SecurityBoundaryError(
                "PAYLOAD_OUT_OF_BOUNDS",
                f"请求体大小必须介于 1 到 {limit} 字节之间",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw = self._read_exact_body(length, timeout_sec=15.0 if limit > 65536 else 5.0)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            raise SecurityBoundaryError(
                "INVALID_JSON",
                "请求体不是有效的 UTF-8 JSON",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if not isinstance(parsed, dict):
            raise SecurityBoundaryError(
                "INVALID_JSON_SCHEMA",
                "JSON 请求体必须为对象",
                int(HTTPStatus.BAD_REQUEST),
            )
        if allowed_keys is not None:
            unexpected = set(parsed.keys()) - allowed_keys
            if unexpected:
                raise SecurityBoundaryError(
                    "UNEXPECTED_FIELDS",
                    f"请求包含未授权字段: {', '.join(sorted(unexpected))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
        return parsed

    def _serve_ui_index_or_static(self, base_prefix: str, sub_path: str) -> None:
        ui_dir = self.zt_server.ui_dir
        if ui_dir is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if sub_path in ("/", "/index.html"):
            if self._has_conflicting_client_identity():
                self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前账号无此插件管理权限"})
                return
            sess = self._verify_session()
            new_token: str | None = None
            if sess is None and self._is_trusted_client():
                new_token, csrf = self._issue_session()
                sess = {"token": new_token, "csrf": csrf}
            if sess is None:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"ok": False, "error": "请从已授权入口打开插件"})
                return
            idx_file = ui_dir / "index.html"
            if not idx_file.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "UI index not found"})
                return
            html = idx_file.read_text(encoding="utf-8")
            html = html.replace("__CSRF_TOKEN__", str(sess["csrf"])).replace(
                "__SESSION_TOKEN__", str(sess["token"])
            )
            if not self._has_valid_cgi_proxy_token():
                html = html.replace("__COMMUNITY_BASE_PATH__", base_prefix)
                html = html.replace("__PLUGIN_MARKET_PATH__", f"/plugin/{self.zt_server.uid_num}/pluginhub/")
            headers: dict[str, str] = {}
            if new_token:
                cookie_path = (base_prefix + "/") if base_prefix else "/"
                secure_flag = "" if self.zt_server.dev else "; Secure"
                headers["Set-Cookie"] = (
                    f"{self.zt_server.cookie_name}={new_token}; Path={cookie_path}; "
                    f"HttpOnly; SameSite=Strict{secure_flag}; Max-Age={self.zt_server.session_ttl_sec}"
                )
            self.zt_server.record_user_activity()
            self._send_bytes(HTTPStatus.OK, html.encode("utf-8"), "text/html; charset=utf-8", headers)
            return

        rel_clean = unquote(sub_path).lstrip("/")
        if "\x00" in rel_clean:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        try:
            ui_root = ui_dir.resolve()
            candidate = (ui_dir / rel_clean).resolve()
            candidate.relative_to(ui_root)
        except (ValueError, OSError):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if os.path.normcase(str(candidate)) == os.path.normcase(str((ui_dir / "index.html").resolve())):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not candidate.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return
        if not http_delivery.send_static_file(self, candidate):
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
            return

    def do_HEAD(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        if self.zt_server.health_only:
            self._send_json(
                HTTPStatus.FORBIDDEN,
                {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放健康检查路径"},
            )
            return
        base_prefix, sub_path, _ = self.parse_route()
        if sub_path in ("/", "/index.html", "/healthz") or sub_path.startswith("/api/"):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED)
            return
        self._serve_ui_index_or_static(base_prefix, sub_path)

    def do_GET(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            parsed_raw = urlparse(self.path)
        except ValueError:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            base_prefix, sub_path, _ = self.parse_route()
            if sub_path == "/healthz" or (
                self.zt_server.health_only and sub_path in self.zt_server.health_paths
            ):
                if self.zt_server.health_only:
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, "service": f"xiaomi-{self.zt_server.plugin_id}"},
                    )
                    return
                defer, reason = self.zt_server.update_readiness()
                last_act = self.zt_server.last_user_activity_at
                payload: dict[str, Any] = {
                    "ok": True,
                    "service": f"xiaomi-{self.zt_server.plugin_id}",
                    "deferUpdate": defer,
                    "lastUserActivityAt": int(last_act) if last_act is not None else None,
                }
                if defer and reason:
                    payload["deferReason"] = reason
                self._send_json(HTTPStatus.OK, payload)
                return
            if self.zt_server.health_only:
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放健康检查路径"},
                )
                return
            if base_prefix and parsed_raw.path == base_prefix:
                if self._has_conflicting_client_identity():
                    self._send_json(HTTPStatus.FORBIDDEN, {"ok": False, "error": "当前账号无此插件管理权限"})
                    return
                safe_query = "".join(c for c in parsed_raw.query if ord(c) >= 32 and ord(c) != 127)
                redirect_target = f"{base_prefix}/" + (f"?{safe_query}" if safe_query else "")
                self._send_bytes(
                    HTTPStatus.FOUND,
                    b"",
                    "text/plain; charset=utf-8",
                    {"Location": redirect_target},
                )
                return
            if sub_path.startswith("/api/"):
                self.handle_api_get(base_prefix, sub_path, parsed_raw.query)
                return
            self._serve_ui_index_or_static(base_prefix, sub_path)
        except SecurityBoundaryError as exc:
            _log_event(
                self._logger(),
                logging.ERROR if int(exc.status) >= 500 else logging.WARNING,
                "request_rejected",
                method=getattr(self, "command", "GET"),
                path=_sanitize_route_path(getattr(self, "path", "/")),
                status=int(exc.status),
                error_code=exc.code,
            )
            self._send_json(
                exc.status,
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                _skip_error_log=True,
            )
        except Exception:
            _log_event(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=_sanitize_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def do_POST(self) -> None:
        if any(ord(c) < 32 or ord(c) == 127 for c in self.path):
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            urlparse(self.path)
        except ValueError:
            self._drain_small_request_body()
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"ok": False, "errorCode": "INVALID_URL", "error": "请求路径格式无效"},
            )
            return
        try:
            base_prefix, sub_path, _ = self.parse_route()
            if self.zt_server.health_only:
                self._drain_small_request_body()
                self._send_json(
                    HTTPStatus.FORBIDDEN,
                    {"ok": False, "errorCode": "HEALTH_PORT_ISOLATED", "error": "探活监听端口仅开放 GET /healthz"},
                )
                return
            self.handle_api_post(base_prefix, sub_path)
        except SecurityBoundaryError as exc:
            _log_event(
                self._logger(),
                logging.ERROR if int(exc.status) >= 500 else logging.WARNING,
                "request_rejected",
                method=getattr(self, "command", "GET"),
                path=_sanitize_route_path(getattr(self, "path", "/")),
                status=int(exc.status),
                error_code=exc.code,
            )
            self._send_json(
                exc.status,
                {"ok": False, "errorCode": exc.code, "error": exc.message},
                _skip_error_log=True,
            )
        except Exception:
            _log_event(
                self._logger(),
                logging.ERROR,
                "http_unhandled_exception",
                method=getattr(self, "command", "GET"),
                path=_sanitize_route_path(getattr(self, "path", "/")),
                exc_info=True,
            )
            self._send_json(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"ok": False, "errorCode": "INTERNAL_ERROR", "error": "内部服务处理异常，请稍后重试"},
                _skip_error_log=True,
            )

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        self._drain_small_request_body()
        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "not found"})
