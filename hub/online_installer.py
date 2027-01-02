"""Stage 2 online installer: host prechecks, TTY prompts, owner resolution, and deploy handoff."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

try:
    import termios
except ImportError:  # pragma: no cover - non-POSIX fallback
    termios = None  # type: ignore[assignment]

HUB_BASE_POSIX = "/data/plugin/plugin-hub"
TRUST_ANCHOR_POSIX = f"{HUB_BASE_POSIX}/trusted-repository-public.pem"
LAN_AUTH_POSIX = f"{HUB_BASE_POSIX}/security/lan-auth.json"
LAN_CERT_POSIX = f"{HUB_BASE_POSIX}/tls/lan-cert.pem"
MIN_DISK_FREE_BYTES = 128 * 1024 * 1024
RECOMMENDED_DISK_FREE_BYTES = 256 * 1024 * 1024
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_ATTEMPTS = 5
PASSWORD_ENCODING_ERROR = "管理密码不是有效的 UTF-8，本次未保存密码。请将 SSH 客户端或密码输入文件切换为 UTF-8 后重试。"
SEMVER_RE = re.compile(r"^v?([0-9]+)\.([0-9]+)\.([0-9]+)$")
USER_ID_RE = re.compile(r"^u?[0-9]{1,20}$")
LIST_FILENAME_RE = re.compile(r"^u([0-9]{1,20})\.list$")
STANDARD_POSIX_PATH_DIRS: tuple[str, ...] = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)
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



def run_stage2(
    args: argparse.Namespace,
    *,
    resolved_root: Path,
    isolated_root: bool,
    expected_fp: str,
    resolve_release: Callable[[], dict[str, Any]],
    fetch_stage_dir: Callable[[dict[str, Any], Path], Path],
    pre_extracted_stage_dir: Path | None = None,
    pre_extracted_release: dict[str, Any] | None = None,
    tty_factory: Callable[[], InteractiveTerminal | None] = open_interactive_terminal,
    deploy_runner: Callable[..., dict[str, Any]] = _invoke_deploy_script,
) -> int:
    """Execute Stage 2: prechecks, existing-Hub inspection, owner/password prompts, and deploy."""
    run_host_prechecks(resolved_root, isolated_root)
    existing = inspect_existing_hub(resolved_root, expected_fp)
    tty = tty_factory()
    try:
        owner_id = resolve_owner_id(resolved_root, args.user_id, tty)
        release = pre_extracted_release if pre_extracted_release is not None else resolve_release()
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
        work_dir: Path | None = None
        if pre_extracted_stage_dir is not None:
            stage_dir = pre_extracted_stage_dir
        else:
            data_dir.mkdir(parents=True, exist_ok=True)
            work_dir = Path(tempfile.mkdtemp(prefix="xmhub-install.", dir=data_dir))
        try:
            if work_dir is not None:
                stage_dir = fetch_stage_dir(release, work_dir)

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
            if work_dir is not None:
                shutil.rmtree(work_dir, ignore_errors=True)
                if created_data_dir and args.dry_run:
                    with suppress(OSError):
                        data_dir.rmdir()
    finally:
        if tty is not None:
            tty.close()
