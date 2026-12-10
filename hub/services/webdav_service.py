"""First-party zero-trust backend for WebDAV File Bridge (`webdav`).

Security & Functional Invariants:
- HTTPS access toggle (port 5006) & guest read-only sandbox settings persisted in `0600` state,
  with shared root anchored inside `DataPoolSandbox` (`/nas/pool0/<owner>/data`).
- Remote WebDAV connection store with SSRF blocking (loopback, `0.0.0.0`, link-local `169.254.0.0/16`
  cloud metadata, and non-HTTP(S) schemes) and zero-secret echo (`password` stored in `0600`
  `webdav-secrets.json`, never returned to the frontend).
- NAS directory listing & mkdir via `DataPoolSandbox`; remote directory listing & mkdir via normalized
  POSIX path validation (`..` blocked) and fixed-argument `rclone` / WebDAV gateway (`shell=False`,
  credentials passed via environment variables rather than `argv`).
- Bidirectional scheduled sync tasks (`upload` / `download`, `manual` / `1h` / `6h` / `24h`) with
  route summary computation and Type B completion confirmation.
"""

from __future__ import annotations

import argparse
import collections
import copy
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import tempfile
import threading
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable

from .webdav_cloud import (
    CLOUD_SITES, DAV_PROVIDERS, OAUTH_OPTIONS, account_config, invalid_account, parse_account, refreshed_account,
    token_expiry,
)

from .webdav_remote import WebdavRemote
from .webdav_share import WebdavShare

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_json,
    ensure_private_dir,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    resolve_data_owner_ids,
    sigterm_shutdown_context,
)

try:
    from .. import log_utils as _log_utils
except ImportError:  # pragma: no cover - isolated tests without hub.log_utils
    _log_utils = None


def _log(level: int, event: str, *, persist: bool = False, **fields: Any) -> None:
    if _log_utils is None:
        return
    try:
        logger = _log_utils.get_service_logger("webdav")
        _log_utils.log_event(logger, level, event, persist=persist, **fields)
    except Exception:
        pass


SCHEDULE_LABELS: dict[str, str] = {
    "manual": "仅手动触发",
    "15m": "每 15 分钟",
    "1h": "每 1 小时",
    "6h": "每 6 小时",
    "24h": "每 24 小时",
}
SCHEDULE_INTERVAL_SEC: dict[str, int] = {
    "15m": 900,
    "1h": 3600,
    "6h": 21600,
    "24h": 86400,
}
SAFE_SUBFOLDER_RE = re.compile(r"^[^/\x00-\x1f\x7f\\]{1,120}$")
_IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
_IPV6_COMPAT_NETWORK = ipaddress.IPv6Network("::/96")
_IPV6_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")
MAX_WEBDAV_STATE_JSON_BYTES = 16 * 1024 * 1024
MAX_WEBDAV_SECRETS_JSON_BYTES = 16 * 1024 * 1024


def _assert_bounded_private_json(payload: Any, *, max_bytes: int, label: str) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise SecurityBoundaryError(
            "FILE_TOO_LARGE",
            f"WebDAV {label}序列化体积超出安全读写上限",
            int(HTTPStatus.BAD_REQUEST),
        )


def _write_bounded_private_json(path: Path, payload: Any, *, max_bytes: int, label: str) -> None:
    _assert_bounded_private_json(payload, max_bytes=max_bytes, label=label)
    atomic_write_private_json(path, payload, mode=0o600)


def validate_remote_webdav_url(raw_url: str, *, resolve_dns: bool = False) -> str:
    if not isinstance(raw_url, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_url):
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 地址格式非法或包含控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    trimmed = raw_url.strip()
    if not trimmed or len(trimmed) > 512:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 地址不能为空或超出长度限制",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        parsed = urllib.parse.urlparse(trimmed)
        parsed_port = parsed.port
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 地址或端口格式无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if parsed_port is not None and not (1 <= parsed_port <= 65535):
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 端口超出合法范围",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_SCHEME",
            "远程 WebDAV 连接仅允许 http:// 或 https:// 协议",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\\" in parsed.netloc or "\\" in parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 主机名包含非法反斜杠字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.username or parsed.password:
        raise SecurityBoundaryError(
            "URL_EMBEDDED_CREDENTIALS_DENIED",
            "禁止在 URL 中内嵌账号密码，请使用独立凭据字段提交",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        host = parsed.hostname.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 主机名编码无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if not host or "%" in parsed.hostname or "%" in host:
        raise SecurityBoundaryError(
            "SSRF_ADDRESS_DENIED",
            "禁止使用包含网卡作用域标识或空主机名的远端地址",
        )
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
    ):
        raise SecurityBoundaryError("SSRF_LOOPBACK_DENIED", "禁止将远程 WebDAV 地址指向宿主机回环地址")

    def _unwrap_ips(
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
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

    def _is_forbidden_dav_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return bool(
            ip_obj.is_loopback
            or ip_obj.is_unspecified
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _IPV4_THIS_NETWORK)
            or (
                isinstance(ip_obj, ipaddress.IPv6Address)
                and (ip_obj in _IPV6_COMPAT_NETWORK or ip_obj in _IPV6_LOCAL_NAT64_NETWORK)
            )
        )

    def _check_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(_is_forbidden_dav_ip(candidate) for candidate in _unwrap_ips(ip_obj)):
            raise SecurityBoundaryError(
                "SSRF_ADDRESS_DENIED",
                "禁止连接回环地址、未指定地址或链路本地元数据网段",
            )

    try:
        _check_ip(host)
    except ValueError:
        labels = [lbl for lbl in host.split(".") if lbl]
        if labels and all(re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]+)", lbl) for lbl in labels):
            raise SecurityBoundaryError(
                "SSRF_ADDRESS_DENIED",
                "禁止使用简写、十进制整数、八进制或十六进制非标准 IPv4 地址",
            )
        try:
            packed = socket.inet_aton(host)
            _check_ip(str(ipaddress.IPv4Address(packed)))
            raise SecurityBoundaryError(
                "SSRF_ADDRESS_DENIED",
                "禁止使用非标准编码的 IPv4 字面量地址",
            )
        except OSError:
            pass
        if resolve_dns:
            try:
                infos = socket.getaddrinfo(host, parsed_port or (443 if parsed.scheme == "https" else 80))
                for info in infos:
                    _check_ip(info[4][0])
            except SecurityBoundaryError:
                raise
            except OSError:
                pass
    return trimmed


def _webdav_origin_id(raw_url: str) -> str:
    try:
        parsed = urllib.parse.urlparse(raw_url)
        parsed_port = parsed.port
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_WEBDAV_URL",
            "远程 WebDAV 地址或端口格式无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    scheme = parsed.scheme.lower()
    raw_host = (parsed.hostname or "").strip("[]")
    try:
        host = raw_host.encode("idna").decode("ascii").lower().rstrip(".") if raw_host else ""
    except UnicodeError:
        host = raw_host.lower().rstrip(".")
    port = parsed_port if parsed_port is not None else (443 if scheme == "https" else 80)
    return f"{scheme}://{host}:{port}"


def normalize_remote_dav_path(raw_path: str) -> str:
    if not isinstance(raw_path, str):
        raise SecurityBoundaryError("INVALID_REMOTE_PATH", "远端目录路径必须为字符串", int(HTTPStatus.BAD_REQUEST))
    if (
        not raw_path
        or "\\" in raw_path
        or not raw_path.startswith("/")
        or any(ord(c) < 32 or ord(c) == 127 for c in raw_path)
    ):
        raise SecurityBoundaryError(
            "INVALID_REMOTE_PATH",
            "远端 WebDAV 目录路径必须以 / 开头且不含非法字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    parts = [seg for seg in raw_path.split("/") if seg != ""]
    if any(seg in (".", "..") or not seg.strip() for seg in parts):
        raise SecurityBoundaryError("REMOTE_PATH_TRAVERSAL_DENIED", "远端目录路径禁止包含 .. 或空白目录段")
    return "/" + "/".join(parts) if parts else "/"


MAX_RCLONE_STDOUT_BYTES = 512 * 1024
MAX_RCLONE_STDERR_BYTES = 128 * 1024


def _read_stream_head_bounded(stream: Any, max_bytes: int) -> bytes:
    """Read subprocess pipe while keeping at most the first `max_bytes` in RAM and draining excess."""
    if stream is None:
        return b""
    buf = bytearray()
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            rem = max_bytes - len(buf)
            if rem > 0:
                buf.extend(chunk[:rem])
    finally:
        try:
            stream.close()
        except OSError:
            pass
    return bytes(buf)


def _default_rclone_runner(
    rclone_bin: str,
    args: list[str],
    *,
    dav_url: str,
    username: str,
    password: str,
    provider: str = "webdav",
    config_path: str = "",
    timeout_sec: float = 60.0,
    download_data_root: Path | None = None,
    stop_event: threading.Event | None = None,
    active_procs: set[Any] | None = None,
    active_procs_lock: threading.Lock | None = None,
) -> tuple[int, str, str]:
    if stop_event is not None and stop_event.is_set():
        return 130, "", "rclone aborted on service shutdown"
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith("RCLONE_")
    }
    env["RCLONE_CONFIG"] = config_path
    # Obscure password via `rclone obscure -` over stdin so raw password NEVER appears in process argv!
    obscured = ""
    if password:
        try:
            obs = subprocess.run(
                [rclone_bin, "--config", "", "obscure", "-"],
                input=password,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10.0,
                check=False,
            )
        except (FileNotFoundError, OSError) as exc:
            return 127, "", str(exc)
        except subprocess.TimeoutExpired:
            return 124, "", "rclone obscure timed out"
        if obs.returncode != 0:
            return obs.returncode, "", obs.stderr
        obscured = obs.stdout.strip()
    if stop_event is not None and stop_event.is_set():
        return 130, "", "rclone aborted on service shutdown"
    if provider in DAV_PROVIDERS:
        env["RCLONE_CONFIG_REMOTE_TYPE"] = "webdav"
        env["RCLONE_CONFIG_REMOTE_URL"] = dav_url
        env["RCLONE_CONFIG_REMOTE_VENDOR"] = "other"
    elif provider == "pikpak":
        env["RCLONE_CONFIG_REMOTE_TYPE"] = "pikpak"
    if username:
        env["RCLONE_CONFIG_REMOTE_USER"] = username
    if obscured:
        env["RCLONE_CONFIG_REMOTE_PASS"] = obscured

    if args and args[0] in ("copy", "copyto"):
        stall_sec = max(0.05, float(timeout_sec)) if timeout_sec and timeout_sec > 0 else 300.0
        copy_args = list(args)
        extra_flags: list[str] = []
        if "--use-json-log" not in copy_args:
            extra_flags.append("--use-json-log")
        if not any(a == "--transfers" or a.startswith("--transfers=") for a in copy_args):
            extra_flags.append("--transfers=2")
        if not any(a == "--checkers" or a.startswith("--checkers=") for a in copy_args):
            extra_flags.append("--checkers=4")
        if not any(a == "--buffer-size" or a.startswith("--buffer-size=") for a in copy_args):
            extra_flags.append("--buffer-size=4M")
        if not any(a.startswith("--stats=") for a in copy_args):
            stats_interval = min(5.0, max(0.05, stall_sec / 3.0))
            extra_flags.extend(["--stats-log-level=NOTICE", f"--stats={stats_interval:.2f}s"])
        if extra_flags:
            copy_args = [args[0], *extra_flags, *copy_args[1:]]
        popen_args = [rclone_bin, "--config", config_path, *copy_args]
        popen_kwargs: dict[str, Any] = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if download_data_root is not None and os.name == "posix":
            owner_ids = resolve_data_owner_ids(download_data_root)
            if owner_ids is None:
                return 1, "", "Cannot determine the NAS file owner for this download"
            uid, gid = owner_ids
            popen_kwargs.update(user=uid, group=gid, umask=0o007)
            if os.geteuid() == 0:
                # The owner's supplementary groups grant traversal through /nas/pool0.
                popen_kwargs["extra_groups"] = os.getgrouplist(download_data_root.parent.name, gid)
        if active_procs_lock is not None:
            with active_procs_lock:
                if stop_event is not None and stop_event.is_set():
                    return 130, "", "rclone aborted on service shutdown"
                try:
                    proc = subprocess.Popen(popen_args, **popen_kwargs)
                except (FileNotFoundError, OSError) as exc:
                    return 127, "", str(exc)
                if active_procs is not None:
                    active_procs.add(proc)
        else:
            if stop_event is not None and stop_event.is_set():
                return 130, "", "rclone aborted on service shutdown"
            try:
                proc = subprocess.Popen(popen_args, **popen_kwargs)
            except (FileNotFoundError, OSError) as exc:
                return 127, "", str(exc)

        out_thread: threading.Thread | None = None
        err_thread: threading.Thread | None = None
        stdout_tail: collections.deque[str] = collections.deque(maxlen=256)
        stderr_tail: collections.deque[str] = collections.deque(maxlen=256)
        stalled = False
        aborted = False
        try:
            progress_lock = threading.Lock()
            last_progress = [time.monotonic()]
            watermarks = {"bytes": 0, "checks": 0, "transfers": 0, "deletes": 0}

            def _inspect_progress(line: str) -> None:
                stripped = line.strip()
                if not stripped.startswith("{"):
                    return
                try:
                    entry = json.loads(stripped)
                except ValueError:
                    return
                if not isinstance(entry, dict):
                    return
                stats = entry.get("stats")
                if isinstance(stats, dict):
                    try:
                        b = int(stats.get("bytes") or 0)
                        transferring = stats.get("transferring")
                        if isinstance(transferring, list):
                            in_flight = sum(
                                int(it.get("bytes") or 0)
                                for it in transferring
                                if isinstance(it, dict)
                            )
                            b = max(b, in_flight)
                        c = int(stats.get("checks") or 0)
                        tr = int(stats.get("transfers") or 0)
                        dl = int(stats.get("deletes") or 0)
                    except (ValueError, TypeError):
                        return
                    with progress_lock:
                        if (
                            b > watermarks["bytes"]
                            or c > watermarks["checks"]
                            or tr > watermarks["transfers"]
                            or dl > watermarks["deletes"]
                        ):
                            watermarks["bytes"] = max(watermarks["bytes"], b)
                            watermarks["checks"] = max(watermarks["checks"], c)
                            watermarks["transfers"] = max(watermarks["transfers"], tr)
                            watermarks["deletes"] = max(watermarks["deletes"], dl)
                            last_progress[0] = time.monotonic()
                    return
                if "object" in entry:
                    with progress_lock:
                        last_progress[0] = time.monotonic()

            def _drain_stream(
                pipe: Any,
                sink: collections.deque[str],
                track_progress: bool,
            ) -> None:
                if pipe is None:
                    return
                try:
                    for ln in pipe:
                        sink.append(ln)
                        if track_progress:
                            _inspect_progress(ln)
                finally:
                    try:
                        pipe.close()
                    except OSError:
                        pass

            out_thread = threading.Thread(
                target=_drain_stream,
                args=(proc.stdout, stdout_tail, False),
                daemon=True,
            )
            err_thread = threading.Thread(
                target=_drain_stream,
                args=(proc.stderr, stderr_tail, True),
                daemon=True,
            )
            out_thread.start()
            err_thread.start()
            poll_step = min(0.2, max(0.02, stall_sec / 5.0))
            while proc.poll() is None:
                if stop_event is not None and stop_event.is_set():
                    aborted = True
                    try:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                            proc.wait(timeout=5.0)
                        except (subprocess.TimeoutExpired, OSError):
                            pass
                    except OSError:
                        pass
                    break
                with progress_lock:
                    idle_elapsed = time.monotonic() - last_progress[0]
                if idle_elapsed >= stall_sec:
                    stalled = True
                    try:
                        proc.kill()
                        proc.wait(timeout=5.0)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    break
                if stop_event is not None:
                    stop_event.wait(poll_step)
                else:
                    time.sleep(poll_step)
        finally:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=5.0)
                except (subprocess.TimeoutExpired, OSError):
                    pass
            if active_procs is not None and active_procs_lock is not None:
                with active_procs_lock:
                    active_procs.discard(proc)
            if out_thread is not None:
                out_thread.join(timeout=1.0)
            if err_thread is not None:
                err_thread.join(timeout=1.0)

        out_str = "".join(stdout_tail)
        err_str = "".join(stderr_tail)
        if not stalled and stop_event is not None and stop_event.is_set() and proc.poll() != 0:
            aborted = True
        if aborted:
            return 130, out_str, (err_str + "\nrclone copy aborted on service shutdown").lstrip("\n")
        if stalled:
            return 124, out_str, (err_str + "\nrclone copy stalled without progress").lstrip("\n")
        return int(proc.returncode or 0), out_str, err_str

    try:
        proc = subprocess.Popen(
            [rclone_bin, "--config", config_path, *args],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (FileNotFoundError, OSError) as exc:
        return 127, "", str(exc)

    out_holder: list[bytes] = [b""]
    err_holder: list[bytes] = [b""]
    t_out = threading.Thread(
        target=lambda: out_holder.__setitem__(0, _read_stream_head_bounded(proc.stdout, MAX_RCLONE_STDOUT_BYTES)),
        daemon=True,
    )
    t_err = threading.Thread(
        target=lambda: err_holder.__setitem__(0, _read_stream_head_bounded(proc.stderr, MAX_RCLONE_STDERR_BYTES)),
        daemon=True,
    )
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        out_t = out_holder[0].decode("utf-8", errors="replace")
        err_t = err_holder[0].decode("utf-8", errors="replace")
        return 124, out_t, (err_t + "\nrclone command timed out").lstrip("\n")
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return (
        rc,
        out_holder[0].decode("utf-8", errors="replace"),
        err_holder[0].decode("utf-8", errors="replace"),
    )


class WebdavBackend:
    """Zero-trust WebDAV server configuration, connection store, and bidirectional rclone sync manager."""

    def __init__(
        self,
        *,
        state_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        rclone_bin: str = "/data/plugin/webdav/current/bin/rclone",
        rclone_runner: Callable[..., tuple[int, str, str]] = _default_rclone_runner,
        wall_clock: Callable[[], float] = time.time,
        auto_start_scheduler: bool = True,
        scheduler_poll_sec: float = 1.0,
        stall_timeout_sec: float = 300.0,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        max_state_bytes: int = MAX_WEBDAV_STATE_JSON_BYTES,
        max_secrets_bytes: int = MAX_WEBDAV_SECRETS_JSON_BYTES,
        free_space_reader: Callable[[Path], tuple[int, int] | None] | None = None,
        min_free_reserve_bytes: int | None = None,
    ) -> None:
        if max_state_bytes <= 0 or max_secrets_bytes <= 0:
            raise ValueError("max_state_bytes and max_secrets_bytes must be positive integers")
        self.max_state_bytes = int(max_state_bytes)
        self.max_secrets_bytes = int(max_secrets_bytes)
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.state_file = self.state_dir / "webdav-state.json"
        self.secrets_file = self.state_dir / "webdav-secrets.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
            free_space_reader=free_space_reader,
            min_free_reserve_bytes=min_free_reserve_bytes,
        )
        self.rclone_bin = rclone_bin
        self.rclone_runner = rclone_runner
        self.wall_clock = wall_clock
        self.scheduler_poll_sec = max(0.05, float(scheduler_poll_sec))
        self.stall_timeout_sec = max(0.05, float(stall_timeout_sec))
        self._lock = threading.RLock()
        self._running_task_ids: set[str] = set()
        self._worker_threads: set[threading.Thread] = set()
        self._active_procs_lock = threading.Lock()
        self._active_procs: set[Any] = set()
        self._stop_event = threading.Event()
        self._state = self._load_state()
        self._secrets, self._disk_secrets = self._load_secrets_for_state(self._state)
        self._scheduler_thread: threading.Thread | None = None
        self._sharing_lock = threading.RLock()
        self.share = WebdavShare(self.state_dir, self.sandbox, self.rclone_bin)
        self.remote = WebdavRemote(self.state_dir, str(Path(self.rclone_bin).with_name("frpc")), self.share.status)
        self.share.restore()
        if auto_start_scheduler:
            self._scheduler_thread = threading.Thread(
                target=self._scheduler_loop,
                name="webdav-sync-scheduler",
                daemon=True,
            )
            self._scheduler_thread.start()

    def close(self) -> None:
        self._stop_event.set()
        with self._sharing_lock:
            self.remote.close()
            self.share.close()
        with self._active_procs_lock:
            procs = list(self._active_procs)
        for proc in procs:
            try:
                if proc.poll() is None:
                    proc.terminate()
            except OSError:
                pass
        t = self._scheduler_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        with self._lock:
            workers = list(self._worker_threads)
        for wt in workers:
            if wt.is_alive() and wt is not threading.current_thread():
                wt.join(timeout=2.0)
        with self._active_procs_lock:
            remaining_procs = list(self._active_procs)
        for proc in remaining_procs:
            try:
                if proc.poll() is None:
                    proc.kill()
            except OSError:
                pass

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(self.scheduler_poll_sec):
            try:
                self.tick_scheduler()
                with self._sharing_lock:
                    if not self._stop_event.is_set():
                        self.share.tick()
                        self.remote.tick()
            except Exception:
                pass

    def configure_share(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._sharing_lock:
            self.remote.suspend()
            try:
                return self.share.configure(body)
            finally:
                self.remote.tick()

    def configure_remote(self, body: dict[str, Any]) -> dict[str, Any]:
        with self._sharing_lock:
            return self.remote.configure(body)

    def _load_state(self) -> dict[str, Any]:
        loaded = read_private_json(
            self.state_file,
            default=None,
            max_bytes=self.max_state_bytes,
        )
        if isinstance(loaded, dict):
            now = int(self.wall_clock())
            tasks: list[dict[str, Any]] = []
            for raw_t in list(loaded.get("tasks") or []):
                if not isinstance(raw_t, dict):
                    continue
                t = dict(raw_t)
                if t.get("status") == "running":
                    t["status"] = "queued"
                    t["serverConfirmedCompleted"] = False
                    if not str(t.get("lastRunText") or "").strip() or "正在同步" in str(t.get("lastRunText") or ""):
                        t["lastRunText"] = "上次运行未完成 · 等待重新执行"
                t.pop("activeRunTarget", None)
                sched = str(t.get("schedule") or "manual")
                interval = SCHEDULE_INTERVAL_SEC.get(sched)
                if interval and not isinstance(t.get("nextRunAt"), (int, float)):
                    t["nextRunAt"] = now + interval
                tasks.append(t)
            return {
                "httpsEnabled": bool(loaded.get("httpsEnabled", True)),
                "httpsPort": 5006,
                "readOnlyGuest": bool(loaded.get("readOnlyGuest", False)),
                "connections": list(loaded.get("connections") or []),
                "tasks": tasks,
            }
        return {
            "httpsEnabled": True,
            "httpsPort": 5006,
            "readOnlyGuest": False,
            "connections": [],
            "tasks": [],
        }

    def _load_secrets_for_state(
        self, state: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        loaded = read_private_json(
            self.secrets_file,
            default={},
            max_bytes=self.max_secrets_bytes,
        )
        raw_disk: dict[str, Any] = {}
        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if not isinstance(k, str):
                    continue
                if isinstance(v, dict):
                    raw_disk[k] = {
                        "origin": str(v.get("origin") or ""),
                        "password": str(v.get("password") or ""),
                    }
                elif isinstance(v, str):
                    raw_disk[k] = v

        active_secrets: dict[str, Any] = {}
        referenced_disk: dict[str, Any] = {}
        for conn in state.get("connections") or []:
            if not isinstance(conn, dict):
                continue
            cid = str(conn.get("id") or "")
            if not cid:
                continue
            ref = conn.get("secretRef")
            disk_key = str(ref) if isinstance(ref, str) and ref else cid
            if disk_key in raw_disk:
                val = raw_disk[disk_key]
                active_secrets[cid] = copy.deepcopy(val)
                referenced_disk[disk_key] = copy.deepcopy(val)

        if raw_disk != referenced_disk and self.secrets_file.exists():
            try:
                _write_bounded_private_json(
                    self.secrets_file,
                    referenced_disk,
                    max_bytes=self.max_secrets_bytes,
                    label="凭据存储",
                )
                raw_disk = referenced_disk
            except (OSError, SecurityBoundaryError):
                pass
        return active_secrets, raw_disk

    def _resolve_connection_secret_locked(self, conn: dict[str, Any]) -> str:
        entry = self._secrets.get(conn["id"])
        if isinstance(entry, dict):
            if entry.get("origin") == _webdav_origin_id(str(conn.get("url") or "")):
                return str(entry.get("password") or "")
            return ""
        if isinstance(entry, str):
            return entry
        return ""

    def _persist_locked(self) -> None:
        referenced_secrets: dict[str, Any] = {}
        for conn in self._state.get("connections", []):
            if not isinstance(conn, dict):
                continue
            cid = str(conn.get("id") or "")
            if cid in self._secrets:
                ref = conn.get("secretRef")
                disk_key = str(ref) if isinstance(ref, str) and ref else cid
                referenced_secrets[disk_key] = copy.deepcopy(self._secrets[cid])

        new_or_changed = {
            k: v
            for k, v in referenced_secrets.items()
            if self._disk_secrets.get(k) != v
        }
        staged_secrets = (
            {**self._disk_secrets, **new_or_changed}
            if new_or_changed
            else None
        )

        # Pre-validate all candidate files before replacing any persisted file on disk,
        # including the two-phase staged secrets payload that temporarily holds old + new secretRefs.
        if staged_secrets is not None:
            _assert_bounded_private_json(
                staged_secrets,
                max_bytes=self.max_secrets_bytes,
                label="凭据存储",
            )
        _assert_bounded_private_json(
            self._state,
            max_bytes=self.max_state_bytes,
            label="状态配置",
        )
        _assert_bounded_private_json(
            referenced_secrets,
            max_bytes=self.max_secrets_bytes,
            label="凭据存储",
        )

        if staged_secrets is not None:
            _write_bounded_private_json(
                self.secrets_file,
                staged_secrets,
                max_bytes=self.max_secrets_bytes,
                label="凭据存储",
            )
            self._disk_secrets = staged_secrets

        _write_bounded_private_json(
            self.state_file,
            self._state,
            max_bytes=self.max_state_bytes,
            label="状态配置",
        )

        if self._disk_secrets != referenced_secrets:
            try:
                _write_bounded_private_json(
                    self.secrets_file,
                    referenced_secrets,
                    max_bytes=self.max_secrets_bytes,
                    label="凭据存储",
                )
                self._disk_secrets = referenced_secrets
            except (OSError, SecurityBoundaryError):
                pass

    def _public_connection_view(self, conn: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": conn["id"],
            "name": conn["name"],
            "provider": conn.get("provider", "webdav"),
            "url": conn["url"],
            "username": conn.get("username", ""),
            "hasPassword": bool(self._resolve_connection_secret_locked(conn)),
        }

    @staticmethod
    def _format_route_summary(
        *,
        conn_name: str,
        nas_path: str,
        remote_path: str,
        direction: str,
    ) -> str:
        nas_ep = f"NAS ({nas_path})"
        rem_ep = f"{conn_name} ({remote_path})"
        if direction == "upload":
            return f"{nas_ep} → {rem_ep}"
        return f"{rem_ep} → {nas_ep}"

    def _build_next_target_locked(self, task: dict[str, Any]) -> dict[str, Any]:
        cid = str(task.get("connectionId") or "")
        conn = next((c for c in self._state.get("connections", []) if c.get("id") == cid), None)
        conn_name = str(conn.get("name") or "") if isinstance(conn, dict) else ""
        if not conn_name:
            conn_name = cid or "已移除连接"
        nas_path = str(task.get("nasPath") or "")
        remote_path = str(task.get("remotePath") or "")
        direction = str(task.get("direction") or "")
        return {
            "connectionId": cid,
            "connectionName": conn_name,
            "url": str(conn.get("url") or "") if isinstance(conn, dict) else "",
            "username": str(conn.get("username") or "") if isinstance(conn, dict) else "",
            "nasPath": nas_path,
            "remotePath": remote_path,
            "direction": direction,
            "routeSummaryText": self._format_route_summary(
                conn_name=conn_name,
                nas_path=nas_path,
                remote_path=remote_path,
                direction=direction,
            ),
        }

    def _compute_route_summary_locked(self, task: dict[str, Any]) -> str:
        return self._build_next_target_locked(task)["routeSummaryText"]

    def _public_task_view_locked(self, task: dict[str, Any]) -> dict[str, Any]:
        view = copy.deepcopy(task)
        view.setdefault("remoteKind", "directory")
        next_target = self._build_next_target_locked(task)
        view["nextTarget"] = next_target
        active_run = view.get("activeRunTarget")
        if view.get("status") == "running" and isinstance(active_run, dict):
            view["routeSummaryText"] = str(active_run.get("routeSummaryText") or next_target["routeSummaryText"])
        else:
            view.pop("activeRunTarget", None)
            view["routeSummaryText"] = next_target["routeSummaryText"]
        if not isinstance(view.get("lastExecution"), dict):
            view["lastExecution"] = None
        return view

    def update_readiness(self) -> tuple[bool, str]:
        with self._lock:
            running_tasks = bool(self._running_task_ids)
        with self._active_procs_lock:
            running_procs = bool(self._active_procs)
        if running_tasks or running_procs:
            return True, "正在执行 WebDAV 文件传输任务"
        return False, ""

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "poolReady": self.sandbox.is_pool_ready(),
                "settings": {
                    "httpsEnabled": bool(self._state["httpsEnabled"]),
                    "httpsPort": 5006,
                    "readOnlyGuest": bool(self._state["readOnlyGuest"]),
                    "sandboxRoot": self.sandbox.default_logical_root,
                },
                "connections": [self._public_connection_view(c) for c in self._state["connections"]],
                "tasks": [self._public_task_view_locked(t) for t in self._state["tasks"]],
                "nasDirectories": self.sandbox.list_directories(),
            }

    def update_settings(
        self,
        *,
        https_enabled: bool | None = None,
        read_only_guest: bool | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            prev_https = bool(self._state["httpsEnabled"])
            prev_guest = bool(self._state["readOnlyGuest"])
            if https_enabled is not None:
                self._state["httpsEnabled"] = bool(https_enabled)
            if read_only_guest is not None:
                self._state["readOnlyGuest"] = bool(read_only_guest)
            try:
                self._persist_locked()
            except Exception:
                self._state["httpsEnabled"] = prev_https
                self._state["readOnlyGuest"] = prev_guest
                raise
            _log(
                logging.INFO,
                "webdav_settings_changed",
                persist=True,
                https_enabled=bool(self._state["httpsEnabled"]),
                read_only_guest=bool(self._state["readOnlyGuest"]),
            )
            return self.get_status()["settings"]

    def upsert_connection(
        self,
        *,
        name: str,
        url: str = "",
        provider: str = "webdav",
        credential: str = "",
        username: str = "",
        password: str = "",
        connection_id: str | None = None,
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        if (
            not cleaned_name
            or len(cleaned_name) > 80
            or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name)
        ):
            raise SecurityBoundaryError(
                "INVALID_CONNECTION_NAME",
                "连接名称长度需在 1 到 80 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(username, str) or any(ord(c) < 32 or ord(c) == 127 for c in username):
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 用户名不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if not isinstance(password, str) or any(ord(c) < 32 or ord(c) == 127 for c in password):
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 密码不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if provider in DAV_PROVIDERS:
            valid_url = validate_remote_webdav_url(url)
        elif provider in CLOUD_SITES:
            valid_url = CLOUD_SITES[provider]
            if provider == "pikpak":
                if not username.strip() or (not connection_id and not password):
                    raise invalid_account("请填写 PikPak 用户名和密码")
                if password:
                    password = json.dumps({"password": password, "device_id": secrets.token_hex(16)})
            else:
                if not credential and not connection_id:
                    raise invalid_account("请粘贴已经完成授权的 rclone 网盘配置")
                username = ""
                password = json.dumps(parse_account(provider, credential)) if credential else ""
        else:
            raise invalid_account("不支持所选网盘类型")
        cleaned_user = username.strip()
        if len(cleaned_user) > 128:
            raise SecurityBoundaryError(
                "INVALID_CREDENTIALS",
                "远程 WebDAV 用户名长度不得超过 128 个字符",
                int(HTTPStatus.BAD_REQUEST),
            )

        new_origin = _webdav_origin_id(valid_url)
        with self._lock:
            if connection_id:
                target = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
                if target is None:
                    raise SecurityBoundaryError(
                        "CONNECTION_NOT_FOUND",
                        "未找到指定的远程 WebDAV 连接",
                        int(HTTPStatus.NOT_FOUND),
                    )
                old_name = str(target.get("name") or "")
                if target.get("provider", "webdav") != provider:
                    raise invalid_account("更换网盘类型时请新建连接")
                old_url = str(target.get("url") or "")
                old_origin = _webdav_origin_id(old_url)
                old_user = str(target.get("username") or "")
                endpoint_changed = (old_url != valid_url) or (old_user != cleaned_user) or (
                    provider in OAUTH_OPTIONS and bool(credential)
                )
                had_secret = bool(self._resolve_connection_secret_locked(target))
                if old_origin != new_origin:
                    if (had_secret or cleaned_user) and not password:
                        raise SecurityBoundaryError(
                            "CREDENTIALS_REENTRY_REQUIRED",
                            "更改远程 WebDAV 协议、主机或端口时必须重新输入密码，禁止跨站点复用已保存凭据",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                elif old_user != cleaned_user and had_secret and not password:
                    raise SecurityBoundaryError(
                        "CREDENTIALS_REENTRY_REQUIRED",
                        "更改远程 WebDAV 登录用户名时必须重新输入密码",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                prev_target = dict(target)
                had_prev_secret_key = connection_id in self._secrets
                prev_secret_val = (
                    dict(self._secrets[connection_id])
                    if isinstance(self._secrets.get(connection_id), dict)
                    else self._secrets.get(connection_id)
                )
                if old_origin != new_origin and not password:
                    target.pop("secretRef", None)
                    self._secrets.pop(connection_id, None)
                target["name"] = cleaned_name
                target["url"] = valid_url
                target["username"] = cleaned_user
                if password:
                    target["secretRef"] = f"sec-{secrets.token_hex(8)}"
                    self._secrets[connection_id] = {"origin": new_origin, "password": password}
                elif connection_id in self._secrets and not target.get("secretRef"):
                    target["secretRef"] = f"sec-{secrets.token_hex(8)}"
                prev_task_snaps: list[tuple[dict[str, Any], dict[str, Any]]] = []
                for task_item in self._state["tasks"]:
                    if isinstance(task_item, dict) and task_item.get("connectionId") == connection_id:
                        prev_task_snaps.append((task_item, copy.deepcopy(task_item)))
                        is_running = (
                            task_item.get("id") in self._running_task_ids
                            or task_item.get("status") == "running"
                        )
                        if endpoint_changed:
                            if not is_running and (
                                task_item.get("status") in ("completed", "failed")
                                or bool(task_item.get("serverConfirmedCompleted"))
                            ):
                                if not isinstance(task_item.get("lastExecution"), dict):
                                    old_route = self._format_route_summary(
                                        conn_name=old_name or connection_id,
                                        nas_path=str(task_item.get("nasPath") or ""),
                                        remote_path=str(task_item.get("remotePath") or ""),
                                        direction=str(task_item.get("direction") or ""),
                                    )
                                    task_item["lastExecution"] = {
                                        "connectionId": connection_id,
                                        "connectionName": old_name or connection_id,
                                        "url": old_url,
                                        "username": old_user,
                                        "nasPath": str(task_item.get("nasPath") or ""),
                                        "remotePath": str(task_item.get("remotePath") or ""),
                                        "direction": str(task_item.get("direction") or ""),
                                        "routeSummaryText": old_route,
                                        "status": str(task_item.get("status") or "completed"),
                                        "serverConfirmedCompleted": bool(
                                            task_item.get("serverConfirmedCompleted")
                                        ),
                                        "lastRunAt": task_item.get("lastRunAt"),
                                        "lastRunText": str(task_item.get("lastRunText") or ""),
                                    }
                                task_item["status"] = "queued"
                                task_item["serverConfirmedCompleted"] = False
                                task_item["lastRunText"] = f"连接目标已变更为 {cleaned_name} · 等待执行"
                        else:
                            # Display-name-only update: keep completion/running state live and update matching summaries
                            active_run = task_item.get("activeRunTarget")
                            if is_running and isinstance(active_run, dict):
                                active_run["connectionName"] = cleaned_name
                                active_run["routeSummaryText"] = self._format_route_summary(
                                    conn_name=cleaned_name,
                                    nas_path=str(active_run.get("nasPath") or ""),
                                    remote_path=str(active_run.get("remotePath") or ""),
                                    direction=str(active_run.get("direction") or ""),
                                )
                            last_exec = task_item.get("lastExecution")
                            if (
                                isinstance(last_exec, dict)
                                and str(last_exec.get("url") or "") == valid_url
                                and str(last_exec.get("username") or "") == cleaned_user
                                and task_item.get("status") in ("completed", "failed")
                            ):
                                last_exec["connectionName"] = cleaned_name
                                last_exec["routeSummaryText"] = self._format_route_summary(
                                    conn_name=cleaned_name,
                                    nas_path=str(last_exec.get("nasPath") or ""),
                                    remote_path=str(last_exec.get("remotePath") or ""),
                                    direction=str(last_exec.get("direction") or ""),
                                )

                        active_run_cur = task_item.get("activeRunTarget")
                        if is_running and isinstance(active_run_cur, dict):
                            task_item["routeSummaryText"] = str(active_run_cur.get("routeSummaryText") or "")
                        else:
                            task_item["routeSummaryText"] = self._compute_route_summary_locked(task_item)
                try:
                    self._persist_locked()
                except Exception:
                    target.clear()
                    target.update(prev_target)
                    for task_item, prev_snap in prev_task_snaps:
                        task_item.clear()
                        task_item.update(prev_snap)
                    if had_prev_secret_key:
                        self._secrets[connection_id] = prev_secret_val
                    else:
                        self._secrets.pop(connection_id, None)
                    raise
                return self._public_connection_view(target)

            cid = f"conn-{secrets.token_hex(6)}"
            conn: dict[str, Any] = {
                "id": cid,
                "name": cleaned_name,
                "provider": provider,
                "url": valid_url,
                "username": cleaned_user,
            }
            if password:
                conn["secretRef"] = f"sec-{secrets.token_hex(8)}"
                self._secrets[cid] = {"origin": new_origin, "password": password}
            self._state["connections"].append(conn)
            try:
                self._persist_locked()
            except Exception:
                self._state["connections"] = [c for c in self._state["connections"] if c["id"] != cid]
                self._secrets.pop(cid, None)
                raise
            return self._public_connection_view(conn)

    def delete_connection(self, *, connection_id: str) -> dict[str, Any]:
        with self._lock:
            in_use = any(t.get("connectionId") == connection_id for t in self._state["tasks"])
            if in_use:
                raise SecurityBoundaryError(
                    "CONNECTION_IN_USE",
                    "仍有同步任务引用该远程 WebDAV 连接，请先删除关联任务",
                    int(HTTPStatus.CONFLICT),
                )
            prev_conns = list(self._state["connections"])
            self._state["connections"] = [c for c in prev_conns if c["id"] != connection_id]
            if len(self._state["connections"]) == len(prev_conns):
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "连接不存在", int(HTTPStatus.NOT_FOUND))
            had_prev_secret = connection_id in self._secrets
            prev_secret_val = (
                dict(self._secrets[connection_id])
                if isinstance(self._secrets.get(connection_id), dict)
                else self._secrets.get(connection_id)
            )
            self._secrets.pop(connection_id, None)
            try:
                self._persist_locked()
            except Exception:
                self._state["connections"] = prev_conns
                if had_prev_secret:
                    self._secrets[connection_id] = prev_secret_val
                raise
            return {"ok": True, "deletedConnectionId": connection_id}

    def _connection_snapshot_locked(self, conn: dict[str, Any]) -> dict[str, str]:
        return {**conn, "password": self._resolve_connection_secret_locked(conn)}

    def _run_connection(self, conn: dict[str, str], args: list[str], **options: Any) -> tuple[int, str, str]:
        provider = conn.get("provider", "webdav")
        kwargs = {"dav_url": conn["url"], "username": conn.get("username", ""), "password": conn["password"], **options}
        if provider in DAV_PROVIDERS:
            return self.rclone_runner(self.rclone_bin, args, **kwargs)

        # rclone rotates tokens in this account's config. The NAS-owner download
        # process needs access to this file, but never to the shared secrets store.
        with self._lock:
            current = next((entry for entry in self._state["connections"] if entry["id"] == conn["id"]), None)
            if current and current.get("secretRef") == conn.get("secretRef"):
                conn["password"] = self._resolve_connection_secret_locked(current)
        fields = json.loads(conn["password"])
        profile = {"type": provider, **fields}
        kwargs["password"] = profile.pop("password", "")
        with tempfile.TemporaryDirectory(prefix="xiaomi-webdav-account-") as tmp:
            config_path = Path(tmp) / "rclone.conf"
            config_path.write_text(account_config(profile), encoding="utf-8")
            config_path.chmod(0o600)
            kwargs.update(provider=provider, config_path=str(config_path))
            if provider == "pikpak" and not fields.get("token"):
                result = self.rclone_runner(self.rclone_bin, [
                    "config", "update", "remote", "config_refresh_token=true", "--no-output",
                ], **{**kwargs, "timeout_sec": 30})
                if result[0]:
                    return result
            download_root = options.get("download_data_root")
            if download_root is not None and os.name == "posix" and os.geteuid() == 0:
                owner_ids = resolve_data_owner_ids(download_root)
                if owner_ids is None:
                    return 1, "", "Cannot determine NAS file owner"
                os.chown(config_path, *owner_ids)
                os.chown(tmp, *owner_ids)
            result = self.rclone_runner(self.rclone_bin, args, **kwargs)
            rotated = refreshed_account(read_regular_file_bytes(config_path, max_bytes=131072).decode("utf-8"))
        if any(fields.get(k) != v for k, v in rotated.items()):
            with self._lock:
                entry = next((c for c in self._state["connections"] if c["id"] == conn["id"]), None)
                if entry and entry.get("secretRef") == conn.get("secretRef"):
                    secret = self._secrets[conn["id"]]
                    previous = secret["password"]
                    latest = json.loads(previous)
                    # Browsing and downloading can independently renew the same token.
                    for key, value in rotated.items():
                        if latest.get(key) == fields.get(key) or (
                            key == "token" and token_expiry(value) > token_expiry(latest.get(key, ""))
                        ):
                            latest[key] = value
                    secret["password"] = json.dumps(latest)
                    try:
                        self._persist_locked()
                    except Exception:
                        secret["password"] = previous
                        raise
        return result

    def list_remote_directories(
        self, *, connection_id: str, parent_path: str = "/", max_entries: int = 500,
    ) -> list[str]:
        return [item["path"] for item in self.list_remote_entries(
            connection_id=connection_id, parent_path=parent_path, directories_only=True, max_entries=max_entries,
        )]

    def list_remote_entries(
        self,
        *,
        connection_id: str,
        parent_path: str = "/",
        max_entries: int = 500,
        directories_only: bool = False,
    ) -> list[dict[str, Any]]:
        norm_parent = normalize_remote_dav_path(parent_path)
        bounded_limit = max(1, min(2000, int(max_entries)))
        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "远程连接不存在", int(HTTPStatus.NOT_FOUND))
            snapshot = self._connection_snapshot_locked(conn)
        if snapshot.get("provider", "webdav") in DAV_PROVIDERS:
            snapshot["url"] = validate_remote_webdav_url(snapshot["url"], resolve_dns=True)

        # Use configured `remote:` env profile
        rclone_spec = f"remote:{norm_parent.lstrip('/')}"
        flags = ["--dirs-only"] if directories_only else []
        rc, out, _ = self._run_connection(
            snapshot, ["lsjson", *flags, "--no-modtime", "--no-mimetype", rclone_spec],
            timeout_sec=20.0,
        )
        if rc != 0:
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "读取远端文件列表失败，请检查地址、授权状态和读取权限",
                int(HTTPStatus.BAD_GATEWAY),
            )
        try:
            entries = json.loads(out) if out.strip() else []
        except ValueError as exc:
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "远端 WebDAV 返回的目录数据格式无效",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        if not isinstance(entries, list):
            raise SecurityBoundaryError(
                "REMOTE_WEBDAV_ERROR",
                "远端 WebDAV 返回的目录数据格式无效",
                int(HTTPStatus.BAD_GATEWAY),
            )
        items: dict[str, dict[str, Any]] = {}
        base = "" if norm_parent == "/" else norm_parent
        for item in entries:
            if not isinstance(item, dict):
                continue
            is_dir = bool(item.get("IsDir", directories_only))
            if directories_only and not is_dir:
                continue
            d_name = item.get("Name")
            if d_name is None and isinstance(item.get("Path"), str):
                d_name = item["Path"]
            if not isinstance(d_name, str):
                continue
            if (
                not d_name
                or not d_name.strip()
                or "/" in d_name
                or "\\" in d_name
                or any(ord(c) < 32 or ord(c) == 127 for c in d_name)
                or d_name in (".", "..")
            ):
                continue
            path = f"{base}/{d_name}"
            items[path] = {"name": d_name, "path": path, "isDir": is_dir, "size": item.get("Size", -1)}
            if len(items) >= bounded_limit:
                break
        return sorted(items.values(), key=lambda item: (not item["isDir"], item["path"]))

    def create_nas_subdirectory(self, *, parent_path: str, name: str) -> tuple[str, list[str]]:
        with self._lock:
            created = self.sandbox.create_subdirectory(parent_path, name)
            dirs = self.sandbox.list_directories(parent_path)
            return created, dirs

    def create_remote_subdirectory(self, *, connection_id: str, parent_path: str, name: str) -> str:
        if not isinstance(name, str):
            raise SecurityBoundaryError(
                "INVALID_SUBFOLDER_NAME",
                "新建远端子目录名称必须为字符串",
                int(HTTPStatus.BAD_REQUEST),
            )
        if (
            not name
            or not name.strip()
            or name in (".", "..")
            or "/" in name
            or not SAFE_SUBFOLDER_RE.fullmatch(name)
        ):
            raise SecurityBoundaryError(
                "INVALID_SUBFOLDER_NAME",
                "新建远端子目录名称无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        norm_parent = normalize_remote_dav_path(parent_path)
        base = "" if norm_parent == "/" else norm_parent
        target_path = normalize_remote_dav_path(f"{base}/{name}")
        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "远程连接不存在", int(HTTPStatus.NOT_FOUND))
            raw_url = str(conn["url"])
            if conn.get("provider", "webdav") not in DAV_PROVIDERS:
                raise SecurityBoundaryError("CLOUD_DOWNLOAD_ONLY", "网盘连接仅用于浏览和下载")
            user = str(conn.get("username") or "")
            pw = self._resolve_connection_secret_locked(conn)
        dav_url = validate_remote_webdav_url(raw_url, resolve_dns=True)

        rc, _, _ = self.rclone_runner(
            self.rclone_bin,
            ["mkdir", f"remote:{target_path.lstrip('/')}"],
            dav_url=dav_url,
            username=user,
            password=pw,
            timeout_sec=20.0,
        )
        if rc != 0:
            raise SecurityBoundaryError(
                "REMOTE_MKDIR_FAILED",
                "在远端 WebDAV 创建目录失败，请确认账号具备写入权限",
                int(HTTPStatus.BAD_GATEWAY),
            )
        return target_path

    def create_task(
        self,
        *,
        name: str,
        direction: str,
        connection_id: str,
        nas_path: str,
        remote_path: str,
        schedule: str = "6h",
        remote_kind: str = "directory",
    ) -> dict[str, Any]:
        cleaned_name = (name or "").strip()
        if (
            not cleaned_name
            or len(cleaned_name) > 120
            or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_name)
        ):
            raise SecurityBoundaryError(
                "INVALID_TASK_NAME",
                "任务名称长度需在 1 到 120 个字符之间且不得包含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if direction not in ("upload", "download"):
            raise SecurityBoundaryError("INVALID_DIRECTION", "同步方向仅支持 upload 或 download", int(HTTPStatus.BAD_REQUEST))
        if schedule not in SCHEDULE_LABELS:
            raise SecurityBoundaryError("INVALID_SCHEDULE", "调度周期无效", int(HTTPStatus.BAD_REQUEST))

        self.sandbox.ensure_pool_ready()
        self.sandbox.normalize_logical_and_host_path(nas_path)
        norm_remote_path = normalize_remote_dav_path(remote_path)
        if remote_kind not in ("file", "directory") or (
            remote_kind == "file" and (direction != "download" or norm_remote_path == "/")
        ):
            raise SecurityBoundaryError("INVALID_REMOTE_KIND", "单文件下载需要指定远端文件路径", int(HTTPStatus.BAD_REQUEST))

        with self._lock:
            conn = next((c for c in self._state["connections"] if c["id"] == connection_id), None)
            if conn is None:
                raise SecurityBoundaryError(
                    "CONNECTION_NOT_FOUND",
                    "所选远程 WebDAV 连接不存在",
                    int(HTTPStatus.NOT_FOUND),
                )
            created_host_dirs: list[Path] = []
            if direction == "upload" and conn.get("provider", "webdav") not in DAV_PROVIDERS:
                raise SecurityBoundaryError("CLOUD_DOWNLOAD_ONLY", "网盘连接仅用于浏览和下载")
            if direction == "upload":
                norm_nas_path, _ = self.sandbox.require_existing_host_dir(nas_path)
            else:
                _, host_target = self.sandbox.normalize_logical_and_host_path(nas_path)
                rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                probe = self.sandbox.data_root
                missing_segs: list[Path] = []
                for seg in rel_segs:
                    probe = probe / seg
                    if not probe.exists() and not probe.is_symlink():
                        missing_segs.append(probe)
                try:
                    norm_nas_path, _ = self.sandbox.ensure_host_dir(nas_path)
                except Exception:
                    for created_dir in reversed(missing_segs):
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            try:
                                created_dir.rmdir()
                            except OSError:
                                pass
                    raise
                created_host_dirs = [d for d in missing_segs if d.is_dir() and not d.is_symlink()]
            nas_ep = f"NAS ({norm_nas_path})"
            rem_ep = f"{conn['name']} ({norm_remote_path})"
            route_text = f"{nas_ep} → {rem_ep}" if direction == "upload" else f"{rem_ep} → {nas_ep}"
            task_id = f"webdav-task-{secrets.token_hex(6)}"
            interval = SCHEDULE_INTERVAL_SEC.get(schedule)
            now = int(self.wall_clock())
            task = {
                "id": task_id,
                "name": cleaned_name,
                "direction": direction,
                "connectionId": connection_id,
                "nasPath": norm_nas_path,
                "remotePath": norm_remote_path,
                "remoteKind": remote_kind,
                "schedule": schedule,
                "scheduleLabel": SCHEDULE_LABELS[schedule],
                "nextRunAt": (now + interval) if interval else None,
                "routeSummaryText": route_text,
                "status": "queued",
                "serverConfirmedCompleted": False,
                "lastRunText": "已保存 · 等待计划周期触发" if interval else "已保存 · 等待手动执行",
            }
            self._state["tasks"].insert(0, task)
            try:
                self._persist_locked()
            except Exception:
                self._state["tasks"] = [t for t in self._state["tasks"] if t["id"] != task_id]
                for created_dir in reversed(created_host_dirs):
                    try:
                        if created_dir.is_dir() and not created_dir.is_symlink():
                            created_dir.rmdir()
                    except OSError:
                        pass
                raise
            return self._public_task_view_locked(task)

    @staticmethod
    def _is_schedule_due_locked(task: dict[str, Any], now_ts: int) -> bool:
        return (
            str(task.get("schedule") or "") in SCHEDULE_INTERVAL_SEC
            and isinstance(task.get("nextRunAt"), (int, float))
            and now_ts >= int(task["nextRunAt"])
        )

    def _prepare_task_run(
        self,
        task_id: str,
        *,
        raise_on_error: bool,
        scheduled: bool = False,
    ) -> tuple[dict[str, Any], Path, str, dict[str, str]] | None:
        raw_url = ""
        dav_url = ""
        dns_err: SecurityBoundaryError | None = None
        for _attempt in range(3):
            with self._lock:
                if self._stop_event.is_set():
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，已拒绝启动新同步任务",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    return None
                task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                if task_id in self._running_task_ids or task.get("status") == "running":
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_ALREADY_RUNNING", "该同步任务正在执行中", int(HTTPStatus.CONFLICT))
                    return None
                if scheduled and not self._is_schedule_due_locked(task, int(self.wall_clock())):
                    return None
                conn = next((c for c in self._state["connections"] if c["id"] == task["connectionId"]), None)
                if conn is None:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if interval:
                            task["nextRunAt"] = int(self.wall_clock()) + interval
                        task["status"] = "failed"
                        task["serverConfirmedCompleted"] = False
                        task["lastRunText"] = "关联的远程连接已被移除"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "关联的远程连接已被移除", int(HTTPStatus.CONFLICT))
                    return None
                raw_url = str(conn["url"])
                provider = conn.get("provider", "webdav")

            dns_err = None
            dav_url = ""
            try:
                dav_url = validate_remote_webdav_url(raw_url, resolve_dns=True) if provider in DAV_PROVIDERS else raw_url
            except SecurityBoundaryError as exc:
                dns_err = exc

            with self._lock:
                if self._stop_event.is_set():
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，已拒绝启动新同步任务",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    return None
                task = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                if task_id in self._running_task_ids or task.get("status") == "running":
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_ALREADY_RUNNING", "该同步任务正在执行中", int(HTTPStatus.CONFLICT))
                    return None
                if scheduled and not self._is_schedule_due_locked(task, int(self.wall_clock())):
                    return None
                conn = next((c for c in self._state["connections"] if c["id"] == task["connectionId"]), None)
                if conn is None:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if interval:
                            task["nextRunAt"] = int(self.wall_clock()) + interval
                        task["status"] = "failed"
                        task["serverConfirmedCompleted"] = False
                        task["lastRunText"] = "关联的远程连接已被移除"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise SecurityBoundaryError("CONNECTION_NOT_FOUND", "关联的远程连接已被移除", int(HTTPStatus.CONFLICT))
                    return None
                if str(conn["url"]) != raw_url:
                    continue

                try:
                    if dns_err is not None:
                        raise dns_err
                    if str(task.get("direction")) == "upload":
                        _, host_nas_dir = self.sandbox.require_existing_host_dir(task["nasPath"])
                    else:
                        _, host_nas_dir = self.sandbox.ensure_host_dir(task["nasPath"])
                        if task.get("remoteKind") == "file":
                            filename = task["remotePath"].rsplit("/", 1)[1]
                            _, host_file = self.sandbox.normalize_logical_and_host_path(task["nasPath"] + "/" + filename)
                            if host_file.is_dir():
                                raise SecurityBoundaryError("TARGET_IS_DIRECTORY", "NAS 目标位置已有同名目录")
                        self.sandbox.assert_pool_space_available(0)
                except SecurityBoundaryError as exc:
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task.get("schedule") or ""))
                        if exc.code == "DATA_POOL_NOT_READY":
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + min(interval, 60)
                            task["status"] = "queued"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = exc.message
                        elif exc.code in ("SOURCE_DIR_MISSING", "SOURCE_DIR_UNREADABLE"):
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + interval
                            task["status"] = "failed"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = exc.message
                        else:
                            if interval:
                                task["nextRunAt"] = int(self.wall_clock()) + interval
                            task["status"] = "failed"
                            task["serverConfirmedCompleted"] = False
                            task["lastRunText"] = "同步预检未通过 · 请检查路径或远端连接配置"
                        try:
                            self._persist_locked()
                        except Exception:
                            if raise_on_error:
                                raise
                    if raise_on_error:
                        raise
                    return None

                user = str(conn.get("username") or "")
                snapshot = self._connection_snapshot_locked(conn)
                snapshot["url"] = dav_url
                remote_spec = f"remote:{task['remotePath'].lstrip('/')}"
                direction = str(task["direction"])
                prev_task = copy.deepcopy(task)
                active_target = {
                    "connectionId": str(conn["id"]),
                    "connectionName": str(conn["name"]),
                    "url": str(conn["url"]),
                    "username": user,
                    "nasPath": str(task["nasPath"]),
                    "remotePath": str(task["remotePath"]),
                    "direction": direction,
                    "routeSummaryText": self._format_route_summary(
                        conn_name=str(conn["name"]),
                        nas_path=str(task["nasPath"]),
                        remote_path=str(task["remotePath"]),
                        direction=direction,
                    ),
                }
                self._running_task_ids.add(task_id)
                try:
                    task["activeRunTarget"] = active_target
                    task["routeSummaryText"] = active_target["routeSummaryText"]
                    task["status"] = "running"
                    task["serverConfirmedCompleted"] = False
                    task["lastRunText"] = "正在同步 · 后台执行 rclone 传输中"
                    self._persist_locked()
                except Exception:
                    self._running_task_ids.discard(task_id)
                    task.clear()
                    task.update(prev_task)
                    if raise_on_error:
                        raise
                    return None
                return self._public_task_view_locked(task), host_nas_dir, remote_spec, snapshot

        if raise_on_error:
            raise SecurityBoundaryError(
                "CONNECTION_CHANGED",
                "远端 WebDAV 连接配置在任务准备期间发生变更，请重试",
                int(HTTPStatus.CONFLICT),
            )
        return None

    def _finish_prepared_task(
        self,
        *,
        task_id: str,
        host_nas_dir: Path,
        remote_spec: str,
        task_snapshot: dict[str, Any],
        connection: dict[str, str],
        raise_on_error: bool,
        scheduled: bool,
    ) -> dict[str, Any] | None:
        direction = task_snapshot["direction"]
        dav_url = connection["url"]
        user = connection.get("username", "")
        src, dst = (str(host_nas_dir), remote_spec) if direction == "upload" else (remote_spec, str(host_nas_dir))

        def _build_exec_record(
            task_ref: dict[str, Any],
            *,
            exec_status: str,
            confirmed: bool,
            now_ts: int,
            exec_text: str,
        ) -> tuple[dict[str, Any], bool]:
            active_target = task_ref.get("activeRunTarget")
            if not isinstance(active_target, dict):
                active_target = {
                    "connectionId": str(task_ref.get("connectionId") or ""),
                    "connectionName": str(task_ref.get("connectionId") or "已移除连接"),
                    "url": dav_url,
                    "username": user,
                    "nasPath": str(task_ref.get("nasPath") or ""),
                    "remotePath": str(task_ref.get("remotePath") or ""),
                    "direction": direction,
                    "routeSummaryText": str(task_ref.get("routeSummaryText") or ""),
                }
            cur_conn = next(
                (c for c in self._state["connections"] if c["id"] == task_ref.get("connectionId")),
                None,
            )
            target_matches = (
                isinstance(cur_conn, dict)
                and str(cur_conn.get("url") or "") == str(active_target.get("url") or "")
                and str(cur_conn.get("username") or "") == str(active_target.get("username") or "")
                and (connection.get("provider") not in OAUTH_OPTIONS
                     or cur_conn.get("secretRef") == connection.get("secretRef"))
            )
            record = {
                "connectionId": str(active_target.get("connectionId") or task_ref.get("connectionId") or ""),
                "connectionName": str(active_target.get("connectionName") or ""),
                "url": str(active_target.get("url") or dav_url),
                "username": str(active_target.get("username") or user),
                "nasPath": str(active_target.get("nasPath") or task_ref.get("nasPath") or ""),
                "remotePath": str(active_target.get("remotePath") or task_ref.get("remotePath") or ""),
                "direction": str(active_target.get("direction") or direction),
                "routeSummaryText": str(active_target.get("routeSummaryText") or ""),
                "status": exec_status,
                "serverConfirmedCompleted": confirmed,
                "lastRunAt": now_ts,
                "lastRunText": exec_text,
            }
            return record, target_matches

        try:
            runner_kwargs: dict[str, Any] = {"timeout_sec": self.stall_timeout_sec}
            if self.rclone_runner is _default_rclone_runner:
                if direction == "download":
                    runner_kwargs["download_data_root"] = self.sandbox.data_root
                runner_kwargs["stop_event"] = self._stop_event
                runner_kwargs["active_procs"] = self._active_procs
                runner_kwargs["active_procs_lock"] = self._active_procs_lock
            try:
                if task_snapshot.get("remoteKind") == "file":
                    rc, raw, _ = self._run_connection(connection, ["lsjson", "--stat", src], timeout_sec=20.0)
                    if rc == 0 and json.loads(raw).get("IsDir") is False:
                        filename = task_snapshot["remotePath"].rsplit("/", 1)[1]
                        rc, _, _ = self._run_connection(connection, [
                            "copyto", "--links=false", src, str(host_nas_dir / filename),
                        ], **runner_kwargs)
                    else:
                        rc = 1
                else:
                    rc, _, _ = self._run_connection(connection, ["copy", "--links=false", src, dst], **runner_kwargs)
            except Exception:
                if raise_on_error:
                    with self._lock:
                        task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                        if task_ref is not None:
                            now = int(self.wall_clock())
                            interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                            if interval:
                                task_ref["nextRunAt"] = now + interval
                            exec_text = "同步失败 · 请核对远端 WebDAV 连通性或读写权限"
                            exec_rec, target_matches = _build_exec_record(
                                task_ref,
                                exec_status="failed",
                                confirmed=False,
                                now_ts=now,
                                exec_text=exec_text,
                            )
                            task_ref["lastExecution"] = exec_rec
                            task_ref.pop("activeRunTarget", None)
                            task_ref["lastRunAt"] = now
                            task_ref["serverConfirmedCompleted"] = False
                            if target_matches:
                                task_ref["status"] = "failed"
                                task_ref["lastRunText"] = exec_text
                            else:
                                task_ref["status"] = "queued"
                                task_ref["lastRunText"] = "旧目标同步失败 · 新目标等待执行"
                            task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                            try:
                                self._persist_locked()
                            except Exception:
                                pass
                    raise
                rc = 1

            with self._lock:
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is None:
                    if raise_on_error:
                        raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                    return None
                prev_task_snap = copy.deepcopy(task_ref)
                now = int(self.wall_clock())
                if rc == 130 and self._stop_event.is_set():
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "服务正在停止 · 同步任务已安全中断，等待重新执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "SERVICE_STOPPING",
                            "WebDAV 服务正在停止，同步任务已安全中断",
                            int(HTTPStatus.SERVICE_UNAVAILABLE),
                        )
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)
                interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                if interval:
                    task_ref["nextRunAt"] = now + interval
                task_ref["lastRunAt"] = now
                if rc != 0:
                    exec_text = (
                        "同步中断 · 传输长时间无进展已中止"
                        if rc == 124
                        else "传输失败 · 请检查远端路径、授权状态和目标目录权限"
                    )
                    exec_rec, target_matches = _build_exec_record(
                        task_ref,
                        exec_status="failed",
                        confirmed=False,
                        now_ts=now,
                        exec_text=exec_text,
                    )
                    task_ref["lastExecution"] = exec_rec
                    task_ref.pop("activeRunTarget", None)
                    task_ref["serverConfirmedCompleted"] = False
                    if target_matches:
                        task_ref["status"] = "failed"
                        task_ref["lastRunText"] = exec_text
                    else:
                        task_ref["status"] = "queued"
                        task_ref["lastRunText"] = "旧目标同步失败 · 新目标等待执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        task_ref.clear()
                        task_ref.update(prev_task_snap)
                        if interval:
                            task_ref["nextRunAt"] = now + interval
                        task_ref["lastRunAt"] = now
                        task_ref.pop("activeRunTarget", None)
                        task_ref["status"] = "failed"
                        task_ref["serverConfirmedCompleted"] = False
                        task_ref["lastRunText"] = "同步失败且状态写入失败 · 请检查宿主机存储空间"
                        task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                        if raise_on_error:
                            raise
                    _log(
                        logging.WARNING,
                        "webdav_task_failed",
                        task_id=task_id,
                        rc=rc,
                        scheduled=bool(scheduled),
                    )
                    if raise_on_error:
                        raise SecurityBoundaryError(
                            "RCLONE_SYNC_FAILED",
                            "WebDAV 同步传输失败，请检查远端节点与凭据设置",
                            int(HTTPStatus.BAD_GATEWAY),
                        )
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)

                exec_text = (
                    "计划周期完成 · rclone 双向比对校验通过"
                    if scheduled
                    else "刚刚完成 · rclone 双向比对校验通过"
                )
                exec_rec, target_matches = _build_exec_record(
                    task_ref,
                    exec_status="completed",
                    confirmed=True,
                    now_ts=now,
                    exec_text=exec_text,
                )
                task_ref["lastExecution"] = exec_rec
                task_ref.pop("activeRunTarget", None)
                if target_matches:
                    task_ref["status"] = "completed"
                    task_ref["serverConfirmedCompleted"] = True
                    task_ref["lastRunText"] = exec_text
                else:
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "旧目标已完成同步 · 新目标等待执行"
                task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                try:
                    self._persist_locked()
                except Exception:
                    task_ref.clear()
                    task_ref.update(prev_task_snap)
                    if interval:
                        task_ref["nextRunAt"] = now + interval
                    task_ref["lastRunAt"] = now
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "failed"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "同步结果写入状态失败 · 请检查宿主机存储空间"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    if raise_on_error:
                        raise
                    self._running_task_ids.discard(task_id)
                    return self._public_task_view_locked(task_ref)
                self._running_task_ids.discard(task_id)
                _log(
                    logging.INFO,
                    "webdav_task_completed",
                    task_id=task_id,
                    scheduled=bool(scheduled),
                )
                return {"ok": True, "task": self._public_task_view_locked(task_ref)}
        finally:
            with self._lock:
                self._running_task_ids.discard(task_id)

    def _execute_task_sync(self, task_id: str, *, raise_on_error: bool, scheduled: bool = False) -> dict[str, Any] | None:
        prepared = self._prepare_task_run(task_id, raise_on_error=raise_on_error, scheduled=scheduled)
        if prepared is None:
            return None
        task_snapshot, host_nas_dir, remote_spec, connection = prepared
        return self._finish_prepared_task(
            task_id=task_id,
            host_nas_dir=host_nas_dir,
            remote_spec=remote_spec,
            task_snapshot=task_snapshot,
            connection=connection,
            raise_on_error=raise_on_error,
            scheduled=scheduled,
        )

    def _start_task_async(self, task_id: str, *, raise_on_error: bool, scheduled: bool = False) -> dict[str, Any] | None:
        prepared = self._prepare_task_run(task_id, raise_on_error=raise_on_error, scheduled=scheduled)
        if prepared is None:
            return None
        task_snapshot, host_nas_dir, remote_spec, connection = prepared

        def _worker() -> None:
            try:
                self._finish_prepared_task(
                    task_id=task_id,
                    host_nas_dir=host_nas_dir,
                    remote_spec=remote_spec,
                    task_snapshot=task_snapshot,
                    connection=connection,
                    raise_on_error=False,
                    scheduled=scheduled,
                )
            finally:
                with self._lock:
                    self._worker_threads.discard(threading.current_thread())

        worker = threading.Thread(
            target=_worker,
            name=f"webdav-task-{task_id}",
            daemon=True,
        )
        with self._lock:
            if self._stop_event.is_set():
                self._running_task_ids.discard(task_id)
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is not None:
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "queued"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "服务已停止 · 等待下次执行"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                if raise_on_error:
                    raise SecurityBoundaryError(
                        "SERVICE_STOPPING",
                        "WebDAV 服务正在停止，已拒绝启动新同步任务",
                        int(HTTPStatus.SERVICE_UNAVAILABLE),
                    )
                return None
            self._worker_threads.add(worker)
            try:
                worker.start()
            except Exception as exc:
                self._worker_threads.discard(worker)
                self._running_task_ids.discard(task_id)
                _log(
                    logging.ERROR,
                    "webdav_task_start_failed",
                    task_id=task_id,
                    scheduled=bool(scheduled),
                    exc_type=type(exc).__name__,
                )
                task_ref = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if task_ref is not None:
                    task_ref.pop("activeRunTarget", None)
                    task_ref["status"] = "failed"
                    task_ref["serverConfirmedCompleted"] = False
                    task_ref["lastRunText"] = "同步启动失败 · 无法启动后台工作线程"
                    task_ref["routeSummaryText"] = self._compute_route_summary_locked(task_ref)
                    if scheduled:
                        interval = SCHEDULE_INTERVAL_SEC.get(str(task_ref.get("schedule") or ""))
                        if interval:
                            task_ref["nextRunAt"] = int(self.wall_clock()) + interval
                    try:
                        self._persist_locked()
                    except Exception:
                        pass
                if raise_on_error:
                    raise
                return None
        return {"ok": True, "accepted": True, "task": task_snapshot}

    def tick_scheduler(self) -> list[str]:
        now = int(self.wall_clock())
        with self._lock:
            due_ids = [
                str(t["id"])
                for t in self._state["tasks"]
                if str(t.get("id") or "") not in self._running_task_ids
                and t.get("status") != "running"
                and self._is_schedule_due_locked(t, now)
            ]
        triggered: list[str] = []
        for tid in due_ids:
            res = self._start_task_async(tid, raise_on_error=False, scheduled=True)
            if res is not None:
                triggered.append(tid)
        return triggered

    def run_or_delete_task(self, *, task_id: str, action: str) -> dict[str, Any]:
        if action not in ("run_now", "delete"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的任务操作", int(HTTPStatus.BAD_REQUEST))
        if action == "delete":
            with self._lock:
                target = next((t for t in self._state["tasks"] if t["id"] == task_id), None)
                if target is None:
                    raise SecurityBoundaryError("TASK_NOT_FOUND", "同步任务不存在", int(HTTPStatus.NOT_FOUND))
                if task_id in self._running_task_ids or target.get("status") == "running":
                    raise SecurityBoundaryError(
                        "TASK_ALREADY_RUNNING",
                        "该同步任务正在后台执行中，请等待当前传输结束后再删除",
                        int(HTTPStatus.CONFLICT),
                    )
                prev_tasks = list(self._state["tasks"])
                self._state["tasks"] = [t for t in prev_tasks if t["id"] != task_id]
                try:
                    self._persist_locked()
                except Exception:
                    self._state["tasks"] = prev_tasks
                    raise
                return {"ok": True, "deletedTaskId": task_id}
        res = self._start_task_async(task_id, raise_on_error=True, scheduled=False)
        assert res is not None
        return res


class WebdavHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: WebdavBackend,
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
        default_dedicated_socket: str | Path | None = "/run/xiaomi-webdav/http.sock",
    ) -> None:
        self.backend = backend
        super().__init__(
            address,
            WebdavRequestHandler,
            plugin_id="webdav",
            ui_key="webdav",
            cookie_name="xiaomi_webdav_session",
            session_header_name="X-Webdav-Session",
            state_dir=backend.state_dir,
            ui_dir=ui_dir,
            user_id=user_id,
            admin_users=admin_users,
            dev=dev,
            trusted_proxy=trusted_proxy,
            proxy_token=proxy_token,
            cgi_proxy_token=cgi_proxy_token,
            socket_group=socket_group,
            require_account_header=require_account_header,
            health_only=health_only,
            health_paths=("/healthz",),
            default_dedicated_socket=default_dedicated_socket,
            update_readiness_provider=(None if health_only else backend.update_readiness),
        )

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if not self.health_only:
                self.backend.close()


class WebdavRequestHandler(ZeroTrustPluginRequestHandler):
    @property
    def wd_server(self) -> WebdavHTTPServer:
        return self.server  # type: ignore[return-value]

    @staticmethod
    def _opt_str(body: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in body or body[key] is None:
            return default
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        params = urllib.parse.parse_qs(query)
        if sub_path in ("/api/share", "/api/remote"):
            if not self._require_auth(mutate=False):
                return
            backend = self.wd_server.backend
            if sub_path == "/api/share":
                self._send_json(HTTPStatus.OK, {"ok": True, "share": backend.share.status()})
            else:
                self._send_json(HTTPStatus.OK, {"ok": True, "remote": backend.remote.status()})
            return
        if sub_path == "/api/status":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, self.wd_server.backend.get_status())
            return
        if sub_path == "/api/connections":
            if not self._require_auth(mutate=False):
                return
            st = self.wd_server.backend.get_status()
            self._send_json(HTTPStatus.OK, {"ok": True, "connections": st["connections"]})
            return
        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=False):
                return
            st = self.wd_server.backend.get_status()
            self._send_json(HTTPStatus.OK, {"ok": True, "tasks": st["tasks"]})
            return
        if sub_path == "/api/entries":
            if not self._require_auth(mutate=False):
                return
            entries = self.wd_server.backend.list_remote_entries(
                connection_id=params.get("connectionId", [""])[0], parent_path=params.get("parent", ["/"])[0],
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "entries": entries})
            return
        if sub_path == "/api/directories":
            if not self._require_auth(mutate=False):
                return
            target = params.get("target", ["nas"])[0]
            if target not in ("nas", "remote"):
                raise SecurityBoundaryError("INVALID_TARGET", "目录查询 target 仅支持 nas 或 remote", int(HTTPStatus.BAD_REQUEST))
            if target == "remote":
                cid = params.get("connectionId", [""])[0]
                parent = params.get("parent", ["/"])[0]
                dirs = self.wd_server.backend.list_remote_directories(connection_id=cid, parent_path=parent)
                self._send_json(HTTPStatus.OK, {"ok": True, "target": "remote", "directories": dirs})
                return
            parent_nas = params.get("parent", [""])[0]
            dirs_nas = self.wd_server.backend.sandbox.list_directories(parent_nas)
            self._send_json(HTTPStatus.OK, {"ok": True, "target": "nas", "directories": dirs_nas})
            return
        super().handle_api_get(base_prefix, sub_path, query)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path in ("/api/share/configure", "/api/remote"):
            if not self._require_auth(mutate=True):
                return
            backend = self.wd_server.backend
            if sub_path == "/api/share/configure":
                body = self._read_json_object(max_bytes=65536, allowed_keys={
                    "enabled", "directory", "username", "password", "readOnly", "port",
                    "certificateMode", "certificatePem", "privateKeyPem",
                })
                self._send_json(HTTPStatus.OK, {"ok": True, "share": backend.configure_share(body)})
            else:
                body = self._read_json_object(allowed_keys={
                    "mode", "publicHost", "publicPort", "provider", "family", "zoneId",
                    "serverHost", "serverPort", "token",
                })
                self._send_json(HTTPStatus.OK, {"ok": True, "remote": backend.configure_remote(body)})
            return
        if sub_path == "/api/settings":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"httpsEnabled", "readOnlyGuest"})
            https_val = body.get("httpsEnabled")
            guest_val = body.get("readOnlyGuest")
            if https_val is not None and not isinstance(https_val, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "httpsEnabled 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            if guest_val is not None and not isinstance(guest_val, bool):
                raise SecurityBoundaryError("INVALID_BOOLEAN", "readOnlyGuest 必须为布尔值", int(HTTPStatus.BAD_REQUEST))
            settings = self.wd_server.backend.update_settings(
                https_enabled=https_val,
                read_only_guest=guest_val,
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "settings": settings})
            return

        if sub_path == "/api/connections":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=80 * 1024, allowed_keys={"id", "name", "provider", "credential", "url", "username", "password"}
            )
            conn_id_raw = self._opt_str(body, "id").strip() or None
            conn = self.wd_server.backend.upsert_connection(
                connection_id=conn_id_raw,
                name=self._opt_str(body, "name"),
                provider=self._opt_str(body, "provider", default="webdav"),
                credential=self._opt_str(body, "credential"),
                url=self._opt_str(body, "url"),
                username=self._opt_str(body, "username"),
                password=self._opt_str(body, "password"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "connection": conn})
            return

        if sub_path == "/api/connections/delete":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"id"})
            res = self.wd_server.backend.delete_connection(connection_id=self._opt_str(body, "id"))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/directories/mkdir":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"target", "connectionId", "parentPath", "name"}
            )
            target = self._opt_str(body, "target", default="nas")
            if target not in ("nas", "remote"):
                raise SecurityBoundaryError("INVALID_TARGET", "目录创建 target 仅支持 nas 或 remote", int(HTTPStatus.BAD_REQUEST))
            if target == "remote":
                created_rem = self.wd_server.backend.create_remote_subdirectory(
                    connection_id=self._opt_str(body, "connectionId"),
                    parent_path=self._opt_str(body, "parentPath", default="/"),
                    name=self._opt_str(body, "name"),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "target": "remote", "path": created_rem})
                return
            parent_nas = self._opt_str(body, "parentPath") or self.wd_server.backend.sandbox.default_logical_root
            created_nas, dirs_nas = self.wd_server.backend.create_nas_subdirectory(
                parent_path=parent_nas,
                name=self._opt_str(body, "name"),
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "target": "nas",
                    "path": created_nas,
                    "directories": dirs_nas,
                },
            )
            return

        if sub_path == "/api/tasks":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                allowed_keys={"name", "direction", "connectionId", "nasPath", "remotePath", "remoteKind", "schedule"}
            )
            task = self.wd_server.backend.create_task(
                name=self._opt_str(body, "name"),
                direction=self._opt_str(body, "direction", default="upload"),
                connection_id=self._opt_str(body, "connectionId"),
                nas_path=self._opt_str(body, "nasPath"),
                remote_path=self._opt_str(body, "remotePath"),
                remote_kind=self._opt_str(body, "remoteKind", default="directory"),
                schedule=self._opt_str(body, "schedule", default="6h"),
            )
            self._send_json(HTTPStatus.OK, {"ok": True, "task": task})
            return

        if sub_path == "/api/tasks/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"taskId", "action"})
            task_id_val = self._opt_str(body, "taskId")
            action_val = self._opt_str(body, "action")
            res = self.wd_server.backend.run_or_delete_task(
                task_id=task_id_val,
                action=action_val,
            )
            status_code = HTTPStatus.ACCEPTED if res.get("accepted") else HTTPStatus.OK
            self._send_json(status_code, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_webdav_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party WebDAV File Bridge")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-webdav/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/webdav/state"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/webdav/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--rclone-bin", default=os.environ.get("RCLONE_BIN", "").strip() or "/data/plugin/webdav/current/bin/rclone")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PORT environment value: {raw_port!r}")
        else:
            args.port = 18120
    if not (0 <= int(args.port) <= 65535):
        parser.error(f"Port out of range (0..65535): {args.port}")
    args.unix_socket = str(args.unix_socket or "").strip()
    os.umask(0o077)

    raw_uid = (args.user_id or "").strip() or "u10001"
    owner_uid = raw_uid if raw_uid.startswith("u") else f"u{raw_uid}"
    effective_na = (
        args.native_access_file
        if args.native_access_file is not None
        else (Path(_raw_na) if _raw_na else None)
    )
    admin_users, proxy_token = load_native_access_and_proxy_token(
        native_access_file=effective_na,
        proxy_token_file=args.proxy_token_file,
        owner_uid=owner_uid,
        optional_native_access=(args.native_access_file is None and bool(_raw_na)),
    )

    backend = WebdavBackend(
        state_dir=args.state_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        rclone_bin=args.rclone_bin,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: WebdavHTTPServer | None = None
                health_srv: WebdavHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = WebdavHTTPServer(
                        args.unix_socket,
                        backend=backend,
                        ui_dir=args.ui_dir,
                        user_id=owner_uid,
                        admin_users=admin_users,
                        dev=False,
                        trusted_proxy=True,
                        proxy_token=None,
                        cgi_proxy_token=proxy_token,
                        socket_group=args.socket_group,
                        require_account_header=bool(admin_users is not None),
                    )
                    health_srv = WebdavHTTPServer(
                        (args.host, args.port),
                        backend=backend,
                        ui_dir=args.ui_dir,
                        user_id=owner_uid,
                        dev=False,
                        trusted_proxy=False,
                        health_only=True,
                    )
                    health_thread = threading.Thread(
                        target=health_srv.serve_forever,
                        name="webdav-health",
                        daemon=True,
                    )
                    health_thread.start()
                    health_started = True
                    register_active_server(unix_srv)
                    if not stop_requested.is_set() or dispatched_box[0]:
                        try:
                            unix_srv.serve_forever()
                        except KeyboardInterrupt:
                            pass
                finally:
                    register_active_server(None)
                    try:
                        if unix_srv is not None:
                            unix_srv.server_close()
                    finally:
                        try:
                            if health_started and health_srv is not None:
                                health_srv.shutdown()
                        finally:
                            try:
                                if health_started and health_thread is not None:
                                    health_thread.join(timeout=2.0)
                            finally:
                                if health_srv is not None:
                                    health_srv.server_close()
                return 0

            srv: WebdavHTTPServer | None = None
            try:
                srv = WebdavHTTPServer(
                    (args.host, args.port),
                    backend=backend,
                    ui_dir=args.ui_dir,
                    user_id=owner_uid,
                    admin_users=admin_users,
                    dev=args.dev,
                    trusted_proxy=bool(args.dev),
                    proxy_token=None,
                    cgi_proxy_token=None,
                )
                register_active_server(srv)
                if not stop_requested.is_set() or dispatched_box[0]:
                    try:
                        srv.serve_forever()
                    except KeyboardInterrupt:
                        pass
            finally:
                register_active_server(None)
                if srv is not None:
                    srv.server_close()
            return 0
    finally:
        backend.close()
