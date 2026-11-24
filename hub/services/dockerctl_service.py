"""First-party zero-trust backend for Docker Console (`dockerctl`).

Security & Functional Invariants:
- Fixed-argument subprocess execution (`shell=False`), zero `docker exec` exposure.
- Hard protection of `miot_central` against `stop` and `remove` (resolved by both name AND container ID,
  returning `403 PROTECTED_CONTAINER` even inside batch operations).
- Compose YAML & preset deployment security gate: blocks `privileged: true`, host namespace sharing
  (`network_mode: host`, `pid: host`, `ipc: host`, `uts: host`, `userns_mode: host`), dangerous
  capabilities (`SYS_ADMIN`, `ALL`, `SYS_MODULE`, `SYS_PTRACE`), host `devices`, and any host bind
  mount outside `DataPoolSandbox` (`/nas/pool0/<owner>/data`).
- Deterministic structured error codes (`PROTECTED_CONTAINER`, `PORT_CONFLICT`, `PULL_TIMEOUT`,
  `IMAGE_NOT_FOUND`, `MOUNT_PERMISSION_DENIED`, `CONTAINER_IN_USE`, `DAEMON_UNAVAILABLE`).
- Persistent pull-time metadata (`pulledAtMs`) supporting `pulled_desc`, `pulled_asc`, `created_desc`.
"""

from __future__ import annotations

import argparse
import copy
import datetime
import hashlib
import http.client
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import threading
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Collection, Mapping

from ..security import (
    DataPoolSandbox,
    SecurityBoundaryError,
    ZeroTrustPluginHTTPServer,
    ZeroTrustPluginRequestHandler,
    atomic_write_private_bytes,
    atomic_write_private_json,
    ensure_private_dir,
    load_native_access_and_proxy_token,
    read_private_json,
    read_regular_file_bytes,
    sigterm_shutdown_context,
)


VALID_RESTART_POLICIES = ("no", "always", "unless-stopped", "on-failure")
VALID_IMAGE_SORTS = ("pulled_desc", "pulled_asc", "created_desc")
CONTAINER_ID_OR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
IMAGE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{1,255}$")
STACK_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
OPERATION_ID_RE = re.compile(r"^dk-op-[0-9a-f]{12}$")
MAX_RETAINED_OPERATIONS = 64
DEFAULT_COMPOSE_VERSION = "v2.40.3"
DEFAULT_COMPOSE_ARM64_URL = (
    "https://github.com/docker/compose/releases/download/v2.40.3/docker-compose-linux-aarch64"
)
DEFAULT_COMPOSE_ARM64_SHA256 = "d26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137"
TRUSTED_COMPOSE_ARM64_SHA256S: frozenset[str] = frozenset({DEFAULT_COMPOSE_ARM64_SHA256})
TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS: tuple[str, ...] = (
    "/data/docker/cli-plugins",
    "/usr/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",
    "/usr/local/libexec/docker/cli-plugins",
    "/usr/local/lib/docker/cli-plugins",
)
TRUSTED_EXTERNAL_COMPOSE_DIRS: tuple[str, ...] = (
    "/data/docker",
    "/data/docker/cli-plugins",
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
    "/usr/libexec/docker/cli-plugins",
    "/usr/lib/docker/cli-plugins",
    "/usr/local/libexec/docker/cli-plugins",
    "/usr/local/lib/docker/cli-plugins",
)
MAX_COMPOSE_DOWNLOAD_BYTES = 128 * 1024 * 1024
MAX_COMPOSE_REDIRECTS = 5
EXTERNAL_COMPOSE_SEARCH_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
COMPOSE_VERSION_TOKEN_RE = re.compile(r"\bv?\d+\.\d+\.\d+(?:[-+._A-Za-z0-9]+)?\b")
_IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
_IPV6_COMPAT_NETWORK = ipaddress.IPv6Network("::/96")
_IPV6_LOCAL_NAT64_NETWORK = ipaddress.IPv6Network("64:ff9b:1::/48")
NAMED_VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
CAP_IDENTIFIER_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_SENSITIVE_SUBPROCESS_ENV_FRAGMENTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "COOKIE",
    "AUTH",
    "CREDENTIAL",
    "PRIVATE_KEY",
    "API_KEY",
    "ACCESS_KEY",
    "SESSION_KEY",
    "SIGNING_KEY",
    "PROXY_KEY",
)
ALLOWED_CAPS = frozenset(
    {
        "CHOWN",
        "FOWNER",
        "FSETID",
        "KILL",
        "SETGID",
        "SETUID",
        "SETPCAP",
        "NET_BIND_SERVICE",
        "NET_RAW",
        "SYS_CHROOT",
        "MKNOD",
        "AUDIT_WRITE",
        "SETFCAP",
    }
)
DANGEROUS_CAPS = {
    "ALL",
    "SYS_ADMIN",
    "SYS_MODULE",
    "SYS_PTRACE",
    "SYS_RAWIO",
    "SYS_BOOT",
    "DAC_READ_SEARCH",
    "DAC_OVERRIDE",
    "BPF",
    "PERFMON",
    "MAC_ADMIN",
    "MAC_OVERRIDE",
    "LINUX_IMMUTABLE",
    "SYSLOG",
    "CHECKPOINT_RESTORE",
}

def build_curated_app_presets(data_logical_root: str) -> tuple[dict[str, Any], ...]:
    base = data_logical_root.rstrip("/")
    return (
        {
            "id": "jellyfin",
            "name": "Jellyfin 影音中心",
            "image": "jellyfin/jellyfin:10.9.11",
            "defaultPort": "8096:8096",
            "defaultConfigPath": f"{base}/docker/jellyfin/config",
            "defaultMediaPath": f"{base}/media",
            "summary": "家庭影音硬件解码媒体服务器（数据与配置锚定机主外挂数据目录）",
        },
        {
            "id": "immich-server",
            "name": "Immich 相册管理",
            "image": "ghcr.io/immich-app/immich-server:release",
            "defaultPort": "2283:2283",
            "defaultConfigPath": f"{base}/docker/immich/upload",
            "defaultMediaPath": f"{base}/photos",
            "summary": "自托管家庭照片与视频时间线备份服务",
        },
        {
            "id": "vaultwarden",
            "name": "Vaultwarden 密码库",
            "image": "vaultwarden/server:1.32.0",
            "defaultPort": "8222:80",
            "defaultConfigPath": f"{base}/docker/vaultwarden/data",
            "defaultMediaPath": "",
            "summary": "轻量级自托管 Bitwarden 兼容密码保险箱",
        },
    )


def _sanitized_docker_subprocess_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Strip secret/token/credential and CLI plugin search override variables before invoking docker / docker compose."""
    source = os.environ if base_env is None else base_env
    sanitized: dict[str, str] = {}
    for key, val in source.items():
        upper_key = str(key).upper()
        if upper_key == "DOCKER_CLI_PLUGINS_EXTRA_DIRS" or any(
            frag in upper_key for frag in _SENSITIVE_SUBPROCESS_ENV_FRAGMENTS
        ):
            continue
        sanitized[str(key)] = str(val)
    return sanitized


MAX_SUBPROCESS_STDOUT_BYTES = 512 * 1024
MAX_SUBPROCESS_STDERR_BYTES = 128 * 1024


def _read_stream_tail_bounded(stream: Any, max_bytes: int) -> bytes:
    """Read a subprocess pipe while retaining at most `max_bytes` in RAM (0-swap OOM guard)."""
    if stream is None:
        return b""
    buf = bytearray()
    try:
        while True:
            chunk = stream.read(16384)
            if not chunk:
                break
            if len(chunk) >= max_bytes:
                buf[:] = chunk[-max_bytes:]
            else:
                overflow = len(buf) + len(chunk) - max_bytes
                if overflow > 0:
                    del buf[:overflow]
                buf.extend(chunk)
    finally:
        try:
            stream.close()
        except OSError:
            pass
    return bytes(buf)


def _default_cmd_runner(
    argv: list[str],
    timeout_sec: float = 30.0,
    *,
    max_stdout_bytes: int = MAX_SUBPROCESS_STDOUT_BYTES,
    max_stderr_bytes: int = MAX_SUBPROCESS_STDERR_BYTES,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_sanitized_docker_subprocess_env(),
        )
    except FileNotFoundError as exc:
        raise SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "未找到宿主机 Docker 客户端二进制或守护进程尚未就绪",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        ) from exc

    out_holder: list[bytes] = [b""]
    err_holder: list[bytes] = [b""]
    t_out = threading.Thread(
        target=lambda: out_holder.__setitem__(0, _read_stream_tail_bounded(proc.stdout, max_stdout_bytes)),
        daemon=True,
    )
    t_err = threading.Thread(
        target=lambda: err_holder.__setitem__(0, _read_stream_tail_bounded(proc.stderr, max_stderr_bytes)),
        daemon=True,
    )
    t_out.start()
    t_err.start()
    try:
        rc = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
        t_out.join(timeout=1.0)
        t_err.join(timeout=1.0)
        raise SecurityBoundaryError(
            "PULL_TIMEOUT",
            "容器引擎或远端镜像仓库响应超时，请检查网络连接后重试",
            int(HTTPStatus.GATEWAY_TIMEOUT),
        ) from exc
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return (
        rc,
        out_holder[0].decode("utf-8", errors="replace"),
        err_holder[0].decode("utf-8", errors="replace"),
    )


def _parse_docker_names(raw_names: Any) -> list[str]:
    return [
        part.strip().lstrip("/")
        for part in str(raw_names or "").split(",")
        if part.strip().lstrip("/")
    ]


def _strip_docker_io_prefix(repo: str) -> str:
    if repo.startswith("docker.io/library/"):
        return repo.removeprefix("docker.io/library/")
    if repo.startswith("docker.io/"):
        return repo.removeprefix("docker.io/")
    if repo.startswith("library/") and repo.count("/") == 1:
        return repo.removeprefix("library/")
    return repo


def _normalize_image_ref_key(cleaned_ref: str) -> str:
    no_digest = cleaned_ref.split("@", 1)[0]
    short_base = _strip_docker_io_prefix(no_digest)
    if "@" in cleaned_ref and ":" not in short_base.split("/")[-1]:
        return f"{short_base}:<none>"
    return short_base if ":" in short_base.split("/")[-1] else f"{short_base}:latest"


def is_protected_container_name(name: str) -> bool:
    return any(n.lower() == "miot_central" for n in _parse_docker_names(name))


def classify_docker_cli_error(stderr: str, default_code: str = "DOCKER_COMMAND_FAILED") -> SecurityBoundaryError:
    low = (stderr or "").lower()
    if "address already in use" in low or "port is already allocated" in low or "bind:" in low:
        return SecurityBoundaryError(
            "PORT_CONFLICT",
            "容器端口已被宿主机其他服务占用，请更换宿主机映射端口",
            int(HTTPStatus.CONFLICT),
        )
    if "timeout" in low or "deadline exceeded" in low or "tls handshake timeout" in low:
        return SecurityBoundaryError(
            "PULL_TIMEOUT",
            "拉取镜像或连接仓库超时，请检查网络或镜像源设置",
            int(HTTPStatus.GATEWAY_TIMEOUT),
        )
    if "manifest unknown" in low or "repository does not exist" in low or "not found" in low and "pull" in low:
        return SecurityBoundaryError(
            "IMAGE_NOT_FOUND",
            "远端仓库中未找到指定镜像或标签",
            int(HTTPStatus.NOT_FOUND),
        )
    if "permission denied" in low and ("mount" in low or "volume" in low or "mkdir" in low):
        return SecurityBoundaryError(
            "MOUNT_PERMISSION_DENIED",
            "挂载目录权限受限，请确认目录位于机主数据池且具备读写权限",
            int(HTTPStatus.FORBIDDEN),
        )
    if "is running" in low or "image is being used" in low or "volume is in use" in low:
        return SecurityBoundaryError(
            "CONTAINER_IN_USE",
            "目标资源正在被运行中的容器占用，请先停止关联容器",
            int(HTTPStatus.CONFLICT),
        )
    if "cannot connect to the docker daemon" in low or "is the docker daemon running" in low:
        return SecurityBoundaryError(
            "DAEMON_UNAVAILABLE",
            "当前无法连接 Docker 守护进程，请稍后重试",
            int(HTTPStatus.SERVICE_UNAVAILABLE),
        )
    return SecurityBoundaryError(
        default_code,
        "Docker 引擎拒绝了该操作，请检查配置参数后重试",
        int(HTTPStatus.BAD_REQUEST),
    )


ALLOWED_COMPOSE_TOP_KEYS = {"name", "version", "services", "volumes", "networks"}
DENIED_SERVICE_SECURITY_KEYS = {
    "privileged",
    "network_mode",
    "pid",
    "ipc",
    "uts",
    "userns_mode",
    "cap_add",
    "devices",
    "security_opt",
}
ALLOWED_COMPOSE_SERVICE_KEYS = {
    "image",
    "container_name",
    "restart",
    "ports",
    "environment",
    "volumes",
    "networks",
    "command",
    "entrypoint",
    "working_dir",
    "user",
    "labels",
    "depends_on",
    "healthcheck",
    "expose",
    "tmpfs",
    "read_only",
    "logging",
    "cap_drop",
}


def _no_duplicate_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise SecurityBoundaryError(
                "DUPLICATE_COMPOSE_KEY",
                f"Compose 配置存在重复键: {k}",
                int(HTTPStatus.BAD_REQUEST),
            )
        out[k] = v
    return out


def _strip_yaml_inline_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx].rstrip()
    if in_single or in_double:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 字符串引号未闭合",
            int(HTTPStatus.BAD_REQUEST),
        )
    return line.rstrip()


def _split_yaml_mapping_kv(expr: str) -> tuple[str, str] | None:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(expr):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(expr) or expr[idx + 1] == " ":
                key = expr[:idx].strip()
                val = expr[idx + 1 :].strip()
                if not key:
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键名不能为空",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if key.startswith('"'):
                    if not key.endswith('"') or len(key) < 2:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 双引号映射键语法无效",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    try:
                        parsed_key = json.loads(key)
                    except json.JSONDecodeError as exc:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 双引号映射键转义无效",
                            int(HTTPStatus.BAD_REQUEST),
                        ) from exc
                    if not isinstance(parsed_key, str):
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 映射键必须为字符串",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    key = parsed_key
                elif key.startswith("'"):
                    if not key.endswith("'") or len(key) < 2:
                        raise SecurityBoundaryError(
                            "UNSUPPORTED_COMPOSE_SYNTAX",
                            "Compose 单引号映射键语法无效",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    inner = key[1:-1]
                    chars: list[str] = []
                    pos = 0
                    while pos < len(inner):
                        qch = inner[pos]
                        if qch == "'":
                            if pos + 1 >= len(inner) or inner[pos + 1] != "'":
                                raise SecurityBoundaryError(
                                    "UNSUPPORTED_COMPOSE_SYNTAX",
                                    "Compose 单引号映射键引号转义无效",
                                    int(HTTPStatus.BAD_REQUEST),
                                )
                            chars.append("'")
                            pos += 2
                        else:
                            chars.append(qch)
                            pos += 1
                    key = "".join(chars)
                elif key.endswith(("'", '"')):
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键引号未匹配",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if not key:
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 映射键名不能为空",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if key == "<<":
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "安全审计禁止使用 YAML 锚点合并语法 (<<)",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                return key, val
    return None


def _parse_yaml_scalar(raw_val: str) -> Any:
    if raw_val.startswith('"'):
        if not raw_val.endswith('"') or len(raw_val) < 2:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 双引号标量语法无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        try:
            return json.loads(raw_val)
        except json.JSONDecodeError as exc:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 双引号标量转义无效",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
    if raw_val.startswith("'"):
        if not raw_val.endswith("'") or len(raw_val) < 2:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 单引号标量语法无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        inner = raw_val[1:-1]
        chars: list[str] = []
        pos = 0
        while pos < len(inner):
            qch = inner[pos]
            if qch == "'":
                if pos + 1 >= len(inner) or inner[pos + 1] != "'":
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_SYNTAX",
                        "Compose 单引号标量引号转义无效",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                chars.append("'")
                pos += 2
            else:
                chars.append(qch)
                pos += 1
        return "".join(chars)

    if raw_val.startswith(("&", "*", "!", "|", ">")) or any(c in raw_val for c in ("{", "}", "[", "]")):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "安全审计禁止在 YAML 中混用流式集合、锚点别名、自定义标签或多行块标量；请使用标准缩进 YAML 或纯 JSON",
            int(HTTPStatus.BAD_REQUEST),
        )
    low = raw_val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    if re.fullmatch(r"-?[0-9]+", raw_val):
        return int(raw_val)
    return raw_val


def _parse_strict_yaml_tokens(
    tokens: list[tuple[int, int, str]],
    idx: int,
    expected_min_indent: int,
    *,
    stop_on_same_indent_mapping: bool = False,
) -> tuple[Any, int]:
    if idx >= len(tokens):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 结构意外结束",
            int(HTTPStatus.BAD_REQUEST),
        )
    base_indent, _, first_text = tokens[idx]
    if base_indent < expected_min_indent:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 缩进层级无效",
            int(HTTPStatus.BAD_REQUEST),
        )

    is_seq = first_text == "-" or first_text.startswith("- ")
    if is_seq:
        items: list[Any] = []
        while idx < len(tokens):
            ind, _, txt = tokens[idx]
            if ind < base_indent:
                break
            if ind == base_indent and not (txt == "-" or txt.startswith("- ")):
                if stop_on_same_indent_mapping:
                    break
                raise SecurityBoundaryError(
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "Compose 列表缩进或项标记不一致",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if ind != base_indent:
                raise SecurityBoundaryError(
                    "UNSUPPORTED_COMPOSE_SYNTAX",
                    "Compose 列表缩进或项标记不一致",
                    int(HTTPStatus.BAD_REQUEST),
                )
            rest = txt[1:].strip()
            idx += 1
            if not rest:
                child_val, idx = _parse_strict_yaml_tokens(tokens, idx, base_indent + 1)
                items.append(child_val)
                continue
            inline_kv = _split_yaml_mapping_kv(rest)
            if inline_kv is not None:
                k0, v0_raw = inline_kv
                entry_map: dict[str, Any] = {}
                after_dash = txt[1:]
                k0_col = base_indent + 1 + (len(after_dash) - len(after_dash.lstrip(" ")))
                if v0_raw == "":
                    if idx >= len(tokens) or tokens[idx][0] <= base_indent:
                        v0_parsed = None
                    elif tokens[idx][0] == k0_col:
                        if tokens[idx][2] == "-" or tokens[idx][2].startswith("- "):
                            v0_parsed, idx = _parse_strict_yaml_tokens(
                                tokens, idx, k0_col, stop_on_same_indent_mapping=True
                            )
                        else:
                            v0_parsed = None
                    else:
                        v0_parsed, idx = _parse_strict_yaml_tokens(tokens, idx, k0_col)
                else:
                    v0_parsed = _parse_yaml_scalar(v0_raw)
                entry_map[k0] = v0_parsed
                if idx < len(tokens) and tokens[idx][0] > base_indent:
                    sibling_indent = tokens[idx][0]
                    while idx < len(tokens) and tokens[idx][0] >= sibling_indent:
                        s_ind, _, s_txt = tokens[idx]
                        if s_ind != sibling_indent:
                            raise SecurityBoundaryError(
                                "UNSUPPORTED_COMPOSE_SYNTAX",
                                "Compose 列表内嵌字典缩进不一致",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        skv = _split_yaml_mapping_kv(s_txt)
                        if skv is None:
                            raise SecurityBoundaryError(
                                "UNSUPPORTED_COMPOSE_SYNTAX",
                                "Compose 列表内嵌项不是有效键值映射",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        sk, sv_raw = skv
                        if sk in entry_map:
                            raise SecurityBoundaryError(
                                "DUPLICATE_COMPOSE_KEY",
                                f"Compose 配置存在重复键: {sk}",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        idx += 1
                        if sv_raw == "":
                            if idx >= len(tokens):
                                sv_val = None
                            elif tokens[idx][0] == sibling_indent and (
                                tokens[idx][2] == "-" or tokens[idx][2].startswith("- ")
                            ):
                                sv_val, idx = _parse_strict_yaml_tokens(
                                    tokens, idx, sibling_indent, stop_on_same_indent_mapping=True
                                )
                            elif tokens[idx][0] <= sibling_indent:
                                sv_val = None
                            else:
                                sv_val, idx = _parse_strict_yaml_tokens(tokens, idx, sibling_indent + 1)
                        else:
                            sv_val = _parse_yaml_scalar(sv_raw)
                        entry_map[sk] = sv_val
                items.append(entry_map)
            else:
                items.append(_parse_yaml_scalar(rest))
        return items, idx

    mapping: dict[str, Any] = {}
    while idx < len(tokens):
        ind, _, txt = tokens[idx]
        if ind < base_indent:
            break
        if ind != base_indent:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 字典缩进层级不一致",
                int(HTTPStatus.BAD_REQUEST),
            )
        if txt == "-" or txt.startswith("- "):
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "Compose 同一缩进层级不允许混用字典与列表",
                int(HTTPStatus.BAD_REQUEST),
            )
        kv = _split_yaml_mapping_kv(txt)
        if kv is None:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                f"无法解析的 Compose 映射行: {txt[:48]}",
                int(HTTPStatus.BAD_REQUEST),
            )
        key, val_raw = kv
        if key in mapping:
            raise SecurityBoundaryError(
                "DUPLICATE_COMPOSE_KEY",
                f"Compose 配置存在重复键: {key}",
                int(HTTPStatus.BAD_REQUEST),
            )
        idx += 1
        if val_raw == "":
            if idx >= len(tokens):
                mapping[key] = None
            elif tokens[idx][0] == base_indent and (
                tokens[idx][2] == "-" or tokens[idx][2].startswith("- ")
            ):
                child_val, idx = _parse_strict_yaml_tokens(
                    tokens, idx, base_indent, stop_on_same_indent_mapping=True
                )
                mapping[key] = child_val
            elif tokens[idx][0] <= base_indent:
                mapping[key] = None
            else:
                child_val, idx = _parse_strict_yaml_tokens(tokens, idx, base_indent + 1)
                mapping[key] = child_val
        else:
            mapping[key] = _parse_yaml_scalar(val_raw)
    return mapping, idx


def parse_compose_document(raw_text: str) -> dict[str, Any]:
    """Parse JSON or strict indented YAML into a pure Python dict AST; fail closed on ambiguous syntax."""
    if not isinstance(raw_text, str) or not raw_text.strip() or len(raw_text) > 128 * 1024:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_YAML",
            "Compose 编排内容为空或超出 128 KiB 上限",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\x00" in raw_text:
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 内容包含非法空字节", int(HTTPStatus.BAD_REQUEST))

    trimmed = raw_text.strip()
    if trimmed.startswith("{"):
        try:
            doc = json.loads(trimmed, object_pairs_hook=_no_duplicate_json_pairs)
        except SecurityBoundaryError:
            raise
        except json.JSONDecodeError as exc:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "JSON 格式的 Compose 内容解析失败",
                int(HTTPStatus.BAD_REQUEST),
            ) from exc
        if not isinstance(doc, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 顶层结构必须为映射对象", int(HTTPStatus.BAD_REQUEST))
        return doc

    tokens: list[tuple[int, int, str]] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        if "\t" in raw_line:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                f"第 {line_no} 行包含 Tab 缩进，请统一使用空格缩进",
                int(HTTPStatus.BAD_REQUEST),
            )
        cleaned = _strip_yaml_inline_comment(raw_line)
        if not cleaned.strip():
            continue
        stripped = cleaned.lstrip(" ")
        if stripped in ("---", "..."):
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_SYNTAX",
                "安全审计不支持多文档 YAML 分隔符 (--- / ...)",
                int(HTTPStatus.BAD_REQUEST),
            )
        indent = len(cleaned) - len(stripped)
        tokens.append((indent, line_no, stripped))

    if not tokens:
        raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "Compose 内容不包含有效配置", int(HTTPStatus.BAD_REQUEST))
    parsed, next_idx = _parse_strict_yaml_tokens(tokens, 0, 0)
    if next_idx != len(tokens) or not isinstance(parsed, dict):
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_SYNTAX",
            "Compose 顶层必须为单一映射对象",
            int(HTTPStatus.BAD_REQUEST),
        )
    return parsed


def _is_yaml_truthy(val: Any) -> bool:
    if val is True:
        return True
    if isinstance(val, str) and val.strip().lower() in ("true", "yes", "on", "1"):
        return True
    return False


def _parse_strict_yaml_bool(val: Any, *, field_name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "yes", "on"):
            return True
        if low in ("false", "no", "off"):
            return False
    raise SecurityBoundaryError(
        "INVALID_COMPOSE_YAML",
        f"Compose 字段 {field_name} 必须为布尔值 (true / false)",
        int(HTTPStatus.BAD_REQUEST),
    )


def _unescape_compose_dollars(value: str) -> str:
    """Unescape Docker Compose literal `$$` sequences to match runtime Compose resolution."""
    return value.replace("$$", "$")


def _escape_compose_dollars(value: str) -> str:
    """Escape literal `$` as `$$` when emitting host paths into Docker Compose YAML/JSON."""
    return value.replace("$", "$$")


def _audit_service_tmpfs_entry(raw_entry: Any, *, svc_name: str) -> str:
    if not isinstance(raw_entry, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_entry):
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 路径必须为合法字符串且不含控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    trimmed = raw_entry.strip()
    if not trimmed:
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 挂载路径不能为空",
            int(HTTPStatus.BAD_REQUEST),
        )
    if ":" in trimmed:
        target_part, opts_part = trimmed.split(":", 1)
        if ":" in opts_part:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                f"服务 {svc_name} 的 tmpfs 格式无效",
                int(HTTPStatus.BAD_REQUEST),
            )
        opts = [o.strip() for o in opts_part.split(",") if o.strip()]
        if not opts:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                f"服务 {svc_name} 的 tmpfs 挂载选项不能为空",
                int(HTTPStatus.BAD_REQUEST),
            )
        for opt in opts:
            low_opt = opt.lower()
            if low_opt in ("suid", "dev"):
                raise SecurityBoundaryError(
                    "SECURITY_OPT_DOWNGRADE_DENIED",
                    f"安全基线禁止在 tmpfs 中启用 {opt} 权限选项",
                )
            if not re.fullmatch(
                r"(?:ro|rw|nosuid|nodev|noexec|exec|async|sync|size=[0-9]+[kKmMgG]?|mode=0?[0-7]{3,4})",
                low_opt,
            ):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 包含不允许的选项: {opt}",
                    int(HTTPStatus.BAD_REQUEST),
                )
    else:
        target_part = trimmed
    unescaped_target = _unescape_compose_dollars(target_part)
    if not unescaped_target.startswith("/") or "/../" in f"{unescaped_target}/" or unescaped_target.endswith("/.."):
        raise SecurityBoundaryError(
            "INVALID_VOLUME_SPEC",
            f"服务 {svc_name} 的 tmpfs 容器目标路径必须为绝对路径",
            int(HTTPStatus.BAD_REQUEST),
        )
    return trimmed


def _audit_and_rewrite_service_volume(
    vol_entry: Any,
    declared_named_volumes: set[str],
    sandbox: DataPoolSandbox,
    pending_host_dirs: list[str],
) -> str | dict[str, Any]:
    if isinstance(vol_entry, str):
        if any(ord(c) < 32 or ord(c) == 127 for c in vol_entry):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载配置包含非法控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        raw_spec = vol_entry
        if ":" not in raw_spec:
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载必须明确指定宿主机源路径（或已声明命名卷）与容器目标路径",
                int(HTTPStatus.BAD_REQUEST),
            )
        # Reject Windows drive-letter style or malformed multi-colon specs
        parts = raw_spec.split(":")
        if len(parts) not in (2, 3):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "短语法卷挂载仅支持 source:target[:ro|rw]",
                int(HTTPStatus.BAD_REQUEST),
            )
        src_spec = parts[0]
        dst_spec = parts[1]
        mode_spec = parts[2].strip() if len(parts) == 3 else ""
        if not dst_spec.startswith("/"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载目标路径必须以 / 开头",
                int(HTTPStatus.BAD_REQUEST),
            )
        if mode_spec and mode_spec not in ("ro", "rw"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载读写模式仅允许 ro 或 rw",
                int(HTTPStatus.BAD_REQUEST),
            )
        if NAMED_VOLUME_RE.fullmatch(src_spec) and src_spec in declared_named_volumes:
            return f"{src_spec}:{dst_spec}" + (f":{mode_spec}" if mode_spec else "")

        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(
                _unescape_compose_dollars(src_spec)
            )
        except SecurityBoundaryError as exc:
            raise SecurityBoundaryError(
                "SYSTEM_MOUNT_DENIED",
                f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
            ) from exc
        pending_host_dirs.append(norm_logical)
        return f"{_escape_compose_dollars(host_resolved.as_posix())}:{dst_spec}" + (
            f":{mode_spec}" if mode_spec else ""
        )

    if isinstance(vol_entry, dict):
        allowed_vol_keys = {"type", "source", "target", "read_only"}
        extra_v = set(vol_entry.keys()) - allowed_vol_keys
        if extra_v:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"卷定义包含未授权属性: {', '.join(sorted(extra_v))}",
                int(HTTPStatus.BAD_REQUEST),
            )
        v_type = str(vol_entry.get("type") or "bind").strip().lower()
        raw_target = vol_entry.get("target")
        if not isinstance(raw_target, str) or any(ord(c) < 32 or ord(c) == 127 for c in raw_target):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载 target 必须为合法字符串且不含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        target = raw_target
        if not target.startswith("/"):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "容器内挂载 target 必须以 / 开头",
                int(HTTPStatus.BAD_REQUEST),
            )
        if v_type == "tmpfs":
            if "source" in vol_entry and vol_entry["source"] not in (None, ""):
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    "tmpfs 挂载不允许指定宿主机 source",
                    int(HTTPStatus.BAD_REQUEST),
                )
            out_tmpfs: dict[str, Any] = {"type": "tmpfs", "target": target}
            if "read_only" in vol_entry:
                out_tmpfs["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            return out_tmpfs
        raw_src = vol_entry.get("source")
        src_raw = "" if raw_src is None else raw_src
        if not isinstance(src_raw, str) or any(ord(c) < 32 or ord(c) == 127 for c in src_raw):
            raise SecurityBoundaryError(
                "INVALID_VOLUME_SPEC",
                "卷挂载 source 必须为合法字符串且不含控制字符",
                int(HTTPStatus.BAD_REQUEST),
            )
        if v_type == "volume" and NAMED_VOLUME_RE.fullmatch(src_raw) and src_raw in declared_named_volumes:
            out_v: dict[str, Any] = {"type": "volume", "source": src_raw, "target": target}
            if "read_only" in vol_entry:
                out_v["read_only"] = _parse_strict_yaml_bool(
                    vol_entry["read_only"],
                    field_name="volumes[].read_only",
                )
            return out_v
        if v_type not in ("bind", "volume"):
            raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", f"禁止使用挂载类型 {v_type}")
        try:
            norm_logical, host_resolved = sandbox.normalize_logical_and_host_path(
                _unescape_compose_dollars(src_raw)
            )
        except SecurityBoundaryError as exc:
            raise SecurityBoundaryError(
                "SYSTEM_MOUNT_DENIED",
                f"禁止挂载机主外挂数据池之外的宿主机路径: {exc.message}",
            ) from exc
        pending_host_dirs.append(norm_logical)
        out_bind: dict[str, Any] = {
            "type": "bind",
            "source": _escape_compose_dollars(host_resolved.as_posix()),
            "target": target,
        }
        if "read_only" in vol_entry:
            out_bind["read_only"] = _parse_strict_yaml_bool(
                vol_entry["read_only"],
                field_name="volumes[].read_only",
            )
        return out_bind

    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "volumes 条目必须为字符串或映射对象", int(HTTPStatus.BAD_REQUEST))


def _audit_service_environment(
    raw_env: Any,
    *,
    svc_name: str,
) -> list[str] | dict[str, str | int | float | bool] | None:
    """Validate services.<svc>.environment and block valueless/null host-env inheritance."""
    if raw_env is None:
        return None
    if isinstance(raw_env, list):
        clean_list: list[str] = []
        for idx, item in enumerate(raw_env):
            if not isinstance(item, str):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment[{idx}] 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if "=" not in item:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"安全基线禁止在服务 {svc_name} 的 environment 中省略等号与字面量值 ({item!r})，防止从宿主机进程环境继承变量",
                )
            key, val = item.split("=", 1)
            if not ENV_VAR_NAME_RE.fullmatch(key):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量名非法: {key!r}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if "\x00" in val:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 包含非法空字节",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_list.append(f"{key}={val}")
        return clean_list
    if isinstance(raw_env, dict):
        clean_map: dict[str, str | int | float | bool] = {}
        for key, val in raw_env.items():
            if not isinstance(key, str) or not ENV_VAR_NAME_RE.fullmatch(key):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量名非法: {key!r}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if val is None:
                raise SecurityBoundaryError(
                    "COMPOSE_INTERPOLATION_DENIED",
                    f"安全基线禁止在服务 {svc_name} 的 environment 中将变量 {key!r} 设为 null 继承宿主机环境；如需空值请显式使用空字符串",
                )
            if not isinstance(val, (str, int, float, bool)):
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 必须为标量字面量",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if isinstance(val, str) and "\x00" in val:
                raise SecurityBoundaryError(
                    "INVALID_COMPOSE_YAML",
                    f"服务 {svc_name} 的 environment 变量 {key!r} 包含非法空字节",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_map[key] = val
        return clean_map
    raise SecurityBoundaryError(
        "INVALID_COMPOSE_YAML",
        f"服务 {svc_name} 的 environment 必须为键值映射或 KEY=VALUE 字符串列表",
        int(HTTPStatus.BAD_REQUEST),
    )


def _reject_compose_interpolation(node: Any, path: str = "$") -> None:
    """Reject unescaped Docker Compose `$VAR` / `${...}` interpolation while allowing `$$` literal escapes."""
    if isinstance(node, str):
        if "$" in node.replace("$$", ""):
            raise SecurityBoundaryError(
                "COMPOSE_INTERPOLATION_DENIED",
                f"安全基线禁止在 Compose 编排字段 ({path}) 中使用环境变量插值 ($VAR / ${{...}})；如需字面量 $ 请使用 $$ 转义",
            )
        return
    if isinstance(node, list):
        for idx, item in enumerate(node):
            _reject_compose_interpolation(item, f"{path}[{idx}]")
        return
    if isinstance(node, dict):
        for key, val in node.items():
            key_str = str(key)
            _reject_compose_interpolation(key_str, f"{path}.<key>")
            _reject_compose_interpolation(val, f"{path}.{key_str}")


def audit_and_rewrite_compose_yaml(
    yaml_text: str,
    sandbox: DataPoolSandbox,
    *,
    stack_name: str | None = None,
    create_host_dirs: bool = True,
    out_pending_dirs: list[str] | None = None,
) -> str:
    """Parse Compose YAML/JSON into an AST, enforce zero-trust host boundaries, and emit canonical JSON."""
    doc = parse_compose_document(yaml_text)
    _reject_compose_interpolation(doc)

    unexpected_top = set(doc.keys()) - ALLOWED_COMPOSE_TOP_KEYS
    if unexpected_top:
        raise SecurityBoundaryError(
            "UNSUPPORTED_COMPOSE_FIELD",
            f"Compose 顶层包含不允许的指令段: {', '.join(sorted(unexpected_top))}",
            int(HTTPStatus.BAD_REQUEST),
        )

    services = doc.get("services")
    if not isinstance(services, dict) or not services or len(services) > 32:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_YAML",
            "Compose 必须定义 1 到 32 个 services 服务项",
            int(HTTPStatus.BAD_REQUEST),
        )

    sanitized_doc: dict[str, Any] = {}
    if "name" in doc:
        if not isinstance(doc["name"], str) or not STACK_NAME_RE.fullmatch(doc["name"].strip().lower()):
            raise SecurityBoundaryError("INVALID_STACK_NAME", "Compose name 字段格式非法", int(HTTPStatus.BAD_REQUEST))
        doc_stack_name = doc["name"].strip().lower()
        if stack_name is not None and doc_stack_name != stack_name:
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 顶层 name 必须与目标编排栈名称一致",
                int(HTTPStatus.BAD_REQUEST),
            )
        sanitized_doc["name"] = doc_stack_name
    elif stack_name is not None:
        sanitized_doc["name"] = stack_name

    effective_stack = stack_name or sanitized_doc.get("name") or "default"

    declared_named_volumes: set[str] = set()
    pending_host_dirs: list[str] = []
    if "volumes" in doc and doc["volumes"] is not None:
        top_vols = doc["volumes"]
        if not isinstance(top_vols, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 volumes 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
        clean_top_vols: dict[str, Any] = {}
        for v_name, v_cfg in top_vols.items():
            if not NAMED_VOLUME_RE.fullmatch(str(v_name)):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", f"命名卷名称非法: {v_name}", int(HTTPStatus.BAD_REQUEST))
            clean_v_cfg: dict[str, Any] = {}
            user_labels: dict[str, str] = {}
            if v_cfg is not None:
                if not isinstance(v_cfg, dict):
                    raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))
                if "external" in v_cfg and v_cfg.get("external") is not False:
                    raise SecurityBoundaryError(
                        "EXTERNAL_VOLUME_DENIED",
                        f"禁止挂载外部已有 Docker 命名卷 ({v_name})",
                    )
                if "name" in v_cfg:
                    raise SecurityBoundaryError(
                        "EXTERNAL_VOLUME_DENIED",
                        f"禁止为命名卷 ({v_name}) 指定全局卷名，防止跨编排栈越权引用已有卷",
                    )
                unknown_vol_keys = set(v_cfg.keys()) - {"driver", "driver_opts", "labels", "external"}
                if unknown_vol_keys:
                    raise SecurityBoundaryError(
                        "INVALID_VOLUME_SPEC",
                        f"命名卷 {v_name} 包含不允许的配置项: {', '.join(sorted(unknown_vol_keys))}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if "driver" in v_cfg and v_cfg["driver"] is not None:
                    drv = str(v_cfg["driver"]).strip().lower()
                    if drv != "local":
                        raise SecurityBoundaryError(
                            "INVALID_VOLUME_SPEC",
                            f"命名卷 {v_name} 仅允许使用 local 驱动",
                        )
                    clean_v_cfg["driver"] = "local"
                # Block host-path smuggling via local volume `driver_opts: {o: bind, device: /etc}`
                drv_opts = v_cfg.get("driver_opts")
                if drv_opts is not None:
                    if not isinstance(drv_opts, dict):
                        raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "driver_opts 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                    unknown_opt_keys = set(drv_opts.keys()) - {"type", "o", "device"}
                    if unknown_opt_keys:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"命名卷 {v_name} 包含不允许的 driver_opts 参数",
                        )
                    if drv_opts:
                        opt_type = drv_opts.get("type")
                        if opt_type is not None:
                            if not isinstance(opt_type, str) or opt_type.strip().lower() != "none":
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "命名卷 driver_opts.type 仅允许为 none",
                                )
                        opt_o = drv_opts.get("o")
                        norm_o_tokens: list[str] | None = None
                        if opt_o is not None:
                            if not isinstance(opt_o, str) or not opt_o.strip():
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "命名卷 driver_opts.o 参数无效",
                                )
                            norm_o_tokens = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
                            if not norm_o_tokens or "bind" not in norm_o_tokens or any(
                                tok not in ("bind", "ro", "rw") for tok in norm_o_tokens
                            ):
                                raise SecurityBoundaryError(
                                    "SYSTEM_MOUNT_DENIED",
                                    "命名卷 driver_opts.o 仅允许安全的 bind / ro / rw 挂载参数",
                                )
                        raw_dev = drv_opts.get("device")
                        if not isinstance(raw_dev, str) or not raw_dev.strip():
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "禁止声明未限定合法数据池 device 路径的 driver_opts",
                            )
                        try:
                            norm_dev, host_dev = sandbox.normalize_logical_and_host_path(
                                _unescape_compose_dollars(raw_dev)
                            )
                        except SecurityBoundaryError as exc:
                            raise SecurityBoundaryError(
                                "SYSTEM_MOUNT_DENIED",
                                "禁止通过命名卷 driver_opts 绑定数据池之外的宿主机目录",
                            ) from exc
                        pending_host_dirs.append(norm_dev)
                        clean_drv_opts: dict[str, str] = {"device": _escape_compose_dollars(host_dev.as_posix())}
                        if opt_type is not None:
                            clean_drv_opts["type"] = "none"
                        if norm_o_tokens is not None:
                            clean_drv_opts["o"] = ",".join(norm_o_tokens)
                        clean_v_cfg["driver_opts"] = clean_drv_opts
                raw_labels = v_cfg.get("labels")
                if raw_labels is not None:
                    if not isinstance(raw_labels, dict):
                        raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "命名卷 labels 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
                    for lk, lv in raw_labels.items():
                        lk_str = str(lk)
                        if not lk_str.startswith("io.xiaomi.pluginhub."):
                            user_labels[lk_str] = str(lv)
            scoped_vol_name = f"xmhub_{effective_stack}_{v_name}"
            clean_v_cfg["name"] = scoped_vol_name
            clean_v_cfg["labels"] = {
                **user_labels,
                "io.xiaomi.pluginhub.managed": "true",
                "io.xiaomi.pluginhub.stack": effective_stack,
                "io.xiaomi.pluginhub.owner": sandbox.owner_id,
            }
            declared_named_volumes.add(v_name)
            clean_top_vols[v_name] = clean_v_cfg
        sanitized_doc["volumes"] = clean_top_vols

    if "networks" in doc and doc["networks"] is not None:
        top_nets = doc["networks"]
        if not isinstance(top_nets, dict):
            raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "顶层 networks 必须为映射对象", int(HTTPStatus.BAD_REQUEST))
        clean_top_nets: dict[str, Any] = {}
        for n_name, n_cfg in top_nets.items():
            if not NAMED_VOLUME_RE.fullmatch(str(n_name)):
                raise SecurityBoundaryError("INVALID_COMPOSE_YAML", f"网络名称非法: {n_name}", int(HTTPStatus.BAD_REQUEST))
            if n_cfg is not None:
                if not isinstance(n_cfg, dict):
                    raise SecurityBoundaryError("INVALID_COMPOSE_YAML", "网络配置必须为空或对象", int(HTTPStatus.BAD_REQUEST))
                if "external" in n_cfg and n_cfg.get("external") is not False:
                    raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"禁止引用外部已有 Docker 网络 ({n_name})")
                if "name" in n_cfg:
                    raise SecurityBoundaryError("HOST_NAMESPACE_DENIED", f"禁止自定义全局 Docker 网络名称 ({n_name})")
                allowed_net_keys = {
                    "driver",
                    "driver_opts",
                    "internal",
                    "attachable",
                    "enable_ipv6",
                    "ipam",
                    "labels",
                    "external",
                }
                unknown_net_keys = set(n_cfg.keys()) - allowed_net_keys
                if unknown_net_keys:
                    raise SecurityBoundaryError(
                        "UNSUPPORTED_COMPOSE_FIELD",
                        f"网络 {n_name} 包含不允许的配置项: {', '.join(sorted(unknown_net_keys))}",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                clean_net = dict(n_cfg)
                if "driver" in clean_net and clean_net["driver"] is not None:
                    if not isinstance(clean_net["driver"], str):
                        raise SecurityBoundaryError(
                            "INVALID_COMPOSE_YAML",
                            f"网络 {n_name} 的 driver 必须为字符串",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    net_drv = clean_net["driver"].strip().lower()
                    if net_drv not in ("bridge", "none"):
                        raise SecurityBoundaryError(
                            "HOST_NAMESPACE_DENIED",
                            f"安全基线禁止在 networks 中声明 {net_drv or '(空)'} 网络驱动，仅允许 bridge 或 none",
                        )
                    clean_net["driver"] = net_drv
                if "driver_opts" in clean_net and clean_net["driver_opts"] is not None:
                    if not isinstance(clean_net["driver_opts"], dict):
                        raise SecurityBoundaryError(
                            "INVALID_COMPOSE_YAML",
                            f"网络 {n_name} 的 driver_opts 必须为映射对象",
                            int(HTTPStatus.BAD_REQUEST),
                        )
                    for opt_k in clean_net["driver_opts"]:
                        if str(opt_k).strip().lower() in (
                            "parent",
                            "com.docker.network.bridge.host_binding_ipv4",
                        ):
                            raise SecurityBoundaryError(
                                "HOST_NAMESPACE_DENIED",
                                f"安全基线禁止在网络 driver_opts 中配置宿主机绑定参数 ({opt_k})",
                            )
                clean_net.pop("external", None)
                clean_top_nets[n_name] = clean_net
            else:
                clean_top_nets[n_name] = {}
        sanitized_doc["networks"] = clean_top_nets

    clean_services: dict[str, Any] = {}
    for svc_name, svc_cfg in services.items():
        if not CONTAINER_ID_OR_NAME_RE.fullmatch(str(svc_name)) or not isinstance(svc_cfg, dict):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_YAML",
                f"服务定义非法: {svc_name}",
                int(HTTPStatus.BAD_REQUEST),
            )

        # 1. Explicit security boundary checks (with deterministic error codes)
        if "privileged" in svc_cfg and svc_cfg.get("privileged") is not None:
            priv_val = svc_cfg.get("privileged")
            is_explicit_false = priv_val is False or (
                isinstance(priv_val, str) and priv_val.strip().lower() in ("false", "no", "off", "0")
            )
            if not is_explicit_false or _is_yaml_truthy(priv_val):
                raise SecurityBoundaryError(
                    "PRIVILEGED_CONTAINER_DENIED",
                    "安全基线禁止部署 privileged: true 特权容器",
                )
        for ns_key in ("network_mode", "pid", "ipc", "uts", "userns_mode"):
            if ns_key in svc_cfg:
                ns_val = str(svc_cfg.get(ns_key) or "").strip().lower()
                if ns_val == "host" or ns_val.startswith("host:") or ns_val.startswith("container:"):
                    raise SecurityBoundaryError(
                        "HOST_NAMESPACE_DENIED",
                        f"安全基线禁止容器配置 {ns_key}: {ns_val}",
                    )
                raise SecurityBoundaryError(
                    "HOST_NAMESPACE_DENIED",
                    f"安全基线禁止自定义命名空间模式 ({ns_key})",
                )
        if "devices" in svc_cfg:
            raise SecurityBoundaryError(
                "HOST_DEVICE_DENIED",
                "安全基线禁止直接透传宿主机硬件设备节点 (devices)",
            )
        if "volumes_from" in svc_cfg:
            raise SecurityBoundaryError(
                "SYSTEM_MOUNT_DENIED",
                "安全基线禁止通过 volumes_from 继承其他容器挂载卷",
            )
        clean_sec_opts: list[str] | None = None
        if "security_opt" in svc_cfg:
            sec_opts = svc_cfg.get("security_opt")
            if not isinstance(sec_opts, list):
                raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 必须为字符串列表")
            clean_sec_opts = []
            for opt in sec_opts:
                if not isinstance(opt, str):
                    raise SecurityBoundaryError("SECURITY_OPT_DOWNGRADE_DENIED", "security_opt 条目必须为字符串")
                opt_norm = opt.strip().lower().replace(" ", "")
                if opt_norm not in ("no-new-privileges:true", "no-new-privileges=true"):
                    raise SecurityBoundaryError(
                        "SECURITY_OPT_DOWNGRADE_DENIED",
                        "安全基线禁止降级或自定义容器 seccomp / apparmor / no-new-privileges 隔离策略",
                    )
                clean_sec_opts.append("no-new-privileges:true")
        clean_caps: list[str] | None = None
        if "cap_add" in svc_cfg:
            raw_caps = svc_cfg.get("cap_add")
            if not isinstance(raw_caps, list):
                raise SecurityBoundaryError("DANGEROUS_CAPABILITY_DENIED", "cap_add 必须为能力列表")
            clean_caps = []
            for cap in raw_caps:
                if not isinstance(cap, str):
                    raise SecurityBoundaryError("DANGEROUS_CAPABILITY_DENIED", "cap_add 条目必须为字面量能力名称")
                norm_cap = cap.strip().upper().removeprefix("CAP_")
                if (
                    not CAP_IDENTIFIER_RE.fullmatch(norm_cap)
                    or norm_cap in DANGEROUS_CAPS
                    or norm_cap not in ALLOWED_CAPS
                ):
                    raise SecurityBoundaryError(
                        "DANGEROUS_CAPABILITY_DENIED",
                        f"安全基线禁止授予高危、特权或非白名单内核能力 {norm_cap or cap!r}",
                    )
                clean_caps.append(norm_cap)

        # 2. Strict service-level key allowlist (blocks env_file host file reads, build, runtime, cgroup_parent, etc.)
        allowed_with_safe_sec = ALLOWED_COMPOSE_SERVICE_KEYS | {"cap_add", "security_opt", "privileged"}
        unknown_svc_keys = set(svc_cfg.keys()) - allowed_with_safe_sec
        if unknown_svc_keys:
            raise SecurityBoundaryError(
                "UNSUPPORTED_COMPOSE_FIELD",
                f"服务 {svc_name} 包含不允许的编排字段: {', '.join(sorted(unknown_svc_keys))}",
                int(HTTPStatus.BAD_REQUEST),
            )

        raw_img = svc_cfg.get("image")
        if not isinstance(raw_img, str):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                f"服务 {svc_name} 必须指定字符串类型的镜像引用 (image)",
                int(HTTPStatus.BAD_REQUEST),
            )
        img_val = raw_img.strip()
        if not IMAGE_REF_RE.fullmatch(img_val) or img_val.startswith("-"):
            raise SecurityBoundaryError(
                "INVALID_IMAGE_REF",
                f"服务 {svc_name} 必须指定合法的镜像引用 (image)",
                int(HTTPStatus.BAD_REQUEST),
            )

        clean_svc: dict[str, Any] = dict(svc_cfg)
        clean_svc.pop("privileged", None)
        clean_svc["image"] = img_val
        if clean_sec_opts is not None:
            clean_svc["security_opt"] = clean_sec_opts
        if clean_caps is not None:
            clean_svc["cap_add"] = clean_caps

        if "container_name" in clean_svc:
            raw_cname = clean_svc["container_name"]
            if not isinstance(raw_cname, str):
                raise SecurityBoundaryError(
                    "INVALID_CONTAINER_REF",
                    "container_name 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            cname = raw_cname.strip()
            if is_protected_container_name(cname):
                raise SecurityBoundaryError(
                    "PROTECTED_CONTAINER",
                    "禁止使用受保护系统核心容器名称 miot_central",
                )
            if not CONTAINER_ID_OR_NAME_RE.fullmatch(cname):
                raise SecurityBoundaryError("INVALID_CONTAINER_REF", "container_name 格式非法", int(HTTPStatus.BAD_REQUEST))
            clean_svc["container_name"] = cname

        if "restart" in clean_svc:
            r_raw = clean_svc["restart"]
            if r_raw is False:
                r_str = "no"
            elif isinstance(r_raw, str):
                r_str = r_raw.strip()
            else:
                raise SecurityBoundaryError(
                    "INVALID_RESTART_POLICY",
                    f"服务 {svc_name} 的 restart 策略不合法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if r_str not in VALID_RESTART_POLICIES:
                raise SecurityBoundaryError(
                    "INVALID_RESTART_POLICY",
                    f"服务 {svc_name} 的 restart 策略不合法",
                    int(HTTPStatus.BAD_REQUEST),
                )
            clean_svc["restart"] = r_str

        if "read_only" in clean_svc:
            clean_svc["read_only"] = _parse_strict_yaml_bool(
                clean_svc["read_only"],
                field_name=f"services.{svc_name}.read_only",
            )

        if "tmpfs" in clean_svc:
            raw_tmpfs = clean_svc["tmpfs"]
            if raw_tmpfs is None:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 不能为空",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if isinstance(raw_tmpfs, str):
                clean_svc["tmpfs"] = _audit_service_tmpfs_entry(raw_tmpfs, svc_name=svc_name)
            elif isinstance(raw_tmpfs, list):
                clean_svc["tmpfs"] = [
                    _audit_service_tmpfs_entry(item, svc_name=svc_name)
                    for item in raw_tmpfs
                ]
            else:
                raise SecurityBoundaryError(
                    "INVALID_VOLUME_SPEC",
                    f"服务 {svc_name} 的 tmpfs 必须为字符串或字符串列表",
                    int(HTTPStatus.BAD_REQUEST),
                )

        if "logging" in clean_svc:
            raw_log = clean_svc["logging"]
            if not isinstance(raw_log, dict):
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging 配置必须为对象映射",
                    int(HTTPStatus.BAD_REQUEST),
                )
            unknown_log_keys = set(raw_log.keys()) - {"driver", "options"}
            if unknown_log_keys:
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging 包含不允许字段: {', '.join(sorted(unknown_log_keys))}",
                    int(HTTPStatus.BAD_REQUEST),
                )
            raw_driver = raw_log.get("driver", "json-file")
            if not isinstance(raw_driver, str):
                raise SecurityBoundaryError(
                    "INVALID_LOGGING_CONFIG",
                    f"服务 {svc_name} 的 logging.driver 必须为字符串",
                    int(HTTPStatus.BAD_REQUEST),
                )
            log_driver = raw_driver.strip()
            if log_driver not in {"json-file", "local", "none"}:
                raise SecurityBoundaryError(
                    "UNSAFE_LOGGING_DRIVER_DENIED",
                    f"安全基线禁止使用外部或非常规日志驱动 {log_driver!r}（仅允许 json-file / local / none）",
                )
            clean_log: dict[str, Any] = {"driver": log_driver}
            if "options" in raw_log and raw_log["options"] is not None:
                raw_opts = raw_log["options"]
                if not isinstance(raw_opts, dict):
                    raise SecurityBoundaryError(
                        "INVALID_LOGGING_CONFIG",
                        f"服务 {svc_name} 的 logging.options 必须为键值映射",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                if log_driver == "none" and raw_opts:
                    raise SecurityBoundaryError(
                        "INVALID_LOGGING_CONFIG",
                        f"服务 {svc_name} 的 logging.driver 为 none 时不允许配置 options",
                        int(HTTPStatus.BAD_REQUEST),
                    )
                allowed_log_opts = {"max-size", "max-file", "compress"}
                bad_log_opts = set(raw_opts.keys()) - allowed_log_opts
                if bad_log_opts:
                    raise SecurityBoundaryError(
                        "UNSAFE_LOGGING_OPTION_DENIED",
                        f"服务 {svc_name} 的 logging.options 包含不允许选项: {', '.join(sorted(bad_log_opts))}",
                    )
                clean_log_opts: dict[str, Any] = {}
                for opt_k, opt_v in raw_opts.items():
                    if opt_k == "max-size":
                        if not isinstance(opt_v, str) or not re.fullmatch(
                            r"[1-9][0-9]{0,8}(?:[kKmMgG][bB]?)?", opt_v.strip()
                        ):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-size 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        clean_log_opts["max-size"] = opt_v.strip()
                    elif opt_k == "max-file":
                        if isinstance(opt_v, bool):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        if isinstance(opt_v, int):
                            mf_int = opt_v
                        elif isinstance(opt_v, str) and re.fullmatch(r"[1-9][0-9]{0,2}", opt_v.strip()):
                            mf_int = int(opt_v.strip())
                        else:
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 格式非法",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        if not (1 <= mf_int <= 100):
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.max-file 超出允许范围 (1..100)",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                        clean_log_opts["max-file"] = str(mf_int)
                    elif opt_k == "compress":
                        if isinstance(opt_v, bool):
                            clean_log_opts["compress"] = "true" if opt_v else "false"
                        elif isinstance(opt_v, str) and opt_v.strip().lower() in ("true", "false"):
                            clean_log_opts["compress"] = opt_v.strip().lower()
                        else:
                            raise SecurityBoundaryError(
                                "INVALID_LOGGING_CONFIG",
                                f"服务 {svc_name} 的 logging.options.compress 必须为布尔值",
                                int(HTTPStatus.BAD_REQUEST),
                            )
                clean_log["options"] = clean_log_opts
            clean_svc["logging"] = clean_log

        if "environment" in clean_svc:
            audited_env = _audit_service_environment(
                clean_svc["environment"],
                svc_name=svc_name,
            )
            if audited_env is None:
                clean_svc.pop("environment", None)
            else:
                clean_svc["environment"] = audited_env

        if "volumes" in clean_svc and clean_svc["volumes"] is not None:
            raw_vols = clean_svc["volumes"]
            if not isinstance(raw_vols, list):
                raise SecurityBoundaryError("INVALID_VOLUME_SPEC", "服务 volumes 必须为列表", int(HTTPStatus.BAD_REQUEST))
            clean_svc["volumes"] = [
                _audit_and_rewrite_service_volume(v, declared_named_volumes, sandbox, pending_host_dirs)
                for v in raw_vols
            ]

        clean_services[svc_name] = clean_svc

    if out_pending_dirs is not None:
        out_pending_dirs.extend(pending_host_dirs)
    if create_host_dirs:
        for logical_dir in pending_host_dirs:
            sandbox.ensure_host_dir(logical_dir)

    sanitized_doc["services"] = clean_services
    return json.dumps(sanitized_doc, ensure_ascii=False, indent=2) + "\n"


_DOCKER_TS_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T ](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?:\s*(?P<tz>[Zz]|[+-]\d{2}:?\d{2}))?"
    r"(?:\s+[A-Za-z0-9_/+.:=-]+)*$"
)


def _parse_iso_timestamp_ms(raw_ts: str) -> int:
    cleaned = (raw_ts or "").strip()
    if not cleaned:
        return 0
    try:
        # Handle Docker timestamps like "2026-11-02 10:20:30 +0800 CST" and ISO-8601
        m = _DOCKER_TS_RE.fullmatch(cleaned)
        if m is not None:
            frac = m.group("frac")
            micro_part = f".{frac[:6].ljust(6, '0')}" if frac else ""
            tz = m.group("tz") or ""
            if tz.upper() == "Z":
                tz_part = "+00:00"
            elif tz and ":" not in tz:
                tz_part = f"{tz[:3]}:{tz[3:]}"
            else:
                tz_part = tz
            iso_part = f"{m.group('date')}T{m.group('time')}{micro_part}{tz_part}"
        else:
            iso_part = cleaned
        dt = datetime.datetime.fromisoformat(iso_part)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return 0



def _unwrap_compose_ips(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    out: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = [ip_obj]
    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            out.append(ip_obj.ipv4_mapped)
        if ip_obj.sixtofour is not None:
            out.append(ip_obj.sixtofour)
        if ip_obj.teredo is not None:
            out.extend(ip_obj.teredo)
        ip_int = int(ip_obj)
        if (ip_int >> 32) == 0xFFFF_0000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
        if (ip_int >> 32) == 0x0064FF9B_00000000_00000000:
            out.append(ipaddress.IPv4Address(ip_int & 0xFFFFFFFF))
    return out


def _is_forbidden_compose_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        not ip_obj.is_global
        or ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or getattr(ip_obj, "is_site_local", False)
        or (isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _IPV4_THIS_NETWORK)
        or (
            isinstance(ip_obj, ipaddress.IPv6Address)
            and (ip_obj in _IPV6_COMPAT_NETWORK or ip_obj in _IPV6_LOCAL_NAT64_NETWORK)
        )
    )


def normalize_optional_sha256(raw: str | None) -> str | None:
    cleaned = str(raw or "").strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("sha256:"):
        cleaned = cleaned[7:].strip()
    cleaned = cleaned.lower()
    if not SHA256_HEX_RE.fullmatch(cleaned):
        raise SecurityBoundaryError(
            "INVALID_SHA256",
            "SHA-256 校验摘要格式无效（必须为 64 位十六进制字符，可带 sha256: 前缀）",
            int(HTTPStatus.BAD_REQUEST),
        )
    return cleaned


def validate_compose_download_url(
    raw_url: str,
    *,
    resolve_dns: bool = True,
    dns_resolver: Callable[..., Any] = socket.getaddrinfo,
) -> tuple[str, str, int, str, list[tuple[int, int, int, str, tuple[Any, ...]]]]:
    cleaned = str(raw_url or "").strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址为空、过长或包含非法控制字符",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        raw_port = parsed.port
    except ValueError as exc:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址格式无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址仅允许 https:// 协议且必须包含有效主机名",
            int(HTTPStatus.BAD_REQUEST),
        )
    if raw_port is not None and not (1 <= raw_port <= 65535):
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址端口超出合法范围",
            int(HTTPStatus.BAD_REQUEST),
        )
    if "\\" in parsed.netloc or "\\" in parsed.hostname:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名包含非法反斜杠",
            int(HTTPStatus.BAD_REQUEST),
        )
    if parsed.username or parsed.password:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址不允许内嵌认证凭据",
            int(HTTPStatus.BAD_REQUEST),
        )
    raw_host = parsed.hostname
    try:
        host = raw_host.strip("[]").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名编码无效",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if not host or "%" in raw_host or "%" in host:
        raise SecurityBoundaryError(
            "INVALID_COMPOSE_URL",
            "Compose 下载地址主机名包含非法字符或作用域标识",
            int(HTTPStatus.BAD_REQUEST),
        )
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith(".localhost")
        or host.endswith(".local")
        or host.endswith(".lan")
    ):
        raise SecurityBoundaryError(
            "SSRF_DOWNLOAD_DENIED",
            "禁止从本机或局域网内部域名下载 Compose 二进制文件",
            int(HTTPStatus.BAD_REQUEST),
        )

    def _assert_public_ip(ip_str: str) -> None:
        clean_ip = ip_str.split("%", 1)[0]
        ip_obj = ipaddress.ip_address(clean_ip)
        if any(_is_forbidden_compose_ip(cand) for cand in _unwrap_compose_ips(ip_obj)):
            raise SecurityBoundaryError(
                "SSRF_DOWNLOAD_DENIED",
                "禁止向回环、私网、链路本地或非公网地址发起 Compose 下载请求",
                int(HTTPStatus.BAD_REQUEST),
            )

    port = int(raw_port) if raw_port is not None else 443
    request_target = parsed.path or "/"
    if parsed.query:
        request_target = f"{request_target}?{parsed.query}"

    is_ip_literal = False
    try:
        _assert_public_ip(host)
        is_ip_literal = True
    except ValueError:
        pass

    pinned_addrs: list[tuple[int, int, int, str, tuple[Any, ...]]] = []
    if resolve_dns:
        try:
            infos = list(dns_resolver(host, port, 0, socket.SOCK_STREAM))
        except OSError as exc:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"无法解析 Compose 下载源域名 {host}: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        if not infos:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"Compose 下载源域名 {host} 未返回可用 IP 地址",
                int(HTTPStatus.BAD_GATEWAY),
            )
        for family, socktype, proto, canonname, sockaddr in infos:
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0])
            _assert_public_ip(raw_ip)
            pinned_addrs.append((family, socktype, proto, canonname, sockaddr))
        if not pinned_addrs:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"Compose 下载源域名 {host} 未解析到可连接地址",
                int(HTTPStatus.BAD_GATEWAY),
            )
    elif is_ip_literal:
        ip_obj = ipaddress.ip_address(host)
        fam = socket.AF_INET6 if isinstance(ip_obj, ipaddress.IPv6Address) else socket.AF_INET
        sockaddr = (host, port, 0, 0) if fam == socket.AF_INET6 else (host, port)
        pinned_addrs.append((fam, socket.SOCK_STREAM, 0, "", sockaddr))

    return cleaned, host, port, request_target, pinned_addrs


def _connect_pinned_compose_socket(
    pinned_addrs: list[tuple[int, int, int, str, tuple[Any, ...]]],
    timeout: float | None,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
    last_err: OSError | None = None
    for family, socktype, proto, _, sockaddr in pinned_addrs:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT and timeout is not None:
                sock.settimeout(timeout)
            if source_address is not None:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError("未找到可连接的已校验地址")


def _sha256_regular_file(path: Path, max_bytes: int = MAX_COMPOSE_DOWNLOAD_BYTES) -> str:
    """Stream-compute SHA-256 of an existing regular non-symlink file using O_NOFOLLOW + fstat parity."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法读取 Compose 二进制元数据: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise SecurityBoundaryError(
            "SYMLINK_FORBIDDEN",
            "Compose 二进制不能为符号链接",
            int(HTTPStatus.BAD_REQUEST),
        )
    if not stat.S_ISREG(st.st_mode):
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "Compose 目标不是有效的常规文件",
            int(HTTPStatus.BAD_REQUEST),
        )
    open_flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        open_flags |= os.O_NOFOLLOW
    if hasattr(os, "O_BINARY"):
        open_flags |= os.O_BINARY
    try:
        fd = os.open(path, open_flags)
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法安全打开 Compose 二进制进行摘要校验: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    try:
        with os.fdopen(fd, "rb") as fp:
            fst = os.fstat(fp.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SecurityBoundaryError(
                    "COMPOSE_BINARY_INVALID_ARCH",
                    "Compose 目标文件句柄不是常规文件",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if st.st_ino and fst.st_ino and (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "Compose 目标文件在摘要校验期间发生替换",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if fst.st_size > max_bytes:
                raise SecurityBoundaryError(
                    "COMPOSE_DOWNLOAD_TOO_LARGE",
                    f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                    int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                )
            hasher = hashlib.sha256()
            total_bytes = 0
            while True:
                chunk = fp.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_TOO_LARGE",
                        f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                        int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                    )
                hasher.update(chunk)
            return hasher.hexdigest().lower()
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"读取 Compose 二进制计算 SHA-256 失败: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc


def _is_posix_ancestors_root_owned(start_dir: str) -> bool:
    """Verify every directory (or usr-merge symlink) from start_dir up to `/` is root-owned and non-writable."""
    seen: set[str] = set()
    cur = posixpath.normpath(start_dir)
    while cur and cur not in seen:
        seen.add(cur)
        st = os.lstat(cur)
        if st.st_uid != 0:
            return False
        if stat.S_ISDIR(st.st_mode):
            if (st.st_mode & 0o022) != 0:
                return False
        elif not stat.S_ISLNK(st.st_mode):
            return False
        if cur == "/":
            break
        cur = posixpath.dirname(cur)
    return "/" in seen


def _is_trusted_host_compose_binary(
    raw_path: str,
    allowed_dirs: tuple[str, ...],
    *,
    exclude_dir: Path | None = None,
    enforce_posix_ownership: bool | None = None,
) -> bool:
    """Verify host Docker/Compose CLI binary resides in an allowed system dir with root-only write chain."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned or not cleaned.startswith("/"):
        return False
    raw_norm = posixpath.normpath(cleaned)
    raw_parent = posixpath.dirname(raw_norm)
    allowed_norm = {posixpath.normpath(d) for d in allowed_dirs}
    if raw_parent not in allowed_norm:
        return False

    try:
        real_candidate = os.path.realpath(raw_norm)
        real_norm = posixpath.normpath(real_candidate) if real_candidate.startswith("/") else real_candidate
        allowed_real = set(allowed_norm)
        for d in allowed_norm:
            resolved_d = os.path.realpath(d)
            if resolved_d.startswith("/"):
                allowed_real.add(posixpath.normpath(resolved_d))
        if not real_norm.startswith("/") or posixpath.dirname(real_norm) not in allowed_real:
            return False

        if exclude_dir is not None:
            ex_candidates: list[str] = []
            raw_ex = str(exclude_dir).replace("\\", "/")
            if raw_ex.startswith("/"):
                ex_candidates.append(posixpath.normpath(raw_ex))
            real_ex = os.path.realpath(str(exclude_dir)).replace("\\", "/")
            if real_ex.startswith("/"):
                ex_candidates.append(posixpath.normpath(real_ex))
            for ex in ex_candidates:
                ex_prefix = "/" if ex == "/" else ex.rstrip("/") + "/"
                if raw_norm == ex or raw_norm.startswith(ex_prefix) or real_norm == ex or real_norm.startswith(ex_prefix):
                    return False

        lstat_raw = os.lstat(raw_norm)
        st_real = os.lstat(real_norm)
        if not stat.S_ISREG(st_real.st_mode):
            return False
        if not os.access(real_norm, os.X_OK):
            return False

        check_posix = (os.name == "posix") if enforce_posix_ownership is None else bool(enforce_posix_ownership)
        if check_posix:
            if stat.S_ISLNK(lstat_raw.st_mode) and lstat_raw.st_uid != 0:
                return False
            if (
                st_real.st_uid != 0
                or (st_real.st_mode & 0o022) != 0
                or (st_real.st_mode & 0o6000) != 0
                or (st_real.st_mode & 0o111) == 0
            ):
                return False
            if not _is_posix_ancestors_root_owned(raw_parent):
                return False
            real_parent = posixpath.dirname(real_norm)
            if real_parent != raw_parent and not _is_posix_ancestors_root_owned(real_parent):
                return False
        return True
    except OSError:
        return False


def verify_elf64_aarch64_binary(binary_path: Path) -> None:
    if binary_path.is_symlink() or not binary_path.is_file():
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的 Compose 文件缺失或为非法符号链接",
            int(HTTPStatus.BAD_REQUEST),
        )
    try:
        with binary_path.open("rb") as fp:
            header = fp.read(20)
    except OSError as exc:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"无法读取已下载的 Compose 二进制头: {exc}",
            int(HTTPStatus.BAD_REQUEST),
        ) from exc
    if len(header) < 20 or header[:4] != b"\x7fELF":
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的文件不是有效的 ELF 可执行文件（魔数校验失败）",
            int(HTTPStatus.BAD_REQUEST),
        )
    ei_class = header[4]
    ei_data = header[5]
    if ei_class != 2 or ei_data not in (1, 2):
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            "下载的文件不是 64 位 ELF 可执行文件（EI_CLASS 必须为 ELFCLASS64）",
            int(HTTPStatus.BAD_REQUEST),
        )
    endian = "little" if ei_data == 1 else "big"
    e_machine = int.from_bytes(header[18:20], endian)
    if e_machine != 183:
        raise SecurityBoundaryError(
            "COMPOSE_BINARY_INVALID_ARCH",
            f"下载的 ELF 二进制架构不匹配（期望 AArch64/e_machine=183，实际 {e_machine}）",
            int(HTTPStatus.BAD_REQUEST),
        )


def download_compose_binary_to_file(
    url: str,
    dest_tmp: Path,
    max_bytes: int = MAX_COMPOSE_DOWNLOAD_BYTES,
    *,
    timeout_sec: float = 30.0,
    dns_resolver: Callable[..., Any] = socket.getaddrinfo,
) -> tuple[str, int, str]:
    current_url = url
    ssl_ctx = ssl.create_default_context()
    for hop in range(MAX_COMPOSE_REDIRECTS + 1):
        clean_url, host, port, req_target, pinned_addrs = validate_compose_download_url(
            current_url,
            resolve_dns=True,
            dns_resolver=dns_resolver,
        )

        class _PinnedHTTPSConnection(http.client.HTTPSConnection):
            def connect(self) -> None:
                raw_sock = _connect_pinned_compose_socket(
                    pinned_addrs,
                    self.timeout,
                    self.source_address,
                )
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)

        conn = _PinnedHTTPSConnection(host, port, timeout=timeout_sec, context=ssl_ctx)
        try:
            conn.request(
                "GET",
                req_target,
                headers={
                    "User-Agent": "xiaomi-nas-plugin-hub-dockerctl/1.0",
                    "Accept": "application/octet-stream, */*",
                    "Connection": "close",
                },
            )
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308):
                location = (resp.getheader("Location") or "").strip()
                resp.read()
                if not location or hop >= MAX_COMPOSE_REDIRECTS:
                    raise SecurityBoundaryError(
                        "COMPOSE_DOWNLOAD_FAILED",
                        "Compose 下载重定向次数过多或缺少目标地址",
                        int(HTTPStatus.BAD_GATEWAY),
                    )
                current_url = urllib.parse.urljoin(clean_url, location)
                continue
            if resp.status != 200:
                raise SecurityBoundaryError(
                    "COMPOSE_DOWNLOAD_FAILED",
                    f"下载 Compose 二进制失败（上游 HTTP {resp.status}）",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            raw_cl = (resp.getheader("Content-Length") or "").strip()
            if raw_cl:
                try:
                    if int(raw_cl) > max_bytes:
                        raise SecurityBoundaryError(
                            "COMPOSE_DOWNLOAD_TOO_LARGE",
                            f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                            int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                        )
                except ValueError:
                    pass
            hasher = hashlib.sha256()
            total_bytes = 0
            open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            if hasattr(os, "O_NOFOLLOW"):
                open_flags |= os.O_NOFOLLOW
            if hasattr(os, "O_BINARY"):
                open_flags |= os.O_BINARY
            fd = os.open(dest_tmp, open_flags, 0o600)
            try:
                with os.fdopen(fd, "wb") as out_fp:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > max_bytes:
                            raise SecurityBoundaryError(
                                "COMPOSE_DOWNLOAD_TOO_LARGE",
                                f"Compose 二进制体积超过上限（最大允许 {max_bytes // (1024 * 1024)} MiB）",
                                int(HTTPStatus.REQUEST_ENTITY_TOO_LARGE),
                            )
                        hasher.update(chunk)
                        out_fp.write(chunk)
                    out_fp.flush()
                    os.fsync(out_fp.fileno())
            except Exception:
                try:
                    dest_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            if total_bytes <= 0:
                try:
                    dest_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise SecurityBoundaryError(
                    "COMPOSE_DOWNLOAD_FAILED",
                    "下载的 Compose 文件内容为空",
                    int(HTTPStatus.BAD_GATEWAY),
                )
            return hasher.hexdigest(), total_bytes, clean_url
        except SecurityBoundaryError:
            raise
        except ssl.SSLError as exc:
            raise SecurityBoundaryError(
                "COMPOSE_TLS_VERIFY_FAILED",
                f"Compose 下载源 TLS 证书校验失败: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        except (OSError, http.client.HTTPException) as exc:
            raise SecurityBoundaryError(
                "COMPOSE_DOWNLOAD_FAILED",
                f"下载 Compose 二进制网络异常: {exc}",
                int(HTTPStatus.BAD_GATEWAY),
            ) from exc
        finally:
            try:
                conn.close()
            except OSError:
                pass
    raise SecurityBoundaryError(
        "COMPOSE_DOWNLOAD_FAILED",
        "Compose 下载未能完成",
        int(HTTPStatus.BAD_GATEWAY),
    )


def _parse_compose_version_output(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        match = COMPOSE_VERSION_TOKEN_RE.search(cleaned)
        if match:
            tok = match.group(0)
            return tok if tok.startswith("v") else f"v{tok}"
        return cleaned[:80]
    return ""


class DockerCtlBackend:
    """Zero-trust Docker management backend enforcing miot_central protection and data-pool mount sandboxing."""

    def __init__(
        self,
        *,
        state_dir: Path,
        compose_dir: Path,
        pool_mount: Path,
        owner_id: str = "u10001",
        docker_bin: str = "/data/docker/docker",
        compose_bin_dir: Path | None = None,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = _default_cmd_runner,
        wall_clock: Callable[[], float] = time.time,
        require_pool_ready: bool = True,
        require_pool_mount: bool = False,
        mount_checker: Callable[[Path], bool] = os.path.ismount,
        http_long_op_wait_sec: float = 45.0,
        external_compose_which: Callable[[], str | None] | None = None,
        compose_downloader: Callable[[str, Path, int], tuple[str, int, str]] | None = None,
        compose_dns_resolver: Callable[..., Any] = socket.getaddrinfo,
        trusted_compose_sha256s: Collection[str] | None = None,
        native_compose_plugin_finder: Callable[[], str | None] | None = None,
        trusted_host_compose_verifier: Callable[..., bool] | None = None,
    ) -> None:
        self.state_dir = ensure_private_dir(state_dir, mode=0o700)
        self.compose_dir = ensure_private_dir(compose_dir, mode=0o700)
        self.compose_bin_dir = compose_bin_dir if compose_bin_dir is not None else (self.state_dir / "bin")
        self.image_meta_file = self.state_dir / "image-metadata.json"
        self.compose_meta_file = self.state_dir / "compose-engine-meta.json"
        self.sandbox = DataPoolSandbox(
            pool_mount=pool_mount,
            owner_id=owner_id,
            require_ready=require_pool_ready,
            require_mount=require_pool_mount,
            mount_checker=mount_checker,
        )
        self.docker_bin = docker_bin
        self.cmd_runner = cmd_runner
        self.wall_clock = wall_clock
        self.http_long_op_wait_sec = max(0.0, float(http_long_op_wait_sec))
        self._external_compose_which = (
            external_compose_which
            if external_compose_which is not None
            else (lambda: shutil.which("docker-compose", path=EXTERNAL_COMPOSE_SEARCH_PATH))
        )
        self._compose_downloader = compose_downloader
        self._compose_dns_resolver = compose_dns_resolver
        self._trusted_compose_sha256s = (
            frozenset(str(s).strip().lower() for s in trusted_compose_sha256s if str(s).strip())
            if trusted_compose_sha256s is not None
            else TRUSTED_COMPOSE_ARM64_SHA256S
        )
        self._trusted_host_compose_verifier = (
            trusted_host_compose_verifier
            if trusted_host_compose_verifier is not None
            else _is_trusted_host_compose_binary
        )
        self._native_compose_plugin_finder = (
            native_compose_plugin_finder
            if native_compose_plugin_finder is not None
            else self._default_find_trusted_native_compose_plugin
        )
        self._lock = threading.RLock()
        self._pull_semaphore = threading.BoundedSemaphore(1)
        self._compose_engine_lock = threading.Lock()
        self._stack_locks: dict[str, threading.RLock] = {}
        self._stack_meta_locks: dict[str, threading.RLock] = {}
        self._ops_lock = threading.Lock()
        self._operations: dict[str, dict[str, Any]] = {}
        self._op_order: list[str] = []
        self._op_events: dict[str, threading.Event] = {}
        self._op_threads: set[threading.Thread] = set()
        self._pulled_at_map: dict[str, int] = self._load_image_meta()

    def _get_stack_lock(self, stack_name: str) -> threading.RLock:
        with self._lock:
            lock = self._stack_locks.get(stack_name)
            if lock is None:
                lock = threading.RLock()
                self._stack_locks[stack_name] = lock
            return lock

    def _get_stack_meta_lock(self, stack_name: str) -> threading.RLock:
        with self._lock:
            lock = self._stack_meta_locks.get(stack_name)
            if lock is None:
                lock = threading.RLock()
                self._stack_meta_locks[stack_name] = lock
            return lock

    def close(self, timeout: float = 2.0) -> None:
        with self._ops_lock:
            threads = list(self._op_threads)
        cur = threading.current_thread()
        deadline = time.monotonic() + max(0.0, float(timeout))
        for th in threads:
            if th is not cur and th.is_alive():
                rem = max(0.0, deadline - time.monotonic())
                th.join(timeout=rem)

    @staticmethod
    def _compact_operation_result(result: dict[str, Any]) -> dict[str, Any]:
        compact = copy.deepcopy(result)
        compact.pop("images", None)
        compact.pop("composeStacks", None)
        return compact

    @staticmethod
    def _public_operation_view(
        op: dict[str, Any],
        *,
        include_result: bool = False,
    ) -> dict[str, Any]:
        view: dict[str, Any] = {
            "operationId": op["operationId"],
            "kind": op["kind"],
            "target": op["target"],
            "operationStatus": op["status"],
            "startedAtMs": op["startedAtMs"],
            "finishedAtMs": op.get("finishedAtMs"),
        }
        if op["status"] == "succeeded" and include_result:
            view["result"] = copy.deepcopy(op.get("result"))
        elif op["status"] == "failed":
            view["errorCode"] = op.get("errorCode") or "INTERNAL_ERROR"
            view["error"] = op.get("errorMessage") or "后台执行失败"
            view["errorStatus"] = int(op.get("errorStatus") or HTTPStatus.INTERNAL_SERVER_ERROR)
        return view

    def _prune_operations_locked(self) -> None:
        finished_ids = [
            oid
            for oid in self._op_order
            if oid in self._operations and self._operations[oid]["status"] != "running"
        ]
        while len(finished_ids) > MAX_RETAINED_OPERATIONS:
            drop_id = finished_ids.pop(0)
            self._operations.pop(drop_id, None)
            self._op_events.pop(drop_id, None)
            self._op_order = [oid for oid in self._op_order if oid != drop_id]

    def _create_operation(self, *, kind: str, target: str) -> tuple[str, threading.Event]:
        op_id = f"dk-op-{secrets.token_hex(6)}"
        done_ev = threading.Event()
        now_ms = int(self.wall_clock() * 1000)
        record = {
            "operationId": op_id,
            "kind": kind,
            "target": target,
            "status": "running",
            "startedAtMs": now_ms,
            "finishedAtMs": None,
            "result": None,
            "errorCode": None,
            "errorMessage": None,
            "errorStatus": None,
        }
        with self._ops_lock:
            self._operations[op_id] = record
            self._op_order.append(op_id)
            self._op_events[op_id] = done_ev
            self._prune_operations_locked()
        return op_id, done_ev

    def _finish_operation_success(self, op_id: str, result: dict[str, Any]) -> None:
        now_ms = int(self.wall_clock() * 1000)
        compact_result = self._compact_operation_result(result)
        with self._ops_lock:
            op = self._operations.get(op_id)
            ev = self._op_events.get(op_id)
            if op is not None:
                op["status"] = "succeeded"
                op["finishedAtMs"] = now_ms
                op["result"] = compact_result
            if ev is not None:
                ev.set()

    def _finish_operation_error(self, op_id: str, exc: Exception) -> None:
        now_ms = int(self.wall_clock() * 1000)
        with self._ops_lock:
            op = self._operations.get(op_id)
            ev = self._op_events.get(op_id)
            if op is not None:
                op["status"] = "failed"
                op["finishedAtMs"] = now_ms
                if isinstance(exc, SecurityBoundaryError):
                    op["errorCode"] = exc.code
                    op["errorMessage"] = exc.message
                    op["errorStatus"] = int(exc.status)
                else:
                    op["errorCode"] = "INTERNAL_ERROR"
                    op["errorMessage"] = "后台执行失败，请检查 Docker 服务状态后重试"
                    op["errorStatus"] = int(HTTPStatus.INTERNAL_SERVER_ERROR)
            if ev is not None:
                ev.set()

    def get_operation(self, operation_id: str) -> dict[str, Any]:
        cleaned = (operation_id or "").strip()
        if not OPERATION_ID_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_OPERATION_ID",
                "操作标识格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        with self._ops_lock:
            op = self._operations.get(cleaned)
            if op is None:
                raise SecurityBoundaryError(
                    "OPERATION_NOT_FOUND",
                    "未找到对应的后台操作记录或记录已过期",
                    int(HTTPStatus.NOT_FOUND),
                )
            return {"ok": True, **self._public_operation_view(op, include_result=True)}

    def list_operations(self) -> list[dict[str, Any]]:
        with self._ops_lock:
            return [
                self._public_operation_view(self._operations[oid], include_result=False)
                for oid in reversed(self._op_order)
                if oid in self._operations
            ]

    def _run_tracked_operation(
        self,
        *,
        kind: str,
        target: str,
        wait_timeout_sec: float | None,
        runner_fn: Callable[[str], dict[str, Any]],
    ) -> tuple[int, dict[str, Any]]:
        op_id, done_ev = self._create_operation(kind=kind, target=target)
        sync_result_box: list[dict[str, Any] | None] = [None]
        sync_exc_box: list[Exception | None] = [None]

        def _worker() -> None:
            try:
                res = runner_fn(op_id)
            except Exception as exc:
                sync_exc_box[0] = exc
                self._finish_operation_error(op_id, exc)
            else:
                sync_result_box[0] = res
                self._finish_operation_success(op_id, res)
            finally:
                with self._ops_lock:
                    self._op_threads.discard(threading.current_thread())

        th = threading.Thread(target=_worker, name=f"dockerctl-op-{op_id}", daemon=True)
        with self._ops_lock:
            self._op_threads.add(th)
        try:
            th.start()
        except Exception as exc:
            with self._ops_lock:
                self._op_threads.discard(th)
            self._finish_operation_error(op_id, exc)
            raise

        wait_sec = (
            self.http_long_op_wait_sec
            if wait_timeout_sec is None
            else max(0.0, min(self.http_long_op_wait_sec, float(wait_timeout_sec)))
        )
        if done_ev.wait(timeout=wait_sec):
            th.join(timeout=1.0)
            exc_obj = sync_exc_box[0]
            if exc_obj is not None:
                raise exc_obj
            sync_result = sync_result_box[0]
            assert isinstance(sync_result, dict)
            return int(HTTPStatus.OK), copy.deepcopy(sync_result)

        return int(HTTPStatus.ACCEPTED), {
            "ok": True,
            "accepted": True,
            "operationId": op_id,
            "operationStatus": "running",
            "kind": kind,
            "target": target,
        }

    def _load_image_meta(self) -> dict[str, int]:
        loaded = read_private_json(self.image_meta_file, default={})
        if isinstance(loaded, dict):
            return {k: v for k, v in loaded.items() if isinstance(k, str) and type(v) is int}
        return {}

    def _save_image_meta_locked(self) -> None:
        atomic_write_private_json(self.image_meta_file, self._pulled_at_map, mode=0o600)

    def _validate_container_ref(self, ref: str) -> str:
        cleaned = (ref or "").strip().lstrip("/")
        if not CONTAINER_ID_OR_NAME_RE.fullmatch(cleaned):
            raise SecurityBoundaryError(
                "INVALID_CONTAINER_REF",
                "容器标识格式非法",
                int(HTTPStatus.BAD_REQUEST),
            )
        return cleaned

    def list_containers(self) -> list[dict[str, Any]]:
        rc, out, err = self.cmd_runner([self.docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")

        stats_by_name: dict[str, tuple[float, str]] = {}
        try:
            rc_st, out_st, _ = self.cmd_runner(
                [self.docker_bin, "stats", "--no-stream", "--format", "{{json .}}"],
                10.0,
            )
        except SecurityBoundaryError as exc:
            if exc.code not in ("PULL_TIMEOUT", "COMMAND_TIMEOUT"):
                raise
            rc_st, out_st = 1, ""
        if rc_st == 0:
            for line in out_st.splitlines():
                if not line.strip():
                    continue
                try:
                    st_item = json.loads(line)
                    c_name = str(st_item.get("Name") or "").lstrip("/")
                    cpu_raw = str(st_item.get("CPUPerc") or "0%").rstrip("%").strip()
                    mem_usage = str(st_item.get("MemUsage") or "0B").split("/")[0].strip()
                    stats_by_name[c_name] = (round(float(cpu_raw or 0.0), 2), mem_usage or "0 B")
                except Exception:
                    continue

        raw_containers: list[dict[str, Any]] = []
        ids_to_inspect: list[str] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "DAEMON_UNAVAILABLE",
                    "Docker 守护进程返回了无效的容器列表数据",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            if not isinstance(item, dict):
                continue
            cid = str(item.get("ID") or "").strip()
            cnames = _parse_docker_names(item.get("Names"))
            cname = cnames[0] if cnames else ""
            raw_state = str(item.get("State") or "").strip().lower()
            norm_state = (
                "running"
                if raw_state == "running"
                else ("restarting" if raw_state == "restarting" else "exited")
            )
            cpu_pct, mem_txt = next(
                (stats_by_name[n] for n in cnames if n in stats_by_name),
                (0.0, "0 B"),
            )
            if cid:
                ids_to_inspect.append(cid)
            raw_containers.append(
                {
                    "id": cid[:12] if len(cid) > 12 else cid,
                    "fullId": cid,
                    "name": cname,
                    "image": str(item.get("Image") or ""),
                    "state": norm_state,
                    "status": str(item.get("Status") or ""),
                    "statusText": str(item.get("Status") or ""),
                    "ports": str(item.get("Ports") or "-"),
                    "cpu_percent": cpu_pct,
                    "cpuPercent": cpu_pct,
                    "memory": mem_txt,
                    "memoryText": mem_txt,
                    "restartPolicy": "no",
                    "protectedSystem": any(is_protected_container_name(n) for n in cnames),
                }
            )

        if ids_to_inspect:
            try:
                rc_ins, out_ins, _ = self.cmd_runner(
                    [self.docker_bin, "inspect", "--format", "{{.Id}}|{{.HostConfig.RestartPolicy.Name}}", *ids_to_inspect],
                    10.0,
                )
            except SecurityBoundaryError as exc:
                if exc.code not in ("PULL_TIMEOUT", "COMMAND_TIMEOUT"):
                    raise
                rc_ins, out_ins = 1, ""
            if rc_ins == 0:
                policy_by_full_id: dict[str, str] = {}
                for ln in out_ins.splitlines():
                    full_id, _, pol = ln.partition("|")
                    pol_clean = pol.strip()
                    if pol_clean in VALID_RESTART_POLICIES:
                        policy_by_full_id[full_id.strip()] = pol_clean
                for entry in raw_containers:
                    full_id = entry.get("fullId", "")
                    if full_id in policy_by_full_id:
                        entry["restartPolicy"] = policy_by_full_id[full_id]
        for entry in raw_containers:
            entry.pop("fullId", None)
        return raw_containers

    def list_images(
        self,
        sort_order: str = "pulled_desc",
        containers_snapshot: list[dict[str, Any]] | None = None,
        *,
        prune_missing_meta: bool = False,
    ) -> list[dict[str, Any]]:
        if sort_order not in VALID_IMAGE_SORTS:
            raise SecurityBoundaryError("INVALID_SORT_ORDER", "不支持的镜像排序方式", int(HTTPStatus.BAD_REQUEST))
        containers = self.list_containers() if containers_snapshot is None else containers_snapshot
        used_images = {c["image"] for c in containers}
        norm_used: set[str] = set()
        digest_repo_used: set[str] = set()
        for u_img in used_images:
            u_clean = str(u_img or "").strip()
            if not u_clean:
                continue
            norm_used.add(u_clean)
            norm_used.add(_strip_docker_io_prefix(u_clean))
            if "@" in u_clean:
                u_no_digest, u_digest = u_clean.split("@", 1)
                if u_digest:
                    norm_used.add(u_digest)
                u_short_no_digest = _strip_docker_io_prefix(u_no_digest)
                if ":" in u_short_no_digest.split("/")[-1]:
                    if u_no_digest:
                        norm_used.add(u_no_digest)
                    if u_short_no_digest:
                        norm_used.add(u_short_no_digest)
                else:
                    if u_no_digest:
                        digest_repo_used.add(u_no_digest)
                    if u_short_no_digest:
                        digest_repo_used.add(u_short_no_digest)

        with self._lock:
            pre_images_meta_keys = set(self._pulled_at_map.keys())
        rc, out, err = self.cmd_runner([self.docker_bin, "images", "--no-trunc", "--format", "{{json .}}"], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")

        now_ms = int(self.wall_clock() * 1000)
        images: list[dict[str, Any]] = []
        dirty_meta = False
        live_meta_keys: set[str] = set()
        with self._lock:
            for line in out.splitlines():
                if not line.strip():
                    continue
                try:
                    item = json.loads(line)
                except ValueError as exc:
                    raise SecurityBoundaryError(
                        "DAEMON_UNAVAILABLE",
                        "Docker 守护进程返回了无效的镜像列表数据",
                        int(HTTPStatus.BAD_GATEWAY),
                    ) from exc
                if not isinstance(item, dict):
                    continue
                img_id = str(item.get("ID") or "").strip()
                repo = str(item.get("Repository") or "<none>").strip()
                raw_tag = str(item.get("Tag") or "").strip()
                tag = raw_tag or ("<none>" if repo == "<none>" else "latest")
                repo_short = _strip_docker_io_prefix(repo)
                ref_key = f"{repo}:{tag}"
                short_ref_key = f"{repo_short}:{tag}"
                if img_id:
                    live_meta_keys.add(img_id)
                if repo != "<none>" and tag != "<none>":
                    live_meta_keys.add(ref_key)
                    live_meta_keys.add(short_ref_key)
                elif repo != "<none>":
                    live_meta_keys.add(f"{repo_short}:<none>")
                created_at_str = str(item.get("CreatedAt") or "")
                created_ms = _parse_iso_timestamp_ms(created_at_str) or now_ms
                meta_candidates = [ref_key, short_ref_key]
                if repo != "<none>" and tag == "<none>":
                    meta_candidates.extend([f"{repo}:<none>", f"{repo_short}:<none>"])
                matched_meta_key = next((ck for ck in meta_candidates if ck in self._pulled_at_map), None)
                if matched_meta_key is not None:
                    pulled_ms = int(self._pulled_at_map.pop(matched_meta_key))
                    if img_id:
                        self._pulled_at_map[img_id] = pulled_ms
                    dirty_meta = True
                elif img_id in self._pulled_at_map:
                    pulled_ms = int(self._pulled_at_map[img_id])
                else:
                    pulled_ms = created_ms

                raw_hex_id = img_id.removeprefix("sha256:")
                in_use = (
                    (repo != "<none>" and tag != "<none>" and (ref_key in norm_used or short_ref_key in norm_used))
                    or (repo != "<none>" and tag == "latest" and (repo in norm_used or repo_short in norm_used))
                    or (repo != "<none>" and tag == "<none>" and (repo in digest_repo_used or repo_short in digest_repo_used))
                    or bool(img_id and img_id in norm_used)
                    or bool(raw_hex_id and (raw_hex_id in norm_used or raw_hex_id[:12] in norm_used))
                )
                images.append(
                    {
                        "id": img_id[:19] if img_id.startswith("sha256:") else img_id[:12],
                        "repository": repo,
                        "tag": tag,
                        "sizeText": str(item.get("Size") or "0 B"),
                        "pulledAtMs": pulled_ms,
                        "createdAtMs": created_ms,
                        "pulledAtLabel": datetime.datetime.fromtimestamp(
                            pulled_ms / 1000.0, tz=datetime.timezone.utc
                        ).strftime("%Y-%m-%d %H:%M UTC"),
                        "createdAtLabel": str(item.get("CreatedSince") or created_at_str or "--"),
                        "inUse": in_use,
                    }
                )
            if prune_missing_meta:
                stale_keys = [
                    k
                    for k in self._pulled_at_map
                    if k in pre_images_meta_keys and k not in live_meta_keys
                ]
                if stale_keys:
                    for k in stale_keys:
                        self._pulled_at_map.pop(k, None)
                    dirty_meta = True
            if dirty_meta:
                self._save_image_meta_locked()

        if sort_order == "pulled_desc":
            images.sort(key=lambda x: x["pulledAtMs"], reverse=True)
        elif sort_order == "pulled_asc":
            images.sort(key=lambda x: x["pulledAtMs"])
        else:
            images.sort(key=lambda x: x["createdAtMs"], reverse=True)
        return images

    def list_compose_stacks(self) -> list[dict[str, Any]]:
        stacks: list[dict[str, Any]] = []
        if not self.compose_dir.is_dir():
            return stacks
        for child in sorted(self.compose_dir.iterdir(), key=lambda p: p.name):
            with self._get_stack_meta_lock(child.name):
                try:
                    if not child.is_dir() or child.is_symlink():
                        continue
                    yml = child / "compose.yaml"
                    candidate_yml = child / "compose.candidate.yaml"
                    uncommitted = child / ".uncommitted"
                    if (
                        yml.is_file()
                        and not yml.is_symlink()
                        and not uncommitted.exists()
                        and not uncommitted.is_symlink()
                    ):
                        entry: dict[str, Any] = {
                            "name": child.name,
                            "updatedAt": int(yml.stat().st_mtime),
                        }
                        if candidate_yml.is_file() and not candidate_yml.is_symlink():
                            entry["pendingUpdate"] = True
                        stacks.append(entry)
                except FileNotFoundError:
                    continue
        return stacks

    def list_unconfirmed_compose_deployments(self) -> list[dict[str, Any]]:
        pending: list[dict[str, Any]] = []
        if not self.compose_dir.is_dir():
            return pending
        for child in sorted(self.compose_dir.iterdir(), key=lambda p: p.name):
            with self._get_stack_meta_lock(child.name):
                try:
                    if not child.is_dir() or child.is_symlink():
                        continue
                    yml = child / "compose.yaml"
                    candidate_yml = child / "compose.candidate.yaml"
                    uncommitted = child / ".uncommitted"
                    has_candidate = candidate_yml.is_file() and not candidate_yml.is_symlink()
                    has_uncommitted = uncommitted.exists() and not uncommitted.is_symlink()
                    if has_candidate or has_uncommitted:
                        is_update = (
                            yml.is_file()
                            and not yml.is_symlink()
                            and not has_uncommitted
                        )
                        ts_path = candidate_yml if has_candidate else uncommitted
                        pending.append(
                            {
                                "name": child.name,
                                "kind": "update" if is_update else "create",
                                "updatedAt": int(ts_path.stat().st_mtime),
                            }
                        )
                except FileNotFoundError:
                    continue
        return pending

    def list_presets(self) -> list[dict[str, Any]]:
        return list(build_curated_app_presets(self.sandbox.default_logical_root))

    def _managed_compose_bin_path(self) -> Path:
        return self.compose_bin_dir / "docker-compose"

    def _is_managed_compose_regular_file(self) -> bool:
        try:
            if self.compose_bin_dir.is_symlink():
                return False
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                return False
            return managed_bin.is_file()
        except OSError:
            return False

    def _load_compose_engine_meta(self) -> dict[str, Any] | None:
        raw = read_private_json(self.compose_meta_file)
        return raw if isinstance(raw, dict) else None

    def _default_find_trusted_native_compose_plugin(self) -> str | None:
        if not self._trusted_host_compose_verifier(
            self.docker_bin,
            TRUSTED_EXTERNAL_COMPOSE_DIRS,
            exclude_dir=self.compose_bin_dir,
        ):
            return None
        sanitized_env = _sanitized_docker_subprocess_env()
        shadow_candidates: list[str] = []
        docker_cfg = sanitized_env.get("DOCKER_CONFIG", "").strip()
        if docker_cfg:
            shadow_candidates.append(posixpath.join(docker_cfg, "cli-plugins", "docker-compose"))
        home_dir = sanitized_env.get("HOME", "").strip()
        if home_dir:
            shadow_candidates.append(posixpath.join(home_dir, ".docker", "cli-plugins", "docker-compose"))
        shadow_candidates.append("/root/.docker/cli-plugins/docker-compose")
        for shadow in shadow_candidates:
            if os.path.lexists(shadow) and not self._trusted_host_compose_verifier(
                shadow,
                TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS,
                exclude_dir=self.compose_bin_dir,
            ):
                return None
        for plugin_dir in TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS:
            candidate = posixpath.join(plugin_dir, "docker-compose")
            if self._trusted_host_compose_verifier(
                candidate,
                TRUSTED_NATIVE_COMPOSE_PLUGIN_DIRS,
                exclude_dir=self.compose_bin_dir,
            ):
                return candidate
        return None

    def _verify_managed_compose_binary(self) -> tuple[bool, str, str]:
        try:
            if self.compose_bin_dir.is_symlink():
                return False, "", "受管 Compose 目录为符号链接，已禁止探测与执行。"
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                return False, "", "受管 Compose 二进制为符号链接，已禁止探测与执行。"
            dir_st = self.compose_bin_dir.lstat()
            bin_st = managed_bin.lstat()
            if not stat.S_ISDIR(dir_st.st_mode) or not stat.S_ISREG(bin_st.st_mode):
                return False, "", "受管 Compose 目标不是常规可执行文件。"
            if not os.access(managed_bin, os.X_OK):
                return False, "", "受管 Compose 二进制缺少可执行权限。"
            if os.name == "posix":
                allowed_uids = {0, os.geteuid()}
                if dir_st.st_uid not in allowed_uids or (dir_st.st_mode & 0o022) != 0:
                    return False, "", "受管 Compose 目录属主或写权限不符合安全基线，已禁止执行。"
                if (
                    bin_st.st_uid not in allowed_uids
                    or (bin_st.st_mode & 0o022) != 0
                    or (bin_st.st_mode & 0o6000) != 0
                    or (bin_st.st_mode & 0o111) == 0
                ):
                    return False, "", "受管 Compose 二进制属主或权限位异常，已禁止执行。"
            actual_sha = _sha256_regular_file(managed_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
        except (OSError, SecurityBoundaryError) as exc:
            detail = exc.message if isinstance(exc, SecurityBoundaryError) else str(exc)
            return False, "", f"受管 Compose 二进制完整性校验失败：{detail}"
        if actual_sha not in self._trusted_compose_sha256s:
            return (
                False,
                actual_sha,
                "受管 Compose 二进制 SHA-256 未匹配当前普通模式官方可信摘要，已拒绝探测与执行；请重新安装官方版本或卸载受管引擎。",
            )
        return True, actual_sha, ""

    def _probe_compose_engine(self) -> tuple[dict[str, Any], list[str] | None, str]:
        managed_bin = self._managed_compose_bin_path()
        managed_installed = self._is_managed_compose_regular_file()
        meta = self._load_compose_engine_meta() if managed_installed else None
        managed_trusted = False
        managed_actual_sha = ""
        managed_untrusted_reason = ""
        if managed_installed:
            managed_trusted, managed_actual_sha, managed_untrusted_reason = self._verify_managed_compose_binary()
        base_payload: dict[str, Any] = {
            "available": False,
            "source": "missing",
            "version": "",
            "managedInstalled": managed_installed,
            "managedTrusted": managed_trusted if managed_installed else False,
            "managedUntrustedReason": managed_untrusted_reason if (managed_installed and not managed_trusted) else "",
            "canUninstallManaged": managed_installed,
            "binaryPath": "",
            "managedBinaryPath": str(managed_bin),
            "defaultRelease": {
                "version": DEFAULT_COMPOSE_VERSION,
                "url": DEFAULT_COMPOSE_ARM64_URL,
                "sha256": DEFAULT_COMPOSE_ARM64_SHA256,
            },
        }
        if meta:
            base_payload["managedSourceMode"] = str(meta.get("sourceMode") or "official")
            base_payload["managedSha256"] = str(meta.get("sha256") or "")
        if managed_actual_sha:
            base_payload["managedSha256"] = managed_actual_sha

        native_err = ""
        if self._native_compose_plugin_finder():
            rc, out, native_err = self.cmd_runner([self.docker_bin, "compose", "version"], 10.0)
            if rc == 0:
                payload = dict(base_payload)
                payload["available"] = True
                payload["source"] = "native_plugin"
                payload["version"] = _parse_compose_version_output(out)
                payload["binaryPath"] = f"{self.docker_bin} compose"
                return payload, [self.docker_bin, "compose"], ""

        if managed_installed and managed_trusted:
            m_rc, m_out, _ = self.cmd_runner([str(managed_bin), "version"], 10.0)
            if m_rc == 0:
                payload = dict(base_payload)
                payload["available"] = True
                payload["source"] = "managed_binary"
                payload["version"] = _parse_compose_version_output(m_out) or str(
                    (meta or {}).get("version") or ""
                )
                payload["binaryPath"] = str(managed_bin)
                return payload, [str(managed_bin)], ""

        ext_bin = (self._external_compose_which() or "").strip()
        if ext_bin:
            same_as_managed = False
            try:
                same_as_managed = Path(ext_bin).resolve() == managed_bin.resolve()
            except OSError:
                same_as_managed = ext_bin == str(managed_bin)
            if not same_as_managed and self._trusted_host_compose_verifier(
                ext_bin,
                TRUSTED_EXTERNAL_COMPOSE_DIRS,
                exclude_dir=self.compose_bin_dir,
            ):
                e_rc, e_out, _ = self.cmd_runner([ext_bin, "version"], 10.0)
                if e_rc == 0:
                    payload = dict(base_payload)
                    payload["available"] = True
                    payload["source"] = "external_binary"
                    payload["version"] = _parse_compose_version_output(e_out)
                    payload["binaryPath"] = ext_bin
                    return payload, [ext_bin], ""

        return base_payload, None, native_err

    def detect_compose_engine(self) -> dict[str, Any]:
        payload, _, _ = self._probe_compose_engine()
        return payload

    def install_compose_engine(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        _operation_id: str | None = None,
    ) -> dict[str, Any]:
        mode = (source_mode or "official").strip().lower()
        if mode not in ("official", "custom"):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_SOURCE_MODE",
                "安装源模式仅支持 official 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        if mode == "official":
            target_url = DEFAULT_COMPOSE_ARM64_URL
            requested_sha256: str | None = None
        else:
            target_url = (custom_url or "").strip()
            validate_compose_download_url(target_url, resolve_dns=False)
            requested_sha256 = normalize_optional_sha256(expected_sha256)
            if requested_sha256 is not None and requested_sha256.lower() not in self._trusted_compose_sha256s:
                raise SecurityBoundaryError(
                    "COMPOSE_UNTRUSTED_DIGEST",
                    "普通编排模式仅允许安装匹配项目官方可信 SHA-256 的 Compose 镜像源二进制（其他来源或自定义版本属于 P1 宿主级权限能力）",
                    int(HTTPStatus.FORBIDDEN),
                )

        owns_op = _operation_id is None
        if owns_op:
            op_id, _ = self._create_operation(kind="compose_engine_install", target=mode)
        else:
            op_id = _operation_id

        acquired = self._compose_engine_lock.acquire(blocking=False)
        if not acquired:
            exc = SecurityBoundaryError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
            )
            if owns_op:
                self._finish_operation_error(op_id, exc)
            raise exc

        tmp_bin: Path | None = None
        try:
            if self.compose_bin_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            bin_dir = ensure_private_dir(self.compose_bin_dir, mode=0o755)
            managed_bin = bin_dir / "docker-compose"
            if managed_bin.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目标文件不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            tmp_bin = bin_dir / f".docker-compose.download.{secrets.token_hex(6)}.tmp"
            if self._compose_downloader is not None:
                actual_sha256, downloaded_bytes, final_url = self._compose_downloader(
                    target_url,
                    tmp_bin,
                    MAX_COMPOSE_DOWNLOAD_BYTES,
                )
            else:
                actual_sha256, downloaded_bytes, final_url = download_compose_binary_to_file(
                    target_url,
                    tmp_bin,
                    MAX_COMPOSE_DOWNLOAD_BYTES,
                    dns_resolver=self._compose_dns_resolver,
                )

            on_disk_sha = _sha256_regular_file(tmp_bin, MAX_COMPOSE_DOWNLOAD_BYTES)
            if (
                on_disk_sha != actual_sha256.lower()
                or on_disk_sha not in self._trusted_compose_sha256s
                or (requested_sha256 is not None and on_disk_sha != requested_sha256.lower())
            ):
                raise SecurityBoundaryError(
                    "COMPOSE_SHA256_MISMATCH",
                    "下载的 Compose 二进制未通过官方可信 SHA-256 校验，已中止安装并清理临时文件",
                    int(HTTPStatus.BAD_REQUEST),
                )

            verify_elf64_aarch64_binary(tmp_bin)
            os.chmod(tmp_bin, 0o755)

            smoke_rc, smoke_out, smoke_err = self.cmd_runner([str(tmp_bin), "version"], 15.0)
            if smoke_rc != 0:
                detail = (smoke_err or smoke_out or "").strip()[:200]
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_SMOKE_FAILED",
                    f"受管 Compose 二进制冒烟检查失败（version 退出码 {smoke_rc}）{f': {detail}' if detail else ''}",
                    int(HTTPStatus.UNPROCESSABLE_ENTITY),
                )

            if managed_bin.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目标文件不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            os.replace(tmp_bin, managed_bin)
            tmp_bin = None
            installed_ver = _parse_compose_version_output(smoke_out) or (
                DEFAULT_COMPOSE_VERSION if mode == "official" else ""
            )
            atomic_write_private_json(
                self.compose_meta_file,
                {
                    "sourceMode": mode,
                    "url": target_url,
                    "finalUrl": final_url,
                    "sha256": on_disk_sha,
                    "bytes": int(downloaded_bytes),
                    "version": installed_ver,
                    "binaryPath": str(managed_bin),
                    "installedAtMs": int(self.wall_clock() * 1000),
                },
                mode=0o600,
            )
            engine_status = self.detect_compose_engine()
            res = {
                "ok": True,
                "composeEngine": engine_status,
                "installedVersion": installed_ver,
                "sha256": on_disk_sha,
                "bytes": int(downloaded_bytes),
                "operationId": op_id,
                "operationStatus": "succeeded",
            }
            if owns_op:
                self._finish_operation_success(op_id, res)
            return res
        except Exception as exc:
            if owns_op:
                self._finish_operation_error(op_id, exc)
            raise
        finally:
            if tmp_bin is not None:
                try:
                    if not tmp_bin.is_symlink():
                        tmp_bin.unlink(missing_ok=True)
                except OSError:
                    pass
            self._compose_engine_lock.release()

    def start_compose_engine_install_operation(
        self,
        *,
        source_mode: str = "official",
        custom_url: str = "",
        expected_sha256: str = "",
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        mode = (source_mode or "official").strip().lower()
        if mode not in ("official", "custom"):
            raise SecurityBoundaryError(
                "INVALID_COMPOSE_SOURCE_MODE",
                "安装源模式仅支持 official 或 custom",
                int(HTTPStatus.BAD_REQUEST),
            )
        if mode == "custom":
            validate_compose_download_url((custom_url or "").strip(), resolve_dns=False)
            opt_sha = normalize_optional_sha256(expected_sha256)
            if opt_sha is not None and opt_sha.lower() not in self._trusted_compose_sha256s:
                raise SecurityBoundaryError(
                    "COMPOSE_UNTRUSTED_DIGEST",
                    "普通编排模式仅允许安装匹配项目官方可信 SHA-256 的 Compose 镜像源二进制（其他来源或自定义版本属于 P1 宿主级权限能力）",
                    int(HTTPStatus.FORBIDDEN),
                )
        return self._run_tracked_operation(
            kind="compose_engine_install",
            target=mode,
            wait_timeout_sec=wait_timeout_sec,
            runner_fn=lambda op_id: self.install_compose_engine(
                source_mode=mode,
                custom_url=custom_url,
                expected_sha256=expected_sha256,
                _operation_id=op_id,
            ),
        )

    def uninstall_compose_engine(self) -> dict[str, Any]:
        acquired = self._compose_engine_lock.acquire(blocking=False)
        if not acquired:
            raise SecurityBoundaryError(
                "COMPOSE_ENGINE_BUSY",
                "当前已有 Compose 引擎安装或卸载任务正在执行，请稍后再试",
                int(HTTPStatus.TOO_MANY_REQUESTS),
            )
        try:
            if self.compose_bin_dir.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目录不能为符号链接",
                    int(HTTPStatus.BAD_REQUEST),
                )
            managed_bin = self._managed_compose_bin_path()
            if managed_bin.is_symlink():
                raise SecurityBoundaryError(
                    "SYMLINK_FORBIDDEN",
                    "受管 Compose 目标文件为符号链接，已拒绝卸载",
                    int(HTTPStatus.BAD_REQUEST),
                )
            if not managed_bin.is_file():
                raise SecurityBoundaryError(
                    "COMPOSE_ENGINE_NOT_MANAGED",
                    "当前不存在由本面板受管的 Compose 二进制文件（系统/原生引擎不可通过此处卸载）",
                    int(HTTPStatus.CONFLICT),
                )
            managed_bin.unlink()
            if not self.compose_meta_file.is_symlink():
                self.compose_meta_file.unlink(missing_ok=True)
            return {
                "ok": True,
                "removed": True,
                "composeEngine": self.detect_compose_engine(),
            }
        finally:
            self._compose_engine_lock.release()

    def get_overview(self, image_sort: str = "pulled_desc") -> dict[str, Any]:
        containers = self.list_containers()
        images = self.list_images(sort_order=image_sort, containers_snapshot=containers)
        stacks = self.list_compose_stacks()
        return {
            "ok": True,
            "containers": containers,
            "images": images,
            "composeStacks": stacks,
            "unconfirmedComposeDeployments": self.list_unconfirmed_compose_deployments(),
            "composeEngine": self.detect_compose_engine(),
            "presets": self.list_presets(),
            "operations": self.list_operations(),
        }

    def _targets_include_protected_container(self, refs: list[str]) -> bool:
        for raw in refs:
            if is_protected_container_name(raw):
                return True
        rc, out, err = self.cmd_runner(
            [self.docker_bin, "ps", "-a", "--no-trunc", "--format", "{{json .}}"],
            15.0,
        )
        if rc != 0:
            raise classify_docker_cli_error(err, "DAEMON_UNAVAILABLE")
        protected_rows: list[tuple[str, str, set[str]]] = []
        non_protected_exact: set[str] = set()
        for line in out.splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "DAEMON_UNAVAILABLE",
                    "Docker 守护进程返回了无效的容器列表数据",
                    int(HTTPStatus.BAD_GATEWAY),
                ) from exc
            if not isinstance(item, dict):
                continue
            full_id = str(item.get("ID") or "").strip().lower()
            short_id = full_id[:12]
            cnames = _parse_docker_names(item.get("Names"))
            if any(is_protected_container_name(n) for n in cnames):
                protected_rows.append((full_id, short_id, {n.lower() for n in cnames}))
            else:
                for n in cnames:
                    non_protected_exact.add(n.lower())
                if full_id:
                    non_protected_exact.add(full_id)
                if short_id:
                    non_protected_exact.add(short_id)

        for raw in refs:
            cleaned = raw.strip().lstrip("/").lower()
            if not cleaned:
                continue
            for full_id, short_id, cname_lows in protected_rows:
                if (
                    cleaned in cname_lows
                    or (full_id and cleaned == full_id)
                    or (short_id and cleaned == short_id)
                ):
                    return True
            if cleaned in non_protected_exact:
                continue
            for full_id, _, _ in protected_rows:
                if full_id and full_id.startswith(cleaned):
                    return True
        return False

    def _assert_not_protected_target(self, refs: list[str], action: str) -> None:
        if action not in ("stop", "remove"):
            return
        if self._targets_include_protected_container(refs):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心守护容器 miot_central 受保护，禁止通过名称或容器 ID 停止或删除",
                int(HTTPStatus.FORBIDDEN),
            )

    def container_action(
        self,
        *,
        targets: list[str],
        action: str,
        confirm_protected_restart: bool = False,
    ) -> dict[str, Any]:
        if action not in ("start", "stop", "restart", "remove"):
            raise SecurityBoundaryError("INVALID_ACTION", "不支持的容器生命周期操作", int(HTTPStatus.BAD_REQUEST))
        if not targets or len(targets) > 32:
            raise SecurityBoundaryError("INVALID_TARGETS", "请指定 1 到 32 个目标容器", int(HTTPStatus.BAD_REQUEST))
        cleaned_targets = [self._validate_container_ref(t) for t in targets]
        self._assert_not_protected_target(cleaned_targets, action)
        if action == "restart" and self._targets_include_protected_container(cleaned_targets) and not confirm_protected_restart:
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER_CONFIRM_REQUIRED",
                "重启小米 NAS 核心守护容器 miot_central 属于高影响操作，须由机主明确确认（confirmProtectedRestart: true）后方可执行",
                int(HTTPStatus.CONFLICT),
            )

        docker_verb = "rm" if action == "remove" else action
        rc, _, err = self.cmd_runner([self.docker_bin, docker_verb, *cleaned_targets], 30.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        return {"ok": True, "action": action, "targets": cleaned_targets, "containers": self.list_containers()}

    def update_restart_policy(self, *, container_id: str, policy: str) -> dict[str, Any]:
        target = self._validate_container_ref(container_id)
        if policy not in VALID_RESTART_POLICIES:
            raise SecurityBoundaryError(
                "INVALID_RESTART_POLICY",
                "重启策略仅允许 no / always / unless-stopped / on-failure",
                int(HTTPStatus.BAD_REQUEST),
            )
        if policy != "always" and self._targets_include_protected_container([target]):
            raise SecurityBoundaryError(
                "PROTECTED_CONTAINER",
                "系统核心容器 miot_central 不允许关闭或降级自动重启保护",
                int(HTTPStatus.FORBIDDEN),
            )
        rc, _, err = self.cmd_runner([self.docker_bin, "update", f"--restart={policy}", target], 15.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        return {"ok": True, "containerId": target, "restartPolicy": policy}

    def get_container_logs(self, *, container_id: str, tail: int = 200) -> dict[str, Any]:
        target = self._validate_container_ref(container_id)
        bounded_tail = max(1, min(500, int(tail)))
        rc, out, err = self.cmd_runner([self.docker_bin, "logs", "--tail", str(bounded_tail), target], 10.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        combined = (out + ("\n" + err if err else "")).strip()
        return {"ok": True, "containerId": target, "logs": combined[-65536:]}

    def pull_image(self, *, image_ref: str, _operation_id: str | None = None) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        op_id = _operation_id
        owns_op = False
        if op_id is None:
            op_id, _ = self._create_operation(kind="pull_image", target=cleaned_ref)
            owns_op = True
        try:
            if not self._pull_semaphore.acquire(timeout=0.2):
                raise SecurityBoundaryError(
                    "PULL_IN_PROGRESS",
                    "当前已有镜像拉取或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                    int(HTTPStatus.TOO_MANY_REQUESTS),
                )
            try:
                rc, _, err = self.cmd_runner([self.docker_bin, "pull", cleaned_ref], 180.0)
                if rc != 0:
                    raise classify_docker_cli_error(err, "PULL_FAILED")
                now_ms = int(self.wall_clock() * 1000)
                norm_ref = _normalize_image_ref_key(cleaned_ref)
                with self._lock:
                    self._pulled_at_map[norm_ref] = now_ms
                    self._save_image_meta_locked()
                res = {
                    "ok": True,
                    "pulledImage": norm_ref,
                    "images": self.list_images("pulled_desc"),
                    "operationId": op_id,
                    "operationStatus": "succeeded",
                }
            finally:
                self._pull_semaphore.release()
            if owns_op:
                self._finish_operation_success(op_id, res)
            return res
        except Exception as exc:
            if owns_op:
                self._finish_operation_error(op_id, exc)
            raise

    def start_pull_image_operation(
        self,
        *,
        image_ref: str,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像名称或标签格式非法", int(HTTPStatus.BAD_REQUEST))
        return self._run_tracked_operation(
            kind="pull_image",
            target=cleaned_ref,
            wait_timeout_sec=wait_timeout_sec,
            runner_fn=lambda op_id: self.pull_image(image_ref=cleaned_ref, _operation_id=op_id),
        )

    def remove_image(self, *, image_ref: str) -> dict[str, Any]:
        cleaned_ref = (image_ref or "").strip()
        if not IMAGE_REF_RE.fullmatch(cleaned_ref) or cleaned_ref.startswith("-"):
            raise SecurityBoundaryError("INVALID_IMAGE_REF", "镜像标识格式非法", int(HTTPStatus.BAD_REQUEST))
        rc, _, err = self.cmd_runner([self.docker_bin, "rmi", cleaned_ref], 30.0)
        if rc != 0:
            raise classify_docker_cli_error(err)
        norm_ref = _normalize_image_ref_key(cleaned_ref)
        hex_candidate = cleaned_ref.lower()
        is_hex_id_ref = bool(re.fullmatch(r"(?:sha256:)?[0-9a-f]{4,64}", hex_candidate))
        hex_prefix = hex_candidate.removeprefix("sha256:")
        with self._lock:
            changed = False
            for key in (cleaned_ref, norm_ref, _strip_docker_io_prefix(cleaned_ref)):
                if key in self._pulled_at_map:
                    self._pulled_at_map.pop(key, None)
                    changed = True
            if is_hex_id_ref:
                for k in [
                    existing
                    for existing in self._pulled_at_map
                    if existing == cleaned_ref
                    or (
                        existing.startswith("sha256:")
                        and existing.removeprefix("sha256:").lower().startswith(hex_prefix)
                    )
                ]:
                    self._pulled_at_map.pop(k, None)
                    changed = True
            if changed:
                self._save_image_meta_locked()
        return {
            "ok": True,
            "removedImage": cleaned_ref,
            "images": self.list_images("pulled_desc", prune_missing_meta=True),
        }

    def _verify_compose_volume_ownership(self, stack_name: str, safe_doc: dict[str, Any]) -> None:
        top_vols = safe_doc.get("volumes")
        if not isinstance(top_vols, dict) or not top_vols:
            return
        for _alias, v_cfg in top_vols.items():
            if not isinstance(v_cfg, dict):
                continue
            vol_name = str(v_cfg.get("name") or "").strip()
            if not vol_name:
                continue
            rc, out, err = self.cmd_runner(
                [self.docker_bin, "volume", "inspect", "--format", "{{json .}}", vol_name],
                15.0,
            )
            if rc != 0:
                diag = f"{err}\n{out}".lower()
                if "no such volume" in diag or "not found" in diag:
                    continue
                raise classify_docker_cli_error(err or out, "VOLUME_INSPECT_FAILED")
            try:
                parsed = json.loads(out.strip())
                vol_info = parsed[0] if isinstance(parsed, list) and parsed else parsed
            except (json.JSONDecodeError, IndexError, TypeError) as exc:
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"无法核实已有 Docker 卷 ({vol_name}) 的归属元数据，已拒绝挂载",
                ) from exc
            if not isinstance(vol_info, dict):
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"Docker 卷 ({vol_name}) 元数据异常，已拒绝挂载",
                )
            labels = vol_info.get("Labels") if isinstance(vol_info.get("Labels"), dict) else {}
            if (
                labels.get("io.xiaomi.pluginhub.managed") != "true"
                or labels.get("io.xiaomi.pluginhub.stack") != stack_name
                or labels.get("io.xiaomi.pluginhub.owner") != self.sandbox.owner_id
            ):
                raise SecurityBoundaryError(
                    "UNOWNED_DOCKER_VOLUME",
                    f"Docker 命名卷 {vol_name} 已存在但不归属当前编排栈 ({stack_name})，拒绝跨项目挂载",
                )
            opts = vol_info.get("Options") if isinstance(vol_info.get("Options"), dict) else {}
            if opts:
                opt_type = opts.get("type")
                if opt_type is not None and (
                    not isinstance(opt_type, str) or opt_type.strip().lower() != "none"
                ):
                    raise SecurityBoundaryError(
                        "SYSTEM_MOUNT_DENIED",
                        f"已有命名卷 {vol_name} 的 driver_opts.type 不符合安全基线",
                    )
                opt_o = opts.get("o")
                if opt_o is not None:
                    if not isinstance(opt_o, str) or not opt_o.strip():
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的 driver_opts.o 参数非法",
                        )
                    o_tokens = [tok.strip().lower() for tok in opt_o.split(",") if tok.strip()]
                    if not o_tokens or "bind" not in o_tokens or any(
                        tok not in ("bind", "ro", "rw") for tok in o_tokens
                    ):
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 包含高危挂载选项",
                        )
                if "device" in opts:
                    dev_raw = opts.get("device")
                    if (
                        not isinstance(dev_raw, str)
                        or not dev_raw.strip()
                        or any(ord(c) < 32 or ord(c) == 127 for c in dev_raw)
                    ):
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的 device 路径无效",
                        )
                    dev_str = dev_raw
                    try:
                        dev_check_input = dev_str
                        if not dev_str.startswith("/nas/pool0/"):
                            if "\x00" in dev_str or "\\" in dev_str or not dev_str.startswith("/"):
                                raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", "路径格式非法")
                            raw_parts = [seg for seg in dev_str.split("/") if seg != ""]
                            if any(seg in (".", "..") for seg in raw_parts):
                                raise SecurityBoundaryError("SYSTEM_MOUNT_DENIED", "禁止包含路径穿越段")
                            cand_path = Path("/" + "/".join(raw_parts))
                            rel_host: Path | None = None
                            for root_cand in (
                                self.sandbox.data_root,
                                self.sandbox._raw_pool_mount / self.sandbox.owner_id / "data",
                            ):
                                try:
                                    rel_host = cand_path.relative_to(root_cand)
                                    break
                                except ValueError:
                                    continue
                            if rel_host is not None:
                                rel_posix = rel_host.as_posix()
                                dev_check_input = (
                                    self.sandbox.default_logical_root
                                    if rel_posix == "."
                                    else f"{self.sandbox.default_logical_root}/{rel_posix}"
                                )
                        self.sandbox.normalize_logical_and_host_path(dev_check_input)
                    except SecurityBoundaryError as exc:
                        raise SecurityBoundaryError(
                            "SYSTEM_MOUNT_DENIED",
                            f"已有命名卷 {vol_name} 的底层挂载路径越出当前机主数据池",
                        ) from exc
                elif opt_type is not None or opt_o is not None:
                    raise SecurityBoundaryError(
                        "SYSTEM_MOUNT_DENIED",
                        f"已有命名卷 {vol_name} 缺少安全的 device 数据池约束",
                    )

    def deploy_compose_stack(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        _operation_id: str | None = None,
        _preaudited: tuple[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        cleaned_stack = (stack_name or "").strip().lower()
        if not STACK_NAME_RE.fullmatch(cleaned_stack):
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 编排栈名称仅允许小写字母、数字、连字符和下划线（2~64 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        if _preaudited is not None:
            safe_yaml, raw_pending = _preaudited
            pending_host_dirs = list(raw_pending)
        else:
            pending_host_dirs = []
            safe_yaml = audit_and_rewrite_compose_yaml(
                yaml_text,
                self.sandbox,
                stack_name=cleaned_stack,
                create_host_dirs=False,
                out_pending_dirs=pending_host_dirs,
            )
        op_id = _operation_id
        owns_op = False
        if op_id is None:
            op_id, _ = self._create_operation(kind="compose_up", target=cleaned_stack)
            owns_op = True
        try:
            with self._get_stack_lock(cleaned_stack):
                if not self._pull_semaphore.acquire(timeout=0.2):
                    raise SecurityBoundaryError(
                        "PULL_IN_PROGRESS",
                        "当前已有镜像拉取或编排部署任务正在占用网络与存储带宽，请等待其完成后再试",
                        int(HTTPStatus.TOO_MANY_REQUESTS),
                    )
                try:
                    self._verify_compose_volume_ownership(cleaned_stack, json.loads(safe_yaml))

                    created_bind_dirs: list[Path] = []
                    stack_path = self.compose_dir / cleaned_stack
                    stack_existed_before = stack_path.exists() or stack_path.is_symlink()
                    stack_dir: Path | None = None
                    compose_file = stack_path / "compose.yaml"
                    candidate_file = stack_path / "compose.candidate.yaml"
                    uncommitted_marker = stack_path / ".uncommitted"
                    attempt_file: Path | None = None
                    had_prior_candidate = False
                    had_prior_uncommitted = False
                    is_committed_prior = False
                    compose_up_succeeded = False

                    def _rollback_compose() -> None:
                        if stack_dir is not None:
                            if attempt_file is not None and not attempt_file.is_symlink():
                                attempt_file.unlink(missing_ok=True)
                            if not had_prior_candidate and not candidate_file.is_symlink():
                                candidate_file.unlink(missing_ok=True)
                            if not is_committed_prior:
                                if not compose_file.is_symlink():
                                    compose_file.unlink(missing_ok=True)
                                if not had_prior_uncommitted and not uncommitted_marker.is_symlink():
                                    uncommitted_marker.unlink(missing_ok=True)
                                if not stack_existed_before or not any(stack_dir.iterdir()):
                                    try:
                                        stack_dir.rmdir()
                                    except OSError:
                                        pass
                        for created_dir in reversed(created_bind_dirs):
                            try:
                                created_dir.rmdir()
                            except OSError:
                                pass

                    try:
                        with self._get_stack_meta_lock(cleaned_stack):
                            for logical_dir in pending_host_dirs:
                                _, host_target = self.sandbox.normalize_logical_and_host_path(logical_dir)
                                rel_segs = host_target.relative_to(self.sandbox.data_root).parts
                                probe = self.sandbox.data_root
                                for seg in rel_segs:
                                    probe = probe / seg
                                    if not probe.exists() and not probe.is_symlink() and probe not in created_bind_dirs:
                                        created_bind_dirs.append(probe)
                                self.sandbox.ensure_host_dir(logical_dir)

                            stack_dir = ensure_private_dir(stack_path, mode=0o700)
                            compose_file = stack_dir / "compose.yaml"
                            candidate_file = stack_dir / "compose.candidate.yaml"
                            uncommitted_marker = stack_dir / ".uncommitted"
                            if compose_file.is_symlink() or candidate_file.is_symlink() or uncommitted_marker.is_symlink():
                                raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                            had_prior_candidate = candidate_file.exists()
                            had_prior_uncommitted = uncommitted_marker.exists()
                            is_committed_prior = compose_file.is_file() and not had_prior_uncommitted
                            if not is_committed_prior and not had_prior_uncommitted:
                                atomic_write_private_bytes(uncommitted_marker, b"pending\n", mode=0o600)

                            if had_prior_candidate:
                                attempt_file = stack_dir / f".compose.attempt.{secrets.token_hex(6)}.yaml"
                                if attempt_file.is_symlink():
                                    raise SecurityBoundaryError("SYMLINK_FORBIDDEN", "编排栈目录包含非法符号链接")
                            else:
                                attempt_file = candidate_file

                            atomic_write_private_bytes(attempt_file, safe_yaml.encode("utf-8"), mode=0o600)

                        engine_payload, compose_cmd_prefix, native_probe_err = self._probe_compose_engine()
                        if compose_cmd_prefix is None:
                            if engine_payload.get("managedInstalled") and not engine_payload.get("managedTrusted", True):
                                raise SecurityBoundaryError(
                                    "COMPOSE_ENGINE_UNTRUSTED",
                                    str(
                                        engine_payload.get("managedUntrustedReason")
                                        or "当前受管 Compose 二进制未通过官方可信摘要校验，已禁止执行编排部署"
                                    ),
                                    int(HTTPStatus.FORBIDDEN),
                                )
                            classified = classify_docker_cli_error(native_probe_err, "__UNCLASSIFIED__")
                            if classified.code != "__UNCLASSIFIED__":
                                raise classified
                            raise SecurityBoundaryError(
                                "COMPOSE_ENGINE_MISSING",
                                "当前设备未检测到可用的 Docker Compose 引擎，请先在「Compose 编排」页安装受管 Compose 引擎后再部署。",
                                int(HTTPStatus.CONFLICT),
                            )
                        rc, _, err = self.cmd_runner(
                            [*compose_cmd_prefix, "-f", str(attempt_file), "-p", cleaned_stack, "up", "-d"],
                            180.0,
                        )
                        if rc != 0:
                            raise classify_docker_cli_error(err, "COMPOSE_DEPLOY_FAILED")
                        with self._get_stack_meta_lock(cleaned_stack):
                            compose_up_succeeded = True
                            try:
                                os.replace(attempt_file, compose_file)
                                if os.name == "nt":
                                    try:
                                        os.chmod(compose_file, 0o600)
                                    except OSError:
                                        pass
                                if attempt_file != candidate_file and not candidate_file.is_symlink():
                                    candidate_file.unlink(missing_ok=True)
                                if not uncommitted_marker.is_symlink():
                                    uncommitted_marker.unlink(missing_ok=True)
                                for stale_attempt in stack_dir.glob(".compose.attempt.*.yaml"):
                                    if not stale_attempt.is_symlink():
                                        stale_attempt.unlink(missing_ok=True)
                            except OSError as exc:
                                if attempt_file != candidate_file and attempt_file.is_file() and not candidate_file.is_symlink():
                                    try:
                                        os.replace(attempt_file, candidate_file)
                                    except OSError:
                                        pass
                                raise SecurityBoundaryError(
                                    "COMPOSE_COMMIT_FAILED",
                                    "Compose 已在 Docker 引擎启动，但本地提交正式配置失败（已保留候选配置以便核对或重试）",
                                    int(HTTPStatus.INTERNAL_SERVER_ERROR),
                                ) from exc
                    except Exception:
                        if not compose_up_succeeded:
                            try:
                                with self._get_stack_meta_lock(cleaned_stack):
                                    _rollback_compose()
                            except (OSError, SecurityBoundaryError):
                                pass
                        raise
                finally:
                    self._pull_semaphore.release()
            res = {
                "ok": True,
                "stackName": cleaned_stack,
                "composeStacks": self.list_compose_stacks(),
                "operationId": op_id,
                "operationStatus": "succeeded",
            }
            if owns_op:
                self._finish_operation_success(op_id, res)
            return res
        except Exception as exc:
            if owns_op:
                self._finish_operation_error(op_id, exc)
            raise

    def start_compose_deploy_operation(
        self,
        *,
        stack_name: str,
        yaml_text: str,
        wait_timeout_sec: float | None = None,
    ) -> tuple[int, dict[str, Any]]:
        cleaned_stack = (stack_name or "").strip().lower()
        if not STACK_NAME_RE.fullmatch(cleaned_stack):
            raise SecurityBoundaryError(
                "INVALID_STACK_NAME",
                "Compose 编排栈名称仅允许小写字母、数字、连字符和下划线（2~64 字符）",
                int(HTTPStatus.BAD_REQUEST),
            )
        pending_host_dirs: list[str] = []
        safe_yaml = audit_and_rewrite_compose_yaml(
            yaml_text,
            self.sandbox,
            stack_name=cleaned_stack,
            create_host_dirs=False,
            out_pending_dirs=pending_host_dirs,
        )
        return self._run_tracked_operation(
            kind="compose_up",
            target=cleaned_stack,
            wait_timeout_sec=wait_timeout_sec,
            runner_fn=lambda op_id: self.deploy_compose_stack(
                stack_name=cleaned_stack,
                yaml_text=yaml_text,
                _operation_id=op_id,
                _preaudited=(safe_yaml, pending_host_dirs),
            ),
        )


class DockerCtlHTTPServer(ZeroTrustPluginHTTPServer):
    def __init__(
        self,
        address: tuple[str, int] | str | Path,
        *,
        backend: DockerCtlBackend,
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
        default_dedicated_socket: str | Path | None = "/run/xiaomi-dockerctl/http.sock",
    ) -> None:
        self.backend = backend
        super().__init__(
            address,
            DockerCtlRequestHandler,
            plugin_id="dockerctl",
            ui_key="dockerctl",
            cookie_name="xiaomi_dockerctl_session",
            session_header_name="X-Dockerctl-Session",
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
            health_paths=("/healthz", "/api/health"),
            default_dedicated_socket=default_dedicated_socket,
        )

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if not self.health_only:
                self.backend.close()


class DockerCtlRequestHandler(ZeroTrustPluginRequestHandler):
    max_json_body_bytes = 256 * 1024

    @property
    def dk_server(self) -> DockerCtlHTTPServer:
        return self.server  # type: ignore[return-value]

    def handle_api_get(self, base_prefix: str, sub_path: str, query: str) -> None:
        if sub_path == "/api/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": "xiaomi-dockerctl"})
            return
        params = urllib.parse.parse_qs(query)
        if sub_path == "/api/overview":
            if not self._require_auth(mutate=False):
                return
            sort_order = params.get("sort", ["pulled_desc"])[0]
            self._send_json(HTTPStatus.OK, self.dk_server.backend.get_overview(image_sort=sort_order))
            return
        if sub_path == "/api/images":
            if not self._require_auth(mutate=False):
                return
            sort_order = params.get("sort", ["pulled_desc"])[0]
            self._send_json(HTTPStatus.OK, {"ok": True, "images": self.dk_server.backend.list_images(sort_order)})
            return
        if sub_path == "/api/catalog":
            if not self._require_auth(mutate=False):
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "presets": self.dk_server.backend.list_presets()})
            return
        if sub_path == "/api/compose/engine":
            if not self._require_auth(mutate=False):
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "composeEngine": self.dk_server.backend.detect_compose_engine()},
            )
            return
        if sub_path == "/api/operations":
            if not self._require_auth(mutate=False):
                return
            op_id = (params.get("id", [""])[0] or "").strip()
            if op_id:
                self._send_json(HTTPStatus.OK, self.dk_server.backend.get_operation(op_id))
            else:
                self._send_json(HTTPStatus.OK, {"ok": True, "operations": self.dk_server.backend.list_operations()})
            return
        if sub_path == "/api/containers/logs":
            if not self._require_auth(mutate=False):
                return
            cid = params.get("id", [""])[0]
            raw_tail = params.get("tail", ["200"])[0] or "200"
            try:
                tail = int(raw_tail)
            except ValueError as exc:
                raise SecurityBoundaryError(
                    "INVALID_TAIL",
                    "tail 参数必须为整数",
                    int(HTTPStatus.BAD_REQUEST),
                ) from exc
            self._send_json(HTTPStatus.OK, self.dk_server.backend.get_container_logs(container_id=cid, tail=tail))
            return
        super().handle_api_get(base_prefix, sub_path, query)

    @staticmethod
    def _req_str(body: dict[str, Any], key: str, *, default: str | None = None) -> str:
        if key not in body or body[key] is None:
            if default is not None:
                return default
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"缺少字符串字段 {key}", int(HTTPStatus.BAD_REQUEST))
        val = body[key]
        if not isinstance(val, str):
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为字符串", int(HTTPStatus.BAD_REQUEST))
        return val

    @staticmethod
    def _opt_nonneg_float(body: dict[str, Any], key: str) -> float | None:
        if key not in body or body[key] is None:
            return None
        val = body[key]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise SecurityBoundaryError("INVALID_FIELD_TYPE", f"字段 {key} 必须为非负数字", int(HTTPStatus.BAD_REQUEST))
        return float(val)

    def handle_api_post(self, base_prefix: str, sub_path: str) -> None:
        if sub_path == "/api/containers/action":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"id", "ids", "action", "confirmProtectedRestart"},
            )
            raw_targets: list[str] = []
            if "id" in body and body["id"] is not None:
                if not isinstance(body["id"], str):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 id 必须为字符串", int(HTTPStatus.BAD_REQUEST))
                raw_targets.append(body["id"])
            if "ids" in body and body["ids"] is not None:
                if not isinstance(body["ids"], list) or any(not isinstance(x, str) for x in body["ids"]):
                    raise SecurityBoundaryError("INVALID_FIELD_TYPE", "字段 ids 必须为字符串列表", int(HTTPStatus.BAD_REQUEST))
                raw_targets.extend(body["ids"])
            confirm_restart = body.get("confirmProtectedRestart", False)
            if confirm_restart is None:
                confirm_restart = False
            elif not isinstance(confirm_restart, bool):
                raise SecurityBoundaryError(
                    "INVALID_FIELD_TYPE",
                    "字段 confirmProtectedRestart 必须为布尔值",
                    int(HTTPStatus.BAD_REQUEST),
                )
            res = self.dk_server.backend.container_action(
                targets=raw_targets,
                action=self._req_str(body, "action", default=""),
                confirm_protected_restart=confirm_restart,
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/containers/restart-policy":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"id", "restartPolicy"})
            res = self.dk_server.backend.update_restart_policy(
                container_id=self._req_str(body, "id", default=""),
                policy=self._req_str(body, "restartPolicy", default=""),
            )
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/images/pull":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image", "waitTimeoutSec"})
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            status_code, res = self.dk_server.backend.start_pull_image_operation(
                image_ref=self._req_str(body, "image", default=""),
                wait_timeout_sec=wait_sec,
            )
            self._send_json(status_code, res)
            return

        if sub_path == "/api/images/remove":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(max_bytes=4096, allowed_keys={"image"})
            res = self.dk_server.backend.remove_image(image_ref=self._req_str(body, "image", default=""))
            self._send_json(HTTPStatus.OK, res)
            return

        if sub_path == "/api/compose/up":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(allowed_keys={"stackName", "yaml", "waitTimeoutSec"})
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            status_code, res = self.dk_server.backend.start_compose_deploy_operation(
                stack_name=self._req_str(body, "stackName", default=""),
                yaml_text=self._req_str(body, "yaml", default=""),
                wait_timeout_sec=wait_sec,
            )
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/engine/install":
            if not self._require_auth(mutate=True):
                return
            body = self._read_json_object(
                max_bytes=8192,
                allowed_keys={"sourceMode", "url", "sha256", "waitTimeoutSec"},
            )
            wait_sec = self._opt_nonneg_float(body, "waitTimeoutSec")
            status_code, res = self.dk_server.backend.start_compose_engine_install_operation(
                source_mode=self._req_str(body, "sourceMode", default="official"),
                custom_url=self._req_str(body, "url", default=""),
                expected_sha256=self._req_str(body, "sha256", default=""),
                wait_timeout_sec=wait_sec,
            )
            self._send_json(status_code, res)
            return

        if sub_path == "/api/compose/engine/uninstall":
            if not self._require_auth(mutate=True):
                return
            self._read_json_object(max_bytes=1024, allowed_keys=set())
            res = self.dk_server.backend.uninstall_compose_engine()
            self._send_json(HTTPStatus.OK, res)
            return

        super().handle_api_post(base_prefix, sub_path)


def run_dockerctl_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Xiaomi NAS First-Party Docker Console")
    parser.add_argument("--host", default=os.environ.get("HOST", "").strip() or "127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--unix-socket", default=os.environ.get("UNIX_SOCKET", "/run/xiaomi-dockerctl/http.sock").strip())
    parser.add_argument("--socket-group", default=os.environ.get("SOCKET_GROUP", "").strip() or "www-data")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path(os.environ.get("STATE_DIR", "").strip() or "/data/backup/plugins/dockerctl/state"),
    )
    parser.add_argument(
        "--compose-dir",
        type=Path,
        default=Path(os.environ.get("COMPOSE_DIR", "").strip() or "/data/backup/plugins/dockerctl/compose"),
    )
    parser.add_argument(
        "--compose-bin-dir",
        type=Path,
        default=Path(os.environ.get("COMPOSE_BIN_DIR", "").strip() or "/data/plugin/dockerctl/bin"),
    )
    parser.add_argument(
        "--ui-dir",
        type=Path,
        default=Path(os.environ.get("STATIC_DIR", "").strip() or "/data/plugin/dockerctl/current/ui"),
    )
    parser.add_argument("--pool-mount", type=Path, default=Path(os.environ.get("POOL_MOUNT", "").strip() or "/nas/pool0"))
    parser.add_argument("--user-id", default=os.environ.get("NAS_USER_ID", "").strip() or "u10001")
    parser.add_argument("--docker-bin", default=os.environ.get("DOCKER_BIN", "").strip() or "/data/docker/docker")
    _raw_na = os.environ.get("NATIVE_ACCESS_FILE", "").strip()
    parser.add_argument("--native-access-file", type=Path, default=None)
    _raw_pt = os.environ.get("GATEWAY_PROXY_TOKEN_FILE", "").strip()
    parser.add_argument("--proxy-token-file", type=Path, default=Path(_raw_pt) if _raw_pt else None)
    parser.add_argument("--dev", action="store_true")
    args = parser.parse_args(argv)
    if args.port is None:
        raw_port = os.environ.get("PLUG_PORT", "").strip()
        if raw_port:
            try:
                args.port = int(raw_port)
            except ValueError:
                parser.error(f"Invalid PLUG_PORT environment value: {raw_port!r}")
        else:
            args.port = 9302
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

    backend = DockerCtlBackend(
        state_dir=args.state_dir,
        compose_dir=args.compose_dir,
        compose_bin_dir=args.compose_bin_dir,
        pool_mount=args.pool_mount,
        owner_id=owner_uid,
        docker_bin=args.docker_bin,
        require_pool_ready=True,
        require_pool_mount=not args.dev,
    )

    try:
        with sigterm_shutdown_context() as (stop_requested, register_active_server, dispatched_box):
            if not args.dev and args.unix_socket and hasattr(socket, "AF_UNIX"):
                unix_srv: DockerCtlHTTPServer | None = None
                health_srv: DockerCtlHTTPServer | None = None
                health_thread: threading.Thread | None = None
                health_started = False
                try:
                    unix_srv = DockerCtlHTTPServer(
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
                    health_srv = DockerCtlHTTPServer(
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
                        name="dockerctl-health",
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

            srv: DockerCtlHTTPServer | None = None
            try:
                srv = DockerCtlHTTPServer(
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
