"""Shared file safety, path validation, SSRF, and credential/header primitives."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import ssl
import stat
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from typing import Any

try:
    import pwd
except ImportError:  # pragma: no cover - Windows
    pwd = None  # type: ignore[assignment]


DEFAULT_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; "
    "script-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'self'"
)
NON_ADMIN_ROLES = {"guest", "member", "viewer", "readonly", "user", "subaccount"}
RESERVED_INTERNAL_DIR_NAMES = frozenset({".xiaomi-plugin-hub-staging"})
RESERVED_STAGING_DIR_RE = re.compile(r"^\.xiaomi-[a-z0-9-]+-staging$", re.IGNORECASE)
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
IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
IPV6_COMPAT_NETWORK = ipaddress.IPv6Network("::/96")
IPV6_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")


def is_reserved_internal_dir_name(name: str) -> bool:
    """Return True if a directory name matches a reserved internal staging directory."""
    if not isinstance(name, str):
        return False
    lowered = name.casefold()
    return lowered in RESERVED_INTERNAL_DIR_NAMES or bool(RESERVED_STAGING_DIR_RE.fullmatch(lowered))


def unwrap_ip_addresses(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return an IP address along with any IPv4 addresses embedded in IPv6 transition formats."""
    out: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            out.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            out.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            out.append(ip_obj.teredo[0])
            out.append(ip_obj.teredo[1])
        ip_int = int(ip_obj)
        if (ip_int >> 32) == 0xFFFF_0000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
        if (ip_int >> 32) == 0x0064FF9B_00000000_00000000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
    return out


def is_forbidden_ssrf_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool = False,
) -> bool:
    """Return True if an IP address is disallowed for outbound SSRF-protected requests.

    Strict mode (``allow_private=False``) rejects non-global, loopback, private,
    link-local, unspecified, multicast, reserved, site-local, and reserved
    compatibility/NAT64 ranges.

    Permissive mode (``allow_private=True``) omits ``is_global``, ``is_private``,
    ``is_reserved``, and ``is_site_local`` checks so LAN targets remain reachable
    while loopback, unspecified, link-local, multicast, and reserved compatibility
    ranges stay blocked.
    """
    if (
        ip_obj.is_loopback
        or ip_obj.is_unspecified
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in IPV4_THIS_NETWORK)
        or (
            isinstance(ip_obj, ipaddress.IPv6Address)
            and (ip_obj in IPV6_COMPAT_NETWORK or ip_obj in IPV6_LOCAL_NAT64_NETWORK)
        )
    ):
        return True
    if allow_private:
        return False
    return bool(
        not ip_obj.is_global
        or ip_obj.is_private
        or ip_obj.is_reserved
        or getattr(ip_obj, "is_site_local", False)
    )


def validate_http_header_part(value: str, *, label: str = "header") -> str:
    """Reject CR, LF, and NUL in HTTP header names or values (fail-closed)."""
    text = str(value)
    if "\r" in text or "\n" in text or "\x00" in text:
        raise ValueError(f"Invalid HTTP {label}: control characters prohibited")
    return text.replace("\r", "").replace("\n", "")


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
    if check_reserved_internal and is_reserved_internal_dir_name(name):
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


def read_stream_with_deadline(
    rfile: Any,
    conn: Any,
    length: int,
    *,
    timeout_sec: float,
) -> bytes:
    """Read up to `length` bytes from `rfile` bounded by a total monotonic deadline."""
    if length <= 0:
        return b""
    has_timeout_api = conn is not None and hasattr(conn, "settimeout")
    prev_timeout = (
        conn.gettimeout() if conn is not None and hasattr(conn, "gettimeout") else None
    )
    deadline = time.monotonic() + float(timeout_sec)
    chunks: list[bytes] = []
    remaining = length
    first_iter = True
    try:
        read_fn = rfile.read1 if callable(getattr(type(rfile), "read1", None)) else rfile.read
        while remaining > 0:
            if has_timeout_api:
                if first_iter:
                    conn.settimeout(float(timeout_sec))
                    first_iter = False
                else:
                    rem_sec = deadline - time.monotonic()
                    if rem_sec <= 0.0:
                        raise TimeoutError("Request body read deadline exceeded")
                    conn.settimeout(max(0.05, rem_sec))
            elif not first_iter and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
            else:
                first_iter = False
            chunk = read_fn(remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
            if remaining > 0 and time.monotonic() >= deadline:
                raise TimeoutError("Request body read deadline exceeded")
    finally:
        if has_timeout_api:
            try:
                conn.settimeout(prev_timeout)
            except Exception:
                pass
    return b"".join(chunks)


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
    ensure_private_dir(path.parent, mode=0o700)
    try:
        existing = os.lstat(path)
        if stat.S_ISLNK(existing.st_mode) or stat.S_ISDIR(existing.st_mode):
            raise SecurityBoundaryError(
                "UNSAFE_TARGET_FILE",
                "拒绝覆盖符号链接或目录目标",
            )
    except FileNotFoundError:
        pass

    tmp_name = f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
    if len(tmp_name.encode("utf-8")) > 255:
        tmp_name = f".tmp-{os.getpid()}-{secrets.token_hex(10)}"
    tmp_path = path.parent / tmp_name
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    if hasattr(os, "O_BINARY"):
        flags |= getattr(os, "O_BINARY")
    fd = os.open(tmp_path, flags, mode)
    try:
        written = 0
        while written < len(payload):
            n = os.write(fd, payload[written:])
            if n <= 0:
                raise OSError("short write while persisting private file")
            written += n
        os.fsync(fd)
        if os.name != "nt" and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
    except Exception:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        if os.name == "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
        if os.name == "nt":
            try:
                os.chmod(path, mode)
            except OSError:
                pass
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def atomic_write_private_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_private_bytes(path, encoded, mode=mode)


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


def extract_cookie_value(raw_cookie: str | None, cookie_name: str) -> str | None:
    if not raw_cookie or not cookie_name:
        return None
    if any((ord(c) < 32 and c != "\t") or ord(c) == 127 for c in raw_cookie):
        return None
    try:
        parsed = SimpleCookie(raw_cookie)
        morsel = parsed.get(cookie_name)
        if morsel is not None:
            val = morsel.value
            if any(ord(c) < 32 or ord(c) == 127 for c in val) or ";" in val:
                return None
            return val
    except CookieError:
        pass
    for segment in raw_cookie.split(";"):
        if "=" not in segment:
            continue
        k, v = segment.split("=", 1)
        if k.strip() != cookie_name:
            continue
        cleaned = v.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]
        if any(ord(c) < 32 or ord(c) == 127 for c in cleaned) or ";" in cleaned:
            return None
        return cleaned
    return None


def normalize_admin_users(admin_users: set[str] | list[str] | tuple[str, ...] | None, user_id: str) -> set[str]:
    raw_owner = (user_id or "u10001").strip() or "u10001"
    base_uid = raw_owner if raw_owner.startswith("u") else f"u{raw_owner}"
    base_num = base_uid.lstrip("u")
    if admin_users is None:
        return {base_uid, base_num}
    normalized: set[str] = set()
    for raw in admin_users:
        entry = str(raw).strip()
        if not entry:
            continue
        normalized.add(entry)
        if re.fullmatch(r"u?[0-9]+", entry):
            num = entry.lstrip("u")
            normalized.add(f"u{num}")
            normalized.add(num)
    return normalized


def account_in_admin_users(account: str | None, admin_users: set[str]) -> bool:
    cleaned = (account or "").strip()
    if not cleaned:
        return False
    if cleaned in admin_users:
        return True
    if re.fullmatch(r"u?[0-9]+", cleaned):
        num = cleaned.lstrip("u")
        return (f"u{num}" in admin_users) or (num in admin_users)
    return False


def load_native_access_and_proxy_token(
    *,
    native_access_file: Path | None,
    proxy_token_file: Path | None,
    owner_uid: str,
    optional_native_access: bool = False,
) -> tuple[set[str] | None, str | None]:
    raw_owner = (owner_uid or "").strip()
    owner_norm = raw_owner if raw_owner.startswith("u") else f"u{raw_owner}"
    admin_users: set[str] | None = None
    na_loaded = False
    if native_access_file is not None:
        na_path = Path(native_access_file)
        if not (optional_native_access and not na_path.exists() and not na_path.is_symlink()):
            try:
                access = json.loads(
                    read_regular_file_bytes(na_path, max_bytes=65536).decode("utf-8")
                )
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, SecurityBoundaryError) as exc:
                raise SystemExit(f"Invalid native access configuration {na_path}: {exc}") from exc
            if not isinstance(access, dict):
                raise SystemExit("Native access configuration must be a JSON object")
            raw_acc_uid = access.get("user_id")
            if not isinstance(raw_acc_uid, str):
                raise SystemExit("Native access configuration does not match service owner")
            acc_uid_raw = raw_acc_uid.strip()
            acc_uid = acc_uid_raw if acc_uid_raw.startswith("u") else f"u{acc_uid_raw}"
            allowed = access.get("allowed_users")
            if (
                not acc_uid_raw
                or acc_uid != owner_norm
                or not isinstance(allowed, list)
                or not allowed
                or not all(isinstance(u, str) for u in allowed)
            ):
                raise SystemExit("Native access configuration does not match service owner")
            admin_users = {u.strip() for u in allowed if u.strip()}
            if not admin_users:
                raise SystemExit("Native access configuration has no valid allowed_users")
            na_loaded = True

    proxy_token: str | None = None
    explicit_token_path = Path(proxy_token_file) if proxy_token_file is not None else None
    candidate_token_path = explicit_token_path
    if candidate_token_path is None and native_access_file is not None and na_loaded:
        candidate_token_path = Path(native_access_file).parent / "gateway-proxy-token"

    if candidate_token_path is not None:
        if explicit_token_path is not None or candidate_token_path.exists() or candidate_token_path.is_symlink():
            try:
                tok = read_regular_file_bytes(candidate_token_path, max_bytes=4096).decode("utf-8").strip()
            except (OSError, UnicodeDecodeError, SecurityBoundaryError) as exc:
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}") from exc
            if len(tok) < 20 or not all(0x20 < ord(ch) < 0x7F for ch in tok):
                raise SystemExit(f"Invalid gateway proxy token file: {candidate_token_path}")
            proxy_token = tok

    return admin_users, proxy_token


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

