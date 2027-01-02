"""URL/SSRF validation and bounded rclone process runner for WebDAV File Bridge."""

from __future__ import annotations

import collections
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any

from hub.security import (
    SecurityBoundaryError,
    is_forbidden_ssrf_ip,
    resolve_data_owner_ids,
    unwrap_ip_addresses,
)

from .webdav_cloud import DAV_PROVIDERS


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

    def _check_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(is_forbidden_ssrf_ip(candidate, allow_private=True) for candidate in unwrap_ip_addresses(ip_obj)):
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
                try:
                    popen_kwargs["extra_groups"] = os.getgrouplist(download_data_root.parent.name, gid)
                except OSError:
                    return 1, "", "Cannot determine supplementary NAS file groups"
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
